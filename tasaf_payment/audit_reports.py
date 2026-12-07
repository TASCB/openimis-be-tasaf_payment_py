"""Audit reports (SRS RPT-10 and the reports auditors need): read-only, server-paged, masked, CSV."""
import csv
import io

from django.db.models import CharField, F, Q, Value
from django.db.models.functions import Cast

MUTATION_STATUS = {0: 'RECEIVED', 1: 'ERROR', 2: 'SUCCESS'}
MAX_PAGE = 100


class AuditReportError(ValueError):
    pass


def _dates(qs, field, date_from, date_to):
    if date_from:
        qs = qs.filter(**{f'{field}__date__gte': date_from})
    if date_to:
        qs = qs.filter(**{f'{field}__date__lte': date_to})
    return qs


def _iso(value):
    return value.isoformat() if value else None


def _audit_trail(user, date_from, date_to, search):
    from core.models import MutationLog
    qs = _dates(MutationLog.objects.all(), 'request_date_time', date_from, date_to)
    if search:
        qs = qs.filter(Q(client_mutation_label__icontains=search) | Q(user__username__icontains=search))
    qs = qs.order_by('-request_date_time').values(
        'request_date_time', 'user__username', 'client_mutation_label', 'status', 'error')
    return qs, lambda r: {
        'at': _iso(r['request_date_time']), 'user': r['user__username'], 'action': r['client_mutation_label'],
        'status': MUTATION_STATUS.get(r['status'], r['status']), 'error': (r['error'] or '')[:300],
    }


def _approvals(user, date_from, date_to, search):
    from approval.models import ApprovalDecision
    qs = _dates(ApprovalDecision.objects.filter(is_deleted=False), 'decided_at', date_from, date_to)
    if search:
        qs = qs.filter(Q(step__approval_request__flow__name__icontains=search)
                       | Q(step__approval_request__summary__title__icontains=search)
                       | Q(approver__username__icontains=search))
    qs = qs.order_by('-decided_at').values(
        'decided_at', 'step__approval_request__flow__name', 'step__approval_request__summary__title',
        'step__label', 'decision', 'approver__username', 'comment', 'step__approval_request__status')
    return qs, lambda r: {
        'at': _iso(r['decided_at']), 'flow': r['step__approval_request__flow__name'],
        'item': r['step__approval_request__summary__title'], 'step': r['step__label'], 'decision': r['decision'],
        'user': r['approver__username'], 'comment': r['comment'], 'request_status': r['step__approval_request__status'],
    }


def _closure(user, date_from, date_to, search):
    from tasaf_payment.models import CycleClosureEvent
    qs = _dates(CycleClosureEvent.objects.all(), 'at', date_from, date_to)
    if search:
        qs = qs.filter(Q(closure__payment_cycle__code__icontains=search) | Q(username__icontains=search)
                       | Q(note__icontains=search))
    qs = qs.order_by('-at', '-id').values('at', 'closure__payment_cycle__code', 'kind', 'username', 'note')
    return qs, lambda r: {'at': _iso(r['at']), 'cycle': r['closure__payment_cycle__code'], 'event': r['kind'],
                          'user': r['username'], 'note': r['note']}


def _outstanding(user, date_from, date_to, search):
    from tasaf_payment.closure import NOT_ACCEPTED_YET
    from tasaf_payment.masking import number_for
    from tasaf_payment.models import PaylistItem, PaylistItemStatus, awaiting_action
    from tasaf_payment.scope import ITEM_HOUSEHOLD_LOCATION, scope
    unreported = Q(status=PaylistItemStatus.PENDING) & ~Q(paylist__status__in=(
        *NOT_ACCEPTED_YET, 'PENDING_APPROVAL', 'REJECTED', 'REJECTED_AT_APPROVAL'))
    qs = PaylistItem.objects.filter(awaiting_action() | unreported, is_deleted=False, paylist__is_deleted=False)
    qs = _dates(scope(qs, user, ITEM_HOUSEHOLD_LOCATION), 'paylist__generated_at', date_from, date_to)
    if search:
        qs = qs.filter(Q(paylist__payment_cycle__code__icontains=search)
                       | Q(payment_account__group_beneficiary__group__code__icontains=search)
                       | Q(paylist__muse_batch_reference__icontains=search))
    qs = qs.order_by('paylist__generated_at', 'id').values(
        'paylist__payment_cycle__code', 'paylist__muse_batch_reference', 'paylist__generated_at',
        'payment_account__group_beneficiary__group__code', 'payment_account__fsp_name',
        'payment_account__account_number', 'amount', 'status')
    return qs, lambda r: {
        'cycle': r['paylist__payment_cycle__code'], 'paylist': r['paylist__muse_batch_reference'],
        'generated': _iso(r['paylist__generated_at']), 'hhid': r['payment_account__group_beneficiary__group__code'],
        'fsp': r['payment_account__fsp_name'], 'account': number_for(user, r['payment_account__account_number']),
        'amount': float(r['amount'] or 0),
        'state': 'UNAPPLIED_UNDECIDED' if r['status'] != PaylistItemStatus.PENDING else 'NOT_REPORTED',
    }


