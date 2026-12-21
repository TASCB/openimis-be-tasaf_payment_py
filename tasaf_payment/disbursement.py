import logging
import re
import uuid
from datetime import datetime, timezone

from django.db import transaction
from django.db.models import Count, Sum
from django.utils.translation import gettext as _

logger = logging.getLogger(__name__)

DOMAIN = 'tasaf_payment.Disbursement'
# Last step of the sign-off flow: its approval is the Disbursement Manager's release.
RELEASE_STEP = 'RELEASE'
OPEN_REQUEST = ('PENDING', 'RETURNED')
MAX_REMOVE = 5000


def flow_code():
    from tasaf_payment.apps import TasafPaymentConfig
    return TasafPaymentConfig.disbursement_approval_flow or 'DISBURSEMENT_APPROVAL'


def new_code():
    return f"DSB-{datetime.now():%Y%m%d}-{uuid.uuid4().hex[:6].upper()}"


def latest_request(disbursement, statuses=None):
    from approval.models import ApprovalRequest
    qs = ApprovalRequest.objects.filter(object_id=str(disbursement.id), flow__domain=DOMAIN, is_deleted=False)
    if statuses:
        qs = qs.filter(status__in=statuses)
    return qs.select_related('flow').order_by('-date_created').first()


HHID_IN_TEXT = re.compile(r'P3-\d{9}-\d{8}', re.I)
NAMED, DUPLICATE_HOUSEHOLD, SHARED_ACCOUNT = 'NAMED_BY_SIGNER', 'DUPLICATE_HOUSEHOLD', 'SHARED_ACCOUNT'


def flagged_payees(disbursement):
    """Pending payees a returned disbursement should drop: households the signer named in the comment,
    a household's second and later rows, and accounts shared by different households."""
    from tasaf_payment.models import PaylistItemStatus
    comment = ((disbursement.json_ext or {}).get('returned') or {}).get('comment') or ''
    named = {h.upper() for h in HHID_IN_TEXT.findall(comment)}
    rows = list(live_items(disbursement).filter(status=PaylistItemStatus.PENDING).order_by('id').values_list(
        'id', 'amount', 'payment_account__account_number', 'payment_account__fsp_name',
        'payment_account__group_beneficiary__group__code'))
    first_of_household, households_per_account = {}, {}
    for item_id, _amount, account, _fsp, hhid in rows:
        if hhid:
            first_of_household.setdefault(hhid, item_id)
        households_per_account.setdefault(account, set()).add(hhid or '')
    out = []
    for item_id, amount, account, fsp, hhid in rows:
        hhid = hhid or ''
        reasons = []
        if hhid.upper() in named:
            reasons.append(NAMED)
        if hhid and first_of_household[hhid] != item_id:
            reasons.append(DUPLICATE_HOUSEHOLD)
        if len(households_per_account[account]) > 1:
            reasons.append(SHARED_ACCOUNT)
        if reasons:
            out.append({'uuid': str(item_id), 'hhid': hhid, 'account': account, 'fsp': fsp, 'amount': str(amount),
                        'reasons': reasons})
    return out


def live_items(disbursement):
    from tasaf_payment.models import PaylistItem, PaylistItemStatus
    return (PaylistItem.objects.filter(paylist__disbursement=disbursement, paylist__is_deleted=False,
                                       is_deleted=False)
            .exclude(status=PaylistItemStatus.WITHDRAWN))


def totals(disbursement):
    rows = (live_items(disbursement)
            .values('paylist__batch_type', 'payment_account__fsp_name')
            .annotate(payees=Count('id'), amount=Sum('amount'), charges=Sum('charge_amount'))
            .order_by('paylist__batch_type', 'payment_account__fsp_name'))
    by_type, by_fsp = {}, []
    for r in rows:
        amount, charges = float(r['amount'] or 0), float(r['charges'] or 0)
        kind = r['paylist__batch_type']
        t = by_type.setdefault(kind, {'payees': 0, 'amount': 0.0, 'charges': 0.0})
        t['payees'] += r['payees']
        t['amount'] += amount
        t['charges'] += charges
        by_fsp.append({'batch_type': kind, 'fsp': r['payment_account__fsp_name'] or '',
                       'payees': r['payees'], 'amount': amount, 'charges': charges})
    return {
        'paylists': disbursement.paylists.filter(is_deleted=False).count(),
        'payees': sum(t['payees'] for t in by_type.values()),
        'amount': sum(t['amount'] for t in by_type.values()),
        'charges': sum(t['charges'] for t in by_type.values()),
        'by_type': by_type,
        'by_fsp': by_fsp,
    }


