from unittest import mock

from django.core.cache import cache
from django.db import connection
from django.db.models import Count
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from tasaf_payment.apps import TasafPaymentConfig
from tasaf_payment.models import (UNAPPLIED_ACTION_KEY, Paylist, PaylistItem, PaylistItemStatus, PaylistStatus,
                                  PaymentAccount, PreAuditStatus, VerificationStatus)
from tasaf_payment.services import ALL_BATCH_TYPES, PaylistService, eligible_accounts


class PayrollsToGenerateDbTest(TestCase):

    def setUp(self):
        from core.models import User
        from payroll.models import BenefitConsumption, Payroll
        cache.clear()
        self.addCleanup(cache.clear)
        payroll_id = (PaylistItem.objects.filter(is_deleted=False, paylist__is_deleted=False,
                                                 paylist__payroll__isnull=False)
                      .values('paylist__payroll_id').annotate(n=Count('id')).order_by('-n')
                      .values_list('paylist__payroll_id', flat=True).first())
        self.user = User.objects.filter(username='Admin').first()
        if not payroll_id or not self.user:
            self.skipTest('needs a payroll with paylists and the Admin user')
        self.payroll_id = str(payroll_id)
        Paylist.objects.filter(payroll_id=payroll_id).update(status=PaylistStatus.REJECTED_AT_APPROVAL)
        Payroll.objects.filter(id=payroll_id).update(status='APPROVE_FOR_PAYMENT')
        self.items = list(PaylistItem.objects.filter(paylist__payroll_id=payroll_id, is_deleted=False)
                          .select_related('payment_account__group_beneficiary__group').order_by('id'))
        if len(self.items) < 6:
            self.skipTest('needs a payroll with at least 6 payees')
        BenefitConsumption.objects.filter(id__in=[i.benefit_consumption_id for i in self.items]).update(
            status='ACCEPTED')
        PaymentAccount.objects.filter(id__in=[i.payment_account_id for i in self.items]).update(
            verification_status=VerificationStatus.VERIFIED, pre_audit_status=PreAuditStatus.PASSED, is_primary=True)

    def listed(self):
        return {p['id']: p for p in PaylistService(self.user).payrolls_to_generate()}

    def assert_list_matches_review(self):
        listed = self.listed()
        for payroll_id, row in listed.items():
            preview = PaylistService(self.user).preview_generation(payroll_id, ALL_BATCH_TYPES)
            self.assertTrue(preview['success'], preview.get('error'))
            self.assertEqual(row['ready'], preview['included'], row['name'])
            left = preview['accepted'] - preview['excluded'].get('ALREADY_ON_PAYLIST', 0)
            self.assertEqual(row['payees_left'], left, row['name'])
        return listed

    def break_accounts(self):
        """One payee per reason Review leaves out, plus an unapplied payee the Unapplied page re-sends."""
        a, b, c, d, e, f = self.items[:6]
        PaymentAccount.objects.filter(id=a.payment_account_id).update(verification_status=VerificationStatus.FAILED)
        PaymentAccount.objects.filter(id=b.payment_account_id).update(pre_audit_status=PreAuditStatus.FAILED)
        PaymentAccount.objects.filter(id=c.payment_account_id).update(is_primary=False)
        PaymentAccount.objects.filter(id=d.payment_account_id).update(fsp_type='MOBILE', account_number='0712345678')
        type(e.payment_account.group_beneficiary.group).objects.filter(
            id=e.payment_account.group_beneficiary.group_id).update(code='NOT-A-P3-HHID')
        Paylist.objects.filter(id=f.paylist_id).update(status=PaylistStatus.CLOSED)
        PaylistItem.objects.filter(id=f.id).update(status=PaylistItemStatus.UNAPPLIED,
                                                   json_ext={UNAPPLIED_ACTION_KEY: {'action': 'REPAY'}})

    def test_list_matches_review(self):
        for review_from in (None, '2000-01-01'):
            with self.subTest(paa_review_from=review_from), \
                    mock.patch.object(TasafPaymentConfig, 'paa_review_from', review_from):
                self.assertIn(self.payroll_id, self.assert_list_matches_review())

    def test_list_matches_review_when_payees_are_left_out(self):
        before = self.listed()[self.payroll_id]['ready']
        self.break_accounts()
        for review_from in (None, '2000-01-01'):
            with self.subTest(paa_review_from=review_from), \
                    mock.patch.object(TasafPaymentConfig, 'paa_review_from', review_from):
                self.assert_list_matches_review()
        with mock.patch.object(TasafPaymentConfig, 'paa_review_from', None):
            self.assertLess(self.listed()[self.payroll_id]['ready'], before)

    def test_list_matches_review_with_a_released_district_and_an_excluded_household(self):
        from payroll.models import Payroll
        from tasaf_payment import paa
        from tasaf_payment.models import PaaDistrictReview, PaaReviewExclusion, PaaReviewStatus
        cycle = Payroll.objects.get(id=self.payroll_id).payment_cycle
        if cycle is None:
            self.skipTest('payroll has no payment cycle')
        with mock.patch.object(TasafPaymentConfig, 'paa_review_from', '2000-01-01'):
            PaaDistrictReview.objects.filter(payment_cycle=cycle).delete()
            paa.ensure_reviews(cycle)
            account = PaymentAccount.objects.filter(id=self.items[0].payment_account_id).values_list(
                'group_beneficiary_id', paa.GB_DISTRICT).first()
            review = PaaDistrictReview.objects.filter(payment_cycle=cycle, district_id=account[1]).first()
            if review is None:
                self.skipTest('payee has no district')
            PaaDistrictReview.objects.filter(id=review.id).update(status=PaaReviewStatus.CONFIRMED_WITH_EXCLUSIONS)
            PaaReviewExclusion(review=review, group_beneficiary_id=account[0], reason='test').save(user=self.user)
            ready = self.assert_list_matches_review()[self.payroll_id]['ready']
            PaaReviewExclusion.objects.filter(review=review).delete()
            self.assertLess(ready, self.listed()[self.payroll_id]['ready'])

    def test_queries_do_not_grow_with_payees(self):
        with mock.patch.object(TasafPaymentConfig, 'paa_review_from', None), \
                mock.patch('tasaf_payment.services._ready_resends', return_value={}):
            with CaptureQueriesContext(connection) as queries:
                self.listed()
        self.assertLessEqual(len(queries), 3)

    def test_amount_left_is_the_total_of_payees_not_on_a_paylist(self):
        from django.db.models import Sum
        from payroll.models import BenefitConsumption
        row = self.listed()[self.payroll_id]
        on_paylist = PaylistItem.objects.filter(paylist__payroll_id=self.payroll_id).exclude(
            paylist__status=PaylistStatus.REJECTED_AT_APPROVAL).values('benefit_consumption_id')
        expected = (BenefitConsumption.objects.filter(
            payrollbenefitconsumption__payroll_id=self.payroll_id, payrollbenefitconsumption__is_deleted=False,
            status='ACCEPTED', is_deleted=False).exclude(id__in=on_paylist)
            .aggregate(total=Sum('amount'))['total'])
        self.assertEqual(row['amount_left'], str(expected or 0))

    def test_batch_pre_audit_for_a_window_takes_only_its_households(self):
        from payroll.models import Payroll
        from tasaf_payment.tasks import build_pre_audit_queryset
        cycle_id = Payroll.objects.get(id=self.payroll_id).payment_cycle_id
        if not cycle_id:
            self.skipTest('needs a payroll in a payment window')
        inside = self.items[0].payment_account
        outside = (PaymentAccount.objects.filter(is_deleted=False, verification_status=VerificationStatus.VERIFIED)
                   .exclude(group_beneficiary__group_id__in=[i.payment_account.group_beneficiary.group_id
                                                             for i in self.items]).first())
        ids = [inside.id] + ([outside.id] if outside else [])
        PaymentAccount.objects.filter(id__in=ids).update(pre_audit_status=PreAuditStatus.PENDING)
        picked = set(build_pre_audit_queryset({'payment_cycle_id': str(cycle_id)}).values_list('id', flat=True))
        self.assertIn(inside.id, picked)
        if outside and outside.group_beneficiary.group_id not in self.households_in(cycle_id):
            self.assertNotIn(outside.id, picked)

    def households_in(self, cycle_id):
        from tasaf_payment.window import window_payments
        return set(window_payments(cycle_id).values_list('household', flat=True))

