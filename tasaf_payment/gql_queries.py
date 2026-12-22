import django_filters
import graphene
from django.db.models import Count, Sum
from graphene_django import DjangoObjectType
from graphene_django.filter import TypedFilter

from core import ExtendedConnection
from tasaf_payment.models import (
    AccountCheckJob,
    Disbursement,
    GepgVerificationItem,
    TipsLookupItem,
    PaylistItemStatus,
    WithdrawalCharge,
    FspMapping,
    PaymentAccount,
    VerificationStatus,
    VerificationRecord,
    MuseVerificationRecord,
    Paylist,
    PaylistItem,
    ReturnFeedback,
)


PaymentAccountVerificationStatusEnum = graphene.Enum.from_enum(VerificationStatus)


class PaymentAccountFilterSet(django_filters.FilterSet):
    verification_status = TypedFilter(
        method="filter_verification_status",
        input_type=PaymentAccountVerificationStatusEnum,
    )

    verification_status_in = TypedFilter(
        method="filter_verification_status_in",
        input_type=graphene.List(PaymentAccountVerificationStatusEnum),
    )

    @staticmethod
    def _to_status_value(value):
        normalized = getattr(value, "value", value)
        if isinstance(normalized, str) and normalized in VerificationStatus.__members__:
            return VerificationStatus[normalized].value
        return normalized

    def filter_verification_status(self, queryset, name, value):
        if value in (None, ""):
            return queryset
        return queryset.filter(verification_status=self._to_status_value(value))

    def filter_verification_status_in(self, queryset, name, value):
        if not value:
            return queryset
        return queryset.filter(
            verification_status__in=[self._to_status_value(v) for v in value],
        )

    class Meta:
        model = PaymentAccount
        fields = {
            "id": ["exact"],
            "account_number": ["exact", "icontains", "istartswith"],
            "account_name": ["icontains"],
            "fsp_type": ["exact"],
            "fsp_name": ["exact", "icontains"],
            "pre_audit_status": ["exact"],
            "active_check_status": ["exact"],
            "is_primary": ["exact"],
            "date_created": ["exact", "lt", "lte", "gt", "gte"],
            "date_updated": ["exact", "lt", "lte", "gt", "gte"],
            "is_deleted": ["exact"],
            "version": ["exact"],
        }


class AccountVerificationAttemptGQLType(graphene.ObjectType):
    result = graphene.String()
    failure_reason = graphene.String()
    received_at = graphene.DateTime()
    expected_name = graphene.String()
    returned_name = graphene.String()
    match_score = graphene.Int()
    match_reason = graphene.String()
    match_member = graphene.String()

    def resolve_match_reason(root, info):
        return (root.match_details or {}).get('reason')

    def resolve_match_member(root, info):
        return (root.match_details or {}).get('member')


class PaymentAccountGQLType(DjangoObjectType):
    uuid = graphene.String(source='uuid')
    client_mutation_id = graphene.String()
    last_failure_reason = graphene.String()
    verification_attempts = graphene.List(AccountVerificationAttemptGQLType)
    paid_at = graphene.DateTime()
    payment_in_flight = graphene.Boolean()
    recipient_name = graphene.String()
    first_payment_check = graphene.String(description="DONE, DUE, PAID or IN_PAYMENT")
    last_request = graphene.JSONString()
    household_village = graphene.String(description="Village of the household")
    household_district = graphene.String(description="District of the household")

    def resolve_household_village(root, info):
        village = _village(root)
        return village.name if village else None

    def resolve_household_district(root, info):
        ward = getattr(_village(root), 'parent', None)
        return ward.parent.name if ward and ward.parent else None

    def resolve_last_request(root, info):
        return last_request(root)

    def resolve_recipient_name(root, info):
        if hasattr(root, '_recipient_name'):
            name = (root._recipient_name or '').strip()
            if name:
                return name
        from tasaf_payment.services import recipient_name
        return recipient_name(root) or None

    def resolve_first_payment_check(root, info):
        from tasaf_payment.services import account_paid_at, account_payment_in_flight, first_payment_check_done
        paid = root._paid if hasattr(root, '_paid') else bool(account_paid_at(root.id))
        if paid:
            return 'PAID'
        in_flight = root._in_flight if hasattr(root, '_in_flight') else account_payment_in_flight(root.id)
        if in_flight:
            return 'IN_PAYMENT'
        return 'DONE' if first_payment_check_done(root) else 'DUE'

    def resolve_paid_at(root, info):
        from tasaf_payment.services import account_paid_at
        return account_paid_at(root.id)

    def resolve_payment_in_flight(root, info):
        from tasaf_payment.services import account_payment_in_flight
        return account_payment_in_flight(root.id)

    def resolve_verification_attempts(root, info):
        if hasattr(root, '_attempts'):
            return root._attempts[:10]
        return list(root.muse_verification_records.filter(is_deleted=False)
                    .order_by('-received_at')[:10])

    def resolve_last_failure_reason(root, info):
        if hasattr(root, '_last_failure_reason'):
            return root._last_failure_reason
        record = (root.muse_verification_records
                  .exclude(failure_reason__isnull=True).exclude(failure_reason='')
                  .order_by('-date_created').first())
        return record.failure_reason if record else None

    class Meta:
        model = PaymentAccount
        interfaces = (graphene.relay.Node,)
        filterset_class = PaymentAccountFilterSet
        connection_class = ExtendedConnection

    @classmethod
    def get_queryset(cls, queryset, info):
        return with_list_columns(PaymentAccount.get_queryset(queryset, info.context.user))


