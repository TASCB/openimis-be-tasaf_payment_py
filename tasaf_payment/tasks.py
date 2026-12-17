"""Celery tasks: batch account verification (GePG), batch pre-audit, paylist generation, Submit and GePG resend."""

import logging
from itertools import islice

from celery import shared_task

logger = logging.getLogger(__name__)

_CHUNK_SIZE = 100


# ─── helpers ──────────────────────────────────────────────────────────────────

def _chunks(iterable, size):
    it = iter(iterable)
    while True:
        chunk = list(islice(it, size))
        if not chunk:
            break
        yield chunk


def build_account_queryset(filters: dict, user=None):
    """Build a PaymentAccount queryset from flexible filter criteria, limited to the user's districts."""
    from tasaf_payment.models import PaymentAccount, VerificationStatus
    from tasaf_payment.scope import HOUSEHOLD_LOCATION, scope

    qs = PaymentAccount.objects.filter(is_deleted=False)
    if user is not None:
        qs = scope(qs, user, HOUSEHOLD_LOCATION)

    if filters.get('account_ids'):
        return qs.filter(id__in=filters['account_ids'])

    if filters.get('account_uuids'):
        return qs.filter(uuid__in=filters['account_uuids'])

    # Default: PENDING (and optionally FAILED) accounts
    statuses = [VerificationStatus.PENDING]
    if filters.get('before_first_payment'):
        statuses = [VerificationStatus.VERIFIED]
    elif filters.get('rerun'):
        statuses.append(VerificationStatus.FAILED)

    qs = qs.filter(verification_status__in=statuses)

    if filters.get('benefit_plan_id'):
        qs = qs.filter(
            group_beneficiary__benefit_plan_id=filters['benefit_plan_id']
        )

    if filters.get('fsp_type'):
        qs = qs.filter(fsp_type=filters['fsp_type'])

    if filters.get('fsp_name_icontains'):
        qs = qs.filter(fsp_name__icontains=filters['fsp_name_icontains'])

    if filters.get('account_number_icontains'):
        qs = qs.filter(account_number__icontains=filters['account_number_icontains'])

    if filters.get('location_id'):
        from tasaf_payment.services import location_descendants_q
        qs = qs.filter(location_descendants_q(filters['location_id']))

    return qs


def verification_batches(accounts):
    """Split (id, fsp_name) pairs into single-FSP groups of at most
    ``verification_batch_max_rows``: one chunk, one MUSE message.
    """
    from tasaf_payment.apps import TasafPaymentConfig
    from tasaf_payment.charges import resolve_fsp_code

    size = int(TasafPaymentConfig.verification_batch_max_rows or 0) or _CHUNK_SIZE
    by_fsp = {}
    for account_id, fsp_name in accounts:
        by_fsp.setdefault(resolve_fsp_code(fsp_name) or 'UNMAPPED', []).append(account_id)
    return [(code, chunk) for code, ids in sorted(by_fsp.items()) for chunk in _chunks(ids, size)]


def build_pre_audit_queryset(filters: dict):
    """Build a PaymentAccount queryset of pre-audit candidates."""
    from tasaf_payment.models import PaymentAccount, PreAuditStatus, VerificationStatus
    from tasaf_payment.services import location_descendants_q

    qs = PaymentAccount.objects.filter(is_deleted=False)

    if filters.get('account_ids'):
        return qs.filter(id__in=filters['account_ids'])

    if filters.get('account_uuids'):
        return qs.filter(uuid__in=filters['account_uuids'])

    statuses = [PreAuditStatus.PENDING]
    if filters.get('rerun'):
        statuses.append(PreAuditStatus.FAILED)

    qs = qs.filter(
        verification_status=VerificationStatus.VERIFIED,
        pre_audit_status__in=statuses,
    )

    if filters.get('benefit_plan_id'):
        qs = qs.filter(group_beneficiary__benefit_plan_id=filters['benefit_plan_id'])

    if filters.get('fsp_type'):
        qs = qs.filter(fsp_type=filters['fsp_type'])

    if filters.get('location_id'):
        qs = qs.filter(location_descendants_q(filters['location_id']))

    if filters.get('payment_cycle_id'):
        from tasaf_payment.window import window_payments
        households = window_payments(filters['payment_cycle_id']).values('household')
        qs = qs.filter(group_beneficiary__group_id__in=households)

    return qs


# ─── Batch verification dispatch ──────────────────────────────────────────────

