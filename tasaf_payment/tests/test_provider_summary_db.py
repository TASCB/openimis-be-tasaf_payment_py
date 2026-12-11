from django.db.models import Count
from django.test import TestCase

from tasaf_payment.models import PaylistItem, PaylistItemStatus
from tasaf_payment.reports import add_payment, blank_row
from tasaf_payment.summary import item_rows, provider_code


def reference(items, by=()):
    """The per-item Python summary the SQL replaced."""
    rows, cache = {}, {}
    for item in items.select_related('paylist', 'payment_account__group_beneficiary', 'benefit_consumption'):
        account = item.payment_account
        code = provider_code(account.fsp_name, cache)
        key = tuple(getattr(item.paylist, b.split('__')[1]) for b in by) + (code,)
        add_payment(rows.setdefault(key, blank_row(code)), item.benefit_consumption, account,
                    item.net_amount if item.net_amount is not None else item.amount, item.charge_amount)
    return {k: {**r, 'households': len(r['households'])} for k, r in rows.items()}


class ProviderSummaryDbTest(TestCase):

    def setUp(self):
        from payroll.models import BenefitConsumption
        paylists = list(PaylistItem.objects.filter(is_deleted=False).values('paylist_id')
                        .annotate(n=Count('id')).order_by('-n').values_list('paylist_id', flat=True)[:4])
        self.items = PaylistItem.objects.filter(paylist_id__in=paylists, is_deleted=False)
        benefits = list(self.items.exclude(benefit_consumption__isnull=True)
                        .values_list('benefit_consumption_id', flat=True)[:5])
        if len(benefits) < 5:
            self.skipTest('needs paylists with payees')
        odd = [{'pct_breakdown': {'base_amount': '7000.50', 'young_child_count': 0.5, 'primary_count': '2'}},
               {'pct_breakdown': {'base_amount': 'n/a', 'young_child_amount': 'x', 'raw_total': 1e3}},
               {'pct_breakdown': {'young_child_count': '3', 'secondary_count': 1.9}, 'beneficiary_group_id': ''},
               {'pct_breakdown': {}},
               {}]
        for benefit_id, ext in zip(benefits, odd):
            BenefitConsumption.objects.filter(id=benefit_id).update(json_ext=ext)

    def assert_same(self, new, old):
        self.assertEqual(set(new), set(old))
        for key in old:
            self.assertEqual({k: new[key][k] for k in old[key]}, old[key], key)

    def test_disbursement_rows_match_the_per_item_sum(self):
        by = ('paylist__batch_type',)
        self.assert_same(item_rows(self.items, by=by), reference(self.items, by=by))

    def test_fsp_summary_rows_match_the_per_item_sum(self):
        self.items.update(status=PaylistItemStatus.PROCESSED)
        self.assert_same(item_rows(self.items), reference(self.items))


class EmptyProviderSummaryDbTest(TestCase):

    def test_nothing_to_sum_gives_no_rows(self):
        from tasaf_payment.summary import item_rows
        self.assertEqual(item_rows(PaylistItem.objects.none()), {})
        self.assertEqual(item_rows(PaylistItem.objects.filter(id=None)), {})
