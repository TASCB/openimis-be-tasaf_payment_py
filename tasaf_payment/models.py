import uuid

from django.db import models
from django.db.models import Q
from django.utils.translation import gettext as _

from core.models import HistoryModel, HistoryBusinessModel, UUIDModel, ObjectMutation, MutationLog


# ─── Choices ───

class VerificationStatus(models.IntegerChoices):
    PENDING  = 0, _("PENDING")
    VERIFIED = 1, _("VERIFIED")
    FAILED   = 2, _("FAILED")
    MANUAL   = 3, _("MANUAL")
    PENDING_MUSE = 4, _("PENDING_MUSE")   # sent to GePG, awaiting result


class PreAuditStatus(models.TextChoices):
    PENDING = 'PENDING', _("PENDING")
    PASSED  = 'PASSED',  _("PASSED")
    FAILED  = 'FAILED',  _("FAILED")


class ActiveCheckStatus(models.TextChoices):
    PENDING  = 'PENDING',  _("PENDING")
    ACTIVE   = 'ACTIVE',   _("ACTIVE")
    INACTIVE = 'INACTIVE', _("INACTIVE")


class BatchType(models.TextChoices):
    BANK   = 'BANK',   _("BANK")
    MNO    = 'MNO',    _("MNO")


class PaymentDestination(models.TextChoices):
    """Both ride the shared GovESB transport, differing only by topic."""
    MUSE = 'MUSE', _("MUSE")
    GEPG = 'GEPG', _("GePG")


class PaylistStatus(models.TextChoices):
    PENDING_APPROVAL = 'PENDING_APPROVAL', _("PENDING_APPROVAL")
    APPROVED         = 'APPROVED',         _("APPROVED")
    SUBMITTED        = 'SUBMITTED',        _("SUBMITTED")
    RECEIVED         = 'RECEIVED',         _("RECEIVED")
    ACCEPTED         = 'ACCEPTED',         _("ACCEPTED")
    SENT_TO_BANK     = 'SENT_TO_BANK',     _("SENT_TO_BANK")
    ACCEPTED_BY_BANK = 'ACCEPTED_BY_BANK', _("ACCEPTED_BY_BANK")
    PROCESSED_BY_BANK = 'PROCESSED_BY_BANK', _("PROCESSED_BY_BANK")
    REJECTED         = 'REJECTED',         _("REJECTED")
    CLOSED           = 'CLOSED',           _("CLOSED")
    # Payment approval rejected or cancelled: final; its benefits may be generated again.
    REJECTED_AT_APPROVAL = 'REJECTED_AT_APPROVAL', _("REJECTED_AT_APPROVAL")


# Sent and not yet finished: MUSE may still report on these, in this order.
PAYLIST_IN_FLIGHT_STATUSES = (
    PaylistStatus.SUBMITTED,
    PaylistStatus.RECEIVED,
    PaylistStatus.ACCEPTED,
    PaylistStatus.SENT_TO_BANK,
    PaylistStatus.ACCEPTED_BY_BANK,
    PaylistStatus.PROCESSED_BY_BANK,
)


class MusePaymentType(models.TextChoices):
    PAYMENT = 'PAYMENT', _("PAYMENT")
    UNAPPLIED = 'UNAPPLIED', _("UNAPPLIED")


class PaylistItemStatus(models.TextChoices):
    PENDING    = 'PENDING',    _("PENDING")
    PROCESSED  = 'PROCESSED',  _("PROCESSED")
    UNAPPLIED  = 'UNAPPLIED',  _("UNAPPLIED")
    WITHDRAWN  = 'WITHDRAWN',  _("WITHDRAWN")


PAYLIST_ITEM_TERMINAL_STATUSES = (
    PaylistItemStatus.PROCESSED,
    PaylistItemStatus.UNAPPLIED,
    PaylistItemStatus.WITHDRAWN,
)

PAYLIST_ITEM_RETURNED_STATUSES = (
    PaylistItemStatus.WITHDRAWN,
    PaylistItemStatus.UNAPPLIED,
)


UNAPPLIED_ACTION_KEY = 'unapplied_action'


class UnappliedAction(models.TextChoices):
    REPAY = 'REPAY', _("REPAY")
    CASE = 'CASE', _("CASE")
    WITHDRAW = 'WITHDRAW', _("WITHDRAW")


def returned_unapplied(prefix=''):
    return Q(**{f'{prefix}status': PaylistItemStatus.UNAPPLIED})


def awaiting_action(prefix=''):
    return returned_unapplied(prefix) & ~Q(**{f'{prefix}json_ext__has_key': UNAPPLIED_ACTION_KEY})


def returned_for_repayment(prefix=''):
    return (Q(**{f'{prefix}status': PaylistItemStatus.WITHDRAWN})
            | returned_unapplied(prefix) & Q(**{f'{prefix}json_ext__has_key': UNAPPLIED_ACTION_KEY}))


def held_for_payment(prefix=''):
    return returned_for_repayment(prefix) | awaiting_action(prefix)


class MuseVerificationResult(models.TextChoices):
    PASSED = 'PASSED', _("PASSED")
    FAILED = 'FAILED', _("FAILED")
    MANUAL = 'MANUAL', _("MANUAL")


