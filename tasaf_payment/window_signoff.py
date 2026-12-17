"""A payment window signed once: the PCT Manager submits the window, the four signers approve its frozen
payees, the Disbursement Manager re-checks and releases the batches, the E-Payment Officer submits them.
A window has one main sign-off and at most `window_topups_max` top-ups."""
import json
import logging

from django.core.cache import cache
from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Q, Sum
from django.db.models.expressions import RawSQL
from django.utils.translation import gettext as _

from tasaf_payment.disbursement import DisbursementService, _now, describe, latest_request, live_items, new_code

logger = logging.getLogger(__name__)

KIND_KEY = 'window_kind'
MAIN, TOPUP = 'MAIN', 'TOPUP'
HELD, DROPPED, REMOVED = 'held_by_signer', 'dropped_at_release', 'removed_from_disbursement'
# A payroll of the window with nothing to add is skipped; any other error stops the submission.
NOTHING_TO_ADD = ('tasaf_payment.error.no_accepted_benefits', 'tasaf_payment.error.benefits_already_on_paylists',
                  'tasaf_payment.error.no_eligible_accounts', 'tasaf_payment.error.paa_all_held')
# Set while a window's Submit for sign-off runs; expires if the worker dies mid-run.
SUBMITTING, SUBMITTING_SECONDS = 'tasaf_payment:window_submitting:{}', 3600
SENT_STATUSES = ('SUBMITTED', 'RECEIVED', 'ACCEPTED', 'SENT_TO_BANK', 'ACCEPTED_BY_BANK', 'PROCESSED_BY_BANK',
                 'REJECTED', 'CLOSED')


def packages(payment_cycle_id):
    from tasaf_payment.models import Disbursement, DisbursementStatus
    return (Disbursement.objects.filter(payment_cycle_id=payment_cycle_id, is_deleted=False,
                                        json_ext__has_key=KIND_KEY)
            .exclude(status=DisbursementStatus.CANCELLED))


def next_kind(payment_cycle_id):
    """(MAIN or TOPUP, None), or (None, error) while a sign-off is open or the top-ups are used."""
    from tasaf_payment.apps import TasafPaymentConfig
    from tasaf_payment.models import DisbursementStatus
    statuses = list(packages(payment_cycle_id).values_list('status', flat=True))
    if any(s in (DisbursementStatus.PENDING_APPROVAL, DisbursementStatus.RETURNED) for s in statuses):
        return None, 'tasaf_payment.error.window_signoff_open'
    if len(statuses) > int(TasafPaymentConfig.window_topups_max or 0):
        return None, 'tasaf_payment.error.window_topups_used'
    return (TOPUP if statuses else MAIN), None


def window_payrolls(payment_cycle_id):
    from payroll.models import Payroll
    from tasaf_payment.services import PaylistService
    return list(Payroll.objects.filter(payment_cycle_id=payment_cycle_id, is_deleted=False,
                                       status__in=PaylistService.ALLOWED_PAYROLL_STATUSES)
                .order_by('date_created').values_list('id', flat=True))


def note_sql(key, value):
    """json_ext with {key: value} merged in, for a bulk UPDATE (paylist items have no per-row history)."""
    from tasaf_payment.models import PaylistItem
    column = PaylistItem._meta.get_field('json_ext').column
    return RawSQL(f"""COALESCE("{column}", '{{}}'::jsonb) || %s::jsonb""", [json.dumps({key: value})])


def close_empty_paylists(disbursement, user):
    from tasaf_payment.models import PaylistStatus
    for paylist in disbursement.paylists.filter(is_deleted=False, status=PaylistStatus.PENDING_APPROVAL).exclude(
            items__is_deleted=False):
        paylist.status = PaylistStatus.REJECTED_AT_APPROVAL
        paylist.save(user=user)


