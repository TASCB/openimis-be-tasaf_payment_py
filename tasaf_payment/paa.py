"""PAA district review (SRS FR-011): each district confirms its payees before Generate takes them."""
import logging
from datetime import date, datetime, timezone

from django.db import transaction
from django.utils.translation import gettext as _

logger = logging.getLogger(__name__)

DISTRICT = 'group__location__parent__parent_id'
GB_DISTRICT = 'group_beneficiary__' + DISTRICT


class PaaReviewError(ValueError):
    pass


def review_required(payment_cycle):
    from tasaf_payment.apps import TasafPaymentConfig
    start = TasafPaymentConfig.paa_review_from
    if not start or payment_cycle is None:
        return False
    return payment_cycle.end_date >= date.fromisoformat(str(start))


def _cycle_benefits(payment_cycle):
    from payroll.models import BenefitConsumption, PayrollBenefitConsumption
    from tasaf_payment.services import PaylistService
    payroll_benefits = PayrollBenefitConsumption.objects.filter(
        payroll__payment_cycle=payment_cycle, payroll__is_deleted=False, is_deleted=False,
        payroll__status__in=PaylistService.ALLOWED_PAYROLL_STATUSES).values('benefit_id')
    return BenefitConsumption.objects.filter(id__in=payroll_benefits, is_deleted=False)


def cycle_districts(payment_cycle):
    from individual.models import GroupIndividual
    individuals = _cycle_benefits(payment_cycle).values('individual_id')
    return set(GroupIndividual.objects.filter(individual_id__in=individuals, is_deleted=False)
               .exclude(**{f'{DISTRICT}__isnull': True})
               .values_list(DISTRICT, flat=True).distinct())


def ensure_reviews(payment_cycle):
    from tasaf_payment.models import PaaDistrictReview
    if not review_required(payment_cycle):
        return 0
    have = set(PaaDistrictReview.objects.filter(payment_cycle=payment_cycle, is_deleted=False)
               .values_list('district_id', flat=True))
    missing = cycle_districts(payment_cycle) - have
    from tasaf_payment.services import inbound_audit_user
    user = inbound_audit_user()
    for district_id in sorted(missing):
        PaaDistrictReview(payment_cycle=payment_cycle, district_id=district_id,
                          deadline=payment_cycle.end_date).save(user=user)
    return len(missing)


def released_districts(payment_cycle_id):
    from tasaf_payment.models import PAA_RELEASED, PaaDistrictReview
    return set(PaaDistrictReview.objects.filter(payment_cycle_id=payment_cycle_id, is_deleted=False,
                                                status__in=PAA_RELEASED).values_list('district_id', flat=True))


def excluded_beneficiaries(payment_cycle_id):
    from tasaf_payment.models import PaaReviewExclusion
    return set(PaaReviewExclusion.objects.filter(review__payment_cycle_id=payment_cycle_id, is_deleted=False,
                                                 review__is_deleted=False)
               .values_list('group_beneficiary_id', flat=True))


def hold_back(payment_cycle, pairs):
    """(kept pairs, held count): payees of districts not yet released, or excluded by their district."""
    if not review_required(payment_cycle):
        return pairs, 0
    from tasaf_payment.models import PaymentAccount
    released = released_districts(payment_cycle.id)
    excluded = excluded_beneficiaries(payment_cycle.id)
    where = {a: (gb, district) for a, gb, district in PaymentAccount.objects.filter(
        id__in={account.id for _, account in pairs}).values_list('id', 'group_beneficiary_id', GB_DISTRICT)}
    from tasaf_payment.carryover import CARRIED_KEY
    kept = [(b, a) for b, a in pairs
            if where.get(a.id, (None, None))[1] in released and where[a.id][0] not in excluded
            and CARRIED_KEY not in (b.json_ext or {})]
    return kept, len(pairs) - len(kept)


def held_benefits(payment_cycle, benefit_plan_id):
    """{benefit_id: group_beneficiary_id} the review kept out of this cycle and nobody paid."""
    from social_protection.models import GroupBeneficiary
    from tasaf_payment.services import not_on_a_paylist
    if not review_required(payment_cycle):
        return {}
    released = released_districts(payment_cycle.id)
    excluded = excluded_beneficiaries(payment_cycle.id)
    benefits = not_on_a_paylist(_cycle_benefits(payment_cycle).filter(
        payrollbenefitconsumption__payroll__payment_plan__benefit_plan_id=benefit_plan_id))
    by_individual = dict(benefits.values_list('individual_id', 'id'))
    held = {}
    for gb_id, individual_id, district in GroupBeneficiary.objects.filter(
            benefit_plan_id=benefit_plan_id, is_deleted=False,
            group__groupindividuals__individual_id__in=list(by_individual),
            group__groupindividuals__is_deleted=False).values_list(
            'id', 'group__groupindividuals__individual_id', DISTRICT):
        if district not in released or gb_id in excluded:
            held[by_individual[individual_id]] = gb_id
    return held


def _now():
    return datetime.now(tz=timezone.utc)


def visible_reviews(user, payment_cycle_id):
    from tasaf_payment.models import PaaDistrictReview
    from tasaf_payment.scope import scope
    qs = PaaDistrictReview.objects.filter(payment_cycle_id=payment_cycle_id, is_deleted=False)
    return scope(qs, user, 'district')


def _used_by_generate(review):
    from tasaf_payment.models import PaylistItem
    return PaylistItem.objects.filter(
        paylist__payment_cycle_id=review.payment_cycle_id, paylist__is_deleted=False, is_deleted=False,
        **{f'payment_account__{GB_DISTRICT}': review.district_id}).exclude(
        paylist__status='REJECTED_AT_APPROVAL').exists()


