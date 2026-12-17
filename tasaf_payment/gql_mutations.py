import logging

import graphene
from gettext import gettext as _
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ValidationError

from core.gql.gql_mutations.base_mutation import (
    BaseHistoryModelCreateMutationMixin,
    BaseHistoryModelUpdateMutationMixin,
    BaseHistoryModelDeleteMutationMixin,
    BaseMutation,
)
from core.schema import OpenIMISMutation
from tasaf_payment.apps import TasafPaymentConfig
from tasaf_payment.models import (
    PaymentAccount, WithdrawalCharge, FspMapping, PaymentDestination, BatchType,
)

logger = logging.getLogger(__name__)


def _resolve_account_ids(uuids):
    """Convert list of UUIDs to DB IDs."""
    return list(
        PaymentAccount.objects.filter(
            uuid__in=uuids,
            is_deleted=False,
        ).values_list('id', flat=True)
    )


def _require_perms(user, perms):
    if type(user) is AnonymousUser or not user.id or not user.has_perms(perms):
        raise ValidationError(_("mutation.authentication_required"))


def _require_whole_request(user):
    """Resend or release a whole GePG/TIPS message: it holds accounts of every district."""
    _require_perms(user, TasafPaymentConfig.gql_run_verification_perms)
    from payroll.scope import sees_all_locations
    if not sees_all_locations(user):
        raise ValidationError(_("tasaf_payment.error.whole_request_country_wide_only"))


def _error(exc):
    """Mutation error list: our refusals keep their text, anything else is logged and shown plainly."""
    from tasaf_payment.account_check import AccountCheckError
    from tasaf_payment.charges import ChargeError
    from tasaf_payment.muse.withdrawal import WithdrawalError
    from tasaf_payment.returned import UnappliedDecisionError
    if isinstance(exc, ValidationError):
        return [{'message': '; '.join(exc.messages)}]
    if isinstance(exc, (ValueError, AccountCheckError, ChargeError, WithdrawalError, UnappliedDecisionError)):
        return [{'message': str(exc)}]
    logger.exception("tasaf_payment mutation failed")
    return [{'message': _("Something went wrong. Try again, or ask ICT to check the server log.")}]


# ─── Input types ─────────────────────────────────────────────────────────────

class CreatePaymentAccountInputType(OpenIMISMutation.Input):
    group_beneficiary_id = graphene.UUID(required=True)
    account_number = graphene.String(required=True, max_length=50)
    account_name = graphene.String(required=False, max_length=255)
    fsp_type = graphene.String(required=True, max_length=20)
    fsp_name = graphene.String(required=True, max_length=100)
    is_primary = graphene.Boolean(required=False)
    json_ext = graphene.JSONString(required=False)


class UpdatePaymentAccountInputType(CreatePaymentAccountInputType):
    id = graphene.UUID(required=True)


class DeletePaymentAccountInputType(OpenIMISMutation.Input):
    ids = graphene.List(graphene.UUID, required=True)


class RunVerificationInputType(OpenIMISMutation.Input):
    account_uuids = graphene.List(graphene.UUID, required=True)
    before_first_payment = graphene.Boolean(required=False)


class ApprovePaymentAccountsInputType(OpenIMISMutation.Input):
    account_uuids = graphene.List(graphene.UUID, required=True)
    approved = graphene.Boolean(required=True)
    review_notes = graphene.String(required=False)


class RunBatchVerificationInputType(OpenIMISMutation.Input):
    benefit_plan_id = graphene.UUID(required=False)
    fsp_type        = graphene.String(required=False)
    # The Verification list's own filters, so "Verify all matching" sends exactly that list.
    fsp_name_icontains = graphene.String(required=False)
    account_number_icontains = graphene.String(required=False)
    location_id     = graphene.Int(required=False)
    rerun           = graphene.Boolean(required=False)
    before_first_payment = graphene.Boolean(required=False)
    account_uuids   = graphene.List(graphene.UUID, required=False)


class RunPreAuditInputType(OpenIMISMutation.Input):
    account_uuids = graphene.List(graphene.UUID, required=True)


class RunBatchPreAuditInputType(OpenIMISMutation.Input):
    benefit_plan_id = graphene.UUID(required=False)
    fsp_type        = graphene.String(required=False)
    location_id     = graphene.Int(required=False)
    rerun           = graphene.Boolean(required=False)
    account_uuids   = graphene.List(graphene.UUID, required=False)
    all_households  = graphene.Boolean(required=False)
    payment_cycle_id = graphene.UUID(required=False)


class GeneratePaylistInputType(OpenIMISMutation.Input):
    # Payroll / PaymentCycle are HistoryModels with UUID primary keys.
    payroll_id       = graphene.UUID(required=True)
    batch_type       = graphene.String(required=True)
    payment_cycle_id = graphene.UUID(required=False)
    destination      = graphene.String(required=False)   # MUSE / GEPG — defaults to MUSE
    fsp_code         = graphene.String(required=False)
    per_fsp          = graphene.Boolean(required=False)   # one paylist per FSP; default true


class ApprovePaylistInputType(OpenIMISMutation.Input):
    paylist_uuid = graphene.UUID(required=True)


class SubmitPaylistInputType(OpenIMISMutation.Input):
    paylist_uuid = graphene.UUID(required=True)


# ─── PaymentAccount CRUD ─────────────────────────────────────────────────────

class CreatePaymentAccountMutation(BaseHistoryModelCreateMutationMixin, BaseMutation):
    _mutation_class = "CreatePaymentAccountMutation"
    _mutation_module = TasafPaymentConfig.name
    _model = PaymentAccount

    @classmethod
    def _validate_mutation(cls, user, **data):
        _require_perms(user, TasafPaymentConfig.gql_payment_account_create_perms)

    @classmethod
    def _mutate(cls, user, **data):
        from tasaf_payment.services import PaymentAccountService
        data.pop('client_mutation_id', None)
        data.pop('client_mutation_label', None)
        PaymentAccountService(user).create(data)

    class Input(CreatePaymentAccountInputType):
        pass


