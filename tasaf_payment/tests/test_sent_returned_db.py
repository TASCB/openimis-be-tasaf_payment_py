from unittest import mock

from django.db.models import Q
from django.test import TestCase

from tasaf_payment import sent_returned
from tasaf_payment.area_reports import sent_items
from tasaf_payment.tests.test_disbursement_db import _user


class SentReturnedDbTest(TestCase):

    def setUp(self):
        self.user = _user('tz_auditor')
        if not self.user:
            self.skipTest('needs the tz_auditor user')
        for target in ('tasaf_payment.area_reports.location_q', 'tasaf_payment.sent_returned.location_q'):
            patch = mock.patch(target, return_value=None)
            patch.start()
            self.addCleanup(patch.stop)
        try:
            from muse_payment_adaptor.models import MuseTransactionLog
        except ImportError:
            self.skipTest('needs muse_payment_adaptor')
        self.log = MuseTransactionLog
        item = sent_items(self.user).select_related('paylist').first()
        if not item:
            self.skipTest('no sent paylist items on this database')
        self.paylist = item.paylist

    def _row(self):
        rows, _ = sent_returned.paylists(self.user, page_size=None)
        return next(r for r in rows if r['uuid'] == str(self.paylist.id))

    def _sent(self, count, amount, status='SUCCESS'):
        self.log.objects.create(transaction_type='BULK_PAYMENT', direction='OUT', status=status,
                                paylist_uuid=str(self.paylist.id).upper(), item_count=count, amount=amount)

    def test_each_paylist_balances(self):
        rows, totals = sent_returned.paylists(self.user, page_size=None)
        for row in rows:
            self.assertEqual(row['sent'], row['paid'] + row['returned'] + row['not_reported'], row['paylist'])
        self.assertEqual(totals['sent'], sum(r['sent'] for r in rows))

    def test_the_message_total_is_compared_with_the_payees(self):
        row = self._row()
        self._sent(row['sent'], row['sent_amount'])
        self.assertIs(self._row()['matches'], True)
        self._sent(row['sent'] + 1, row['sent_amount'], status='FAILED')
        self.assertIs(self._row()['matches'], True, 'the accepted message wins over a later failed attempt')

    def test_a_message_that_differs_is_flagged(self):
        row = self._row()
        self._sent(row['sent'], row['sent_amount'] + 1)
        self.assertIs(self._row()['matches'], False)
        self.assertGreaterEqual(sent_returned.paylists(self.user, page_size=None)[1]['mismatched'], 1)

    def test_a_district_user_is_not_compared_with_the_whole_batch(self):
        row = self._row()
        self._sent(row['sent'] + 5, row['sent_amount'])
        with mock.patch('tasaf_payment.sent_returned.location_q', return_value=Q()):
            rows, _ = sent_returned.paylists(self.user, page_size=None)
        self.assertIsNone(next(r for r in rows if r['uuid'] == row['uuid'])['matches'])

    def test_pages_join_up_to_the_full_list_and_the_flag_counts_every_page(self):
        everything, totals = sent_returned.paylists(self.user, page_size=None)
        paged = [row for page in range(len(everything))
                 for row in sent_returned.paylists(self.user, page=page, page_size=1)[0]]
        self.assertEqual([r['uuid'] for r in paged], [r['uuid'] for r in everything])
        self.assertEqual(totals['paylists'], len(everything))
        last = everything[-1]
        self.log.objects.create(transaction_type='BULK_PAYMENT', direction='OUT', status='SUCCESS',
                                paylist_uuid=last['uuid'], item_count=last['sent'] + 1, amount=last['sent_amount'])
        rows, totals = sent_returned.paylists(self.user, page=0, page_size=1)
        self.assertEqual((len(rows), totals['mismatched']), (1, 1))

    def test_a_reply_that_matches_nothing_is_listed(self):
        self.log.objects.create(
            transaction_type='PAYMENT_STATUS', direction='IN', status='REJECTED', benefit_code='ZZNOPE01',
            response_body='{"message": {"messageDetails": {"endtoEndId": "ZZNOPE01", "status": "SETTLED", '
                          '"orgMsgId": "X1"}}}',
            error_message="No MUSE payment with endtoEndId 'ZZNOPE01'")
        replies = sent_returned.replies(self.user, page_size=100)
        row = next(r for r in replies['rows'] if r['end_to_end_id'] == 'ZZNOPE01')
        self.assertEqual((row['kind'], row['muse_status'], row['org_msg_id']), ('NO_MATCH', 'SETTLED', 'X1'))
        self.assertGreaterEqual(replies['no_match'], 1)
        self.assertIn('ZZNOPE01', sent_returned.report_csv(self.user, 'replies'))
        self.assertEqual(sent_returned.replies(self.user, destination='GEPG')['total'], 0)

    def test_district_users_do_not_see_replies(self):
        with mock.patch('tasaf_payment.sent_returned.location_q', return_value=Q()):
            self.assertEqual(sent_returned.replies(self.user), {'visible': False, 'rows': [], 'total': 0})
            self.assertEqual(sent_returned.report_csv(self.user, 'replies').strip(), ','.join(
                sent_returned.REPLY_COLUMNS))


class ReportRightsTest(TestCase):

    def test_both_reports_need_the_reports_right(self):
        from openIMIS.schema import schema
        user = mock.Mock(id=1, has_perms=mock.Mock(return_value=False))
        context = mock.Mock(user=user)
        for query in ('{ paymentSentReturned }', '{ paymentReconciliationByArea }'):
            result = schema.execute(query, context_value=context)
            self.assertEqual(str(result.errors[0].original_error), 'Unauthorized', query)
            user.has_perms.assert_called_with(mock.ANY)