ITEM_STATES = {'PENDING': 'WAITING', 'ANSWERED': 'ANSWERED', 'RELEASED': 'NOT_SENT', 'EXPIRED': 'NO_ANSWER'}


# megabytes on a big request; never read per item
REQUEST_BODIES = ('request__request_body', 'request__ack_body', 'request__response_body')


def _village(account):
    return account.group_beneficiary.group.location if account.group_beneficiary_id else None


def _request_items(account, attr, related):
    items = getattr(account, attr, None)
    if items is None:
        items = list(getattr(account, related).select_related('request')
                     .defer(*REQUEST_BODIES).order_by('-request__created_at')[:1])
    return items[:1]


def last_request(account):
    found = []
    for item in _request_items(account, '_gepg_items', 'gepg_verification_items'):
        found.append(('GEPG', item.request.acc_verif_id, item, item.acc_sts_code, item.acc_sts_desc))
    for item in _request_items(account, '_tips_items', 'tips_lookup_items'):
        found.append(('TIPS', item.request.msg_id, item, item.error_code, item.error_description))
    if not found:
        return None
    channel, request_id, item, code, desc = max(found, key=lambda f: f[2].request.created_at)
    request = item.request
    state = ITEM_STATES.get(item.status, item.status)
    reason = desc or (request.status_desc if state in ('NOT_SENT', 'NO_ANSWER') else '')
    when = request.sent_at or request.created_at
    return {'channel': channel, 'request': request_id, 'state': state, 'decision': item.decision or '',
            'code': code or '', 'reason': (reason or '')[:255], 'at': when.isoformat() if when else None}


def with_list_columns(queryset):
    from django.db.models import Exists, OuterRef, Prefetch, Subquery, Value
    from django.db.models.functions import Coalesce, Concat
    from individual.models import GroupIndividual
    from tasaf_payment.services import PAYLIST_FINISHED_STATUSES

    items = PaylistItem.objects.filter(payment_account=OuterRef('pk'), is_deleted=False)
    primary = (GroupIndividual.objects
               .filter(group=OuterRef('group_beneficiary__group'), is_deleted=False, recipient_type='PRIMARY')
               .order_by('pk')
               .annotate(full=Concat(Coalesce('individual__first_name', Value('')), Value(' '),
                                     Coalesce('individual__last_name', Value(''))))
               .values('full')[:1])
    failure = (MuseVerificationRecord.objects.filter(payment_account=OuterRef('pk'))
               .exclude(failure_reason__isnull=True).exclude(failure_reason='')
               .order_by('-date_created').values('failure_reason')[:1])
    attempts = MuseVerificationRecord.objects.filter(is_deleted=False).order_by('-received_at')
    gepg_items = (GepgVerificationItem.objects.select_related('request').defer(*REQUEST_BODIES)
                  .order_by('-request__created_at'))
    tips_items = (TipsLookupItem.objects.select_related('request').defer(*REQUEST_BODIES)
                  .order_by('-request__created_at'))
    return (queryset
            .select_related('group_beneficiary__group__location__parent__parent')
            .annotate(
                _recipient_name=Subquery(primary),
                _paid=Exists(items.filter(status=PaylistItemStatus.PROCESSED)),
                _in_flight=Exists(items.filter(status=PaylistItemStatus.PENDING, paylist__is_deleted=False)
                                  .exclude(paylist__status__in=PAYLIST_FINISHED_STATUSES)),
                _last_failure_reason=Subquery(failure),
            )
            .prefetch_related(Prefetch('muse_verification_records', queryset=attempts, to_attr='_attempts'),
                              Prefetch('gepg_verification_items', queryset=gepg_items, to_attr='_gepg_items'),
                              Prefetch('tips_lookup_items', queryset=tips_items, to_attr='_tips_items')))