class UpdatePaymentAccountMutation(BaseHistoryModelUpdateMutationMixin, BaseMutation):
    _mutation_class = "UpdatePaymentAccountMutation"
    _mutation_module = TasafPaymentConfig.name
    _model = PaymentAccount

    @classmethod
    def _validate_mutation(cls, user, **data):
        _require_perms(user, TasafPaymentConfig.gql_payment_account_update_perms)

    @classmethod
    def _mutate(cls, user, **data):
        from tasaf_payment.services import PaymentAccountService
        data.pop('client_mutation_id', None)
        data.pop('client_mutation_label', None)
        PaymentAccountService(user).update(data)

    class Input(UpdatePaymentAccountInputType):
        pass


class DeletePaymentAccountMutation(BaseHistoryModelDeleteMutationMixin, BaseMutation):
    _mutation_class = "DeletePaymentAccountMutation"
    _mutation_module = TasafPaymentConfig.name
    _model = PaymentAccount

    @classmethod
    def _validate_mutation(cls, user, **data):
        _require_perms(user, TasafPaymentConfig.gql_payment_account_delete_perms)

    @classmethod
    def _mutate(cls, user, **data):
        from tasaf_payment.services import PaymentAccountService
        data.pop('client_mutation_id', None)
        data.pop('client_mutation_label', None)
        service = PaymentAccountService(user)
        for account_id in data.get('ids', []):
            service.delete({'id': account_id})

    class Input(DeletePaymentAccountInputType):
        pass


# ─── Verification mutations ───────────────────────────────────────────────────

class RunVerificationMutation(BaseMutation):
    """Dispatch selected accounts to MUSE for verification via GovESB."""
    _mutation_class = "RunVerificationMutation"
    _mutation_module = TasafPaymentConfig.name

    @classmethod
    def _validate_mutation(cls, user, **data):
        _require_perms(user, TasafPaymentConfig.gql_run_verification_perms)
        if not data.get('account_uuids'):
            raise ValidationError(_("tasaf_payment.validation.no_accounts_selected"))

    @classmethod
    def _mutate(cls, user, **data):
        from tasaf_payment.gepg import outcome
        from tasaf_payment.services import verification_dispatcher
        client_mutation_id = data.pop('client_mutation_id', None)
        data.pop('client_mutation_label', None)
        from tasaf_payment.tasks import build_account_queryset
        account_ids = list(build_account_queryset({'account_uuids': data.get('account_uuids', [])}, user)
                           .values_list('id', flat=True))
        result = verification_dispatcher(user).dispatch(
            account_ids, before_first_payment=bool(data.get('before_first_payment')))
        outcome.remember(client_mutation_id, result)
        if not result.get('success'):
            raise Exception(result.get('error', 'Verification dispatch failed'))

    class Input(RunVerificationInputType):
        pass


class ApprovePaymentAccountsMutation(BaseMutation):
    """Approve or reject MANUAL-status accounts after human review."""
    _mutation_class = "ApprovePaymentAccountsMutation"
    _mutation_module = TasafPaymentConfig.name

    @classmethod
    def _validate_mutation(cls, user, **data):
        _require_perms(user, TasafPaymentConfig.gql_approve_account_perms)
        if not data.get('account_uuids'):
            raise ValidationError(_("tasaf_payment.validation.no_accounts_selected"))

    @classmethod
    def _mutate(cls, user, **data):
        from tasaf_payment.services import ManualApprovalService
        data.pop('client_mutation_id', None)
        data.pop('client_mutation_label', None)
        account_ids = _resolve_account_ids(data.get('account_uuids', []))
        result = ManualApprovalService(user).approve_accounts(
            account_ids,
            data.get('approved', False),
            data.get('review_notes', ''),
        )
        if not result.get('success'):
            raise Exception(result.get('error', 'Approval failed'))

    class Input(ApprovePaymentAccountsInputType):
        pass


class RunBatchVerificationMutation(BaseMutation):
    """Dispatch a large-scale batch verification job to Celery."""
    _mutation_class = "RunBatchVerificationMutation"
    _mutation_module = TasafPaymentConfig.name

    @classmethod
    def _validate_mutation(cls, user, **data):
        _require_perms(user, TasafPaymentConfig.gql_run_verification_perms)
        has_filter = any([
            data.get('benefit_plan_id'),
            data.get('fsp_type'),
            (data.get('fsp_name_icontains') or '').strip(),
            (data.get('account_number_icontains') or '').strip(),
            data.get('location_id'),
            data.get('account_uuids'),
        ])
        if not has_filter:
            raise ValidationError(
                _("tasaf_payment.validation.batch_verification_requires_filter")
            )

    @classmethod
    def _mutate(cls, user, **data):
        from tasaf_payment.gepg import outcome
        from tasaf_payment.services import BatchVerificationService
        client_mutation_id = data.pop('client_mutation_id', None)
        data.pop('client_mutation_label', None)
        filters = {}
        if data.get('benefit_plan_id'):
            filters['benefit_plan_id'] = str(data['benefit_plan_id'])
        if data.get('fsp_type'):
            filters['fsp_type'] = data['fsp_type']
        for key in ('fsp_name_icontains', 'account_number_icontains'):
            if (data.get(key) or '').strip():
                filters[key] = data[key].strip()
        if data.get('location_id'):
            filters['location_id'] = int(data['location_id'])
        if data.get('rerun'):
            filters['rerun'] = bool(data['rerun'])
        if data.get('before_first_payment'):
            filters['before_first_payment'] = True
        if data.get('account_uuids'):
            filters['account_uuids'] = [str(u) for u in data['account_uuids']]
        result = BatchVerificationService(user).dispatch(filters)
        outcome.remember(client_mutation_id, result)
        if not result.get('success'):
            raise Exception(result.get('error', 'Batch verification dispatch failed'))

    class Input(RunBatchVerificationInputType):
        pass


# ─── Pre-audit mutation ───────────────────────────────────────────────────────

