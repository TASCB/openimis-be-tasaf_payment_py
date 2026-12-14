import json
from collections import Counter
from unittest import mock

from django.db.models import Count, Exists, OuterRef
from django.test import TestCase

from tasaf_payment.muse import inbound as muse_inbound, message as muse_message
from tasaf_payment.models import (
    Paylist, PaylistItem, PaylistItemStatus, PaylistStatus, PaymentDestination, ReturnFeedback,
    ReturnFeedbackType, VerificationStatus,
)
from tasaf_payment.services import (
    notify_payroll_if_all_closed, benefits_on_a_paylist, not_on_a_paylist, paid_elsewhere, unpayable_items,
    withdrawn_awaiting_payment,
)


def rejection(msg_id, status_desc):
    return {'message': {
        'messageHeader': {'msgId': 'muse-test-1', 'sender': 'MUSE', 'receiver': 'TASAFMIS',
                          'createdAt': '2026-10-09T15:13:55', 'messageType': 'BULK_PAYMENT_STATUS'},
        'messageDetails': {'status': 'Rejected', 'orgMsgId': msg_id, 'endToEndId': None,
                           'statusDesc': status_desc, 'orgReferenceNo': 'TP-TEST'}},
        'digitalSignature': 'x'}


class MuseRejectionDbTest(TestCase):
    def setUp(self):
        # Payees whose benefit is on no other paylist: seeded databases reuse benefits across paylists.
        shared = PaylistItem.objects.filter(benefit_consumption_id=OuterRef('benefit_consumption_id'),
                                            is_deleted=False).exclude(id=OuterRef('id'))
        alone = PaylistItem.objects.filter(~Exists(shared), status=PaylistItemStatus.PENDING, is_deleted=False,
                                           benefit_consumption__isnull=False,
                                           payment_account__group_beneficiary__isnull=False)
        self.paylist = (Paylist.objects.filter(is_deleted=False, id__in=alone.values('paylist_id'))
                        .annotate(n=Count('items')).order_by('-n').first())
        if self.paylist is None:
            self.skipTest('no paylist with pending payees in this database')
        Paylist.objects.filter(id=self.paylist.id).update(
            status=PaylistStatus.SUBMITTED, destination=PaymentDestination.MUSE,
            muse_msg_id='TMTESTREJECT0001', muse_batch_reference='TP-TEST', json_ext={})
        self.paylist.refresh_from_db()
        items = list(alone.filter(paylist_id=self.paylist.id).select_related('payment_account'))
        uses = Counter(i.payment_account.account_number for i in items)
        self.items = [i for i in items if uses[i.payment_account.account_number] == 1]
        if len(self.items) < 3:
            self.skipTest('need three payees with distinct accounts')
        self.bad, self.flaky, self.ok = self.items[:3]
        self.desc = (f'MSISDN invalid. for {self.bad.payment_account.account_number}, '
                     f'System internal error. for {self.flaky.payment_account.account_number}, '
                     f'MSISDN invalid. for 255799999999')

    def receive(self, desc=None):
        with self.captureOnCommitCallbacks(execute=False):
            return muse_inbound.handle(rejection('TMTESTREJECT0001', desc or self.desc))

    def test_rejection_withdraws_the_bad_payee_and_keeps_the_rest(self):
        ok, body = self.receive()
        self.assertTrue(ok)
        self.paylist.refresh_from_db()
        self.assertEqual(self.paylist.status, PaylistStatus.REJECTED)

        record = self.paylist.json_ext['muse_rejections'][0]
        self.assertEqual((record['withdrawn'], record['kept'], record['needs_review']), (1, 1, 1))

        bad = PaylistItem.objects.get(id=self.bad.id)
        self.assertEqual(bad.status, PaylistItemStatus.WITHDRAWN)
        self.assertEqual(bad.return_reason, 'MSISDN invalid')
        self.assertEqual(bad.payment_account.verification_status, VerificationStatus.FAILED)
        self.assertTrue(ReturnFeedback.objects.filter(
            paylist_item=bad, feedback_type=ReturnFeedbackType.REJECTED_IN_BATCH, reason_code='DATA').exists())
        self.assertEqual(PaylistItem.objects.get(id=self.flaky.id).status, PaylistItemStatus.PENDING)
        self.assertEqual(PaylistItem.objects.get(id=self.ok.id).status, PaylistItemStatus.PENDING)

    def test_duplicate_end_to_end_id_withdraws_that_payee_to_case_management(self):
        from case_management.models import FollowUpRemark
        e2e = muse_message.end_to_end_id(self.bad)
        account_status = self.bad.payment_account.verification_status
        self.receive(f'A record with end to end id of {e2e} already exist in MUSE')
        record = Paylist.objects.get(id=self.paylist.id).json_ext['muse_rejections'][0]
        self.assertEqual((record['withdrawn'], record['needs_review']), (1, 0))
        self.assertEqual(record['payees'][0]['class'], 'DUPLICATE')
        item = PaylistItem.objects.get(id=self.bad.id)
        self.assertEqual(item.status, PaylistItemStatus.WITHDRAWN)
        self.assertEqual(item.payment_account.verification_status, account_status)
        follow_up = FollowUpRemark.objects.get(paylist_item_id=self.bad.id)
        self.assertIn('already paid', follow_up.remark)
        self.assertEqual(PaylistItem.objects.get(id=self.ok.id).status, PaylistItemStatus.PENDING)

    def test_case_management_gets_a_follow_up(self):
        from case_management.models import FollowUpRemark
        self.receive()
        follow_up = FollowUpRemark.objects.get(paylist_item_id=self.bad.id)
        self.assertEqual((follow_up.category, follow_up.priority, follow_up.status),
                         ('PAYMENT_FAILURE', 'HIGH', 'OPEN'))
        self.assertIn('MSISDN invalid', follow_up.remark)
        record = Paylist.objects.get(id=self.paylist.id).json_ext['muse_rejections'][0]
        self.assertEqual(record['payees'][0]['follow_up'], str(follow_up.id))

    def test_withdrawn_benefit_is_released_and_the_resend_excludes_it(self):
        self.receive()
        on_paylist = set(benefits_on_a_paylist().values_list('benefit_consumption_id', flat=True))
        self.assertNotIn(self.bad.benefit_consumption_id, on_paylist)
        self.assertIn(self.ok.benefit_consumption_id, on_paylist)
        from payroll.models import BenefitConsumption
        free = not_on_a_paylist(BenefitConsumption.objects.filter(
            id__in=[self.bad.benefit_consumption_id, self.ok.benefit_consumption_id]))
        self.assertEqual(list(free.values_list('id', flat=True)), [self.bad.benefit_consumption_id])
        self.assertIn('NOT EXISTS', str(free.query))

        paylist = Paylist.objects.get(id=self.paylist.id)
        sent = {r['payeeAccountNumber'] for r in muse_message.payee_rows(paylist)}
        self.assertNotIn(self.bad.payment_account.account_number, sent)
        self.assertIn(self.ok.payment_account.account_number, sent)
        self.assertFalse(paid_elsewhere(paylist).exists())

    def test_duplicate_verdict_changes_nothing(self):
        self.receive()
        before = Paylist.objects.get(id=self.paylist.id).json_ext
        self.receive()
        self.assertEqual(Paylist.objects.get(id=self.paylist.id).json_ext, before)

    def test_muse_time_is_tanzania_time(self):
        self.receive()
        at = Paylist.objects.get(id=self.paylist.id).muse_status_at
        self.assertEqual(at.replace(tzinfo=None).isoformat(), '2026-10-09T12:13:55')

    def test_inbound_log_keeps_the_whole_message(self):
        from muse_payment_adaptor.models import MuseTransactionLog
        long_desc = ', '.join(f'MSISDN invalid. for 2557000{n:05d}' for n in range(300))
        self.receive(long_desc)
        row = MuseTransactionLog.objects.filter(direction='IN').order_by('-id').first()
        self.assertEqual(json.loads(row.response_body)['message']['messageDetails']['statusDesc'], long_desc)

    def test_submit_refuses_an_account_no_longer_cleared(self):
        self.receive()
        paylist = Paylist.objects.get(id=self.paylist.id)
        account = self.ok.payment_account
        account.verification_status = VerificationStatus.MANUAL
        account.save(username='Admin')
        self.assertIn(self.ok.id, set(unpayable_items(paylist).values_list('id', flat=True)))
        self.assertNotIn(self.bad.id, set(unpayable_items(paylist).values_list('id', flat=True)))

    def test_correction_resolves_the_follow_up(self):
        from case_management.models import FollowUpRemark
        from case_management.services import PaymentChangeService
        from core.models import User
        self.receive()
        others = (Paylist.objects.filter(items__payment_account_id=self.bad.payment_account_id)
                  .exclude(id=self.paylist.id).values('id'))
        Paylist.objects.filter(id__in=others).update(status=PaylistStatus.REJECTED_AT_APPROVAL)
        user = User.objects.filter(username='Admin').first()
        number = '255712345678' if self.bad.payment_account.fsp_type == 'MOBILE' else '0150099988877'
        with mock.patch('case_management.services.CaseManagementConfig.payment_change_requires_approval', False), \
                mock.patch('case_management.services.CaseManagementConfig.enable_payment_change_approval', False), \
                self.captureOnCommitCallbacks(execute=False):
            result = PaymentChangeService(user).update_details(
                self.bad.payment_account_id, {'account_number': number}, reason_code='ACCOUNT_INVALID',
                reason_text='Number corrected after MUSE rejection')
        self.assertTrue(result.get('success'), result)
        follow_up = FollowUpRemark.objects.get(paylist_item_id=self.bad.id)
        self.assertEqual(follow_up.status, 'RESOLVED')

    def test_payroll_is_not_reconciled_while_a_withdrawn_payee_is_unpaid(self):
        if not self.paylist.payroll_id:
            self.skipTest('paylist has no payroll')
        self.receive()
        paylist = Paylist.objects.get(id=self.paylist.id)
        paylist.items.filter(status=PaylistItemStatus.PENDING).update(status=PaylistItemStatus.PROCESSED)
        Paylist.objects.filter(payroll_id=paylist.payroll_id).exclude(id=paylist.id).update(is_deleted=True)
        Paylist.objects.filter(id=paylist.id).update(status=PaylistStatus.CLOSED)
        paylist.refresh_from_db()
        self.assertEqual(list(withdrawn_awaiting_payment(paylist.payroll_id).values_list('id', flat=True)),
                         [self.bad.id])
        last_day, _ = self._release_day()
        with mock.patch('payroll.payments_registry.PaymentMethodStorage.get_chosen_payment_method') as strategy, \
                mock.patch('tasaf_payment.withdrawn_hold.today_eat', return_value=last_day):
            self.assertFalse(notify_payroll_if_all_closed(paylist))
        strategy.assert_not_called()

    def test_withdrawn_payee_paid_on_a_later_paylist_releases_the_payroll(self):
        if not self.paylist.payroll_id:
            self.skipTest('paylist has no payroll')
        self.receive()
        self.assertTrue(withdrawn_awaiting_payment(self.paylist.payroll_id).exists())
        PaylistItem.objects.filter(id=self.ok.id).update(
            benefit_consumption_id=self.bad.benefit_consumption_id, status=PaylistItemStatus.PROCESSED)
        self.assertFalse(withdrawn_awaiting_payment(self.paylist.payroll_id).exists())

    def _release_day(self):
        from tasaf_payment.withdrawn_hold import deadline
        from datetime import timedelta
        item = PaylistItem.objects.get(id=self.bad.id)
        return deadline(self.paylist.payroll, item), deadline(self.paylist.payroll, item) + timedelta(days=1)

    def _only_the_withdrawn_payee_left(self):
        paylist = Paylist.objects.get(id=self.paylist.id)
        paylist.items.filter(status=PaylistItemStatus.PENDING).update(status=PaylistItemStatus.PROCESSED)
        Paylist.objects.filter(payroll_id=paylist.payroll_id).exclude(id=paylist.id).update(is_deleted=True)
        Paylist.objects.filter(id=paylist.id).update(status=PaylistStatus.CLOSED)
        paylist.refresh_from_db()
        return paylist

    def test_hold_lasts_until_the_cut_off_then_lapses(self):
        from case_management.models import FollowUpRemark
        from tasaf_payment.withdrawn_hold import LAPSED_KEY, lapse_expired
        if not self.paylist.payroll_id:
            self.skipTest('paylist has no payroll')
        self.receive()
        last_day, day_after = self._release_day()
        self.assertEqual(lapse_expired(self.paylist.payroll_id, today=last_day), [])
        self.assertTrue(withdrawn_awaiting_payment(self.paylist.payroll_id).exists())
        from tasaf_payment.gql_queries import PaylistGQLType
        hold = PaylistGQLType.resolve_withdrawn_hold(Paylist.objects.get(id=self.paylist.id), None)
        self.assertEqual((hold['withdrawn'], hold['awaiting'], hold['lapsed'], hold['deadline']),
                         (1, 1, 0, last_day.isoformat()))

        with self.captureOnCommitCallbacks(execute=False):
            lapsed = lapse_expired(self.paylist.payroll_id, today=day_after)
        self.assertEqual([i.id for i in lapsed], [self.bad.id])
        item = PaylistItem.objects.get(id=self.bad.id)
        self.assertEqual(item.status, PaylistItemStatus.WITHDRAWN)
        self.assertEqual(item.json_ext[LAPSED_KEY]['deadline'], last_day.isoformat())
        self.assertFalse(withdrawn_awaiting_payment(self.paylist.payroll_id).exists())
        self.assertIn(item.benefit_consumption_id,
                      set(PaylistItem.objects.filter(id=item.id).values_list('benefit_consumption_id', flat=True)))

        hold = PaylistGQLType.resolve_withdrawn_hold(Paylist.objects.get(id=self.paylist.id), None)
        self.assertEqual((hold['awaiting'], hold['lapsed']), (0, 1))
        parent = FollowUpRemark.objects.get(paylist_item_id=self.bad.id)
        self.assertEqual(parent.status, 'ESCALATED')
        self.assertIn('cycle cut-off', FollowUpRemark.objects.get(parent_remark_id=parent.id).remark)

    def test_release_hands_the_payroll_to_reconciliation_after_the_cut_off(self):
        from tasaf_payment.withdrawn_hold import release_expired_holds
        if not self.paylist.payroll_id:
            self.skipTest('paylist has no payroll')
        self.receive()
        self._only_the_withdrawn_payee_left()
        _, day_after = self._release_day()
        with mock.patch('payroll.payments_registry.PaymentMethodStorage.get_chosen_payment_method') as strategy, \
                self.captureOnCommitCallbacks(execute=False):
            planned = release_expired_holds(today=day_after, apply=False)
            self.assertIn(self.paylist.payroll_id, planned)
            self.assertTrue(withdrawn_awaiting_payment(self.paylist.payroll_id).exists())  # dry run
            strategy.assert_not_called()

            release_expired_holds(today=day_after)
        strategy.return_value.acknowledge_of_reponse_view.assert_called_once()

    def test_correction_still_clears_an_escalated_follow_up(self):
        from case_management.models import FollowUpRemark
        from case_management.services import PaymentChangeService
        from core.models import User
        from tasaf_payment.withdrawn_hold import lapse_expired
        if not self.paylist.payroll_id:
            self.skipTest('paylist has no payroll')
        self.receive()
        _, day_after = self._release_day()
        with self.captureOnCommitCallbacks(execute=False):
            lapse_expired(self.paylist.payroll_id, today=day_after)
        others = (Paylist.objects.filter(items__payment_account_id=self.bad.payment_account_id)
                  .exclude(id=self.paylist.id).values('id'))
        Paylist.objects.filter(id__in=others).update(status=PaylistStatus.REJECTED_AT_APPROVAL)
        number = '255712345678' if self.bad.payment_account.fsp_type == 'MOBILE' else '0150099988877'
        with mock.patch('case_management.services.CaseManagementConfig.payment_change_requires_approval', False), \
                mock.patch('case_management.services.CaseManagementConfig.enable_payment_change_approval', False), \
                self.captureOnCommitCallbacks(execute=False):
            PaymentChangeService(User.objects.filter(username='Admin').first()).update_details(
                self.bad.payment_account_id, {'account_number': number}, reason_code='ACCOUNT_INVALID',
                reason_text='Number corrected after the cut-off')
        self.assertEqual(FollowUpRemark.objects.get(paylist_item_id=self.bad.id, parent_remark__isnull=True).status,
                         'RESOLVED')


