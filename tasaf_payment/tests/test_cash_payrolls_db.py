"""A payroll paid in cash never becomes a MUSE payment (generation: test_window_signoff_db)."""
from tasaf_payment.tests import test_paa_review_db as paa_base
from tasaf_payment.tests import test_unapplied_resend_db as resend_base

CASH = 'StrategyOfflinePayment'


def set_method(method, **payrolls):
    from payroll.models import Payroll
    Payroll.objects.filter(**payrolls).update(payment_method=method)


class CashReviewDbTest(paa_base.TestCase):
    setUp = paa_base.PaaReviewDbTest.setUp

    def test_cash_is_not_held_for_the_next_window(self):
        from payroll.models import Payroll
        from tasaf_payment import paa
        plans = set(Payroll.objects.filter(payment_cycle=self.cycle, is_deleted=False)
                    .values_list('payment_plan__benefit_plan_id', flat=True)) - {None}
        held = {plan: paa.held_queryset(self.cycle, plan).count() for plan in plans}
        if not any(held.values()):
            self.skipTest('needs a payment waiting for the PAA review')
        set_method(CASH, payment_cycle=self.cycle)
        for plan in plans:
            self.assertEqual(paa.held_queryset(self.cycle, plan).count(), 0)


class CashResendDbTest(resend_base.TestCase):
    setUp_rejection = resend_base.UnappliedResendDbTest.setUp_rejection
    setUp = resend_base.UnappliedResendDbTest.setUp
    unapply = resend_base.UnappliedResendDbTest.unapply
    decide = resend_base.UnappliedResendDbTest.decide
    clear = resend_base.UnappliedResendDbTest.clear
    generate = resend_base.UnappliedResendDbTest.generate

    def test_money_already_sent_through_muse_can_still_be_sent_again(self):
        from tasaf_payment.models import UnappliedAction
        from tasaf_payment.unapplied import resend_preview
        self.unapply(self.item)
        self.decide(self.item, UnappliedAction.REPAY)
        self.clear(self.item)
        set_method(CASH, id=self.paylist.payroll_id)
        row = next(r for r in resend_preview(self.user) if r['payrollId'] == str(self.paylist.payroll_id))
        self.assertIsNone(row['blocked'])
        self.assertIsNotNone(self.generate())
