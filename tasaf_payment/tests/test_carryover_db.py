from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.db.models import Count
from django.test import SimpleTestCase, TestCase

from tasaf_payment.carryover import (
    CARRIED_KEY, SUSPEND_REASON, mark_carried, suspend_if_withdrawn_twice, uncollected_by_beneficiary,
    withdrawn_twice,
)
from tasaf_payment.compliance import assess
from tasaf_payment.models import (
    UNAPPLIED_ACTION_KEY, Paylist, PaylistItem, PaylistItemStatus as Item, PreAuditStatus, UnappliedAction,
    VerificationStatus,
)


def withdrawn(action=UnappliedAction.WITHDRAW):
    return {UNAPPLIED_ACTION_KEY: {'action': action, 'by': 'Admin'}}


class UncollectedLineTest(SimpleTestCase):
    def test_line_outside_the_cap_and_benefit_total(self):
        from calcrule_pct_payment.calculation_rule import PctPaymentCalculationRule as Rule
        breakdown = {'base_amount': 14000, 'raw_total': 60000, 'capped_total': 50000}
        carry = {'amount': Decimal('22000'), 'from': [{'item': 'x', 'cycle': 'C1', 'amount': 22000.0}]}
        self.assertTrue(Rule.add_uncollected(breakdown, carry))
        self.assertEqual((breakdown['uncollected_amount'], breakdown['benefit_total']), (22000, 72000))
        split = Rule.benefit_breakdown({'pct_breakdown': breakdown})
        self.assertEqual(split['lines'][-1]['code'], 'UNCOLLECTED')
        self.assertEqual((split['components_total'], split['benefit_total']), (Decimal('82000'), Decimal('72000')))

    def test_nothing_to_carry_changes_nothing(self):
        from calcrule_pct_payment.calculation_rule import PctPaymentCalculationRule as Rule
        breakdown = {'raw_total': 14000, 'capped_total': 14000}
        self.assertFalse(Rule.add_uncollected(breakdown, None))
        self.assertNotIn('benefit_total', breakdown)
        self.assertNotIn('UNCOLLECTED', [line['code'] for line in Rule.benefit_breakdown(
            {'pct_breakdown': breakdown})['lines']])

    def test_compliance_does_not_count_the_carried_amount_as_overpaid(self):
        with mock.patch('tasaf_payment.compliance.expected', return_value={'total': Decimal('14000')}):
            result = assess({'uncollected_amount': 6000, 'capped_total': 14000}, Decimal('20000'), {})
        self.assertEqual(result['variance'], Decimal('0'))