@shared_task(
    bind=True,
    max_retries=3,
    default_retry_delay=60,
    name='tasaf_payment.run_batch_verification_task',
)
def run_batch_verification_task(self, filters: dict, user_id: int):
    """Split a filtered account set into chunks for dispatch_verification_chunk."""
    try:
        from core.models import User
        qs = build_account_queryset(filters, User.objects.get(id=user_id))
        accounts = list(qs.values_list('id', 'fsp_name'))
        total = len(accounts)

        if total == 0:
            logger.info("run_batch_verification_task: no accounts match filters %s", filters)
            return {'queued': 0}

        chunks = verification_batches(accounts)
        logger.info(
            "run_batch_verification_task: %d accounts → %d single-FSP chunks (%s) user=%s filters=%s",
            total, len(chunks), ', '.join(f"{c}:{len(ids)}" for c, ids in chunks), user_id, filters,
        )

        for i, (_code, chunk) in enumerate(chunks, start=1):
            dispatch_verification_chunk.delay(chunk, user_id, chunk_index=i,
                                              before_first_payment=bool(filters.get('before_first_payment')))

        return {'queued': total, 'chunks': len(chunks)}

    except Exception as exc:
        logger.exception("run_batch_verification_task failed: filters=%s", filters)
        raise self.retry(exc=exc)


@shared_task(
    bind=True,
    max_retries=3,
    default_retry_delay=30,
    name='tasaf_payment.dispatch_verification_chunk',
)
def dispatch_verification_chunk(self, account_ids: list, user_id: int, chunk_index: int = 0,
                                before_first_payment: bool = False):
    """Mark a chunk of accounts PENDING_MUSE and send them for verification over GovESB; answers arrive later."""
    try:
        from core.models import User
        from tasaf_payment.services import verification_dispatcher

        user = User.objects.get(id=user_id)
        service = verification_dispatcher(user)

        result = service.dispatch(account_ids, before_first_payment=before_first_payment)
        logger.info(
            "dispatch_verification_chunk: chunk=%d dispatched %d accounts",
            chunk_index, result.get('count', 0),
        )
        return result

    except Exception as exc:
        logger.exception("dispatch_verification_chunk failed: chunk=%d", chunk_index)
        raise self.retry(exc=exc)




# ─── Paylist generation (large payrolls) ──────────────────────────────────────

@shared_task(
    bind=True,
    max_retries=2,
    default_retry_delay=60,
    name='tasaf_payment.generate_paylists_task',
)
def generate_paylists_task(self, user_id, payroll_id, batch_type,
                           payment_cycle_id=None, destination=None, fsp_code=None, per_fsp=True):
    """Build a payroll's Paylists (and bulk-create their items) off the request thread."""
    try:
        from core.models import User
        from tasaf_payment.services import PaylistService

        user = User.objects.get(id=user_id)
        result = PaylistService(user).generate_sync(
            payroll_id, batch_type, payment_cycle_id, destination, fsp_code, per_fsp=per_fsp,
        )
        logger.info(
            "generate_paylists_task: payroll=%s → %s paylist(s), %s item(s)",
            payroll_id, result.get('paylist_count'), result.get('total_items'),
        )
        return result

    except Exception as exc:
        logger.exception("generate_paylists_task failed: payroll=%s", payroll_id)
        raise self.retry(exc=exc)


# ─── Paylist submit ───────────────────────────────────────────────────────────

@shared_task(bind=True, max_retries=0, name='tasaf_payment.submit_paylist_task')
def submit_paylist_task(self, paylist_uuid, user_id):
    from core.models import User
    from tasaf_payment.services import PaylistService

    result = PaylistService(User.objects.get(id=user_id)).send_now(paylist_uuid)
    logger.info("submit_paylist_task: paylist=%s success=%s outcome=%s",
                paylist_uuid, result.get('success'), result.get('outcome'))
    return {'success': bool(result.get('success')), 'outcome': result.get('outcome')}


# ─── Unapplied withdrawals to MUSE ────────────────────────────────────────────

@shared_task(bind=True, max_retries=0, name='tasaf_payment.send_unapplied_withdrawals_task')
def send_unapplied_withdrawals_task(self, item_ids, previous, user_id, run_id):
    from core.models import User
    from tasaf_payment.muse.withdrawal import run_claimed

    result = run_claimed(item_ids, previous, User.objects.get(id=user_id), run_id)
    logger.info("send_unapplied_withdrawals_task: run=%s %s", run_id, result)
    return result


