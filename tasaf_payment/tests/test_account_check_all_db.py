from contextlib import ExitStack
from unittest import mock

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from tasaf_payment import account_check
from tasaf_payment.apps import TasafPaymentConfig
from tasaf_payment.models import (
    AccountCheckJob, AccountCheckResult, AccountCheckSource, AccountCheckStatus, GepgVerificationRequest,
    PaymentAccount,
)


class CheckAllAccountsDbTest(TestCase):

    def setUp(self):
        from core.models import User
        self.user = User.objects.filter(username='Admin').first()
        self.accounts = PaymentAccount.objects.filter(is_deleted=False).count()
        if not self.user or self.accounts < 10:
            self.skipTest('needs Admin and at least 10 payment accounts')

    def patched(self, sent=None):
        stack = ExitStack()
        stack.enter_context(mock.patch.object(account_check, 'channel', return_value='GEPG'))
        stack.enter_context(mock.patch('tasaf_payment.gepg.sender.blocked', return_value=None))
        stack.enter_context(mock.patch('tasaf_payment.gepg.sender.GepgVerificationSender.send',
                                       side_effect=lambda request: sent.append(request.item_count) if sent is not None
                                       else None))
        stack.enter_context(mock.patch('tasaf_payment.tasks.check_all_accounts_task.delay',
                                       side_effect=RuntimeError('no broker')))
        stack.enter_context(self.captureOnCommitCallbacks(execute=False))
        return stack

    def run_check(self, sent=None):
        with self.patched(sent):
            account_check.queue_check_all(self.user)
        return AccountCheckJob.objects.filter(source=AccountCheckSource.ALL_ACCOUNTS).latest('created_at')

    def test_one_row_per_live_account_and_no_account_changes(self):
        before = list(PaymentAccount.objects.order_by('id').values_list('id', 'verification_status', 'date_updated'))
        job = self.run_check()
        self.assertEqual(job.row_count, self.accounts)
        self.assertEqual(job.rows.count(), self.accounts)
        self.assertEqual(job.status, AccountCheckStatus.SENT)
        requests = GepgVerificationRequest.objects.filter(check_job=job)
        self.assertEqual(sum(r.item_count for r in requests), job.valid_count)
        self.assertFalse(requests.filter(items__payment_account__isnull=False).exists())
        self.assertEqual(before, list(PaymentAccount.objects.order_by('id')
                                      .values_list('id', 'verification_status', 'date_updated')))

    def test_requests_are_per_fsp_and_split_at_the_batch_size(self):
        sent = []
        with mock.patch.object(TasafPaymentConfig, 'verification_batch_max_rows', 7):
            job = self.run_check(sent)
        requests = GepgVerificationRequest.objects.filter(check_job=job)
        self.assertTrue(all(r.item_count <= 7 for r in requests))
        self.assertEqual(sum(sent), job.valid_count)
        for request in requests:
            codes = set(job.rows.filter(gepg_item__request=request).values_list('fsp_code', flat=True))
            self.assertEqual(codes, {request.fsp_code})

    def test_a_second_check_waits_for_the_first(self):
        self.run_check()
        with self.patched(), self.assertRaises(account_check.AccountCheckError):
            account_check.queue_check_all(self.user)

    def test_a_retried_task_never_builds_twice(self):
        job = self.run_check()
        rows = job.rows.count()
        with self.patched():
            self.assertIsNone(account_check.check_all(self.user, job.uuid))
        self.assertEqual(job.rows.count(), rows)

    def test_building_does_not_query_once_per_account(self):
        job = AccountCheckJob.objects.create(source=AccountCheckSource.ALL_ACCOUNTS,
                                             status=AccountCheckStatus.BUILDING, channel='GEPG')
        with mock.patch.object(account_check, 'channel', return_value='GEPG'), \
                CaptureQueriesContext(connection) as queries:
            total, _valid = account_check._build_all(job)
        self.assertEqual(total, self.accounts)
        self.assertLess(len(queries), 60 + total // 500, f'{len(queries)} queries for {total} accounts')

    def test_a_build_the_worker_never_finished_is_cancelled_by_the_next_click(self):
        from datetime import timedelta
        from django.utils import timezone
        stuck = AccountCheckJob.objects.create(source=AccountCheckSource.ALL_ACCOUNTS,
                                               status=AccountCheckStatus.BUILDING)
        AccountCheckJob.objects.filter(id=stuck.id).update(created_at=timezone.now() - timedelta(hours=7))
        job = self.run_check()
        stuck.refresh_from_db()
        self.assertEqual(stuck.status, AccountCheckStatus.CANCELLED)
        self.assertEqual(job.status, AccountCheckStatus.SENT)

    def test_resend_checks_the_accounts_as_they_are_today(self):
        job = self.run_check()
        job.rows.update(result=AccountCheckResult.VERIFIED)
        AccountCheckJob.objects.filter(id=job.id).update(status=AccountCheckStatus.DONE)
        with self.patched():
            account_check.queue_resend(self.user, job.uuid)
        latest = AccountCheckJob.objects.filter(source=AccountCheckSource.ALL_ACCOUNTS).latest('created_at')
        self.assertNotEqual(latest.id, job.id)
        self.assertEqual(latest.row_count, self.accounts)

    def test_sending_stopped_part_way_leaves_no_row_waiting_forever(self):
        calls = []
        real = account_check._gepg_requests

        def second_fails(job, part):
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError('database went away')
            return real(job, part)

        with mock.patch.object(TasafPaymentConfig, 'verification_batch_max_rows', 7), \
                mock.patch.object(account_check, '_gepg_requests', side_effect=second_fails):
            job = self.run_check()
        requested = GepgVerificationRequest.objects.filter(check_job=job)
        self.assertEqual(requested.count(), 1)
        self.assertEqual(job.rows.filter(result=AccountCheckResult.WAITING).count(), requested.first().item_count)
        self.assertFalse(job.rows.filter(result=AccountCheckResult.WAITING, gepg_item__isnull=True).exists())
        self.assertTrue(job.rows.filter(result=AccountCheckResult.NO_ANSWER,
                                        reason__startswith='Not sent').exists())

    def test_a_send_the_worker_never_finished_is_closed_and_the_next_check_can_start(self):
        from datetime import timedelta
        from django.utils import timezone
        job = self.run_check()
        GepgVerificationRequest.objects.filter(check_job=job).delete()
        job.rows.filter(result=AccountCheckResult.WAITING).update(gepg_item=None)
        AccountCheckJob.objects.filter(id=job.id).update(sent_at=timezone.now() - timedelta(hours=7))
        self.assertEqual(account_check.release_stalled(), 1)
        job.refresh_from_db()
        self.assertEqual(job.status, AccountCheckStatus.DONE)
        self.assertFalse(job.rows.filter(result=AccountCheckResult.WAITING).exists())
        newer = self.run_check()
        self.assertNotEqual(newer.id, job.id)

    def test_a_check_still_sending_recently_is_left_alone(self):
        job = self.run_check()
        self.assertEqual(account_check.release_stalled(), 0)
        job.refresh_from_db()
        self.assertEqual(job.status, AccountCheckStatus.SENT)

    def test_a_user_who_does_not_see_every_district_cannot_start_or_read_it(self):
        job = self.run_check()
        with mock.patch('payroll.scope.sees_all_locations', return_value=False):
            with self.patched(), self.assertRaises(account_check.AccountCheckError):
                account_check.queue_check_all(self.user)
            self.assertFalse(account_check.visible_jobs(AccountCheckJob.objects.filter(id=job.id), self.user).exists())
        self.assertTrue(account_check.visible_jobs(AccountCheckJob.objects.filter(id=job.id), self.user).exists())

    def test_a_user_without_the_bulk_check_right_is_refused(self):
        from core.models import User
        from tasaf_payment.gql_mutations import CheckAllAccountsMutation
        district = next((u for u in User.objects.filter(username__startswith='tz_').order_by('username')
                         if not u.has_perms(TasafPaymentConfig.gql_account_check_perms)), None)
        if not district:
            self.skipTest('needs a tz_ user without 270104')
        with self.patched():
            errors = CheckAllAccountsMutation.async_mutate(district)
        self.assertTrue(errors)
        self.assertFalse(AccountCheckJob.objects.filter(source=AccountCheckSource.ALL_ACCOUNTS).exists())

    def test_a_build_that_fails_is_cancelled_and_the_user_told(self):
        with mock.patch.object(account_check, '_build_all', side_effect=RuntimeError('boom')), \
                mock.patch('tasaf_payment.events.emit_account_check_done') as told:
            job = self.run_check()
        self.assertEqual(job.status, AccountCheckStatus.CANCELLED)
        self.assertFalse(job.rows.exists())
        told.assert_called_once()

    def test_tips_route_sends_one_lookup_per_slice(self):
        from tasaf_payment.models import TipsLookupRequest
        codes = set(PaymentAccount.objects.filter(is_deleted=False).values_list('fsp_name', flat=True))
        bics, _ = account_check._channel_lookups()
        tips_codes = {code: f'{n:03d}' for n, code in enumerate(sorted(bics), start=1)}
        if not codes or not tips_codes:
            self.skipTest('needs FSP providers with a BIC')
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(account_check, 'channel', return_value='TIPS'))
            stack.enter_context(mock.patch('tasaf_payment.tips.sender.blocked', return_value=None))
            stack.enter_context(mock.patch('tasaf_payment.tips.sender.TipsLookupSender.send', return_value=None))
            stack.enter_context(mock.patch('tasaf_payment.tasks.check_all_accounts_task.delay',
                                           side_effect=RuntimeError('no broker')))
            stack.enter_context(mock.patch.object(account_check, '_channel_lookups',
                                                  return_value=(bics, tips_codes)))
            stack.enter_context(mock.patch('tasaf_payment.tips.sender._config',
                                           side_effect=lambda name, default=None: 5 if name == 'tips_bulk_max_rows'
                                           else default))
            stack.enter_context(self.captureOnCommitCallbacks(execute=False))
            account_check.queue_check_all(self.user)
        job = AccountCheckJob.objects.filter(source=AccountCheckSource.ALL_ACCOUNTS).latest('created_at')
        lookups = TipsLookupRequest.objects.filter(check_job=job)
        self.assertTrue(lookups.exists())
        self.assertTrue(all(r.item_count <= 5 for r in lookups))
        self.assertEqual(sum(r.item_count for r in lookups), job.valid_count)

    def test_a_tips_msg_id_already_used_is_drawn_again(self):
        from tasaf_payment.models import TipsLookupRequest
        from tasaf_payment.tips import sender
        TipsLookupRequest.objects.create(msg_id='TASAF_01012026000000AAAA', fsp_code='X', tips_code='001',
                                         item_count=0)
        with mock.patch('tasaf_payment.tips.message.new_msg_id',
                        side_effect=['TASAF_01012026000000AAAA', 'TASAF_01012026000000BBBB']):
            self.assertEqual(sender.new_lookup_msg_id(), 'TASAF_01012026000000BBBB')

    def test_a_check_with_no_valid_account_rings_the_bell_and_reports_it(self):
        with mock.patch.object(account_check, '_build_all', return_value=(3, 0)), \
                mock.patch('tasaf_payment.events.emit_account_check_done') as told, self.patched():
            result = account_check.queue_check_all(self.user)
        job = AccountCheckJob.objects.filter(source=AccountCheckSource.ALL_ACCOUNTS).latest('created_at')
        self.assertEqual(job.status, AccountCheckStatus.DONE)
        told.assert_called_once()
        self.assertEqual(result['requests'], 0)
        self.assertTrue(result['error'])

    def test_the_channel_picked_at_the_click_is_used_and_kept_on_resend(self):
        with mock.patch('tasaf_payment.tips.sender.blocked', return_value=None), \
                mock.patch('tasaf_payment.tips.sender.TipsLookupSender.send', return_value=None), \
                mock.patch.object(account_check, '_tips_requests', return_value=[]), self.patched():
            account_check.queue_check_all(self.user, 'TIPS')
            job = AccountCheckJob.objects.filter(source=AccountCheckSource.ALL_ACCOUNTS).latest('created_at')
            self.assertEqual(job.channel, 'TIPS')
            job.rows.update(result=AccountCheckResult.VERIFIED)
            AccountCheckJob.objects.filter(id=job.id).update(status=AccountCheckStatus.DONE)
            account_check.queue_resend(self.user, job.uuid)
        latest = AccountCheckJob.objects.filter(source=AccountCheckSource.ALL_ACCOUNTS).latest('created_at')
        self.assertNotEqual(latest.id, job.id)
        self.assertEqual(latest.channel, 'TIPS')

    def test_an_unknown_channel_is_refused(self):
        with self.patched(), self.assertRaises(account_check.AccountCheckError):
            account_check.queue_check_all(self.user, 'MPESA')
        self.assertFalse(AccountCheckJob.objects.filter(source=AccountCheckSource.ALL_ACCOUNTS).exists())
