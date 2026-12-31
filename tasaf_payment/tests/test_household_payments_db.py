import csv
import io
from unittest import mock

from django.db.models import Count, Q
from django.test import TestCase

from tasaf_payment.area_reports import GROUP
from tasaf_payment.household_payments import COLUMNS, household_payments, household_payments_csv
from tasaf_payment.masking import contains_mask
from tasaf_payment.models import PaylistItem
from tasaf_payment.tests.test_disbursement_db import _user

ALL = mock.patch('payroll.scope.location_q', return_value=None)


class HouseholdPaymentsDbTest(TestCase):

    def setUp(self):
        self.user = _user('tz_auditor')
        self.items = PaylistItem.objects.filter(is_deleted=False, paylist__is_deleted=False)
        busiest = (self.items.exclude(**{f'{GROUP}_id': None}).values(f'{GROUP}_id')
                   .annotate(accounts=Count('payment_account', distinct=True), n=Count('id'))
                   .filter(accounts__gt=1).order_by('-accounts', '-n').first())
        if not self.user or not busiest:
            self.skipTest('needs tz_auditor and a household paid on two accounts')
        self.group_id = busiest[f'{GROUP}_id']
        self.mine = self.items.filter(**{f'{GROUP}_id': self.group_id})

    def test_every_account_of_the_household_is_listed(self):
        with ALL:
            report = household_payments(self.user, self.group_id, page_size=100)
        self.assertEqual(report['total'], self.mine.count())
        self.assertEqual({r['id'] for r in report['rows']}, {str(i) for i in self.mine.values_list('id', flat=True)})
        self.assertGreater(report['totals']['accounts'], 1)
        dates = [r['generated'] for r in report['rows'] if r['generated']]
        self.assertEqual(dates, sorted(dates, reverse=True))

    def test_totals_count_only_money_that_arrived_as_paid(self):
        with ALL:
            report = household_payments(self.user, self.group_id, page_size=100)
        paid = [r['net'] for r in report['rows'] if r['status'] == 'PROCESSED']
        self.assertEqual(report['totals']['paid'], len(paid))
        self.assertAlmostEqual(report['totals']['paid_amount'], sum(paid), 2)

    def test_a_withdrawn_payment_is_in_the_totals(self):
        item = self.mine.first()
        PaylistItem.objects.filter(id=item.id).update(status='WITHDRAWN')
        with ALL:
            totals = household_payments(self.user, self.group_id, page_size=100)
        self.assertEqual(totals['totals']['withdrawn'], 1)
        parts = ('paid', 'returned', 'pending', 'withdrawn')
        self.assertEqual(sum(totals['totals'][part] for part in parts), totals['total'])
        self.assertAlmostEqual(sum(totals['totals'][f'{part}_amount'] for part in parts),
                               sum(row['net'] for row in totals['rows']), 2)

    def test_pages_do_not_overlap(self):
        with ALL:
            pages = [household_payments(self.user, self.group_id, page, 2)['rows'] for page in range(2)]
        self.assertFalse({r['id'] for r in pages[0]} & {r['id'] for r in pages[1]})

    def test_a_household_outside_the_users_districts_shows_nothing(self):
        with mock.patch('payroll.scope.location_q', return_value=Q(pk__in=[])):
            report = household_payments(self.user, self.group_id)
        self.assertEqual((report['rows'], report['total']), ([], 0))

    def test_accounts_are_masked_without_the_right(self):
        with ALL, mock.patch('tasaf_payment.masking.sees_full_numbers', return_value=False):
            rows = household_payments(self.user, self.group_id)['rows']
        self.assertTrue(all(contains_mask(r['account']) for r in rows if r['account']))

    def test_csv(self):
        with ALL:
            rows = list(csv.reader(io.StringIO(household_payments_csv(self.user, self.group_id))))
        self.assertEqual(rows[0], COLUMNS)
        self.assertEqual(len(rows) - 1, self.mine.count())