class MuseVerificationType(models.TextChoices):
    MOBILE_VALIDATION = 'MOBILE_VALIDATION', _("MOBILE_VALIDATION")
    FSP_ACCOUNT       = 'FSP_ACCOUNT',       _("FSP_ACCOUNT")
    ACTIVE_CHECK      = 'ACTIVE_CHECK',       _("ACTIVE_CHECK")


class ReturnFeedbackType(models.TextChoices):
    UNAPPLIED = 'UNAPPLIED', _("UNAPPLIED")
    REJECTED_IN_BATCH = 'REJECTED_IN_BATCH', _("REJECTED_IN_BATCH")


# ─── PaymentAccount ───

class PaymentAccount(HistoryBusinessModel):
    """Bank or mobile account of a household beneficiary; one primary per household."""
    group_beneficiary = models.ForeignKey(
        'social_protection.GroupBeneficiary',
        on_delete=models.DO_NOTHING,
        null=True,
        blank=True,
        related_name='payment_accounts',
    )
    # Household of group_beneficiary, filled on save.
    group = models.ForeignKey(
        'individual.Group',
        on_delete=models.DO_NOTHING,
        null=True,
        blank=True,
        related_name='payment_accounts',
    )
    account_number = models.CharField(max_length=50)
    account_name = models.CharField(max_length=255, blank=True, null=True)
    fsp_type = models.CharField(max_length=20)    # BANK or MOBILE
    fsp_name = models.CharField(max_length=100)
    verification_status = models.IntegerField(
        choices=VerificationStatus.choices,
        default=VerificationStatus.PENDING,
    )
    # MUSE returns pass/fail + reason — no internal numeric score
    muse_verification_reference = models.CharField(max_length=100, null=True, blank=True)
    pre_audit_status = models.CharField(
        max_length=20,
        choices=PreAuditStatus.choices,
        default=PreAuditStatus.PENDING,
    )
    active_check_status = models.CharField(
        max_length=20,
        choices=ActiveCheckStatus.choices,
        default=ActiveCheckStatus.PENDING,
    )
    # Default False: core's pre_save resets a falsy value to the default.
    is_primary = models.BooleanField(default=False)
    contact_phone = models.CharField(max_length=20, null=True, blank=True)
    json_ext = models.JSONField(db_column='Json_ext', blank=True, default=dict)

    class Meta:
        managed = True
        db_table = 'tasaf_PaymentAccount'
        indexes = [
            models.Index(fields=['account_number'], name='tasaf_pa_accno_idx'),
            models.Index(fields=['verification_status'], name='tasaf_pa_vstatus_idx'),
            models.Index(fields=['fsp_type', 'fsp_name'], name='tasaf_pa_fsp_idx'),
            models.Index(fields=['pre_audit_status'], name='tasaf_pa_preaudit_idx'),
            # Payroll-creation guard EXISTS subquery (group_beneficiary + verified primary).
            models.Index(
                fields=['group_beneficiary', 'verification_status', 'is_primary', 'is_deleted'],
                name='tasaf_pa_guard_idx',
            ),
        ]
        constraints = [
            models.UniqueConstraint(fields=['group'], condition=models.Q(is_primary=True, is_deleted=False),
                                    name='tasaf_pa_one_primary_per_household'),
        ]

    def save(self, *args, **kwargs):
        self.group_id = self.household_id()
        if self.fsp_type == 'MOBILE':
            from tasaf_payment.msisdn import normalise
            self.account_number = normalise(self.account_number)
        return super().save(*args, **kwargs)

    def household_id(self):
        if not self.group_beneficiary_id:
            return None
        if type(self).group_beneficiary.is_cached(self) and self.group_beneficiary.id == self.group_beneficiary_id:
            return self.group_beneficiary.group_id
        from social_protection.models import GroupBeneficiary
        return GroupBeneficiary.objects.filter(id=self.group_beneficiary_id).values_list('group_id', flat=True).first()

    def __str__(self):
        return f"{self.account_number} ({self.fsp_name}) [{self.get_verification_status_display()}]"

    @classmethod
    def get_queryset(cls, queryset, user):
        if queryset is None:
            queryset = cls.objects.all()
        if user.is_imis_admin:
            return queryset
        if user.is_anonymous:
            return queryset.filter(id=-1)
        return queryset


# ─── MuseVerificationRecord ───

class MuseVerificationRecord(HistoryModel):
    """Immutable result record of one verification event, from whichever gateway answered."""
    payment_account = models.ForeignKey(
        PaymentAccount,
        on_delete=models.DO_NOTHING,
        related_name='muse_verification_records',
    )
    muse_reference = models.CharField(max_length=100, null=True, blank=True)
    verification_type = models.CharField(
        max_length=30,
        choices=MuseVerificationType.choices,
        default=MuseVerificationType.FSP_ACCOUNT,
    )
    result = models.CharField(
        max_length=10,
        choices=MuseVerificationResult.choices,
    )
    failure_reason = models.TextField(null=True, blank=True)
    raw_response = models.JSONField(default=dict, blank=True)
    received_at = models.DateTimeField(auto_now_add=True)
    expected_name = models.CharField(max_length=255, null=True, blank=True)
    returned_name = models.CharField(max_length=255, null=True, blank=True)
    match_score = models.IntegerField(null=True, blank=True)
    match_details = models.JSONField(null=True, blank=True)

    class Meta:
        managed = True
        db_table = 'tasaf_MuseVerificationRecord'
        indexes = [
            models.Index(fields=['payment_account', 'received_at'],
                         name='tasaf_muse_vr_account_idx'),
        ]

    def __str__(self):
        return f"MuseVerificationRecord [{self.verification_type}] {self.result} ref={self.muse_reference}"


