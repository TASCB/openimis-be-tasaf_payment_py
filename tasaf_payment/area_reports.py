import csv
import io
from decimal import Decimal

from django.db.models import Count, DecimalField, F, Q, Sum
from django.db.models.functions import Coalesce

from tasaf_payment.compliance import as_decimal
from tasaf_payment.masking import number_for
from tasaf_payment.models import PaylistItem, PaylistItemStatus
from tasaf_payment.payee_code import PayeeCodeError, encode_hhid
from tasaf_payment.reports import cycle_q, item_breakdown
from tasaf_payment.scope import ITEM_HOUSEHOLD_LOCATION, location_q

LEVELS = ('region', 'district', 'ward', 'village')
LEVEL_OF_TYPE = {'R': 'region', 'D': 'district', 'W': 'ward', 'V': 'village'}
PATH = {
    'village': ITEM_HOUSEHOLD_LOCATION,
    'ward': ITEM_HOUSEHOLD_LOCATION + '__parent',
    'district': ITEM_HOUSEHOLD_LOCATION + '__parent__parent',
    'region': ITEM_HOUSEHOLD_LOCATION + '__parent__parent__parent',
}
GROUP = 'payment_account__group_beneficiary__group'
WITHDRAWN = Q(status=PaylistItemStatus.WITHDRAWN)
MONEY = DecimalField(max_digits=18, decimal_places=2)
NET = Coalesce(F('net_amount'), F('amount'), output_field=MONEY)

SUMMARY_COLUMNS = ['area', 'parent', 'paylists', 'households', 'payees', 'generated', 'charges', 'net',
                   'paid', 'paid_amount', 'pending', 'unapplied', 'withdrawn']
LIST_COLUMNS = ['hhid', 'representative', 'region', 'district', 'ward', 'village', 'fsp', 'account', 'status',
                'amount', 'charge', 'net', 'settled']
MAX_PAGE_SIZE = 100
SLIP_LIMIT = 2000


class AreaReportError(ValueError):
    pass


def _items(user, payment_cycle_id=None, destination=None, date_from=None, date_to=None, location_uuid=None,
           search=None):
    qs = PaylistItem.objects.filter(is_deleted=False, paylist__is_deleted=False)
    scope_q = location_q(user, ITEM_HOUSEHOLD_LOCATION)
    if scope_q is not None:
        qs = qs.filter(scope_q)
    if payment_cycle_id:
        qs = qs.filter(cycle_q(payment_cycle_id))
    if destination:
        qs = qs.filter(paylist__destination=destination)
    if date_from:
        qs = qs.filter(paylist__generated_at__date__gte=date_from)
    if date_to:
        qs = qs.filter(paylist__generated_at__date__lte=date_to)
    if location_uuid:
        location = _location(location_uuid)
        if location is None:
            return qs.none()
        location_id = location.id
        qs = qs.filter(Q(**{f'{PATH["village"]}_id': location_id}) | Q(**{f'{PATH["ward"]}_id': location_id})
                       | Q(**{f'{PATH["district"]}_id': location_id}) | Q(**{f'{PATH["region"]}_id': location_id}))
    if search:
        qs = qs.filter(Q(**{f'{GROUP}__code__icontains': search.strip()})
                       | Q(payment_account__account_number=search.strip()))
    return qs


def _location(location_uuid):
    from location.models import Location
    return Location.objects.filter(uuid__iexact=str(location_uuid), validity_to__isnull=True).first()


def _breadcrumb(location_uuid):
    location = _location(location_uuid) if location_uuid else None
    chain = []
    while location is not None:
        chain.insert(0, {'uuid': str(location.uuid), 'name': location.name,
                         'level': LEVEL_OF_TYPE.get(location.type, '')})
        location = location.parent
    return chain


def csv_cell(value):
    return f"'{value}" if isinstance(value, str) and value[:1] in ('=', '+', '-', '@', '\t', '\r') else value


def as_number(value):
    return float(value) if isinstance(value, Decimal) else (value or 0)


def generation_summary(user, level='region', **filters):
    if level not in LEVELS:
        raise AreaReportError(f'Unknown level: {level}')
    path = PATH[level]
    qs = _items(user, **filters)
    measures = {
        'paylists': Count('paylist', distinct=True),
        'households': Count(GROUP, distinct=True, filter=~WITHDRAWN),
        'payees': Count('id', filter=~WITHDRAWN),
        'generated': Sum('amount', filter=~WITHDRAWN),
        'charges': Sum('charge_amount', filter=~WITHDRAWN),
        'net': Sum(NET, filter=~WITHDRAWN),
        'paid': Count('id', filter=Q(status=PaylistItemStatus.PROCESSED)),
        'paid_amount': Sum(NET, filter=Q(status=PaylistItemStatus.PROCESSED)),
        'pending': Count('id', filter=Q(status=PaylistItemStatus.PENDING)),
        'unapplied': Count('id', filter=Q(status=PaylistItemStatus.UNAPPLIED)),
        'withdrawn': Count('id', filter=WITHDRAWN),
    }
    parent = f'{path}__parent__name' if level != 'region' else None
    keys = [f'{path}__uuid', f'{path}__name'] + ([parent] if parent else [])
    rows = []
    for row in qs.values(*keys).annotate(**measures).order_by(f'{path}__name'):
        rows.append({
            'uuid': str(row[f'{path}__uuid']) if row[f'{path}__uuid'] else None,
            'area': row[f'{path}__name'] or '',
            'parent': (row[parent] or '') if parent else '',
            **{key: as_number(row[key]) for key in measures},
        })
    totals = {key: as_number(value) for key, value in qs.aggregate(**measures).items()}
    return {'level': level, 'columns': SUMMARY_COLUMNS, 'rows': rows, 'totals': totals,
            'breadcrumb': _breadcrumb(filters.get('location_uuid'))}