@shared_task(bind=True, max_retries=0, name='tasaf_payment.decide_unapplied_bulk_task')
def decide_unapplied_bulk_task(self, user_id, action, note, item_ids, batch):
    from django.core.cache import cache
    from core.models import User
    from tasaf_payment.events import emit_unapplied_bulk_done
    from tasaf_payment.returned import BULK_OUTCOME_KEY, bulk_decide

    user = User.objects.get(id=user_id)
    result = bulk_decide(user, action, note, item_ids, batch)
    cache.set(BULK_OUTCOME_KEY.format(batch), result, 24 * 3600)
    emit_unapplied_bulk_done(user, result)
    return result


# ─── GePG resend ──────────────────────────────────────────────────────────────

@shared_task(bind=True, max_retries=0, name='tasaf_payment.resend_gepg_request_task')
def resend_gepg_request_task(self, acc_verif_id, user_id):
    from core.models import User
    from tasaf_payment.gepg.sender import GepgVerificationSender

    result = GepgVerificationSender(User.objects.get(id=user_id)).resend(acc_verif_id)
    logger.info("resend_gepg_request_task: request=%s success=%s sent=%s refused=%s", acc_verif_id,
                result.get('success'), result.get('count'), result.get('refused'))
    return result


@shared_task(bind=True, max_retries=0, name='tasaf_payment.resend_tips_lookup_task')
def resend_tips_lookup_task(self, msg_id, user_id):
    from core.models import User
    from tasaf_payment.tips.sender import TipsLookupSender

    result = TipsLookupSender(User.objects.get(id=user_id)).resend(msg_id)
    logger.info("resend_tips_lookup_task: lookup=%s success=%s sent=%s refused=%s", msg_id,
                result.get('success'), result.get('count'), result.get('refused'))
    return result


# ─── Bulk account check ───────────────────────────────────────────────────────

@shared_task(bind=True, max_retries=0, name='tasaf_payment.send_account_check_task')
def send_account_check_task(self, job_uuid, user_id):
    from core.models import User
    from tasaf_payment.account_check import send

    result = send(User.objects.get(id=user_id), job_uuid)
    logger.info("send_account_check_task: job=%s %s", job_uuid, result)
    return result


@shared_task(bind=True, max_retries=0, name='tasaf_payment.check_all_accounts_task')
def check_all_accounts_task(self, job_uuid, user_id):
    from core.models import User
    from tasaf_payment.account_check import check_all

    result = check_all(User.objects.get(id=user_id), job_uuid)
    logger.info("check_all_accounts_task: job=%s %s", job_uuid, result)
    return result


# ─── Pre-audit batch ──────────────────────────────────────────────────────────

@shared_task(
    bind=True,
    max_retries=3,
    default_retry_delay=60,
    name='tasaf_payment.run_batch_pre_audit_task',
)
def run_batch_pre_audit_task(self, filters: dict, user_id: int):
    """Split a filtered account set into pre-audit chunks."""
    try:
        qs = build_pre_audit_queryset(filters)
        account_ids = list(qs.values_list('id', flat=True))
        total = len(account_ids)

        if total == 0:
            logger.info("run_batch_pre_audit_task: no accounts match filters %s", filters)
            return {'queued': 0}

        chunks = list(_chunks(account_ids, _CHUNK_SIZE))
        logger.info(
            "run_batch_pre_audit_task: %d accounts → %d chunks (user=%s, filters=%s)",
            total, len(chunks), user_id, filters,
        )
        for i, chunk in enumerate(chunks, start=1):
            pre_audit_chunk.delay(chunk, user_id, chunk_index=i)

        return {'queued': total, 'chunks': len(chunks)}

    except Exception as exc:
        logger.exception("run_batch_pre_audit_task failed: filters=%s", filters)
        raise self.retry(exc=exc)


@shared_task(
    bind=True,
    max_retries=3,
    default_retry_delay=30,
    name='tasaf_payment.pre_audit_chunk',
)
def pre_audit_chunk(self, account_ids: list, user_id: int, chunk_index: int = 0):
    """Run PreAuditService on a chunk of account IDs."""
    try:
        from core.models import User
        from tasaf_payment.services import PreAuditService

        user = User.objects.get(id=user_id)
        result = PreAuditService(user).run_pre_audit(account_ids)
        if not result.get('success'):
            raise RuntimeError(result.get('error') or 'pre-audit chunk failed')
        logger.info(
            "pre_audit_chunk: chunk=%d passed=%d failed=%d",
            chunk_index, result.get('passed', 0), result.get('failed', 0),
        )
        return result

    except Exception as exc:
        logger.exception("pre_audit_chunk failed: chunk=%d", chunk_index)
        raise self.retry(exc=exc)