class VerificationRecord(HistoryModel):
    """
    NIDA-based verification record. No longer depended on it is left for future use
    """
    payment_account = models.ForeignKey(
        PaymentAccount,
        on_delete=models.DO_NOTHING,
        related_name='verification_records',
    )
    nida_name = models.CharField(max_length=255, blank=True, null=True)
    fsp_name_returned = models.CharField(max_length=255, blank=True, null=True)
    match_score = models.IntegerField(null=True, blank=True)
    routing_decision = models.CharField(max_length=20, null=True, blank=True)
    run_reference = models.CharField(max_length=50, null=True, blank=True)

    class Meta:
        managed = True
        db_table = 'tasaf_VerificationRecord'

    def __str__(self):
        return f"VerificationRecord (legacy) {self.run_reference} score={self.match_score}"


# ─── Paylist ───

class DisbursementStatus(models.TextChoices):
    PENDING_APPROVAL = 'PENDING_APPROVAL', _("PENDING_APPROVAL")
    RETURNED = 'RETURNED', _("RETURNED")
    APPROVED = 'APPROVED', _("APPROVED")
    # Re-checked by the Disbursement Manager; its paylists can be submitted.
    RELEASED = 'RELEASED', _("RELEASED")
    CANCELLED = 'CANCELLED', _("CANCELLED")


class Disbursement(HistoryModel):
    code = models.CharField(max_length=32, unique=True)
    payroll = models.ForeignKey('payroll.Payroll', on_delete=models.DO_NOTHING, null=True, blank=True,
                                related_name='disbursements')
    payment_cycle = models.ForeignKey('payment_cycle.PaymentCycle', on_delete=models.DO_NOTHING, null=True,
                                      blank=True, related_name='disbursements')
    status = models.CharField(max_length=20, choices=DisbursementStatus.choices,
                              default=DisbursementStatus.PENDING_APPROVAL)
    submitted_at = models.DateTimeField(null=True, blank=True)
    approved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'tasaf_Disbursement'
        indexes = [models.Index(fields=['status'], name='tasaf_disb_status_idx')]

    def __str__(self):
        return f"Disbursement {self.code} {self.status}"


class CycleClosureStatus(models.TextChoices):
    OPEN = 'OPEN', _("OPEN")
    PENDING_APPROVAL = 'PENDING_APPROVAL', _("PENDING_APPROVAL")
    CLOSED = 'CLOSED', _("CLOSED")


class CycleClosureAction(models.TextChoices):
    CLOSE = 'CLOSE', _("CLOSE")
    REOPEN = 'REOPEN', _("REOPEN")


