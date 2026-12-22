import uuid

from django.db import IntegrityError, transaction
from django.db.models import Count, Q

from tasaf_payment.apps import TasafPaymentConfig
from tasaf_payment.models import (
    PRE_AUDIT_HELD, PRE_AUDIT_OPEN as OPEN, PreAuditAttachment, PreAuditFinding, PreAuditFindingHousehold,
    PreAuditFindingMessage, PreAuditFindingStatus as S,
)

KINDS = ('OVERPAID', 'UNDERPAID', 'DATA_ERROR', 'SAME_HOUSEHOLD', 'SAME_ACCOUNT', 'SAME_PERSON', 'DATA_UPDATE')
SENT, CORRECTED, SENT_BACK, ACCEPTED, EXCLUDED = 'SENT', 'CORRECTED', 'SENT_BACK', 'ACCEPTED', 'EXCLUDED'
REVIEW = {ACCEPTED: S.ACCEPTED, SENT_BACK: S.SENT_BACK, EXCLUDED: S.EXCLUDED}


class FindingError(Exception):
    pass


def _person(user):
    i_user = getattr(user, 'i_user', None)
    name = ' '.join(filter(None, [getattr(i_user, 'other_names', None), getattr(i_user, 'last_name', None)]))
    return name or getattr(user, 'username', None) or '?'


def _require(user, perms):
    if not user.has_perms(perms):
        raise FindingError('You are not allowed to do this')


def _attachment_error(upload):
    ext = upload.name.rsplit('.', 1)[-1].lower() if '.' in upload.name else ''
    allowed = TasafPaymentConfig.pre_audit_attachment_extensions or []
    if allowed and ext not in allowed:
        return f'{upload.name}: .{ext or "?"} files are not allowed. Allowed: {", ".join(allowed)}'
    max_mb = TasafPaymentConfig.pre_audit_attachment_max_mb
    if max_mb and upload.size > max_mb * 1024 * 1024:
        return f'{upload.name} is larger than {max_mb} MB'
    return None


def _check_files(files):
    limit = TasafPaymentConfig.pre_audit_attachment_max_files
    if limit and len(files) > limit:
        raise FindingError(f'Attach at most {limit} files')
    errors = [e for e in (_attachment_error(f) for f in files) if e]
    if errors:
        raise FindingError('; '.join(errors))


def _ids(values):
    try:
        return [uuid.UUID(str(v)) for v in values]
    except (TypeError, ValueError, AttributeError):
        raise FindingError('Not a finding id')


def _message(user, finding, action, note, files, stored):
    message = PreAuditFindingMessage(finding=finding, action=action, note=note or '')
    message.save(user=user)
    for i, upload in enumerate(files):
        attachment = PreAuditAttachment(message=message, file_name=upload.name[:255],
                                        file_type=(getattr(upload, 'content_type', '') or '')[:100],
                                        size=upload.size)
        if i < len(stored):
            attachment.file = stored[i]
        else:
            upload.seek(0)
            attachment.file = upload
        attachment.save(user=user)
        if i == len(stored):
            stored.append(attachment.file.name)
    return message


def _emit(event, cycle_id, findings, recipients=None):
    from tasaf_payment.events import emit_pre_audit_event
    emit_pre_audit_event(event, cycle_id, findings, recipients or [])


def send(user, payment_cycle_id, items, note='', files=()):
    from individual.models import Group
    from payment_cycle.models import PaymentCycle
    _require(user, TasafPaymentConfig.gql_pre_audit_send_perms)
    _check_files(files)
    payment_cycle_id = (_ids([payment_cycle_id]) if payment_cycle_id else [None])[0]
    if not payment_cycle_id or not PaymentCycle.objects.filter(id=payment_cycle_id, is_deleted=False).exists():
        raise FindingError('Unknown payment window')
    if not items or not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise FindingError('Choose at least one finding')
    if any(not isinstance(i.get('households') or [], list) for i in items):
        raise FindingError('Not a pre-audit finding')
    group_ids = {str(h.get('group_id')) for item in items for h in item.get('households') or [] if isinstance(h, dict)}
    known = {str(g) for g in Group.objects.filter(id__in=_ids(group_ids), is_deleted=False)
             .values_list('id', flat=True)}
    open_keys = set(PreAuditFinding.objects.filter(payment_cycle_id=payment_cycle_id, is_deleted=False,
                                                   status__in=OPEN).values_list('kind', 'key'))
    created, skipped, stored = [], 0, []
    with transaction.atomic():
        for item in items:
            kind, key = item.get('kind'), str(item.get('key') or '')[:255]
            households = [h for h in item.get('households') or []
                          if isinstance(h, dict) and str(h.get('group_id')) in known]
            if kind not in KINDS or not key or not households:
                raise FindingError(f'Not a pre-audit finding: {kind} {key}')
            if (kind, key) in open_keys:
                skipped += 1
                continue
            try:
                with transaction.atomic():
                    finding = PreAuditFinding(payment_cycle_id=payment_cycle_id, kind=kind, key=key,
                                              detail=item.get('detail') or {})
                    finding.save(user=user)
            except IntegrityError:  # another auditor sent it a moment ago (one open finding per kind and key)
                skipped += 1
                continue
            for h in households:
                PreAuditFindingHousehold(finding=finding, group_id=h['group_id'],
                                         hhid=str(h.get('hhid') or '')[:255]).save(user=user)
            _message(user, finding, SENT, note, files, stored)
            open_keys.add((kind, key))
            created.append(finding)
    if created:
        _emit(SENT, payment_cycle_id, created)
    return {'sent': len(created), 'already_open': skipped}


