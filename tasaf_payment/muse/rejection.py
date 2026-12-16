import logging
import re
from collections import namedtuple
from datetime import datetime, timezone

from django.db import transaction

from tasaf_payment.muse import message as muse_message
from tasaf_payment.msisdn import normalise
from tasaf_payment.unapplied import end_to_end_suffix, renumber

logger = logging.getLogger(__name__)

DATA, TRANSIENT, UNKNOWN, DUPLICATE = 'DATA', 'TRANSIENT', 'UNKNOWN', 'DUPLICATE'
WITHDRAWN, KEPT, NEEDS_REVIEW = 'WITHDRAWN', 'KEPT', 'NEEDS_REVIEW'

ENTRY_RE = re.compile(
    r'\s*(?P<reason>.+?)\.?\s+for\s+(?P<account>(?=[0-9A-Za-z]*\d)[0-9A-Za-z]{6,35})\s*(?:,|$)')

# "Mobile number 2556… is not valid for mobile operator VODACOM"
INLINE_MSISDN_RE = re.compile(r'(?<![0-9A-Za-z])(?:255|0)[67]\d{8}(?![0-9A-Za-z])')

# "A record with end to end id of XP1111531004939 already exist in MUSE": names the payee, not the account.
DUPLICATE_RE = re.compile(r'end\s+to\s+end\s+id\s+(?:of\s+)?(?P<e2e>[0-9A-Za-z]{6,35})\s+already\s+exists?\b', re.I)

Failure = namedtuple('Failure', 'reason account')


class DuplicateFailure(Failure):
    """`account` holds the payee's end-to-end id."""
    __slots__ = ()


def parse(status_desc):
    text = (status_desc or '').strip()
    failures, pos = [], 0
    while pos < len(text):
        match = ENTRY_RE.match(text, pos)
        if not match:
            break
        failures.append(Failure(match['reason'].strip(), match['account']))
        pos = match.end()
    unread = []
    for chunk in (c.strip() for c in text[pos:].split(', ')):
        duplicate = DUPLICATE_RE.search(chunk)
        if duplicate:
            failures.append(DuplicateFailure(chunk.rstrip('.').strip(), duplicate['e2e']))
            continue
        numbers = INLINE_MSISDN_RE.findall(chunk)
        if len(numbers) == 1:
            failures.append(Failure(chunk.rstrip('.').strip(), numbers[0]))
        elif chunk:
            unread.append(chunk)
    return failures, ', '.join(unread)


def _reason_key(reason):
    return re.sub(r'\s+', ' ', reason or '').strip().rstrip('.').lower()


def classify(reason, classes=None):
    if classes is None:
        from tasaf_payment.apps import TasafPaymentConfig
        classes = TasafPaymentConfig.muse_rejection_reason_classes or {}
    known = {_reason_key(k): str(v).upper() for k, v in classes.items()}
    return known.get(_reason_key(reason), UNKNOWN)


def _account_key(number):
    return normalise(str(number or '')).upper()


def _transient_limit():
    from tasaf_payment.apps import TasafPaymentConfig
    return max(1, int(TasafPaymentConfig.muse_transient_retry_limit or 1))


def decide(failure_class, transient_strikes, limit):
    if failure_class == TRANSIENT and transient_strikes < limit:
        return KEPT
    return WITHDRAWN


