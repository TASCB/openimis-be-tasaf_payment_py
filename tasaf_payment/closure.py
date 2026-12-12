"""Payment cycle closure (SRS FR-026): checklist, Finance approval, lock on user actions."""
import logging
from datetime import datetime, timezone

from django.db import transaction
from django.db.models import Count, Q, Sum
from django.utils.translation import gettext as _

logger = logging.getLogger(__name__)

DOMAIN = 'tasaf_payment.PaymentCycleClosure'
FLOW_CODE = 'PAYMENT_CYCLE_CLOSURE'
NOT_ACCEPTED_YET = ('APPROVED', 'SUBMITTED', 'RECEIVED')
SAMPLE = 50


class CycleClosedError(ValueError):
    pass


def closure_of(payment_cycle_id):
    from tasaf_payment.models import PaymentCycleClosure
    return PaymentCycleClosure.objects.filter(payment_cycle_id=payment_cycle_id, is_deleted=False).first()


def locked_q():
    from tasaf_payment.models import CycleClosureAction, CycleClosureStatus
    return Q(status=CycleClosureStatus.CLOSED) | Q(status=CycleClosureStatus.PENDING_APPROVAL,
                                                   pending_action=CycleClosureAction.REOPEN)


def is_closed(payment_cycle_id):
    from tasaf_payment.models import PaymentCycleClosure
    return bool(payment_cycle_id) and PaymentCycleClosure.objects.filter(
        locked_q(), payment_cycle_id=payment_cycle_id, is_deleted=False).exists()


def require_open(payment_cycle_id):
    if is_closed(payment_cycle_id):
        raise CycleClosedError(_("tasaf_payment.error.cycle_closed"))


def _count(qs):
    totals = qs.aggregate(n=Count('id'), amount=Sum('amount'))
    return {'count': totals['n'] or 0, 'amount': float(totals['amount'] or 0)}


def checklist(payment_cycle):
    """What stands between this cycle and closure: blocks must be cleared, exceptions accepted by Finance."""
    from tasaf_payment.carryover import withdrawn_unpaid
    from tasaf_payment.models import (
        Disbursement, DisbursementStatus, Paylist, PaylistItem, PaylistItemStatus, awaiting_action,
    )
    from tasaf_payment.returned import reconciliation

    paylists = Paylist.objects.filter(payment_cycle=payment_cycle, is_deleted=False)
    items = PaylistItem.objects.filter(paylist__payment_cycle=payment_cycle, paylist__is_deleted=False,
                                       is_deleted=False)
    not_accepted = paylists.filter(status__in=NOT_ACCEPTED_YET)
    signing = Disbursement.objects.filter(payment_cycle=payment_cycle, is_deleted=False,
                                          status__in=(DisbursementStatus.PENDING_APPROVAL,
                                                      DisbursementStatus.RETURNED))
    undecided = items.filter(awaiting_action())
    unreported = items.filter(status=PaylistItemStatus.PENDING).exclude(
        paylist__status__in=(*NOT_ACCEPTED_YET, 'PENDING_APPROVAL', 'REJECTED', 'REJECTED_AT_APPROVAL'))
    plans = (paylists.exclude(payroll__payment_plan__benefit_plan_id=None)
             .values_list('payroll__payment_plan__benefit_plan_id', flat=True).distinct())
    carried = PaylistItem.objects.none()
    for plan_id in plans:
        carried = carried | withdrawn_unpaid(payment_cycle, plan_id)
    unexplained = reconciliation(payment_cycle_id=payment_cycle.id)['unexplained']
    held = paa_held(payment_cycle)
    from tasaf_payment.models import PaaDistrictReview, PaaReviewStatus
    paa_pending = PaaDistrictReview.objects.filter(payment_cycle=payment_cycle, is_deleted=False,
                                                   status=PaaReviewStatus.PENDING)

    blocks = [
        {'key': 'paylists_not_accepted', 'count': not_accepted.count(),
         'refs': [f"{name} {batch} ({status})" for name, batch, status in
                  not_accepted.values_list('payroll__name', 'batch_type', 'status')[:SAMPLE]]},
        {'key': 'disbursements_in_signing', 'count': signing.count(),
         'refs': list(signing.values_list('code', flat=True)[:SAMPLE])},
        {'key': 'unapplied_undecided', **_count(undecided)},
    ]
    exceptions = [
        {'key': 'payees_not_reported', **_count(unreported),
         'refs': list(unreported.values_list('payment_account__group_beneficiary__group__code', flat=True)
                      [:SAMPLE])},
        {'key': 'reconciliation_unexplained', 'count': unexplained['count'], 'amount': unexplained['amount']},
        {'key': 'paa_districts_pending', 'count': paa_pending.count(),
         'refs': list(paa_pending.values_list('district__name', flat=True)[:SAMPLE])},
    ]
    carried_totals = _count(carried)
    return {
        'blocks': [b for b in blocks if b['count']],
        'exceptions': [e for e in exceptions if e['count']],
        'carry_forward': {'count': carried_totals['count'] + held['count'],
                          'amount': carried_totals['amount'] + held['amount'],
                          'paa_held': held['count']},
    }