def _findings(ids, statuses):
    if not ids or not isinstance(ids, list):
        raise FindingError('Choose at least one finding')
    ids = set(_ids(ids))
    found = list(PreAuditFinding.objects.filter(id__in=ids, is_deleted=False).select_for_update())
    if len(found) != len(ids):
        raise FindingError('Some findings were not found')
    wrong = [f for f in found if f.status not in statuses]
    if wrong:
        raise FindingError(f'{len(wrong)} finding(s) are not waiting for this step')
    return found


def _users_of(findings, action):
    from core.models import User
    ids = PreAuditFindingMessage.objects.filter(finding__in=findings, action=action, is_deleted=False) \
        .values('user_created_id')
    return list(User.objects.filter(id__in=ids))


def answer(user, finding_ids, note, files):
    _require(user, TasafPaymentConfig.gql_pre_audit_answer_perms)
    if not (note or '').strip():
        raise FindingError('Say what was corrected')
    if not files:
        raise FindingError('Attach the evidence of the correction')
    _check_files(files)
    with transaction.atomic():
        found, stored = _findings(finding_ids, (S.WITH_PCT, S.SENT_BACK)), []
        for finding in found:
            _message(user, finding, CORRECTED, note, files, stored)
            finding.status = S.CORRECTED
            finding.save(user=user)
    _emit(CORRECTED, found[0].payment_cycle_id, found, _users_of(found, SENT))
    return {'answered': len(found)}


def review(user, finding_ids, decision, note='', files=()):
    _require(user, TasafPaymentConfig.gql_pre_audit_send_perms)
    if decision not in REVIEW:
        raise FindingError('Unknown decision')
    if decision != ACCEPTED and not (note or '').strip():
        raise FindingError('Give the reason')
    _check_files(files)
    allowed = (S.CORRECTED,) if decision != EXCLUDED else OPEN
    with transaction.atomic():
        found = _findings(finding_ids, allowed)
        answered = {m.finding_id: m.user_created_id for m in PreAuditFindingMessage.objects.filter(
            finding__in=found, action=CORRECTED, is_deleted=False).order_by('date_created')}
        if any(answered.get(f.id) == user.id for f in found):
            raise FindingError('You answered one of these findings; another auditor must review it')
        stored = []
        for finding in found:
            _message(user, finding, decision, note, files, stored)
            finding.status = REVIEW[decision]
            finding.save(user=user)
    _emit(decision, found[0].payment_cycle_id, found, _users_of(found, CORRECTED))
    return {'reviewed': len(found)}


def without_held(benefits, cycle):
    from tasaf_payment.window import household_of_benefit
    if cycle is None:
        return benefits, 0
    held = PreAuditFindingHousehold.objects.filter(
        is_deleted=False, finding__is_deleted=False, finding__payment_cycle_id=cycle.id,
        finding__status__in=PRE_AUDIT_HELD).values('group_id')
    if not held.exists():
        return benefits, 0
    ids = list(benefits.annotate(_hh=household_of_benefit()).filter(_hh__in=held).values_list('id', flat=True))
    return (benefits.exclude(id__in=ids), len(ids)) if ids else (benefits, 0)


def _attachments(message):
    return [{'id': str(a.id), 'name': a.file_name, 'type': a.file_type, 'size': a.size}
            for a in message.attachments.all() if not a.is_deleted]