class RunPreAuditMutation(BaseMutation):
    """Run pre-audit checks on selected verified accounts."""
    _mutation_class = "RunPreAuditMutation"
    _mutation_module = TasafPaymentConfig.name

    @classmethod
    def _validate_mutation(cls, user, **data):
        _require_perms(user, TasafPaymentConfig.gql_run_pre_audit_perms)
        if not data.get('account_uuids'):
            raise ValidationError(_("tasaf_payment.validation.no_accounts_selected"))

    @classmethod
    def _mutate(cls, user, **data):
        from tasaf_payment.services import PreAuditService, remember_pre_audit_outcome
        client_mutation_id = data.pop('client_mutation_id', None)
        data.pop('client_mutation_label', None)
        account_ids = _resolve_account_ids(data.get('account_uuids', []))
        result = PreAuditService(user).run_pre_audit(account_ids)
        if not result.get('success'):
            raise Exception(result.get('error') or result.get('detail') or 'Pre-audit failed')
        remember_pre_audit_outcome(client_mutation_id, result)

    class Input(RunPreAuditInputType):
        pass


class RunBatchPreAuditMutation(BaseMutation):
    """Pre-audit every candidate matching the filters, not just a selection.

    Same right as the per-selection mutation: this widens the scope, it does not change
    what the check does or who may run it.
    """
    _mutation_class = "RunBatchPreAuditMutation"
    _mutation_module = TasafPaymentConfig.name

    @classmethod
    def _validate_mutation(cls, user, **data):
        _require_perms(user, TasafPaymentConfig.gql_run_pre_audit_perms)
        has_filter = any([
            data.get('benefit_plan_id'),
            data.get('fsp_type'),
            data.get('location_id'),
            data.get('account_uuids'),
            data.get('all_households'),
            data.get('payment_cycle_id'),
        ])
        if not has_filter:
            raise ValidationError(
                _("tasaf_payment.validation.batch_pre_audit_requires_filter")
            )

    @classmethod
    def _mutate(cls, user, **data):
        from tasaf_payment.services import BatchPreAuditService
        data.pop('client_mutation_id', None)
        data.pop('client_mutation_label', None)
        filters = {}
        if data.get('benefit_plan_id'):
            filters['benefit_plan_id'] = str(data['benefit_plan_id'])
        if data.get('fsp_type'):
            filters['fsp_type'] = data['fsp_type']
        if data.get('location_id'):
            filters['location_id'] = int(data['location_id'])
        if data.get('rerun'):
            filters['rerun'] = bool(data['rerun'])
        if data.get('payment_cycle_id'):
            filters['payment_cycle_id'] = str(data['payment_cycle_id'])
        if data.get('account_uuids'):
            filters['account_uuids'] = [str(u) for u in data['account_uuids']]
        result = BatchPreAuditService(user).dispatch(filters)
        if not result.get('success'):
            raise Exception(result.get('error', 'Batch pre-audit dispatch failed'))

    class Input(RunBatchPreAuditInputType):
        pass


# ─── Paylist mutations ────────────────────────────────────────────────────────

class GeneratePaylistMutation(BaseMutation):
    """Generate a Paylist from verified + pre-audited accounts in a payroll."""
    _mutation_class = "GeneratePaylistMutation"
    _mutation_module = TasafPaymentConfig.name

    @classmethod
    def _validate_mutation(cls, user, **data):
        _require_perms(user, TasafPaymentConfig.gql_generate_paylist_perms)
        if not data.get('payroll_id'):
            raise ValidationError(_("tasaf_payment.validation.payroll_id_required"))
        from tasaf_payment.services import ALL_BATCH_TYPES
        if data.get('batch_type') not in [*BatchType.values, ALL_BATCH_TYPES]:
            raise ValidationError(_("tasaf_payment.validation.invalid_batch_type"))
        destination = data.get('destination')
        if destination and destination not in PaymentDestination.values:
            raise ValidationError(_("tasaf_payment.validation.invalid_destination"))

    @classmethod
    def _mutate(cls, user, **data):
        from tasaf_payment.services import PaylistService
        data.pop('client_mutation_id', None)
        data.pop('client_mutation_label', None)
        result = PaylistService(user).generate(
            payroll_id=data['payroll_id'],
            batch_type=data['batch_type'],
            payment_cycle_id=data.get('payment_cycle_id'),
            destination=data.get('destination'),
            fsp_code=data.get('fsp_code') or None,
            per_fsp=data.get('per_fsp') is not False,
        )
        if not result.get('success'):
            raise Exception(result.get('error', 'Paylist generation failed'))

    class Input(GeneratePaylistInputType):
        pass


class ApprovePaylistMutation(BaseMutation):
    """Move a paylist from PENDING_APPROVAL to APPROVED."""
    _mutation_class = "ApprovePaylistMutation"
    _mutation_module = TasafPaymentConfig.name

    @classmethod
    def _validate_mutation(cls, user, **data):
        _require_perms(user, TasafPaymentConfig.gql_approve_paylist_perms)

    @classmethod
    def _mutate(cls, user, **data):
        from tasaf_payment.services import PaylistService
        data.pop('client_mutation_id', None)
        data.pop('client_mutation_label', None)
        result = PaylistService(user).approve(str(data['paylist_uuid']))
        if not result.get('success'):
            raise Exception(result.get('error') or result.get('detail') or 'Paylist approval failed')

    class Input(ApprovePaylistInputType):
        pass


class SubmitPaylistMutation(BaseMutation):
    """Move an APPROVED paylist to SUBMITTED and publish to GovESB."""
    _mutation_class = "SubmitPaylistMutation"
    _mutation_module = TasafPaymentConfig.name

    @classmethod
    def _validate_mutation(cls, user, **data):
        _require_perms(user, TasafPaymentConfig.gql_submit_paylist_perms)

    @classmethod
    def _mutate(cls, user, **data):
        from tasaf_payment.services import PaylistService
        data.pop('client_mutation_id', None)
        data.pop('client_mutation_label', None)
        result = PaylistService(user).submit(str(data['paylist_uuid']))
        if not result.get('success'):
            raise Exception(result.get('error') or result.get('detail') or 'Paylist submission failed')

    class Input(SubmitPaylistInputType):
        pass


class DisbursementInputType(OpenIMISMutation.Input):
    disbursement_id = graphene.UUID(required=True)
    reason = graphene.String(required=False)


class RemoveDisbursementPayeesInputType(OpenIMISMutation.Input):
    disbursement_id = graphene.UUID(required=True)
    item_uuids = graphene.List(graphene.UUID, required=True)
    reason = graphene.String(required=False)


