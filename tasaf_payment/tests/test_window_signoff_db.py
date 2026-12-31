from tasaf_payment.models import (Disbursement, DisbursementStatus, PaylistItem, PaylistStatus, PaymentAccount,
                                  VerificationStatus)
from tasaf_payment.tests import test_disbursement_db as base
from tasaf_payment.window_signoff import (DROPPED, HELD, KIND_KEY, MAIN, WindowSignoffService, awaiting_release,
                                          next_kind, summary, window_payrolls,
                                          windows_to_sign)

CASH_METHOD = 'StrategyOfflinePayment'


class WindowSignoffDbTest(base.DisbursementFixture):
    """One sign-off per payment window, holds by the auditor or DFA, and the Disbursement Manager's release."""

    def setUp(self):
        super().setUp()
        from payment_cycle.models import PaymentCycle
        from payroll.models import Payroll
        cycle = PaymentCycle.objects.filter(is_deleted=False).order_by('-start_date').first()
        if cycle is None:
            self.skipTest('needs a payment cycle')
        self.cycle_id = cycle.id
        # The PAA review has its own tests; here every district counts as confirmed.
        from unittest import mock
        from tasaf_payment.apps import TasafPaymentConfig
        patcher = mock.patch.object(TasafPaymentConfig, 'paa_review_from', None)
        patcher.start()
        self.addCleanup(patcher.stop)
        # This window holds only the test payroll.
        Payroll.objects.filter(payment_cycle_id=cycle.id).exclude(id=self.payroll_id).update(status='REJECTED')
        Payroll.objects.filter(id=self.payroll_id).update(payment_cycle_id=cycle.id)

    def submit(self):
        with self.captureOnCommitCallbacks(execute=False):
            result = WindowSignoffService(self.maker).prepare(self.cycle_id)
        self.assertTrue(result['success'], result.get('error'))
        return Disbursement.objects.get(id=result['disbursement_id'])

    def sign_all(self, disbursement, release=True):
        for user in (self.auditor, self.dp, self.ed, self.dfa) + ((self.releaser,) if release else ()):
            with self.captureOnCommitCallbacks(execute=False):
                self.assertTrue(self.sign(user, disbursement)['success'])

    def release(self, disbursement):
        with self.captureOnCommitCallbacks(execute=False):
            result = WindowSignoffService(self.releaser).release(disbursement.id)
        disbursement.refresh_from_db()
        return result

    def test_the_window_is_one_signoff_of_its_payrolls(self):
        from tasaf_payment.services import ALL_BATCH_TYPES, PaylistService
        preview = PaylistService(self.maker).preview_generation([self.payroll_id], ALL_BATCH_TYPES)
        disbursement = self.submit()
        self.assertIsNone(disbursement.payroll_id)
        self.assertEqual(disbursement.json_ext[KIND_KEY], MAIN)
        self.assertEqual(disbursement.status, DisbursementStatus.PENDING_APPROVAL)
        items = PaylistItem.objects.filter(paylist__disbursement=disbursement, is_deleted=False)
        self.assertEqual(items.count(), preview['included'])
        self.assertEqual(set(disbursement.paylists.values_list('payroll_id', flat=True)), {self.payroll_id})

    def set_method(self, method):
        from payroll.models import Payroll
        Payroll.objects.filter(id=self.payroll_id).update(payment_method=method)

    def cash_listed(self):
        from tasaf_payment.services import PaylistService
        service = PaylistService(self.maker)
        return [{p['id'] for p in rows} for rows in (service.payrolls_to_generate(),
                                                     service.payrolls_with_payees_left())]

    def test_only_cash_is_left_out(self):
        for method in ('StrategyMusePayment', None):
            self.set_method(method)
            self.assertIn(self.payroll_id, window_payrolls(self.cycle_id), method)
            for rows in self.cash_listed():
                self.assertIn(str(self.payroll_id), rows, method)

    def test_cash_is_not_offered_for_a_disbursement(self):
        self.set_method(CASH_METHOD)
        self.assertEqual(window_payrolls(self.cycle_id), [])
        for rows in self.cash_listed():
            self.assertNotIn(str(self.payroll_id), rows)
        for counts in (True, False):
            self.assertNotIn(str(self.cycle_id), {w['payment_cycle_id'] for w in windows_to_sign(self.maker, counts)})

    def test_cash_cannot_be_generated_or_previewed(self):
        from tasaf_payment.models import Paylist
        from tasaf_payment.services import ALL_BATCH_TYPES, PaylistService
        self.set_method(CASH_METHOD)
        before = Paylist.objects.count()
        self.assertFalse(WindowSignoffService(self.maker).prepare(self.cycle_id)['success'])
        for result in (PaylistService(self.maker).generate_sync(self.payroll_id, 'BANK'),
                       PaylistService(self.maker).preview_generation(self.payroll_id, ALL_BATCH_TYPES)):
            self.assertEqual(result, {'success': False, 'error': 'tasaf_payment.error.payroll_paid_in_cash'})
        self.assertEqual(Paylist.objects.count(), before)

    def test_one_open_signoff_and_one_topup_per_window(self):
        self.submit()
        self.assertEqual(next_kind(self.cycle_id), (None, 'tasaf_payment.error.window_signoff_open'))
        Disbursement.objects.filter(payment_cycle_id=self.cycle_id, json_ext__has_key=KIND_KEY).update(
            status=DisbursementStatus.RELEASED)
        self.assertEqual(next_kind(self.cycle_id), ('TOPUP', None))
        Disbursement(code='DSB-TEST-TOPUP', payment_cycle_id=self.cycle_id, status=DisbursementStatus.RELEASED,
                     json_ext={KIND_KEY: 'TOPUP'}).save(username='Admin')
        self.assertEqual(next_kind(self.cycle_id), (None, 'tasaf_payment.error.window_topups_used'))

    def test_the_quick_list_has_the_same_windows_without_counts(self):
        def listed(counts):
            return {w['payment_cycle_id']: w for w in windows_to_sign(self.maker, counts)}
        full, quick = listed(True), listed(False)
        self.assertIn(str(self.cycle_id), full)
        self.assertEqual(set(full), set(quick))
        for cycle_id, window in quick.items():
            self.assertIsNone(window['ready'])
            self.assertEqual((window['next'], window['blocked'], window['end_date']),
                             (full[cycle_id]['next'], full[cycle_id]['blocked'], full[cycle_id]['end_date']))
        self.submit()
        full, quick = listed(True), listed(False)
        self.assertEqual(set(full), set(quick))
        if str(self.cycle_id) in quick:  # payees not ready stay behind, and the open sign-off blocks the window
            self.assertEqual(quick[str(self.cycle_id)]['blocked'], 'tasaf_payment.error.window_signoff_open')
            self.assertEqual(full[str(self.cycle_id)]['ready'], 0)

    def test_a_running_submission_blocks_the_window_and_clears_when_done(self):
        from django.core.cache import cache
        from tasaf_payment.window_signoff import SUBMITTING
        key = SUBMITTING.format(self.cycle_id)
        cache.set(key, 'someone', 60)
        self.addCleanup(cache.delete, key)
        result = WindowSignoffService(self.maker).prepare(self.cycle_id)
        self.assertEqual(result['error'], 'tasaf_payment.error.window_submission_running')
        listed = {w['payment_cycle_id']: w for w in windows_to_sign(self.maker, False)}
        self.assertEqual(listed[str(self.cycle_id)]['blocked'], 'tasaf_payment.error.window_submission_running')
        cache.delete(key)
        self.submit()
        self.assertIsNone(cache.get(key))

    def test_generate_by_payroll_is_replaced_by_the_window(self):
        from tasaf_payment.services import ALL_BATCH_TYPES, PaylistService
        result = PaylistService(self.maker).generate(self.payroll_id, ALL_BATCH_TYPES)
        self.assertEqual(result['error'], 'tasaf_payment.error.generate_by_window')

    def test_release_drops_payees_no_longer_eligible_and_never_replaces_them(self):
        disbursement = self.submit()
        self.sign_all(disbursement, release=False)
        item = PaylistItem.objects.filter(paylist__disbursement=disbursement, is_deleted=False).first()
        signed = PaylistItem.objects.filter(paylist__disbursement=disbursement, is_deleted=False).count()
        PaymentAccount.objects.filter(id=item.payment_account_id).update(verification_status=VerificationStatus.FAILED)
        with self.captureOnCommitCallbacks(execute=False):
            self.assertTrue(self.sign(self.releaser, disbursement)['success'])
        self.assertNotIn(str(disbursement.id), [r['id'] for r in awaiting_release()])
        same_account = PaylistItem.objects.filter(paylist__disbursement=disbursement,
                                                  payment_account_id=item.payment_account_id)
        self.assertFalse(same_account.filter(is_deleted=False).exists())
        self.assertTrue(same_account.filter(json_ext__has_key=DROPPED).exists())
        self.assertEqual(disbursement.status, DisbursementStatus.RELEASED)
        live = PaylistItem.objects.filter(paylist__disbursement=disbursement, is_deleted=False).count()
        self.assertEqual(live + same_account.count(), signed)
        self.assertNotIn(PaylistStatus.PENDING_APPROVAL, set(disbursement.paylists.values_list('status', flat=True)))
        row = next(r for r in summary(self.cycle_id) if r['id'] == str(disbursement.id))
        self.assertEqual(row['dropped']['payees'] + row['waiting_submit']['payees'], signed)

    def test_release_needs_all_four_signatures(self):
        disbursement = self.submit()
        self.sign(self.auditor, disbursement)
        self.assertEqual(self.release(disbursement)['error'], 'tasaf_payment.error.disbursement_not_signed')

    def test_a_signoff_requested_before_the_release_step_is_released_from_the_paylists_page(self):
        self.use_flow(release_step=False)
        disbursement = self.submit()
        self.sign_all(disbursement, release=False)
        self.assertIn(str(disbursement.id), [r['id'] for r in awaiting_release()])
        self.assertTrue(self.release(disbursement)['success'])
        self.assertEqual(disbursement.status, DisbursementStatus.RELEASED)
        self.assertNotIn(str(disbursement.id), [r['id'] for r in awaiting_release()])

    def test_whoever_released_the_batches_cannot_submit_them(self):
        from tasaf_payment.services import PaylistService
        disbursement = self.submit()
        self.sign_all(disbursement)
        paylist = disbursement.paylists.filter(status=PaylistStatus.APPROVED).first()
        result = PaylistService(self.releaser).submit(str(paylist.uuid))
        self.assertEqual(result['error'], 'tasaf_payment.error.releaser_cannot_submit')

    def household(self, disbursement):
        return (PaylistItem.objects.filter(paylist__disbursement=disbursement, is_deleted=False)
                .values_list('payment_account__group_beneficiary__group__code', flat=True).first())

    def test_the_auditor_holds_a_household_which_is_freed_for_the_topup(self):
        from tasaf_payment.services import not_on_a_paylist
        from payroll.models import BenefitConsumption
        disbursement = self.submit()
        hhid = self.household(disbursement)
        if PaylistItem.objects.filter(paylist__disbursement=disbursement, is_deleted=False).count() < 2:
            self.skipTest('needs two payees')
        result = WindowSignoffService(self.auditor).hold(disbursement.id, hhids=[hhid], reason='duplicate check')
        self.assertTrue(result['success'], result.get('error'))
        held = PaylistItem.objects.filter(paylist__disbursement=disbursement, json_ext__has_key=HELD)
        self.assertEqual(held.count(), result['held'])
        self.assertFalse(held.filter(is_deleted=False).exists())
        freed = not_on_a_paylist(BenefitConsumption.objects.filter(id__in=held.values('benefit_consumption_id')))
        self.assertEqual(freed.count(), held.count())
        self.assertEqual(disbursement.__class__.objects.get(id=disbursement.id).json_ext['holds'][0]['reason'],
                         'duplicate check')

    def test_only_the_auditor_and_dfa_steps_may_hold(self):
        disbursement = self.submit()
        hhid = self.household(disbursement)
        refused = WindowSignoffService(self.dp).hold(disbursement.id, hhids=[hhid], reason='x')
        self.assertEqual(refused['error'], 'tasaf_payment.error.hold_not_your_step')
        self.sign(self.auditor, disbursement)
        at_dp = WindowSignoffService(self.dp).hold(disbursement.id, hhids=[hhid], reason='x')
        self.assertEqual(at_dp['error'], 'tasaf_payment.error.hold_not_allowed_at_step')

    def test_holding_every_payee_is_refused(self):
        disbursement = self.submit()
        everyone = list(PaylistItem.objects.filter(paylist__disbursement=disbursement, is_deleted=False)
                        .values_list('payment_account__group_beneficiary__group__code', flat=True).distinct())
        result = WindowSignoffService(self.auditor).hold(disbursement.id, hhids=everyone, reason='x')
        self.assertEqual(result['error'], 'tasaf_payment.error.hold_everything')