def signed_snapshot(disbursement):
    row = live_items(disbursement).aggregate(payees=Count('id'), amount=Sum('amount'))
    return {'payees': row['payees'] or 0, 'amount': str(row['amount'] or 0)}


def hold_roles():
    from tasaf_payment.apps import TasafPaymentConfig
    return set(TasafPaymentConfig.disbursement_hold_roles or ())


class WindowSignoffService:
    def __init__(self, user):
        self.user = user

    def prepare(self, payment_cycle_id):
        """Every approved payroll of the window into one disbursement of frozen paylists, sent for signing."""
        from tasaf_payment.closure import is_closed
        if is_closed(payment_cycle_id):
            return {'success': False, 'error': _("tasaf_payment.error.cycle_closed")}
        key = SUBMITTING.format(payment_cycle_id)
        if not cache.add(key, getattr(self.user, 'username', ''), SUBMITTING_SECONDS):
            return {'success': False, 'error': _("tasaf_payment.error.window_submission_running")}
        try:
            return self._prepare(payment_cycle_id)
        finally:
            cache.delete(key)

    def _prepare(self, payment_cycle_id):
        from payment_cycle.models import PaymentCycle
        from tasaf_payment.models import Disbursement
        from tasaf_payment.services import ALL_BATCH_TYPES, PaylistService

        with transaction.atomic():
            # One submission per window at a time.
            if not PaymentCycle.objects.select_for_update().filter(id=payment_cycle_id).exists():
                return {'success': False, 'error': _("tasaf_payment.error.cycle_not_found")}
            kind, error = next_kind(payment_cycle_id)
            if error:
                return {'success': False, 'error': _(error)}
            payrolls = window_payrolls(payment_cycle_id)
            if not payrolls:
                return {'success': False, 'error': _("tasaf_payment.error.window_no_approved_payroll")}
            disbursement = Disbursement(code=new_code(), payment_cycle_id=payment_cycle_id, json_ext={KIND_KEY: kind})
            disbursement.save(user=self.user)
            service, made, all_held = PaylistService(self.user), [], True
            quiet = {_(code) for code in NOTHING_TO_ADD}
            for payroll_id in payrolls:
                result = service.generate_sync(payroll_id, ALL_BATCH_TYPES, payment_cycle_id,
                                               disbursement=disbursement, sign=False)
                if result.get('success'):
                    made.extend(result.get('paylists') or [])
                    continue
                error = str(result.get('error') or result.get('detail') or '')
                if error not in quiet:
                    transaction.set_rollback(True)
                    return {'success': False, 'error': error}
                all_held = all_held and error == _("tasaf_payment.error.paa_all_held")
            if not made:
                transaction.set_rollback(True)
                return {'success': False, 'error': _("tasaf_payment.error.paa_all_held") if all_held
                        else _("tasaf_payment.error.window_nothing_ready")}
            try:
                DisbursementService(self.user).request_signatures(disbursement)
            except ValueError as exc:
                transaction.set_rollback(True)
                return {'success': False, 'error': str(exc)}
        logger.info("window %s: %s sign-off %s, %d paylist(s), by %s", payment_cycle_id, kind, disbursement.code,
                    len(made), self.user.username)
        return {'success': True, 'error': None, 'disbursement_id': str(disbursement.id),
                'disbursement_code': disbursement.code, 'kind': kind, 'paylist_count': len(made),
                'total_items': sum(p['item_count'] for p in made)}

    def _hold_refusal(self, disbursement):
        """None when this user signs the current step and that step's role may hold payees."""
        from approval.services import ApprovalService
        from core.models import Role
        from tasaf_payment.models import DisbursementStatus
        if disbursement.status != DisbursementStatus.PENDING_APPROVAL:
            return _("tasaf_payment.error.disbursement_not_pending")
        req = latest_request(disbursement, ['PENDING'])
        step = req and req.steps.filter(order=req.current_step_order, is_deleted=False).first()
        if not step or ApprovalService(self.user).sign_refusal(req, step) is not None:
            return _("tasaf_payment.error.hold_not_your_step")
        role = Role.objects.filter(id=step.assigned_role_id).values_list('name', flat=True).first()
        if role not in hold_roles():
            return _("tasaf_payment.error.hold_not_allowed_at_step")
        return None

    def hold_options(self, disbursement):
        from tasaf_payment.paa import GB_DISTRICT
        from tasaf_payment.models import PaylistItemStatus
        district = 'payment_account__' + GB_DISTRICT
        rows = (live_items(disbursement).filter(status=PaylistItemStatus.PENDING).order_by()
                .values(district, 'payment_account__group_beneficiary__group__location__parent__parent__name')
                .annotate(payees=Count('id'), amount=Sum('amount')))
        districts = sorted(({'id': r[district], 'payees': r['payees'], 'amount': str(r['amount'] or 0),
                             'name': r['payment_account__group_beneficiary__group__location__parent__parent__name']}
                            for r in rows if r[district]), key=lambda r: r['name'] or '')
        return {'can_hold': self._hold_refusal(disbursement) is None, 'districts': districts}

    def hold(self, disbursement_id, district_ids=None, hhids=None, reason=None):
        """Take named districts or households out of a disbursement being signed; they can join the top-up."""
        from approval.models import ApprovalRequest
        from tasaf_payment.models import Disbursement, PaylistItem, PaylistItemStatus
        from tasaf_payment.paa import GB_DISTRICT
        reason = (reason or '').strip()
        hhids = [h.strip().upper() for h in (hhids or []) if h and h.strip()]
        if not reason:
            return {'success': False, 'error': _("tasaf_payment.error.hold_reason_required")}
        if not district_ids and not hhids:
            return {'success': False, 'error': _("tasaf_payment.error.hold_nothing_named")}
        with transaction.atomic():
            disbursement = Disbursement.objects.select_for_update().filter(id=disbursement_id, is_deleted=False).first()
            if not disbursement:
                return {'success': False, 'error': _("tasaf_payment.error.disbursement_not_found")}
            refusal = self._hold_refusal(disbursement)
            if refusal:
                return {'success': False, 'error': refusal}
            pending = live_items(disbursement).filter(status=PaylistItemStatus.PENDING)
            named = Q()
            if district_ids:
                named |= Q(**{f'payment_account__{GB_DISTRICT}__in': district_ids})
            if hhids:
                named |= Q(payment_account__group_beneficiary__group__code__in=hhids)
            target = pending.filter(named)
            row = target.aggregate(payees=Count('id'), amount=Sum('amount'))
            if not row['payees']:
                return {'success': False, 'error': _("tasaf_payment.error.hold_no_payees")}
            if row['payees'] == pending.count():
                return {'success': False, 'error': _("tasaf_payment.error.hold_everything")}
            req = latest_request(disbursement, ['PENDING'])
            step = req.steps.filter(order=req.current_step_order, is_deleted=False).first()
            note = {'by': self.user.username, 'step': step.label, 'reason': reason, 'at': _now().isoformat()}
            PaylistItem.objects.filter(id__in=target.values('id')).update(
                is_deleted=True, json_ext=note_sql(HELD, note))
            close_empty_paylists(disbursement, self.user)
            holds = list((disbursement.json_ext or {}).get('holds') or [])
            holds.append({**note, 'districts': list(district_ids or []), 'hhids': hhids,
                          'payees': row['payees'], 'amount': str(row['amount'] or 0)})
            disbursement.json_ext = {**(disbursement.json_ext or {}), 'holds': holds}
            disbursement.save(user=self.user)
            ApprovalRequest.objects.filter(id=req.id).update(summary=describe(disbursement))
        logger.info("disbursement %s: %d payee(s) held by %s", disbursement.code, row['payees'], self.user.username)
        return {'success': True, 'error': None, 'held': row['payees']}

    def release(self, disbursement_id):
        """Re-check a signed disbursement, drop (never replace) payees no longer eligible, and approve its
        paylists for the E-Payment Officer."""
        from payroll.models import BenefitConsumptionStatus
        from tasaf_payment.events import emit_disbursement_event
        from tasaf_payment.models import (
            Disbursement, DisbursementStatus, PaylistItem, PaylistItemStatus, PaylistStatus,
        )
        from tasaf_payment.services import eligible_accounts
        with transaction.atomic():
            disbursement = Disbursement.objects.select_for_update().filter(id=disbursement_id, is_deleted=False).first()
            if not disbursement:
                return {'success': False, 'error': _("tasaf_payment.error.disbursement_not_found")}
            if disbursement.status != DisbursementStatus.APPROVED:
                return {'success': False, 'error': _("tasaf_payment.error.disbursement_not_signed")}
            waiting = live_items(disbursement).filter(status=PaylistItemStatus.PENDING,
                                                      paylist__status=PaylistStatus.PENDING_APPROVAL)
            now, dropped = _now(), {}
            checks = (
                ('BENEFIT_NOT_ACCEPTED', ~Q(benefit_consumption__status=BenefitConsumptionStatus.ACCEPTED)
                 | Q(benefit_consumption__is_deleted=True)),
                ('ACCOUNT_NOT_ELIGIBLE', ~Exists(eligible_accounts().filter(id=OuterRef('payment_account_id')))),
            )
            for code, rule in checks:
                ids = waiting.filter(is_deleted=False).filter(rule).values('id')
                count = PaylistItem.objects.filter(id__in=ids).update(
                    is_deleted=True, json_ext=note_sql(DROPPED, {'reason': code, 'by': self.user.username,
                                                                 'at': now.isoformat()}))
                if count:
                    dropped[code] = count
            close_empty_paylists(disbursement, self.user)
            released = 0
            for paylist in disbursement.paylists.filter(is_deleted=False, status=PaylistStatus.PENDING_APPROVAL):
                paylist.status = PaylistStatus.APPROVED
                paylist.approved_at = now
                paylist.json_ext = {**(paylist.json_ext or {}), 'released_by': str(self.user.id),
                                    'released_by_name': self.user.username}
                paylist.save(user=self.user)
                released += 1
            sent = live_items(disbursement).aggregate(payees=Count('id'), amount=Sum('amount'))
            disbursement.status = DisbursementStatus.RELEASED
            disbursement.json_ext = {**(disbursement.json_ext or {}), 'released': {
                'by': self.user.username, 'at': now.isoformat(), 'paylists': released, 'dropped': dropped,
                'payees': sent['payees'] or 0, 'amount': str(sent['amount'] or 0)}}
            disbursement.save(user=self.user)
            emit_disbursement_event(disbursement, 'released', paylists=released)
        logger.info("disbursement %s released by %s: %d paylist(s), dropped %s", disbursement.code,
                    self.user.username, released, dropped or 'none')
        return {'success': True, 'error': None, 'paylists': released, 'dropped': dropped}