def visible_items(disbursement, user):
    from tasaf_payment.apps import TasafPaymentConfig
    from tasaf_payment.scope import ITEM_HOUSEHOLD_LOCATION, scope
    items = live_items(disbursement)
    if (user.has_perms(TasafPaymentConfig.gql_sign_disbursement_perms)
            or user.has_perms(TasafPaymentConfig.gql_release_disbursement_perms)):
        return items
    return scope(items, user, ITEM_HOUSEHOLD_LOCATION)


def report(disbursement, items):
    from tasaf_payment.reports import finish_rows
    from tasaf_payment.services import _jsonable
    from tasaf_payment.summary import item_rows

    by_type = {}
    for (batch_type, code), row in item_rows(items, by=('paylist__batch_type',)).items():
        by_type.setdefault(batch_type, {})[code] = row
    channels = []
    for batch_type in sorted(by_type):
        rows, channel_totals = finish_rows(by_type[batch_type])
        channels.append({'batch_type': batch_type, 'included': channel_totals['items'],
                         'rows': [_jsonable(r) for r in rows], 'totals': _jsonable(channel_totals)})
    payroll, cycle = disbursement.payroll, disbursement.payment_cycle
    return {
        'id': str(disbursement.id),
        'code': disbursement.code,
        'status': disbursement.status,
        'payroll': getattr(payroll, 'name', None),
        'payment_window': getattr(cycle, 'code', None) or getattr(cycle, 'name', None),
        'destination': disbursement.paylists.filter(is_deleted=False).values_list('destination', flat=True).first(),
        'paylists': disbursement.paylists.filter(is_deleted=False).count(),
        'channels': channels,
    }


def describe(disbursement):
    from django.db.models import F
    from django.db.models.functions import Coalesce

    items = live_items(disbursement)
    by_type = {r['paylist__batch_type']: r for r in items.values('paylist__batch_type').annotate(
        payees=Count('id'), paid=Sum(Coalesce(F('net_amount'), F('amount'))), charges=Sum('charge_amount'))}

    def money(value):
        return f"TZS {float(value or 0):,.0f}"

    def channel(batch_type):
        row = by_type.get(batch_type) or {}
        return f"{money(row.get('paid'))} ({row.get('payees', 0):,} payees)"

    households = items.values('payment_account__group_beneficiary__group_id').distinct().count()
    return {
        'Total_Households': f"{households:,}",
        'Total_Bank': channel('BANK'),
        'Total_MNO': channel('MNO'),
        'Total_Withdrawal_Charges': money(sum((r['charges'] or 0) for r in by_type.values())),
        # jsonb sorts keys; the approval page shows them in this order.
        'summary_order': ['Total_Households', 'Total_Bank', 'Total_MNO', 'Total_Withdrawal_Charges'],
    }


def progress(disbursement, user):
    from approval.models import ApprovalDecision
    from approval.services import ApprovalService

    req = latest_request(disbursement)
    if not req:
        return None
    steps = list(req.steps.filter(is_deleted=False).order_by('order'))
    current = next((s for s in steps if s.order == req.current_step_order), None)
    decisions = (ApprovalDecision.objects.filter(step__approval_request=req, is_deleted=False)
                 .select_related('step', 'approver__i_user').order_by('decided_at'))
    signed = [{'step': d.step.order, 'label': d.step.label, 'by': _person(d.approver),
               'at': d.decided_at.isoformat(), 'decision': d.decision, 'comment': d.comment}
              for d in decisions]
    reason = None
    if req.status == 'PENDING':
        reason = ApprovalService(user).sign_refusal(req, current)
    return {'requestId': str(req.id), 'status': req.status, 'total': len(steps),
            'current': req.current_step_order if req.status == 'PENDING' else None,
            'currentLabel': getattr(current, 'label', None) if req.status == 'PENDING' else None,
            'steps': [{'order': s.order, 'label': s.label, 'status': s.status} for s in steps],
            'signed': signed, 'canSign': req.status == 'PENDING' and not reason, 'reason': reason}


def _person(user):
    i_user = getattr(user, 'i_user', None)
    name = ' '.join(filter(None, [getattr(i_user, 'other_names', None), getattr(i_user, 'last_name', None)]))
    return name or getattr(user, 'username', None) or '?'


def _now():
    return datetime.now(tz=timezone.utc)