def generation_summary_csv(user, level='region', **filters):
    report = generation_summary(user, level, **filters)
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow([level if c == 'area' else c for c in SUMMARY_COLUMNS])
    for row in report['rows']:
        writer.writerow([csv_cell(row[c]) for c in SUMMARY_COLUMNS])
    writer.writerow(['TOTAL', ''] + [report['totals'][c] for c in SUMMARY_COLUMNS[2:]])
    return out.getvalue()


def _list_queryset(user, status=None, **filters):
    qs = _items(user, **filters)
    if status:
        qs = qs.filter(status=status)
    return qs.order_by(f'{PATH["village"]}__name', f'{GROUP}__code', 'id')


def _representatives(group_ids):
    from individual.models import GroupIndividual
    names = {}
    for group_id, first, last in (GroupIndividual.objects
                                  .filter(group_id__in=group_ids, is_deleted=False, recipient_type='PRIMARY')
                                  .values_list('group_id', 'individual__first_name', 'individual__last_name')):
        name = f"{first or ''} {last or ''}".strip()
        if name:
            names.setdefault(group_id, name)
    return names


ITEM_FIELDS = (
    'id', 'status', 'amount', 'net_amount', 'charge_amount', 'settled_at', 'benefit_consumption__json_ext',
    'payment_account__fsp_name', 'payment_account__account_number', f'{GROUP}_id', f'{GROUP}__code',
    f'{PATH["village"]}__name', f'{PATH["ward"]}__name', f'{PATH["district"]}__name', f'{PATH["region"]}__name',
)


def _list_rows(user, items):
    names = _representatives({item[f'{GROUP}_id'] for item in items if item[f'{GROUP}_id']})
    rows = []
    for item in items:
        amount = as_decimal(item['amount'])
        net = item['net_amount'] if item['net_amount'] is not None else item['amount']
        rows.append({
            'id': str(item['id']),
            'hhid': item[f'{GROUP}__code'] or '',
            'representative': names.get(item[f'{GROUP}_id'], ''),
            'region': item[f'{PATH["region"]}__name'] or '',
            'district': item[f'{PATH["district"]}__name'] or '',
            'ward': item[f'{PATH["ward"]}__name'] or '',
            'village': item[f'{PATH["village"]}__name'] or '',
            'fsp': item['payment_account__fsp_name'] or '',
            'account': number_for(user, item['payment_account__account_number'] or ''),
            'status': item['status'],
            'amount': float(amount),
            'charge': float(as_decimal(item['charge_amount'])),
            'net': float(as_decimal(net)),
            'settled': item['settled_at'].isoformat() if item['settled_at'] else None,
            'breakdown': item['benefit_consumption__json_ext'],
        })
    return rows


def _itemised(qs, rows):
    periods = {str(item_id): (own_start or payroll_start, own_end or payroll_end)
               for item_id, own_start, own_end, payroll_start, payroll_end in qs.filter(
                   id__in=[row['id'] for row in rows]).values_list(
                   'id', 'paylist__payment_cycle__start_date', 'paylist__payment_cycle__end_date',
                   'paylist__payroll__payment_cycle__start_date', 'paylist__payroll__payment_cycle__end_date')}
    for row in rows:
        payments, deductions = item_breakdown(row['amount'], row['charge'], row.pop('breakdown'))
        start, end = periods.get(row['id'], (None, None))
        row.update({
            'payments': _listed(payments),
            'deductions': _listed(deductions),
            'payCode': _pay_code(row['hhid']),
            'periodStart': start.isoformat() if start else None,
            'periodEnd': end.isoformat() if end else None,
        })
    return rows


def payment_list(user, page=0, page_size=25, status=None, **filters):
    qs = _list_queryset(user, status, **filters)
    page_size = max(1, min(int(page_size or 25), MAX_PAGE_SIZE))
    start = max(0, int(page or 0)) * page_size
    rows = _list_rows(user, list(qs.values(*ITEM_FIELDS)[start:start + page_size]))
    return {'columns': LIST_COLUMNS, 'rows': _itemised(qs, rows), 'total': qs.count()}