def paa_held(payment_cycle):
    from payroll.models import BenefitConsumption, Payroll
    from tasaf_payment.paa import held_queryset
    plans = (Payroll.objects.filter(payment_cycle=payment_cycle, is_deleted=False)
             .exclude(payment_plan__benefit_plan_id=None)
             .values_list('payment_plan__benefit_plan_id', flat=True).distinct())
    held = Q(pk__in=[])
    for plan_id in plans:
        held |= Q(id__in=held_queryset(payment_cycle, plan_id).values('id'))
    return _count(BenefitConsumption.objects.filter(held))


def _event(closure, kind, user=None, note='', detail=None):
    from tasaf_payment.models import CycleClosureEvent
    return CycleClosureEvent.objects.create(closure=closure, kind=kind, username=getattr(user, 'username', '') or '',
                                            note=note or '', detail=detail or {})


def _now():
    return datetime.now(tz=timezone.utc)


EXCEPTION_LABELS = {'payees_not_reported': 'Payees_MUSE_never_reported',
                    'reconciliation_unexplained': 'Unexplained_returns',
                    'paa_districts_pending': 'PAA_districts_not_confirmed'}


def describe(payment_cycle, action, check, note):
    verb = 'Close' if action == 'CLOSE' else 'Reopen'
    found = {e['key']: e for e in check['exceptions']}
    summary = {
        'title': f"{verb} payment cycle {payment_cycle.code}",
        'Cycle': f"{payment_cycle.code} ({payment_cycle.start_date} to {payment_cycle.end_date})",
        'Action': verb, 'Note': note or '',
        **{label: f"{found[key]['count']:,}" if key in found else '0' for key, label in EXCEPTION_LABELS.items()},
        'Carry_forward': f"{check['carry_forward']['count']:,} payees",
    }
    summary['summary_order'] = ['Cycle', 'Action', 'Note', *EXCEPTION_LABELS.values(), 'Carry_forward']
    return summary


class ClosureService:
    def __init__(self, user):
        self.user = user

    def _locked(self, payment_cycle_id):
        from payment_cycle.models import PaymentCycle
        from tasaf_payment.models import PaymentCycleClosure
        cycle = PaymentCycle.objects.filter(id=payment_cycle_id, is_deleted=False).first()
        if not cycle:
            return None, None
        closure = PaymentCycleClosure.objects.select_for_update().filter(payment_cycle=cycle).first()
        if not closure:
            closure = PaymentCycleClosure(payment_cycle=cycle)
            closure.save(user=self.user)
        return cycle, closure

    def _request(self, payment_cycle_id, action, note, expected_status):
        from approval.models import ApprovalFlow
        from approval.services import ApprovalService
        from tasaf_payment.models import CycleClosureEventKind, CycleClosureStatus

        with transaction.atomic():
            cycle, closure = self._locked(payment_cycle_id)
            if not cycle:
                return {'success': False, 'error': _("tasaf_payment.error.cycle_not_found")}
            if closure.status != expected_status:
                return {'success': False, 'error': _("tasaf_payment.error.closure_wrong_state")}
            if not (note or '').strip():
                return {'success': False, 'error': _("tasaf_payment.error.closure_note_required")}
            check = checklist(cycle)
            if action == 'CLOSE' and check['blocks']:
                return {'success': False, 'error': _("tasaf_payment.error.closure_blocked")}
            flow = ApprovalFlow.objects.filter(code=FLOW_CODE, is_active=True, is_deleted=False).first()
            steps = (flow.config or {}).get('steps') if flow else None
            if not steps or any(not s.get('assigned_role_id') for s in steps):
                return {'success': False, 'error': _("tasaf_payment.error.closure_flow_not_ready")}
            closure.status = CycleClosureStatus.PENDING_APPROVAL
            closure.pending_action = action
            closure.save(user=self.user)
            res = ApprovalService(self.user).request_approval(closure, FLOW_CODE,
                                                              summary=describe(cycle, action, check, note))
            if not res.get('success'):
                transaction.set_rollback(True)
                return {'success': False,
                        'error': res.get('message') or _("tasaf_payment.error.closure_flow_not_ready")}
            kind = CycleClosureEventKind.CLOSE_REQUESTED if action == 'CLOSE' else \
                CycleClosureEventKind.REOPEN_REQUESTED
            _event(closure, kind, self.user, note, check)
        logger.info("payment cycle %s: %s requested by %s", cycle.code, action, self.user.username)
        return {'success': True, 'error': None}

    def request_close(self, payment_cycle_id, note):
        from tasaf_payment.models import CycleClosureStatus
        return self._request(payment_cycle_id, 'CLOSE', note, CycleClosureStatus.OPEN)

    def request_reopen(self, payment_cycle_id, reason):
        from tasaf_payment.models import CycleClosureStatus
        return self._request(payment_cycle_id, 'REOPEN', reason, CycleClosureStatus.CLOSED)