class UnappliedRepaymentDbTest(TestCase):
    setUp = MuseRejectionDbTest.setUp

    def unapply(self, item):
        from tasaf_payment.services import unapply_item
        with self.captureOnCommitCallbacks(execute=False):
            unapply_item(PaylistItem.objects.get(id=item.id), 'U02', 'Account closed')
        return PaylistItem.objects.get(id=item.id)

    def decide(self, item, action):
        from core.models import User
        from tasaf_payment.returned import decide_unapplied
        with self.captureOnCommitCallbacks(execute=False):
            decide_unapplied(User.objects.filter(username='Admin').first(), item.uuid, action, 'test')
        return PaylistItem.objects.get(id=item.id)

    def released(self, item):
        return item.benefit_consumption_id not in set(
            benefits_on_a_paylist().values_list('benefit_consumption_id', flat=True))

    def user(self):
        from core.models import User
        return User.objects.filter(username='Admin').first()

    def clear(self, item):
        from tasaf_payment.models import PaymentAccount, PreAuditStatus
        PaymentAccount.objects.filter(id=item.payment_account_id).update(
            verification_status=VerificationStatus.VERIFIED, pre_audit_status=PreAuditStatus.PASSED)

    def test_unapplied_payee_waits_for_the_pct(self):
        from case_management.models import FollowUpRemark
        from tasaf_payment.returned import AWAITING_ACTION, resolution_of, suggested_action
        before = self.bad.payment_account.verification_status
        item = self.unapply(self.bad)
        self.assertEqual(item.status, PaylistItemStatus.UNAPPLIED)
        self.assertEqual(resolution_of(item), AWAITING_ACTION)
        self.assertEqual(suggested_action(item), 'CASE')
        self.assertEqual(item.payment_account.verification_status, before)
        self.assertFalse(FollowUpRemark.objects.filter(paylist_item_id=item.id).exists())
        self.assertFalse(self.released(item))
        if self.paylist.payroll_id:
            self.assertIn(item.id, list(withdrawn_awaiting_payment(self.paylist.payroll_id).values_list('id', flat=True)))

    def test_send_to_case_fails_the_account_and_opens_a_follow_up(self):
        from case_management.models import FollowUpRemark
        from tasaf_payment.returned import IN_CORRECTION, resolution_of
        item = self.decide(self.unapply(self.bad), 'CASE')
        self.assertEqual(item.payment_account.verification_status, VerificationStatus.FAILED)
        self.assertEqual(item.payment_account.json_ext['muse_unapplied']['class'], 'UNAPPLIED')
        follow_up = FollowUpRemark.objects.get(paylist_item_id=item.id)
        self.assertEqual(str(follow_up.id), item.json_ext['follow_up_id'])
        self.assertIn('unapplied', follow_up.remark)
        self.assertEqual(resolution_of(item), IN_CORRECTION)
        self.assertTrue(self.released(item))

    def test_repay_keeps_the_account_and_releases_the_benefit(self):
        from tasaf_payment.returned import REPAYING, resolution_of
        self.clear(self.bad)
        item = self.decide(self.unapply(self.bad), 'REPAY')
        self.assertEqual(item.payment_account.verification_status, VerificationStatus.VERIFIED)
        self.assertEqual(item.json_ext['unapplied_action']['action'], 'REPAY')
        self.assertEqual(resolution_of(item), REPAYING)
        self.assertTrue(self.released(item))

    def test_repay_is_refused_for_an_account_not_cleared(self):
        from tasaf_payment.models import PaymentAccount
        from tasaf_payment.returned import UnappliedDecisionError
        item = self.unapply(self.bad)
        PaymentAccount.objects.filter(id=item.payment_account_id).update(verification_status=VerificationStatus.FAILED)
        with self.assertRaises(UnappliedDecisionError):
            self.decide(item, 'REPAY')

    def test_withdraw_keeps_the_benefit_and_restarts_verification_only(self):
        from tasaf_payment.returned import UNAPPLIED_WITHDRAWN, resolution_of, resolution_q
        pre_audit = PaylistItem.objects.get(id=self.bad.id).payment_account.pre_audit_status
        item = self.decide(self.unapply(self.bad), 'WITHDRAW')
        self.assertEqual(resolution_of(item), UNAPPLIED_WITHDRAWN)
        self.assertTrue(PaylistItem.objects.filter(resolution_q(UNAPPLIED_WITHDRAWN), id=item.id).exists())
        self.assertEqual(item.payment_account.verification_status, VerificationStatus.PENDING)
        self.assertEqual(item.payment_account.pre_audit_status, pre_audit)
        self.assertTrue(self.released(item))

    def test_a_decision_is_taken_once(self):
        from tasaf_payment.returned import UnappliedDecisionError
        item = self.decide(self.unapply(self.bad), 'WITHDRAW')
        with self.assertRaises(UnappliedDecisionError):
            self.decide(item, 'CASE')

    def test_resolution_filter_matches_each_item(self):
        from tasaf_payment.returned import RESOLUTIONS, resolution_of, resolution_q
        self.clear(self.flaky)
        items = [self.unapply(self.bad), self.decide(self.unapply(self.flaky), 'REPAY'),
                 self.decide(self.unapply(self.ok), 'WITHDRAW')]
        if len(self.items) > 3:
            withdrawn_in_batch = self.items[3]
            PaylistItem.objects.filter(id=withdrawn_in_batch.id).update(
                status=PaylistItemStatus.WITHDRAWN, json_ext={'withdrawn_at': '2026-10-28T00:00:00+00:00'})
            items.append(PaylistItem.objects.get(id=withdrawn_in_batch.id))
        for item in items:
            matches = [r for r in RESOLUTIONS if PaylistItem.objects.filter(resolution_q(r), id=item.id).exists()]
            self.assertEqual(matches, [resolution_of(item)])

    def test_note_required_to_withdraw_or_to_differ_from_the_suggestion(self):
        from tasaf_payment.returned import UnappliedDecisionError, decide_unapplied
        item = self.unapply(self.bad)
        for action in ('WITHDRAW', 'REPAY'):
            with self.assertRaises(UnappliedDecisionError):
                decide_unapplied(self.user(), item.uuid, action, '')
        self.clear(self.bad)
        with self.assertRaises(UnappliedDecisionError):
            decide_unapplied(self.user(), item.uuid, 'REPAY', '')
        decide_unapplied(self.user(), item.uuid, 'CASE', '')

    def test_repay_for_an_account_problem_needs_a_pct_manager(self):
        from unittest import mock
        from tasaf_payment.returned import UnappliedDecisionError
        self.clear(self.bad)
        item = self.unapply(self.bad)
        with mock.patch.object(type(self.user()), 'has_perms', return_value=False):
            with self.assertRaises(UnappliedDecisionError):
                self.decide(item, 'REPAY')
        self.assertEqual(self.decide(item, 'REPAY').json_ext['unapplied_action']['action'], 'REPAY')

    def test_repay_refused_after_the_return_limit(self):
        from tasaf_payment.returned import UnappliedDecisionError
        self.clear(self.bad)
        item = self.unapply(self.bad)
        PaylistItem.objects.filter(id=self.ok.id).update(
            status=PaylistItemStatus.UNAPPLIED, benefit_consumption_id=item.benefit_consumption_id,
            json_ext={'unapplied_action': {'action': 'REPAY'}})
        with self.assertRaises(UnappliedDecisionError):
            self.decide(item, 'REPAY')

    def test_resend_preview_waits_for_the_account_then_is_ready(self):
        from tasaf_payment.unapplied import resend_preview
        item = self.decide(self.unapply(self.bad), 'CASE')

        def row():
            rows = [r for r in resend_preview(self.user()) if r['payrollId'] == str(item.paylist.payroll_id)]
            return rows[0] if rows else None
        self.assertEqual((row()['waitingAccount'], row()['ready']), (1, 0))
        self.clear(self.bad)
        self.assertEqual((row()['waitingAccount'], row()['ready']), (0, 1))

    def test_reconciliation_adds_up(self):
        from tasaf_payment.reports import unapplied_summary
        from tasaf_payment.returned import RECONCILIATION_PARTS, reconciliation
        self.clear(self.flaky)
        self.decide(self.unapply(self.bad), 'CASE')
        self.decide(self.unapply(self.flaky), 'REPAY')
        self.decide(self.unapply(self.ok), 'WITHDRAW')
        report = reconciliation(payment_cycle_id=self.paylist.payment_cycle_id)
        self.assertEqual(report['unexplained'], {'count': 0, 'amount': 0})
        self.assertEqual(report['totals']['returned']['count'], 3)
        for row in report['providers']:
            parts = sum(row[key]['count'] for key, _ in RECONCILIATION_PARTS[1:])
            self.assertEqual(row['returned']['count'], parts)
        summary = unapplied_summary(payment_cycle_id=self.paylist.payment_cycle_id)['total']
        self.assertEqual(summary['count'], report['totals']['returned']['count'])

    def test_reconciliation_finds_a_paylist_by_its_payroll_cycle(self):
        from tasaf_payment.returned import reconciliation
        cycle = self.paylist.payroll.payment_cycle_id
        if not cycle:
            self.skipTest('fixture payroll has no payment cycle')
        self.unapply(self.bad)
        type(self.paylist).objects.filter(id=self.paylist.id).update(payment_cycle=None)
        self.assertEqual(reconciliation(payment_cycle_id=cycle)['totals']['returned']['count'], 1)

    def test_undecided_payment_is_reminded_once(self):
        from tasaf_payment.returned import remind_overdue
        item = self.unapply(self.bad)
        PaylistItem.objects.filter(id=item.id).update(
            json_ext={**(item.json_ext or {}), 'returned_at': '2026-01-01T00:00:00+00:00'})
        with mock.patch('tasaf_payment.events.emit_muse_event') as emit, \
                self.captureOnCommitCallbacks(execute=False):
            self.assertTrue(remind_overdue(7, apply=True))
            self.assertEqual(remind_overdue(7, apply=True), [])
        self.assertIn('unapplied_reminded_at', PaylistItem.objects.get(id=item.id).json_ext)
        self.assertIn((item.paylist, 'unapplied_overdue'), [c.args[:2] for c in emit.call_args_list])

    def test_unstamped_unapplied_item_also_waits(self):
        from tasaf_payment.returned import AWAITING_ACTION, resolution_of
        PaylistItem.objects.filter(id=self.bad.id).update(status=PaylistItemStatus.UNAPPLIED, json_ext={})
        item = PaylistItem.objects.get(id=self.bad.id)
        self.assertEqual(resolution_of(item), AWAITING_ACTION)
        self.assertFalse(self.released(item))

