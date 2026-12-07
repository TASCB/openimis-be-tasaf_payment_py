from django.db.models import Count, Q


def _iso(value):
    return value.isoformat() if value else None


def request_rows(status=None, offset=0, limit=50, fsp=None):
    from tasaf_payment.models import GepgItemStatus, GepgVerificationRequest
    qs = GepgVerificationRequest.objects.all()
    if status:
        qs = qs.filter(status=status)
    if fsp:
        qs = qs.filter(fsp_code=fsp)
    total = qs.count()
    qs = qs.annotate(
        answered=Count('items', filter=Q(items__status=GepgItemStatus.ANSWERED)),
        verified=Count('items', filter=Q(items__decision='VERIFIED')),
        failed=Count('items', filter=Q(items__decision='FAILED')),
        manual=Count('items', filter=Q(items__decision='MANUAL')),
        unchecked=Count('items', filter=Q(items__decision='UNCHECKED')),
    )
    offset, limit = max(0, int(offset or 0)), max(1, min(int(limit or 50), 500))
    rows = [{
        'acc_verif_id': r.acc_verif_id, 'fsp_code': r.fsp_code, 'bic': r.bic, 'status': r.status,
        'status_code': r.status_code, 'status_desc': r.status_desc, 'item_count': r.item_count,
        'answered': r.answered, 'verified': r.verified, 'failed': r.failed, 'manual': r.manual,
        'unchecked': r.unchecked,
        'attempts': r.attempts, 'requested_by': r.requested_by, 'after_change': r.after_change,
        'esb_request_id': r.esb_request_id,
        'created_at': _iso(r.created_at), 'sent_at': _iso(r.sent_at), 'answered_at': _iso(r.answered_at),
    } for r in qs.order_by('-created_at', '-id')[offset:offset + limit]]
    return {'total': total, 'offset': offset, 'rows': rows}


ITEM_FIELDS = ('item_id', 'acc_num', 'expected_name', 'acc_name', 'status', 'acc_sts_code', 'acc_sts_desc',
               'decision', 'answered_at')


def _items(user, acc_verif_id, search='', decision=''):
    from django.db.models import F
    from tasaf_payment.masking import search_q
    from tasaf_payment.models import GepgVerificationItem
    qs = GepgVerificationItem.objects.filter(request__acc_verif_id=acc_verif_id)
    search = (search or '').strip()
    if search:
        qs = qs.filter(search_q(user, 'acc_num', search) | Q(expected_name__icontains=search)
                       | Q(acc_name__icontains=search)
                       | Q(payment_account__group_beneficiary__group__code__icontains=search))
    if decision == 'NONE':
        qs = qs.filter(decision='')
    elif decision:
        qs = qs.filter(decision=decision)
    return qs.order_by('id').annotate(hhid=F('payment_account__group_beneficiary__group__code'))


def item_rows(user, acc_verif_id, offset=0, limit=100, search='', decision=''):
    qs = _items(user, acc_verif_id, search, decision)
    offset, limit = max(0, int(offset or 0)), max(1, min(int(limit or 100), 500))
    rows = list(qs.values(*ITEM_FIELDS, 'hhid')[offset:offset + limit])
    for row in rows:
        row['answered_at'] = _iso(row['answered_at'])
    return {'total': qs.count(), 'offset': offset, 'rows': rows}


EXPORT_COLUMNS = ('No.', 'HHID', 'Account', 'Expected name', 'Name at provider', 'GePG code', 'GePG description',
                  'Result', 'Answered (UTC)')
DECISION_LABELS = {'VERIFIED': 'Verified', 'MANUAL': 'Needs review', 'FAILED': 'Failed',
                   'UNCHECKED': 'Not checked (send again)'}
STATUS_LABELS = {'PENDING': 'Waiting', 'ANSWERED': 'Answered', 'RELEASED': 'Released', 'EXPIRED': 'No answer'}


def export_items(user, acc_verif_id, search='', decision=''):
    """The request's accounts as CSV under the dialog's search and result filter; returns the export name."""
    import csv
    import io
    import uuid

    from django.core.files.base import ContentFile
    from core.models import ExportableQueryModel
    from tasaf_payment.masking import number_for

    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(EXPORT_COLUMNS)
    for row in _items(user, acc_verif_id, search, decision).values(*ITEM_FIELDS, 'hhid').iterator(chunk_size=2000):
        answered = row['answered_at']
        writer.writerow([
            row['item_id'], row['hhid'] or '', number_for(user, row['acc_num']), row['expected_name'], row['acc_name'],
            row['acc_sts_code'], row['acc_sts_desc'],
            DECISION_LABELS.get(row['decision']) or STATUS_LABELS.get(row['status'], row['status']),
            answered.strftime('%Y-%m-%d %H:%M') if answered else '',
        ])
    filename = f"{uuid.uuid4()}.csv"
    record = ExportableQueryModel(
        name=filename, model='GepgVerificationItem', content=ContentFile(out.getvalue().encode('utf-8'), filename),
        user=user, sql_query=f'tasaf_payment.gepg.history.export_items {acc_verif_id}',
        file_format=ExportableQueryModel.FileFormat.CSV)
    record.save()
    return record.name