class PaymentCycleClosure(HistoryModel):
    """Closure state of one payment cycle; a closed cycle refuses user actions on its payments."""
    payment_cycle = models.OneToOneField('payment_cycle.PaymentCycle', on_delete=models.DO_NOTHING,
                                         related_name='tasaf_closure')
    status = models.CharField(max_length=20, choices=CycleClosureStatus.choices, default=CycleClosureStatus.OPEN)
    pending_action = models.CharField(max_length=10, choices=CycleClosureAction.choices, null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'tasaf_PaymentCycleClosure'

    def __str__(self):
        return f"Closure {self.payment_cycle_id} {self.status}"


class CycleClosureEventKind(models.TextChoices):
    CLOSE_REQUESTED = 'CLOSE_REQUESTED', _("CLOSE_REQUESTED")
    CLOSED = 'CLOSED', _("CLOSED")
    REOPEN_REQUESTED = 'REOPEN_REQUESTED', _("REOPEN_REQUESTED")
    REOPENED = 'REOPENED', _("REOPENED")
    RETURNED = 'RETURNED', _("RETURNED")
    POST_CLOSURE = 'POST_CLOSURE', _("POST_CLOSURE")


class CycleClosureEvent(models.Model):
    closure = models.ForeignKey(PaymentCycleClosure, on_delete=models.CASCADE, related_name='events')
    kind = models.CharField(max_length=20, choices=CycleClosureEventKind.choices)
    at = models.DateTimeField(auto_now_add=True)
    username = models.CharField(max_length=255, blank=True, default='')
    note = models.TextField(blank=True, default='')
    detail = models.JSONField(default=dict, blank=True)

    class Meta:
        db_table = 'tasaf_CycleClosureEvent'
        indexes = [models.Index(fields=['closure', 'at'], name='tasaf_closure_event_idx')]


class PaaReviewStatus(models.TextChoices):
    PENDING = 'PENDING', _("PENDING")
    CONFIRMED = 'CONFIRMED', _("CONFIRMED")
    CONFIRMED_WITH_EXCLUSIONS = 'CONFIRMED_WITH_EXCLUSIONS', _("CONFIRMED_WITH_EXCLUSIONS")
    OVERRIDDEN = 'OVERRIDDEN', _("OVERRIDDEN")


PAA_RELEASED = (PaaReviewStatus.CONFIRMED, PaaReviewStatus.CONFIRMED_WITH_EXCLUSIONS, PaaReviewStatus.OVERRIDDEN)


class PaaDistrictReview(HistoryModel):
    """A district's confirmation of its payees for one payment cycle (SRS FR-011)."""
    payment_cycle = models.ForeignKey('payment_cycle.PaymentCycle', on_delete=models.DO_NOTHING,
                                      related_name='paa_reviews')
    district = models.ForeignKey('location.Location', on_delete=models.DO_NOTHING, related_name='paa_reviews')
    status = models.CharField(max_length=30, choices=PaaReviewStatus.choices, default=PaaReviewStatus.PENDING)
    deadline = models.DateField()
    decided_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.CharField(max_length=255, blank=True, default='')
    note = models.TextField(blank=True, default='')

    class Meta:
        db_table = 'tasaf_PaaDistrictReview'
        constraints = [models.UniqueConstraint(fields=['payment_cycle', 'district'], name='tasaf_paa_review_unique')]


class PaaReviewExclusion(HistoryModel):
    review = models.ForeignKey(PaaDistrictReview, on_delete=models.DO_NOTHING, related_name='exclusions')
    group_beneficiary = models.ForeignKey('social_protection.GroupBeneficiary', on_delete=models.DO_NOTHING,
                                          related_name='paa_exclusions')
    reason = models.TextField()

    class Meta:
        db_table = 'tasaf_PaaReviewExclusion'


class PreAuditFindingStatus(models.TextChoices):
    WITH_PCT = 'WITH_PCT', _("WITH_PCT")
    CORRECTED = 'CORRECTED', _("CORRECTED")
    SENT_BACK = 'SENT_BACK', _("SENT_BACK")
    ACCEPTED = 'ACCEPTED', _("ACCEPTED")
    EXCLUDED = 'EXCLUDED', _("EXCLUDED")


PRE_AUDIT_OPEN = (PreAuditFindingStatus.WITH_PCT, PreAuditFindingStatus.CORRECTED, PreAuditFindingStatus.SENT_BACK)
PRE_AUDIT_HELD = PRE_AUDIT_OPEN + (PreAuditFindingStatus.EXCLUDED,)


class PreAuditFinding(HistoryModel):
    payment_cycle = models.ForeignKey('payment_cycle.PaymentCycle', on_delete=models.DO_NOTHING,
                                      related_name='pre_audit_findings')
    kind = models.CharField(max_length=40)
    key = models.CharField(max_length=255)
    detail = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=20, choices=PreAuditFindingStatus.choices,
                              default=PreAuditFindingStatus.WITH_PCT)

    class Meta:
        db_table = 'tasaf_PreAuditFinding'
        indexes = [models.Index(fields=['payment_cycle', 'status'], name='tasaf_paf_cycle_status_idx')]
        constraints = [models.UniqueConstraint(
            fields=['payment_cycle', 'kind', 'key'], name='tasaf_paf_one_open_finding',
            condition=models.Q(is_deleted=False, status__in=[str(s) for s in PRE_AUDIT_OPEN]))]


class PreAuditFindingHousehold(HistoryModel):
    finding = models.ForeignKey(PreAuditFinding, on_delete=models.DO_NOTHING, related_name='households')
    group = models.ForeignKey('individual.Group', on_delete=models.DO_NOTHING, related_name='pre_audit_findings')
    hhid = models.CharField(max_length=255, blank=True, default='')

    class Meta:
        db_table = 'tasaf_PreAuditFindingHousehold'


class PreAuditFindingMessage(HistoryModel):
    finding = models.ForeignKey(PreAuditFinding, on_delete=models.DO_NOTHING, related_name='messages')
    action = models.CharField(max_length=20)
    note = models.TextField(blank=True, default='')

    class Meta:
        db_table = 'tasaf_PreAuditFindingMessage'


class PreAuditAttachment(HistoryModel):
    message = models.ForeignKey(PreAuditFindingMessage, on_delete=models.DO_NOTHING, related_name='attachments')
    file = models.FileField(upload_to='tasaf_payment/pre_audit/%Y/%m/')
    file_name = models.CharField(max_length=255)
    file_type = models.CharField(max_length=100, blank=True, default='')
    size = models.IntegerField(default=0)

    class Meta:
        db_table = 'tasaf_PreAuditAttachment'


