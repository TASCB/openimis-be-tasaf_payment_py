import hashlib
import logging
import re
from datetime import datetime, timezone

from django.db import transaction
from django.db.models import Count

from tasaf_payment.models import (
    UNAPPLIED_ACTION_KEY, PaylistItem, PaylistItemStatus, UnappliedAction,
)

logger = logging.getLogger(__name__)

MAX_ID = 16
RESEND_ACTIONS = (UnappliedAction.REPAY, UnappliedAction.CASE)
PROVIDER_CHANGED = 'PROVIDER_CHANGED'


def provider_code(account):
    from tasaf_payment.charges import ChargeError, resolve_fsp_code
    if account is None:
        return None
    try:
        return resolve_fsp_code(account.fsp_name)
    except ChargeError:
        return (account.fsp_name or '').strip().upper() or None


# ── endToEndId ──────────────────────────────────────────────────────────────

def _sent_counts(benefit_ids):
    rows = (PaylistItem.objects.filter(benefit_consumption_id__in=benefit_ids, is_deleted=False,
                                       paylist__is_deleted=False, paylist__muse_msg_id__isnull=False)
            .exclude(paylist__muse_msg_id='')
            .values('benefit_consumption_id').annotate(n=Count('id')))
    return {r['benefit_consumption_id']: r['n'] for r in rows}


def _taken(candidates):
    from payroll.models import BenefitConsumption
    used = set(PaylistItem.objects.filter(end_to_end_id__in=candidates).values_list('end_to_end_id', flat=True))
    used |= set(BenefitConsumption.objects.filter(code__in=candidates).values_list('code', flat=True))
    return used


def end_to_end_suffix():
    from tasaf_payment.apps import TasafPaymentConfig
    suffix = str(TasafPaymentConfig.muse_end_to_end_suffix or '').strip()
    return suffix if re.fullmatch(r'[0-9A-Za-z]{1,4}', suffix) else ''


def _compact(code, room):
    """A code too long for MUSE, shortened without cutting it: its first two characters and a hash of
    the whole code, so two benefits never share an id the way two cut-off codes can."""
    digest = int(hashlib.sha1(code.encode()).hexdigest(), 16)
    letters = ''
    while digest:
        digest, rest = divmod(digest, 36)
        letters += '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ'[rest]
    return (re.sub(r'[^0-9A-Za-z]', '', code)[:2] + letters)[:room]


def _with_tail(code, tail):
    room = MAX_ID - len(tail)
    return f"{code if len(code) <= room else _compact(code, room)}{tail}"


def new_id(code, attempt):
    return _with_tail(code, f"R{attempt}{end_to_end_suffix()}")


def _fresh_id(code, taken):
    suffix = end_to_end_suffix()
    candidate, n = _with_tail(code, suffix), 0
    while candidate in taken:
        n += 1
        candidate = _with_tail(code, f"D{n}{suffix}")
    taken.add(candidate)
    return candidate


def renumber(item, taken=None):
    """A new endtoEndId for a payee MUSE already knows (test servers, muse_end_to_end_suffix set)."""
    code = item.benefit_consumption.code
    if taken is None:
        taken = _taken([_with_tail(code, end_to_end_suffix())] +
                       [_with_tail(code, f"D{n}{end_to_end_suffix()}") for n in range(1, 20)])
        taken.add(item.end_to_end_id or code)
    item.end_to_end_id = _fresh_id(code, taken)
    return item.end_to_end_id


def stamp_suffixed_ids(paylist):
    """Give every payee without a stored endtoEndId one with the suffix, before a first send or a
    re-send of a paylist MUSE rejected. Nothing happens when no suffix is set."""
    from tasaf_payment.muse.message import payable_items
    if not end_to_end_suffix():
        return 0
    items = list(payable_items(paylist).filter(end_to_end_id__isnull=True).select_related('benefit_consumption'))
    items = [i for i in items if i.benefit_consumption_id]
    if not items:
        return 0
    codes = [i.benefit_consumption.code for i in items]
    taken = _taken([_with_tail(c, end_to_end_suffix()) for c in codes])
    for item in items:
        item.end_to_end_id = _fresh_id(item.benefit_consumption.code, taken)
    PaylistItem.objects.bulk_update(items, ['end_to_end_id'], batch_size=2000)
    return len(items)