def handle_batch_rejection(paylist, status_desc):
    from tasaf_payment.models import PaylistItemStatus
    from tasaf_payment.services import inbound_audit_user

    failures, leftover = parse(status_desc)
    user = inbound_audit_user(paylist)
    pending = list(paylist.items.filter(is_deleted=False, status=PaylistItemStatus.PENDING)
                   .select_related('payment_account__group_beneficiary__group', 'benefit_consumption'))
    by_account, by_e2e = {}, {}
    for item in pending:
        by_account.setdefault(_account_key(item.payment_account.account_number), []).append(item)
    if any(isinstance(f, DuplicateFailure) for f in failures):
        for item in pending:
            by_e2e.setdefault(muse_message.end_to_end_id(item).upper(), []).append(item)

    rows, named = [], set()
    limit = _transient_limit()
    for failure in failures:
        if isinstance(failure, DuplicateFailure):
            failure_class = DUPLICATE
            matches = by_e2e.get(failure.account.upper(), [])
            account = matches[0].payment_account.account_number if len(matches) == 1 else failure.account
            row = {'account': account, 'end_to_end_id': failure.account, 'reason': failure.reason,
                   'class': failure_class}
        else:
            failure_class = classify(failure.reason)
            matches = by_account.get(_account_key(failure.account), [])
            row = {'account': failure.account, 'reason': failure.reason, 'class': failure_class}
        if len(matches) != 1:
            row['action'] = NEEDS_REVIEW
            row['note'] = ('not a pending payee on this paylist' if not matches
                           else f'{len(matches)} payees on this paylist share this account')
            rows.append(row)
            continue
        item = matches[0]
        named.add(item.id)
        row['item'] = str(item.uuid)
        row['account_uuid'] = str(item.payment_account_id)
        strikes = int((item.json_ext or {}).get('muse_transient_strikes') or 0)
        if failure_class == TRANSIENT:
            strikes += 1
        row['action'] = decide(failure_class, strikes, limit)
        if failure_class == DUPLICATE and end_to_end_suffix():
            row['action'] = KEPT
            row['new_end_to_end_id'] = renumber(item)
            item.save(user=user)
        elif row['action'] == KEPT:
            _set_strikes(item, strikes, user)
        else:
            row['follow_up'] = withdraw_item(item, failure.reason, failure_class, paylist, user)
        rows.append(row)

    for item in pending:
        if item.id not in named and (item.json_ext or {}).get('muse_transient_strikes'):
            _set_strikes(item, 0, user)

    record = {
        'attempt': muse_message.attempt(paylist),
        'msg_id': paylist.muse_msg_id,
        'at': datetime.now(tz=timezone.utc).isoformat(),
        'status_desc': status_desc,
        'unparsed': leftover or None,
        'payees': rows,
        'withdrawn': sum(1 for r in rows if r['action'] == WITHDRAWN),
        'kept': sum(1 for r in rows if r['action'] == KEPT),
        'needs_review': sum(1 for r in rows if r['action'] == NEEDS_REVIEW) + (1 if leftover else 0),
    }
    ext = dict(paylist.json_ext or {})
    ext['muse_rejections'] = [*(ext.get('muse_rejections') or []), record]
    paylist.json_ext = ext
    paylist.save(user=user)

    from tasaf_payment.events import emit_muse_event
    emit_muse_event(paylist, 'payees_withdrawn', withdrawn=record['withdrawn'], kept=record['kept'],
                    needs_review=record['needs_review'], description=status_desc)
    logger.info("MUSE rejection of paylist %s: %d withdrawn, %d kept, %d need review",
                paylist.uuid, record['withdrawn'], record['kept'], record['needs_review'])
    return record


MOVED = 'MOVED'


def move_review_rows(paylist, user, accounts=None):
    """Latest rejection's "need review" payees to Case Management; REJECTED paylists only."""
    from tasaf_payment.models import PaylistItemStatus, PaylistStatus

    if paylist.status != PaylistStatus.REJECTED:
        raise ValueError(f'Paylist is {paylist.status}; payees can be moved only while it is REJECTED')
    ext = dict(paylist.json_ext or {})
    records = list(ext.get('muse_rejections') or [])
    if not records:
        return {'moved': 0, 'not_found': 0}
    record = dict(records[-1])
    wanted = {_account_key(a) for a in accounts} if accounts else None
    items = {}
    for item in paylist.items.filter(is_deleted=False).select_related('payment_account__group_beneficiary__group'):
        items.setdefault(_account_key(item.payment_account.account_number), []).append(item)

    moved = not_found = 0
    rows = []
    for row in record.get('payees') or []:
        key = _account_key(row.get('account'))
        if row.get('action') != NEEDS_REVIEW or (wanted is not None and key not in wanted):
            rows.append(row)
            continue
        matches = items.get(key, [])
        if not matches:
            not_found += 1
            rows.append({**row, 'note': 'not a payee on this paylist; nothing to move'})
            continue
        row = {**row, 'action': MOVED, 'note': 'moved to Case Management by hand'}
        with transaction.atomic():
            for item in matches:
                if item.status == PaylistItemStatus.PENDING:
                    row['follow_up'] = withdraw_item(item, row.get('reason') or 'Rejected by MUSE',
                                                     DATA, paylist, user)
                elif not (item.json_ext or {}).get('follow_up_id'):
                    row['follow_up'] = _open_follow_up(item, row.get('reason') or 'Rejected by MUSE', paylist, user)
        row['item'] = str(matches[0].uuid)
        row['account_uuid'] = str(matches[0].payment_account_id)
        rows.append(row)
        moved += 1

    record['payees'] = rows
    record['moved'] = int(record.get('moved') or 0) + moved
    record['needs_review'] = max(0, int(record.get('needs_review') or 0) - moved)
    records[-1] = record
    ext['muse_rejections'] = records
    paylist.json_ext = ext
    paylist.save(user=user)
    logger.info("Paylist %s: %d need-review payee(s) moved to Case Management, %d not found",
                paylist.uuid, moved, not_found)
    return {'moved': moved, 'not_found': not_found}