class Paylist(HistoryBusinessModel):
    """Dispatch batch sent to MUSE; one payroll may give several (BANK and MNO, split by size)."""
    payroll = models.ForeignKey(
        'payroll.Payroll',
        on_delete=models.DO_NOTHING,
        null=True,
        blank=True,
        related_name='paylists',
    )
    payment_cycle = models.ForeignKey(
        'payment_cycle.PaymentCycle',
        on_delete=models.DO_NOTHING,
        null=True,
        blank=True,
        related_name='paylists',
    )
    batch_type = models.CharField(
        max_length=10,
        choices=BatchType.choices,
    )
    destination = models.CharField(
        max_length=10,
        choices=PaymentDestination.choices,
        default=PaymentDestination.MUSE,
    )
    status = models.CharField(
        max_length=20,
        choices=PaylistStatus.choices,
        default=PaylistStatus.PENDING_APPROVAL,
    )
    generated_at = models.DateTimeField(null=True, blank=True)
    approved_at = models.DateTimeField(null=True, blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    # Set when every item is terminal.
    closed_at = models.DateTimeField(null=True, blank=True)
    muse_batch_reference = models.CharField(max_length=100, null=True, blank=True)
    # MUSE msgId, fixed at the first send so every resend carries the same id.
    muse_msg_id = models.CharField(max_length=32, null=True, blank=True, db_index=True)
    # MUSE's last batch-level reply, in MUSE's own words.
    muse_status_desc = models.TextField(null=True, blank=True)
    muse_status_at = models.DateTimeField(null=True, blank=True)
    payment_type = models.CharField(max_length=10, choices=MusePaymentType.choices,
                                    default=MusePaymentType.PAYMENT)
    batch_group = models.UUIDField(null=True, blank=True, db_index=True)
    disbursement = models.ForeignKey(Disbursement, on_delete=models.DO_NOTHING, null=True, blank=True,
                                     related_name='paylists')
    batch_sequence = models.IntegerField(null=True, blank=True)
    batch_total = models.IntegerField(null=True, blank=True)
    json_ext = models.JSONField(db_column='Json_ext', blank=True, default=dict)

    class Meta:
        managed = True
        db_table = 'tasaf_Paylist'
        indexes = [
            models.Index(fields=['status'], name='tasaf_paylist_status_idx'),
            models.Index(fields=['batch_type'], name='tasaf_paylist_btype_idx'),
            models.Index(fields=['destination'], name='tasaf_paylist_dest_idx'),
        ]

    def __str__(self):
        return f"Paylist [{self.destination}/{self.batch_type}] {self.status}"


class PaylistItem(HistoryModel):
    """One benefit line item within a Paylist."""
    paylist = models.ForeignKey(
        Paylist,
        on_delete=models.DO_NOTHING,
        related_name='items',
    )
    payment_account = models.ForeignKey(
        PaymentAccount,
        on_delete=models.DO_NOTHING,
        related_name='paylist_items',
    )
    benefit_consumption = models.ForeignKey(
        'payroll.BenefitConsumption',
        on_delete=models.DO_NOTHING,
        null=True,
        blank=True,
        related_name='paylist_items',
    )
    # amount is the GROSS: what MUSE is asked to move (net + charge).
    amount = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    net_amount = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    # Resolved at generation and stored, so the line stays auditable if the tariff changes.
    charge_amount = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    status = models.CharField(
        max_length=20,
        choices=PaylistItemStatus.choices,
        default=PaylistItemStatus.PENDING,
    )
    muse_reference = models.CharField(max_length=100, null=True, blank=True)
    return_reason = models.TextField(null=True, blank=True)
    # Set when the gateway confirms the money landed.
    settled_at = models.DateTimeField(null=True, blank=True)
    end_to_end_id = models.CharField(max_length=16, null=True, blank=True, db_index=True)
    org_end_to_end_id = models.CharField(max_length=16, null=True, blank=True)

    class Meta:
        managed = True
        db_table = 'tasaf_PaylistItem'
        indexes = [
            models.Index(fields=['paylist', 'status'], name='tasaf_pli_status_idx'),
        ]

    def __str__(self):
        return f"PaylistItem {self.status} amount={self.amount}"


# ─── ReturnFeedback ───

class ReturnFeedback(HistoryModel):
    """Return or unapplied notification received from MUSE via GovESB."""
    paylist_item = models.ForeignKey(
        PaylistItem,
        on_delete=models.DO_NOTHING,
        related_name='return_feedbacks',
    )
    feedback_type = models.CharField(
        max_length=20,
        choices=ReturnFeedbackType.choices,
    )
    reason_code = models.CharField(max_length=50, null=True, blank=True)
    reason_description = models.TextField(null=True, blank=True)
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        managed = True
        db_table = 'tasaf_ReturnFeedback'

    def __str__(self):
        return f"ReturnFeedback [{self.feedback_type}] {self.reason_code}"


# ─── PaymentAccountMutation ───

class PaymentAccountMutation(UUIDModel, ObjectMutation):
    """Links a PaymentAccount to a MutationLog for journaling."""
    payment_account = models.ForeignKey(
        PaymentAccount,
        models.DO_NOTHING,
        related_name='mutations',
    )
    mutation = models.ForeignKey(
        MutationLog,
        models.DO_NOTHING,
        related_name='tasaf_payment',
    )

    class Meta:
        managed = True
        db_table = 'tasaf_PaymentAccountMutation'


# ─── Withdrawal charges ───

class WithdrawalCharge(HistoryModel):
    """One FSP tariff band."""
    fsp_code = models.CharField(max_length=50, db_index=True)
    lower_amount = models.DecimalField(max_digits=18, decimal_places=2)
    upper_amount = models.DecimalField(max_digits=18, decimal_places=2)
    # 0 is a valid, deliberate value meaning "no charge" -- distinct from no band at all.
    withdrawal = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    effective_from = models.DateField(null=True, blank=True)
    effective_to = models.DateField(null=True, blank=True)

    class Meta:
        db_table = 'tasaf_WithdrawalCharge'
        indexes = [
            models.Index(fields=['fsp_code', 'lower_amount', 'upper_amount'],
                         name='idx_wcharge_lookup'),
        ]

    def __str__(self):
        return f"{self.fsp_code} {self.lower_amount}-{self.upper_amount} = {self.withdrawal}"


class FspMapping(HistoryModel):
    """Maps an account's FSP name (e.g. "Vodacom M-Pesa") to its FSP code (e.g. "MPESA"); edited on screen."""
    fsp_name = models.CharField(max_length=100)
    # Normalised (upper, alphanumeric only) so lookup is punctuation/case insensitive.
    fsp_name_key = models.CharField(max_length=100, db_index=True)
    fsp_code = models.CharField(max_length=50, db_index=True)

    class Meta:
        db_table = 'tasaf_FspMapping'

    def save(self, *args, **kwargs):
        from tasaf_payment.charges import normalise_fsp
        self.fsp_name_key = normalise_fsp(self.fsp_name)
        self.fsp_code = normalise_fsp(self.fsp_code)
        return super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.fsp_name} -> {self.fsp_code}"


