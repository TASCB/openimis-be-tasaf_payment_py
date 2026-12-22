import logging

from django.db import transaction
from django.dispatch import Signal

logger = logging.getLogger(__name__)

# kwargs: paylist, event ('batch_status' | 'unapplied' | 'closed'), status, description
muse_event = Signal()

# kwargs: account, status (VerificationStatus), failure_reason. Only for accounts sent after a change.
verification_event = Signal()

# kwargs: accounts (the PaymentAccounts a GePG send held back), user
accounts_withdrawn = Signal()

# kwargs: request (GepgVerificationRequest), counts {decision: n}
gepg_answered = Signal()

# kwargs: request (GepgVerificationRequest), minutes (how long it has waited)
gepg_unanswered = Signal()
tips_answered = Signal()
tips_unanswered = Signal()

# kwargs: channel ('TIPS' | 'GEPG'), request, reason; the request's accounts went back to be sent again.
verification_send_failed = Signal()


def emit_muse_event(paylist, event, **details):
    if not muse_event.has_listeners():
        return

    def send():
        for receiver, result in muse_event.send_robust(sender=None, paylist=paylist, event=event, **details):
            if isinstance(result, Exception):
                logger.warning("muse_event receiver %s failed: %s", receiver, result)
    transaction.on_commit(send)


def emit_verification_event(account, status, failure_reason=None):
    if not verification_event.has_listeners():
        return

    def send():
        for receiver, result in verification_event.send_robust(
                sender=None, account=account, status=status, failure_reason=failure_reason):
            if isinstance(result, Exception):
                logger.warning("verification_event receiver %s failed: %s", receiver, result)
    transaction.on_commit(send)


def emit_accounts_withdrawn(accounts, user):
    if not accounts or not accounts_withdrawn.has_listeners():
        return

    def send():
        for receiver, result in accounts_withdrawn.send_robust(sender=None, accounts=accounts, user=user):
            if isinstance(result, Exception):
                logger.warning("accounts_withdrawn receiver %s failed: %s", receiver, result)
    transaction.on_commit(send)


def emit_gepg_answered(request, counts):
    if not gepg_answered.has_listeners():
        return

    def send():
        for receiver, result in gepg_answered.send_robust(sender=None, request=request, counts=counts):
            if isinstance(result, Exception):
                logger.warning("gepg_answered receiver %s failed: %s", receiver, result)
    transaction.on_commit(send)


def emit_gepg_unanswered(request, minutes):
    if not gepg_unanswered.has_listeners():
        return

    def send():
        for receiver, result in gepg_unanswered.send_robust(sender=None, request=request, minutes=minutes):
            if isinstance(result, Exception):
                logger.warning("gepg_unanswered receiver %s failed: %s", receiver, result)
    transaction.on_commit(send)


def emit_tips_answered(request, counts):
    if not tips_answered.has_listeners():
        return

    def send():
        for receiver, result in tips_answered.send_robust(sender=None, request=request, counts=counts):
            if isinstance(result, Exception):
                logger.warning("tips_answered receiver %s failed: %s", receiver, result)
    transaction.on_commit(send)


def emit_tips_unanswered(request, hours):
    if not tips_unanswered.has_listeners():
        return

    def send():
        for receiver, result in tips_unanswered.send_robust(sender=None, request=request, hours=hours):
            if isinstance(result, Exception):
                logger.warning("tips_unanswered receiver %s failed: %s", receiver, result)
    transaction.on_commit(send)


def emit_verification_send_failed(channel, request, reason):
    if not verification_send_failed.has_listeners():
        return

    def send():
        for receiver, result in verification_send_failed.send_robust(
                sender=None, channel=channel, request=request, reason=reason):
            if isinstance(result, Exception):
                logger.warning("verification_send_failed receiver %s failed: %s", receiver, result)
    transaction.on_commit(send)


account_check_done = Signal()

# kwargs: event ('sent' | 'answered' | 'unanswered'), user, counts
withdrawal_event = Signal()

unapplied_bulk_done = Signal()


def emit_account_check_done(job):
    if not account_check_done.has_listeners():
        return

    def send():
        for receiver, result in account_check_done.send_robust(sender=None, job=job):
            if isinstance(result, Exception):
                logger.warning("account_check_done receiver %s failed: %s", receiver, result)
    transaction.on_commit(send)


def emit_withdrawal_event(event, user=None, **details):
    if not withdrawal_event.has_listeners():
        return

    def send():
        for receiver, result in withdrawal_event.send_robust(sender=None, event=event, user=user, **details):
            if isinstance(result, Exception):
                logger.warning("withdrawal_event receiver %s failed: %s", receiver, result)
    transaction.on_commit(send)


def emit_unapplied_bulk_done(user, result):
    if not unapplied_bulk_done.has_listeners():
        return

    def send():
        for receiver, outcome in unapplied_bulk_done.send_robust(sender=None, user=user, result=result):
            if isinstance(outcome, Exception):
                logger.warning("unapplied_bulk_done receiver %s failed: %s", receiver, outcome)
    transaction.on_commit(send)


# kwargs: disbursement, event ('approved'), paylists (how many are ready to submit)
disbursement_event = Signal()


def emit_disbursement_event(disbursement, event, **details):
    if not disbursement_event.has_listeners():
        return

    def send():
        for receiver, result in disbursement_event.send_robust(sender=None, disbursement=disbursement,
                                                               event=event, **details):
            if isinstance(result, Exception):
                logger.warning("disbursement_event receiver %s failed: %s", receiver, result)
    transaction.on_commit(send)


# kwargs: event ('SENT' | 'CORRECTED' | 'SENT_BACK' | 'ACCEPTED' | 'EXCLUDED'), payment_cycle_id, findings,
# recipients (users to tell; empty = the type's audience)
pre_audit_event = Signal()


def emit_pre_audit_event(event, payment_cycle_id, findings, recipients):
    if not pre_audit_event.has_listeners():
        return

    def send():
        for receiver, result in pre_audit_event.send_robust(sender=None, event=event, findings=findings,
                                                            payment_cycle_id=payment_cycle_id,
                                                            recipients=recipients):
            if isinstance(result, Exception):
                logger.warning("pre_audit_event receiver %s failed: %s", receiver, result)
    transaction.on_commit(send)