class DisbursementService:
    def __init__(self, user):
        self.user = user

    def create(self, payroll_id, payment_cycle_id):
        from tasaf_payment.models import Disbursement
        disbursement = Disbursement(code=new_code(), payroll_id=payroll_id, payment_cycle_id=payment_cycle_id,
                                    json_ext={})
        disbursement.save(user=self.user)
        return disbursement

    def request_signatures(self, disbursement):
        from approval.models import ApprovalFlow
        from approval.services import ApprovalService
        from tasaf_payment.models import DisbursementStatus

        from tasaf_payment.closure import require_open
        require_open(disbursement.payment_cycle_id)
        flow = ApprovalFlow.objects.filter(code=flow_code(), is_active=True, is_deleted=False).first()
        steps = (flow.config or {}).get('steps') if flow else None
        if not steps or any(not s.get('assigned_role_id') for s in steps):
            raise ValueError(_("tasaf_payment.error.disbursement_flow_not_ready"))
        res = ApprovalService(self.user).request_approval(disbursement, flow.code, summary=describe(disbursement))
        if not res.get('success'):
            raise ValueError(res.get('message') or _("tasaf_payment.error.disbursement_flow_not_ready"))
        disbursement.status = DisbursementStatus.PENDING_APPROVAL
        disbursement.submitted_at = _now()
        disbursement.save(user=self.user)

    # ---- PCT-M actions on a returned disbursement ------------------------------------------
    def _returned(self, disbursement_id):
        from tasaf_payment.models import Disbursement, DisbursementStatus
        disbursement = (Disbursement.objects.select_for_update()
                        .filter(id=disbursement_id, is_deleted=False).first())
        if not disbursement:
            return None, _("tasaf_payment.error.disbursement_not_found")
        if disbursement.status != DisbursementStatus.RETURNED:
            return None, _("tasaf_payment.error.disbursement_not_returned")
        from tasaf_payment.closure import is_closed
        if is_closed(disbursement.payment_cycle_id):
            return None, _("tasaf_payment.error.cycle_closed")
        return disbursement, None

    def resubmit(self, disbursement_id, item_uuids=None, reason=None):
        from tasaf_payment.models import PaylistItemStatus
        with transaction.atomic():
            disbursement, error = self._returned(disbursement_id)
            if error:
                return {'success': False, 'error': error}
            if item_uuids:
                _removed, error = self._remove(disbursement, item_uuids, reason)
                if error:
                    transaction.set_rollback(True)
                    return {'success': False, 'error': error}
            if not live_items(disbursement).filter(status=PaylistItemStatus.PENDING).exists():
                transaction.set_rollback(True)
                return {'success': False, 'error': _("tasaf_payment.error.disbursement_empty")}
            _close_request(disbursement)
            try:
                self.request_signatures(disbursement)
            except ValueError as exc:
                transaction.set_rollback(True)
                return {'success': False, 'error': str(exc)}
        logger.info("disbursement %s resubmitted by %s", disbursement.code, self.user.username)
        return {'success': True, 'error': None}

    def cancel(self, disbursement_id, reason=None):
        from tasaf_payment.models import DisbursementStatus, PaylistStatus
        with transaction.atomic():
            disbursement, error = self._returned(disbursement_id)
            if error:
                return {'success': False, 'error': error}
            _close_request(disbursement)
            for paylist in disbursement.paylists.filter(is_deleted=False, status=PaylistStatus.PENDING_APPROVAL):
                paylist.status = PaylistStatus.REJECTED_AT_APPROVAL
                paylist.save(user=self.user)
            disbursement.status = DisbursementStatus.CANCELLED
            disbursement.json_ext = {**(disbursement.json_ext or {}),
                                     'cancelled': {'by': self.user.username, 'at': _now().isoformat(),
                                                   'reason': reason or ''}}
            disbursement.save(user=self.user)
        logger.info("disbursement %s cancelled by %s", disbursement.code, self.user.username)
        return {'success': True, 'error': None}

    def remove_payees(self, disbursement_id, item_uuids, reason=None):
        with transaction.atomic():
            disbursement, error = self._returned(disbursement_id)
            if error:
                return {'success': False, 'error': error}
            removed, error = self._remove(disbursement, item_uuids, reason)
            if error:
                return {'success': False, 'error': error}
        return {'success': True, 'error': None, 'removed': removed}

    def _remove(self, disbursement, item_uuids, reason):
        from tasaf_payment.models import PaylistItem, PaylistItemStatus, PaylistStatus
        if len(item_uuids or []) > MAX_REMOVE:
            return 0, _("tasaf_payment.error.too_many_payees_to_remove")
        items = list(PaylistItem.objects.filter(
            id__in=item_uuids or [], paylist__disbursement=disbursement, is_deleted=False,
            status=PaylistItemStatus.PENDING))
        if not items:
            return 0, _("tasaf_payment.error.no_payees_to_remove")
        note = {'removed_from_disbursement': {'by': self.user.username, 'at': _now().isoformat(),
                                              'reason': reason or ''}}
        for item in items:
            item.json_ext = {**(item.json_ext or {}), **note}
            item.is_deleted = True
            item.save(user=self.user)
        for paylist in disbursement.paylists.filter(is_deleted=False, status=PaylistStatus.PENDING_APPROVAL):
            if not paylist.items.filter(is_deleted=False).exists():
                paylist.status = PaylistStatus.REJECTED_AT_APPROVAL
                paylist.save(user=self.user)
        logger.info("disbursement %s: %d payee(s) removed by %s", disbursement.code, len(items), self.user.username)
        return len(items), None