def _set_strikes(item, strikes, user):
    ext = dict(item.json_ext or {})
    if strikes:
        ext['muse_transient_strikes'] = strikes
    else:
        ext.pop('muse_transient_strikes', None)
    item.json_ext = ext
    item.save(user=user)


def withdraw_item(item, reason, failure_class, paylist, user):
    from tasaf_payment.models import PaylistItemStatus, ReturnFeedback, ReturnFeedbackType

    ReturnFeedback(paylist_item=item, feedback_type=ReturnFeedbackType.REJECTED_IN_BATCH,
                   reason_code=failure_class, reason_description=reason).save(user=user)
    item.status = PaylistItemStatus.WITHDRAWN
    item.return_reason = reason
    ext = dict(item.json_ext or {})
    ext.pop('muse_transient_strikes', None)
    ext['withdrawn_at'] = datetime.now(tz=timezone.utc).isoformat()
    item.json_ext = ext
    item.save(user=user)
    if failure_class == DUPLICATE:
        follow_up = _open_follow_up(item, reason, paylist, user, duplicate=True)
        if follow_up:
            item.json_ext = {**(item.json_ext or {}), 'follow_up_id': str(follow_up)}
            item.save(user=user)
        return follow_up
    return flag_returned_account(item, reason, failure_class, paylist, user)


def flag_returned_account(item, reason, failure_class, paylist, user):
    from tasaf_payment.models import VerificationStatus

    account = item.payment_account
    account.verification_status = (VerificationStatus.MANUAL if failure_class in (TRANSIENT, UNKNOWN)
                                   else VerificationStatus.FAILED)
    account_ext = dict(account.json_ext or {})
    key = 'muse_unapplied' if failure_class == 'UNAPPLIED' else 'muse_rejection'
    account_ext[key] = {'reason': reason, 'class': failure_class,
                        'batch': paylist.muse_batch_reference, 'msg_id': paylist.muse_msg_id,
                        'at': datetime.now(tz=timezone.utc).isoformat()}
    account.json_ext = account_ext
    account.save(user=user)
    follow_up = _open_follow_up(item, reason, paylist, user, unapplied=failure_class == 'UNAPPLIED')
    if follow_up:
        item.json_ext = {**(item.json_ext or {}), 'follow_up_id': str(follow_up)}
        item.save(user=user)
    return follow_up


NO_P3_HHID = 'NO_P3_HHID'


def withdraw_without_payee_code(paylist, user):
    """Withdraw every pending payee whose household has no P3 HHID (no MUSE payeeCode)."""
    from django.db.models import Q
    from tasaf_payment.models import PaylistItemStatus
    from tasaf_payment.payee_code import HHID_RE, has_p3_hhid

    field = 'payment_account__group_beneficiary__group__code'
    candidates = (paylist.items.filter(is_deleted=False, status=PaylistItemStatus.PENDING)
                  .filter(Q(**{f'{field}__isnull': True}) | ~Q(**{f'{field}__regex': HHID_RE.pattern}))
                  .select_related('payment_account__group_beneficiary__group'))
    withdrawn = 0
    for item in candidates:
        hhid = getattr(getattr(item.payment_account.group_beneficiary, 'group', None), 'code', None)
        if has_p3_hhid(hhid):
            continue
        _withdraw_before_send(
            item, NO_P3_HHID, f'Invalid HHID {hhid or "(none)"}: MUSE needs a P3 HHID (P3-#########-########)',
            f"the household's HHID {hhid or '(none)'} is not a P3 HHID (P3-#########-########), "
            f"so it has no MUSE payee code. Correct the HHID", paylist, user)
        withdrawn += 1
    if withdrawn:
        logger.warning("Paylist %s: %d payee(s) without a P3 HHID withdrawn before the MUSE send",
                       paylist.uuid, withdrawn)
    return withdrawn


