import csv
import io
from unittest import mock

from django.db.models import Q
from django.test import TestCase

from tasaf_payment import area_reports
from tasaf_payment.area_reports import (
    LEVELS, PATH, AreaReportError, generation_summary, generation_summary_csv, payment_list, payment_list_csv,
    slip_rows,
)
from tasaf_payment.masking import contains_mask
from tasaf_payment.models import PaylistItem
from tasaf_payment.reports import item_breakdown, paylist_pdf_breakdown
from tasaf_payment.tests.test_disbursement_db import _user


class AreaReportsDbTest(TestCase):

    def setUp(self):
        self.user = _user('tz_auditor')
        if not self.user:
            self.skipTest('needs the tz_auditor user')
        sees_all = mock.patch('tasaf_payment.area_reports.location_q', return_value=None)
        sees_all.start()
        self.addCleanup(sees_all.stop)
        if not PaylistItem.objects.filter(is_deleted=False).exists():
            self.skipTest('no paylist items on this database')
        self.region = generation_summary(self.user, 'region')['rows'][0]

    def test_every_level_adds_up_to_the_same_totals(self):
        totals = generation_summary(self.user, 'region')['totals']
        for level in LEVELS:
            report = generation_summary(self.user, level)
            self.assertEqual(report['totals'], totals, level)
            for key in ('payees', 'paid', 'pending', 'unapplied', 'withdrawn'):
                self.assertEqual(sum(r[key] for r in report['rows']), totals[key], (level, key))
            self.assertAlmostEqual(sum(r['generated'] for r in report['rows']), totals['generated'], 2)

    def test_drilling_into_a_region_keeps_only_its_districts(self):
        report = generation_summary(self.user, 'district', location_uuid=self.region['uuid'])
        self.assertTrue(report['rows'])
        self.assertTrue(all(r['parent'] == self.region['area'] for r in report['rows']))
        self.assertEqual(report['totals']['payees'], self.region['payees'])
        self.assertEqual([(b['name'], b['level']) for b in report['breadcrumb']], [(self.region['area'], 'region')])

    def test_the_location_matches_whatever_the_uuid_case(self):
        import uuid
        for value in (self.region['uuid'].lower(), uuid.UUID(self.region['uuid'])):
            report = generation_summary(self.user, 'village', location_uuid=value)
            self.assertEqual(report['totals']['payees'], self.region['payees'], value)
            self.assertEqual(report['breadcrumb'][0]['name'], self.region['area'])

    def test_an_unknown_location_shows_nothing(self):
        report = generation_summary(self.user, 'region', location_uuid='00000000-0000-0000-0000-000000000000')
        self.assertEqual((report['rows'], report['totals']['payees']), ([], 0))

    def test_an_unknown_level_is_refused(self):
        with self.assertRaises(AreaReportError):
            generation_summary(self.user, 'country')

    def test_the_summary_csv_ends_with_the_total(self):
        rows = list(csv.reader(io.StringIO(generation_summary_csv(self.user, 'region'))))
        self.assertEqual(rows[0][0], 'region')
        self.assertEqual(rows[-1][0], 'TOTAL')
        self.assertEqual(len(rows), len(generation_summary(self.user, 'region')['rows']) + 2)

    def test_the_scope_limits_every_report(self):
        only = Q(**{f'{PATH["region"]}__uuid': self.region['uuid']})
        with mock.patch('tasaf_payment.area_reports.location_q', return_value=only):
            regions = generation_summary(self.user, 'region')['rows']
            listed = payment_list(self.user, page_size=100)
        self.assertEqual([r['area'] for r in regions], [self.region['area']])
        self.assertEqual(listed['total'], self.region['payees'] + self.region['withdrawn'])
        self.assertTrue(all(r['region'] == self.region['area'] for r in listed['rows']))

    def test_each_payee_is_itemised_to_the_amount_sent(self):
        for row in payment_list(self.user, page_size=50)['rows']:
            itemised = sum(p['amount'] for p in row['payments']) - sum(d['amount'] for d in row['deductions'])
            self.assertAlmostEqual(itemised, row['amount'], 2, row['hhid'])

    def test_payee_breakdowns_add_up_to_the_paylist_pdf_total(self):
        paylist = PaylistItem.objects.filter(is_deleted=False).exclude(status='WITHDRAWN').first().paylist
        items = paylist.items.filter(is_deleted=False).exclude(status='WITHDRAWN').values_list(
            'amount', 'charge_amount', 'benefit_consumption__json_ext')
        itemised = 0
        for amount, charge, ext in items:
            payments, deductions = item_breakdown(amount, charge, ext)
            itemised += sum(payments.values()) - sum(deductions.values())
        self.assertAlmostEqual(float(itemised), paylist_pdf_breakdown(paylist)['total'], 2)

    def test_slips_are_one_per_payee_without_withdrawn(self):
        if self.region['payees'] > area_reports.SLIP_LIMIT:
            self.skipTest('first region has too many payees for slips')
        rows = slip_rows(self.user, location_uuid=self.region['uuid'])
        self.assertEqual(len(rows), self.region['payees'])
        self.assertTrue(all(r['status'] != 'WITHDRAWN' and r['payCode'] for r in rows))

    def test_csv_cells_cannot_start_a_formula(self):
        self.assertEqual(area_reports.csv_cell('=HYPERLINK("x")'), '\'=HYPERLINK("x")')
        self.assertEqual(area_reports.csv_cell('-5'), "'-5")
        self.assertEqual(area_reports.csv_cell(-5.0), -5.0)
        self.assertEqual(area_reports.csv_cell('Arusha'), 'Arusha')

    def test_page_size_is_capped(self):
        self.assertLessEqual(len(payment_list(self.user, page_size=10000)['rows']), area_reports.MAX_PAGE_SIZE)

    def test_account_numbers_are_masked_without_the_masked_data_right(self):
        with mock.patch('tasaf_payment.masking.sees_full_numbers', return_value=False):
            rows = payment_list(self.user, page_size=20)['rows']
            text = payment_list_csv(self.user, location_uuid=self.region['uuid'])
        self.assertTrue(all(contains_mask(r['account']) for r in rows if r['account']))
        accounts = [r[7] for r in list(csv.reader(io.StringIO(text)))[1:] if r[7]]
        self.assertTrue(all(contains_mask(a) for a in accounts))

    def test_too_many_slips_are_refused(self):
        with mock.patch.object(area_reports, 'SLIP_LIMIT', 1), self.assertRaises(AreaReportError):
            slip_rows(self.user)

    def test_status_filters_the_list(self):
        listed = payment_list(self.user, status='PROCESSED', page_size=100)
        self.assertTrue(all(r['status'] == 'PROCESSED' for r in listed['rows']))