def summary(payment_cycle_id):
    """Each sign-off of the window: signed = sent + waiting + dropped at release; held and removed apart."""
    from tasaf_payment.models import Disbursement, PaylistItem, PaylistStatus
    disbursements = list(Disbursement.objects.filter(payment_cycle_id=payment_cycle_id, is_deleted=False)
                         .order_by('date_created').values('id', 'code', 'status', 'json_ext'))
    if not disbursements:
        return []
    live = Q(is_deleted=False)
    out = Q(paylist__status__in=SENT_STATUSES)

    def count_sum(name, q):
        return {f'{name}_payees': Count('id', filter=q), f'{name}_amount': Sum('amount', filter=q)}

    rows = {r['paylist__disbursement_id']: r for r in (
        PaylistItem.objects.filter(paylist__disbursement_id__in=[d['id'] for d in disbursements],
                                   paylist__is_deleted=False)
        .order_by().values('paylist__disbursement_id')
        .annotate(**count_sum('live', live), **count_sum('sent', live & out),
                  **count_sum('waiting', live & Q(paylist__status=PaylistStatus.APPROVED)),
                  **count_sum('held', Q(json_ext__has_key=HELD)),
                  **count_sum('dropped', Q(json_ext__has_key=DROPPED)),
                  **count_sum('removed', Q(json_ext__has_key=REMOVED))))}
    result = []
    for d in disbursements:
        ext, r = d['json_ext'] or {}, rows.get(d['id'], {})

        def pair(name):
            return {'payees': r.get(f'{name}_payees') or 0, 'amount': str(r.get(f'{name}_amount') or 0)}
        result.append({'id': str(d['id']), 'code': d['code'], 'status': d['status'],
                       'kind': ext.get(KIND_KEY), 'signed': ext.get('signed'), 'in_package': pair('live'),
                       'sent': pair('sent'), 'waiting_submit': pair('waiting'), 'held': pair('held'),
                       'dropped': pair('dropped'), 'removed': pair('removed'),
                       'dropped_reasons': (ext.get('released') or {}).get('dropped') or {}})
    return result


