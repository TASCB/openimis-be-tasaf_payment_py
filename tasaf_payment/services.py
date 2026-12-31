"""Business logic for TASAF payment accounts, account verification, and paylists."""

import logging
import uuid
from decimal import Decimal
from datetime import datetime, timezone
from collections import Counter
from itertools import groupby, islice

from django.db import transaction
from django.utils.translation import gettext as _
from django.db.models import Count, Exists, OuterRef, Q, Sum, Value

from core.services import BaseService
from core.signals import register_service_signal
from core.services.utils import output_exception, check_authentication
from tasks_management.services import UpdateCheckerLogicServiceMixin
from tasaf_payment import name_match
from tasaf_payment.payee_code import has_p3_hhid
from tasaf_payment.events import emit_muse_event, emit_verification_event
from tasaf_payment.validation import WithdrawalChargeValidation
from tasaf_payment.models import (
    held_for_payment,
    returned_for_repayment,
    WithdrawalCharge,
    PaymentAccount,
    VerificationStatus,
    PreAuditStatus,
    ActiveCheckStatus,
    PaylistStatus,
    PaylistItemStatus,
    PaymentDestination,
    PAYLIST_ITEM_TERMINAL_STATUSES,
    PAYLIST_IN_FLIGHT_STATUSES,
    MuseVerificationRecord,
    MuseVerificationType,
    Paylist,
    PaylistItem,
    ReturnFeedback,
    ReturnFeedbackType,
    MusePaymentType,
    UnappliedAction,
    UNAPPLIED_ACTION_KEY,
)
from tasaf_payment.unapplied import assign_end_to_end_ids, original_end_to_end_id
from tasaf_payment.validation import PaymentAccountValidation

logger = logging.getLogger(__name__)


def inbound_audit_user(fallback_obj=None):
    """User for a gateway callback write: current user, else inbound_system_username, else the record's creator."""
    try:
        from core.models import HistoryModel  # noqa: F401  (import guard only)
        from core.utils import get_current_user
        current = get_current_user()
        if current:
            return current
    except Exception:  # noqa: BLE001 — no request context is normal here
        pass

    from core.models import User
    from tasaf_payment.apps import TasafPaymentConfig

    username = getattr(TasafPaymentConfig, 'inbound_system_username', None)
    if username:
        user = User.objects.filter(username=username).first()
        if user:
            return user
        logger.warning(
            "tasaf_payment.inbound_system_username=%r does not match a user", username,
        )

    return getattr(fallback_obj, 'user_created', None) or getattr(fallback_obj, 'user_updated', None)