def latest_request(closure):
    from approval.models import ApprovalRequest
    return (ApprovalRequest.objects.filter(object_id=str(closure.id), flow__domain=DOMAIN, is_deleted=False)
            .order_by('-date_created').first())


def _load(request_id):
    from approval.models import ApprovalRequest
    from tasaf_payment.models import PaymentCycleClosure
    req = ApprovalRequest.objects.filter(id=request_id, flow__domain=DOMAIN).select_related('flow').first()
    closure = PaymentCycleClosure.objects.select_for_update().filter(id=req.object_id).first() if req else None
    return req, closure


def _last_comment(req):
    from approval.models import ApprovalDecision
    decision = ApprovalDecision.objects.filter(step__approval_request=req).order_by('-decided_at').first()
    return (decision.comment or '') if decision else ''


def _settle(request_id, decision, user):
    from tasaf_payment.models import CycleClosureEventKind, CycleClosureStatus
    from tasaf_payment.services import inbound_audit_user
    req, closure = _load(request_id)
    if not closure or closure.status != CycleClosureStatus.PENDING_APPROVAL:
        return
    user = user or inbound_audit_user(closure)
    action, comment = closure.pending_action, _last_comment(req)
    if decision == 'APPROVED' and action == 'CLOSE':
        closure.status, closure.closed_at, kind = CycleClosureStatus.CLOSED, _now(), CycleClosureEventKind.CLOSED
    elif decision == 'APPROVED':
        closure.status, closure.closed_at, kind = CycleClosureStatus.OPEN, None, CycleClosureEventKind.REOPENED
    else:
        closure.status = CycleClosureStatus.CLOSED if action == 'REOPEN' else CycleClosureStatus.OPEN
        kind = CycleClosureEventKind.RETURNED
    closure.pending_action = None
    closure.save(user=user)
    _event(closure, kind, user, comment, {'decision': decision, 'action': action, 'request': str(req.id)})
    logger.info("payment cycle closure %s: %s %s -> %s", closure.id, action, decision, closure.status)


def on_approval_finalized(**kwargs):
    try:
        data = (kwargs.get('result') or {}).get('data') or {}
        if data.get('domain') != DOMAIN:
            return
        _settle(data.get('id'), data.get('decision'), getattr(kwargs.get('cls_'), 'user', None))
    except Exception as exc:
        logger.error("tasaf_payment closure approval hook failed", exc_info=exc)
        return [str(exc)]


def on_returned_for_correction(**kwargs):
    try:
        result = kwargs.get('result') or {}
        data = result.get('data') or {}
        if not result.get('success') or data.get('status') != 'RETURNED':
            return
        from approval.models import ApprovalRequest
        if not ApprovalRequest.objects.filter(id=data.get('id'), flow__domain=DOMAIN).exists():
            return
        _settle(data.get('id'), 'RETURNED', getattr(kwargs.get('cls_'), 'user', None))
    except Exception as exc:
        logger.error("tasaf_payment closure return hook failed", exc_info=exc)
        return [str(exc)]


def log_post_closure(payment_cycle_id, what, detail=None):
    """A system change (MUSE, GePG, TIPS) to a closed cycle is applied and recorded, never refused."""
    from tasaf_payment.models import CycleClosureEventKind
    closure = closure_of(payment_cycle_id)
    if closure and is_closed(payment_cycle_id):
        _event(closure, CycleClosureEventKind.POST_CLOSURE, None, what, detail)


def history(payment_cycle_id):
    closure = closure_of(payment_cycle_id)
    if not closure:
        return []
    return [{'kind': e.kind, 'at': e.at.isoformat(), 'user': e.username, 'note': e.note, 'detail': e.detail}
            for e in closure.events.order_by('-at', '-id')[:200]]


def _on_paylist_saved(sender, instance, created, **kwargs):
    if not created:
        log_post_closure(instance.payment_cycle_id, f"Paylist {instance.uuid} is now {instance.status}",
                         {'paylist': str(instance.uuid), 'status': instance.status})


def _on_feedback_saved(sender, instance, created, **kwargs):
    if not created:
        return
    from tasaf_payment.models import PaylistItem
    item = PaylistItem.objects.filter(id=instance.paylist_item_id).values('uuid', 'paylist__payment_cycle_id').first()
    if item:
        log_post_closure(item['paylist__payment_cycle_id'], f"MUSE {instance.feedback_type} notice received",
                         {'item': str(item['uuid']), 'reason': instance.reason_code or ''})


def connect_signals():
    from django.db.models.signals import post_save
    from tasaf_payment.models import Paylist, ReturnFeedback
    post_save.connect(_on_paylist_saved, sender=Paylist, dispatch_uid='tasaf_closure_paylist')
    post_save.connect(_on_feedback_saved, sender=ReturnFeedback, dispatch_uid='tasaf_closure_feedback')
