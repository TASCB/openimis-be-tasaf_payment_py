from unittest import mock

from django.db.models import Q
from django.test import TestCase

from tasaf_payment.area_reports import PATH, reconciliation_summary
from tasaf_payment.dashboard_money import money
from tasaf_payment.tests.test_disbursement_db import _user

SENT = ('sent', 'sent_amount', 'paid', 'paid_amount', 'returned', 'returned_amount', 'not_reported',
        'not_reported_amount')


class DashboardMoneyDbTest(TestCase):

    def setUp(self):
        self.user = _user('tz_auditor')
        if not self.user:
            self.skipTest('needs the tz_auditor user')
        sees_all = mock.patch('tasaf_payment.area_reports.location_q', return_value=None)
        sees_all.start()
        self.addCleanup(sees_all.stop)
        self.data = money(self.user)
        if not self.data['window']:
            self.skipTest('no paylists on this database')

    def test_the_window_agrees_with_the_reconciliation_report(self):
        for window in [w for w in self.data['windows'] if w['sent']][:3]:
            data = money(self.user, window['id'])
            report = reconciliation_summary(self.user, 'region', payment_cycle_id=window['id'])['totals']
            self.assertEqual(data['window']['id'], window['id'])
            self.assertEqual({k: data['totals'][k] for k in SENT}, {k: report[k] for k in SENT}, window['code'])

    def test_channels_fsps_and_outcomes_add_up(self):
        totals = self.data['totals']
        for part in ('channels', 'fsps'):
            for key in ('sent', 'paid', 'returned'):
                self.assertEqual(sum(r[key] for r in self.data[part]), totals[key], (part, key))
        self.assertEqual(sum(o['payees'] for o in self.data['returned']), totals['returned'])
        self.assertAlmostEqual(sum(o['amount'] for o in self.data['returned']), totals['returned_amount'], 2)

    def test_the_default_is_the_newest_window_that_sent_money(self):
        sent = [w for w in self.data['windows'] if w['sent']]
        self.assertEqual(self.data['window']['id'], sent[0]['id'])
        self.assertEqual([w['id'] for w in self.data['trend']], [w['id'] for w in sent[:6]][::-1])

    def test_the_scope_limits_the_money(self):
        region = reconciliation_summary(self.user, 'region', payment_cycle_id=self.data['window']['id'])['rows'][0]
        only = Q(**{f'{PATH["region"]}__uuid': region['uuid']})
        with mock.patch('tasaf_payment.area_reports.location_q', return_value=only):
            scoped = money(self.user, self.data['window']['id'])
        self.assertEqual((scoped['totals']['sent'], scoped['totals']['sent_amount']),
                         (region['sent'], region['sent_amount']))