class ReconciliationByAreaDbTest(TestCase):

    def setUp(self):
        self.user = _user('tz_auditor')
        if not self.user:
            self.skipTest('needs the tz_auditor user')
        sees_all = mock.patch('tasaf_payment.area_reports.location_q', return_value=None)
        sees_all.start()
        self.addCleanup(sees_all.stop)
        if not area_reports.sent_items(self.user).exists():
            self.skipTest('no sent paylist items on this database')

    def test_every_level_adds_up_and_each_area_balances(self):
        from tasaf_payment.area_reports import reconciliation_summary
        totals = reconciliation_summary(self.user, 'region')['totals']
        self.assertEqual(totals['sent'], totals['paid'] + totals['returned'] + totals['not_reported'])
        for level in LEVELS:
            report = reconciliation_summary(self.user, level)
            self.assertEqual(report['totals'], totals, level)
            for row in report['rows']:
                self.assertEqual(row['sent'], row['paid'] + row['returned'] + row['not_reported'], row['area'])
                self.assertEqual(row['returned'], row['repaid'] + row['muse_withdrawn'] + row['lapsed']
                                 + row['held'] + row['unexplained'], row['area'])
            for key in ('sent', 'returned', 'held', 'not_reported'):
                self.assertEqual(sum(r[key] for r in report['rows']), totals[key], (level, key))

    def test_the_csv_ends_with_the_total(self):
        from tasaf_payment.area_reports import reconciliation_summary_csv
        rows = list(csv.reader(io.StringIO(reconciliation_summary_csv(self.user, 'district'))))
        self.assertEqual((rows[0][0], rows[-1][0]), ('district', 'TOTAL'))
