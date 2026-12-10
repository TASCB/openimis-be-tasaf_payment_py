"""FR-024: what TASAF sent next to what MUSE reported back, per paylist, and the MUSE replies
that matched no payment or were refused."""
import csv
import io
import json

from django.db.models import Count, Sum

from tasaf_payment.area_reports import as_number, csv_cell, sent_items, sent_measures
from tasaf_payment.scope import ITEM_HOUSEHOLD_LOCATION, location_q

PAYLIST_COLUMNS = ['paylist', 'payroll', 'destination', 'status', 'submitted', 'sent', 'sent_amount',
                   'message_count', 'message_amount', 'matches', 'paid', 'paid_amount', 'returned',
                   'returned_amount', 'not_reported', 'not_reported_amount']
REPLY_COLUMNS = ['received', 'kind', 'type', 'end_to_end_id', 'org_msg_id', 'muse_status', 'paylist', 'reason']
NO_MATCH, NOT_APPLIED = 'NO_MATCH', 'NOT_APPLIED'
MAX_PAGE_SIZE = 100


def _either_case(ids):
    """The log keeps paylist ids as text, written lower or upper case; both forms keep the index usable."""
    return [form for i in ids for form in (str(i).lower(), str(i).upper())]


def _messages(paylist_ids):
    """The last bulk message sent for each paylist: the one MUSE accepted, else the last attempt."""
    from muse_payment_adaptor.models import MuseTransactionLog
    found = {}
    for log in (MuseTransactionLog.objects
                .filter(paylist_uuid__in=_either_case(paylist_ids), direction='OUT',
                        transaction_type='BULK_PAYMENT')
                .order_by('-created_at', '-id').values('paylist_uuid', 'status', 'item_count', 'amount')):
        key = log['paylist_uuid'].lower()
        if key not in found or (log['status'] == 'SUCCESS' and found[key]['status'] != 'SUCCESS'):
            found[key] = log
    return found


def _matches(sent, amount, message, whole_batches):
    if not (message and whole_batches):
        return None
    return message['item_count'] == sent and round(as_number(message['amount']), 2) == round(as_number(amount), 2)


def _page(page, page_size):
    if page_size is None:
        return 0, None
    page_size = max(1, min(int(page_size or 25), MAX_PAGE_SIZE))
    start = max(0, int(page or 0)) * page_size
    return start, start + page_size


def paylists(user, page=0, page_size=25, **filters):
    measures = sent_measures()
    qs = sent_items(user, **filters)
    # A district user sees part of each batch, so the message total cannot match it.
    whole_batches = location_q(user, ITEM_HOUSEHOLD_LOCATION) is None
    start, end = _page(page, page_size)
    rows = list(qs.values('paylist_id', 'paylist__muse_batch_reference', 'paylist__payroll__name',
                          'paylist__destination', 'paylist__status', 'paylist__submitted_at')
                .annotate(**measures)
                .order_by('-paylist__submitted_at', 'paylist__muse_batch_reference', 'paylist_id')[start:end])
    messages = _messages([r['paylist_id'] for r in rows])
    out = []
    for row in rows:
        message = messages.get(str(row['paylist_id']).lower())
        out.append({
            'uuid': str(row['paylist_id']),
            'paylist': row['paylist__muse_batch_reference'] or '',
            'payroll': row['paylist__payroll__name'] or '',
            'destination': row['paylist__destination'],
            'status': row['paylist__status'],
            'submitted': row['paylist__submitted_at'].isoformat() if row['paylist__submitted_at'] else None,
            **{key: as_number(row[key]) for key in measures},
            'message_count': message['item_count'] if message else None,
            'message_amount': as_number(message['amount']) if message and message['amount'] is not None else None,
            'matches': _matches(row['sent'], row['sent_amount'], message, whole_batches),
        })
    totals = {key: as_number(value) for key, value in qs.aggregate(**measures).items()}
    sums = list(qs.values('paylist_id').annotate(n=Count('id'), amount=Sum('amount')))
    messages = _messages([r['paylist_id'] for r in sums]) if whole_batches else {}
    totals['paylists'] = len(sums)
    totals['mismatched'] = sum(1 for r in sums if _matches(
        r['n'], r['amount'], messages.get(str(r['paylist_id']).lower()), whole_batches) is False)
    return out, totals