class FspProfile(HistoryModel):
    """What MUSE needs to route a payment to one FSP: the bank name it expects, the channel and the BIC."""
    fsp_code = models.CharField(max_length=50, db_index=True)
    bank_name = models.CharField(max_length=100, blank=True, default='')
    fsp_type = models.CharField(max_length=20, blank=True, default='')
    bic = models.CharField(max_length=11, blank=True, default='')
    mobile_prefixes = models.JSONField(default=list, blank=True)

    class Meta:
        db_table = 'tasaf_FspProfile'

    def save(self, *args, **kwargs):
        from tasaf_payment.charges import normalise_fsp
        self.fsp_code = normalise_fsp(self.fsp_code)
        self.bic = (self.bic or '').strip().upper()
        return super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.fsp_code} {self.bic or '(no BIC)'}"


class MuseSettings(HistoryModel):
    """MUSE accounting data for the payment message. One live row; MUSE supplies the values
    and they are entered from the MUSE tab, applied only after a second person approves."""
    institution_code = models.CharField(max_length=50, blank=True, default='')
    payer_account = models.CharField(max_length=50, blank=True, default='')
    sub_budget_class = models.IntegerField(null=True, blank=True)
    payment_desc = models.CharField(max_length=255, blank=True, default='')
    is_stp = models.BooleanField(default=False)
    # Optional: [{"glaccount": "...", "glaccountDesc": "...", "grantName": "..."}]
    gl_accounts = models.JSONField(default=list, blank=True)

    # Server label (MUSE_ENVIRONMENT) when the values were approved; a mismatch means the row
    # came from another server's database.
    environment = models.CharField(max_length=20, blank=True, default='')

    class Meta:
        db_table = 'tasaf_MuseSettings'


class MuseChangeKind(models.TextChoices):
    SETTINGS    = 'SETTINGS',    _("SETTINGS")
    FSP_PROFILE = 'FSP_PROFILE', _("FSP_PROFILE")
    GEPG_SETTINGS = 'GEPG_SETTINGS', _("GEPG_SETTINGS")
    FSP_CHARGES = 'FSP_CHARGES', _("FSP_CHARGES")
    FSP_NAMES = 'FSP_NAMES', _("FSP_NAMES")
    TIPS_SETTINGS = 'TIPS_SETTINGS', _("TIPS_SETTINGS")


class MuseChangeStatus(models.TextChoices):
    PENDING   = 'PENDING',   _("PENDING")
    APPROVED  = 'APPROVED',  _("APPROVED")
    REJECTED  = 'REJECTED',  _("REJECTED")
    CANCELLED = 'CANCELLED', _("CANCELLED")


class MuseChangeRequest(HistoryModel):
    """A proposed change to MUSE settings or to one FSP's routing data. Nothing is applied until
    someone other than the requester approves it in the approval engine."""
    kind = models.CharField(max_length=20, choices=MuseChangeKind.choices)
    fsp_code = models.CharField(max_length=50, blank=True, default='')
    proposed = models.JSONField(default=dict)
    current = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=20, choices=MuseChangeStatus.choices,
                              default=MuseChangeStatus.PENDING)
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'tasaf_MuseChangeRequest'
        indexes = [models.Index(fields=['status', 'kind'], name='tasaf_musechg_status_idx')]


class GepgSettings(HistoryModel):
    sp_code = models.CharField(max_length=5, blank=True, default='')
    sp_sys_id = models.CharField(max_length=10, blank=True, default='')
    service_code = models.CharField(max_length=50, blank=True, default='')
    environment = models.CharField(max_length=20, blank=True, default='')

    class Meta:
        db_table = 'tasaf_GepgSettings'


class GepgRequestStatus(models.TextChoices):
    SENDING  = 'SENDING',  _("SENDING")
    SENT     = 'SENT',     _("SENT")
    ACCEPTED = 'ACCEPTED', _("ACCEPTED")
    REJECTED = 'REJECTED', _("REJECTED")
    REFUSED  = 'REFUSED',  _("REFUSED")
    FAILED   = 'FAILED',   _("FAILED")
    ANSWERED = 'ANSWERED', _("ANSWERED")
    EXPIRED  = 'EXPIRED',  _("EXPIRED")


class GepgItemStatus(models.TextChoices):
    PENDING  = 'PENDING',  _("PENDING")
    ANSWERED = 'ANSWERED', _("ANSWERED")
    RELEASED = 'RELEASED', _("RELEASED")
    EXPIRED  = 'EXPIRED',  _("EXPIRED")


