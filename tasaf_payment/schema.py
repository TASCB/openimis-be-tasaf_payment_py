import graphene
import graphene_django_optimizer as gql_optimizer
from gettext import gettext as _
from django.contrib.auth.models import AnonymousUser
from django.db.models import Count, OuterRef, Q, Subquery, Sum

from core.schema import OrderedDjangoFilterConnectionField
from core.services import wait_for_mutation
from core.utils import append_validity_filter
from tasaf_payment.apps import TasafPaymentConfig
from tasaf_payment.masking import mask_json_fields, mask_number_fields, number_lookup, sees_full_numbers
from tasaf_payment.scope import (
    HOUSEHOLD_LOCATION, ITEM_HOUSEHOLD_LOCATION, location_q, scope, visible_paylist, visible_paylists,
)
from tasaf_payment.gql_mutations import (
    SaveWithdrawalChargeMutation,
    DeleteWithdrawalChargeMutation,
    ImportWithdrawalChargesMutation,
    SaveFspMappingMutation,
    SaveFspProfileMutation, DeleteFspMutation,
    SaveMuseSettingsMutation,
    ApproveMuseChangeMutation,
    RejectMuseChangeMutation,
    CancelMuseChangeMutation,
    DecideUnappliedPaymentMutation,
    DecideUnappliedPaymentsMutation,
    CreateUnappliedResendsMutation,
    SendAccountCheckMutation,
    ResendAccountCheckMutation,
    CheckAllAccountsMutation,
    SendUnappliedWithdrawalsMutation,
    SaveGepgSettingsMutation,
    ResendGepgVerificationMutation,
    ReleaseGepgVerificationMutation,
    SaveTipsSettingsMutation,
    ResendTipsLookupMutation,
    ReleaseTipsLookupMutation,
    DeleteFspMappingMutation,
    SeedFspMappingsMutation,
    SaveFspChargesMutation,
    CreatePaymentAccountMutation,
    UpdatePaymentAccountMutation,
    DeletePaymentAccountMutation,
    RunVerificationMutation,
    ApprovePaymentAccountsMutation,
    RunBatchVerificationMutation,
    RunPreAuditMutation,
    RunBatchPreAuditMutation,
    GeneratePaylistMutation,
    ApprovePaylistMutation,
    CancelDisbursementMutation,
    RemoveDisbursementPayeesMutation, RequestCycleClosureMutation, RequestCycleReopenMutation,
    ConfirmPaaReviewMutation, OverridePaaReviewMutation,
    ResubmitDisbursementMutation,
    SubmitWindowForSignoffMutation, HoldDisbursementPayeesMutation, ReleaseDisbursementMutation,
    SubmitPaylistMutation,
    MoveRejectedToCaseManagementMutation,
)
from tasaf_payment.gql_queries import (
    AccountCheckJobGQLType,
    DisbursementGQLType,
    WithdrawalChargeGQLType,
    FspMappingGQLType,
    FspProviderGQLType,
    MuseSettingsGQLType,
    MuseReadinessGQLType,
    GepgSettingsGQLType,
    GepgReadinessGQLType,
    PaymentAccountGQLType,
    VerificationRecordGQLType,
    MuseVerificationRecordGQLType,
    PaylistGQLType,
    PaylistItemGQLType,
    MuseLogEntryGQLType,
    ReturnFeedbackGQLType,
)
from tasaf_payment.models import (
    AccountCheckJob,
    WithdrawalCharge,
    FspMapping,
    PaymentAccount,
    VerificationRecord,
    MuseVerificationRecord,
    Paylist,
    PaylistItem,
    ReturnFeedback,
    VerificationStatus,
    PaylistStatus,
    PaylistItemStatus,
    PaymentDestination,
    PAYLIST_IN_FLIGHT_STATUSES,
)



class DashboardAccountStatGQLType(graphene.ObjectType):
    status = graphene.String()
    count = graphene.Int()


class DashboardPaylistStatGQLType(graphene.ObjectType):
    status = graphene.String()
    count = graphene.Int()           # number of paylists in this status
    beneficiaries = graphene.Int()   # number of paylist items
    amount = graphene.Float()        # summed item amount (TZS)


class PaymentDashboardSummaryGQLType(graphene.ObjectType):
    accounts = graphene.List(DashboardAccountStatGQLType)
    paylists = graphene.List(DashboardPaylistStatGQLType)
    total_accounts = graphene.Int()
    total_paylists = graphene.Int()
    in_process_amount = graphene.Float()   # amount on paylists still with MUSE
    paid_amount = graphene.Float()         # amount on PROCESSED items (disbursed)




class EpaymentFspRowGQLType(graphene.ObjectType):
    epayment_code = graphene.String()
    households = graphene.Int()
    withdrawal_charges = graphene.Float()
    pct_payment = graphene.Float()
    child_grant = graphene.Float()
    disability_grant = graphene.Float()
    pwp_payment = graphene.Float()        # no PWP concept exists yet — always 0
    ei_payment = graphene.Float()        # Economic Inclusion — no data yet, always 0
    has_child = graphene.Int()
    primary_student = graphene.Int()
    secondary_student = graphene.Int()
    component_total = graphene.Float()    # pct_breakdown.raw_total — PRE household cap
    total_paid = graphene.Float()
    items = graphene.Int()


class EpaymentSummaryByFspGQLType(graphene.ObjectType):
    rows = graphene.List(EpaymentFspRowGQLType)
    totals = graphene.Field(EpaymentFspRowGQLType)


def _fsp_code_q(fsp_code, paylist_uuid=None):
    from tasaf_payment.charges import ChargeError, normalise_fsp, resolve_fsp_code
    accounts = PaymentAccount.objects.filter(is_deleted=False)
    if paylist_uuid:
        accounts = accounts.filter(paylist_items__paylist__uuid=paylist_uuid)
    code, names = normalise_fsp(fsp_code), []
    for name in accounts.values_list('fsp_name', flat=True).distinct():
        try:
            resolved = resolve_fsp_code(name)
        except ChargeError:
            continue
        if resolved == code:
            names.append(name)
    return Q(payment_account__fsp_name__in=names)


def _payee_name_q(text):
    from django.db.models import Exists, OuterRef
    from individual.models import GroupIndividual
    match = Q()
    for word in text.split():
        match &= Q(individual__first_name__icontains=word) | Q(individual__last_name__icontains=word)
    return Q(Exists(GroupIndividual.objects.filter(
        match, group_id=OuterRef('payment_account__group_beneficiary__group_id'),
        is_deleted=False, recipient_type='PRIMARY')))


def unapplied_bulk_filter_args():
    return dict(
        hhid=graphene.String(), fsp_name=graphene.String(), account_number=graphene.String(),
        batch_reference=graphene.String(), location_id=graphene.Int(), reason=graphene.String(),
        suggested=graphene.String(), payment_cycle_id=graphene.UUID(),
    )


def paylist_item_filters(user=None, **kwargs):
    filters = []
    if kwargs.get("paylist_uuid"):
        filters.append(Q(paylist__uuid=kwargs["paylist_uuid"]))
    if kwargs.get("disbursement_id"):
        filters.append(Q(paylist__disbursement_id=kwargs["disbursement_id"]))
    if kwargs.get("status"):
        filters.append(Q(status=kwargs["status"]))
    if kwargs.get("muse_reference__icontains"):
        filters.append(Q(muse_reference__icontains=kwargs["muse_reference__icontains"].strip()))
    if kwargs.get("account_number"):
        lookup = number_lookup(user) if user else 'icontains'
        filters.append(Q(**{f'payment_account__account_number__{lookup}': kwargs["account_number"].strip()}))
    if kwargs.get("fsp_name"):
        filters.append(Q(payment_account__fsp_name__icontains=kwargs["fsp_name"].strip()))
    if kwargs.get("fsp_code"):
        filters.append(_fsp_code_q(kwargs["fsp_code"], kwargs.get("paylist_uuid")))
    if kwargs.get("payee_name"):
        filters.append(_payee_name_q(kwargs["payee_name"]))
    if kwargs.get("benefit_code"):
        filters.append(Q(benefit_consumption__code__icontains=kwargs["benefit_code"].strip()))
    if kwargs.get("hhid"):
        filters.append(Q(payment_account__group_beneficiary__group__code__icontains=kwargs["hhid"].strip()))
    if kwargs.get("payee_code"):
        from tasaf_payment.payee_code import PayeeCodeError, decode_payee_code
        try:
            filters.append(Q(payment_account__group_beneficiary__group__code=decode_payee_code(
                kwargs["payee_code"].strip())))
        except PayeeCodeError:
            filters.append(Q(pk__in=[]))
    if kwargs.get("location_id"):
        from tasaf_payment.services import location_descendants_q
        filters.append(location_descendants_q(
            kwargs["location_id"], base='payment_account__group_beneficiary__group__location'))
    if kwargs.get("resolution"):
        from tasaf_payment.returned import resolution_q
        filters.append(resolution_q(kwargs["resolution"].strip().upper()))
    if kwargs.get("batch_reference"):
        filters.append(Q(paylist__muse_batch_reference__icontains=kwargs["batch_reference"].strip()))
    if kwargs.get("suggested"):
        from tasaf_payment.returned import suggested_q
        filters.append(suggested_q(kwargs["suggested"]))
    if kwargs.get("reason"):
        from tasaf_payment.returned import reason_q
        filters.append(reason_q(kwargs["reason"]))
    if kwargs.get("payment_cycle_id"):
        from tasaf_payment.reports import cycle_q
        filters.append(cycle_q(kwargs["payment_cycle_id"]))
    if kwargs.get("reason_code"):
        from django.db.models import Exists, OuterRef
        filters.append(Q(Exists(ReturnFeedback.objects.filter(
            paylist_item_id=OuterRef('id'), is_deleted=False, reason_code__iexact=kwargs["reason_code"].strip()))))
    return filters