class _DisbursementAction:
    _mutation_module = TasafPaymentConfig.name

    @classmethod
    def _validate_mutation(cls, user, **data):
        _require_perms(user, TasafPaymentConfig.gql_generate_paylist_perms)

    @classmethod
    def _mutate(cls, user, **data):
        from tasaf_payment.disbursement import DisbursementService
        result = cls._run(DisbursementService(user), data)
        if not result.get('success'):
            raise ValidationError(result.get('error') or 'Disbursement action failed')


class ResubmitDisbursementMutation(_DisbursementAction, BaseMutation):
    _mutation_class = "ResubmitDisbursementMutation"

    @staticmethod
    def _run(service, data):
        return service.resubmit(data['disbursement_id'], data.get('item_uuids'), data.get('reason'))

    class Input(DisbursementInputType):
        item_uuids = graphene.List(graphene.UUID, required=False)


class CancelDisbursementMutation(_DisbursementAction, BaseMutation):
    _mutation_class = "CancelDisbursementMutation"

    @staticmethod
    def _run(service, data):
        return service.cancel(data['disbursement_id'], data.get('reason'))

    class Input(DisbursementInputType):
        pass


class RemoveDisbursementPayeesMutation(_DisbursementAction, BaseMutation):
    _mutation_class = "RemoveDisbursementPayeesMutation"

    @staticmethod
    def _run(service, data):
        return service.remove_payees(data['disbursement_id'], data.get('item_uuids'), data.get('reason'))

    class Input(RemoveDisbursementPayeesInputType):
        pass


class MoveRejectedToCaseManagementMutation(BaseMutation):
    """Send the latest MUSE rejection's "need review" payees to Case Management."""
    _mutation_class = "MoveRejectedToCaseManagementMutation"
    _mutation_module = TasafPaymentConfig.name

    @classmethod
    def _validate_mutation(cls, user, **data):
        _require_perms(user, TasafPaymentConfig.gql_submit_paylist_perms)

    @classmethod
    def _mutate(cls, user, **data):
        from tasaf_payment.models import Paylist
        from tasaf_payment.muse.rejection import move_review_rows
        paylist = Paylist.objects.filter(uuid=data['paylist_uuid'], is_deleted=False).first()
        if not paylist:
            raise Exception(_("Paylist not found"))
        try:
            move_review_rows(paylist, user, data.get('accounts') or None)
        except ValueError as exc:
            raise Exception(str(exc))

    class Input(OpenIMISMutation.Input):
        paylist_uuid = graphene.UUID(required=True)
        accounts = graphene.List(graphene.String, required=False)


# ─── Withdrawal charges ───────────────────────────────────────────────────────

class WithdrawalChargeInputType(OpenIMISMutation.Input):
    uuid = graphene.UUID(required=False)
    fsp_code = graphene.String(required=True)
    lower_amount = graphene.Decimal(required=True)
    upper_amount = graphene.Decimal(required=True)
    # 0 is valid and means "no charge" -- distinct from having no band at all.
    withdrawal = graphene.Decimal(required=True)
    effective_from = graphene.Date(required=False)
    effective_to = graphene.Date(required=False)


class SaveWithdrawalChargeMutation(OpenIMISMutation):
    """Create or update one tariff band."""
    _mutation_module = TasafPaymentConfig.name
    _mutation_class = "SaveWithdrawalChargeMutation"

    class Input(WithdrawalChargeInputType):
        pass

    @classmethod
    def async_mutate(cls, user, **data):
        try:
            _require_perms(user, TasafPaymentConfig.gql_withdrawal_charge_manage_perms)
            from tasaf_payment.charges import band_set, normalise_fsp, save_band_set
            code = normalise_fsp(data['fsp_code'])
            bands = band_set(code)
            if data.get('uuid'):
                old = WithdrawalCharge.objects.filter(uuid=data['uuid'], is_deleted=False).first()
                if not old:
                    return [{'message': _("Withdrawal charge not found")}]
                bands = [b for b in bands
                         if (b['lower_amount'], b['upper_amount']) != (old.lower_amount, old.upper_amount)]
            bands.append({k: data[k] for k in ('lower_amount', 'upper_amount', 'withdrawal')})
            save_band_set(user, code, bands)
            return None
        except Exception as exc:
            return _error(exc)


class DeleteWithdrawalChargeInputType(OpenIMISMutation.Input):
    uuids = graphene.List(graphene.UUID, required=True)


class DeleteWithdrawalChargeMutation(OpenIMISMutation):
    _mutation_module = TasafPaymentConfig.name
    _mutation_class = "DeleteWithdrawalChargeMutation"

    class Input(DeleteWithdrawalChargeInputType):
        pass

    @classmethod
    def async_mutate(cls, user, **data):
        try:
            _require_perms(user, TasafPaymentConfig.gql_withdrawal_charge_manage_perms)
            from django.db import transaction
            from tasaf_payment.charges import band_set, save_band_set
            ranges = {}
            for obj in WithdrawalCharge.objects.filter(uuid__in=data.get('uuids', []), is_deleted=False):
                ranges.setdefault(obj.fsp_code, set()).add((obj.lower_amount, obj.upper_amount))
            with transaction.atomic():
                for code, doomed in ranges.items():
                    save_band_set(user, code, [b for b in band_set(code)
                                               if (b['lower_amount'], b['upper_amount']) not in doomed])
            return None
        except Exception as exc:
            return _error(exc)


class ImportWithdrawalChargesInputType(OpenIMISMutation.Input):
    # Raw CSV text: EPAYMENT_CODE, LOWER_AMOUNT, UPPER_AMOUNT, WITHDRAWAL
    csv_content = graphene.String(required=True)
    replace = graphene.Boolean(required=False)
    reason = graphene.String(required=False)


class ImportWithdrawalChargesMutation(OpenIMISMutation):
    _mutation_module = TasafPaymentConfig.name
    _mutation_class = "ImportWithdrawalChargesMutation"

    class Input(ImportWithdrawalChargesInputType):
        pass

    @classmethod
    def async_mutate(cls, user, **data):
        try:
            _require_perms(user, TasafPaymentConfig.gql_withdrawal_charge_manage_perms)
            from tasaf_payment.charges import import_csv
            import_csv(data['csv_content'], user, replace=bool(data.get('replace')), reason=data.get('reason') or '')
            return None
        except Exception as exc:
            return _error(exc)