class MuseVerificationRecordGQLType(DjangoObjectType):
    uuid = graphene.String(source='uuid')

    class Meta:
        model = MuseVerificationRecord
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact"],
            "muse_reference": ["exact", "icontains"],
            "verification_type": ["exact"],
            "result": ["exact"],
            "received_at": ["exact", "lt", "lte", "gt", "gte"],
            "is_deleted": ["exact"],
            "payment_account__id": ["exact"],
        }
        connection_class = ExtendedConnection


class DisbursementGQLType(DjangoObjectType):
    uuid = graphene.String(source='uuid')
    totals = graphene.JSONString()
    approval = graphene.JSONString()
    returned = graphene.JSONString()

    class Meta:
        model = Disbursement
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact"],
            "code": ["exact", "icontains"],
            "status": ["exact"],
            "payroll__id": ["exact"],
            "payment_cycle__id": ["exact"],
            "submitted_at": ["exact", "lt", "lte", "gt", "gte"],
        }
        connection_class = ExtendedConnection

    def resolve_totals(root, info):
        from tasaf_payment.disbursement import totals
        return totals(root)

    def resolve_approval(root, info):
        from tasaf_payment.disbursement import progress
        return progress(root, info.context.user)

    def resolve_returned(root, info):
        return (root.json_ext or {}).get('returned')


