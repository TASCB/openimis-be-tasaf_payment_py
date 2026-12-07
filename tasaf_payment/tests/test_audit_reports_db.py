import csv
import io
from unittest import mock

from django.test import TestCase

from tasaf_payment.audit_reports import REPORTS, AuditReportError, report_csv, report_page
from tasaf_payment.masking import contains_mask
from tasaf_payment.tests.test_disbursement_db import _user


class AuditReportsDbTest(TestCase):

    def setUp(self):
        self.user = _user('tz_auditor')
        if not self.user:
            self.skipTest('needs the tz_auditor user')
        scope = mock.patch('location.models.LocationManager.get_allowed_ids', return_value=[])
        scope.start()
        self.addCleanup(scope.stop)
        sees_all = mock.patch('payroll.scope.sees_all_locations', return_value=True)
        sees_all.start()
        self.addCleanup(sees_all.stop)

    def test_every_report_pages_with_its_columns(self):
        for kind, (_, columns) in REPORTS.items():
            page = report_page(self.user, kind, page_size=3)
            self.assertEqual(page['columns'], columns, kind)
            self.assertLessEqual(len(page['rows']), 3, kind)
            self.assertTrue(all(set(r) == set(columns) for r in page['rows']), kind)
            self.assertGreaterEqual(page['total'], len(page['rows']), kind)

    def test_page_size_is_capped(self):
        self.assertLessEqual(len(report_page(self.user, 'rightsRoles', page_size=10000)['rows']), 100)

    def test_an_unknown_report_is_refused(self):
        with self.assertRaises(AuditReportError):
            report_page(self.user, 'everything')

    def test_the_audit_trail_never_shows_request_contents(self):
        self.assertNotIn('json_content', REPORTS['auditTrail'][1])

    def test_account_numbers_are_masked_without_the_masked_data_right(self):
        with mock.patch('tasaf_payment.masking.sees_full_numbers', return_value=False):
            rows = report_page(self.user, 'outstanding', page_size=20)['rows']
        if not rows:
            self.skipTest('no outstanding payments on this database')
        self.assertTrue(all(contains_mask(r['account']) for r in rows if r['account']))

    def test_csv_export_has_the_header_and_respects_the_limit(self):
        from tasaf_payment.apps import TasafPaymentConfig
        with mock.patch.object(TasafPaymentConfig, 'audit_report_export_limit', 5):
            text = report_csv(self.user, 'rightsRoles')
        rows = list(csv.reader(io.StringIO(text)))
        self.assertEqual(rows[0], REPORTS['rightsRoles'][1])
        self.assertLessEqual(len(rows) - 1, 5)

    def test_dates_filter_the_rows(self):
        page = report_page(self.user, 'rightsRoles', date_from='2999-01-01')
        self.assertEqual(page['total'], 0)