def _account_changes(user, date_from, date_to, search):
    from case_management.models import PaymentChangeAudit
    from tasaf_payment.masking import json_for
    qs = _dates(PaymentChangeAudit.objects.filter(is_deleted=False), 'date_created', date_from, date_to)
    if search:
        qs = qs.filter(Q(group_beneficiary__group__code__icontains=search) | Q(reason_text__icontains=search)
                       | Q(user_created__username__icontains=search))
    qs = qs.order_by('-date_created').values(
        'date_created', 'group_beneficiary__group__code', 'change_type', 'is_material', 'reason_code',
        'reason_text', 'channel', 'changed_fields', 'user_created__username')

    def row(r):
        fields = json_for(user, r['changed_fields'] or {})
        changes = '; '.join(
            f"{k}: {(v or {}).get('before', '')} → {(v or {}).get('after', '')}" if isinstance(v, dict) else k
            for k, v in (fields.items() if isinstance(fields, dict) else []))
        return {'at': _iso(r['date_created']), 'hhid': r['group_beneficiary__group__code'],
                'change': r['change_type'], 'material': r['is_material'],
                'reason': ' — '.join(x for x in (r['reason_code'], r['reason_text']) if x),
                'channel': r['channel'], 'fields': changes, 'user': r['user_created__username']}
    return qs, row


def _rights_roles(user, date_from, date_to, search):
    from core.models import RoleRight, UserRole

    def part(model, kind, at, subject, obj):
        qs = model.objects.filter(legacy_id__isnull=True, **{f'{at}__isnull': False})
        qs = _dates(qs, at, date_from, date_to)
        if search:
            qs = qs.filter(Q(**{f'{subject}__icontains': search}) | Q(**{f'{obj}__icontains': search}))
        return qs.annotate(at=F(at), kind=Value(kind, output_field=CharField()),
                           subject=Cast(subject, CharField()), object=Cast(obj, CharField()),
                           by=F('audit_user_id')).values('at', 'kind', 'subject', 'object', 'by')

    parts = [part(UserRole, 'ROLE_GIVEN', 'validity_from', 'user__login_name', 'role__name'),
             part(UserRole, 'ROLE_REMOVED', 'validity_to', 'user__login_name', 'role__name'),
             part(RoleRight, 'RIGHT_ADDED', 'validity_from', 'role__name', 'right_id'),
             part(RoleRight, 'RIGHT_REMOVED', 'validity_to', 'role__name', 'right_id')]
    qs = parts[0].union(*parts[1:], all=True).order_by('-at')
    return qs, lambda r: {'at': _iso(r['at']), 'change': r['kind'], 'subject': r['subject'],
                          'object': r['object'], 'by': r['by']}


REPORTS = {
    'auditTrail': (_audit_trail, ['at', 'user', 'action', 'status', 'error']),
    'approvals': (_approvals, ['at', 'flow', 'item', 'step', 'decision', 'user', 'comment', 'request_status']),
    'closure': (_closure, ['at', 'cycle', 'event', 'user', 'note']),
    'outstanding': (_outstanding, ['cycle', 'paylist', 'generated', 'hhid', 'fsp', 'account', 'amount', 'state']),
    'accountChanges': (_account_changes, ['at', 'hhid', 'change', 'material', 'reason', 'channel', 'fields',
                                          'user']),
    'rightsRoles': (_rights_roles, ['at', 'change', 'subject', 'object', 'by']),
}


def _query(user, kind, date_from, date_to, search):
    if kind not in REPORTS:
        raise AuditReportError('tasaf_payment.error.audit_report_unknown')
    build, columns = REPORTS[kind]
    qs, row = build(user, date_from, date_to, (search or '').strip())
    return qs, row, columns


def _logins(rows):
    from core.models import InteractiveUser
    ids = {r['by'] for r in rows if r.get('by')}
    names = dict(InteractiveUser.objects.filter(id__in=ids).values_list('id', 'login_name'))
    for r in rows:
        if 'by' in r:
            r['by'] = names.get(r['by'], r['by'])
    return rows


def report_page(user, kind, date_from=None, date_to=None, search=None, page=0, page_size=25):
    qs, row, columns = _query(user, kind, date_from, date_to, search)
    page_size = max(1, min(int(page_size or 25), MAX_PAGE))
    start = max(0, int(page or 0)) * page_size
    return {'columns': columns, 'total': qs.count(),
            'rows': _logins([row(r) for r in qs[start:start + page_size]])}


def report_csv(user, kind, date_from=None, date_to=None, search=None):
    from tasaf_payment.apps import TasafPaymentConfig
    limit = int(TasafPaymentConfig.audit_report_export_limit or 50000)
    qs, row, columns = _query(user, kind, date_from, date_to, search)
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=columns, extrasaction='ignore')
    writer.writeheader()
    writer.writerows(_logins([row(r) for r in qs[:limit]]))
    return out.getvalue()