class PayablePairsDbTest(TestCase):
    setUp = PayrollsToGenerateDbTest.setUp

    def bank_item(self):
        item = next((i for i in self.items if i.payment_account.fsp_type == 'BANK'), None)
        if item is None:
            self.skipTest('needs a BANK payee')
        return item

    def benefits(self, item):
        from payroll.models import BenefitConsumption
        return BenefitConsumption.objects.filter(id=item.benefit_consumption_id)

    def paid_from(self, item, fsp_code=None):
        from tasaf_payment.payable import stages
        stage = stages(self.benefits(item), [('BANK', 'BANK')], fsp_code)[0]
        return list(stage.chosen.values_list('_account_id', flat=True)), stage.candidates.count()

    def test_a_member_of_two_households_is_paid_once_from_the_newest_account(self):
        from datetime import timedelta
        from individual.models import GroupIndividual
        item = self.bank_item()
        mine = PaymentAccount.objects.get(id=item.payment_account_id)
        other = eligible_accounts(['BANK']).exclude(group_id=mine.group_id).order_by('id').first()
        if other is None:
            self.skipTest('needs a second payable BANK household')
        GroupIndividual(group_id=other.group_id, individual_id=item.benefit_consumption.individual_id,
                        json_ext={}).save(user=self.user)
        PaymentAccount.objects.filter(id=other.id).update(date_created=mine.date_created + timedelta(days=1))
        self.assertEqual(self.paid_from(item)[0], [other.id])
        PaymentAccount.objects.filter(id=other.id).update(date_created=mine.date_created - timedelta(days=1))
        self.assertEqual(self.paid_from(item)[0], [mine.id])

    def test_another_providers_payee_is_left_for_the_next_channel(self):
        from tasaf_payment.services import fsp_code_of
        item = self.bank_item()
        code = fsp_code_of(item.payment_account.fsp_name, {})
        self.assertEqual(self.paid_from(item, code), ([item.payment_account_id], 1))
        self.assertEqual(self.paid_from(item, 'NO-SUCH-FSP'), ([], 1))

    def test_account_on_another_plans_enrolment_pays_the_household(self):
        from social_protection.models import BenefitPlan, GroupBeneficiary
        item = self.bank_item()
        account = PaymentAccount.objects.select_related('group_beneficiary').get(id=item.payment_account_id)
        other_plan = BenefitPlan.objects.filter(is_deleted=False).exclude(
            id=account.group_beneficiary.benefit_plan_id).first()
        if other_plan is None:
            self.skipTest('needs a second benefit plan')
        other = GroupBeneficiary(group_id=account.group_beneficiary.group_id, benefit_plan=other_plan,
                                 status='ACTIVE', json_ext={})
        other.save(user=self.user)
        account.group_beneficiary = other
        account.save(user=self.user)
        self.assertEqual(account.group_id, other.group_id)
        self.assertEqual(self.paid_from(item)[0], [account.id])