def _reply_logs(user, payment_cycle_id=None, destination=None, date_from=None, date_to=None, location_uuid=None):
    from muse_payment_adaptor.models import MuseTransactionLog
    qs = MuseTransactionLog.objects.filter(direction='IN', transaction_type__in=('PAYMENT_STATUS', 'RESPONSE'),
                                           status__in=('REJECTED', 'FAILED'))
    if destination and destination != 'MUSE':
        return qs.none()
    if payment_cycle_id or location_uuid:
        ids = sent_items(user, payment_cycle_id=payment_cycle_id, location_uuid=location_uuid) \
            .values_list('paylist_id', flat=True).distinct()
        qs = qs.filter(paylist_uuid__in=_either_case(ids))
    if date_from:
        qs = qs.filter(created_at__date__gte=date_from)
    if date_to:
        qs = qs.filter(created_at__date__lte=date_to)
    return qs.order_by('-created_at', '-id')


def _reply_row(log):
    try:
        message = (json.loads(log['response_body'] or '{}') or {}).get('message') or {}
    except (ValueError, AttributeError):
        message = {}
    body = message.get('messageDetails') or message.get('messageSummary') or {}
    body = body if isinstance(body, dict) else {}
    return {
        'received': log['created_at'].isoformat() if log['created_at'] else None,
        'kind': NOT_APPLIED if log['paylist_uuid'] else NO_MATCH,
        'type': log['transaction_type'],
        'end_to_end_id': log['benefit_code'] or str(body.get('endtoEndId') or body.get('endToEndId') or ''),
        'org_msg_id': str(body.get('orgMsgId') or ''),
        'muse_status': str(body.get('status') or ''),
        'paylist': log['batch_reference'] or '',
        'reason': log['error_message'] or '',
    }


REPLY_FIELDS = ('created_at', 'paylist_uuid', 'transaction_type', 'benefit_code', 'batch_reference',
                'error_message', 'response_body')


def replies(user, page=0, page_size=25, **filters):
    """Only for users who see every district: a reply that matched nothing has no household to scope by."""
    if location_q(user, ITEM_HOUSEHOLD_LOCATION) is not None:
        return {'visible': False, 'rows': [], 'total': 0}
    qs = _reply_logs(user, **filters)
    start, end = _page(page, page_size)
    return {'visible': True, 'columns': REPLY_COLUMNS, 'total': qs.count(),
            'no_match': qs.filter(paylist_uuid='').count(),
            'rows': [_reply_row(log) for log in qs.values(*REPLY_FIELDS)[start:end]]}


def report(user, page=0, page_size=25, replies_page=0, replies_page_size=25, **filters):
    rows, totals = paylists(user, page, page_size, **filters)
    return {'columns': PAYLIST_COLUMNS, 'rows': rows, 'totals': totals,
            'replies': replies(user, replies_page, replies_page_size, **filters)}


def report_csv(user, part='paylists', **filters):
    from tasaf_payment.apps import TasafPaymentConfig
    out = io.StringIO()
    writer = csv.writer(out)
    if part == 'replies':
        writer.writerow(REPLY_COLUMNS)
        if location_q(user, ITEM_HOUSEHOLD_LOCATION) is None:
            limit = int(TasafPaymentConfig.audit_report_export_limit or 50000)
            for log in _reply_logs(user, **filters).values(*REPLY_FIELDS)[:limit]:
                row = _reply_row(log)
                writer.writerow([csv_cell(row[c]) for c in REPLY_COLUMNS])
        return out.getvalue()
    rows, totals = paylists(user, page_size=None, **filters)
    writer.writerow(PAYLIST_COLUMNS)
    for row in rows:
        writer.writerow([csv_cell('' if row[c] is None else row[c]) for c in PAYLIST_COLUMNS])
    writer.writerow(['TOTAL', '', '', '', ''] + [totals.get(c, '') for c in PAYLIST_COLUMNS[5:]])
    return out.getvalue()
