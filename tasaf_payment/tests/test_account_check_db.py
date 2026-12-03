from unittest import mock

from django.test import TestCase

from tasaf_payment import account_check
from tasaf_payment.models import (
    AccountCheckResult, AccountCheckStatus, FspProfile, GepgItemStatus, GepgVerificationRequest, PaymentAccount,
)

CSV = """HHID,Name,Account number,FSP
P3-1,Asha Juma Mrisho,0111222333,CRDB
,Baraka Ali,0111222444,CRDB
P3-3,Chausiku Said,0111222333,CRDB
P3-4,,0111222555,CRDB
P3-5,Daudi Moshi,0111222666,NOSUCHBANK
"""


def answer(request, rows):
    return {'gepgAccVerifSubResp': {'AccVerifId': request.acc_verif_id, 'AccVerifItems': [
        {'AccVerifItemId': item.item_id, 'AccNum': item.acc_num, 'AccName': name, 'AccStsCode': code,
         'AccStsDesc': desc} for item, (name, code, desc) in zip(request.items.order_by('id'), rows)]}}


class AccountCheckDbTest(TestCase):
    def setUp(self):
        from core.models import User
        self.user = User.objects.filter(username='Admin').first()
        if not FspProfile.objects.filter(fsp_code='CRDB', is_deleted=False).exists():
            FspProfile(fsp_code='CRDB', bank_name='CRDB Bank', fsp_type='BANK', bic='CORUTZTZ').save(user=self.user)
        FspProfile.objects.filter(fsp_code='CRDB').update(bic='CORUTZTZ', fsp_type='BANK', is_deleted=False)

    def job(self):
        return account_check.create_job(self.user, 'test.csv', CSV.encode())

    def test_upload_validates_rows(self):
        job = self.job()
        self.assertEqual((job.row_count, job.valid_count), (5, 2))
        problems = dict(job.rows.filter(result=AccountCheckResult.INVALID).values_list('row_number', 'problem'))
        self.assertEqual(problems[4], 'Duplicate of row 2')
        self.assertEqual(problems[5], 'No name')
        self.assertIn('Unknown FSP', problems[6])

    def test_missing_column_is_refused(self):
        with self.assertRaises(account_check.AccountCheckError):
            account_check.create_job(self.user, 'x.csv', b'HHID,Name\nP3-1,Asha\n')

    def test_row_limit(self):
        with mock.patch.object(account_check, 'max_rows', return_value=1):
            with self.assertRaises(account_check.AccountCheckError):
                self.job()

    def send(self, job):
        with mock.patch('tasaf_payment.gepg.sender.blocked', return_value=None), \
                mock.patch('tasaf_payment.gepg.sender.GepgVerificationSender.send', return_value=None), \
                self.captureOnCommitCallbacks(execute=False):
            account_check.send(self.user, job.uuid)
        return GepgVerificationRequest.objects.get(check_job=job)

    def test_answers_go_to_the_rows_only(self):
        from tasaf_payment.gepg import inbound
        accounts_before = PaymentAccount.objects.order_by('-date_updated').values_list('id', 'date_updated').first()
        job = self.job()
        request = self.send(job)
        self.assertEqual(request.items.count(), 2)
        self.assertTrue(all(i.payment_account_id is None for i in request.items.all()))
        with self.captureOnCommitCallbacks(execute=True):
            ok, _ = inbound.handle(answer(request, [('ASHA JUMA MRISHO', '7101', 'Successful'),
                                                    ('', '7230', 'Invalid account')]))
        self.assertTrue(ok)
        rows = {r.row_number: r for r in job.rows.all()}
        self.assertEqual(rows[2].result, AccountCheckResult.VERIFIED)
        self.assertEqual(rows[2].provider_name, 'ASHA JUMA MRISHO')
        self.assertEqual(rows[3].result, AccountCheckResult.NOT_FOUND)
        job.refresh_from_db()
        self.assertEqual(job.status, AccountCheckStatus.DONE)
        self.assertEqual(PaymentAccount.objects.order_by('-date_updated').values_list('id', 'date_updated').first(),
                         accounts_before)

    def test_dormant_is_its_own_result(self):
        from tasaf_payment.gepg import inbound
        job = self.job()
        request = self.send(job)
        with self.captureOnCommitCallbacks(execute=True):
            inbound.handle(answer(request, [('', '7201', 'Account is dormant'), ('', '7201', 'Account not found')]))
        results = dict(job.rows.exclude(result=AccountCheckResult.INVALID).values_list('row_number', 'result'))
        self.assertEqual(results, {2: AccountCheckResult.DORMANT, 3: AccountCheckResult.NOT_FOUND})

    def test_unanswered_rows_expire(self):
        from tasaf_payment.gepg.sweeper import release_request
        job = self.job()
        request = self.send(job)
        with self.captureOnCommitCallbacks(execute=False):
            release_request(request, 'No GePG answer within 24 hours', self.user)
        self.assertFalse(request.items.filter(status=GepgItemStatus.PENDING).exists())
        self.assertEqual(set(job.rows.exclude(result=AccountCheckResult.INVALID).values_list('result', flat=True)),
                         {AccountCheckResult.NO_ANSWER})
        job.refresh_from_db()
        self.assertEqual(job.status, AccountCheckStatus.DONE)

    def test_request_never_sent_expires(self):
        from datetime import datetime, timedelta, timezone
        from tasaf_payment.gepg.sweeper import expire
        job = self.job()
        request = self.send(job)
        self.assertEqual(request.status, 'SENDING')
        self.assertNotIn(request.acc_verif_id, [r['acc_verif_id'] for r in expire(6)])
        GepgVerificationRequest.objects.filter(id=request.id).update(
            created_at=datetime.now(tz=timezone.utc) - timedelta(hours=7))
        with self.captureOnCommitCallbacks(execute=False):
            self.assertIn(request.acc_verif_id, [r['acc_verif_id'] for r in expire(6, apply=True)])
        job.refresh_from_db()
        self.assertEqual(job.status, AccountCheckStatus.DONE)

    def test_late_answer_moves_finished_at(self):
        from datetime import timedelta
        from tasaf_payment.gepg import inbound
        from tasaf_payment.gepg.sweeper import release_request
        from tasaf_payment.models import AccountCheckJob
        job = self.job()
        request = self.send(job)
        with self.captureOnCommitCallbacks(execute=False):
            release_request(request, 'No GePG answer', self.user)
        job.refresh_from_db()
        released_at = job.finished_at - timedelta(hours=2)
        AccountCheckJob.objects.filter(id=job.id).update(finished_at=released_at)
        with self.captureOnCommitCallbacks(execute=True):
            inbound.handle(answer(request, [('ASHA JUMA MRISHO', '7101', 'Successful'), ('', '7230', 'Invalid')]))
        job.refresh_from_db()
        self.assertEqual(job.status, AccountCheckStatus.DONE)
        self.assertEqual(job.rows.get(row_number=2).result, AccountCheckResult.VERIFIED)
        self.assertGreater(job.finished_at, released_at)
        self.assertEqual(job.finished_at, job.rows.exclude(answered_at=None).latest('answered_at').answered_at)

    def test_send_error_releases_the_request(self):
        job = self.job()
        with mock.patch('tasaf_payment.gepg.sender.blocked', return_value=None), \
                mock.patch('tasaf_payment.gepg.sender.GepgVerificationSender.send', side_effect=RuntimeError('boom')), \
                self.captureOnCommitCallbacks(execute=False):
            result = account_check.send(self.user, job.uuid)
        self.assertEqual(result['refused'], 1)
        self.assertEqual(GepgVerificationRequest.objects.get(check_job=job).status, 'FAILED')
        job.refresh_from_db()
        self.assertEqual(job.status, AccountCheckStatus.DONE)

    def test_sent_once_and_export(self):
        job = self.job()
        self.send(job)
        with self.assertRaises(account_check.AccountCheckError):
            account_check.send(self.user, job.uuid)
        from core.models import ExportableQueryModel
        name = account_check.export(self.user, job)
        text = ExportableQueryModel.objects.get(name=name).content.read().decode()
        self.assertTrue(text.startswith('HHID,Name (uploaded),Account number,FSP,Name at provider'))
        self.assertEqual(len(text.strip().splitlines()), 6)

    def test_send_is_queued_or_inline_without_a_broker(self):
        job = self.job()
        with mock.patch('tasaf_payment.gepg.sender.blocked', return_value=None), \
                mock.patch('tasaf_payment.tasks.send_account_check_task.delay') as delay, \
                mock.patch.object(account_check, 'send') as send:
            self.assertIsNone(account_check.queue_send(self.user, job.uuid))
            delay.assert_called_once_with(str(job.uuid), self.user.id)
            send.assert_not_called()
            delay.side_effect = OSError('no broker')
            account_check.queue_send(self.user, job.uuid)
            send.assert_called_once_with(self.user, job.uuid)

    def test_a_finished_check_is_sent_again_as_a_new_check(self):
        from tasaf_payment.gepg.sweeper import release_request
        job = self.job()
        request = self.send(job)
        with self.assertRaises(account_check.AccountCheckError):
            account_check.copy_job(self.user, job.uuid)
        with self.captureOnCommitCallbacks(execute=False):
            release_request(request, 'No GePG answer within 24 hours', self.user)
        with mock.patch('tasaf_payment.gepg.sender.blocked', return_value=None), \
                mock.patch('tasaf_payment.tasks.send_account_check_task.delay') as delay:
            account_check.queue_resend(self.user, job.uuid)
        again = account_check.AccountCheckJob.objects.exclude(id=job.id).get(file_name='test.csv')
        delay.assert_called_once_with(str(again.uuid), self.user.id)
        self.assertEqual((again.row_count, again.valid_count, again.status), (5, 2, AccountCheckStatus.VALIDATED))
        self.assertEqual(list(again.rows.values_list('row_number', 'result')),
                         [(2, 'WAITING'), (3, 'WAITING'), (4, 'INVALID'), (5, 'INVALID'), (6, 'INVALID')])
        job.refresh_from_db()
        self.assertEqual(job.status, AccountCheckStatus.DONE)

    def test_sending_again_reads_only_the_uploaded_columns(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        job = self.job()
        account_check.AccountCheckJob.objects.filter(id=job.id).update(status=AccountCheckStatus.DONE)
        with CaptureQueriesContext(connection) as queries:
            account_check.copy_job(self.user, job.uuid)
        reads = [q['sql'] for q in queries.captured_queries if 'FROM "tasaf_AccountCheckRow"' in q['sql']]
        self.assertEqual(len(reads), 1)
        self.assertNotIn('GepgVerification', reads[0])
        self.assertNotIn('TipsLookup', reads[0])
        self.assertNotIn('"provider_name"', reads[0])

    def test_old_checks_are_pruned(self):
        from datetime import datetime, timedelta, timezone
        from tasaf_payment.models import AccountCheckJob, AccountCheckRow
        unsent_old, unsent_new, done_old, done_new, waiting = (self.job() for _ in range(5))
        self.send(waiting)
        AccountCheckJob.objects.filter(id__in=[done_old.id, done_new.id]).update(status=AccountCheckStatus.DONE)
        now = datetime.now(tz=timezone.utc)
        AccountCheckJob.objects.filter(id=unsent_old.id).update(created_at=now - timedelta(days=8))
        AccountCheckJob.objects.filter(id=unsent_new.id).update(created_at=now - timedelta(days=6))
        AccountCheckJob.objects.filter(id=done_old.id).update(created_at=now - timedelta(days=31))
        AccountCheckJob.objects.filter(id=done_new.id).update(created_at=now - timedelta(days=20))
        AccountCheckJob.objects.filter(id=waiting.id).update(created_at=now - timedelta(days=100))

        ours = {unsent_old.id, unsent_new.id, done_old.id, done_new.id, waiting.id}
        self.assertEqual({r['id'] for r in account_check.prune()} & ours, {unsent_old.id, done_old.id})
        self.assertTrue(AccountCheckJob.objects.filter(id=unsent_old.id).exists())
        account_check.prune(apply=True)
        self.assertFalse(AccountCheckRow.objects.filter(job_id__in=[unsent_old.id, done_old.id]).exists())
        self.assertEqual(set(AccountCheckJob.objects.filter(id__in=ours).values_list('id', flat=True)),
                         {unsent_new.id, done_new.id, waiting.id})

    def big_job(self, n=300):
        lines = ['HHID,Name,Account number,FSP'] + [f'P3-{i},Asha Juma Mrisho,0333{i:06d},CRDB' for i in range(n)]
        return account_check.create_job(self.user, 'big.csv', '\n'.join(lines).encode())

    def test_rows_are_stored_with_empty_text_not_null(self):
        job = account_check.create_job(self.user, 'x.csv', 'HHID,Name,Account number,FSP\n'
                                       ',"Asha ""A"", Juma",0111999888,CRDB\nP3-2,,0111999777,CRDB\n'.encode())
        rows = list(job.rows.order_by('row_number').values(
            'row_number', 'hhid', 'name', 'account_number', 'fsp_code', 'provider_name', 'reason', 'problem',
            'result', 'gepg_item_id', 'match_score'))
        self.assertEqual(rows[0], {
            'row_number': 2, 'hhid': '', 'name': 'Asha "A", Juma', 'account_number': '0111999888', 'fsp_code': 'CRDB',
            'provider_name': '', 'reason': '', 'problem': '', 'result': AccountCheckResult.WAITING,
            'gepg_item_id': None, 'match_score': None})
        self.assertEqual((rows[1]['result'], rows[1]['problem']), (AccountCheckResult.INVALID, 'No name'))

    def test_a_large_answer_is_applied_in_a_few_queries(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from tasaf_payment.gepg import inbound
        job = self.big_job()
        request = self.send(job)
        with CaptureQueriesContext(connection) as queries, self.captureOnCommitCallbacks(execute=False):
            ok, _ = inbound.handle(answer(request, [('ASHA JUMA MRISHO', '7101', 'Successful')] * 300))
        self.assertTrue(ok)
        self.assertLess(len(queries), 30)
        self.assertEqual(job.rows.filter(result=AccountCheckResult.VERIFIED).count(), 300)
        self.assertEqual(request.items.filter(status=GepgItemStatus.ANSWERED, decision='VERIFIED',
                                              acc_name='ASHA JUMA MRISHO').count(), 300)

    def test_expiry_releases_a_large_check_in_a_few_queries(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from tasaf_payment.gepg.sweeper import release_request
        job = self.big_job()
        request = self.send(job)
        with CaptureQueriesContext(connection) as queries, self.captureOnCommitCallbacks(execute=False):
            release_request(request, 'No GePG answer within 6 hours', self.user)
        self.assertLess(len(queries), 30)
        self.assertEqual(job.rows.filter(result=AccountCheckResult.NO_ANSWER).count(), 300)
        self.assertEqual(request.items.filter(status=GepgItemStatus.EXPIRED).count(), 300)

    def tips_lookup(self, n=300):
        from tasaf_payment.models import AccountCheckJob, AccountCheckRow, TipsLookupItem, TipsLookupRequest
        job = AccountCheckJob.objects.create(status=AccountCheckStatus.SENT, channel='TIPS', row_count=n)
        request = TipsLookupRequest.objects.create(msg_id='TASAF_BIGCHECK', status='ACCEPTED', check_job=job,
                                                   item_count=n)
        items = TipsLookupItem.objects.bulk_create(TipsLookupItem(
            request=request, identifier_type='MSISDN', identifier=f'0712{i:06d}', fsp_code='503') for i in range(n))
        AccountCheckRow.objects.bulk_create(AccountCheckRow(job=job, row_number=i + 2, name='Asha Juma Mrisho',
                                                            tips_item=item) for i, item in enumerate(items))
        return job, request

    def tips_results(self, n, name='ASHA JUMA MRISHO'):
        from tasaf_payment.tips import message as tips_message
        return [{'identifier_type': 'MSISDN', 'identifier': f'0712{i:06d}', 'fsp_code': '503',
                 'outcome': tips_message.FOUND, 'full_name': name, 'lookup_id': f'L{i}', 'error_code': '',
                 'error_description': ''} for i in range(n)]

    def test_a_large_tips_answer_is_applied_in_a_few_queries(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from tasaf_payment.tips.inbound import apply_results
        job, request = self.tips_lookup()
        with CaptureQueriesContext(connection) as queries, self.captureOnCommitCallbacks(execute=False):
            counts = apply_results(['TASAF_BIGCHECK'], self.tips_results(300), {})
        self.assertEqual(counts, {'applied': 300, 'duplicate': 0, 'unmatched': 0})
        self.assertLess(len(queries), 30)
        self.assertEqual(job.rows.filter(result=AccountCheckResult.VERIFIED, provider_name='ASHA JUMA MRISHO').count(),
                         300)
        self.assertEqual(request.items.filter(status=GepgItemStatus.ANSWERED, decision='VERIFIED',
                                              full_name='ASHA JUMA MRISHO').count(), 300)

    def test_a_tips_answer_without_our_msg_id_still_finds_its_lookup(self):
        from tasaf_payment.tips.inbound import apply_results
        job, request = self.tips_lookup(3)
        with self.captureOnCommitCallbacks(execute=False):
            counts = apply_results(['SOMEONE_ELSE'], self.tips_results(2, name='PETER MWITA'), {})
            again = apply_results(['TASAF_BIGCHECK'], self.tips_results(2), {})
        self.assertEqual(counts, {'applied': 2, 'duplicate': 0, 'unmatched': 0})
        self.assertEqual(again, {'applied': 0, 'duplicate': 2, 'unmatched': 0})
        self.assertEqual(job.rows.filter(result=AccountCheckResult.NAME_MISMATCH).count(), 2)
        self.assertEqual(job.rows.filter(result=AccountCheckResult.WAITING).count(), 1)
