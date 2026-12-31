"""One household's payments across all its accounts, newest first."""
import csv
import io

from django.db.models import Count, F, Q, Sum
from django.db.models.functions import Coalesce

from tasaf_payment.area_reports import GROUP, MAX_PAGE_SIZE, MONEY, NET, as_number, csv_cell
from tasaf_payment.masking import number_for
from tasaf_payment.models import PAYLIST_ITEM_RETURNED_STATUSES, PaylistItem, PaylistItemStatus
from tasaf_payment.returned import latest_reason, resolution_of
from tasaf_payment.scope import ITEM_HOUSEHOLD_LOCATION, scope

COLUMNS = ['window', 'generated', 'fsp', 'account', 'amount', 'charge', 'net', 'status', 'outcome', 'reason',
           'settled', 'reference']


def _items(user, group_id):
    return scope(PaylistItem.objects.filter(
        is_deleted=False, paylist__is_deleted=False, **{f'{GROUP}_id': group_id}), user, ITEM_HOUSEHOLD_LOCATION)


def _rows(user, qs):
    items = (qs.select_related('payment_account', 'paylist__payment_cycle', 'paylist__payroll__payment_cycle')
             .prefetch_related('return_feedbacks')
             .order_by(F('paylist__generated_at').desc(nulls_last=True), '-date_created', 'id'))
    for item in items:
        paylist = item.paylist
        cycle = paylist.payment_cycle or (paylist.payroll.payment_cycle if paylist.payroll else None)
        account = item.payment_account
        net = item.net_amount if item.net_amount is not None else item.amount
        returned = item.status == PaylistItemStatus.UNAPPLIED
        yield {
            'id': str(item.id),
            'window': cycle.code if cycle else '',
            'generated': paylist.generated_at.isoformat() if paylist.generated_at else None,
            'fsp': account.fsp_name or '',
            'account': number_for(user, account.account_number or ''),
            'amount': as_number(item.amount),
            'charge': as_number(item.charge_amount),
            'net': as_number(net),
            'status': item.status,
            'outcome': resolution_of(item) if item.status in PAYLIST_ITEM_RETURNED_STATUSES else None,
            'reason': latest_reason(item) if returned else (item.return_reason or ''),
            'settled': item.settled_at.isoformat() if item.settled_at else None,
            'reference': item.muse_reference or '',
        }


def _totals(qs):
    def part(status):
        chosen = Q(status=status)
        return Count('id', filter=chosen), Coalesce(Sum(NET, filter=chosen), 0, output_field=MONEY)

    paid, paid_amount = part(PaylistItemStatus.PROCESSED)
    returned, returned_amount = part(PaylistItemStatus.UNAPPLIED)
    pending, pending_amount = part(PaylistItemStatus.PENDING)
    withdrawn, withdrawn_amount = part(PaylistItemStatus.WITHDRAWN)
    totals = qs.aggregate(
        total=Count('id'), accounts=Count('payment_account', distinct=True), paid=paid, paid_amount=paid_amount,
        returned=returned, returned_amount=returned_amount, pending=pending, pending_amount=pending_amount,
        withdrawn=withdrawn, withdrawn_amount=withdrawn_amount)
    return {key: as_number(value) for key, value in totals.items()}


def household_payments(user, group_id, page=0, page_size=10):
    qs = _items(user, group_id)
    page_size = max(1, min(int(page_size or 10), MAX_PAGE_SIZE))
    start = max(0, int(page or 0)) * page_size
    totals = _totals(qs)
    ids = list(qs.order_by(F('paylist__generated_at').desc(nulls_last=True), '-date_created', 'id')
               .values_list('id', flat=True)[start:start + page_size])
    return {'rows': list(_rows(user, PaylistItem.objects.filter(id__in=ids))), 'total': totals.pop('total'),
            'totals': totals}


def household_payments_csv(user, group_id):
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(COLUMNS)
    for row in _rows(user, _items(user, group_id)):
        writer.writerow([csv_cell(row[c]) if row[c] is not None else '' for c in COLUMNS])
    return out.getvalue()