class GepgVerificationRequest(models.Model):
    id = models.BigAutoField(primary_key=True)
    acc_verif_id = models.CharField(max_length=50, unique=True)
    fsp_code = models.CharField(max_length=50, blank=True, default='')
    bic = models.CharField(max_length=11, blank=True, default='')
    status = models.CharField(max_length=20, choices=GepgRequestStatus.choices,
                              default=GepgRequestStatus.SENDING, db_index=True)
    status_code = models.CharField(max_length=10, blank=True, default='')
    status_desc = models.TextField(blank=True, default='')
    item_count = models.IntegerField(default=0)
    attempts = models.PositiveSmallIntegerField(default=0)
    esb_request_id = models.CharField(max_length=100, blank=True, default='')
    requested_by = models.CharField(max_length=150, blank=True, default='')
    after_change = models.BooleanField(default=False)
    check_job = models.ForeignKey('AccountCheckJob', on_delete=models.CASCADE, null=True, blank=True,
                                  related_name='gepg_requests')
    request_body = models.JSONField(null=True, blank=True)
    ack_body = models.JSONField(null=True, blank=True)
    response_body = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    answered_at = models.DateTimeField(null=True, blank=True)
    reminded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'tasaf_GepgVerificationRequest'


class GepgVerificationItem(models.Model):
    id = models.BigAutoField(primary_key=True)
    request = models.ForeignKey(GepgVerificationRequest, on_delete=models.CASCADE, related_name='items')
    item_id = models.CharField(max_length=50)
    payment_account = models.ForeignKey(PaymentAccount, on_delete=models.DO_NOTHING, null=True, blank=True,
                                        related_name='gepg_verification_items')
    acc_num = models.CharField(max_length=50)
    previous_status = models.IntegerField(choices=VerificationStatus.choices,
                                          default=VerificationStatus.PENDING)
    expected_name = models.CharField(max_length=255, blank=True, default='')
    status = models.CharField(max_length=20, choices=GepgItemStatus.choices,
                              default=GepgItemStatus.PENDING)
    acc_name = models.CharField(max_length=150, blank=True, default='')
    acc_sts_code = models.CharField(max_length=10, blank=True, default='')
    acc_sts_desc = models.CharField(max_length=255, blank=True, default='')
    decision = models.CharField(max_length=10, blank=True, default='')
    answered_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'tasaf_GepgVerificationItem'
        constraints = [models.UniqueConstraint(fields=['request', 'item_id'], name='tasaf_gepg_item_uniq')]


class AccountCheckStatus(models.TextChoices):
    BUILDING  = 'BUILDING',  _("BUILDING")
    VALIDATED = 'VALIDATED', _("VALIDATED")
    SENT      = 'SENT',      _("SENT")
    DONE      = 'DONE',      _("DONE")
    CANCELLED = 'CANCELLED', _("CANCELLED")


class AccountCheckResult(models.TextChoices):
    INVALID        = 'INVALID',        _("INVALID")
    WAITING        = 'WAITING',        _("WAITING")
    VERIFIED       = 'VERIFIED',       _("VERIFIED")
    REVIEW         = 'REVIEW',         _("REVIEW")
    NAME_MISMATCH  = 'NAME_MISMATCH',  _("NAME_MISMATCH")
    NOT_FOUND      = 'NOT_FOUND',      _("NOT_FOUND")
    DORMANT        = 'DORMANT',        _("DORMANT")
    PROVIDER_ERROR = 'PROVIDER_ERROR', _("PROVIDER_ERROR")
    NO_ANSWER      = 'NO_ANSWER',      _("NO_ANSWER")


class AccountCheckSource(models.TextChoices):
    CSV = 'CSV', _("CSV")
    ALL_ACCOUNTS = 'ALL_ACCOUNTS', _("ALL_ACCOUNTS")
    PAYMENT_CHANGE = 'PAYMENT_CHANGE', _("PAYMENT_CHANGE")  # one row, started by the TMO's approval