class PaaReviewService:
    def __init__(self, user):
        self.user = user

    def _review(self, review_id):
        from tasaf_payment.models import PaaDistrictReview
        review = (PaaDistrictReview.objects.select_for_update()
                  .filter(id=review_id, is_deleted=False).select_related('payment_cycle').first())
        if not review:
            raise PaaReviewError(_("tasaf_payment.error.paa_review_not_found"))
        if not visible_reviews(self.user, review.payment_cycle_id).filter(id=review.id).exists():
            raise PaaReviewError(_("tasaf_payment.error.paa_review_out_of_scope"))
        from tasaf_payment.closure import require_open
        require_open(review.payment_cycle_id)
        if _used_by_generate(review):
            raise PaaReviewError(_("tasaf_payment.error.paa_review_already_generated"))
        return review

    def _exclusion_targets(self, review, hhids):
        from social_protection.models import GroupBeneficiary
        plans = set(_cycle_benefits(review.payment_cycle).values_list(
            'payrollbenefitconsumption__payroll__payment_plan__benefit_plan_id', flat=True).distinct()) - {None}
        targets = {}
        for gb_id, code in GroupBeneficiary.objects.filter(
                group__code__in=hhids, benefit_plan_id__in=plans, is_deleted=False,
                **{DISTRICT: review.district_id}).values_list('id', 'group__code'):
            targets.setdefault(code, []).append(gb_id)
        unknown = sorted(set(hhids) - set(targets))
        if unknown:
            raise PaaReviewError(_("tasaf_payment.error.paa_unknown_households") + ' ' + ', '.join(unknown[:20]))
        return targets

    def confirm(self, review_id, note='', exclusions=None):
        """exclusions: [{'hhid': ..., 'reason': ...}]; replaces any earlier exclusions of this review."""
        from tasaf_payment.models import PaaReviewExclusion, PaaReviewStatus
        exclusions = [e for e in (exclusions or []) if (e.get('hhid') or '').strip()]
        if any(not (e.get('reason') or '').strip() for e in exclusions):
            raise PaaReviewError(_("tasaf_payment.error.paa_exclusion_reason_required"))
        with transaction.atomic():
            review = self._review(review_id)
            if date.today() > review.deadline:
                raise PaaReviewError(_("tasaf_payment.error.paa_review_past_deadline"))
            targets = self._exclusion_targets(review, [e['hhid'].strip() for e in exclusions])
            for old in review.exclusions.filter(is_deleted=False):
                old.delete(user=self.user)
            for e in exclusions:
                for gb_id in targets[e['hhid'].strip()]:
                    PaaReviewExclusion(review=review, group_beneficiary_id=gb_id,
                                       reason=e['reason'].strip()).save(user=self.user)
            review.status = PaaReviewStatus.CONFIRMED_WITH_EXCLUSIONS if exclusions else PaaReviewStatus.CONFIRMED
            self._decided(review, note)
        return review

    def override(self, review_id, reason):
        from tasaf_payment.models import PaaReviewStatus
        if not (reason or '').strip():
            raise PaaReviewError(_("tasaf_payment.error.paa_override_reason_required"))
        with transaction.atomic():
            review = self._review(review_id)
            if review.status != PaaReviewStatus.PENDING:
                raise PaaReviewError(_("tasaf_payment.error.paa_review_already_decided"))
            review.status = PaaReviewStatus.OVERRIDDEN
            self._decided(review, reason)
        return review

    def _decided(self, review, note):
        review.decided_at, review.decided_by, review.note = _now(), self.user.username, (note or '').strip()
        review.save(user=self.user)
        logger.info("PAA review %s (%s, district %s) -> %s by %s", review.id, review.payment_cycle.code,
                    review.district_id, review.status, self.user.username)


def review_rows(user, payment_cycle):
    """The cycle's district reviews this user may see, with payee counts and exclusions."""
    from django.db.models import Count
    from individual.models import GroupIndividual
    ensure_reviews(payment_cycle)
    reviews = list(visible_reviews(user, payment_cycle.id).select_related('district').order_by('district__name'))
    individuals = _cycle_benefits(payment_cycle).values('individual_id')
    payees = dict(GroupIndividual.objects.filter(
        individual_id__in=individuals, is_deleted=False,
        **{f'{DISTRICT}__in': [r.district_id for r in reviews]})
        .values(DISTRICT).annotate(n=Count('group_id', distinct=True)).values_list(DISTRICT, 'n'))
    from tasaf_payment.models import PaaReviewExclusion
    exclusions = {}
    rows = PaaReviewExclusion.objects.filter(review__in=reviews, is_deleted=False).values_list(
        'review_id', 'group_beneficiary__group__code', 'reason')
    for review_id, code, reason in rows:
        exclusions.setdefault(review_id, []).append({'hhid': code, 'reason': reason})
    today = date.today()
    return [{
        'id': str(r.id), 'district': r.district.name, 'district_code': r.district.code, 'status': r.status,
        'deadline': r.deadline.isoformat(), 'overdue': r.status == 'PENDING' and today > r.deadline,
        'households': payees.get(r.district_id, 0), 'decided_at': r.decided_at.isoformat() if r.decided_at else None,
        'decided_by': r.decided_by, 'note': r.note, 'exclusions': exclusions.get(r.id, []),
        'generated': _used_by_generate(r),
    } for r in reviews]
