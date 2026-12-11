import csv
import io

from django.db import connection
from django.db.models import Count
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from core.models import ExportableQueryModel, User
from tasaf_payment.models import PaylistItem
from tasaf_payment.reports import PAYLIST_ITEM_EXPORT_COLUMNS, export_paylist_items


class PaylistExportDbTest(TestCase):

    def setUp(self):
        paylist_id = (PaylistItem.objects.filter(is_deleted=False).values('paylist_id').annotate(n=Count('id'))
                      .order_by('-n').values_list('paylist_id', flat=True).first())
        self.user = User.objects.filter(username='Admin').first()
        if not paylist_id or not self.user:
            self.skipTest('needs a paylist with items and the Admin user')
        self.items = PaylistItem.objects.filter(paylist_id=paylist_id, is_deleted=False)

    def test_one_line_per_item_in_order_without_reading_household_json(self):
        with CaptureQueriesContext(connection) as queries:
            name = export_paylist_items(self.user, self.items)
        self.assertFalse([q['sql'] for q in queries.captured_queries if '"Json_ext"' in q['sql']])
        lines = list(csv.reader(io.StringIO(ExportableQueryModel.objects.get(name=name).content.read().decode())))
        self.assertEqual(lines[0], list(PAYLIST_ITEM_EXPORT_COLUMNS))
        first = self.items.order_by('date_created', 'id').select_related('benefit_consumption').first()
        self.assertEqual(len(lines) - 1, self.items.count())
        self.assertEqual(lines[1][3], first.benefit_consumption.code)