class AccountCheckJob(models.Model):
    id = models.BigAutoField(primary_key=True)
    source = models.CharField(max_length=20, choices=AccountCheckSource.choices, default=AccountCheckSource.CSV)
    uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    file_name = models.CharField(max_length=255, blank=True, default='')
    status = models.CharField(max_length=20, choices=AccountCheckStatus.choices,
                              default=AccountCheckStatus.VALIDATED, db_index=True)
    created_by = models.CharField(max_length=150, blank=True, default='')
    created_by_user_id = models.CharField(max_length=36, blank=True, default='')
    row_count = models.IntegerField(default=0)
    valid_count = models.IntegerField(default=0)
    channel = models.CharField(max_length=10, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'tasaf_AccountCheckJob'
        ordering = ['-created_at']
        constraints = [
            # One check of every account at a time: a second click fails here, not in Python.
            models.UniqueConstraint(
                fields=['source'], name='tasaf_one_active_all_accounts_check',
                condition=models.Q(source='ALL_ACCOUNTS', status__in=['BUILDING', 'VALIDATED', 'SENT'])),
        ]


class AccountCheckRow(models.Model):
    id = models.BigAutoField(primary_key=True)
    job = models.ForeignKey(AccountCheckJob, on_delete=models.CASCADE, related_name='rows')
    row_number = models.IntegerField()
    hhid = models.CharField(max_length=100, blank=True, default='')
    name = models.CharField(max_length=255, blank=True, default='')
    account_number = models.CharField(max_length=50, blank=True, default='')
    fsp = models.CharField(max_length=100, blank=True, default='')
    fsp_code = models.CharField(max_length=50, blank=True, default='')
    fsp_type = models.CharField(max_length=20, blank=True, default='')
    problem = models.CharField(max_length=255, blank=True, default='')
    gepg_item = models.OneToOneField(GepgVerificationItem, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name='check_row')
    tips_item = models.OneToOneField('TipsLookupItem', on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name='check_row')
    result = models.CharField(max_length=20, choices=AccountCheckResult.choices,
                              default=AccountCheckResult.WAITING, db_index=True)
    provider_name = models.CharField(max_length=150, blank=True, default='')
    match_score = models.IntegerField(null=True, blank=True)
    reason = models.CharField(max_length=255, blank=True, default='')
    answered_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'tasaf_AccountCheckRow'
        ordering = ['row_number']


class GepgMessageLog(models.Model):
    """Every message GePG sends to our End Point, exactly as received, with the reply we gave."""
    id = models.BigAutoField(primary_key=True)
    received_at = models.DateTimeField(auto_now_add=True, db_index=True)
    acc_verif_id = models.CharField(max_length=50, blank=True, default='', db_index=True)
    data_format = models.CharField(max_length=4, blank=True, default='')
    body = models.TextField(blank=True, default='')
    accepted = models.BooleanField(default=False)
    reply = models.TextField(blank=True, default='')

    class Meta:
        db_table = 'tasaf_GepgMessageLog'


class TipsSettings(HistoryModel):
    sender = models.CharField(max_length=20, blank=True, default='')
    receiver = models.CharField(max_length=20, blank=True, default='')
    summary_identifier_type = models.CharField(max_length=20, blank=True, default='')
    summary_identifier = models.CharField(max_length=50, blank=True, default='')
    summary_fsp_code = models.CharField(max_length=3, blank=True, default='')
    fsp_codes = models.JSONField(default=dict, blank=True)
    verification_route = models.CharField(max_length=10, blank=True, default='GEPG')
    environment = models.CharField(max_length=20, blank=True, default='')

    class Meta:
        db_table = 'tasaf_TipsSettings'


class TipsRequestStatus(models.TextChoices):
    SENDING  = 'SENDING',  _("SENDING")
    SENT     = 'SENT',     _("SENT")
    ACCEPTED = 'ACCEPTED', _("ACCEPTED")
    REFUSED  = 'REFUSED',  _("REFUSED")
    FAILED   = 'FAILED',   _("FAILED")
    ANSWERED = 'ANSWERED', _("ANSWERED")
    EXPIRED  = 'EXPIRED',  _("EXPIRED")


class TipsLookupRequest(models.Model):
    id = models.BigAutoField(primary_key=True)
    msg_id = models.CharField(max_length=50, unique=True)
    kind = models.CharField(max_length=10, default='BULK')
    fsp_code = models.CharField(max_length=50, blank=True, default='')
    tips_code = models.CharField(max_length=3, blank=True, default='')
    status = models.CharField(max_length=20, choices=TipsRequestStatus.choices,
                              default=TipsRequestStatus.SENDING, db_index=True)
    status_desc = models.TextField(blank=True, default='')
    item_count = models.IntegerField(default=0)
    attempts = models.PositiveSmallIntegerField(default=0)
    esb_request_id = models.CharField(max_length=100, blank=True, default='')
    requested_by = models.CharField(max_length=150, blank=True, default='')
    after_change = models.BooleanField(default=False)
    check_job = models.ForeignKey(AccountCheckJob, on_delete=models.CASCADE, null=True, blank=True,
                                  related_name='tips_requests')
    request_body = models.JSONField(null=True, blank=True)
    ack_body = models.JSONField(null=True, blank=True)
    response_body = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    answered_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'tasaf_TipsLookupRequest'


class TipsLookupItem(models.Model):
    id = models.BigAutoField(primary_key=True)
    request = models.ForeignKey(TipsLookupRequest, on_delete=models.CASCADE, related_name='items')
    payment_account = models.ForeignKey(PaymentAccount, on_delete=models.DO_NOTHING, null=True, blank=True,
                                        related_name='tips_lookup_items')
    identifier_type = models.CharField(max_length=20)
    identifier = models.CharField(max_length=50, db_index=True)
    fsp_code = models.CharField(max_length=3, blank=True, default='')
    previous_status = models.IntegerField(choices=VerificationStatus.choices,
                                          default=VerificationStatus.PENDING)
    expected_name = models.CharField(max_length=255, blank=True, default='')
    status = models.CharField(max_length=20, choices=GepgItemStatus.choices, default=GepgItemStatus.PENDING)
    full_name = models.CharField(max_length=150, blank=True, default='')
    lookup_id = models.CharField(max_length=100, blank=True, default='')
    error_code = models.CharField(max_length=10, blank=True, default='')
    error_description = models.CharField(max_length=255, blank=True, default='')
    decision = models.CharField(max_length=10, blank=True, default='')
    answered_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'tasaf_TipsLookupItem'


class TipsMessageLog(models.Model):
    """Every message received on the TIPS End Point, exactly as received, with the reply we gave."""
    id = models.BigAutoField(primary_key=True)
    received_at = models.DateTimeField(auto_now_add=True, db_index=True)
    msg_id = models.CharField(max_length=50, blank=True, default='', db_index=True)
    body = models.TextField(blank=True, default='')
    accepted = models.BooleanField(default=False)
    reply = models.TextField(blank=True, default='')

    class Meta:
        db_table = 'tasaf_TipsMessageLog'