def _close_request(disbursement):
    from approval.models import ApprovalRequest
    ApprovalRequest.objects.filter(object_id=str(disbursement.id), flow__domain=DOMAIN, is_deleted=False,
                                   status='RETURNED').update(status='CANCELLED', completed_at=_now())


# ---- approval-engine adapter --------------------------------------------------------------
def _mark_returned(disbursement, req, user):
    from approval.models import ApprovalDecision
    from tasaf_payment.models import DisbursementStatus

    last = (ApprovalDecision.objects.filter(step__approval_request=req, is_deleted=False)
            .select_related('step', 'approver__i_user').order_by('-decided_at').first())
    disbursement.status = DisbursementStatus.RETURNED
    disbursement.json_ext = {**(disbursement.json_ext or {}), 'returned': {
        'by': _person(last.approver) if last else None, 'step': last.step.label if last else None,
        'comment': last.comment if last else None, 'at': _now().isoformat()}}
    disbursement.save(user=user)
    logger.info("disbursement %s returned to PCT-M", disbursement.code)


def returns(disbursement):
    from approval.models import ApprovalDecision
    rows = (ApprovalDecision.objects
            .filter(step__approval_request__object_id=str(disbursement.id),
                    step__approval_request__flow__domain=DOMAIN, decision__in=('REJECTED', 'RETURNED'),
                    is_deleted=False)
            .select_related('step', 'approver__i_user').order_by('decided_at'))
    return [{'decision': d.decision, 'step': d.step.label or d.step.code, 'by': _person(d.approver),
             'at': d.decided_at.isoformat() if d.decided_at else None, 'comment': d.comment or ''} for d in rows]


def _load(request_id):
    from approval.models import ApprovalRequest
    from tasaf_payment.models import Disbursement
    req = ApprovalRequest.objects.filter(id=request_id).select_related('flow').first()
    if not req or req.flow.domain != DOMAIN:
        return None, None
    return req, Disbursement.objects.filter(id=req.object_id, is_deleted=False).first()


def on_approval_finalized(**kwargs):
    released_by = None
    try:
        data = (kwargs.get('result') or {}).get('data') or {}
        if data.get('domain') != DOMAIN:
            return
        from tasaf_payment.models import DisbursementStatus, PaylistStatus
        from tasaf_payment.services import inbound_audit_user

        req, disbursement = _load(data.get('id'))
        if not disbursement or disbursement.status != DisbursementStatus.PENDING_APPROVAL:
            return
        user = getattr(kwargs.get('cls_'), 'user', None) or inbound_audit_user(disbursement)
        decision = data.get('decision')
        if decision == 'APPROVED':
            from tasaf_payment.events import emit_disbursement_event
            from tasaf_payment.window_signoff import signed_snapshot
            disbursement.status = DisbursementStatus.APPROVED
            disbursement.approved_at = _now()
            disbursement.json_ext = {**(disbursement.json_ext or {}), 'signed': signed_snapshot(disbursement)}
            disbursement.save(user=user)
            last = req.steps.filter(is_deleted=False).order_by('-order').values_list('code', flat=True).first()
            if last == RELEASE_STEP:
                released_by = user
            else:
                # Requested before the release step: released from the Paylists page.
                paylists = disbursement.paylists.filter(is_deleted=False,
                                                        status=PaylistStatus.PENDING_APPROVAL).count()
                emit_disbursement_event(disbursement, 'approved', paylists=paylists)
                logger.info("disbursement %s signed; waiting for release", disbursement.code)
        elif decision in ('REJECTED', 'CANCELLED'):
            _mark_returned(disbursement, req, user)
    except Exception as exc:
        logger.error("tasaf_payment disbursement adapter failed", exc_info=exc)
        return [str(exc)]
    if released_by is not None:
        from tasaf_payment.window_signoff import WindowSignoffService
        result = WindowSignoffService(released_by).release(disbursement.id)
        if not result.get('success'):
            # Raised so the approval engine rolls the decision back and the step stays open.
            raise ValueError(result.get('error'))


def on_returned_for_correction(**kwargs):
    try:
        result = kwargs.get('result') or {}
        data = result.get('data') or {}
        if not result.get('success') or data.get('status') != 'RETURNED':
            return
        from tasaf_payment.models import DisbursementStatus
        from tasaf_payment.services import inbound_audit_user
        req, disbursement = _load(data.get('id'))
        if disbursement and disbursement.status == DisbursementStatus.PENDING_APPROVAL:
            user = getattr(kwargs.get('cls_'), 'user', None) or inbound_audit_user(disbursement)
            _mark_returned(disbursement, req, user)
    except Exception as exc:
        logger.error("tasaf_payment disbursement return hook failed", exc_info=exc)
        return [str(exc)]