def _parse_dt(value):
    """Parse an ISO-8601 timestamp, returning None on anything unusable."""
    if not value:
        return None
    try:
        from django.utils.dateparse import parse_datetime
        parsed = parse_datetime(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _govesb_publish(topic: str, payload: dict, *, user_id=None, context: str = "") -> dict:
    """Send to MUSE over GovESB; fail-soft (returns a result, never raises) so state changes still commit."""
    try:
        from coremis_app_integration.govesb import GovESBProducer
    except ImportError:
        logger.info("[GovESB] adaptor unavailable; skipped topic=%s %s", topic, context)
        return {"published": False, "unavailable": True}

    try:
        result = GovESBProducer().publish(topic, payload, user_id=user_id)
        if not result.get("published"):
            logger.info("[GovESB] not sent (disabled) topic=%s %s", topic, context)
        return result
    except Exception:  # noqa: BLE001 — never let dispatch transport break the flow
        logger.exception("[GovESB] publish failed topic=%s %s", topic, context)
        return {"published": False, "error": True}


def queue_or_inline(task, task_args, inline, count_ids, label, bounded):
    """Run a batch through Celery, falling back to inline when no broker is reachable."""
    from tasaf_payment.apps import TasafPaymentConfig

    try:
        async_result = task.delay(*task_args)
        return {'success': True, 'queued': True, 'task_id': str(async_result.id),
                'error': None}
    except Exception:  # noqa: BLE001 — no broker / enqueue failure → run inline
        logger.warning("%s: async enqueue failed, running inline", label, exc_info=True)

    account_ids = list(count_ids())
    if not account_ids:
        return {'success': True, 'queued': False, 'count': 0, 'error': None}

    if bounded:
        try:
            limit = int(TasafPaymentConfig.batch_inline_fallback_limit or 0)
        except (TypeError, ValueError):
            limit = 0
        if limit and len(account_ids) > limit:
            logger.error("%s: %d accounts exceeds the inline limit of %d and the queue "
                         "is unreachable", label, len(account_ids), limit)
            return {
                'success': False,
                'error': _("tasaf_payment.error.queue_unavailable_inline_limit"),
            }

    result = inline(account_ids)
    result['queued'] = False
    return result


ALL_BATCH_TYPES = 'ALL'


def location_descendants_q(location_id, base='group_beneficiary__group__location'):
    """Q matching accounts whose household sits at *location_id* or anywhere below it."""
    return (
        Q(**{f'{base}_id': location_id})
        | Q(**{f'{base}__parent_id': location_id})
        | Q(**{f'{base}__parent__parent_id': location_id})
        | Q(**{f'{base}__parent__parent__parent_id': location_id})
    )


class PaymentAccountService(BaseService):
    """Standard openIMIS CRUD service for PaymentAccount."""

    OBJECT_TYPE = PaymentAccount

    def __init__(self, user, validation_class=PaymentAccountValidation):
        super().__init__(user, validation_class)

    @register_service_signal('payment_account_service.create')
    def create(self, obj_data):
        if obj_data.get('is_primary') is None:
            # A household's first account is its primary one.
            from tasaf_payment.primary_account import household_has_primary
            obj_data = {**obj_data, 'is_primary': not household_has_primary(obj_data.get('group_beneficiary_id'))}
        return super().create(obj_data)

    @register_service_signal('payment_account_service.update')
    def update(self, obj_data):
        return super().update(obj_data)

    @register_service_signal('payment_account_service.delete')
    def delete(self, obj_data):
        return super().delete(obj_data)


def recipient_name(account) -> str:
    """The household representative's name -- what the account holder name is matched against."""
    from individual.models import GroupIndividual

    group = getattr(getattr(account, 'group_beneficiary', None), 'group', None)
    if not group:
        return ''

    primary = (
        GroupIndividual.objects
        .filter(group=group, is_deleted=False, recipient_type='PRIMARY')
        .select_related('individual').first()
    )
    if primary and primary.individual:
        name = f"{primary.individual.first_name or ''} {primary.individual.last_name or ''}"
        if name.strip():
            return name.strip()
    return str((group.json_ext or {}).get('primary_recipient') or '').strip()


class MuseVerificationInboundService:
    """Applies one account's verification result; called by gepg.inbound for each answered item."""

    _DECISION_TO_RESULT = {
        name_match.VERIFIED: 'PASSED',
        name_match.MANUAL: 'MANUAL',
        name_match.FAILED: 'FAILED',
    }

    _RESULT_TO_STATUS = {
        'PASSED': VerificationStatus.VERIFIED,
        'FAILED': VerificationStatus.FAILED,
        'MANUAL': VerificationStatus.MANUAL,
    }

    def handle_result(self, payload: dict) -> dict:
        """Update the PaymentAccount from one result and write the audit record."""
        account_uuid = payload.get('account_uuid')
        try:
            account = PaymentAccount.objects.get(uuid=account_uuid, is_deleted=False)
        except PaymentAccount.DoesNotExist:
            logger.error("MuseVerificationInboundService: unknown account_uuid=%s", account_uuid)
            return {'success': False, 'account_uuid': account_uuid,
                    'error': f"PaymentAccount {account_uuid} not found"}

        result_str = (payload.get('result') or '').upper()
        has_name = 'returned_name' in payload
        returned_name = (payload.get('returned_name') or '').strip()
        expected_name, match = None, None
        if has_name:
            expected_name, surname, others = self._expected(account)
            if result_str != 'FAILED':
                match = name_match.decide(expected_name, returned_name, surname=surname,
                                          others=others, overrides=self._thresholds())
                result_str = self._DECISION_TO_RESULT[match.decision]

        new_status = self._RESULT_TO_STATUS.get(result_str)
        if new_status is None:
            return {'success': False, 'account_uuid': account_uuid,
                    'error': f"Unknown result value: {result_str}"}

        muse_ref = payload.get('muse_reference', '')
        v_type = payload.get('verification_type', MuseVerificationType.FSP_ACCOUNT)
        failure_reason = payload.get('failure_reason')
        if match and match.decision != name_match.VERIFIED and not failure_reason:
            failure_reason = (f"{match.reason}: expected '{expected_name}', "
                              f"returned '{returned_name}' (score {match.score})")

        try:
            user = inbound_audit_user(account)
            with transaction.atomic():
                account.verification_status = new_status
                account.muse_verification_reference = muse_ref
                if new_status == VerificationStatus.VERIFIED:
                    mark_first_payment_check(account, muse_ref)
                if v_type == MuseVerificationType.ACTIVE_CHECK:
                    account.active_check_status = (
                        ActiveCheckStatus.ACTIVE
                        if result_str == 'PASSED'
                        else ActiveCheckStatus.INACTIVE
                    )
                account.save(user=user)

                MuseVerificationRecord(
                    payment_account=account,
                    muse_reference=muse_ref,
                    verification_type=v_type,
                    result=result_str,
                    failure_reason=failure_reason,
                    raw_response=payload.get('raw_response', {}),
                    expected_name=expected_name,
                    returned_name=returned_name[:255] if has_name else None,
                    match_score=match.score if match else None,
                    match_details=match.as_dict() if match else None,
                ).save(user=user)

                if ((account.json_ext or {}).get('verification_sent') or {}).get('after_change'):
                    emit_verification_event(account, new_status, failure_reason)

            logger.info(
                "MuseVerificationInboundService.handle_result: account=%s result=%s ref=%s",
                account_uuid, result_str, muse_ref,
            )
            return {'success': True, 'account_uuid': account_uuid, 'error': None}

        except Exception as exc:
            logger.exception(
                "MuseVerificationInboundService.handle_result failed for account=%s",
                account_uuid,
            )
            return output_exception(
                model_name="PaymentAccount",
                method="handle_verification_result",
                exception=exc,
            )


    @staticmethod
    def _thresholds():
        from tasaf_payment.apps import TasafPaymentConfig
        return TasafPaymentConfig.name_match or {}

    @staticmethod
    def _expected(account):
        sent = ((account.json_ext or {}).get('verification_sent') or {}).get('expected_name')
        name, surname, others = household_names(account)
        expected = sent or name
        if not (surname and set(name_match.normalise(surname)) <= set(name_match.normalise(expected))):
            words = name_match.normalise(expected)
            surname = words[-1] if words else ''
        return expected, surname, others


def household_names(account):
    from individual.models import GroupIndividual

    group = getattr(getattr(account, 'group_beneficiary', None), 'group', None)
    if not group:
        return '', '', []
    name = surname = ''
    others = []
    primary_seen = False
    for member in (GroupIndividual.objects.filter(group=group, is_deleted=False)
                   .select_related('individual').order_by('id')):
        person = member.individual
        if not person:
            continue
        full = f"{person.first_name or ''} {person.last_name or ''}".strip()
        if member.recipient_type == 'PRIMARY' and not primary_seen:
            primary_seen = True
            name, surname = full, (person.last_name or '').strip()
        elif full:
            others.append((member.recipient_type or member.role or 'MEMBER', full))
    if not name:
        name = str((group.json_ext or {}).get('primary_recipient') or '').strip()
    return name, surname, others


class ManualApprovalService:
    """Approve or reject accounts whose verification came back MANUAL (borderline)."""

    def __init__(self, user):
        self.user = user

    @check_authentication
    def approve_accounts(self, account_ids: list, approved: bool, review_notes: str = '') -> dict:
        try:
            with transaction.atomic():
                target_status = (
                    VerificationStatus.VERIFIED if approved
                    else VerificationStatus.FAILED
                )
                accounts = PaymentAccount.objects.filter(
                    id__in=account_ids,
                    verification_status=VerificationStatus.MANUAL,
                    is_deleted=False,
                )
                count = accounts.count()
                for account in accounts:
                    account.verification_status = target_status
                    ext = account.json_ext or {}
                    ext['review_notes']    = review_notes
                    ext['reviewed_by']     = self.user.username
                    ext['review_decision'] = 'approved' if approved else 'rejected'
                    account.json_ext = ext
                    if approved:
                        mark_first_payment_check(account, account.muse_verification_reference)
                    account.save(username=self.user.username)

            return {'success': True, 'count': count, 'error': None}

        except Exception as exc:
            logger.exception("ManualApprovalService.approve_accounts failed")
            return output_exception(
                model_name="PaymentAccount",
                method="approve_accounts",
                exception=exc,
            )


PRE_AUDIT_OUTCOME_KEY = 'tasaf.pre_audit.outcome:{}'


def remember_pre_audit_outcome(client_mutation_id, result):
    from django.core.cache import cache
    if client_mutation_id:
        cache.set(PRE_AUDIT_OUTCOME_KEY.format(client_mutation_id),
                  {'passed': result.get('passed', 0), 'failed': result.get('failed', 0)}, 24 * 3600)


def recall_pre_audit_outcome(client_mutation_id):
    from django.core.cache import cache
    return cache.get(PRE_AUDIT_OUTCOME_KEY.format(client_mutation_id)) if client_mutation_id else None


class PreAuditService:
    """Pre-audit and claims validation checks for verified accounts."""

    def __init__(self, user):
        self.user = user

    @check_authentication
    def run_pre_audit(self, account_ids: list) -> dict:
        """Run pre-audit checks on the supplied account IDs."""
        try:
            accounts = PaymentAccount.objects.filter(
                id__in=account_ids,
                is_deleted=False,
            ).select_related('group_beneficiary__group')

            passed = 0
            failed = 0
            paid_or_in_flight = accounts_paid_or_in_flight(account_ids)
            with transaction.atomic():
                for account in accounts:
                    reasons = self._check_account(account, paid_or_in_flight)
                    ext = dict(account.json_ext or {})
                    if reasons:
                        status = PreAuditStatus.FAILED
                        ext['pre_audit_failures'] = reasons
                        failed += 1
                    else:
                        status = PreAuditStatus.PASSED
                        ext.pop('pre_audit_failures', None)
                        passed += 1
                    # HistoryModel.save refuses a save with no changes, which would fail the whole run.
                    if status == account.pre_audit_status and ext == (account.json_ext or {}):
                        continue
                    account.pre_audit_status = status
                    account.json_ext = ext
                    account.save(username=self.user.username)

            return {
                'success': True,
                'passed': passed,
                'failed': failed,
                'error': None,
            }

        except Exception as exc:
            logger.exception("PreAuditService.run_pre_audit failed")
            return output_exception(
                model_name="PaymentAccount",
                method="run_pre_audit",
                exception=exc,
            )

    @staticmethod
    def _check_account(account: PaymentAccount, paid_or_in_flight=None) -> list:
        """Return a list of failure reason CODES for this account."""
        reasons = []
        if account.verification_status != VerificationStatus.VERIFIED:
            reasons.append('NOT_VERIFIED')
        if not account.is_primary:
            reasons.append('NOT_PRIMARY')
        if account.group_beneficiary is None:
            reasons.append('NO_BENEFICIARY')
        elif account.group_beneficiary.status != 'ACTIVE':
            reasons.append('BENEFICIARY_INACTIVE')
        if account.fsp_type == 'MOBILE':
            from tasaf_payment.msisdn import is_valid
            if not is_valid(account.account_number):
                reasons.append('INVALID_MOBILE_NUMBER')
        if needs_first_payment_check(account, paid_or_in_flight):
            reasons.append('FIRST_PAYMENT_CHECK_DUE')
        return reasons


def _closed_cycle_refusal(payment_cycle_id):
    from tasaf_payment.closure import is_closed
    if is_closed(payment_cycle_id):
        return {'success': False, 'error': _("tasaf_payment.error.cycle_closed")}
    return None


class PaylistService:
    """Generate, approve, and submit paylists to MUSE via GovESB."""

    GOVESB_TOPIC_PAYMENT_SUBMIT = 'tasaf.payment.submit'
    GOVESB_TOPIC_PAYMENT_SUBMIT_BY_DESTINATION = {
        'MUSE': 'tasaf.payment.submit',
        'GEPG': 'tasaf.payment.submit.gepg',
    }

    def __init__(self, user):
        self.user = user

    ALLOWED_PAYROLL_STATUSES = ('APPROVE_FOR_PAYMENT',)
    CASH_METHOD = 'StrategyOfflinePayment'

    @classmethod
    def disbursable_payrolls(cls):
        """Approved and not paid in cash; a missing method counts as MUSE."""
        from payroll.models import Payroll
        return Payroll.objects.filter(status__in=cls.ALLOWED_PAYROLL_STATUSES, is_deleted=False).exclude(
            payment_method=cls.CASH_METHOD)

    @staticmethod
    def _resolve_destination(destination):
        """Normalise a destination to a PaymentDestination value, or None if unknown."""
        if not destination:
            from tasaf_payment.apps import TasafPaymentConfig
            destination = TasafPaymentConfig.default_payment_destination or PaymentDestination.MUSE.value
        value = str(destination).strip().upper()
        if value in PaymentDestination.values:
            return value
        return None

    def payroll_status_error(self, payroll_id, resend=False):
        """Return an error string if the payroll may not be disbursed, else None. Re-sends ignore the method."""
        from payroll.models import Payroll

        from tasaf_payment.closure import is_closed

        status, payment_cycle_id, method = (
            Payroll.objects.filter(id=payroll_id, is_deleted=False)
            .values_list('status', 'payment_cycle_id', 'payment_method')
            .first()
        ) or (None, None, None)
        if status is None:
            return _("tasaf_payment.error.payroll_not_found")
        if is_closed(payment_cycle_id):
            return _("tasaf_payment.error.cycle_closed")
        if status not in self.ALLOWED_PAYROLL_STATUSES:
            logger.info("PaylistService: payroll %s is %s, not approved for payment",
                        payroll_id, status)
            return _("tasaf_payment.error.payroll_not_approved")
        if method == self.CASH_METHOD and not resend:
            return _("tasaf_payment.error.payroll_paid_in_cash")
        return None

    @check_authentication
    def generate(
        self,
        payroll_id,            # UUID — Payroll PK
        batch_type: str,
        payment_cycle_id=None,  # UUID — PaymentCycle PK
        destination: str = None,  # MUSE / GEPG — defaults to MUSE
        fsp_code: str = None,
        per_fsp: bool = True,
    ) -> dict:
        """Payments are generated per window (window_signoff.prepare); re-sends from the Unapplied page."""
        return {'success': False, 'error': _("tasaf_payment.error.generate_by_window")}

    def generate_sync(
        self,
        payroll_id,
        batch_type: str,
        payment_cycle_id=None,
        destination: str = None,
        fsp_code: str = None,
        resends_only: bool = False,
        per_fsp: bool = True,
        disbursement=None,
        sign: bool = True,
    ) -> dict:
        """Build the paylists and items: BANK or MNO only, one paylist per FSP unless per_fsp is False,
        split at paylist_max_batch_size; items use bulk_create (no per-item history by design).
        A window sign-off passes its own disbursement and requests the signatures itself (sign=False)."""
        try:
            from payroll.models import (
                BenefitConsumption,
                BenefitConsumptionStatus,
                Payroll,
                PayrollBenefitConsumption,
            )
            from tasaf_payment.apps import TasafPaymentConfig

            status_error = self.payroll_status_error(payroll_id, resend=resends_only)
            if status_error:
                return {'success': False, 'error': status_error}

            destination = self._resolve_destination(destination)
            if destination is None:
                return {'success': False, 'error': _("tasaf_payment.error.unknown_destination")}

            try:
                max_size = int(TasafPaymentConfig.paylist_max_batch_size or 0)
            except (TypeError, ValueError):
                max_size = 0
            if max_size < 0:
                max_size = 0

            user_pk = getattr(self.user, 'id', None)

            fsp_targets = PREVIEW_TARGETS.get(batch_type)
            if not fsp_targets:
                return {'success': False, 'error': _("tasaf_payment.validation.invalid_batch_type")}

            benefit_ids = PayrollBenefitConsumption.objects.filter(
                payroll_id=payroll_id,
                is_deleted=False,
            ).values_list('benefit_id', flat=True)

            created, codes = [], {}

            with transaction.atomic():
                # One generation per payroll at a time, so two runs cannot both pass the check below.
                locked = (Payroll.objects.select_for_update(of=('self',)).filter(id=payroll_id)
                          .select_related('payment_cycle').first())
                accepted = BenefitConsumption.objects.filter(
                    id__in=benefit_ids,
                    status=BenefitConsumptionStatus.ACCEPTED,
                    is_deleted=False,
                )
                if not accepted.exists():
                    return {'success': False, 'error': _("tasaf_payment.error.no_accepted_benefits")}
                benefits = not_on_a_paylist(accepted)
                skipped_on_paylist = accepted.count() - benefits.count()
                if not benefits.exists():
                    return {'success': False, 'error': _("tasaf_payment.error.benefits_already_on_paylists")}
                from tasaf_payment.findings import without_held
                benefits, held_by_pre_audit = without_held(benefits, getattr(locked, 'payment_cycle', None))

                from tasaf_payment.paa import ensure_reviews
                from tasaf_payment.payable import Hold, in_pay_order, resend_pairs, resends_waiting, stages
                cycle = getattr(locked, 'payment_cycle', None)
                ensure_reviews(cycle)
                hold, held_by_paa, fees = Hold.of(cycle), 0, {}
                # Re-sends are made only from the Unapplied page; pair payees for them only when one is waiting.
                waiting = destination == PaymentDestination.MUSE and resends_waiting(benefits)
                for stage in stages(benefits, fsp_targets, fsp_code, codes):
                    kept = hold.keep(stage.chosen) if hold else stage.chosen
                    # Read once in pay order: each pairing query costs seconds on a 50,000-payee payroll.
                    rows = list(in_pay_order(kept).values_list('id', 'code', 'amount', '_account_id', '_fsp_name'))
                    if hold:
                        held_by_paa += stage.chosen.count() - len(rows)
                    if not rows:
                        continue
                    origins = self._unapplied_origins(resend_pairs(kept)) if waiting else {}
                    if resends_only:
                        groups = [(MusePaymentType.UNAPPLIED, [r for r in rows if r[0] in origins])]
                    else:
                        groups = [(MusePaymentType.PAYMENT, [r for r in rows if r[0] not in origins])]

                    for payment_type, payees in groups:
                        # Per FSP (default), so each MUSE message has one provider; a stable sort keeps pay order.
                        coded = sorted(((fsp_code_of(r[4] or None, codes) if per_fsp else '',) + r for r in payees),
                                       key=lambda row: row[0])
                        counts = Counter(row[0] for row in coded)
                        for code, group in groupby(coded, key=lambda row: row[0]):
                            group = (row[1:] for row in group)
                            count = counts[code]
                            size = min(max_size, count) if max_size else count
                            total = -(-count // size)

                            group_id = uuid.uuid4()
                            now = datetime.now(tz=timezone.utc)
                            # Approved on the original paylist.
                            resend = payment_type == MusePaymentType.UNAPPLIED
                            if not resend and disbursement is None:
                                from tasaf_payment.disbursement import DisbursementService
                                disbursement = DisbursementService(self.user).create(payroll_id, payment_cycle_id)
                            for seq in range(1, total + 1):
                                paylist = Paylist(
                                    payroll_id=payroll_id,
                                    payment_cycle_id=payment_cycle_id,
                                    batch_type=stage.stored_type,
                                    destination=destination,
                                    payment_type=payment_type,
                                    status=PaylistStatus.APPROVED if resend else PaylistStatus.PENDING_APPROVAL,
                                    approved_at=now if resend else None,
                                    json_ext={'approved_by': 'original paylist + PCT decision'} if resend else {},
                                    generated_at=now,
                                    batch_group=group_id,
                                    disbursement=None if resend else disbursement,
                                    batch_sequence=seq,
                                    batch_total=total,
                                )
                                paylist.save(user=self.user)
                                written = 0
                                while written < size:
                                    batch = list(islice(group, min(2000, size - written)))
                                    if not batch:
                                        break
                                    item_objs = [
                                        self._build_paylist_item(
                                            paylist, BenefitConsumption(id=bid, code=bcode, amount=amount),
                                            account_id, fsp_name, now, user_pk, origins.get(bid), fees)
                                        for bid, bcode, amount, account_id, fsp_name in batch
                                    ]
                                    assign_end_to_end_ids(item_objs)
                                    PaylistItem.objects.bulk_create(item_objs, batch_size=2000)
                                    written += len(batch)
                                created.append({
                                    'paylist_uuid':   str(paylist.uuid),
                                    'batch_type':     stage.stored_type,
                                    'fsp_code':       code or None,
                                    'payment_type':   payment_type,
                                    'batch_sequence': seq,
                                    'batch_total':    total,
                                    'item_count':     written,
                                })

                if not created:
                    if held_by_paa:
                        return {'success': False, 'error': _("tasaf_payment.error.paa_all_held")}
                    if held_by_pre_audit:
                        return {'success': False, 'error': _("tasaf_payment.error.pre_audit_all_held")}
                    return {'success': False, 'error': _("tasaf_payment.error.no_eligible_accounts")}
                if disbursement is not None and sign:
                    from tasaf_payment.disbursement import DisbursementService
                    try:
                        DisbursementService(self.user).request_signatures(disbursement)
                    except ValueError as exc:
                        transaction.set_rollback(True)
                        return {'success': False, 'error': str(exc)}

            total_items = sum(c['item_count'] for c in created)
            if skipped_on_paylist:
                logger.info("PaylistService.generate: payroll=%s skipped %d benefit(s) already on a paylist",
                            payroll_id, skipped_on_paylist)
            logger.info(
                "PaylistService.generate: payroll=%s batch_type=%s → %d paylist(s), %d item(s) (max_size=%s, user=%s)",
                payroll_id, batch_type, len(created), total_items, max_size or 'unlimited', self.user.username,
            )
            return {
                'success': True,
                'error': None,
                'paylists': created,
                'paylist_count': len(created),
                'total_items': total_items,
                'paylist_uuid': created[0]['paylist_uuid'],
                'item_count': total_items,
                'disbursement_id': str(disbursement.id) if disbursement else None,
                'disbursement_code': disbursement.code if disbursement else None,
                'skipped_on_paylist': skipped_on_paylist,
                'held_by_paa_review': held_by_paa,
                'held_by_pre_audit': held_by_pre_audit,
            }

        except Exception as exc:
            logger.exception("PaylistService.generate failed")
            return output_exception(
                model_name="Paylist",
                method="generate",
                exception=exc,
            )

    def payrolls_to_generate(self):
        """Approved payrolls with payees not on a paylist: payees left and ready to pay, counted in the database."""
        from payroll.models import BenefitConsumptionStatus, PayrollBenefitConsumption
        from tasaf_payment.carryover import carried_q
        from tasaf_payment.paa import excluded_beneficiaries, released_districts, review_required
        payrolls = list(self.disbursable_payrolls().select_related('payment_cycle').order_by('-date_created'))
        if not payrolls:
            return []
        pending = PayrollBenefitConsumption.objects.filter(
            payroll_id__in=[p.id for p in payrolls], is_deleted=False,
            benefit__status=BenefitConsumptionStatus.ACCEPTED, benefit__is_deleted=False,
        ).filter(~Exists(benefits_on_a_paylist().filter(benefit_consumption_id=OuterRef('benefit_id'))))
        totals = list(pending.order_by().values('payroll_id').annotate(
            n=Count('benefit_id', distinct=True), total=Sum('benefit__amount')))
        left = {t['payroll_id']: t['n'] for t in totals}
        amount_left = {t['payroll_id']: t['total'] for t in totals}
        individual = OuterRef('benefit__individual_id')
        held = {p.id: p.payment_cycle for p in payrolls if left.get(p.id) and review_required(p.payment_cycle)}
        ready = _count_per_payroll(pending.exclude(payroll_id__in=list(held)).filter(eligible_account_exists(individual)))
        for payroll_id, cycle in held.items():
            ready.update(_count_per_payroll(pending.filter(payroll_id=payroll_id).exclude(carried_q('benefit__')).filter(
                eligible_account_exists(individual, released_districts(cycle.id), excluded_beneficiaries(cycle.id)))))
        if self._resolve_destination(None) == PaymentDestination.MUSE:
            for payroll_id, resends in _ready_resends(pending, held).items():
                ready[payroll_id] = ready.get(payroll_id, 0) - resends
        return [{**_payroll_row(payroll), 'payees_left': left[payroll.id], 'ready': max(ready.get(payroll.id, 0), 0),
                 'amount_left': str(amount_left.get(payroll.id) or 0)} for payroll in payrolls if left.get(payroll.id)]

    def payrolls_with_payees_left(self):
        """The payrolls payrolls_to_generate lists, without counting: one EXISTS each, for a quick first list."""
        from payroll.models import BenefitConsumptionStatus, PayrollBenefitConsumption
        left = PayrollBenefitConsumption.objects.filter(
            payroll_id=OuterRef('id'), is_deleted=False,
            benefit__status=BenefitConsumptionStatus.ACCEPTED, benefit__is_deleted=False,
        ).filter(~Exists(benefits_on_a_paylist().filter(benefit_consumption_id=OuterRef('benefit_id'))))
        payrolls = (self.disbursable_payrolls().filter(Exists(left))
                    .select_related('payment_cycle').order_by('-date_created'))
        return [_payroll_row(payroll) for payroll in payrolls]

    @check_authentication

    def preview_generation(self, payroll_id, batch_type, destination=None, fsp_code=None):
        """What generating this batch would do, without writing anything: who is included (count,
        amounts, per channel and FSP in the Reports summary layout), who is left out and why, and what
        will cause trouble later. Pairs benefits exactly as generate_sync does. A list of payrolls (one
        window) is previewed as one batch: each benefit is paired on its own, so the sum is the same."""
        from payroll.models import BenefitConsumption, BenefitConsumptionStatus, Payroll, PayrollBenefitConsumption
        from tasaf_payment.apps import TasafPaymentConfig
        from tasaf_payment.charges import ChargeError, gross_up
        from tasaf_payment.models import FspProfile
        from tasaf_payment.payable import Hold, account_field, resend_pairs, resends_waiting, stages
        from tasaf_payment.reports import finish_rows
        from tasaf_payment.summary import household_of, provider_rows
        from tasaf_payment.unapplied import provider_changed, resend_origins

        payroll_ids = list(payroll_id) if isinstance(payroll_id, (list, tuple)) else [payroll_id]
        if not payroll_ids:
            return {'success': False, 'error': _("tasaf_payment.error.window_no_approved_payroll")}
        for one in payroll_ids:
            error = self.payroll_status_error(one)
            if error:
                return {'success': False, 'error': error}
        destination = self._resolve_destination(destination)
        targets = PREVIEW_TARGETS.get(batch_type)
        if destination is None or targets is None:
            return {'success': False, 'error': _("tasaf_payment.validation.invalid_batch_type")}

        accepted = BenefitConsumption.objects.filter(
            id__in=PayrollBenefitConsumption.objects.filter(payroll_id__in=payroll_ids, is_deleted=False)
            .values('benefit_id'),
            status=BenefitConsumptionStatus.ACCEPTED, is_deleted=False,
        )
        accepted_count = accepted.count()
        benefits = not_on_a_paylist(accepted)
        charges_on = bool(TasafPaymentConfig.apply_withdrawal_charges)
        profiles = {p.fsp_code: p for p in FspProfile.objects.filter(is_deleted=False)}
        codes, fsp_codes = {}, set()
        excluded = {'ALREADY_ON_PAYLIST': accepted_count - benefits.count(), 'OTHER_FSP': 0, 'UNAPPLIED_RESEND': 0,
                    'PAA_REVIEW': 0}
        cycle = getattr(Payroll.objects.filter(id=payroll_ids[0]).select_related('payment_cycle').first(),
                        'payment_cycle', None)
        from tasaf_payment.findings import without_held
        benefits, excluded['PRE_AUDIT_FINDING'] = without_held(benefits, cycle)
        hold = Hold.of(cycle)
        # Pairing payees with accounts is the costly query: run it as few times as possible.
        any_resend = destination == PaymentDestination.MUSE and resends_waiting(benefits)
        channels, per_fsp, warnings = [], {}, []
        net_total = gross_total = 0
        included = 0

        for stage in stages(benefits, targets, fsp_code, codes):
            fsp_codes.update(fsp_code_of(name, codes) for name in stage.names)
            kept = hold.keep(stage.chosen) if hold else stage.chosen
            resends = []
            if any_resend:
                pairs = resend_pairs(kept)
                origins = resend_origins([b.id for b, _ in pairs])
                resends = [b.id for b, a in pairs if b.id in origins and not provider_changed(origins[b.id], a)]
            excluded['UNAPPLIED_RESEND'] += len(resends)
            paid = (kept.exclude(id__in=resends) if resends else kept).annotate(_group_id=account_field('group_id'))
            rows = {code: row for (code,), row in provider_rows(
                paid, fsp_name='_fsp_name', ext='json_ext', household=household_of('json_ext', '_group_id'),
                net='amount', charge=Value(0), code_for=fsp_code_of, cache=codes, names=stage.names).items()}
            kept_count = sum(row['items'] for row in rows.values()) + len(resends)
            chosen = stage.chosen.count() if hold else kept_count
            excluded['OTHER_FSP'] += (stage.candidates.count() if fsp_code else chosen) - chosen
            excluded['PAA_REVIEW'] += chosen - kept_count
            charges, no_band = {}, {}
            if charges_on:
                for name, amount, count in (paid.order_by().values('_fsp_name', 'amount').annotate(n=Count('id'))
                                            .values_list('_fsp_name', 'amount', 'n')):
                    code = fsp_code_of(name, codes)
                    try:
                        charge = gross_up(name, amount)[1]
                    except ChargeError:
                        no_band[code] = no_band.get(code, 0) + count
                        continue
                    charges[code] = charges.get(code, 0) + charge * count
            channel_net = channel_gross = 0
            for code, row in rows.items():
                row['withdrawal_charges'] = charges.get(code, 0)
                gross = row['total_paid'] + row['withdrawal_charges']
                per_fsp[code] = {'fsp_code': code, 'payments': per_fsp.get(code, {}).get('payments', 0) + row['items'],
                                 'gross': per_fsp.get(code, {}).get('gross', 0) + gross}
                channel_net += row['total_paid']
                channel_gross += gross

            if destination == PaymentDestination.MUSE:
                for code, row in sorted(rows.items()):
                    p = profiles.get(code)
                    if not (p and p.bank_name and p.bic and p.fsp_type):
                        warnings.append({'code': 'FSP_MISSING_MUSE_DETAILS', 'fsp_code': code,
                                         'payments': row['items'], 'awaiting_muse': stage.fsp_type == 'MOBILE'})
            for code, count in sorted(no_band.items()):
                warnings.append({'code': 'NO_CHARGE_BAND', 'fsp_code': code, 'payments': count})

            summary_rows, totals = finish_rows(rows)
            count = totals['items']
            channels.append({'batch_type': stage.stored_type, 'included': count,
                             'net_total': float(channel_net), 'gross_total': float(channel_gross),
                             'rows': [_jsonable(r) for r in summary_rows], 'totals': _jsonable(totals)})
            included += count
            net_total += channel_net
            gross_total += channel_gross

        channel_types = [t for t, _ in targets]
        missing = list(benefits.exclude(eligible_account_exists(OuterRef('individual_id'), fsp_types=channel_types))
                       .values_list('individual_id', flat=True))
        reasons = combined_exclusion_reasons(list(set(missing)), channel_types)
        for individual in missing:
            reason = reasons.get(individual, 'NO_ACCOUNT')
            excluded[reason] = excluded.get(reason, 0) + 1

        return {
            'success': True,
            'accepted': accepted_count,
            'included': included,
            'net_total': float(net_total),
            'gross_total': float(gross_total),
            'charges_applied': charges_on,
            'channels': channels,
            'per_fsp': sorted(({**r, 'gross': float(r['gross'])} for r in per_fsp.values()),
                              key=lambda r: -r['payments']),
            'fsp_codes': sorted(fsp_codes),
            'excluded': {k: v for k, v in excluded.items() if v},
            'warnings': warnings,
        }

    def _unapplied_origins(self, pairs):
        from tasaf_payment.unapplied import PROVIDER_CHANGED, provider_code, provider_changed, resend_origins
        origins = resend_origins([benefit.id for benefit, _ in pairs])
        for benefit, account in pairs:
            origin = origins.get(benefit.id)
            if origin is None or not provider_changed(origin, account):
                continue
            ext = dict(origin.json_ext or {})
            ext[UNAPPLIED_ACTION_KEY] = {**ext[UNAPPLIED_ACTION_KEY], 'action': UnappliedAction.WITHDRAW,
                                         'auto': PROVIDER_CHANGED, 'new_provider': provider_code(account),
                                         'changed_by': getattr(self.user, 'username', None),
                                         'changed_at': datetime.now(tz=timezone.utc).isoformat()}
            origin.json_ext = ext
            origin.save(user=self.user)
            del origins[benefit.id]
        return origins

    def _build_paylist_item(self, paylist, benefit, account_id, fsp_name, now, user_pk, origin=None, fees=None):
        """One line, grossed up when charges are on; a missing tariff band is flagged, never charged as zero."""
        from tasaf_payment.apps import TasafPaymentConfig
        net = benefit.amount
        charge = None
        gross = net
        note = None
        if origin is not None:
            net, charge, gross = origin.net_amount, origin.charge_amount, origin.amount
        elif TasafPaymentConfig.apply_withdrawal_charges:
            fees = {} if fees is None else fees
            key = (fsp_name, benefit.amount)
            if key not in fees:
                from tasaf_payment.charges import ChargeError, gross_up
                try:
                    fees[key] = (gross_up(fsp_name, benefit.amount), None)
                except ChargeError as exc:
                    fees[key] = ((net, charge, gross), {'charge_error': exc.code, 'detail': exc.message})
            (net, charge, gross), note = fees[key]
        return PaylistItem(
            id=uuid.uuid4(),
            paylist=paylist,
            payment_account_id=account_id,
            benefit_consumption=benefit,
            amount=gross,
            net_amount=net,
            charge_amount=charge,
            status=PaylistItemStatus.PENDING,
            is_deleted=False,
            version=1,
            date_created=now,
            date_updated=now,
            user_created_id=user_pk,
            user_updated_id=user_pk,
            json_ext=note or {},
            org_end_to_end_id=original_end_to_end_id(origin) if origin is not None else None,
        )

    def approve(self, paylist_uuid: str) -> dict:
        """Sign the current step of the two-person approval; a paylist without one is refused."""
        try:
            paylist = Paylist.objects.get(uuid=paylist_uuid, is_deleted=False)
            if paylist.status != PaylistStatus.PENDING_APPROVAL:
                logger.info("PaylistService.approve: paylist %s is %s", paylist_uuid, paylist.status)
                return {'success': False,
                        'error': _("tasaf_payment.error.paylist_not_pending_approval")}
            refusal = _wrong_type_refusal(paylist) or _closed_cycle_refusal(paylist.payment_cycle_id)
            if refusal:
                return refusal
            if paylist.disbursement_id:
                return {'success': False, 'error': _("tasaf_payment.error.signed_on_disbursement")}

            appr = open_approval_request(paylist)
            if not appr:
                logger.error("PaylistService.approve: paylist %s has no open approval request", paylist_uuid)
                return {'success': False, 'error': _("tasaf_payment.error.no_approval_request")}

            from approval.services import ApprovalService
            step = appr.steps.filter(order=appr.current_step_order, is_deleted=False).first()
            res = ApprovalService(self.user).approve(str(appr.id), str(step.id))
            if not res.get('success'):
                return {'success': False,
                        'error': (res.get('message') or res.get('detail')
                                  or _("tasaf_payment.error.approval_failed"))}
            paylist.refresh_from_db()  # adapter sets APPROVED once the final step is signed
            if paylist.status == PaylistStatus.PENDING_APPROVAL:
                # A part signature counts as activity on the recent-first list.
                Paylist.objects.filter(id=paylist.id).update(date_updated=datetime.now(tz=timezone.utc))
            logger.info("PaylistService.approve: paylist=%s step advanced (status=%s, user=%s)",
                        paylist_uuid, paylist.status, self.user.username)
            return {'success': True, 'error': None, 'status': paylist.status}

        except Paylist.DoesNotExist:
            return {'success': False, 'error': _("tasaf_payment.error.paylist_not_found")}
        except Exception as exc:
            logger.exception("PaylistService.approve failed")
            return output_exception(model_name="Paylist", method="approve", exception=exc)

    @check_authentication
    def submit(self, paylist_uuid: str) -> dict:
        """Queue the send on the worker; a big paylist outlasts the web request."""
        refusal = (_closed_cycle_refusal(Paylist.objects.filter(uuid=paylist_uuid).values_list(
            'payment_cycle_id', flat=True).first())
                   or _releaser_refusal(paylist_uuid, self.user) or _breakdown_refusal(paylist_uuid)
                   or _claim_submit(paylist_uuid, self.user))
        if refusal:
            return refusal
        try:
            from tasaf_payment.tasks import submit_paylist_task
            submit_paylist_task.delay(str(paylist_uuid), self.user.id)
            return {'success': True, 'error': None, 'outcome': QUEUED}
        except Exception:  # noqa: BLE001 — no broker: send inline
            logger.warning("Paylist %s: enqueue failed, submitting inline", paylist_uuid, exc_info=True)
        return self.send_now(paylist_uuid)

    @check_authentication
    def send_now(self, paylist_uuid: str) -> dict:
        """APPROVED → SUBMITTED. A MUSE paylist becomes SUBMITTED only once GovESB accepts
        its message (or in RECORD_ONLY mode); otherwise it stays APPROVED."""
        try:
            result = self._submit(paylist_uuid)
        finally:
            _release_submit(paylist_uuid)
        if result.get('error') in SUBMIT_ERROR_TEXT:
            result['error'] = SUBMIT_ERROR_TEXT[result['error']]
        _record_submit(paylist_uuid, self.user, result)
        return result

    def _submit(self, paylist_uuid: str) -> dict:
        try:
            paylist = Paylist.objects.get(uuid=paylist_uuid, is_deleted=False)
            if paylist.status not in (PaylistStatus.APPROVED, PaylistStatus.REJECTED):
                logger.info("PaylistService.submit: paylist %s is %s", paylist_uuid, paylist.status)
                return {'success': False, 'error': _("tasaf_payment.error.paylist_not_approved")}
            refusal = _wrong_type_refusal(paylist)
            if refusal:
                return refusal
            duplicates = paid_elsewhere(paylist).count()
            if duplicates:
                logger.warning("PaylistService.submit: paylist %s refused, %d benefit(s) paid elsewhere",
                               paylist_uuid, duplicates)
                return {'success': False, 'outcome': 'REFUSED',
                        'error': f'{duplicates} payment(s) on this paylist are already paid, or being paid, '
                                 f'on another paylist; submitting would pay them twice'}
            no_hhid = bad_account = 0
            if paylist.destination == PaymentDestination.MUSE:
                from tasaf_payment.muse.rejection import withdraw_invalid_account_numbers, withdraw_without_payee_code
                no_hhid = withdraw_without_payee_code(paylist, self.user)
                bad_account = withdraw_invalid_account_numbers(paylist, self.user)
            pending = paylist.items.filter(is_deleted=False, status=PaylistItemStatus.PENDING)
            if not pending.exists():
                now = '; '.join(filter(None, [f'{no_hhid} for an invalid HHID' if no_hhid else '',
                                              f'{bad_account} for an invalid account number' if bad_account else '']))
                return {'success': False, 'outcome': 'REFUSED',
                        'error': 'No payee is left on this paylist to send; every payee was taken out'
                                 + (f' ({now} now)' if now else '')}
            if paylist.payment_type == MusePaymentType.UNAPPLIED:
                from tasaf_payment.unapplied import resend_mismatches
                mismatched = len(resend_mismatches(paylist))
                if mismatched:
                    return {'success': False, 'outcome': 'REFUSED',
                            'error': f'{mismatched} re-sent payment(s) no longer match the payment MUSE returned '
                                     f'(provider or amount changed); withdraw them and generate again'}
            unpayable = unpayable_items(paylist).count()
            if unpayable:
                logger.warning("PaylistService.submit: paylist %s refused, %d account(s) not cleared",
                               paylist_uuid, unpayable)
                return {'success': False, 'outcome': 'REFUSED',
                        'error': f'{unpayable} payment(s) on this paylist go to an account that is no longer '
                                 f'verified and pre-audited; it cannot be sent until they are'}
            from tasaf_payment.breakdown import batch_breakdown, refusal as breakdown_refusal
            breakdown = batch_breakdown(paylist)
            problem = breakdown_refusal(breakdown)
            if problem:
                return {'success': False, 'outcome': 'REFUSED', 'error': problem}
            if paylist.status == PaylistStatus.REJECTED:
                _start_new_muse_attempt(paylist, self.user)

            result = None
            if paylist.destination == PaymentDestination.MUSE:
                from tasaf_payment.muse.sender import MuseSender
                result = MuseSender(self.user).send(paylist, self.GOVESB_TOPIC_PAYMENT_SUBMIT)
                if not result.submitted and not _replied_during_send(paylist):
                    logger.info("PaylistService.submit: paylist=%s not submitted (%s): %s", paylist_uuid,
                                result.outcome, f'{len(result.problems)} schema problem kind(s)'
                                if result.problems else result.message)
                    return {'success': False, 'error': _withdrawn_note(no_hhid, bad_account) + result.message,
                            'outcome': result.outcome, 'withdrawn_no_hhid': no_hhid,
                            'withdrawn_invalid_account': bad_account}
            else:
                self._publish_paylist(paylist)

            paylist = _mark_submitted(paylist, self.user, breakdown)

            from tasaf_payment.muse.sender import apply_reply
            ack = apply_reply(result)
            logger.info("PaylistService.submit: paylist=%s (user=%s) ack=%s", paylist_uuid, self.user.username, ack)
            return {'success': True, 'error': None, 'muse_ack': ack, 'withdrawn_no_hhid': no_hhid,
                    'withdrawn_invalid_account': bad_account,
                    'message': _withdrawn_note(no_hhid, bad_account).rstrip('; ')}

        except Paylist.DoesNotExist:
            return {'success': False, 'error': _("tasaf_payment.error.paylist_not_found")}
        except Exception as exc:
            logger.exception("PaylistService.submit failed")
            return output_exception(model_name="Paylist", method="submit", exception=exc)

    def _publish_paylist(self, paylist: Paylist) -> None:
        """GePG only: the flat payload over GovESB, fail-soft. MUSE paylists go through
        ``muse.sender.MuseSender``."""
        items = list(paylist.items.select_related('payment_account').all())
        payload = {
            'paylist_uuid':   str(paylist.uuid),
            'destination':    paylist.destination,
            'batch_type':     paylist.batch_type,
            'batch_group':    str(paylist.batch_group) if paylist.batch_group else None,
            'batch_sequence': paylist.batch_sequence,
            'batch_total':    paylist.batch_total,
            'item_count':     len(items),
            'items': [
                {
                    'item_uuid':      str(item.uuid),
                    'account_number': item.payment_account.account_number,
                    'fsp_name':       item.payment_account.fsp_name,
                    'fsp_type':       item.payment_account.fsp_type,
                    'amount':         str(item.amount),
                }
                for item in items
            ],
        }
        destination = paylist.destination or PaymentDestination.MUSE.value
        topic = self.GOVESB_TOPIC_PAYMENT_SUBMIT_BY_DESTINATION.get(
            destination, self.GOVESB_TOPIC_PAYMENT_SUBMIT,
        )
        _govesb_publish(
            topic,
            payload,
            user_id=getattr(self.user, 'username', None),
            context=f"paylist={paylist.uuid} dest={destination} items={len(items)}",
        )


GENERATION_FSP_TYPES = {'BANK': 'BANK', 'MNO': 'MOBILE'}
PREVIEW_TARGETS = {'BANK': [('BANK', 'BANK')], 'MNO': [('MOBILE', 'MNO')],
                   ALL_BATCH_TYPES: [('BANK', 'BANK'), ('MOBILE', 'MNO')]}


def _jsonable(row):
    return {k: float(v) if isinstance(v, Decimal) else v for k, v in row.items()}


def eligible_accounts(fsp_types=None, released=None, excluded=None):
    """The payment rule, the only copy: primary account, VERIFIED, pre-audit PASSED, household with a P3 HHID,
    of these channels (MOBILE only with a valid number); with released/excluded, also the PAA review hold."""
    from tasaf_payment.msisdn import MSISDN_DB_PATTERN
    from tasaf_payment.paa import GB_DISTRICT
    from tasaf_payment.payee_code import HHID_DB_PATTERN
    channel = Q()
    for fsp_type in fsp_types or [t for t, _ in PREVIEW_TARGETS[ALL_BATCH_TYPES]]:
        channel |= Q(fsp_type=fsp_type, account_number__regex=MSISDN_DB_PATTERN) if fsp_type == 'MOBILE' \
            else Q(fsp_type=fsp_type)
    qs = PaymentAccount.objects.filter(
        channel,
        group__code__regex=HHID_DB_PATTERN,
        verification_status=VerificationStatus.VERIFIED,
        pre_audit_status=PreAuditStatus.PASSED,
        is_primary=True,
        is_deleted=False,
    )
    if released is not None:
        qs = qs.filter(**{f'{GB_DISTRICT}__in': released}).exclude(group_beneficiary_id__in=excluded or ())
    return qs


def accounts_of(accounts, individual_ref):
    # One filter() call, so both conditions apply to the same membership row.
    return accounts.filter(group__groupindividuals__individual_id=individual_ref,
                           group__groupindividuals__is_deleted=False)


def eligible_account_exists(individual_ref, released=None, excluded=None, fsp_types=None):
    return Exists(accounts_of(eligible_accounts(fsp_types, released, excluded), individual_ref))


def _payroll_row(payroll):
    cycle = payroll.payment_cycle
    return {'id': str(payroll.id), 'name': payroll.name, 'channel': payroll.payment_method or None,
            'payment_cycle_id': str(cycle.id) if cycle else None, 'payment_cycle_code': getattr(cycle, 'code', None),
            'start_date': str(cycle.start_date) if cycle and cycle.start_date else None,
            'end_date': str(cycle.end_date) if cycle and cycle.end_date else None}


def fsp_code_of(fsp_name, cache):
    from tasaf_payment.charges import ChargeError, resolve_fsp_code
    if fsp_name not in cache:
        try:
            cache[fsp_name] = resolve_fsp_code(fsp_name)
        except ChargeError:
            cache[fsp_name] = fsp_name or '—'
    return cache[fsp_name]


def exclusion_reasons(individual_ids, fsp_type):
    """Why each individual has no payable account of this channel: the stage it is closest to."""
    rows = PaymentAccount.objects.filter(
        group__groupindividuals__individual_id__in=individual_ids,
        group__groupindividuals__is_deleted=False,
        is_primary=True, is_deleted=False,
    ).values_list('group__groupindividuals__individual_id', 'fsp_type',
                  'verification_status', 'pre_audit_status', 'account_number', 'group__code')
    by_individual, no_hhid = {}, set()
    for individual, account_type, verification, pre_audit, number, code in rows:
        by_individual.setdefault(individual, []).append((account_type, verification, pre_audit, number))
        if not has_p3_hhid(code):
            no_hhid.add(individual)
    reasons = {}
    for individual in individual_ids:
        accounts = by_individual.get(individual, [])
        own = [a for a in accounts if a[0] == fsp_type]
        if not accounts:
            reasons[individual] = 'NO_ACCOUNT'
        elif not own:
            reasons[individual] = 'OTHER_CHANNEL'
        elif individual in no_hhid:
            reasons[individual] = 'NO_P3_HHID'
        elif any(v == VerificationStatus.VERIFIED and p == PreAuditStatus.PASSED for _, v, p, _ in own):
            reasons[individual] = 'INVALID_MOBILE_NUMBER'
        elif any(v == VerificationStatus.VERIFIED for _, v, _, _ in own):
            reasons[individual] = 'PRE_AUDIT_NOT_PASSED'
        else:
            reasons[individual] = 'NOT_VERIFIED'
    return reasons


def combined_exclusion_reasons(individual_ids, fsp_types):
    per_type = [exclusion_reasons(individual_ids, t) for t in fsp_types]
    reasons = {}
    for individual in individual_ids:
        found = [r[individual] for r in per_type if r.get(individual) != 'OTHER_CHANNEL']
        reasons[individual] = found[0] if found else 'OTHER_CHANNEL'
    return reasons


def benefits_on_a_paylist():
    """Benefit ids already on a live paylist. A benefit is paid from one paylist only; a batch
    rejected at approval releases its benefits, and so does a payee returned unpaid unless it was carried
    into the next window."""
    from tasaf_payment.carryover import carried_q
    return PaylistItem.objects.filter(
        is_deleted=False, paylist__is_deleted=False, benefit_consumption__isnull=False,
    ).exclude(paylist__status=PaylistStatus.REJECTED_AT_APPROVAL).exclude(
        returned_for_repayment() & ~carried_q()).values('benefit_consumption_id')


def _count_per_payroll(payroll_benefits):
    return dict(payroll_benefits.order_by().values('payroll_id').annotate(n=Count('benefit_id', distinct=True))
                .values_list('payroll_id', 'n'))


def _ready_resends(pending, held):
    """{payroll_id: payees left that the Unapplied page re-sends (same provider), so Generate skips them}."""
    from payroll.models import BenefitConsumption
    from tasaf_payment.payable import Hold, resend_pairs, stages
    from tasaf_payment.unapplied import RESEND_ACTIONS, provider_changed, resend_origins
    ids = list(PaylistItem.objects.filter(
        benefit_consumption_id__in=pending.values('benefit_id'), is_deleted=False, status=PaylistItemStatus.UNAPPLIED,
        **{f'json_ext__{UNAPPLIED_ACTION_KEY}__action__in': list(RESEND_ACTIONS)},
    ).values_list('benefit_consumption_id', flat=True).distinct())
    if not ids:
        return {}
    origins = resend_origins(ids)
    counts = {}
    for payroll_id in set(pending.filter(benefit_id__in=ids).values_list('payroll_id', flat=True)):
        rows = BenefitConsumption.objects.filter(
            id__in=pending.filter(payroll_id=payroll_id, benefit_id__in=ids).values('benefit_id'))
        hold = Hold(held[payroll_id]) if payroll_id in held else None
        counts[payroll_id] = sum(
            1 for stage in stages(rows, PREVIEW_TARGETS[ALL_BATCH_TYPES])
            for b, a in resend_pairs(hold.keep(stage.chosen) if hold else stage.chosen)
            if b.id in origins and not provider_changed(origins[b.id], a))
    return counts


def not_on_a_paylist(benefits):
    return benefits.filter(~Exists(benefits_on_a_paylist().filter(benefit_consumption_id=OuterRef('pk'))))


def withdrawn_awaiting_payment(payroll_id):
    from tasaf_payment.carryover import carried_q
    from tasaf_payment.withdrawn_hold import LAPSED_KEY
    paid = PaylistItem.objects.filter(is_deleted=False, paylist__is_deleted=False, status=PaylistItemStatus.PROCESSED,
                                      benefit_consumption_id=OuterRef('benefit_consumption_id'))
    return PaylistItem.objects.filter(
        held_for_payment(), ~Exists(paid), is_deleted=False, paylist__is_deleted=False, paylist__payroll_id=payroll_id,
    ).exclude(json_ext__has_key=LAPSED_KEY).exclude(carried_q())


LOCKED_PAYMENT_FIELDS = ('account_number', 'fsp_name', 'fsp_type', 'account_name')
PAYLIST_FINISHED_STATUSES = (PaylistStatus.CLOSED, PaylistStatus.REJECTED_AT_APPROVAL)


def account_paid_at(account_id):
    item = (PaylistItem.objects.filter(payment_account_id=account_id, is_deleted=False,
                                       status=PaylistItemStatus.PROCESSED)
            .order_by('-settled_at', '-date_updated').first())
    return (item.settled_at or item.date_updated) if item else None


CHANNEL_LABELS = {'BANK': 'Bank', 'MNO': 'Mobile money'}


def _tzs(amount):
    return f'TZS {amount or 0:,.2f}'.replace('.00', '')


def _person(user):
    i_user = getattr(user, 'i_user', None)
    name = ' '.join(p for p in (getattr(i_user, 'other_names', None), getattr(i_user, 'last_name', None)) if p)
    return name or getattr(user, 'username', None) or '?'


def open_approval_request(paylist):
    """The paylist's open (PENDING) approval request, if any."""
    from approval.models import ApprovalRequest, RequestStatus
    return (ApprovalRequest.objects.filter(object_id=str(paylist.id), status=RequestStatus.PENDING, is_deleted=False)
            .select_related('flow').order_by('-date_created').first())


def approval_progress(paylist, user):
    """Signatures so far and whether ``user`` may sign next; None unless awaiting approval."""
    if paylist.status != PaylistStatus.PENDING_APPROVAL:
        return None
    if paylist.disbursement_id:
        from tasaf_payment.disbursement import progress
        found = progress(paylist.disbursement, user)
        if found:
            return {**found, 'canSign': False, 'reason': 'approval.on_disbursement',
                    'disbursementId': str(paylist.disbursement_id), 'disbursementCode': paylist.disbursement.code}
    from approval.models import ApprovalDecision
    from approval.services import REQUESTER_REFUSAL, ApprovalService
    req = open_approval_request(paylist)
    if not req:
        return {'total': 0, 'signed': [], 'canSign': False,
                'reason': _("tasaf_payment.error.no_approval_request")}
    steps = list(req.steps.filter(is_deleted=False).order_by('order'))
    current = next((s for s in steps if s.order == req.current_step_order), None)
    signed = [{'step': d.step.order, 'label': d.step.label, 'by': _person(d.approver), 'at': d.decided_at.isoformat()}
              for d in ApprovalDecision.objects.filter(step__approval_request=req, decision='APPROVED', is_deleted=False)
              .select_related('step', 'approver__i_user').order_by('step__order')]
    reason = ApprovalService(user).sign_refusal(req, current)
    if reason == _(REQUESTER_REFUSAL):
        reason = 'approval.requester_cannot_approve'
    return {'total': len(steps), 'current': req.current_step_order, 'currentLabel': getattr(current, 'label', None),
            'signed': signed, 'canSign': not reason, 'reason': reason}


def describe_paylist(paylist):
    """The approval summary of a paylist in words: what is paid, to whom, how much, through what."""
    from tasaf_payment.models import PaylistItem

    payroll = paylist.payroll
    cycle = paylist.payment_cycle
    plan = getattr(payroll, 'payment_plan', None)
    programme = None
    if plan is not None and plan.benefit_plan_id:
        try:
            programme = getattr(plan.benefit_plan, 'name', None)
        except Exception:
            programme = None
    items = PaylistItem.objects.filter(paylist=paylist, is_deleted=False)
    totals = items.aggregate(count=Count('id'), net=Sum('net_amount'), charges=Sum('charge_amount'),
                             total=Sum('amount'))
    fsps = sorted(set(items.values_list('payment_account__fsp_name', flat=True)) - {None, ''})
    channel = CHANNEL_LABELS.get(paylist.batch_type, paylist.batch_type)
    destination = paylist.get_destination_display() if paylist.destination else 'MUSE'
    provider = fsps[0] if len(fsps) == 1 else None
    title = ' · '.join(p for p in (getattr(payroll, 'name', None), channel, provider) if p) or 'Paylist'
    if (paylist.batch_total or 1) > 1:
        title += f' (batch {paylist.batch_sequence} of {paylist.batch_total})'
    details = [
        ('Programme', programme),
        ('Payroll', getattr(payroll, 'name', None)),
        ('Payment cycle', f'{cycle.code} ({cycle.start_date:%d %b %Y} – {cycle.end_date:%d %b %Y})'
         if cycle and cycle.start_date and cycle.end_date else getattr(cycle, 'code', None)),
        ('Channel', channel),
        ('Payments', f"{totals['count']:,}"),
        ('Total to pay', _tzs(totals['total'])),
        ('Paid to beneficiaries', _tzs(totals['net']) if totals['charges'] else None),
        ('Withdrawal charges', _tzs(totals['charges']) if totals['charges'] else None),
        ('Payment providers', ', '.join(fsps[:6]) + (f' and {len(fsps) - 6} more' if len(fsps) > 6 else '')
         if fsps else None),
        ('Sent to', destination),
        ('Generated', f'{paylist.generated_at:%d %b %Y %H:%M}' if paylist.generated_at else None),
    ]
    return {
        'title': title,
        'details': [{'label': label, 'value': value} for label, value in details if value],
        'effect': f'Once every step approves, the paylist can be submitted to {destination} for payment.',
    }


FIRST_PAYMENT_CHECK = 'first_payment_check'


def mark_first_payment_check(account, reference):
    sent = (account.json_ext or {}).get('verification_sent') or {}
    if not (sent.get('before_first_payment') or sent.get('after_change')):
        return
    account.json_ext = {**(account.json_ext or {}), FIRST_PAYMENT_CHECK: {
        'at': datetime.now(tz=timezone.utc).isoformat(), 'reference': reference or '',
        'account_number': account.account_number, 'fsp_name': account.fsp_name,
    }}


def first_payment_check_done(account):
    mark = (account.json_ext or {}).get(FIRST_PAYMENT_CHECK) or {}
    return mark.get('account_number') == account.account_number and mark.get('fsp_name') == account.fsp_name


def needs_first_payment_check(account, paid_or_in_flight=None):
    from tasaf_payment.apps import TasafPaymentConfig
    if not TasafPaymentConfig.require_first_payment_check or first_payment_check_done(account):
        return False
    if paid_or_in_flight is not None:
        return account.id not in paid_or_in_flight
    return not account_paid_at(account.id) and not account_payment_in_flight(account.id)


def _in_flight_items():
    return (PaylistItem.objects.filter(is_deleted=False, status=PaylistItemStatus.PENDING, paylist__is_deleted=False)
            .exclude(paylist__status__in=PAYLIST_FINISHED_STATUSES))


def account_payment_in_flight(account_id):
    return _in_flight_items().filter(payment_account_id=account_id).exists()


def accounts_paid_or_in_flight(account_ids):
    paid = PaylistItem.objects.filter(payment_account_id__in=account_ids, is_deleted=False,
                                      status=PaylistItemStatus.PROCESSED)
    in_flight = _in_flight_items().filter(payment_account_id__in=account_ids)
    return (set(paid.values_list('payment_account_id', flat=True))
            | set(in_flight.values_list('payment_account_id', flat=True)))


def paid_elsewhere(paylist):
    """Items of *paylist* whose benefit is already paid (PROCESSED), or being paid (on a paylist
    still with MUSE), on another paylist. Submitting them would pay the benefit twice."""
    mine = paylist.items.filter(is_deleted=False, status=PaylistItemStatus.PENDING)
    others = PaylistItem.objects.filter(
        is_deleted=False, paylist__is_deleted=False,
        benefit_consumption_id__in=mine.values('benefit_consumption_id'),
    ).exclude(paylist_id=paylist.id).filter(
        Q(status=PaylistItemStatus.PROCESSED)
        | Q(status=PaylistItemStatus.PENDING, paylist__status__in=PAYLIST_IN_FLIGHT_STATUSES))
    return mine.filter(benefit_consumption_id__in=others.values('benefit_consumption_id'))


def unpayable_items(paylist):
    return paylist.items.filter(is_deleted=False, status=PaylistItemStatus.PENDING).exclude(
        payment_account__verification_status=VerificationStatus.VERIFIED,
        payment_account__pre_audit_status=PreAuditStatus.PASSED,
        payment_account__is_deleted=False,
    )


def wrong_type_items(paylist):
    """Items whose account type does not match the paylist's batch type (BANK vs MNO/MOBILE)."""
    fsp_type = GENERATION_FSP_TYPES.get(paylist.batch_type)
    return paylist.items.filter(is_deleted=False).exclude(payment_account__fsp_type=fsp_type)


SUBMIT_ERROR_TEXT = {
    'tasaf_payment.error.paylist_not_approved':
        'Only an approved paylist, or one rejected by MUSE, can be submitted',
    'tasaf_payment.error.paylist_not_found': 'Paylist not found',
}


QUEUED = 'QUEUED'
BREAKDOWN_KEY = 'benefit_breakdown_at_submit'


def _releaser_refusal(paylist_uuid, user):
    """Whoever released a disbursement's batches does not submit them too."""
    released_by = Paylist.objects.filter(uuid=paylist_uuid).values_list('json_ext__released_by', flat=True).first()
    if released_by and released_by == str(getattr(user, 'id', '')):
        return {'success': False, 'outcome': 'REFUSED', 'error': _("tasaf_payment.error.releaser_cannot_submit")}
    return None


def _breakdown_refusal(paylist_uuid):
    from tasaf_payment.breakdown import batch_breakdown, refusal
    paylist = Paylist.objects.filter(uuid=paylist_uuid, is_deleted=False).select_related(
        'payroll__payment_plan').first()
    problem = refusal(batch_breakdown(paylist)) if paylist else None
    return {'success': False, 'outcome': 'REFUSED', 'error': problem} if problem else None
SUBMIT_LOCK_KEY = 'muse_submit_lock'
SUBMIT_LOCK_MINUTES = 30  # frees a paylist whose worker died mid-send


def submit_lock(paylist):
    """The running Submit's {'at', 'by'}; None when there is none or it expired."""
    held = (paylist.json_ext or {}).get(SUBMIT_LOCK_KEY)
    if not held:
        return None
    try:
        age = datetime.now(tz=timezone.utc) - datetime.fromisoformat(held['at'])
    except (KeyError, TypeError, ValueError):
        return None
    return held if age.total_seconds() < SUBMIT_LOCK_MINUTES * 60 else None


def _claim_submit(paylist_uuid, user):
    with transaction.atomic():
        paylist = Paylist.objects.select_for_update().filter(uuid=paylist_uuid, is_deleted=False).first()
        if not paylist:
            return {'success': False, 'outcome': 'REFUSED',
                    'error': SUBMIT_ERROR_TEXT['tasaf_payment.error.paylist_not_found']}
        if paylist.status not in (PaylistStatus.APPROVED, PaylistStatus.REJECTED):
            return {'success': False, 'outcome': 'REFUSED',
                    'error': SUBMIT_ERROR_TEXT['tasaf_payment.error.paylist_not_approved']}
        held = submit_lock(paylist)
        if held:
            return {'success': False, 'outcome': 'REFUSED',
                    'error': f"Already being sent to MUSE (submitted by {held.get('by')}); "
                             f"wait for the result before submitting again"}
        lock = {'at': datetime.now(tz=timezone.utc).isoformat(), 'by': getattr(user, 'username', None)}
        ext = {**(paylist.json_ext or {}), SUBMIT_LOCK_KEY: lock, 'muse_last_submit': {
            **lock, 'success': True, 'outcome': QUEUED, 'message': 'Being sent to MUSE', 'ack': None}}
        Paylist.objects.filter(pk=paylist.pk).update(json_ext=ext)
    return None


def _release_submit(paylist_uuid):
    try:
        with transaction.atomic():
            paylist = Paylist.objects.select_for_update().filter(uuid=paylist_uuid).first()
            if paylist and SUBMIT_LOCK_KEY in (paylist.json_ext or {}):
                ext = dict(paylist.json_ext)
                ext.pop(SUBMIT_LOCK_KEY)
                Paylist.objects.filter(pk=paylist.pk).update(json_ext=ext)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not release the submit lock on paylist %s: %s", paylist_uuid, exc)


def _withdrawn_note(no_hhid, bad_account=0):
    note = ''
    if no_hhid:
        note += f'{no_hhid} payee(s) without a P3 HHID were withdrawn (see Case Management); '
    if bad_account:
        note += f'{bad_account} payee(s) with an invalid account number were withdrawn (see Case Management); '
    return note


def _record_submit(paylist_uuid, user, result):
    error = result.get('error')
    if isinstance(error, dict):
        error = error.get('detail') or error.get('message')
    note = {
        'at': datetime.now(tz=timezone.utc).isoformat(),
        'by': getattr(user, 'username', None),
        'success': bool(result.get('success')),
        'outcome': result.get('outcome') or ('SENT' if result.get('success') else 'FAILED'),
        'message': str(error or result.get('detail') or result.get('message') or '')[:1000],
        'ack': result.get('muse_ack'),
    }
    try:
        ext = Paylist.objects.filter(uuid=paylist_uuid).values_list('json_ext', flat=True).first()
        if ext is None and not Paylist.objects.filter(uuid=paylist_uuid).exists():
            return
        Paylist.objects.filter(uuid=paylist_uuid).update(json_ext={**(ext or {}), 'muse_last_submit': note})
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not record the submit result on paylist %s: %s", paylist_uuid, exc)


def _wrong_type_refusal(paylist):
    count = wrong_type_items(paylist).count()
    if not count:
        return None
    logger.warning("Paylist %s refused: %d item(s) do not match batch type %s",
                   paylist.uuid, count, paylist.batch_type)
    return {'success': False, 'outcome': 'REFUSED',
            'error': f'{count} payment(s) on this {paylist.batch_type} paylist use an account of another '
                     f'type; a paylist must hold only {GENERATION_FSP_TYPES.get(paylist.batch_type)} accounts'}


def settle_item(item, settled_at=None, reference=None):
    """PENDING item -> PROCESSED (paid); closes the paylist once every item is terminal."""
    with transaction.atomic():
        item.status = PaylistItemStatus.PROCESSED
        item.settled_at = _parse_dt(settled_at) or datetime.now(tz=timezone.utc)
        if reference:
            item.muse_reference = reference
        item.save(user=inbound_audit_user(item))
        _close_paylist_if_complete(item.paylist)


def unapply_item(item, reason_code=None, reason_description=None, reference=None):
    user = inbound_audit_user(item)
    with transaction.atomic():
        ReturnFeedback(
            paylist_item=item,
            feedback_type=ReturnFeedbackType.UNAPPLIED,
            reason_code=reason_code,
            reason_description=reason_description,
        ).save(user=user)
        item.status = PaylistItemStatus.UNAPPLIED
        item.return_reason = reason_description
        if reference:
            item.muse_reference = reference
        item.json_ext = {**(item.json_ext or {}), 'returned_at': datetime.now(tz=timezone.utc).isoformat()}
        item.save(user=user)
        emit_muse_event(item.paylist, 'unapplied', description=reason_description)
        _close_paylist_if_complete(item.paylist)


def _start_new_muse_attempt(paylist, user):
    """A batch MUSE rejected goes back as a new message: next attempt number, new msgId and
    timestamp. referenceNo stays — it is the same batch."""
    ext = dict(paylist.json_ext or {})
    ext['muse_attempt'] = int(ext.get('muse_attempt') or 1) + 1
    ext.pop('muse_created_at', None)
    paylist.json_ext = ext
    paylist.muse_msg_id = None
    paylist.save(user=user)


MUSE_BATCH_ORDER = {s: i for i, s in enumerate(PAYLIST_IN_FLIGHT_STATUSES)}


def _replied_during_send(paylist) -> bool:
    from tasaf_payment.muse.sender import REPLY_DURING_SEND_KEY
    paylist.refresh_from_db()
    ext = paylist.json_ext or {}
    return bool(paylist.muse_msg_id) and ext.get(REPLY_DURING_SEND_KEY) == paylist.muse_msg_id


def _mark_submitted(paylist, user, breakdown=None):
    from tasaf_payment.muse.sender import REPLY_DURING_SEND_KEY, SENDING_KEY
    with transaction.atomic():
        fresh = Paylist.objects.select_for_update().get(pk=paylist.pk)
        ext = dict(fresh.json_ext or {})
        if breakdown is not None:
            ext[BREAKDOWN_KEY] = {**breakdown, 'at': datetime.now(tz=timezone.utc).isoformat()}
        replied = bool(fresh.muse_msg_id) and ext.get(REPLY_DURING_SEND_KEY) == fresh.muse_msg_id
        ext.pop(SENDING_KEY, None)
        ext.pop(REPLY_DURING_SEND_KEY, None)
        fresh.json_ext = ext
        if not replied:
            fresh.status = PaylistStatus.SUBMITTED
            fresh.submitted_at = datetime.now(tz=timezone.utc)
        fresh.save(user=user)
    return fresh


def take_over_send_in_progress(paylist, org_msg_id) -> bool:
    from tasaf_payment.muse.sender import REPLY_DURING_SEND_KEY, SENDING_KEY
    ext = dict(paylist.json_ext or {})
    if (paylist.status not in (PaylistStatus.APPROVED, PaylistStatus.REJECTED)
            or not org_msg_id or ext.get(SENDING_KEY) != org_msg_id):
        return False
    ext.pop(SENDING_KEY)
    ext[REPLY_DURING_SEND_KEY] = org_msg_id
    paylist.json_ext = ext
    paylist.status = PaylistStatus.SUBMITTED
    paylist.submitted_at = datetime.now(tz=timezone.utc)
    paylist.save(user=inbound_audit_user(paylist))
    logger.info("Paylist %s: MUSE replied before Submit finished; now SUBMITTED", paylist.uuid)
    return True


def apply_muse_batch_status(paylist, status, description=None, at=None, user=None) -> bool:
    """Record a batch-level reply from MUSE (RECEIVED, ACCEPTED, SENT/ACCEPTED/PROCESSED_BY_BANK, REJECTED)."""
    if paylist.status not in PAYLIST_IN_FLIGHT_STATUSES:
        return False
    if status == PaylistStatus.REJECTED:
        if MUSE_BATCH_ORDER[paylist.status] > MUSE_BATCH_ORDER[PaylistStatus.ACCEPTED]:
            return False
    elif status not in MUSE_BATCH_ORDER or MUSE_BATCH_ORDER[status] <= MUSE_BATCH_ORDER[paylist.status]:
        return False
    paylist.status = status
    paylist.muse_status_desc = description
    paylist.muse_status_at = at or datetime.now(tz=timezone.utc)
    paylist.save(user=user or inbound_audit_user(paylist))
    logger.info("Paylist %s -> %s (%s)", paylist.uuid, status, description)
    emit_muse_event(paylist, 'batch_status', status=status, description=description)
    return True


def _close_paylist_if_complete(paylist) -> bool:
    """In flight -> CLOSED once every item is terminal. Idempotent."""
    if paylist.status not in PAYLIST_IN_FLIGHT_STATUSES:
        return False
    outstanding = paylist.items.filter(is_deleted=False).exclude(
        status__in=PAYLIST_ITEM_TERMINAL_STATUSES,
    ).exists()
    if outstanding:
        return False
    paylist.status = PaylistStatus.CLOSED
    paylist.closed_at = datetime.now(tz=timezone.utc)
    paylist.save(user=inbound_audit_user(paylist))
    logger.info("Paylist %s closed — all items terminal", paylist.uuid)
    emit_muse_event(paylist, 'closed', status=PaylistStatus.CLOSED)
    notify_payroll_if_all_closed(paylist)
    return True


def notify_payroll_if_all_closed(paylist) -> bool:
    """Hand the payroll to reconciliation once no sibling paylist is in flight; a failure never loses the settlement."""
    payroll_id = paylist.payroll_id
    if not payroll_id:
        return False

    siblings = Paylist.objects.filter(payroll_id=payroll_id, is_deleted=False)
    if siblings.filter(status__in=PAYLIST_IN_FLIGHT_STATUSES).exists():
        return False
    dispatched = siblings.filter(status=PaylistStatus.CLOSED)
    if not dispatched.exists():
        return False
    try:
        from tasaf_payment.withdrawn_hold import lapse_expired
        with transaction.atomic():
            lapse_expired(payroll_id)
    except Exception:  # noqa: BLE001
        logger.exception("Withdrawn-payee cut-off failed for payroll %s", payroll_id)
    if withdrawn_awaiting_payment(payroll_id).exists():
        logger.info("Payroll %s not handed to reconciliation: withdrawn payees still to be paid", payroll_id)
        return False

    try:
        from payroll.models import Payroll
        from payroll.payments_registry import PaymentMethodStorage

        payroll = Payroll.objects.filter(id=payroll_id, is_deleted=False).first()
        if not payroll:
            return False
        strategy = PaymentMethodStorage.get_chosen_payment_method(payroll.payment_method)
        if not strategy:
            logger.warning("Paylist %s closed but payroll %s has no strategy (%r)",
                           paylist.uuid, payroll_id, payroll.payment_method)
            return False

        items = PaylistItem.objects.filter(paylist__in=dispatched, is_deleted=False)
        settled = items.filter(status=PaylistItemStatus.PROCESSED)
        summary = {
            'source': 'tasaf_payment',
            'paylists': dispatched.count(),
            'items': items.count(),
            'settled': settled.count(),
            'failed': items.filter(
                status=PaylistItemStatus.UNAPPLIED,
            ).count(),
            'settled_amount': str(
                settled.aggregate(total=Sum('net_amount'))['total'] or 0,
            ),
            'closed_at': datetime.now(tz=timezone.utc).isoformat(),
        }

        strategy.acknowledge_of_reponse_view(
            payroll, summary, inbound_audit_user(paylist), [],
        )
        logger.info("Payroll %s acknowledged: %s", payroll_id, summary)
        return True

    except Exception:  # noqa: BLE001 — never lose a settlement over the hand-off
        logger.exception("Payroll hand-off failed for paylist %s", paylist.uuid)
        return False


class PaymentSettlementService:
    """Records a **successful** payment confirmed by the gateway."""

    def handle_settlement(self, payload: dict) -> dict:
        """Mark one paylist item as successfully paid."""
        item_uuid = payload.get('paylist_item_uuid')
        try:
            item = PaylistItem.objects.get(uuid=item_uuid, is_deleted=False)
        except PaylistItem.DoesNotExist:
            logger.error("PaymentSettlementService: unknown paylist_item_uuid=%s", item_uuid)
            return {'success': False, 'error': f'PaylistItem {item_uuid} not found'}

        if item.status == PaylistItemStatus.UNAPPLIED:
            return {
                'success': False,
                'error': f'Item {item_uuid} is {item.status}; settlement rejected',
            }

        if item.status == PaylistItemStatus.PROCESSED:
            return {'success': True, 'error': None, 'already_settled': True}

        try:
            settle_item(item, payload.get('settled_at'), payload.get('muse_reference'))
            logger.info("PaymentSettlementService: item=%s settled", item_uuid)
            return {'success': True, 'error': None}

        except Exception as exc:
            logger.exception("PaymentSettlementService.handle_settlement failed item=%s", item_uuid)
            return output_exception(
                model_name="PaylistItem", method="handle_settlement", exception=exc,
            )

    def handle_batch_settlement(self, payload: dict) -> dict:
        """Settle many items in one message — the shape a batch settlement file takes."""
        items = payload.get('items') or []
        if not isinstance(items, list):
            return {'success': False, 'error': "'items' must be a list"}

        settled, rejected = 0, []
        for entry in items:
            result = self.handle_settlement(entry)
            if result.get('success'):
                settled += 1
            else:
                rejected.append({
                    'paylist_item_uuid': entry.get('paylist_item_uuid'),
                    'error': result.get('error'),
                })

        logger.info(
            "PaymentSettlementService: batch settled=%d rejected=%d",
            settled, len(rejected),
        )
        return {
            'success': True, 'error': None,
            'settled': settled, 'rejected_count': len(rejected), 'rejected': rejected,
        }


class ReturnFeedbackService:
    """Receives and stores unapplied feedback from MUSE via GovESB (a bank return included)."""

    def handle_feedback(self, payload: dict) -> dict:
        item_uuid = payload.get('paylist_item_uuid')
        try:
            item = PaylistItem.objects.get(uuid=item_uuid)
        except PaylistItem.DoesNotExist:
            logger.error("ReturnFeedbackService: unknown paylist_item_uuid=%s", item_uuid)
            return {'success': False, 'error': f'PaylistItem {item_uuid} not found'}

        feedback_type = payload.get('feedback_type', '').upper()
        if feedback_type not in ReturnFeedbackType.values:
            return {'success': False, 'error': f'Unknown feedback_type: {feedback_type}'}

        try:
            unapply_item(item, payload.get('reason_code'), payload.get('reason_description'),
                         payload.get('muse_reference'))

            logger.info(
                "ReturnFeedbackService.handle_feedback: item=%s type=%s",
                item_uuid, feedback_type,
            )
            return {'success': True, 'error': None}

        except Exception as exc:
            logger.exception("ReturnFeedbackService.handle_feedback failed for item=%s", item_uuid)
            return output_exception(
                model_name="PaylistItem",
                method="handle_feedback",
                exception=exc,
            )


def verification_dispatcher(user):
    from tasaf_payment.tips.setup import route
    if route() == 'TIPS':
        from tasaf_payment.tips.sender import TipsLookupSender
        return TipsLookupSender(user)
    from tasaf_payment.gepg.sender import GepgVerificationSender
    return GepgVerificationSender(user)


class BatchVerificationService:
    """Queue a filter-scoped GePG verification dispatch (runBatchVerification);
    verification_dispatcher is the per-account worker it fans out to."""

    def __init__(self, user):
        self.user = user

    def dispatch(self, filters: dict) -> dict:
        from tasaf_payment.tasks import build_account_queryset, run_batch_verification_task
        try:
            return queue_or_inline(
                task=run_batch_verification_task,
                task_args=(filters, self.user.id),
                inline=lambda ids: verification_dispatcher(self.user).dispatch(
                    ids, before_first_payment=bool(filters.get('before_first_payment'))),
                count_ids=lambda: build_account_queryset(filters, self.user).values_list('id', flat=True),
                label='BatchVerificationService.dispatch',
                # Inline dispatch publishes to GovESB, so it is capped.
                bounded=True,
            )
        except Exception as exc:
            logger.exception("BatchVerificationService.dispatch failed")
            return output_exception(
                model_name="PaymentAccount",
                method="dispatch_batch_verification",
                exception=exc,
            )


class BatchPreAuditService:
    """Queue a filter-scoped pre-audit run."""

    def __init__(self, user):
        self.user = user

    def dispatch(self, filters: dict) -> dict:
        from tasaf_payment.tasks import build_pre_audit_queryset, run_batch_pre_audit_task
        try:
            return queue_or_inline(
                task=run_batch_pre_audit_task,
                task_args=(filters, self.user.id),
                inline=lambda ids: PreAuditService(self.user).run_pre_audit(ids),
                count_ids=lambda: build_pre_audit_queryset(filters).values_list('id', flat=True),
                label='BatchPreAuditService.dispatch',
                bounded=True,
            )
        except Exception as exc:
            logger.exception("BatchPreAuditService.dispatch failed")
            return output_exception(
                model_name="PaymentAccount", method="dispatch_batch_pre_audit",
                exception=exc,
            )


# ─── Withdrawal-charge tariff maintenance (maker-checker) ─────────────────────

class WithdrawalChargeService(BaseService, UpdateCheckerLogicServiceMixin):
    """Maker-checker for tariff bands, mirroring PmtGlobalFormulaService."""
    OBJECT_TYPE = WithdrawalCharge

    def __init__(self, user, validation_class=WithdrawalChargeValidation):
        super().__init__(user, validation_class)

    @register_service_signal('withdrawal_charge_service.create')
    def create(self, obj_data):
        return super().create(obj_data)

    @register_service_signal('withdrawal_charge_service.update')
    def update(self, obj_data):
        return super().update(obj_data)

    @register_service_signal('withdrawal_charge_service.delete')
    def delete(self, obj_data):
        return super().delete(obj_data)