class SaveFspMappingInputType(OpenIMISMutation.Input):
    uuid = graphene.UUID(required=False)
    fsp_name = graphene.String(required=True)
    fsp_code = graphene.String(required=True)
    reason = graphene.String(required=False)


class SaveFspMappingMutation(OpenIMISMutation):
    _mutation_module = TasafPaymentConfig.name
    _mutation_class = "SaveFspMappingMutation"

    class Input(SaveFspMappingInputType):
        pass

    @classmethod
    def async_mutate(cls, user, **data):
        try:
            _require_perms(user, TasafPaymentConfig.gql_withdrawal_charge_manage_perms)
            from tasaf_payment.charges import normalise_fsp
            from tasaf_payment.muse.setup import fsp_names, save_names
            code = normalise_fsp(data['fsp_code'])
            names = fsp_names(code)
            if data.get('uuid'):
                old = FspMapping.objects.filter(uuid=data['uuid'], is_deleted=False).first()
                if not old:
                    return [{'message': _("FSP mapping not found")}]
                names = [n for n in names if n != old.fsp_name]
            save_names(user, code, names + [data['fsp_name']], reason=data.get('reason') or '')
            return None
        except Exception as exc:
            return _error(exc)


class DeleteFspMappingInputType(OpenIMISMutation.Input):
    uuids = graphene.List(graphene.UUID, required=True)


class DeleteFspMappingMutation(OpenIMISMutation):
    _mutation_module = TasafPaymentConfig.name
    _mutation_class = "DeleteFspMappingMutation"

    class Input(DeleteFspMappingInputType):
        pass

    @classmethod
    def async_mutate(cls, user, **data):
        try:
            _require_perms(user, TasafPaymentConfig.gql_withdrawal_charge_manage_perms)
            from django.db import transaction
            from tasaf_payment.muse.setup import fsp_names, save_names
            doomed = {}
            for obj in FspMapping.objects.filter(uuid__in=data.get('uuids', []), is_deleted=False):
                doomed.setdefault(obj.fsp_code, set()).add(obj.fsp_name)
            with transaction.atomic():
                for code, gone in doomed.items():
                    save_names(user, code, [n for n in fsp_names(code) if n not in gone])
            return None
        except Exception as exc:
            return _error(exc)


class SeedFspMappingsMutation(OpenIMISMutation):
    """Materialise the shipped alias defaults as editable rows, once."""
    _mutation_module = TasafPaymentConfig.name
    _mutation_class = "SeedFspMappingsMutation"

    class Input(OpenIMISMutation.Input):
        pass

    @classmethod
    def async_mutate(cls, user, **data):
        try:
            _require_perms(user, TasafPaymentConfig.gql_withdrawal_charge_manage_perms)
            from tasaf_payment.charges import seed_fsp_mappings
            seed_fsp_mappings(user)
            return None
        except Exception as exc:
            return _error(exc)


class ChargeBandInputType(graphene.InputObjectType):
    lower_amount = graphene.Decimal(required=True)
    upper_amount = graphene.Decimal(required=True)
    withdrawal = graphene.Decimal(required=True)


class SaveFspChargesInputType(OpenIMISMutation.Input):
    fsp_code = graphene.String(required=True)
    bands = graphene.List(ChargeBandInputType, required=True)
    reason = graphene.String(required=False)


class SaveFspChargesMutation(OpenIMISMutation):
    _mutation_module = TasafPaymentConfig.name
    _mutation_class = "SaveFspChargesMutation"

    class Input(SaveFspChargesInputType):
        pass

    @classmethod
    def async_mutate(cls, user, **data):
        try:
            _require_perms(user, TasafPaymentConfig.gql_withdrawal_charge_manage_perms)
            from tasaf_payment.charges import save_band_set
            save_band_set(user, data['fsp_code'], [dict(b) for b in (data.get('bands') or [])],
                          reason=data.get('reason') or '')
            return None
        except Exception as exc:
            return _error(exc)


class SaveFspProfileInputType(OpenIMISMutation.Input):
    fsp_code = graphene.String(required=True)
    bank_name = graphene.String(required=True)
    fsp_type = graphene.String(required=True)
    bic = graphene.String(required=True)
    mobile_prefixes = graphene.List(graphene.String, required=False)
    reason = graphene.String(required=False)


class SaveFspProfileMutation(OpenIMISMutation):
    """Propose MUSE routing data (bank name, channel, BIC) for one FSP; applied on approval."""
    _mutation_module = TasafPaymentConfig.name
    _mutation_class = "SaveFspProfileMutation"

    class Input(SaveFspProfileInputType):
        pass

    @classmethod
    def async_mutate(cls, user, **data):
        from tasaf_payment.muse.setup import propose_profile
        try:
            _require_perms(user, TasafPaymentConfig.gql_muse_settings_propose_perms)
            propose_profile(user, data['fsp_code'], data['bank_name'], data['fsp_type'], data['bic'],
                            reason=data.get('reason') or '', mobile_prefixes=data.get('mobile_prefixes'))
            return None
        except Exception as exc:
            return _error(exc)


class DeleteFspMutation(OpenIMISMutation):
    _mutation_module = TasafPaymentConfig.name
    _mutation_class = "DeleteFspMutation"

    class Input(OpenIMISMutation.Input):
        fsp_code = graphene.String(required=True)

    @classmethod
    def async_mutate(cls, user, **data):
        from tasaf_payment.muse.setup import delete_fsp
        try:
            _require_perms(user, TasafPaymentConfig.gql_withdrawal_charge_manage_perms)
            delete_fsp(user, data['fsp_code'])
            return None
        except Exception as exc:
            return _error(exc)


class SaveMuseSettingsInputType(OpenIMISMutation.Input):
    institution_code = graphene.String(required=False)
    payer_account = graphene.String(required=False)
    sub_budget_class = graphene.Int(required=False)
    payment_desc = graphene.String(required=False)
    is_stp = graphene.Boolean(required=False)
    gl_accounts = graphene.JSONString(required=False)
    reason = graphene.String(required=False)