def windows_to_sign(user, counts=True):
    """Windows with approved payrolls and payees not yet on a paylist, each with what it would submit next.
    counts=False: the same windows without their counts (None), so the page can show them at once."""
    from tasaf_payment.services import PaylistService
    service = PaylistService(user)
    windows = {}
    for payroll in (service.payrolls_to_generate() if counts else service.payrolls_with_payees_left()):
        cycle_id = payroll['payment_cycle_id']
        if not cycle_id:
            continue
        window = windows.setdefault(cycle_id, {
            'payment_cycle_id': cycle_id, 'code': payroll['payment_cycle_code'], 'start_date': payroll['start_date'],
            'end_date': payroll['end_date'], 'payrolls': [], 'ready': None, 'payees_left': None, 'amount_left': None})
        window['payrolls'].append({k: payroll.get(k) for k in ('id', 'name', 'channel', 'ready', 'payees_left',
                                                               'amount_left')})
        if counts:
            window['ready'] = (window['ready'] or 0) + payroll['ready']
            window['payees_left'] = (window['payees_left'] or 0) + payroll['payees_left']
            window['amount_left'] = (window['amount_left'] or 0) + float(payroll['amount_left'] or 0)
    running = cache.get_many([SUBMITTING.format(i) for i in windows])
    for window in windows.values():
        kind, error = next_kind(window['payment_cycle_id'])
        if SUBMITTING.format(window['payment_cycle_id']) in running:
            error = 'tasaf_payment.error.window_submission_running'
        window.update(next=kind, blocked=error)
    return list(windows.values())


def awaiting_release():
    """Signed disbursements with batches the Disbursement Manager has not released yet."""
    from tasaf_payment.models import Disbursement, DisbursementStatus, Paylist, PaylistStatus
    unreleased = Paylist.objects.filter(disbursement_id=OuterRef('id'), is_deleted=False,
                                        status=PaylistStatus.PENDING_APPROVAL)
    rows = (Disbursement.objects.filter(status=DisbursementStatus.APPROVED, is_deleted=False)
            .filter(Exists(unreleased)).order_by('approved_at')
            .values('id', 'code', 'json_ext', 'approved_at', 'payment_cycle__code', 'payroll__name'))
    return [{'id': str(d['id']), 'code': d['code'], 'kind': (d['json_ext'] or {}).get(KIND_KEY),
             'window': d['payment_cycle__code'], 'payroll': d['payroll__name'],
             'approved_at': d['approved_at'].isoformat() if d['approved_at'] else None,
             'signed': (d['json_ext'] or {}).get('signed')} for d in rows]