INVALID_ACCOUNT_NUMBER = 'INVALID_ACCOUNT_NUMBER'


def withdraw_invalid_account_numbers(paylist, user):
    """Withdraw every pending payee whose account number MUSE's payeeAccountNumber pattern refuses."""
    from django.db.models import Q
    from tasaf_payment.models import PaylistItemStatus

    pattern, rule = muse_message.PATTERNS['payeeAccountNumber']
    field = 'payment_account__account_number'
    candidates = (paylist.items.filter(is_deleted=False, status=PaylistItemStatus.PENDING)
                  .filter(Q(**{f'{field}__isnull': True}) | ~Q(**{f'{field}__regex': pattern.pattern}))
                  .select_related('payment_account__group_beneficiary__group'))
    withdrawn = 0
    for item in candidates:
        number = item.payment_account.account_number
        if number and pattern.match(number):
            continue
        _withdraw_before_send(item, INVALID_ACCOUNT_NUMBER, f'Account number {number!r} is not valid for MUSE: {rule}',
                              f'the account number {number!r} is not {rule}. Correct the account', paylist, user)
        withdrawn += 1
    if withdrawn:
        logger.warning("Paylist %s: %d payee(s) with an invalid account number withdrawn before the MUSE send",
                       paylist.uuid, withdrawn)
    return withdrawn


def _withdraw_before_send(item, code, reason, problem, paylist, user):
    from tasaf_payment.models import PaylistItemStatus
    with transaction.atomic():
        item.status = PaylistItemStatus.WITHDRAWN
        item.return_reason = reason
        item.json_ext = {**(item.json_ext or {}), 'withdrawn_at': datetime.now(tz=timezone.utc).isoformat(),
                         'withdrawn_reason': code}
        item.save(user=user)
    follow_up = _open_data_follow_up(item, problem, paylist, user)
    if follow_up:
        item.json_ext = {**item.json_ext, 'follow_up_id': str(follow_up)}
        item.save(user=user)


def _open_data_follow_up(item, problem, paylist, user):
    group = getattr(item.payment_account.group_beneficiary, 'group', None)
    if not group:
        logger.warning("Payee %s without a household withdrawn; no follow-up opened", item.uuid)
        return None
    try:
        from case_management.services import FollowUpService
    except ImportError:
        return None
    remark = (f"The payment on paylist {paylist.uuid} was taken out before it was sent to MUSE: "
              f"{problem}; it is then paid on a new paylist.")
    result = FollowUpService(user).add(group_id=group.id, category='DATA_QUALITY', remark=remark,
                                       priority='HIGH', paylist_item_id=item.id)
    if not result.get('success'):
        logger.warning("No data-quality follow-up for withdrawn payee %s: %s", item.uuid, result)
        return None
    return (result.get('data') or {}).get('id')


def _open_follow_up(item, reason, paylist, user, unapplied=False, duplicate=False):
    try:
        from case_management.services import FollowUpService
    except ImportError:
        return None
    group = getattr(getattr(item.payment_account, 'group_beneficiary', None), 'group', None)
    if not group:
        logger.warning("Returned payee %s has no household; no follow-up opened", item.uuid)
        return None
    if duplicate:
        remark = (f"MUSE rejected payment batch {paylist.muse_batch_reference} "
                  f"(attempt {muse_message.attempt(paylist)}): {reason}. The payment was taken out of the "
                  f"batch. Check whether the household was already paid with this reference before paying "
                  f"it again on a new paylist.")
    elif unapplied:
        remark = (f"MUSE returned the payment on batch {paylist.muse_batch_reference} unapplied: "
                  f"{reason} for {item.payment_account.account_number}. "
                  f"Correct the payment details; it is then paid on a new paylist.")
    else:
        remark = (f"MUSE rejected payment batch {paylist.muse_batch_reference} "
                  f"(attempt {muse_message.attempt(paylist)}): {reason} for "
                  f"{item.payment_account.account_number}. The payment was taken out of the batch. "
                  f"Correct the payment details; it is then paid on a new paylist.")
    result = FollowUpService(user).add(group_id=group.id, category='PAYMENT_FAILURE', remark=remark,
                                       priority='HIGH', paylist_item_id=item.id)
    if not result.get('success'):
        logger.warning("No follow-up for returned payee %s: %s", item.uuid, result)
        return None
    return (result.get('data') or {}).get('id')