class SaveMuseSettingsMutation(OpenIMISMutation):
    """Propose the accounting values MUSE supplies; applied on approval. Blank values are
    allowed while waiting for MUSE; the readiness check reports what is still missing."""
    _mutation_module = TasafPaymentConfig.name
    _mutation_class = "SaveMuseSettingsMutation"

    class Input(SaveMuseSettingsInputType):
        pass

    @classmethod
    def async_mutate(cls, user, **data):
        from tasaf_payment.muse.setup import propose_settings
        try:
            _require_perms(user, TasafPaymentConfig.gql_muse_settings_propose_perms)
            data.pop('client_mutation_id', None)
            data.pop('client_mutation_label', None)
            reason = data.pop('reason', None) or ''
            propose_settings(user, data, reason=reason)
            return None
        except Exception as exc:
            return _error(exc)


class SaveGepgSettingsMutation(OpenIMISMutation):
    _mutation_module = TasafPaymentConfig.name
    _mutation_class = "SaveGepgSettingsMutation"

    class Input(OpenIMISMutation.Input):
        sp_code = graphene.String(required=False)
        sp_sys_id = graphene.String(required=False)
        service_code = graphene.String(required=False)
        reason = graphene.String(required=False)

    @classmethod
    def async_mutate(cls, user, **data):
        from tasaf_payment.gepg.setup import propose_settings
        try:
            _require_perms(user, TasafPaymentConfig.gql_muse_settings_propose_perms)
            propose_settings(user, data, reason=data.get('reason') or '')
            return None
        except Exception as exc:
            return _error(exc)


class ResendGepgVerificationMutation(OpenIMISMutation):
    _mutation_module = TasafPaymentConfig.name
    _mutation_class = "ResendGepgVerificationMutation"

    class Input(OpenIMISMutation.Input):
        acc_verif_id = graphene.String(required=True)

    @classmethod
    def async_mutate(cls, user, **data):
        from tasaf_payment.gepg.sender import GepgVerificationSender
        from tasaf_payment.services import queue_or_inline
        from tasaf_payment.tasks import resend_gepg_request_task
        try:
            _require_whole_request(user)
            sender = GepgVerificationSender(user)
            ids, after_change = sender.resend_accounts(data['acc_verif_id'])
            result = queue_or_inline(
                task=resend_gepg_request_task, task_args=(data['acc_verif_id'], user.id),
                inline=lambda account_ids: sender.dispatch(account_ids, after_change=after_change),
                count_ids=lambda: ids, label='ResendGepgVerificationMutation', bounded=True)
            if not result.get('success'):
                return [{'message': result.get('error') or 'Nothing was sent'}]
            return None
        except Exception as exc:
            return _error(exc)


class ReleaseGepgVerificationMutation(OpenIMISMutation):
    _mutation_module = TasafPaymentConfig.name
    _mutation_class = "ReleaseGepgVerificationMutation"

    class Input(OpenIMISMutation.Input):
        acc_verif_id = graphene.String(required=True)

    @classmethod
    def async_mutate(cls, user, **data):
        from tasaf_payment.gepg.sweeper import release
        try:
            _require_whole_request(user)
            release(data['acc_verif_id'], user)
            return None
        except Exception as exc:
            return _error(exc)


class SaveTipsSettingsMutation(OpenIMISMutation):
    _mutation_module = TasafPaymentConfig.name
    _mutation_class = "SaveTipsSettingsMutation"

    class Input(OpenIMISMutation.Input):
        sender = graphene.String(required=False)
        receiver = graphene.String(required=False)
        summary_identifier_type = graphene.String(required=False)
        summary_identifier = graphene.String(required=False)
        summary_fsp_code = graphene.String(required=False)
        fsp_codes = graphene.JSONString(required=False)
        verification_route = graphene.String(required=False)
        reason = graphene.String(required=False)

    @classmethod
    def async_mutate(cls, user, **data):
        from tasaf_payment.tips.setup import propose_settings
        try:
            _require_perms(user, TasafPaymentConfig.gql_muse_settings_propose_perms)
            propose_settings(user, data, reason=data.get('reason') or '')
            return None
        except Exception as exc:
            return _error(exc)


class ResendTipsLookupMutation(OpenIMISMutation):
    _mutation_module = TasafPaymentConfig.name
    _mutation_class = "ResendTipsLookupMutation"

    class Input(OpenIMISMutation.Input):
        msg_id = graphene.String(required=True)

    @classmethod
    def async_mutate(cls, user, **data):
        from tasaf_payment.models import TipsLookupRequest, TipsRequestStatus
        from tasaf_payment.services import queue_or_inline
        from tasaf_payment.tasks import resend_tips_lookup_task
        from tasaf_payment.tips.sender import TipsLookupSender
        try:
            _require_whole_request(user)
            request = TipsLookupRequest.objects.filter(msg_id=data['msg_id']).first()
            if not request:
                return [{'message': f"No TIPS lookup {data['msg_id']}"}]
            if request.status not in (TipsRequestStatus.FAILED, TipsRequestStatus.REFUSED,
                                      TipsRequestStatus.EXPIRED):
                return [{'message': f'Lookup {request.msg_id} is {request.status}; only failed, refused or '
                                    f'expired lookups can be sent again'}]
            sender = TipsLookupSender(user)
            ids = list(request.items.values_list('payment_account_id', flat=True))
            result = queue_or_inline(
                task=resend_tips_lookup_task, task_args=(request.msg_id, user.id),
                inline=lambda account_ids: sender.dispatch(account_ids, after_change=request.after_change),
                count_ids=lambda: ids, label='ResendTipsLookupMutation', bounded=True)
            if not result.get('success'):
                return [{'message': result.get('error') or 'Nothing was sent'}]
            return None
        except Exception as exc:
            return _error(exc)


class ReleaseTipsLookupMutation(OpenIMISMutation):
    _mutation_module = TasafPaymentConfig.name
    _mutation_class = "ReleaseTipsLookupMutation"

    class Input(OpenIMISMutation.Input):
        msg_id = graphene.String(required=True)

    @classmethod
    def async_mutate(cls, user, **data):
        from tasaf_payment.tips.sweeper import release
        try:
            _require_whole_request(user)
            release(data['msg_id'], user)
            return None
        except Exception as exc:
            return _error(exc)


class MuseChangeInputType(OpenIMISMutation.Input):
    change_id = graphene.UUID(required=True)
    comment = graphene.String(required=False)