class PaylistGQLType(DjangoObjectType):
    uuid = graphene.String(source='uuid')
    item_count = graphene.Int()
    # Outcome, derived from item statuses — answers "did this batch succeed or fail?"
    settled_count = graphene.Int()
    failed_count = graphene.Int()
    pending_count = graphene.Int()
    withdrawn_count = graphene.Int()
    withdrawn_hold = graphene.JSONString()
    muse_rejections = graphene.JSONString()
    settled_amount = graphene.Float()
    outcome = graphene.String()
    summary = graphene.JSONString()
    last_submit = graphene.JSONString()
    approval = graphene.JSONString()

    class Meta:
        model = Paylist
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact"],
            "batch_type": ["exact"],
            "payment_type": ["exact"],
            "destination": ["exact"],
            "status": ["exact"],
            "muse_batch_reference": ["exact", "icontains"],
            "generated_at": ["exact", "lt", "lte", "gt", "gte"],
            "approved_at": ["exact", "lt", "lte", "gt", "gte"],
            "submitted_at": ["exact", "lt", "lte", "gt", "gte"],
            "is_deleted": ["exact"],
            "payroll__id": ["exact"],
            "payment_cycle__id": ["exact"],
        }
        connection_class = ExtendedConnection

    def resolve_item_count(root, info):
        if hasattr(root, '_item_count'):
            return root._item_count or 0
        return root.items.filter(is_deleted=False).count()

    def resolve_summary(root, info):
        rows = (root.items.filter(is_deleted=False).values('status')
                .annotate(count=Count('id'), amount=Sum('amount'), net=Sum('net_amount'),
                          charge=Sum('charge_amount')))
        money = lambda v: float(v or 0)  # noqa: E731
        by_status = {r['status']: {'count': r['count'], 'amount': money(r['amount'])} for r in rows}
        # Totals = what MUSE is sent: withdrawn payees are left out of the message.
        sent = [r for r in rows if r['status'] != PaylistItemStatus.WITHDRAWN]
        return {
            'payees': sum(r['count'] for r in sent),
            'amount': sum(money(r['amount']) for r in sent),
            'net_amount': sum(money(r['net']) for r in sent),
            'charge_amount': sum(money(r['charge']) for r in sent),
            'by_status': by_status,
        }

    def resolve_approval(root, info):
        from tasaf_payment.services import approval_progress
        return approval_progress(root, info.context.user)

    def resolve_last_submit(root, info):
        from tasaf_payment.services import submit_lock
        note = (root.json_ext or {}).get('muse_last_submit')
        return note and {**note, 'sending': bool(submit_lock(root))}

    def resolve_settled_count(root, info):
        return root.items.filter(is_deleted=False, status=PaylistItemStatus.PROCESSED).count()

    def resolve_failed_count(root, info):
        return root.items.filter(
            is_deleted=False,
            status=PaylistItemStatus.UNAPPLIED,
        ).count()

    def resolve_pending_count(root, info):
        return root.items.filter(is_deleted=False, status=PaylistItemStatus.PENDING).count()

    def resolve_withdrawn_count(root, info):
        return root.items.filter(is_deleted=False, status=PaylistItemStatus.WITHDRAWN).count()

    def resolve_withdrawn_hold(root, info):
        from tasaf_payment.services import withdrawn_awaiting_payment
        from tasaf_payment.withdrawn_hold import LAPSED_KEY, deadline
        withdrawn = list(root.items.filter(is_deleted=False, status=PaylistItemStatus.WITHDRAWN))
        if not withdrawn:
            return None
        payroll = root.payroll
        awaiting = (withdrawn_awaiting_payment(root.payroll_id).filter(paylist_id=root.id).count()
                    if payroll else 0)
        cut_off = max(deadline(payroll, i) for i in withdrawn) if payroll else None
        return {'withdrawn': len(withdrawn), 'awaiting': awaiting,
                'lapsed': sum(1 for i in withdrawn if LAPSED_KEY in (i.json_ext or {})),
                'deadline': cut_off.isoformat() if cut_off else None}

    def resolve_muse_rejections(root, info):
        return (root.json_ext or {}).get('muse_rejections') or []

    def resolve_settled_amount(root, info):
        total = root.items.filter(
            is_deleted=False, status=PaylistItemStatus.PROCESSED,
        ).aggregate(total=Sum('amount'))['total']
        return float(total or 0)

    def resolve_outcome(root, info):
        """PENDING / SUCCEEDED / FAILED / PARTIAL — never guessed from the paylist status.

        A batch is only SUCCEEDED once every item settled, and only FAILED once every
        item came back. Anything still awaiting news is PENDING, so "no news" is never
        reported as success.
        """
        counts = (root.items.filter(is_deleted=False).exclude(status=PaylistItemStatus.WITHDRAWN)
                  .values_list('status', flat=True))
        total = len(counts)
        if total == 0:
            return 'PENDING'
        settled = sum(1 for c in counts if c == PaylistItemStatus.PROCESSED)
        failed = sum(
            1 for c in counts
            if c == PaylistItemStatus.UNAPPLIED
        )
        if settled + failed < total:
            return 'PENDING'
        if failed == 0:
            return 'SUCCEEDED'
        if settled == 0:
            return 'FAILED'
        return 'PARTIAL'