def payment_list_csv(user, status=None, **filters):
    from tasaf_payment.apps import TasafPaymentConfig
    limit = int(TasafPaymentConfig.audit_report_export_limit or 50000)
    rows = _list_rows(user, list(_list_queryset(user, status, **filters).values(*ITEM_FIELDS)[:limit]))
    keys = []
    for row in rows:
        payments, deductions = item_breakdown(row['amount'], row['charge'], row.pop('breakdown'))
        row.update({f'payment:{k}': float(v) for k, v in payments.items() if v})
        row.update({f'deduction:{k}': float(v) for k, v in deductions.items() if v})
        keys += [k for k in row if ':' in k and k not in keys]
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(LIST_COLUMNS + keys)
    for row in rows:
        writer.writerow([csv_cell(row.get(c, '')) for c in LIST_COLUMNS + keys])
    return out.getvalue()


def _pay_code(hhid):
    try:
        return encode_hhid(hhid)
    except PayeeCodeError:
        return hhid


def _listed(side):
    return [{'key': key, 'amount': float(value)} for key, value in side.items() if value]


def slip_rows(user, status=None, **filters):
    qs = _list_queryset(user, status, **filters).exclude(WITHDRAWN)
    total = qs.count()
    if total > SLIP_LIMIT:
        raise AreaReportError(f'{total} payees: narrow the filter to at most {SLIP_LIMIT} slips')
    return _itemised(qs, _list_rows(user, list(qs.values(*ITEM_FIELDS))))


# ── FR-027: reconciliation per area ────────────────────────────────────────

RECONCILE_COLUMNS = ['area', 'parent', 'sent', 'sent_amount', 'paid', 'paid_amount', 'returned', 'returned_amount',
                     'repaid', 'muse_withdrawn', 'lapsed', 'held', 'unexplained', 'not_reported',
                     'not_reported_amount']
RETURN_PARTS = (('repaid', 'REPAID'), ('muse_withdrawn', 'UNAPPLIED_WITHDRAWN'), ('lapsed', 'LAPSED'),
                ('held', 'HELD'))


def sent_items(user, **filters):
    """Payees on paylists sent to MUSE, less those taken off before sending."""
    return (_items(user, **filters).exclude(paylist__muse_msg_id__isnull=True).exclude(paylist__muse_msg_id='')
            .exclude(WITHDRAWN))


def sent_measures():
    def by(status):
        return Count('id', filter=Q(status=status)), Sum('amount', filter=Q(status=status))
    paid, paid_amount = by(PaylistItemStatus.PROCESSED)
    returned, returned_amount = by(PaylistItemStatus.UNAPPLIED)
    not_reported, not_reported_amount = by(PaylistItemStatus.PENDING)
    return {'sent': Count('id'), 'sent_amount': Sum('amount'), 'paid': paid, 'paid_amount': paid_amount,
            'returned': returned, 'returned_amount': returned_amount,
            'not_reported': not_reported, 'not_reported_amount': not_reported_amount}


def reconciliation_summary(user, level='region', **filters):
    from tasaf_payment.returned import resolution_q
    if level not in LEVELS:
        raise AreaReportError(f'Unknown level: {level}')
    path = PATH[level]
    qs = sent_items(user, **filters)
    measures = sent_measures()
    parent = f'{path}__parent__name' if level != 'region' else None
    keys = [f'{path}__uuid', f'{path}__name'] + ([parent] if parent else [])
    rows = {}
    for row in qs.values(*keys).annotate(**measures).order_by(f'{path}__name'):
        rows[row[f'{path}__uuid']] = {
            'uuid': str(row[f'{path}__uuid']) if row[f'{path}__uuid'] else None,
            'area': row[f'{path}__name'] or '',
            'parent': (row[parent] or '') if parent else '',
            **{key: as_number(row[key]) for key in measures},
            **{key: 0 for key, _ in RETURN_PARTS},
        }
    totals = {key: as_number(value) for key, value in qs.aggregate(**measures).items()}
    returned = qs.filter(status=PaylistItemStatus.UNAPPLIED)
    for key, resolution in RETURN_PARTS:
        part = returned.filter(resolution_q(resolution))
        for row in part.values(f'{path}__uuid').annotate(n=Count('id')):
            if row[f'{path}__uuid'] in rows:
                rows[row[f'{path}__uuid']][key] = row['n']
        totals[key] = part.count()
    for row in [*rows.values(), totals]:
        row['unexplained'] = row['returned'] - sum(row[key] for key, _ in RETURN_PARTS)
    return {'level': level, 'columns': RECONCILE_COLUMNS, 'rows': list(rows.values()), 'totals': totals,
            'breadcrumb': _breadcrumb(filters.get('location_uuid'))}


def reconciliation_summary_csv(user, level='region', **filters):
    report = reconciliation_summary(user, level, **filters)
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow([level if c == 'area' else c for c in RECONCILE_COLUMNS])
    for row in report['rows']:
        writer.writerow([csv_cell(row[c]) for c in RECONCILE_COLUMNS])
    writer.writerow(['TOTAL', ''] + [report['totals'][c] for c in RECONCILE_COLUMNS[2:]])
    return out.getvalue()