class ApproveMuseChangeMutation(OpenIMISMutation):
    """Approve a proposed MUSE settings / FSP routing change. Not by its requester."""
    _mutation_module = TasafPaymentConfig.name
    _mutation_class = "ApproveMuseChangeMutation"

    class Input(MuseChangeInputType):
        pass

    @classmethod
    def async_mutate(cls, user, **data):
        from tasaf_payment.muse.setup import decide
        try:
            _require_perms(user, TasafPaymentConfig.gql_muse_settings_approve_perms)
            decide(user, data['change_id'], True, data.get('comment'))
            return None
        except Exception as exc:
            return _error(exc)


class RejectMuseChangeMutation(OpenIMISMutation):
    _mutation_module = TasafPaymentConfig.name
    _mutation_class = "RejectMuseChangeMutation"

    class Input(MuseChangeInputType):
        pass

    @classmethod
    def async_mutate(cls, user, **data):
        from tasaf_payment.muse.setup import decide
        try:
            _require_perms(user, TasafPaymentConfig.gql_muse_settings_approve_perms)
            decide(user, data['change_id'], False, data.get('comment'))
            return None
        except Exception as exc:
            return _error(exc)


class CancelMuseChangeMutation(OpenIMISMutation):
    """Withdraw a proposed change: its requester, or the engine's cancel right."""
    _mutation_module = TasafPaymentConfig.name
    _mutation_class = "CancelMuseChangeMutation"

    class Input(MuseChangeInputType):
        pass

    @classmethod
    def async_mutate(cls, user, **data):
        from tasaf_payment.muse.setup import cancel
        try:
            _require_perms(user, TasafPaymentConfig.gql_muse_settings_propose_perms)
            cancel(user, data['change_id'], data.get('comment'))
            return None
        except Exception as exc:
            return _error(exc)


class DecideUnappliedPaymentMutation(OpenIMISMutation):
    _mutation_module = TasafPaymentConfig.name
    _mutation_class = "DecideUnappliedPaymentMutation"

    class Input(OpenIMISMutation.Input):
        item_uuid = graphene.UUID(required=True)
        action = graphene.String(required=True)
        note = graphene.String(required=False)

    @classmethod
    def async_mutate(cls, user, **data):
        from tasaf_payment.returned import decide_unapplied
        try:
            _require_perms(user, TasafPaymentConfig.gql_unapplied_decide_perms)
            decide_unapplied(user, str(data['item_uuid']), data['action'], data.get('note'))
            return None
        except Exception as exc:
            return _error(exc)


class DecideUnappliedPaymentsMutation(OpenIMISMutation):
    _mutation_module = TasafPaymentConfig.name
    _mutation_class = "DecideUnappliedPaymentsMutation"

    class Input(OpenIMISMutation.Input):
        action = graphene.String(required=True)
        note = graphene.String(required=False)
        item_uuids = graphene.List(graphene.UUID, required=False)
        hhid = graphene.String(required=False)
        fsp_name = graphene.String(required=False)
        account_number = graphene.String(required=False)
        batch_reference = graphene.String(required=False)
        location_id = graphene.Int(required=False)
        reason = graphene.String(required=False)
        suggested = graphene.String(required=False)
        payment_cycle_id = graphene.UUID(required=False)

    @classmethod
    def async_mutate(cls, user, **data):
        from django.core.cache import cache
        from tasaf_payment.returned import BULK_OUTCOME_KEY, bulk_items, queue_bulk_decide
        try:
            _require_perms(user, TasafPaymentConfig.gql_unapplied_decide_perms)
            client_mutation_id = data.pop('client_mutation_id', None)
            data.pop('client_mutation_label', None)
            action, note = data.pop('action'), data.pop('note', None)
            items = bulk_items([str(u) for u in data.pop('item_uuids', None) or []], user=user, **data)
            result = queue_bulk_decide(user, action, note, items)
            if client_mutation_id:
                cache.set(BULK_OUTCOME_KEY.format(client_mutation_id), result, 24 * 3600)
            return None
        except Exception as exc:
            return _error(exc)


class CreateUnappliedResendsMutation(OpenIMISMutation):
    _mutation_module = TasafPaymentConfig.name
    _mutation_class = "CreateUnappliedResendsMutation"

    class Input(OpenIMISMutation.Input):
        pass

    @classmethod
    def async_mutate(cls, user, **data):
        from tasaf_payment.unapplied import create_resend_batches
        try:
            _require_perms(user, TasafPaymentConfig.gql_generate_paylist_perms)
            result = create_resend_batches(user)
            if result['errors']:
                made = f"{len(result['paylists'])} paylist(s) created; " if result['paylists'] else ''
                return [{'message': made + '; '.join(result['errors'])}]
            if not result['paylists']:
                return [{'message': 'No unapplied payment is ready to be re-sent'}]
            return None
        except Exception as exc:
            return _error(exc)


class SendUnappliedWithdrawalsMutation(OpenIMISMutation):
    _mutation_module = TasafPaymentConfig.name
    _mutation_class = "SendUnappliedWithdrawalsMutation"

    class Input(OpenIMISMutation.Input):
        pass

    @classmethod
    def async_mutate(cls, user, **data):
        from tasaf_payment.muse.withdrawal import queue_send
        try:
            _require_perms(user, TasafPaymentConfig.gql_unapplied_decide_perms)
            result = queue_send(user)
            if result.get('queued'):
                return None
            if result['failed'] or result['skipped']:
                parts = [f"{result['sent']} sent"]
                if result['failed']:
                    parts.append(f"{result['failed']} not sent: {'; '.join(result['errors'][:3])}")
                if result['skipped']:
                    parts.append(f"{result['skipped']} without a payment reference")
                return [{'message': ', '.join(parts)}]
            return None
        except Exception as exc:
            return _error(exc)


def _send_account_check(queue, user, job_uuid):
    try:
        _require_perms(user, TasafPaymentConfig.gql_account_check_perms)
        result = queue(user, job_uuid)
        if result and not result['requests'] and result.get('error'):
            return [{'message': result['error']}]
        if result and result['refused'] and result['refused'] == result['requests']:
            return [{'message': result['error'] or 'GePG did not accept the request'}]
        return None
    except Exception as exc:
        return _error(exc)