class PaylistItemGQLType(DjangoObjectType):
    uuid = graphene.String(source='uuid')
    payee_code = graphene.String(description="The household's HHID as MUSE knows it")
    resolution = graphene.String()
    repayment = graphene.JSONString()
    follow_up = graphene.JSONString()
    return_reason_code = graphene.String()
    returned_at = graphene.String()
    suggested_action = graphene.String()
    unapplied_decision = graphene.JSONString()
    times_returned = graphene.Int(description="How many times this benefit came back unapplied")
    muse_withdrawal = graphene.JSONString()

    def resolve_times_returned(self, info):
        from tasaf_payment.returned import times_returned
        if self.status != PaylistItemStatus.UNAPPLIED:
            return None
        return times_returned(self)

    def resolve_muse_withdrawal(self, info):
        from tasaf_payment.muse.withdrawal import KEY
        return (self.json_ext or {}).get(KEY)

    def resolve_suggested_action(self, info):
        from tasaf_payment.returned import suggested_action
        if self.status != PaylistItemStatus.UNAPPLIED:
            return None
        return suggested_action(self)

    def resolve_unapplied_decision(self, info):
        from tasaf_payment.models import UNAPPLIED_ACTION_KEY
        return (self.json_ext or {}).get(UNAPPLIED_ACTION_KEY)

    def resolve_resolution(self, info):
        from tasaf_payment.returned import resolution_of
        return resolution_of(self)

    def resolve_repayment(self, info):
        from tasaf_payment.returned import repayment_item
        if self.status not in (PaylistItemStatus.WITHDRAWN, PaylistItemStatus.UNAPPLIED):
            return None
        other = repayment_item(self) if self.benefit_consumption_id else None
        if other is None:
            return None
        return {'paylistUuid': str(other.paylist.uuid), 'museBatchReference': other.paylist.muse_batch_reference,
                'paylistStatus': other.paylist.status, 'itemStatus': other.status}

    def resolve_follow_up(self, info):
        if self.status not in (PaylistItemStatus.WITHDRAWN, PaylistItemStatus.UNAPPLIED):
            return None
        try:
            from case_management.models import FollowUpRemark
        except ImportError:
            return None
        record = (FollowUpRemark.objects.filter(paylist_item_id=self.id, is_deleted=False, parent_remark__isnull=True)
                  .order_by('-date_created').first())
        if record is None:
            return None
        return {'id': str(record.id), 'status': record.status, 'groupId': str(record.group_id)}

    def resolve_return_reason_code(self, info):
        if self.status not in (PaylistItemStatus.WITHDRAWN, PaylistItemStatus.UNAPPLIED):
            return None
        feedback = self.return_feedbacks.filter(is_deleted=False).order_by('-received_at').first()
        return feedback.reason_code if feedback else None

    def resolve_returned_at(self, info):
        if self.status not in (PaylistItemStatus.WITHDRAWN, PaylistItemStatus.UNAPPLIED):
            return None
        ext = self.json_ext or {}
        if ext.get('returned_at') or ext.get('withdrawn_at'):
            return ext.get('returned_at') or ext.get('withdrawn_at')
        feedback = self.return_feedbacks.filter(is_deleted=False).order_by('-received_at').first()
        return feedback.received_at.isoformat() if feedback else None

    def resolve_payee_code(self, info):
        from tasaf_payment.muse.message import payee_code
        beneficiary = getattr(self.payment_account, 'group_beneficiary', None)
        return payee_code(getattr(beneficiary, 'group', None)) or None

    class Meta:
        model = PaylistItem
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact"],
            "status": ["exact"],
            "muse_reference": ["exact", "icontains"],
            "is_deleted": ["exact"],
            "paylist__id": ["exact"],
            "payment_account__id": ["exact"],
        }
        connection_class = ExtendedConnection


class ReturnFeedbackGQLType(DjangoObjectType):
    uuid = graphene.String(source='uuid')

    class Meta:
        model = ReturnFeedback
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact"],
            "reason_code": ["exact", "icontains"],
            "received_at": ["exact", "lt", "lte", "gt", "gte"],
            "is_deleted": ["exact"],
            "paylist_item__id": ["exact"],
            "paylist_item__paylist__id": ["exact"],
        }
        connection_class = ExtendedConnection


class AccountCheckJobGQLType(DjangoObjectType):
    uuid = graphene.String(source='uuid')
    results = graphene.JSONString()

    def resolve_results(self, info):
        return dict(self.rows.values_list('result').annotate(n=Count('id')))

    class Meta:
        model = AccountCheckJob
        interfaces = (graphene.relay.Node,)
        fields = ('id', 'uuid', 'source', 'file_name', 'status', 'created_by', 'row_count', 'valid_count', 'channel',
                  'created_at', 'sent_at', 'finished_at')
        filter_fields = {
            "id": ["exact"],
            "status": ["exact"],
            "file_name": ["icontains"],
            "created_by": ["icontains"],
        }
        connection_class = ExtendedConnection


# Legacy — kept for backward compatibility (read-only, no new writes)
class VerificationRecordGQLType(DjangoObjectType):
    uuid = graphene.String(source='uuid')

    class Meta:
        model = VerificationRecord
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact"],
            "match_score": ["exact", "lt", "lte", "gt", "gte"],
            "routing_decision": ["exact"],
            "run_reference": ["exact", "icontains"],
            "date_created": ["exact", "lt", "lte", "gt", "gte"],
            "is_deleted": ["exact"],
        }
        connection_class = ExtendedConnection