def _row(finding):
    messages = [m for m in finding.messages.all() if not m.is_deleted]
    last = messages[-1] if messages else None
    return {
        'id': str(finding.id), 'kind': finding.kind, 'key': finding.key, 'status': finding.status,
        'detail': finding.detail,
        'households': [{'group_id': str(h.group_id), 'hhid': h.hhid} for h in finding.households.all()
                       if not h.is_deleted],
        'sent_at': messages[0].date_created.isoformat() if messages else None,
        'sent_by': _person(messages[0].user_created) if messages else None,
        'last_action': last.action if last else None,
        'last_at': last.date_created.isoformat() if last else None,
        'last_by': _person(last.user_created) if last else None,
        'files': sum(len(_attachments(m)) for m in messages),
    }


def _prefetched(qs):
    from django.db.models import Prefetch
    return qs.prefetch_related(
        'households',
        Prefetch('messages', queryset=PreAuditFindingMessage.objects.order_by('date_created')
                 .select_related('user_created__i_user').prefetch_related('attachments')))


def findings_page(payment_cycle_id, status=None, kind=None, search=None, offset=0, limit=50):
    qs = PreAuditFinding.objects.filter(payment_cycle_id=payment_cycle_id, is_deleted=False)
    counts = {s: 0 for s, _ in S.choices}
    counts.update(dict(qs.values_list('status').annotate(n=Count('id')).values_list('status', 'n')))
    if status:
        qs = qs.filter(status=status)
    if kind:
        qs = qs.filter(kind=kind)
    if search:
        term = search.strip()
        qs = qs.filter(Q(key__icontains=term) | Q(households__hhid__icontains=term)).distinct()
    total = qs.count()
    page = _prefetched(qs.order_by('-date_created', 'id'))[offset:offset + limit]
    return {'counts': counts, 'total': total, 'rows': [_row(f) for f in page]}


def finding_detail(finding_id):
    finding = _prefetched(PreAuditFinding.objects.filter(id=finding_id, is_deleted=False)).first()
    if finding is None:
        return None
    return {**_row(finding), 'messages': [
        {'action': m.action, 'note': m.note, 'at': m.date_created.isoformat(), 'by': _person(m.user_created),
         'attachments': _attachments(m)}
        for m in finding.messages.all() if not m.is_deleted]}


def finding_keys(payment_cycle_id):
    latest = {}
    rows = (PreAuditFinding.objects.filter(payment_cycle_id=payment_cycle_id, is_deleted=False)
            .order_by('date_created').values_list('kind', 'key', 'status', 'id'))
    for kind, key, status, fid in rows:
        latest[f'{kind}:{key}'] = {'status': status, 'id': str(fid)}
    return latest


def attachment(attachment_id):
    return PreAuditAttachment.objects.filter(id=attachment_id, is_deleted=False,
                                             message__is_deleted=False).first()


def data_updates(payment_cycle_id, location_id=None, status=None, search=None, offset=0, limit=50):
    from case_management.models import PendingDataUpdate, PendingStatus
    from payment_cycle.models import PaymentCycle
    from tasaf_payment.window import window_benefits
    cycle = PaymentCycle.objects.filter(id=payment_cycle_id, is_deleted=False).first()
    if cycle is None:
        return None
    households = window_benefits(payment_cycle_id, location_id).exclude(group_id=None).values('group_id')
    qs = PendingDataUpdate.objects.filter(is_deleted=False, group_id__in=households).filter(
        Q(status=PendingStatus.PENDING) | Q(date_created__date__gte=cycle.start_date)
        | Q(resolved_at__date__gte=cycle.start_date))
    totals = qs.aggregate(households=Count('group_id', distinct=True),
                          **{s: Count('id', filter=Q(status=s)) for s in PendingStatus.values})
    households_count = totals.pop('households')
    counts = {s: n for s, n in totals.items() if n}
    if status:
        qs = qs.filter(status=status)
    if search:
        qs = qs.filter(group__code__icontains=search.strip())
    total = counts.get(status, 0) if status and not search else qs.count() if search else sum(counts.values())
    rows = []
    for u in (qs.select_related('group', 'submitted_by__i_user').order_by('-date_created', 'id')
              [offset:offset + limit]):
        rows.append({
            'id': str(u.id), 'group_id': str(u.group_id), 'hhid': u.group.code if u.group else '',
            'update_type': u.update_type, 'status': u.status, 'review_stage': u.review_stage,
            'channel': u.channel, 'is_proposal': u.is_proposal,
            'submitted_at': u.date_created.isoformat() if u.date_created else None,
            'submitted_by': _person(u.submitted_by) if u.submitted_by_id else None,
            'resolved_at': u.resolved_at.isoformat() if u.resolved_at else None,
        })
    return {'counts': counts, 'households': households_count, 'total': total, 'rows': rows}