class CarryOverDbTest(TestCase):
    def setUp(self):
        from core.models import User
        from payment_cycle.models import PaymentCycle
        from payroll.models import Payroll

        self.user = User.objects.filter(username='Admin').first()
        self.paylist = (Paylist.objects.filter(is_deleted=False, payroll__payment_cycle__isnull=False,
                                               payroll__payment_plan__isnull=False,
                                               items__payment_account__group_beneficiary__isnull=False)
                        .annotate(n=Count('items')).filter(n__gte=2).order_by('n', 'id').first())
        if self.paylist is None or self.user is None:
            self.skipTest('needs a paylist with a payroll, cycle and plan, and the Admin user')
        old = self.paylist.payroll
        self.plan = old.payment_plan
        self.previous = old.payment_cycle
        self.cycle = PaymentCycle(code='TEST-NEXT', start_date=self.previous.start_date + timedelta(days=1),
                                  end_date=self.previous.end_date + timedelta(days=60))
        self.cycle.save(user=self.user)
        self.payroll = Payroll(name='TEST next cycle', payment_plan=self.plan, payment_cycle=self.cycle)
        self.payroll.save(user=self.user)
        self.item = (self.paylist.items.filter(is_deleted=False, payment_account__group_beneficiary__isnull=False,
                                               benefit_consumption__isnull=False)
                     .select_related('benefit_consumption', 'payment_account').order_by('id').first())
        PaylistItem.objects.filter(id=self.item.id).update(status=Item.UNAPPLIED, json_ext=withdrawn())
        self.item.refresh_from_db()
        self.beneficiary = self.item.payment_account.group_beneficiary_id

    def carry(self, payroll=None):
        return uncollected_by_beneficiary(self.cycle, self.plan.benefit_plan_id, payroll or self.payroll)

    def test_withdrawn_unpaid_payment_is_carried_with_its_own_entitlement(self):
        row = self.carry()[self.beneficiary]
        self.assertEqual(row['amount'], Decimal(str(self.item.benefit_consumption.amount)))
        self.assertEqual(row['from'][0]['item'], str(self.item.uuid))
        self.assertEqual(row['from'][0]['cycle'], self.previous.code)

    def test_only_withdrawn_payments_are_carried(self):
        PaylistItem.objects.filter(id=self.item.id).update(json_ext=withdrawn(UnappliedAction.REPAY))
        self.assertNotIn(self.beneficiary, self.carry())

    def test_carried_once_and_its_old_benefit_is_blocked(self):
        from payroll.models import Payroll, PayrollStatus
        from tasaf_payment.services import benefits_on_a_paylist

        mark_carried([self.carry()[self.beneficiary]], self.payroll, self.cycle)
        self.item.refresh_from_db()
        self.assertEqual(self.item.json_ext[CARRIED_KEY]['payroll'], str(self.payroll.id))
        self.assertTrue(benefits_on_a_paylist().filter(
            benefit_consumption_id=self.item.benefit_consumption_id).exists())
        other = Payroll(name='TEST other', payment_plan=self.plan, payment_cycle=self.cycle)
        other.save(user=self.user)
        self.assertNotIn(self.beneficiary, self.carry(other))
        Payroll.objects.filter(id=self.payroll.id).update(status=PayrollStatus.REJECTED)
        self.assertIn(self.beneficiary, self.carry(other))

    def test_an_amount_it_carried_in_is_not_carried_again(self):
        from payroll.models import BenefitConsumption
        benefit = self.item.benefit_consumption
        ext = {**(benefit.json_ext or {}), 'pct_breakdown': {
            **((benefit.json_ext or {}).get('pct_breakdown') or {}), 'uncollected_amount': float(benefit.amount)}}
        BenefitConsumption.objects.filter(id=benefit.id).update(json_ext=ext)
        self.assertNotIn(self.beneficiary, self.carry())

    def next_cycle_item(self):
        paylist = Paylist.objects.get(id=self.paylist.id)
        paylist.id, paylist.payroll, paylist.muse_batch_reference = None, self.payroll, 'TP-TEST-NEXT'
        paylist.save(user=self.user)
        item = PaylistItem.objects.get(id=self.item.id)
        item.id, item.paylist = None, paylist
        item.save(user=self.user)
        return PaylistItem.objects.select_related('paylist__payroll', 'payment_account').get(id=item.id)

    def test_withdrawn_in_two_cycles_in_a_row_suspends_the_household(self):
        from case_management.models import HouseholdDeactivation
        from social_protection.models import GroupBeneficiary

        item = self.next_cycle_item()
        self.assertTrue(withdrawn_twice(item))
        result = suspend_if_withdrawn_twice(item, self.user)
        self.assertTrue(result and result.get('success'), result)
        self.assertEqual(GroupBeneficiary.objects.get(id=self.beneficiary).status, 'SUSPENDED')
        record = HouseholdDeactivation.objects.filter(group_beneficiary_id=self.beneficiary).latest('date_created')
        self.assertEqual((record.reason_code, record.mode), (SUSPEND_REASON, 'TEMPORARY'))

    def test_one_withdrawn_cycle_does_not_suspend(self):
        PaylistItem.objects.filter(id=self.item.id).update(json_ext=withdrawn(UnappliedAction.REPAY))
        item = self.next_cycle_item()
        self.assertFalse(withdrawn_twice(item))
        self.assertIsNone(suspend_if_withdrawn_twice(item, self.user))

    def test_withdraw_needs_verification_again_but_keeps_the_pre_audit(self):
        from tasaf_payment.models import PaymentAccount
        from tasaf_payment.returned import decide_unapplied, in_unapplied_flow

        PaylistItem.objects.filter(id=self.item.id).update(json_ext={})
        PaymentAccount.objects.filter(id=self.item.payment_account_id).update(
            verification_status=VerificationStatus.VERIFIED, pre_audit_status=PreAuditStatus.PASSED)
        with mock.patch('tasaf_payment.carryover.suspend_if_withdrawn_twice'):
            decide_unapplied(self.user, self.item.uuid, UnappliedAction.WITHDRAW, note='wrong network')
        account = PaymentAccount.objects.get(id=self.item.payment_account_id)
        self.assertEqual((account.verification_status, account.pre_audit_status),
                         (VerificationStatus.PENDING, PreAuditStatus.PASSED))
        self.assertTrue(in_unapplied_flow(account))

    def test_next_cycle_calculation_adds_the_uncollected_line(self):
        from calcrule_pct_payment.calculation_rule import PctPaymentCalculationRule as Rule
        from payroll.models import BenefitConsumption, PayrollBenefitConsumption
        from social_protection.models import GroupBeneficiary

        Rule.calculate(self.plan, payroll=self.payroll, user_id=self.user.id, payment_cycle=self.cycle,
                       start_date=self.cycle.start_date, end_date=self.cycle.end_date,
                       beneficiaries_queryset=GroupBeneficiary.objects.filter(id=self.beneficiary))
        benefit = BenefitConsumption.objects.get(id__in=PayrollBenefitConsumption.objects.filter(
            payroll=self.payroll, is_deleted=False).values('benefit_id'))
        breakdown = benefit.json_ext['pct_breakdown']
        carried = Decimal(str(self.item.benefit_consumption.amount))
        self.assertEqual(Decimal(str(breakdown['uncollected_amount'])), carried)
        self.assertEqual(Decimal(str(benefit.amount)), Decimal(str(breakdown['capped_total'])) + carried)
        self.item.refresh_from_db()
        self.assertEqual(self.item.json_ext[CARRIED_KEY]['payroll'], str(self.payroll.id))

    def test_a_withdrawal_in_another_benefit_plan_is_not_carried(self):
        self.assertNotIn(self.beneficiary, uncollected_by_beneficiary(self.cycle, None, self.payroll))