class WithdrawalChargeGQLType(DjangoObjectType):
    uuid = graphene.String(source='uuid')
    client_mutation_id = graphene.String()

    class Meta:
        model = WithdrawalCharge
        interfaces = (graphene.relay.Node,)
        connection_class = ExtendedConnection
        filter_fields = {
            "fsp_code": ["exact", "icontains"],
            "lower_amount": ["exact", "lte", "gte"],
            "upper_amount": ["exact", "lte", "gte"],
            "withdrawal": ["exact", "lte", "gte"],
            "is_deleted": ["exact"],
        }


class ChargeGapGQLType(graphene.ObjectType):
    range_from = graphene.String()
    range_to = graphene.String()


class FspMappingGQLType(DjangoObjectType):
    uuid = graphene.String(source='uuid')
    client_mutation_id = graphene.String()

    class Meta:
        model = FspMapping
        interfaces = (graphene.relay.Node,)
        connection_class = ExtendedConnection
        filter_fields = {
            "fsp_name": ["exact", "icontains"],
            "fsp_code": ["exact", "icontains"],
            "is_deleted": ["exact"],
        }


class FspProviderGQLType(graphene.ObjectType):
    """One FSP on the charges page: MUSE routing data plus the names that map to it."""
    uuid = graphene.String()
    fsp_code = graphene.String()
    name = graphene.String()
    band_count = graphene.Int()
    bank_name = graphene.String()
    fsp_type = graphene.String()
    bic = graphene.String()
    mobile_prefixes = graphene.List(graphene.String)
    prefixes_from_config = graphene.Boolean()
    names = graphene.List(graphene.String)
    has_bands = graphene.Boolean()
    accounts = graphene.Int()
    missing = graphene.List(graphene.String)
    pending = graphene.Boolean()
    bands_pending = graphene.Boolean()
    names_pending = graphene.Boolean()
    band_gaps = graphene.JSONString()
    band_lowest = graphene.String()


class MuseSettingsGQLType(graphene.ObjectType):
    institution_code = graphene.String()
    payer_account = graphene.String()
    sub_budget_class = graphene.Int()
    unapplied_sub_budget_class = graphene.Int()
    payment_desc = graphene.String()
    is_stp = graphene.Boolean()
    gl_accounts = graphene.JSONString()
    environment = graphene.String()
    date_updated = graphene.DateTime()


class GepgSettingsGQLType(graphene.ObjectType):
    sp_code = graphene.String()
    sp_sys_id = graphene.String()
    service_code = graphene.String()
    environment = graphene.String()
    date_updated = graphene.DateTime()


class GepgReadinessGQLType(graphene.ObjectType):
    ready = graphene.Boolean()
    settings_missing = graphene.List(graphene.String)
    providers_missing = graphene.List(graphene.String)
    server_environment = graphene.String()
    settings_environment = graphene.String()
    environment_mismatch = graphene.Boolean()
    govesb_enabled = graphene.Boolean()
    api_code_set = graphene.Boolean()
    topic = graphene.String()
    service_code_set = graphene.Boolean()


class MuseLogEntryGQLType(graphene.ObjectType):
    created_at = graphene.DateTime()
    direction = graphene.String()
    transaction_type = graphene.String()
    status = graphene.String()
    attempt_number = graphene.Int()
    msg_id = graphene.String()
    muse_reference = graphene.String()
    esb_request_id = graphene.String()
    http_status_code = graphene.Int()
    item_count = graphene.Int()
    amount = graphene.Float()
    benefit_code = graphene.String()
    error_message = graphene.String()
    response_body = graphene.String()
    muse_feedback = graphene.String(description="MUSE's status and statusDesc read from the body")


class MuseReadinessGQLType(graphene.ObjectType):
    ready = graphene.Boolean()
    settings_missing = graphene.List(graphene.String)
    providers_missing = graphene.List(graphene.String)
    server_environment = graphene.String()
    settings_environment = graphene.String()
    environment_mismatch = graphene.Boolean()
    sub_budget_classes = graphene.JSONString()