class SendAccountCheckMutation(OpenIMISMutation):
    _mutation_module = TasafPaymentConfig.name
    _mutation_class = "SendAccountCheckMutation"

    class Input(OpenIMISMutation.Input):
        job_uuid = graphene.UUID(required=True)

    @classmethod
    def async_mutate(cls, user, **data):
        from tasaf_payment.account_check import queue_send
        return _send_account_check(queue_send, user, data['job_uuid'])


class CheckAllAccountsMutation(OpenIMISMutation):
    _mutation_module = TasafPaymentConfig.name
    _mutation_class = "CheckAllAccountsMutation"

    class Input(OpenIMISMutation.Input):
        channel = graphene.String(required=False)

    @classmethod
    def async_mutate(cls, user, **data):
        from tasaf_payment.account_check import queue_check_all
        return _send_account_check(lambda u, _job: queue_check_all(u, data.get('channel')), user, None)


class ResendAccountCheckMutation(OpenIMISMutation):
    _mutation_module = TasafPaymentConfig.name
    _mutation_class = "ResendAccountCheckMutation"

    class Input(OpenIMISMutation.Input):
        job_uuid = graphene.UUID(required=True)

    @classmethod
    def async_mutate(cls, user, **data):
        from tasaf_payment.account_check import queue_resend
        return _send_account_check(queue_resend, user, data['job_uuid'])


class CycleClosureInputType(OpenIMISMutation.Input):
    payment_cycle_id = graphene.UUID(required=True)
    note = graphene.String(required=True)


class _CycleClosureAction:
    _mutation_module = TasafPaymentConfig.name

    @classmethod
    def _validate_mutation(cls, user, **data):
        _require_perms(user, TasafPaymentConfig.gql_cycle_closure_request_perms)

    @classmethod
    def _mutate(cls, user, **data):
        from tasaf_payment.closure import ClosureService
        result = cls._run(ClosureService(user), data)
        if not result.get('success'):
            raise ValidationError(result.get('error') or 'Closure request failed')


class RequestCycleClosureMutation(_CycleClosureAction, BaseMutation):
    _mutation_class = "RequestCycleClosureMutation"

    @staticmethod
    def _run(service, data):
        return service.request_close(data['payment_cycle_id'], data.get('note'))

    class Input(CycleClosureInputType):
        pass


class ConfirmPaaReviewMutation(BaseMutation):
    _mutation_class = "ConfirmPaaReviewMutation"
    _mutation_module = TasafPaymentConfig.name

    class Input(OpenIMISMutation.Input):
        review_id = graphene.UUID(required=True)
        note = graphene.String()
        exclusions = graphene.JSONString()

    @classmethod
    def _validate_mutation(cls, user, **data):
        _require_perms(user, TasafPaymentConfig.gql_paa_review_confirm_perms)

    @classmethod
    def _mutate(cls, user, **data):
        from tasaf_payment.paa import PaaReviewService
        exclusions = data.get('exclusions') or []
        if not isinstance(exclusions, list):
            raise ValidationError(_("tasaf_payment.error.paa_bad_exclusions"))
        try:
            PaaReviewService(user).confirm(data['review_id'], data.get('note') or '', exclusions)
        except ValueError as exc:
            raise ValidationError(str(exc))


class OverridePaaReviewMutation(BaseMutation):
    _mutation_class = "OverridePaaReviewMutation"
    _mutation_module = TasafPaymentConfig.name

    class Input(OpenIMISMutation.Input):
        review_id = graphene.UUID(required=True)
        reason = graphene.String(required=True)

    @classmethod
    def _validate_mutation(cls, user, **data):
        _require_perms(user, TasafPaymentConfig.gql_paa_review_override_perms)

    @classmethod
    def _mutate(cls, user, **data):
        from tasaf_payment.paa import PaaReviewService
        try:
            PaaReviewService(user).override(data['review_id'], data.get('reason'))
        except ValueError as exc:
            raise ValidationError(str(exc))


class RequestCycleReopenMutation(_CycleClosureAction, BaseMutation):
    _mutation_class = "RequestCycleReopenMutation"

    @staticmethod
    def _run(service, data):
        return service.request_reopen(data['payment_cycle_id'], data.get('note'))

    class Input(CycleClosureInputType):
        pass


# ─── Window sign-off ──────────────────────────────────────────────────────────

class _WindowSignoffAction:
    _mutation_module = TasafPaymentConfig.name
    _perms = None

    @classmethod
    def _validate_mutation(cls, user, **data):
        _require_perms(user, getattr(TasafPaymentConfig, cls._perms))

    @classmethod
    def _mutate(cls, user, **data):
        from tasaf_payment.window_signoff import WindowSignoffService
        result = cls._run(WindowSignoffService(user), data)
        if not result.get('success'):
            raise ValidationError(result.get('error') or 'Window sign-off action failed')


class SubmitWindowForSignoffMutation(_WindowSignoffAction, BaseMutation):
    _mutation_class = "SubmitWindowForSignoffMutation"
    _perms = 'gql_generate_paylist_perms'

    @staticmethod
    def _run(service, data):
        return service.prepare(data['payment_cycle_id'])

    class Input(OpenIMISMutation.Input):
        payment_cycle_id = graphene.UUID(required=True)


class HoldDisbursementPayeesMutation(_WindowSignoffAction, BaseMutation):
    _mutation_class = "HoldDisbursementPayeesMutation"
    _perms = 'gql_sign_disbursement_perms'

    @staticmethod
    def _run(service, data):
        return service.hold(data['disbursement_id'], data.get('district_ids'), data.get('hhids'), data.get('reason'))

    class Input(OpenIMISMutation.Input):
        disbursement_id = graphene.UUID(required=True)
        district_ids = graphene.List(graphene.Int, required=False)
        hhids = graphene.List(graphene.String, required=False)
        reason = graphene.String(required=True)


class ReleaseDisbursementMutation(_WindowSignoffAction, BaseMutation):
    _mutation_class = "ReleaseDisbursementMutation"
    _perms = 'gql_release_disbursement_perms'

    @staticmethod
    def _run(service, data):
        return service.release(data['disbursement_id'])

    class Input(DisbursementInputType):
        pass
