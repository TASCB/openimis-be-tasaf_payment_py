"""Check a proposed payment account when the TMO approves the change, so a full match skips the verification queue.

The change reaches the account only at the HQ approval, so the TMO step checks the proposed number with the
check-only account check (GePG/TIPS). The answer is applied when HQ approves or, if it comes later, when it arrives.
"""
import logging

logger = logging.getLogger(__name__)

KEY = 'account_check'
CHECKED_FIELDS = ('account_number', 'fsp_name')


def _pending(pending_id):
    from case_management.models import PendingDataUpdate
    return PendingDataUpdate.objects.filter(id=pending_id, is_deleted=False).select_related('task').first()


def _proposed(record):
    """(account, proposed account number, proposed FSP) for a queued payment change, else None."""
    from tasaf_payment.models import PaymentAccount
    if record.update_type != 'PAYMENT_CHANGE' or not record.task_id:
        return None
    data = record.task.data or {}
    fields = data.get('fields') or {}
    if not set(fields) & {'account_number', 'fsp_name', 'fsp_type', 'account_name'}:
        return None
    account = (PaymentAccount.objects.filter(id=data.get('payment_account_id') or record.object_id, is_deleted=False)
               .select_related('group_beneficiary__group').first())
    if not account:
        return None
    return account, *(str(fields.get(f, getattr(account, f)) or '') for f in CHECKED_FIELDS)


def _save(record, entry, user=None):
    from tasaf_payment.services import inbound_audit_user
    record.summary = {**(record.summary or {}), KEY: {**((record.summary or {}).get(KEY) or {}), **entry}}
    record.save(user=user or inbound_audit_user())


def start(user, record):
    from tasaf_payment import account_check
    from tasaf_payment.models import AccountCheckSource
    from tasaf_payment.services import household_names

    proposed = _proposed(record)
    if not proposed:
        return
    account, number, fsp = proposed
    group = account.group_beneficiary.group if account.group_beneficiary_id else None
    job = account_check.create_rows(user, 'payment change', [{
        'row_number': 1, 'hhid': getattr(group, 'code', '') or '', 'name': household_names(account)[0],
        'account_number': number, 'fsp': fsp}], source=AccountCheckSource.PAYMENT_CHANGE)
    row = job.rows.first()
    entry = {'job': str(job.uuid), 'account_number': number, 'fsp': fsp, 'result': row.result,
             'reason': row.problem}
    if job.valid_count:
        try:
            account_check.queue_send(user, job.uuid)
        except account_check.AccountCheckError as exc:
            entry.update(result='NOT_SENT', reason=str(exc))
    _save(record, entry, user)


def _row(record):
    from tasaf_payment.models import AccountCheckRow
    job = ((record.summary or {}).get(KEY) or {}).get('job')
    return AccountCheckRow.objects.filter(job__uuid=job).select_related('job').first() if job else None


def apply(record, row):
    """Give the answer to the account once the change is on it; the normal name rule decides the status."""
    from tasaf_payment.models import AccountCheckResult, PaymentAccount, VerificationStatus
    from tasaf_payment.services import MuseVerificationInboundService

    answered = (AccountCheckResult.VERIFIED, AccountCheckResult.REVIEW, AccountCheckResult.NAME_MISMATCH)
    if record.status != 'APPROVED' or row.result not in answered or not row.provider_name:
        return None
    account = PaymentAccount.objects.filter(id=record.object_id, is_deleted=False).first()
    if (not account or account.verification_status != VerificationStatus.PENDING
            or account.account_number != row.account_number
            or (account.fsp_name or '').strip().lower() != (row.fsp or '').strip().lower()):
        return None
    result = MuseVerificationInboundService().handle_result({
        'account_uuid': str(account.uuid), 'muse_reference': f'CHECK-{row.job.uuid}',
        'returned_name': row.provider_name,
        'raw_response': {'channel': 'ACCOUNT_CHECK', 'job': str(row.job.uuid), 'result': row.result}})
    if not result.get('success'):
        logger.error("Payment change check %s: result not applied: %s", row.job.uuid, result.get('error'))
        return None
    account.refresh_from_db()
    _save(record, {'applied': account.verification_status})
    return account.verification_status


def on_decided(**kwargs):
    """TMO approval starts the check; HQ approval applies an answer that is already in."""
    try:
        result = kwargs.get('result') or {}
        data = result.get('data') or {}
        if not result.get('success') or not data.get('id'):
            return
        record = _pending(data['id'])
        if not record:
            return
        user = getattr(kwargs.get('cls_'), 'user', None)
        if data.get('review_stage') == 'TMU' and not (record.summary or {}).get(KEY):
            start(user, record)
        elif record.status == 'APPROVED':
            row = _row(record)
            if row:
                apply(record, row)
    except Exception:  # noqa: BLE001 — the decision is saved; the account then simply waits in the queue
        logger.exception("Payment change check after decision failed")


def on_done(job_id):
    """The answer came: show it on the pending update and apply it if HQ has already approved."""
    from case_management.models import PendingDataUpdate
    from tasaf_payment.models import AccountCheckRow
    try:
        row = AccountCheckRow.objects.filter(job_id=job_id).select_related('job').first()
        record = row and PendingDataUpdate.objects.filter(
            summary__account_check__job=str(row.job.uuid), is_deleted=False).first()
        if not record:
            return
        _save(record, {'result': row.result, 'reason': row.reason, 'provider_name': row.provider_name,
                       'score': row.match_score})
        apply(record, row)
    except Exception:  # noqa: BLE001 — a late answer must not fail the GePG/TIPS callback
        logger.exception("Payment change check %s: answer not recorded", job_id)