def _report_filters(kwargs):
    return {k: kwargs.get(k) for k in ('payment_cycle_id', 'date_from', 'date_to', 'destination')}


def _account_status_counts():
    rows = (
        PaymentAccount.objects.filter(is_deleted=False)
        .values("verification_status").annotate(c=Count("id"))
    )
    by_status = {row["verification_status"]: row["c"] for row in rows}
    return [
        DashboardAccountStatGQLType(status=st.name, count=by_status.get(st.value, 0))
        for st in VerificationStatus
    ]


class Query(graphene.ObjectType):

    verification_batch_preview = graphene.Field(
        graphene.JSONString,
        fsp_type=graphene.String(),
        fsp_name_icontains=graphene.String(),
        account_number_icontains=graphene.String(),
        location_id=graphene.Int(),
        before_first_payment=graphene.Boolean(),
        sample_rows=graphene.Int(),
        description="The GovESB messages 'Verify all matching' would publish for these filters. "
                    "Read-only: nothing is sent and no account changes.",
    )

    unapplied_withdrawals_pending = graphene.Int(
        description="Unapplied-withdrawn payments not yet reported to MUSE (or that MUSE refused).")
    unapplied_bulk_preview = graphene.JSONString(
        action=graphene.String(required=True), note=graphene.String(),
        item_uuids=graphene.List(graphene.UUID), **unapplied_bulk_filter_args())
    unapplied_bulk_outcome = graphene.JSONString(client_mutation_id=graphene.String(required=True))
    unapplied_overdue = graphene.JSONString()
    unapplied_resend_preview = graphene.JSONString(
        description="Per payroll and channel: unapplied re-sends ready, and those waiting for their account.")
    unapplied_reconciliation = graphene.JSONString(
        payment_cycle_id=graphene.UUID(), date_from=graphene.Date(), date_to=graphene.Date(),
        destination=graphene.String(),
        description="Unapplied payments by provider: returned = re-paid + withdrawn + lapsed + still held.")
    unapplied_reconciliation_export = graphene.String(
        payment_cycle_id=graphene.UUID(), date_from=graphene.Date(), date_to=graphene.Date(),
        destination=graphene.String(), description="The reconciliation as CSV; returns the export name.")

    account_check_job = OrderedDjangoFilterConnectionField(
        AccountCheckJobGQLType, orderBy=graphene.List(of_type=graphene.String))
    account_check_all_preview = graphene.Field(
        graphene.JSONString, description="What Check all accounts would send: {allowed, count, channel, problems}.")
    account_check_summary = graphene.Field(graphene.JSONString, uuid=graphene.UUID(required=True),
                                           description="One bulk account check: rows per FSP and invalid rows.")
    account_check_export = graphene.String(uuid=graphene.UUID(required=True),
                                           description="The check's results as CSV, built now for the caller; "
                                                       "returns the export name for core's fetch_export.")

    disbursement_report = graphene.Field(
        graphene.JSONString,
        disbursement_id=graphene.UUID(required=True),
        description="A disbursement's payees per channel and FSP, in the Reports FSP-summary layout.",
    )
    disbursement_flagged_payees = graphene.Field(
        graphene.JSONString,
        disbursement_id=graphene.UUID(required=True),
        description="Payees a returned disbursement should drop: named by the signer, repeated households, "
                    "shared accounts.",
    )
    disbursement_export = graphene.String(
        disbursement_id=graphene.UUID(required=True),
        description="Every payee of a disbursement as CSV; returns the export name for core's fetch_export.",
    )

    payrolls_to_generate = graphene.Field(
        graphene.JSONString,
        description="Approved payrolls with payees not yet on a paylist (the Generate picker).",
    )

    windows_to_sign = graphene.Field(
        graphene.JSONString, counts=graphene.Boolean(default_value=True),
        description="Payment windows with payees to submit for sign-off, and whether a main or top-up is next; "
                    "counts=false lists them without counting (fast).",
    )
    window_signoff_summary = graphene.Field(
        graphene.JSONString, payment_cycle_id=graphene.UUID(required=True),
        description="Each sign-off of a window: signed, sent, waiting, dropped at release, held and removed.",
    )
    disbursements_awaiting_release = graphene.Field(
        graphene.JSONString, description="Signed disbursements waiting for the Disbursement Manager's release.",
    )
    disbursement_returns = graphene.Field(
        graphene.JSONString, disbursement_id=graphene.UUID(required=True),
        description="Every earlier rejection or return of this disbursement, oldest first.",
    )
    disbursement_hold_options = graphene.Field(
        graphene.JSONString, disbursement_id=graphene.UUID(required=True),
        description="Whether this signer may hold payees now, and the districts of the disbursement.",
    )

    paylist_generation_preview = graphene.Field(
        graphene.JSONString,
        payroll_id=graphene.UUID(),
        payment_cycle_id=graphene.UUID(),
        batch_type=graphene.String(required=True),
        destination=graphene.String(),
        fsp_code=graphene.String(),
        description="What generating this batch would include, leave out and warn about. Read-only.",
    )

    paylist_muse_preview = graphene.Field(
        graphene.JSONString,
        paylist_uuid=graphene.UUID(required=True),
        sample_rows=graphene.Int(),
        description="The MUSE BULK_PAYMENT message a submit of this paylist would carry, and what "
                    "MUSE's schema would reject in it. Read-only: nothing is sent.",
    )

    epayment_fsp_items = OrderedDjangoFilterConnectionField(
        PaylistItemGQLType,
        orderBy=graphene.List(of_type=graphene.String),
        epayment_code=graphene.String(required=True),
        payment_cycle_id=graphene.UUID(required=False),
        date_from=graphene.Date(required=False),
        date_to=graphene.Date(required=False),
        destination=graphene.String(required=False),
        include_unpaid=graphene.Boolean(required=False),
        description="Paid items behind one FSP row of the e-Payment summary, for "
                    "reconciliation. Defaults to PROCESSED only, matching the report.",
    )

    epayment_beneficiary_items = OrderedDjangoFilterConnectionField(
        PaylistItemGQLType,
        orderBy=graphene.List(of_type=graphene.String),
        payment_account_uuid=graphene.UUID(required=True),
        description="Every payment made to one beneficiary's account, all statuses, "
                    "so an auditor can see their full history from the FSP drill-down.",
    )

    epayment_summary_by_fsp_export = graphene.String(
        payment_cycle_id=graphene.UUID(required=False),
        date_from=graphene.Date(required=False),
        date_to=graphene.Date(required=False),
        destination=graphene.String(required=False),
        description="Writes the FSP summary as .xlsx and returns the export name for "
                    "core's /api/core/fetch_export.",
    )

    unapplied_summary = graphene.Field(
        graphene.JSONString,
        payment_cycle_id=graphene.UUID(required=False),
        date_from=graphene.Date(required=False),
        date_to=graphene.Date(required=False),
        destination=graphene.String(required=False),
        description="Unapplied payments per progress status (count and amount), for the Reports tab.",
    )

    epayment_summary_by_fsp = graphene.Field(
        EpaymentSummaryByFspGQLType,
        payment_cycle_id=graphene.UUID(required=False),
        date_from=graphene.Date(required=False),
        date_to=graphene.Date(required=False),
        destination=graphene.String(required=False),
        description="Summary of e-Payment by FSP. Counts only PROCESSED (confirmed paid) items.",
    )

    # ── Payment accounts ──────────────────────────────────────────────────────
    payment_account = OrderedDjangoFilterConnectionField(
        PaymentAccountGQLType,
        orderBy=graphene.List(of_type=graphene.String),
        applyDefaultValidityFilter=graphene.Boolean(),
        client_mutation_id=graphene.String(),
        uuid=graphene.UUID(),
        group_beneficiary_uuid=graphene.UUID(),
        location_id=graphene.Int(),
    )

    # ── MUSE verification records ─────────────────────────────────────────────
    muse_verification_record = OrderedDjangoFilterConnectionField(
        MuseVerificationRecordGQLType,
        orderBy=graphene.List(of_type=graphene.String),
        payment_account_uuid=graphene.UUID(),
        # verification_type, result handled by filter_fields
    )

    # ── Withdrawal charges (tariff table) ─────────────────────────────────────
    withdrawal_charge = OrderedDjangoFilterConnectionField(
        WithdrawalChargeGQLType,
        orderBy=graphene.List(of_type=graphene.String),
    )
    # FSP display-name -> tariff-code map, editable so a new FSP can be onboarded in the UI.
    fsp_mapping = OrderedDjangoFilterConnectionField(
        FspMappingGQLType,
        orderBy=graphene.List(of_type=graphene.String),
    )
    fsp_providers = graphene.List(FspProviderGQLType)
    muse_settings = graphene.Field(MuseSettingsGQLType)
    muse_readiness = graphene.Field(MuseReadinessGQLType)
    muse_change_requests = graphene.Field(graphene.JSONString, status=graphene.String(),
                                          kinds=graphene.List(graphene.String), limit=graphene.Int())
    gepg_settings = graphene.Field(GepgSettingsGQLType)
    gepg_readiness = graphene.Field(GepgReadinessGQLType)
    gepg_verification_requests = graphene.Field(graphene.JSONString, status=graphene.String(),
                                                offset=graphene.Int(), limit=graphene.Int(), fsp=graphene.String())
    verification_outcome = graphene.Field(graphene.JSONString, client_mutation_id=graphene.String(required=True))
    pre_audit_outcome = graphene.Field(graphene.JSONString, client_mutation_id=graphene.String(required=True))
    verification_route = graphene.String()
    tips_settings = graphene.Field(graphene.JSONString)
    tips_readiness = graphene.Field(graphene.JSONString)
    tips_lookup_requests = graphene.Field(graphene.JSONString, status=graphene.String(), offset=graphene.Int(),
                                          limit=graphene.Int(), fsp=graphene.String())
    tips_lookup_items = graphene.Field(graphene.JSONString, msg_id=graphene.String(required=True),
                                       offset=graphene.Int(), limit=graphene.Int(), search=graphene.String())
    pre_audit_window_overview = graphene.Field(graphene.JSONString, payment_cycle_id=graphene.UUID(required=True),
                                               location_id=graphene.Int())
    pre_audit_compliance = graphene.Field(graphene.JSONString, payment_cycle_id=graphene.UUID(required=True),
                                          location_id=graphene.Int(), status=graphene.String(),
                                          search=graphene.String(), offset=graphene.Int(), limit=graphene.Int(),
                                          refresh=graphene.Boolean())
    pre_audit_compliance_export = graphene.String(payment_cycle_id=graphene.UUID(required=True),
                                                  location_id=graphene.Int(), status=graphene.String())
    pre_audit_duplicates = graphene.Field(graphene.JSONString, payment_cycle_id=graphene.UUID(required=True),
                                          location_id=graphene.Int(), kind=graphene.String(),
                                          search=graphene.String(), offset=graphene.Int(), limit=graphene.Int(),
                                          refresh=graphene.Boolean())
    pre_audit_findings = graphene.Field(graphene.JSONString, payment_cycle_id=graphene.UUID(required=True),
                                        status=graphene.String(), kind=graphene.String(), search=graphene.String(),
                                        offset=graphene.Int(), limit=graphene.Int(),
                                        description="Findings sent to PCT for one window, with counts by status")
    pre_audit_finding = graphene.Field(graphene.JSONString, id=graphene.UUID(required=True),
                                       description="One finding with its messages and attachments")
    pre_audit_finding_keys = graphene.Field(graphene.JSONString, payment_cycle_id=graphene.UUID(required=True),
                                            description="Newest finding per kind:key, for the check lists")
    pre_audit_data_updates = graphene.Field(graphene.JSONString, payment_cycle_id=graphene.UUID(required=True),
                                            location_id=graphene.Int(), status=graphene.String(),
                                            search=graphene.String(), offset=graphene.Int(), limit=graphene.Int(),
                                            description="Case-management updates of the window's households")
    cycle_closure = graphene.Field(graphene.JSONString, payment_cycle_id=graphene.UUID(required=True),
                                   description="Closure status, checklist and history of one payment cycle")
    cycle_closures = graphene.Field(graphene.JSONString, description="Recent payment cycles with closure status")
    audit_report = graphene.Field(graphene.JSONString, kind=graphene.String(required=True),
                                  date_from=graphene.Date(), date_to=graphene.Date(), search=graphene.String(),
                                  page=graphene.Int(), page_size=graphene.Int(), export=graphene.Boolean(),
                                  description="Audit reports for auditors: one page of rows, or CSV with export")
    payment_generation_summary = graphene.Field(
        graphene.JSONString, level=graphene.String(), payment_cycle_id=graphene.UUID(),
        destination=graphene.String(), date_from=graphene.Date(), date_to=graphene.Date(),
        location_uuid=graphene.UUID(), export=graphene.Boolean(),
        description="RPT-01: generated payees and amounts per region, PAA, ward or village; CSV with export")
    household_payments = graphene.Field(
        graphene.JSONString, group_id=graphene.UUID(required=True), page=graphene.Int(), page_size=graphene.Int(),
        export=graphene.Boolean(),
        description="One household's payments across all its accounts, newest first; CSV with export")
    payment_reconciliation_by_area = graphene.Field(
        graphene.JSONString, level=graphene.String(), payment_cycle_id=graphene.UUID(),
        destination=graphene.String(), date_from=graphene.Date(), date_to=graphene.Date(),
        location_uuid=graphene.UUID(), export=graphene.Boolean(),
        description="FR-027: sent, paid, returned and not reported per region, PAA, ward or village")
    payment_sent_returned = graphene.Field(
        graphene.JSONString, payment_cycle_id=graphene.UUID(), destination=graphene.String(),
        date_from=graphene.Date(), date_to=graphene.Date(), location_uuid=graphene.UUID(),
        page=graphene.Int(), page_size=graphene.Int(), replies_page=graphene.Int(),
        replies_page_size=graphene.Int(), export=graphene.String(),
        description="FR-024: what each paylist sent next to what MUSE reported, and the MUSE replies that "
                    "matched no payment; export 'paylists' or 'replies' for CSV")
    payment_list_report = graphene.Field(
        graphene.JSONString, payment_cycle_id=graphene.UUID(), destination=graphene.String(),
        date_from=graphene.Date(), date_to=graphene.Date(), location_uuid=graphene.UUID(),
        search=graphene.String(), status=graphene.String(), page=graphene.Int(), page_size=graphene.Int(),
        export=graphene.Boolean(),
        description="RPT-02: payees with their itemised payment; one page of rows, or CSV with export")
    payment_slip_report_rows = graphene.Field(
        graphene.JSONString, payment_cycle_id=graphene.UUID(), destination=graphene.String(),
        date_from=graphene.Date(), date_to=graphene.Date(), location_uuid=graphene.UUID(),
        search=graphene.String(), status=graphene.String(),
        description="RPT-02: one itemised slip row per payee for the slip PDF")
    paa_review_cycles = graphene.Field(graphene.JSONString, description="Recent payment cycles under PAA review")
    paa_reviews = graphene.Field(graphene.JSONString, payment_cycle_id=graphene.UUID(required=True),
                                 description="PAA district reviews of one payment cycle in the user's districts")
    pre_audit_household = graphene.Field(graphene.JSONString, payment_cycle_id=graphene.UUID(required=True),
                                         group_id=graphene.UUID(), hhid=graphene.String())
    gepg_verification_items = graphene.Field(graphene.JSONString,
                                             acc_verif_id=graphene.String(required=True), offset=graphene.Int(),
                                             limit=graphene.Int(), search=graphene.String(),
                                             decision=graphene.String())
    gepg_verification_items_export = graphene.String(
        acc_verif_id=graphene.String(required=True), search=graphene.String(), decision=graphene.String(),
        description="A GePG request's accounts as CSV under the dialog's filters; returns the export name.")
    # Current bands for one FSP, for the config editor.
    fsp_band_set = graphene.List(WithdrawalChargeGQLType, fsp_code=graphene.String(required=True))

    # ── Paylists ──────────────────────────────────────────────────────────────
    disbursement = OrderedDjangoFilterConnectionField(
        DisbursementGQLType,
        orderBy=graphene.List(of_type=graphene.String),
    )

    paylist = OrderedDjangoFilterConnectionField(
        PaylistGQLType,
        orderBy=graphene.List(of_type=graphene.String),
        payroll_id=graphene.Int(),
        payment_cycle_id=graphene.Int(),
        # batch_type, status handled by filter_fields
    )

    paylist_item = OrderedDjangoFilterConnectionField(
        PaylistItemGQLType,
        orderBy=graphene.List(of_type=graphene.String),
        paylist_uuid=graphene.UUID(),
        disbursement_id=graphene.UUID(),
        account_number=graphene.String(),
        fsp_name=graphene.String(),
        benefit_code=graphene.String(),
        hhid=graphene.String(),
        payee_code=graphene.String(),
        payee_name=graphene.String(),
        fsp_code=graphene.String(),
        location_id=graphene.Int(),
        resolution=graphene.String(),
        batch_reference=graphene.String(),
        reason_code=graphene.String(),
        reason=graphene.String(),
        suggested=graphene.String(),
        payment_cycle_id=graphene.UUID(),
        # status, muse_reference handled by filter_fields
    )
    unapplied_items_export = graphene.String(
        hhid=graphene.String(),
        fsp_name=graphene.String(),
        account_number=graphene.String(),
        resolution=graphene.String(),
        batch_reference=graphene.String(),
        location_id=graphene.Int(),
        reason=graphene.String(),
        suggested=graphene.String(),
        payment_cycle_id=graphene.UUID(),
        file_format=graphene.String(),
        fields=graphene.List(graphene.String),
        fields_columns=graphene.String(),
        description="The Unapplied Payments page matching the filters as CSV; returns the export name "
                    "for core's /api/core/fetch_export.",
    )
    paylist_items_export = graphene.String(
        paylist_uuid=graphene.UUID(required=True),
        account_number=graphene.String(),
        fsp_name=graphene.String(),
        benefit_code=graphene.String(),
        hhid=graphene.String(),
        payee_code=graphene.String(),
        payee_name=graphene.String(),
        fsp_code=graphene.String(),
        location_id=graphene.Int(),
        status=graphene.String(),
        muse_reference=graphene.String(),
        description="The paylist's items matching the filters as CSV; returns the export name for "
                    "core's /api/core/fetch_export.",
    )
    paylist_pdf_rows = graphene.JSONString(
        paylist_uuid=graphene.UUID(required=True),
        description="The paylist's payees for its PDF: hhid, representative, fsp, account, amount.")
    paylist_pdf_breakdown = graphene.JSONString(
        paylist_uuid=graphene.UUID(required=True),
        description="Totals for the paylist PDF's summary page: payments, deductions, total.")
    paylist_benefit_breakdown = graphene.JSONString(
        paylist_uuid=graphene.UUID(required=True),
        description="The batch by benefit category, ending on the total sent to MUSE; blocked when it does not add up.")
    paylist_benefit_breakdown_export = graphene.String(
        paylist_uuid=graphene.UUID(required=True), description="The benefit breakdown as CSV (core export).")
    paylist_fsp_options = graphene.List(
        FspProviderGQLType, paylist_uuid=graphene.UUID(required=True),
        description="The Charges-list FSPs present in one paylist, for its FSP filter.")
    paylist_muse_log = graphene.List(
        MuseLogEntryGQLType,
        paylist_uuid=graphene.UUID(required=True),
        limit=graphene.Int(),
        description="Send attempts and MUSE's messages for one paylist, newest first.",
    )

    # ── Return feedback ───────────────────────────────────────────────────────
    return_feedback = OrderedDjangoFilterConnectionField(
        ReturnFeedbackGQLType,
        orderBy=graphene.List(of_type=graphene.String),
        paylist_uuid=graphene.UUID(),
    )

    # ── Legacy (read-only audit trail) ────────────────────────────────────────
    verification_record = OrderedDjangoFilterConnectionField(
        VerificationRecordGQLType,
        orderBy=graphene.List(of_type=graphene.String),
        payment_account_uuid=graphene.UUID(),
    )

    # ── Dashboard summary (counts + amounts in one query) ─────────────────────
    payment_dashboard_summary = graphene.Field(PaymentDashboardSummaryGQLType)
    payment_dashboard_money = graphene.Field(
        graphene.JSONString, payment_cycle_id=graphene.UUID(),
        description="Money for one payment window (default: the newest that sent money) and the last six windows.",
    )
    payment_account_status_counts = graphene.List(DashboardAccountStatGQLType)

    # ─── Resolvers ───────────────────────────────────────────────────────────

    def resolve_payment_account(self, info, **kwargs):
        Query._check_any_permission(info.context.user, [
            TasafPaymentConfig.gql_payment_account_search_perms,
            TasafPaymentConfig.gql_pre_audit_search_perms,
        ])
        filters = append_validity_filter(**kwargs)

        client_mutation_id = kwargs.get("client_mutation_id")
        if client_mutation_id:
            wait_for_mutation(client_mutation_id)
            filters.append(Q(mutations__mutation__client_mutation_id=client_mutation_id))

        if kwargs.get("uuid"):
            filters.append(Q(uuid=kwargs["uuid"]))
        if kwargs.get("group_beneficiary_uuid"):
            filters.append(Q(group_beneficiary_id=kwargs["group_beneficiary_uuid"]))
        if kwargs.get("pre_audit_status"):
            filters.append(Q(pre_audit_status=kwargs["pre_audit_status"]))
        if kwargs.get("active_check_status"):
            filters.append(Q(active_check_status=kwargs["active_check_status"]))
        if kwargs.get("location_id"):
            from tasaf_payment.services import location_descendants_q
            filters.append(location_descendants_q(kwargs["location_id"]))
        if not sees_full_numbers(info.context.user):
            for lookup in ("account_number__icontains", "account_number__istartswith"):
                if kwargs.get(lookup):
                    filters.append(Q(account_number=kwargs[lookup].strip()))

        accounts = scope(PaymentAccount.objects.filter(*filters), info.context.user, HOUSEHOLD_LOCATION)
        return gql_optimizer.query(accounts, info)

    def resolve_muse_verification_record(self, info, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_muse_verification_search_perms)
        filters = [Q(is_deleted=False)]

        if kwargs.get("payment_account_uuid"):
            filters.append(Q(payment_account__uuid=kwargs["payment_account_uuid"]))
        if kwargs.get("verification_type"):
            filters.append(Q(verification_type=kwargs["verification_type"]))
        if kwargs.get("result"):
            filters.append(Q(result=kwargs["result"]))

        records = scope(MuseVerificationRecord.objects.filter(*filters), info.context.user,
                        'payment_account__' + HOUSEHOLD_LOCATION)
        return gql_optimizer.query(records.order_by('-received_at'), info)

    def resolve_disbursement(self, info, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_paylist_search_perms)
        from tasaf_payment.models import Disbursement
        mine = visible_paylists(Paylist.objects.filter(is_deleted=False), info.context.user)
        return gql_optimizer.query(
            Disbursement.objects.filter(is_deleted=False, paylists__in=mine).distinct(), info)

    def resolve_paylist(self, info, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_paylist_search_perms)
        filters = [Q(is_deleted=False)]

        if kwargs.get("batch_type"):
            filters.append(Q(batch_type=kwargs["batch_type"]))
        if kwargs.get("status"):
            filters.append(Q(status=kwargs["status"]))
        if kwargs.get("payroll_id"):
            filters.append(Q(payroll_id=kwargs["payroll_id"]))
        if kwargs.get("payment_cycle_id"):
            filters.append(Q(payment_cycle_id=kwargs["payment_cycle_id"]))

        user = info.context.user
        mine = scope(PaylistItem.objects.filter(paylist=OuterRef('pk'), is_deleted=False), user,
                     ITEM_HOUSEHOLD_LOCATION)
        items = mine.order_by().values('paylist').annotate(n=Count('id')).values('n')
        return gql_optimizer.query(
            visible_paylists(Paylist.objects.filter(*filters), user).annotate(_item_count=Subquery(items)), info)

    def resolve_paylist_item(self, info, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_paylist_search_perms)
        filters = [Q(is_deleted=False)]

        filters.extend(paylist_item_filters(info.context.user, **kwargs))
        items = scope(PaylistItem.objects.filter(*filters), info.context.user, ITEM_HOUSEHOLD_LOCATION)
        return gql_optimizer.query(items, info)

    def resolve_unapplied_items_export(self, info, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_return_feedback_search_perms)
        from tasaf_payment.reports import export_unapplied_items
        for key in ('file_format', 'fields', 'fields_columns'):
            kwargs.pop(key, None)
        items = scope(PaylistItem.objects.filter(*paylist_item_filters(info.context.user, **kwargs),
                                                 is_deleted=False, status=PaylistItemStatus.UNAPPLIED),
                      info.context.user, ITEM_HOUSEHOLD_LOCATION)
        return export_unapplied_items(info.context.user, items)

    def resolve_paylist_items_export(self, info, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_paylist_search_perms)
        from tasaf_payment.reports import export_paylist_items
        if kwargs.get("muse_reference"):
            kwargs["muse_reference__icontains"] = kwargs.pop("muse_reference")
        items = scope(PaylistItem.objects.filter(*paylist_item_filters(info.context.user, **kwargs),
                                                 is_deleted=False),
                      info.context.user, ITEM_HOUSEHOLD_LOCATION)
        return export_paylist_items(info.context.user, items)

    def resolve_paylist_pdf_rows(self, info, paylist_uuid):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_paylist_search_perms)
        from tasaf_payment.reports import PaylistPdfTooLarge, paylist_pdf_rows
        user = info.context.user
        paylist = visible_paylist(user, uuid=paylist_uuid)
        try:
            return paylist_pdf_rows(paylist, location_q(user, ITEM_HOUSEHOLD_LOCATION)) if paylist else []
        except PaylistPdfTooLarge as exc:
            raise ValueError(_(str(exc)))

    def resolve_paylist_pdf_breakdown(self, info, paylist_uuid):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_paylist_search_perms)
        from tasaf_payment.reports import PaylistPdfTooLarge, paylist_pdf_breakdown
        user = info.context.user
        paylist = visible_paylist(user, uuid=paylist_uuid)
        try:
            return paylist_pdf_breakdown(paylist, location_q(user, ITEM_HOUSEHOLD_LOCATION)) if paylist else None
        except PaylistPdfTooLarge:
            return None

    def resolve_paylist_benefit_breakdown(self, info, paylist_uuid):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_paylist_search_perms)
        from tasaf_payment.breakdown import batch_breakdown
        paylist = visible_paylists(Paylist.objects.filter(uuid=paylist_uuid, is_deleted=False),
                                   info.context.user).select_related('payroll__payment_plan').first()
        return batch_breakdown(paylist) if paylist else None

    def resolve_paylist_benefit_breakdown_export(self, info, paylist_uuid):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_paylist_search_perms)
        from tasaf_payment.breakdown import export_breakdown
        paylist = visible_paylists(Paylist.objects.filter(uuid=paylist_uuid, is_deleted=False),
                                   info.context.user).select_related('payroll__payment_plan').first()
        return export_breakdown(info.context.user, paylist) if paylist else None

    def resolve_paylist_fsp_options(self, info, paylist_uuid):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_paylist_search_perms)
        from tasaf_payment.muse.setup import paylist_fsps
        if not visible_paylist(info.context.user, uuid=paylist_uuid):
            return []
        return [FspProviderGQLType(**row) for row in paylist_fsps(paylist_uuid)]

    def resolve_paylist_muse_log(self, info, paylist_uuid, limit=None):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_paylist_search_perms)
        try:
            from muse_payment_adaptor.models import MuseTransactionLog
        except ImportError:
            return []
        from tasaf_payment.muse.inbound import muse_feedback
        paylist = visible_paylist(info.context.user, uuid=paylist_uuid)
        if not paylist:
            return []
        match = Q(paylist_uuid=str(paylist.uuid))
        if paylist.muse_msg_id:
            match |= Q(msg_id=paylist.muse_msg_id)
        rows = MuseTransactionLog.objects.filter(match).order_by('-created_at', '-id')[:min(limit or 100, 500)]
        sees_body = info.context.user.has_perms(TasafPaymentConfig.gql_muse_settings_search_perms)
        return [MuseLogEntryGQLType(
            created_at=r.created_at, direction=r.direction, transaction_type=r.transaction_type,
            status=r.status, attempt_number=r.attempt_number, msg_id=r.msg_id,
            muse_reference=r.muse_reference, esb_request_id=r.esb_request_id,
            http_status_code=r.http_status_code, item_count=r.item_count,
            amount=float(r.amount) if r.amount is not None else None, benefit_code=r.benefit_code,
            error_message=r.error_message,
            response_body=(r.response_body or '')[:2000] if sees_body else '',
            muse_feedback=muse_feedback(r.response_body),
        ) for r in rows]

    def resolve_return_feedback(self, info, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_return_feedback_search_perms)
        filters = [Q(is_deleted=False)]

        if kwargs.get("paylist_uuid"):
            filters.append(Q(paylist_item__paylist__uuid=kwargs["paylist_uuid"]))

        feedback = scope(ReturnFeedback.objects.filter(*filters), info.context.user,
                         'paylist_item__' + ITEM_HOUSEHOLD_LOCATION)
        return gql_optimizer.query(feedback, info)

    def resolve_verification_record(self, info, **kwargs):
        # Legacy NIDA audit trail — read-only
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_payment_account_search_perms)
        filters = []
        if kwargs.get("payment_account_uuid"):
            filters.append(Q(payment_account__uuid=kwargs["payment_account_uuid"]))
        records = scope(VerificationRecord.objects.filter(*filters), info.context.user,
                        'payment_account__' + HOUSEHOLD_LOCATION)
        return gql_optimizer.query(records, info)

    def resolve_epayment_beneficiary_items(self, info, **kwargs):
        """One beneficiary's full payment history, deliberately unfiltered by status.

        The FSP drill-down is scoped to PROCESSED so it reconciles; this level is the
        opposite — an auditor looking at a single household wants everything that was
        ever attempted for them, including what came back.
        """
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_reports_perms)

        return gql_optimizer.query(
            PaylistItem.objects.filter(
                is_deleted=False,
                payment_account__uuid=kwargs['payment_account_uuid'],
            ),
            info,
        )

    def resolve_epayment_fsp_items(self, info, **kwargs):
        """The individual payments behind one FSP row, so an auditor can reconcile.

        Same scope rule as the summary — PROCESSED only — so the rows here add up to
        the figure clicked on. ``include_unpaid`` widens it to returned/unapplied/
        pending for investigating a discrepancy, and is off by default precisely so
        the default view reconciles.
        """
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_reports_perms)
        from tasaf_payment.reports import fsp_names_for_code

        names = fsp_names_for_code(kwargs.get('epayment_code'))
        filters = [Q(is_deleted=False), Q(payment_account__fsp_name__in=names)]

        if not kwargs.get('include_unpaid'):
            filters.append(Q(status=PaylistItemStatus.PROCESSED))
        if kwargs.get('payment_cycle_id'):
            from tasaf_payment.reports import cycle_q
            filters.append(cycle_q(kwargs['payment_cycle_id']))
        if kwargs.get('destination'):
            filters.append(Q(paylist__destination=kwargs['destination']))
        if kwargs.get('date_from'):
            filters.append(Q(settled_at__gte=kwargs['date_from']))
        if kwargs.get('date_to'):
            filters.append(Q(settled_at__lte=kwargs['date_to']))

        return gql_optimizer.query(PaylistItem.objects.filter(*filters), info)

    def resolve_epayment_summary_by_fsp_export(self, info, **kwargs):
        """CSV export via core's export transport."""
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_reports_perms)
        from tasaf_payment.reports import export_epayment_summary_by_fsp

        return export_epayment_summary_by_fsp(
            info.context.user,
            payment_cycle_id=kwargs.get('payment_cycle_id'),
            date_from=kwargs.get('date_from'),
            date_to=kwargs.get('date_to'),
            destination=kwargs.get('destination'),
        )

    def resolve_unapplied_summary(self, info, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_reports_perms)
        from tasaf_payment.reports import unapplied_summary
        return unapplied_summary(**_report_filters(kwargs))

    def resolve_epayment_summary_by_fsp(self, info, **kwargs):
        """Summary of e-Payment by FSP."""
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_reports_perms)
        from tasaf_payment.reports import epayment_summary_by_fsp

        result = epayment_summary_by_fsp(
            payment_cycle_id=kwargs.get('payment_cycle_id'),
            date_from=kwargs.get('date_from'),
            date_to=kwargs.get('date_to'),
            destination=kwargs.get('destination'),
        )
        to_row = lambda r: EpaymentFspRowGQLType(  # noqa: E731
            epayment_code=r['epayment_code'],
            households=r['households'],
            withdrawal_charges=float(r['withdrawal_charges']),
            pct_payment=float(r['pct_payment']),
            child_grant=float(r['child_grant']),
            disability_grant=float(r['disability_grant']),
            pwp_payment=float(r['pwp_payment']),
            ei_payment=float(r["ei_payment"]),
            has_child=r['has_child'],
            primary_student=r['primary_student'],
            secondary_student=r['secondary_student'],
            component_total=float(r['component_total']),
            total_paid=float(r['total_paid']),
            items=r['items'],
        )
        return EpaymentSummaryByFspGQLType(
            rows=[to_row(r) for r in result['rows']],
            totals=to_row(result['totals']),
        )

    def resolve_payment_account_status_counts(self, info, **kwargs):
        Query._check_any_permission(info.context.user, [
            TasafPaymentConfig.gql_payment_account_search_perms,
            TasafPaymentConfig.gql_pre_audit_search_perms,
        ])
        return _account_status_counts()

    def resolve_payment_dashboard_money(self, info, payment_cycle_id=None, **kwargs):
        from tasaf_payment.dashboard_money import money
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_dashboard_perms)
        return money(info.context.user, payment_cycle_id)

    def resolve_payment_dashboard_summary(self, info, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_dashboard_perms)
        accounts = _account_status_counts()

        # Paylist counts by status.
        pl_rows = (
            Paylist.objects.filter(is_deleted=False)
            .values("status").annotate(c=Count("id"))
        )
        pl_count_map = {row["status"]: row["c"] for row in pl_rows}

        # Beneficiary counts + summed amounts, grouped by the owning paylist's status.
        item_rows = (
            PaylistItem.objects.filter(is_deleted=False, paylist__is_deleted=False)
            .values("paylist__status").annotate(b=Count("id"), amt=Sum("amount"))
        )
        item_map = {row["paylist__status"]: (row["b"], row["amt"] or 0) for row in item_rows}

        paylists = []
        for st in PaylistStatus:
            beneficiaries, amount = item_map.get(st.value, (0, 0))
            paylists.append(DashboardPaylistStatGQLType(
                status=st.value,
                count=pl_count_map.get(st.value, 0),
                beneficiaries=beneficiaries,
                amount=float(amount),
            ))

        # Headline totals.
        in_process = (
            PaylistItem.objects.filter(
                is_deleted=False, paylist__is_deleted=False, paylist__status__in=PAYLIST_IN_FLIGHT_STATUSES,
            ).aggregate(s=Sum("amount"))["s"] or 0
        )
        paid = (
            PaylistItem.objects.filter(is_deleted=False, status=PaylistItemStatus.PROCESSED)
            .aggregate(s=Sum("amount"))["s"] or 0
        )

        return PaymentDashboardSummaryGQLType(
            accounts=accounts,
            paylists=paylists,
            total_accounts=sum(a.count for a in accounts),
            total_paylists=sum(pl_count_map.values()),
            in_process_amount=float(in_process),
            paid_amount=float(paid),
        )

    def resolve_withdrawal_charge(self, info, **kwargs):
        Query._check_permissions(info.context.user,
                                 TasafPaymentConfig.gql_withdrawal_charge_search_perms)
        return WithdrawalCharge.objects.filter(is_deleted=False)

    def resolve_fsp_mapping(self, info, **kwargs):
        Query._check_permissions(info.context.user,
                                 TasafPaymentConfig.gql_withdrawal_charge_search_perms)
        return FspMapping.objects.filter(is_deleted=False)

    def resolve_fsp_providers(self, info, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_withdrawal_charge_search_perms)
        from tasaf_payment.muse.setup import provider_list
        return [FspProviderGQLType(**row) for row in provider_list()]

    def resolve_muse_settings(self, info, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_muse_settings_search_perms)
        from tasaf_payment.muse.setup import SETTINGS_FIELDS, get_settings, unapplied_sub_budget_class
        s = get_settings()
        if s is None:
            return None
        return MuseSettingsGQLType(date_updated=s.date_updated, environment=s.environment,
                                   unapplied_sub_budget_class=unapplied_sub_budget_class(s.sub_budget_class),
                                   **{f: getattr(s, f) for f in SETTINGS_FIELDS})

    def resolve_muse_change_requests(self, info, status=None, kinds=None, limit=None, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_muse_settings_search_perms)
        from tasaf_payment.muse.setup import change_rows
        user = info.context.user
        rows = change_rows(status=status, kinds=kinds, limit=min(limit or 50, 500))
        me = getattr(user, 'username', None)
        can_propose = user.has_perms(TasafPaymentConfig.gql_muse_settings_propose_perms)
        for r in rows:
            r['can_cancel'] = r['status'] == 'PENDING' and can_propose and r['requested_by'] == me
        return rows

    def resolve_muse_readiness(self, info, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_muse_settings_search_perms)
        from tasaf_payment.muse.setup import readiness
        return MuseReadinessGQLType(**readiness())

    def resolve_gepg_settings(self, info, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_muse_settings_search_perms)
        from tasaf_payment.gepg.setup import ALL_FIELDS, get_settings
        s = get_settings()
        if s is None:
            return None
        return GepgSettingsGQLType(date_updated=s.date_updated, environment=s.environment,
                                   **{f: getattr(s, f) for f in ALL_FIELDS})

    def resolve_verification_route(self, info, **kwargs):
        # Which provider checks account names (GEPG or TIPS), for the Verification page's wording.
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_payment_account_search_perms)
        from tasaf_payment.tips.setup import route
        return route()

    def resolve_tips_settings(self, info, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_muse_settings_search_perms)
        from tasaf_payment.tips.setup import ALL_FIELDS, get_settings
        s = get_settings()
        if s is None:
            return None
        return {'date_updated': s.date_updated.isoformat() if s.date_updated else None,
                'environment': s.environment, **{f: getattr(s, f) for f in ALL_FIELDS}}

    def resolve_tips_readiness(self, info, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_muse_settings_search_perms)
        from tasaf_payment.muse.setup import provider_list
        from tasaf_payment.tips.setup import readiness
        listed = provider_list()
        providers = [{'fsp_code': p['fsp_code'], 'accounts': p['accounts'], 'bank_name': p.get('bank_name') or '',
                      'fsp_type': p.get('fsp_type') or ''} for p in listed]
        return {**readiness(listed), 'providers': providers}

    def resolve_tips_lookup_requests(self, info, status=None, offset=0, limit=None, fsp=None, **kwargs):
        Query._check_any_permission(info.context.user, [
            TasafPaymentConfig.gql_muse_settings_search_perms, TasafPaymentConfig.gql_payment_account_search_perms])
        from tasaf_payment.tips.history import request_rows
        return request_rows(status=status, offset=offset, limit=limit or 50, fsp=fsp)

    def resolve_tips_lookup_items(self, info, msg_id, offset=0, limit=100, search='', **kwargs):
        Query._check_any_permission(info.context.user, [
            TasafPaymentConfig.gql_muse_settings_search_perms, TasafPaymentConfig.gql_payment_account_search_perms])
        from tasaf_payment.tips.history import item_rows
        return item_rows(info.context.user, msg_id, offset=offset, limit=limit, search=search)

    def resolve_gepg_readiness(self, info, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_muse_settings_search_perms)
        from tasaf_payment.gepg.setup import readiness
        return GepgReadinessGQLType(**readiness())

    def resolve_pre_audit_compliance(self, info, payment_cycle_id, location_id=None, status=None, search=None,
                                     offset=None, limit=None, refresh=False, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_pre_audit_search_perms)
        from tasaf_payment.compliance import compliance_page
        return compliance_page(payment_cycle_id, location_id=location_id, status=status, search=search,
                               offset=max(offset or 0, 0), limit=min(max(limit or 50, 1), 500),
                               refresh=bool(refresh))

    def resolve_pre_audit_compliance_export(self, info, payment_cycle_id, location_id=None, status=None,
                                            **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_pre_audit_search_perms)
        from tasaf_payment.compliance import export_compliance
        return export_compliance(info.context.user, payment_cycle_id, status=status or None,
                                 location_id=location_id)

    def resolve_pre_audit_findings(self, info, payment_cycle_id, status=None, kind=None, search=None, offset=None,
                                   limit=None, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_pre_audit_search_perms)
        from tasaf_payment.findings import findings_page
        return findings_page(payment_cycle_id, status=status or None, kind=kind or None, search=search or None,
                             offset=max(offset or 0, 0), limit=min(max(limit or 50, 1), 500))

    def resolve_pre_audit_finding(self, info, id, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_pre_audit_search_perms)
        from tasaf_payment.findings import finding_detail
        return finding_detail(id)

    def resolve_pre_audit_finding_keys(self, info, payment_cycle_id, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_pre_audit_search_perms)
        from tasaf_payment.findings import finding_keys
        return finding_keys(payment_cycle_id)

    def resolve_pre_audit_data_updates(self, info, payment_cycle_id, location_id=None, status=None, search=None,
                                       offset=None, limit=None, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_pre_audit_search_perms)
        from tasaf_payment.findings import data_updates
        return data_updates(payment_cycle_id, location_id=location_id, status=status or None, search=search or None,
                            offset=max(offset or 0, 0), limit=min(max(limit or 50, 1), 500))

    def resolve_pre_audit_duplicates(self, info, payment_cycle_id, location_id=None, kind=None, search=None,
                                     offset=None, limit=None, refresh=False, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_pre_audit_search_perms)
        from tasaf_payment.duplicates import duplicates_page
        return duplicates_page(payment_cycle_id, location_id=location_id, kind=kind, search=search,
                               offset=max(offset or 0, 0), limit=min(max(limit or 50, 1), 500),
                               refresh=bool(refresh))

    def resolve_cycle_closure(self, info, payment_cycle_id, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_cycle_closure_search_perms)
        from payment_cycle.models import PaymentCycle
        from tasaf_payment.closure import checklist, closure_of, history
        cycle = PaymentCycle.objects.filter(id=payment_cycle_id, is_deleted=False).first()
        if not cycle:
            return None
        closure = closure_of(cycle.id)
        return {
            'payment_cycle_id': str(cycle.id), 'code': cycle.code, 'end_date': str(cycle.end_date),
            'status': closure.status if closure else 'OPEN',
            'pending_action': closure.pending_action if closure else None,
            'closed_at': closure.closed_at.isoformat() if closure and closure.closed_at else None,
            'checklist': checklist(cycle), 'history': history(cycle.id),
        }

    def resolve_audit_report(self, info, kind, date_from=None, date_to=None, search=None, page=0, page_size=25,
                             export=False, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_audit_reports_perms)
        from tasaf_payment.audit_reports import AuditReportError, report_csv, report_page
        try:
            if export:
                return {'csv': report_csv(info.context.user, kind, date_from, date_to, search)}
            return report_page(info.context.user, kind, date_from, date_to, search, page, page_size)
        except AuditReportError as exc:
            raise ValueError(_(str(exc)))

    def resolve_payment_generation_summary(self, info, level='region', export=False, **filters):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_reports_perms)
        from tasaf_payment.area_reports import AreaReportError, generation_summary, generation_summary_csv
        try:
            if export:
                return {'csv': generation_summary_csv(info.context.user, level, **filters)}
            return generation_summary(info.context.user, level, **filters)
        except AreaReportError as exc:
            raise ValueError(_(str(exc)))

    def resolve_household_payments(self, info, group_id, page=0, page_size=10, export=False):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_reports_perms)
        from tasaf_payment.household_payments import household_payments, household_payments_csv
        if export:
            return {'csv': household_payments_csv(info.context.user, group_id)}
        return household_payments(info.context.user, group_id, page, page_size)

    def resolve_payment_reconciliation_by_area(self, info, level='region', export=False, **filters):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_reports_perms)
        from tasaf_payment.area_reports import AreaReportError, reconciliation_summary, reconciliation_summary_csv
        try:
            if export:
                return {'csv': reconciliation_summary_csv(info.context.user, level, **filters)}
            return reconciliation_summary(info.context.user, level, **filters)
        except AreaReportError as exc:
            raise ValueError(_(str(exc)))

    def resolve_payment_sent_returned(self, info, export=None, page=0, page_size=25, replies_page=0,
                                      replies_page_size=25, **filters):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_reports_perms)
        from tasaf_payment.sent_returned import report, report_csv
        if export:
            return {'csv': report_csv(info.context.user, 'replies' if export == 'replies' else 'paylists',
                                      **filters)}
        return report(info.context.user, page, page_size, replies_page, replies_page_size, **filters)

    def resolve_payment_list_report(self, info, export=False, **filters):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_reports_perms)
        from tasaf_payment.area_reports import payment_list, payment_list_csv
        if export:
            filters.pop('page', None)
            filters.pop('page_size', None)
            return {'csv': payment_list_csv(info.context.user, **filters)}
        return payment_list(info.context.user, **filters)

    def resolve_payment_slip_report_rows(self, info, **filters):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_reports_perms)
        from tasaf_payment.area_reports import AreaReportError, slip_rows
        try:
            return slip_rows(info.context.user, **filters)
        except AreaReportError as exc:
            raise ValueError(_(str(exc)))

    def resolve_paa_review_cycles(self, info, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_paa_review_search_perms)
        from payment_cycle.models import PaymentCycle
        from tasaf_payment.paa import review_required
        cycles = PaymentCycle.objects.filter(is_deleted=False).order_by('-start_date')[:24]
        return [{'id': str(c.id), 'code': c.code, 'start_date': c.start_date.isoformat(),
                 'end_date': c.end_date.isoformat()} for c in cycles if review_required(c)]

    def resolve_paa_reviews(self, info, payment_cycle_id, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_paa_review_search_perms)
        from payment_cycle.models import PaymentCycle
        from tasaf_payment.paa import review_required, review_rows
        cycle = PaymentCycle.objects.filter(id=payment_cycle_id, is_deleted=False).first()
        if cycle is None:
            raise ValueError(_("tasaf_payment.error.cycle_not_found"))
        required = review_required(cycle)
        return {'payment_cycle_id': str(cycle.id), 'code': cycle.code, 'end_date': cycle.end_date.isoformat(),
                'required': required, 'reviews': review_rows(info.context.user, cycle) if required else []}

    def resolve_cycle_closures(self, info, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_cycle_closure_search_perms)
        from payment_cycle.models import PaymentCycle
        cycles = (PaymentCycle.objects.filter(is_deleted=False).order_by('-start_date')
                  .values('id', 'code', 'start_date', 'end_date', 'tasaf_closure__status',
                          'tasaf_closure__pending_action', 'tasaf_closure__closed_at')[:100])
        return [{'id': str(c['id']), 'code': c['code'], 'start_date': str(c['start_date']),
                 'end_date': str(c['end_date']), 'status': c['tasaf_closure__status'] or 'OPEN',
                 'pending_action': c['tasaf_closure__pending_action'],
                 'closed_at': c['tasaf_closure__closed_at'].isoformat() if c['tasaf_closure__closed_at'] else None}
                for c in cycles]

    def resolve_pre_audit_household(self, info, payment_cycle_id, group_id=None, hhid=None, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_pre_audit_search_perms)
        from tasaf_payment.household import household_detail
        return household_detail(payment_cycle_id, group_id=group_id, hhid=hhid)

    def resolve_pre_audit_window_overview(self, info, payment_cycle_id, location_id=None, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_pre_audit_search_perms)
        from tasaf_payment.window import window_overview
        return window_overview(payment_cycle_id, location_id)

    def resolve_verification_outcome(self, info, client_mutation_id, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_run_verification_perms)
        from tasaf_payment.gepg import outcome
        return outcome.recall(client_mutation_id)

    def resolve_pre_audit_outcome(self, info, client_mutation_id, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_run_pre_audit_perms)
        from tasaf_payment.services import recall_pre_audit_outcome
        return recall_pre_audit_outcome(client_mutation_id)

    def resolve_gepg_verification_requests(self, info, status=None, offset=0, limit=None, fsp=None, **kwargs):
        Query._check_any_permission(info.context.user, [
            TasafPaymentConfig.gql_muse_settings_search_perms, TasafPaymentConfig.gql_payment_account_search_perms])
        from tasaf_payment.gepg.history import request_rows
        return request_rows(status=status, offset=offset, limit=limit or 50, fsp=fsp)

    def resolve_gepg_verification_items(self, info, acc_verif_id, offset=0, limit=100, search='', decision='',
                                        **kwargs):
        Query._check_any_permission(info.context.user, [
            TasafPaymentConfig.gql_muse_settings_search_perms, TasafPaymentConfig.gql_payment_account_search_perms])
        from tasaf_payment.gepg.history import item_rows
        return item_rows(info.context.user, acc_verif_id, offset=offset, limit=limit, search=search,
                         decision=decision)

    def resolve_gepg_verification_items_export(self, info, acc_verif_id, search='', decision='', **kwargs):
        Query._check_any_permission(info.context.user, [
            TasafPaymentConfig.gql_muse_settings_search_perms, TasafPaymentConfig.gql_payment_account_search_perms])
        from tasaf_payment.gepg.history import export_items
        return export_items(info.context.user, acc_verif_id, search=search, decision=decision)

    def resolve_fsp_band_set(self, info, fsp_code, **kwargs):
        Query._check_permissions(info.context.user,
                                 TasafPaymentConfig.gql_withdrawal_charge_search_perms)
        from tasaf_payment.charges import normalise_fsp
        return (WithdrawalCharge.objects
                .filter(is_deleted=False, fsp_code=normalise_fsp(fsp_code))
                .order_by('lower_amount'))

    def resolve_account_check_job(self, info, **kwargs):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_account_check_perms)
        from tasaf_payment.account_check import visible_jobs
        return gql_optimizer.query(visible_jobs(AccountCheckJob.objects.all(), info.context.user), info)

    def resolve_account_check_all_preview(self, info):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_account_check_perms)
        from tasaf_payment.account_check import channel, count_all_accounts, sees_every_account
        if not sees_every_account(info.context.user):
            return {'allowed': False}
        from tasaf_payment.account_check import CHANNELS, _blocked
        return {'allowed': True, 'count': count_all_accounts(), 'channel': channel(),
                'problems': {c: _blocked(c) or '' for c in CHANNELS}}

    def resolve_account_check_summary(self, info, uuid):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_account_check_perms)
        from tasaf_payment.account_check import summary, visible_jobs
        job = visible_jobs(AccountCheckJob.objects.filter(uuid=uuid), info.context.user).first()
        return summary(job) if job else None

    def resolve_account_check_export(self, info, uuid):
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_account_check_perms)
        from tasaf_payment.account_check import export, visible_jobs
        job = visible_jobs(AccountCheckJob.objects.filter(uuid=uuid), info.context.user).first()
        return export(info.context.user, job) if job else None

    def resolve_unapplied_withdrawals_pending(self, info, **kwargs):
        from tasaf_payment.muse.withdrawal import pending
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_return_feedback_search_perms)
        return pending().count()

    def resolve_unapplied_bulk_preview(self, info, action, note=None, item_uuids=None, **filters):
        from tasaf_payment.returned import UnappliedDecisionError, bulk_items, bulk_preview
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_unapplied_decide_perms)
        try:
            return bulk_preview(info.context.user, action, note,
                                bulk_items(item_uuids, user=info.context.user, **filters))
        except UnappliedDecisionError as exc:
            return {'error': str(exc)}

    def resolve_unapplied_bulk_outcome(self, info, client_mutation_id, **kwargs):
        from django.core.cache import cache
        from tasaf_payment.returned import BULK_OUTCOME_KEY
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_unapplied_decide_perms)
        outcome = cache.get(BULK_OUTCOME_KEY.format(client_mutation_id))
        if outcome and outcome.get('queued'):
            return cache.get(BULK_OUTCOME_KEY.format(outcome['batch'])) or outcome
        return outcome

    def resolve_unapplied_overdue(self, info, **kwargs):
        from tasaf_payment.returned import overdue_count
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_return_feedback_search_perms)
        return overdue_count()

    def resolve_unapplied_resend_preview(self, info, **kwargs):
        from tasaf_payment.unapplied import resend_preview
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_return_feedback_search_perms)
        return resend_preview(info.context.user)

    def resolve_unapplied_reconciliation(self, info, **kwargs):
        from tasaf_payment.returned import reconciliation
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_reports_perms)
        return reconciliation(**_report_filters(kwargs))

    def resolve_unapplied_reconciliation_export(self, info, **kwargs):
        from tasaf_payment.reports import export_reconciliation
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_reports_perms)
        return export_reconciliation(info.context.user, **_report_filters(kwargs))

    @staticmethod
    def _disbursement_items(info, disbursement_id):
        from tasaf_payment.disbursement import visible_items
        from tasaf_payment.models import Disbursement
        user = info.context.user
        Query._check_any_permission(user, [TasafPaymentConfig.gql_paylist_search_perms,
                                           TasafPaymentConfig.gql_sign_disbursement_perms,
                                           TasafPaymentConfig.gql_release_disbursement_perms])
        disbursement = Disbursement.objects.filter(id=disbursement_id, is_deleted=False).first()
        if not disbursement:
            return None, None
        return disbursement, visible_items(disbursement, user)

    def resolve_disbursement_report(self, info, disbursement_id, **kwargs):
        from tasaf_payment.disbursement import report
        disbursement, items = Query._disbursement_items(info, disbursement_id)
        return report(disbursement, items) if disbursement else None

    def resolve_disbursement_flagged_payees(self, info, disbursement_id, **kwargs):
        from tasaf_payment.disbursement import flagged_payees
        from tasaf_payment.models import Disbursement
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_generate_paylist_perms)
        disbursement = Disbursement.objects.filter(id=disbursement_id, is_deleted=False).first()
        return flagged_payees(disbursement) if disbursement else []

    def resolve_disbursement_export(self, info, disbursement_id, **kwargs):
        from tasaf_payment.reports import export_paylist_items
        disbursement, items = Query._disbursement_items(info, disbursement_id)
        return export_paylist_items(info.context.user, items) if disbursement else None

    def resolve_payrolls_to_generate(self, info, **kwargs):
        from tasaf_payment.services import PaylistService

        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_generate_paylist_perms)
        return PaylistService(info.context.user).payrolls_to_generate()

    def resolve_paylist_generation_preview(self, info, batch_type, payroll_id=None, payment_cycle_id=None,
                                           destination=None, fsp_code=None, **kwargs):
        from tasaf_payment.services import PaylistService
        from tasaf_payment.window_signoff import window_payrolls

        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_generate_paylist_perms)
        payrolls = window_payrolls(payment_cycle_id) if payment_cycle_id else payroll_id
        return PaylistService(info.context.user).preview_generation(payrolls, batch_type, destination, fsp_code or None)

    def resolve_windows_to_sign(self, info, counts=True, **kwargs):
        from tasaf_payment.window_signoff import windows_to_sign
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_generate_paylist_perms)
        return windows_to_sign(info.context.user, counts)

    def resolve_window_signoff_summary(self, info, payment_cycle_id, **kwargs):
        from tasaf_payment.window_signoff import summary
        Query._check_any_permission(info.context.user, [
            TasafPaymentConfig.gql_generate_paylist_perms, TasafPaymentConfig.gql_release_disbursement_perms,
            TasafPaymentConfig.gql_sign_disbursement_perms, TasafPaymentConfig.gql_reports_perms])
        return summary(payment_cycle_id)

    def resolve_disbursements_awaiting_release(self, info, **kwargs):
        from tasaf_payment.window_signoff import awaiting_release
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_release_disbursement_perms)
        return awaiting_release()

    def resolve_disbursement_returns(self, info, disbursement_id, **kwargs):
        from tasaf_payment.disbursement import returns
        disbursement, items = Query._disbursement_items(info, disbursement_id)
        return returns(disbursement) if disbursement and items.exists() else None

    def resolve_disbursement_hold_options(self, info, disbursement_id, **kwargs):
        from tasaf_payment.models import Disbursement
        from tasaf_payment.window_signoff import WindowSignoffService
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_sign_disbursement_perms)
        disbursement = Disbursement.objects.filter(id=disbursement_id, is_deleted=False).first()
        return WindowSignoffService(info.context.user).hold_options(disbursement) if disbursement else None

    def resolve_paylist_muse_preview(self, info, paylist_uuid, sample_rows=20, **kwargs):
        from tasaf_payment.muse.message import preview

        # The raw message is for integration staff, not the E-Payment Officer.
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_muse_settings_search_perms)
        paylist = Paylist.objects.filter(id=paylist_uuid, is_deleted=False).first()
        if paylist is None:
            raise ValueError(_("tasaf_payment.error.paylist_not_found"))
        if paylist.destination != PaymentDestination.MUSE:
            raise ValueError(_("tasaf_payment.error.muse_preview_not_muse"))
        return preview(paylist, sample_rows=max(0, min(int(sample_rows or 0), 200)))

    def resolve_verification_batch_preview(self, info, sample_rows=20, **kwargs):
        from tasaf_payment.services import verification_dispatcher
        from tasaf_payment.tasks import build_account_queryset

        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_run_verification_perms)
        # The raw message is for integration staff only.
        Query._check_permissions(info.context.user, TasafPaymentConfig.gql_muse_settings_search_perms)
        before_first_payment = bool(kwargs.pop('before_first_payment', False))
        filters = {k: v for k, v in kwargs.items() if v not in (None, '')}
        if not filters:
            raise ValueError(_("tasaf_payment.validation.batch_verification_requires_filter"))
        filters['before_first_payment'] = before_first_payment
        ids = list(build_account_queryset(filters, info.context.user).values_list('id', flat=True))
        return verification_dispatcher(info.context.user).preview(
            ids, sample_rows=max(0, min(int(sample_rows or 0), 200)), before_first_payment=before_first_payment)

    @staticmethod
    def _check_permissions(user, perms):
        if type(user) is AnonymousUser or not user.id or not user.has_perms(perms):
            raise PermissionError(_("Unauthorized"))

    @staticmethod
    def _check_any_permission(user, perm_sets):
        """Authorise when the user holds ANY of the given permission sets.

        `has_perms` is all-or-nothing, so a plain union would demand every right at once.
        """
        if type(user) is not AnonymousUser and user.id:
            for perms in perm_sets:
                if perms and user.has_perms(perms):
                    return
        raise PermissionError(_("Unauthorized"))