def assign_end_to_end_ids(items):
    benefits = [i.benefit_consumption for i in items if i.benefit_consumption_id]
    sent = _sent_counts([b.id for b in benefits])
    wanted = {}
    for item in items:
        benefit = item.benefit_consumption
        if benefit is None:
            continue
        n = sent.get(benefit.id, 0)
        wanted[item] = (benefit.code, n + 1) if n else (benefit.code, None)
    suffix = end_to_end_suffix()
    taken = _taken([new_id(code, a) if a else _with_tail(code, suffix) for code, a in wanted.values()
                    if a or suffix])
    for item, (code, attempt) in wanted.items():
        if attempt is None:
            item.end_to_end_id = _fresh_id(code, taken) if suffix else _with_tail(code, '')
            continue
        candidate = new_id(code, attempt)
        while candidate in taken:
            attempt += 1
            candidate = new_id(code, attempt)
        taken.add(candidate)
        item.end_to_end_id = candidate


# ── Which payments are unapplied re-sends ───────────────────────────────────

def resend_origins(benefit_ids):
    items = (PaylistItem.objects.filter(benefit_consumption_id__in=benefit_ids, is_deleted=False,
                                        status=PaylistItemStatus.UNAPPLIED,
                                        **{f'json_ext__{UNAPPLIED_ACTION_KEY}__action__in': list(RESEND_ACTIONS)})
             .select_related('benefit_consumption', 'payment_account').order_by('date_created'))
    return {item.benefit_consumption_id: item for item in items}


def original_end_to_end_id(item):
    from tasaf_payment.muse.message import end_to_end_id
    return end_to_end_id(item)


# ── Provider rule ───────────────────────────────────────────────────────────

def provider_changed(item, account=None):
    decision = (item.json_ext or {}).get(UNAPPLIED_ACTION_KEY) or {}
    before = decision.get('provider')
    return bool(before) and provider_code(account or item.payment_account) != before


def apply_provider_change(account, user):
    changed = []
    items = PaylistItem.objects.filter(
        payment_account_id=account.id, is_deleted=False, status=PaylistItemStatus.UNAPPLIED,
        **{f'json_ext__{UNAPPLIED_ACTION_KEY}__action__in': list(RESEND_ACTIONS)})
    for item in items.select_related('payment_account'):
        if not provider_changed(item, account):
            continue
        ext = dict(item.json_ext or {})
        ext[UNAPPLIED_ACTION_KEY] = {**ext[UNAPPLIED_ACTION_KEY], 'action': UnappliedAction.WITHDRAW,
                                     'auto': PROVIDER_CHANGED, 'changed_by': getattr(user, 'username', None),
                                     'changed_at': datetime.now(tz=timezone.utc).isoformat(),
                                     'new_provider': provider_code(account)}
        item.json_ext = ext
        item.save(user=user)
        changed.append(item)
        logger.info("Unapplied payment %s withdrawn: provider changed to %s", item.uuid, provider_code(account))
    if changed:
        from tasaf_payment.carryover import suspend_if_withdrawn_twice

        def suspend():
            for item in changed:
                suspend_if_withdrawn_twice(item, user)
        transaction.on_commit(suspend)
    return changed


# ── Submit guard ────────────────────────────────────────────────────────────

