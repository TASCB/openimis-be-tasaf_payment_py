from datetime import date, timedelta
from unittest import mock

from django.core.cache import cache
from django.db.models import Count, Q
from django.test import TestCase

from tasaf_payment import paa
from tasaf_payment.apps import TasafPaymentConfig
from tasaf_payment.models import PaaDistrictReview, PaaReviewStatus, PaymentAccount
from tasaf_payment.paa import PaaReviewError, PaaReviewService
from tasaf_payment.payable import Hold
from tasaf_payment.tests.test_disbursement_db import _user


def _busiest_cycle():
    from payment_cycle.models import PaymentCycle
    return (PaymentCycle.objects.filter(is_deleted=False, payroll__status='APPROVE_FOR_PAYMENT',
                                        payroll__is_deleted=False)
            .annotate(n=Count('payroll__payrollbenefitconsumption')).order_by('-n').first())


class PaaReviewDbTest(TestCase):

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.cycle, self.user = _busiest_cycle(), _user('tz_maker')
        if not self.cycle or not self.user:
            self.skipTest('needs an approved payroll in a payment cycle and the tz_maker user')
        PaaDistrictReview.objects.filter(payment_cycle=self.cycle).delete()
        type(self.cycle).objects.filter(id=self.cycle.id).update(end_date=date.today() + timedelta(days=5))
        self.cycle.refresh_from_db()
        patcher = mock.patch.object(TasafPaymentConfig, 'paa_review_from', '2000-01-01')
        patcher.start()
        self.addCleanup(patcher.stop)
        scope = mock.patch('tasaf_payment.paa.visible_reviews',
                           side_effect=lambda user, cid: PaaDistrictReview.objects.filter(
                               payment_cycle_id=cid, is_deleted=False))
        scope.start()
        self.addCleanup(scope.stop)
        generated = mock.patch('tasaf_payment.paa._used_by_generate', return_value=False)
        self.generated = generated.start()
        self.addCleanup(generated.stop)
        self.assertTrue(paa.ensure_reviews(self.cycle))
        self.reviews = list(PaaDistrictReview.objects.filter(payment_cycle=self.cycle))

    def payees(self):
        from tasaf_payment.payable import stages
        from tasaf_payment.services import ALL_BATCH_TYPES, PREVIEW_TARGETS
        return [stage.chosen for stage in stages(paa._cycle_benefits(self.cycle), PREVIEW_TARGETS[ALL_BATCH_TYPES])]

    def kept(self):
        hold = Hold(self.cycle)
        return {i for qs in self.payees() for i in hold.keep(qs).values_list('id', flat=True)}

    def first_payee(self):
        for qs in self.payees():
            row = qs.order_by('id').values('id', '_account_id').first()
            if row:
                return row
        self.skipTest('no payable payee in the cycle')

    def test_without_the_setting_nothing_is_held(self):
        from tasaf_payment.closure import paa_held
        with mock.patch.object(TasafPaymentConfig, 'paa_review_from', None):
            self.assertIsNone(Hold.of(self.cycle))
            self.assertEqual(paa.held_benefits(self.cycle, None), {})
            self.assertEqual(paa_held(self.cycle)['count'], 0)

    def test_one_review_per_district_and_none_twice(self):
        self.assertEqual({r.district_id for r in self.reviews}, paa.cycle_districts(self.cycle))
        self.assertEqual(paa.ensure_reviews(self.cycle), 0)
        self.assertTrue(all(r.status == PaaReviewStatus.PENDING and r.deadline == self.cycle.end_date
                            for r in self.reviews))

    def test_pending_districts_are_held_and_a_confirmed_one_is_released(self):
        payee = self.first_payee()
        self.assertEqual(self.kept(), set())
        district = PaymentAccount.objects.filter(id=payee['_account_id']).values_list(paa.GB_DISTRICT, flat=True)[0]
        review = next(r for r in self.reviews if r.district_id == district)
        PaaReviewService(self.user).confirm(review.id, 'All checked')
        self.assertIn(payee['id'], self.kept())
        review.refresh_from_db()
        self.assertEqual((review.status, review.decided_by), (PaaReviewStatus.CONFIRMED, self.user.username))

    def test_an_excluded_household_stays_out(self):
        payee = self.first_payee()
        row = PaymentAccount.objects.filter(id=payee['_account_id']).values(
            'group_beneficiary_id', 'group_beneficiary__group__code', paa.GB_DISTRICT).first()
        review = next(r for r in self.reviews if r.district_id == row[paa.GB_DISTRICT])
        PaaReviewService(self.user).confirm(review.id, '', [
            {'hhid': row['group_beneficiary__group__code'], 'reason': 'Household moved away'}])
        review.refresh_from_db()
        self.assertEqual(review.status, PaaReviewStatus.CONFIRMED_WITH_EXCLUSIONS)
        self.assertIn(row['group_beneficiary_id'], paa.excluded_beneficiaries(self.cycle.id))
        self.assertNotIn(payee['id'], self.kept())

    def test_exclusions_need_a_reason_and_a_household_of_the_district(self):
        review = self.reviews[0]
        with self.assertRaises(PaaReviewError):
            PaaReviewService(self.user).confirm(review.id, '', [{'hhid': 'X', 'reason': ' '}])
        with self.assertRaises(PaaReviewError):
            PaaReviewService(self.user).confirm(review.id, '', [{'hhid': 'NO-SUCH-HH', 'reason': 'Gone'}])

    def test_after_the_deadline_only_tmu_can_release_and_needs_a_reason(self):
        review = self.reviews[0]
        PaaDistrictReview.objects.filter(id=review.id).update(deadline=date.today() - timedelta(days=1))
        with self.assertRaises(PaaReviewError):
            PaaReviewService(self.user).confirm(review.id, 'Late')
        with self.assertRaises(PaaReviewError):
            PaaReviewService(self.user).override(review.id, ' ')
        PaaReviewService(self.user).override(review.id, 'Council confirmed by phone')
        review.refresh_from_db()
        self.assertEqual(review.status, PaaReviewStatus.OVERRIDDEN)
        with self.assertRaises(PaaReviewError):
            PaaReviewService(self.user).override(review.id, 'Again')

    def test_a_district_already_on_paylists_cannot_be_changed(self):
        self.generated.return_value = True
        with self.assertRaises(PaaReviewError):
            PaaReviewService(self.user).confirm(self.reviews[0].id, 'Too late')

    def test_a_closed_cycle_refuses_review_decisions(self):
        with mock.patch('tasaf_payment.closure.is_closed', return_value=True):
            with self.assertRaises(ValueError):
                PaaReviewService(self.user).confirm(self.reviews[0].id, 'Late')

    def test_another_districts_user_cannot_decide(self):
        with mock.patch('tasaf_payment.paa.visible_reviews',
                        return_value=PaaDistrictReview.objects.filter(Q(pk__in=[]))):
            with self.assertRaises(PaaReviewError):
                PaaReviewService(self.user).confirm(self.reviews[0].id, 'Mine')

    def plan_and_household(self):
        from payroll.models import Payroll
        from social_protection.models import GroupBeneficiary
        for plan in (Payroll.objects.filter(payment_cycle=self.cycle, is_deleted=False)
                     .values_list('payment_plan__benefit_plan_id', flat=True).distinct()):
            held = paa.held_benefits(self.cycle, plan)
            if held:
                benefit, gb_id = min(held.items(), key=lambda pair: str(pair[0]))
                row = GroupBeneficiary.objects.filter(id=gb_id).values(
                    'id', 'group__code', 'benefit_plan_id', paa.DISTRICT).first()
                review = next(r for r in self.reviews if r.district_id == row[paa.DISTRICT])
                return benefit, row, review
        self.skipTest('every payee of the cycle is already on a paylist')

    def test_held_benefits_follow_the_review_in_one_query(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from tasaf_payment.closure import paa_held
        benefit, row, review = self.plan_and_household()
        plan = row['benefit_plan_id']
        with CaptureQueriesContext(connection) as queries:
            held = paa.held_benefits(self.cycle, plan)
        self.assertEqual(len(queries), 1)
        self.assertEqual(held.get(benefit), row['id'])
        before = paa_held(self.cycle)['count']
        PaaReviewService(self.user).confirm(review.id, 'All checked')
        held = paa.held_benefits(self.cycle, plan)
        self.assertNotIn(benefit, held)
        self.assertLess(paa_held(self.cycle)['count'], before)

    def test_an_excluded_household_is_held_and_its_district_released(self):
        benefit, row, review = self.plan_and_household()
        PaaReviewService(self.user).confirm(review.id, '', [
            {'hhid': row['group__code'], 'reason': 'Household moved away'}])
        held = paa.held_benefits(self.cycle, row['benefit_plan_id'])
        self.assertEqual(held.get(benefit), row['id'])
        from social_protection.models import GroupBeneficiary
        district = set(GroupBeneficiary.objects.filter(**{paa.DISTRICT: review.district_id})
                       .values_list('id', flat=True))
        self.assertEqual(set(held.values()) & district, {row['id']})

    def test_held_payees_are_carried_to_the_next_window(self):
        from payroll.models import Payroll
        plan = (Payroll.objects.filter(payment_cycle=self.cycle, is_deleted=False, status='APPROVE_FOR_PAYMENT')
                .values_list('payment_plan__benefit_plan_id', flat=True).first())
        held = paa.held_benefits(self.cycle, plan)
        if not held:
            self.skipTest('every payee of the cycle is already on a paylist')
        with mock.patch('tasaf_payment.carryover.previous_cycle', return_value=self.cycle), \
                mock.patch('tasaf_payment.carryover.withdrawn_unpaid') as withdrawn:
            withdrawn.return_value.filter.return_value.select_related.return_value = []
            from tasaf_payment.carryover import uncollected_by_beneficiary
            carry = uncollected_by_beneficiary(self.cycle, plan)
        rows = [r for entry in carry.values() for r in entry['from']]
        self.assertTrue(rows)
        self.assertTrue(all(r['reason'] == 'PAA_REVIEW' for r in rows))
        self.assertLessEqual(set(carry), set(held.values()))