mask_json_fields(Query)
mask_number_fields(PaymentAccountGQLType)


class Mutation(graphene.ObjectType):
    # Withdrawal charges (tariff table)
    save_withdrawal_charge = SaveWithdrawalChargeMutation.Field()
    delete_withdrawal_charge = DeleteWithdrawalChargeMutation.Field()
    import_withdrawal_charges = ImportWithdrawalChargesMutation.Field()
    save_fsp_mapping = SaveFspMappingMutation.Field()
    save_fsp_profile = SaveFspProfileMutation.Field()
    delete_fsp = DeleteFspMutation.Field()
    save_muse_settings = SaveMuseSettingsMutation.Field()
    approve_muse_change = ApproveMuseChangeMutation.Field()
    reject_muse_change = RejectMuseChangeMutation.Field()
    cancel_muse_change = CancelMuseChangeMutation.Field()
    decide_unapplied_payment = DecideUnappliedPaymentMutation.Field()
    decide_unapplied_payments = DecideUnappliedPaymentsMutation.Field()
    create_unapplied_resends = CreateUnappliedResendsMutation.Field()
    send_account_check = SendAccountCheckMutation.Field()
    resend_account_check = ResendAccountCheckMutation.Field()
    check_all_accounts = CheckAllAccountsMutation.Field()
    send_unapplied_withdrawals = SendUnappliedWithdrawalsMutation.Field()
    save_gepg_settings = SaveGepgSettingsMutation.Field()
    resend_gepg_verification = ResendGepgVerificationMutation.Field()
    release_gepg_verification = ReleaseGepgVerificationMutation.Field()
    save_tips_settings = SaveTipsSettingsMutation.Field()
    resend_tips_lookup = ResendTipsLookupMutation.Field()
    release_tips_lookup = ReleaseTipsLookupMutation.Field()
    delete_fsp_mapping = DeleteFspMappingMutation.Field()
    seed_fsp_mappings = SeedFspMappingsMutation.Field()
    save_fsp_charges = SaveFspChargesMutation.Field()

    # CRUD
    create_payment_account = CreatePaymentAccountMutation.Field()
    update_payment_account = UpdatePaymentAccountMutation.Field()
    delete_payment_account = DeletePaymentAccountMutation.Field()
    # Verification
    run_verification         = RunVerificationMutation.Field()
    approve_payment_accounts = ApprovePaymentAccountsMutation.Field()
    run_batch_verification   = RunBatchVerificationMutation.Field()
    # Pre-audit
    run_pre_audit       = RunPreAuditMutation.Field()
    run_batch_pre_audit = RunBatchPreAuditMutation.Field()
    # Paylist
    generate_paylist = GeneratePaylistMutation.Field()
    approve_paylist  = ApprovePaylistMutation.Field()
    resubmit_disbursement = ResubmitDisbursementMutation.Field()
    cancel_disbursement = CancelDisbursementMutation.Field()
    remove_disbursement_payees = RemoveDisbursementPayeesMutation.Field()
    submit_window_for_signoff = SubmitWindowForSignoffMutation.Field()
    hold_disbursement_payees = HoldDisbursementPayeesMutation.Field()
    release_disbursement = ReleaseDisbursementMutation.Field()
    request_cycle_closure = RequestCycleClosureMutation.Field()
    request_cycle_reopen = RequestCycleReopenMutation.Field()
    confirm_paa_review = ConfirmPaaReviewMutation.Field()
    override_paa_review = OverridePaaReviewMutation.Field()
    submit_paylist   = SubmitPaylistMutation.Field()
    move_rejected_to_case_management = MoveRejectedToCaseManagementMutation.Field()