def resend_mismatches(paylist):
    from tasaf_payment.muse.message import end_to_end_id
    items = list(paylist.items.filter(is_deleted=False, status=PaylistItemStatus.PENDING)
                 .select_related('payment_account', 'benefit_consumption'))
    originals = {}
    org_ids = {i.org_end_to_end_id for i in items if i.org_end_to_end_id}
    for original in (PaylistItem.objects.filter(status=PaylistItemStatus.UNAPPLIED, is_deleted=False)
                     .filter(benefit_consumption_id__in=[i.benefit_consumption_id for i in items])
                     .select_related('payment_account', 'benefit_consumption')):
        key = end_to_end_id(original)
        if key in org_ids:
            originals[key] = original
    bad = []
    for item in items:
        original = originals.get(item.org_end_to_end_id)
        if (original is None or item.amount != original.amount
                or provider_code(item.payment_account) != provider_code(original.payment_account)):
            bad.append(item)
    return bad


# ── Re-send batches from the Unapplied page ─────────────────────────────────

def resend_candidates():
    from tasaf_payment.models import PaymentDestination
    from tasaf_payment.returned import paid_elsewhere_q, repaying_q
    from tasaf_payment.withdrawn_hold import LAPSED_KEY
    return (PaylistItem.objects.filter(
        ~paid_elsewhere_q(), ~repaying_q(), status=PaylistItemStatus.UNAPPLIED,
        is_deleted=False, paylist__is_deleted=False,
        paylist__destination=PaymentDestination.MUSE,
        **{f'json_ext__{UNAPPLIED_ACTION_KEY}__action__in': list(RESEND_ACTIONS)})
        .exclude(json_ext__has_key=LAPSED_KEY))


def resend_preview(user):
    from tasaf_payment.returned import account_cleared
    from tasaf_payment.services import PaylistService

    service = PaylistService(user)
    rows = {}
    for item in resend_candidates().select_related('paylist__payroll', 'paylist__payment_cycle', 'payment_account'):
        paylist = item.paylist
        key = (str(paylist.payroll_id), paylist.batch_type)
        row = rows.get(key)
        if row is None:
            row = rows[key] = {
                'payrollId': key[0], 'payrollName': getattr(paylist.payroll, 'name', None),
                'paymentCycleId': str(paylist.payment_cycle_id) if paylist.payment_cycle_id else None,
                'batchType': paylist.batch_type, 'ready': 0, 'amount': 0.0,
                'waitingAccount': 0, 'blocked': service.payroll_status_error(paylist.payroll_id, resend=True)
                if paylist.payroll_id else 'No payroll'}
        if not account_cleared(item.payment_account):
            row['waitingAccount'] += 1
        else:
            row['ready'] += 1
            row['amount'] += float(item.amount or 0)
    return sorted(rows.values(), key=lambda r: (r['payrollName'] or '', r['batchType']))


GENERATE_ERRORS = {
    'tasaf_payment.error.no_accepted_benefits': "the payroll's benefits are not in status ACCEPTED",
    'tasaf_payment.error.benefits_already_on_paylists': 'these payments are already on an open paylist',
    'tasaf_payment.error.no_eligible_accounts': 'no account is verified and pre-audited',
}


def create_resend_batches(user):
    """One UNAPPLIED paylist per payroll, channel and FSP: a paylist belongs to one payroll."""
    from tasaf_payment.models import PaymentDestination
    from tasaf_payment.services import PaylistService

    service = PaylistService(user)
    made, errors = [], []
    for row in resend_preview(user):
        if not row['ready'] or row['blocked']:
            continue
        result = service.generate_sync(row['payrollId'], row['batchType'], row['paymentCycleId'],
                                       PaymentDestination.MUSE, resends_only=True)
        if result.get('success'):
            made.extend(result.get('paylists') or [])
        else:
            error = str(result.get('error'))
            errors.append(f"{row['payrollName'] or row['payrollId']} {row['batchType']}: {GENERATE_ERRORS.get(error, error)}")
    logger.info("Unapplied re-send batches by %s: %d paylist(s), %d error(s)", user.username, len(made), len(errors))
    return {'paylists': made, 'errors': errors}
