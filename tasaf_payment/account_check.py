import csv
import io
import logging
import uuid as _uuid
from datetime import datetime, timezone
from types import SimpleNamespace

from django.db import transaction

from tasaf_payment.masking import number_for
from tasaf_payment.models import (
    AccountCheckJob, AccountCheckResult, AccountCheckRow, AccountCheckSource, AccountCheckStatus,
)

logger = logging.getLogger(__name__)

HEADERS = {
    'hhid': ('hhid', 'household id', 'household'),
    'name': ('name', 'full name', 'account name'),
    'account_number': ('account number', 'account_number', 'accountnumber', 'account', 'phone', 'msisdn'),
    'fsp': ('fsp', 'fsp name', 'fsp_name', 'provider', 'bank'),
}
REQUIRED = ('name', 'account_number', 'fsp')
EXPORT_COLUMNS = ['HHID', 'Name (uploaded)', 'Account number', 'FSP', 'Name at provider', 'Match (%)',
                  'Status', 'Reason']
RESULT_LABELS = {
    AccountCheckResult.INVALID: 'Not sent (invalid row)',
    AccountCheckResult.WAITING: 'Waiting for an answer',
    AccountCheckResult.VERIFIED: 'Verified',
    AccountCheckResult.REVIEW: 'Check manually',
    AccountCheckResult.NAME_MISMATCH: 'Name mismatch',
    AccountCheckResult.NOT_FOUND: 'Account not found / invalid',
    AccountCheckResult.DORMANT: 'Account dormant',
    AccountCheckResult.PROVIDER_ERROR: 'Provider error',
    AccountCheckResult.NO_ANSWER: 'No answer',
}


class AccountCheckError(Exception):
    pass


CHANNELS = ('GEPG', 'TIPS')


def channel():
    from tasaf_payment.tips.setup import route
    return route()


def _channel_problem(code, channel_name, bics, tips_codes):
    if channel_name == 'TIPS':
        return '' if tips_codes.get(code) else f'{code} has no TIPS FSP code (Integrations ▸ TIPS)'
    return '' if bics.get(code) else f'{code} has no BIC in FSP providers'


def _channel_lookups():
    from tasaf_payment.models import FspProfile
    from tasaf_payment.tips.setup import settings_values
    bics = {p.fsp_code: p.bic for p in FspProfile.objects.filter(is_deleted=False).exclude(bic='')}
    return bics, settings_values().get('fsp_codes') or {}


def max_rows():
    from tasaf_payment.apps import TasafPaymentConfig
    return int(getattr(TasafPaymentConfig, 'account_check_max_rows', 50000) or 50000)


# ── Upload ──────────────────────────────────────────────────────────────────

def _records(content):
    text = content.decode('utf-8-sig', errors='replace') if isinstance(content, bytes) else content
    sample = text[:4096]
    delimiter = ';' if sample.count(';') > sample.count(',') else ','
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    header = next(reader, None)
    if not header:
        raise AccountCheckError('The file is empty')
    keys = [h.strip().lower() for h in header]
    index = {}
    for field, names in HEADERS.items():
        for position, key in enumerate(keys):
            if key in names:
                index[field] = position
                break
    missing = [f for f in REQUIRED if f not in index]
    if missing:
        raise AccountCheckError('Missing column(s): ' + ', '.join(m.replace('_', ' ') for m in missing)
                                + '. Expected HHID, Name, Account number, FSP.')
    for line in reader:
        if not any(cell.strip() for cell in line):
            continue
        yield {f: (line[i].strip() if i < len(line) else '') for f, i in index.items()}


def _provider(fsp, cache):
    from tasaf_payment.charges import ChargeError, resolve_fsp_code
    from tasaf_payment.models import FspMapping, FspProfile
    key = fsp.strip().upper()
    if key not in cache:
        try:
            code = resolve_fsp_code(fsp) or ''
        except ChargeError:
            code = ''
        profile = FspProfile.objects.filter(is_deleted=False, fsp_code=code).first() if code else None
        mapped = bool(code) and FspMapping.objects.filter(is_deleted=False, fsp_code=code).exists()
        cache[key] = ((code if profile or mapped else ''), (profile.bic if profile else ''),
                      (profile.fsp_type if profile else ''), bool(profile))
    return cache[key]


def _problem(row, provider, seen, table, lookups):
    from tasaf_payment import msisdn, prefixes
    if not row['name']:
        return 'No name'
    if not row['account_number']:
        return 'No account number'
    if not row['fsp']:
        return 'No FSP'
    code, _bic, fsp_type, set_up = provider
    if not code:
        return f"Unknown FSP '{row['fsp']}'"
    if not set_up:
        return f'{code} is not set up in FSP providers'
    unreachable = _channel_problem(code, *lookups)
    if unreachable:
        return unreachable
    if fsp_type == 'MOBILE':
        mismatch = prefixes.problem(SimpleNamespace(fsp_type='MOBILE', account_number=row['account_number'],
                                                    fsp_name=row['fsp']), table, saved=code)
        if mismatch:
            return mismatch['reason'][:255]
        row['account_number'] = msisdn.normalise(row['account_number'])
    key = (code, row['account_number'])
    if key in seen:
        return f'Duplicate of row {seen[key]}'
    seen[key] = row['row_number']
    return ''


COPY_FIELDS = ('job', 'row_number', 'hhid', 'name', 'account_number', 'fsp', 'fsp_code', 'fsp_type', 'problem',
               'result', 'provider_name', 'reason')


def _store_rows(rows):
    from django.db import connection
    if connection.vendor != 'postgresql':
        AccountCheckRow.objects.bulk_create(rows, batch_size=2000)
        return
    meta, quote = AccountCheckRow._meta, connection.ops.quote_name
    attnames = [meta.get_field(f).attname for f in COPY_FIELDS]
    out = io.StringIO()
    writer = csv.writer(out, quoting=csv.QUOTE_ALL)  # quoted '' is an empty string, not NULL
    for row in rows:
        writer.writerow([getattr(row, a) for a in attnames])
    out.seek(0)
    columns = ', '.join(quote(meta.get_field(f).column) for f in COPY_FIELDS)
    with connection.cursor() as cursor:
        cursor.cursor.copy_expert(f'COPY {quote(meta.db_table)} ({columns}) FROM STDIN WITH (FORMAT csv)', out)


def create_job(user, file_name, content):
    records = []
    for number, record in enumerate(_records(content), start=2):
        records.append({**record, 'row_number': number})
        if len(records) > max_rows():
            raise AccountCheckError(f'The file has more than {max_rows():,} rows; split it')
    if not records:
        raise AccountCheckError('The file has no rows')
    return create_rows(user, file_name, records)


def create_rows(user, file_name, records, source=AccountCheckSource.CSV):
    from tasaf_payment import prefixes

    cache, seen, table = {}, {}, prefixes.table()
    lookups = (channel(), *_channel_lookups())
    rows = []
    for record in records:
        provider = _provider(record['fsp'], cache) if record['fsp'] else ('', '', '', False)
        problem = _problem(record, provider, seen, table, lookups)
        rows.append(AccountCheckRow(
            row_number=record['row_number'], hhid=record.get('hhid', '')[:100], name=record['name'][:255],
            account_number=record['account_number'][:50], fsp=record['fsp'][:100], fsp_code=provider[0],
            fsp_type=provider[2], problem=problem,
            result=AccountCheckResult.INVALID if problem else AccountCheckResult.WAITING))
    with transaction.atomic():
        job = AccountCheckJob.objects.create(
            source=source, file_name=(file_name or '')[:255], created_by=getattr(user, 'username', '') or '',
            created_by_user_id=str(getattr(user, 'id', '') or ''), row_count=len(rows),
            valid_count=sum(1 for r in rows if not r.problem))
        for row in rows:
            row.job = job
        _store_rows(rows)
    logger.info("Account check %s: %d row(s), %d valid", job.uuid, job.row_count, job.valid_count)
    return job


RESENDABLE = (AccountCheckStatus.DONE, AccountCheckStatus.CANCELLED)


def copy_job(user, job_uuid):
    """A new check from the rows of a finished one, validated again with today's settings."""
    job = AccountCheckJob.objects.filter(uuid=job_uuid).first()
    if not job:
        raise AccountCheckError('No such account check')
    if job.status not in RESENDABLE:
        raise AccountCheckError(f'This check is {job.status}; wait for its answers or release its request first')
    # Plain values in chunks: never the linked GePG/TIPS items or their message bodies.
    records = [dict(zip(('row_number', 'hhid', 'name', 'account_number', 'fsp'), values)) for values in
               job.rows.order_by('row_number').values_list('row_number', 'hhid', 'name', 'account_number', 'fsp')
               .iterator(chunk_size=5000)]
    if not records:
        raise AccountCheckError('The check has no rows')
    return create_rows(user, job.file_name, records)


def queue_resend(user, job_uuid):
    problem = _blocked(channel())
    if problem:
        raise AccountCheckError(problem)
    job = AccountCheckJob.objects.filter(uuid=job_uuid).first()
    if job and job.source == AccountCheckSource.ALL_ACCOUNTS:
        if job.status not in RESENDABLE:
            raise AccountCheckError(f'This check is {job.status}; wait for its answers or release its request first')
        return queue_check_all(user, job.channel)
    return queue_send(user, copy_job(user, job_uuid).uuid)


def summary(job, problems=200):
    from django.db.models import Count
    by_fsp = list(job.rows.exclude(result=AccountCheckResult.INVALID)
                  .values('fsp_code').annotate(rows=Count('id')).order_by('-rows'))
    by_result = dict(job.rows.values_list('result').annotate(n=Count('id')))
    invalid = list(job.rows.filter(result=AccountCheckResult.INVALID)
                   .values('row_number', 'hhid', 'name', 'account_number', 'fsp', 'problem')[:problems])
    return {'uuid': str(job.uuid), 'file_name': job.file_name, 'status': job.status,
            'channel': job.channel or channel(),
            'route': channel(),
            'row_count': job.row_count, 'valid_count': job.valid_count,
            'by_fsp': by_fsp, 'by_result': by_result, 'problems': invalid}


# ── Send ────────────────────────────────────────────────────────────────────

def _blocked(channel_name):
    if channel_name == 'TIPS':
        from tasaf_payment.tips.sender import blocked
    else:
        from tasaf_payment.gepg.sender import blocked
    return blocked()


def queue_send(user, job_uuid):
    from tasaf_payment.tasks import send_account_check_task

    problem = _blocked(channel())
    if problem:
        raise AccountCheckError(problem)
    job = AccountCheckJob.objects.filter(uuid=job_uuid).first()
    if not job:
        raise AccountCheckError('No such account check')
    if job.status != AccountCheckStatus.VALIDATED:
        raise AccountCheckError(f'This check is {job.status}; it was already sent')
    if not job.valid_count:
        raise AccountCheckError('No valid row to send')
    try:
        send_account_check_task.delay(str(job.uuid), user.id)
        return None
    except Exception:  # noqa: BLE001 — no broker: send inline
        logger.warning("Account check %s: enqueue failed, sending inline", job.uuid, exc_info=True)
    return send(user, job.uuid)


def _claim(job_uuid, channel_name):
    with transaction.atomic():
        job = AccountCheckJob.objects.select_for_update().filter(uuid=job_uuid).first()
        if not job:
            raise AccountCheckError('No such account check')
        if job.status != AccountCheckStatus.VALIDATED:
            raise AccountCheckError(f'This check is {job.status}; it was already sent')
        lookups = (channel_name, *_channel_lookups())
        rows, unreachable = [], []
        for row in job.rows.filter(result=AccountCheckResult.WAITING).order_by('row_number'):
            problem = _channel_problem(row.fsp_code, *lookups)
            if problem:
                row.problem, row.result = problem[:255], AccountCheckResult.INVALID
                unreachable.append(row)
            else:
                rows.append(row)
        if not rows:
            raise AccountCheckError('No valid row to send' + (f': {unreachable[0].problem}' if unreachable else ''))
        AccountCheckRow.objects.bulk_update(unreachable, ['problem', 'result'], batch_size=2000)
        job.valid_count = len(rows)
        job.channel = channel_name
        job.status = AccountCheckStatus.SENT
        job.sent_at = datetime.now(tz=timezone.utc)
        job.save(update_fields=['valid_count', 'channel', 'status', 'sent_at'])
    return job, rows


def _groups(rows, size, key):
    groups = {}
    for row in rows:
        groups.setdefault(key(row), []).append(row)
    for group, members in sorted(groups.items()):
        for start in range(0, len(members), size):
            yield group, members[start:start + size]


def _gepg_requests(job, rows):
    from tasaf_payment.apps import TasafPaymentConfig
    from tasaf_payment.gepg import message as gepg_message
    from tasaf_payment.models import GepgVerificationItem, GepgVerificationRequest

    size = int(getattr(TasafPaymentConfig, 'verification_batch_max_rows', 0) or 0) or 50000
    bics, _ = _channel_lookups()
    requests = []
    with transaction.atomic():
        for (code, fsp_type), part in _groups(rows, size, lambda r: (r.fsp_code, r.fsp_type)):
            request = GepgVerificationRequest.objects.create(
                acc_verif_id=gepg_message.new_acc_verif_id(), fsp_code=code, bic=bics.get(code, ''),
                item_count=len(part), requested_by=job.created_by, check_job=job)
            request.fsp_type = fsp_type
            items = GepgVerificationItem.objects.bulk_create([
                GepgVerificationItem(request=request, item_id=str(n), acc_num=row.account_number,
                                     expected_name=row.name)
                for n, row in enumerate(part, start=1)], batch_size=2000)
            for row, item in zip(part, items):
                row.gepg_item = item
            AccountCheckRow.objects.bulk_update(part, ['gepg_item'], batch_size=2000)
            requests.append(request)
    return requests


def _tips_requests(job, rows):
    from tasaf_payment.models import TipsLookupItem, TipsLookupRequest
    from tasaf_payment.tips import message as tips_message
    from tasaf_payment.tips import setup as tips_setup
    from tasaf_payment.tips.sender import _config, create_lookup, identifier_of

    size = max(1, int(_config('tips_bulk_max_rows', 1000)))
    single_ok = bool(tips_setup.api_code(tips_message.SINGLE))
    _, tips_codes = _channel_lookups()
    requests = []
    with transaction.atomic():
        for code, part in _groups(rows, size, lambda r: r.fsp_code):
            request = create_lookup(
                kind=tips_message.SINGLE if len(part) == 1 and single_ok else tips_message.BULK,
                fsp_code=code, tips_code=tips_codes[code], item_count=len(part),
                requested_by=job.created_by, check_job=job)
            items = TipsLookupItem.objects.bulk_create([
                TipsLookupItem(request=request, identifier_type=kind, identifier=number, fsp_code=tips_codes[code],
                               expected_name=row.name[:255])
                for row in part
                for kind, number in [identifier_of(row)]], batch_size=2000)
            for row, item in zip(part, items):
                row.tips_item = item
            AccountCheckRow.objects.bulk_update(part, ['tips_item'], batch_size=2000)
            requests.append(request)
    return requests


def send(user, job_uuid):
    channel_name = channel()
    problem = _blocked(channel_name)
    if problem:
        raise AccountCheckError(problem)
    job, rows = _claim(job_uuid, channel_name)
    if channel_name == 'TIPS':
        from tasaf_payment.tips.sender import TipsLookupSender
        requests, sender, name = _tips_requests(job, rows), TipsLookupSender(user), 'msg_id'
    else:
        from tasaf_payment.gepg.sender import GepgVerificationSender
        requests, sender, name = _gepg_requests(job, rows), GepgVerificationSender(user), 'acc_verif_id'

    refused = []
    for request in requests:
        try:
            error = sender.send(request)
        except Exception as exc:  # noqa: BLE001 — one bad request must not leave the rest unsent
            logger.exception("Account check %s: request %s failed", job.uuid, getattr(request, name))
            error = sender.fail(request, f'Could not send: {exc}')
        if error:
            refused.append(error)
    complete(job.id)
    return {'requests': len(requests), 'refused': len(refused), 'error': '; '.join(refused[:3]) or None,
            'channel': channel_name}


# ── Check of every account (no CSV) ─────────────────────────────────────────

ALL_ACCOUNTS_LABEL = 'All payment accounts'
CHUNK = 2000
STALE_BUILD_HOURS = 6


def all_accounts():
    from django.db.models import OuterRef, Subquery
    from django.db.models.fields.json import KeyTextTransform
    from individual.models import GroupIndividual
    from tasaf_payment.models import PaymentAccount

    primary = GroupIndividual.objects.filter(
        group_id=OuterRef('group_beneficiary__group_id'), is_deleted=False, recipient_type='PRIMARY',
    ).order_by('date_created')
    return (PaymentAccount.objects.filter(is_deleted=False)
            .annotate(first=Subquery(primary.values('individual__first_name')[:1]),
                      last=Subquery(primary.values('individual__last_name')[:1]),
                      recorded=KeyTextTransform('primary_recipient', 'group_beneficiary__group__json_ext'))
            .order_by('id')
            .values_list('group_beneficiary__group__code', 'first', 'last', 'recorded',
                         'account_number', 'fsp_name'))


def count_all_accounts():
    from tasaf_payment.models import PaymentAccount
    return PaymentAccount.objects.filter(is_deleted=False).count()


def queue_check_all(user, channel_name=None):
    from django.db import IntegrityError
    from tasaf_payment.tasks import check_all_accounts_task

    if not sees_every_account(user):
        raise AccountCheckError('Only a user who sees every district can check all accounts')
    channel_name = (channel_name or channel()).upper()
    if channel_name not in CHANNELS:
        raise AccountCheckError(f'Unknown channel {channel_name}: choose GePG or TIPS')
    problem = _blocked(channel_name)
    if problem:
        raise AccountCheckError(problem)
    release_stalled()
    try:
        with transaction.atomic():
            job = AccountCheckJob.objects.create(
                source=AccountCheckSource.ALL_ACCOUNTS, status=AccountCheckStatus.BUILDING, channel=channel_name,
                file_name=ALL_ACCOUNTS_LABEL, created_by=getattr(user, 'username', '') or '',
                created_by_user_id=str(getattr(user, 'id', '') or ''))
    except IntegrityError:
        raise AccountCheckError('A check of all accounts is already running; wait for its answers')
    try:
        check_all_accounts_task.delay(str(job.uuid), user.id)
        return None
    except Exception:  # noqa: BLE001 — no broker: run inline
        logger.warning("Account check %s: enqueue failed, running inline", job.uuid, exc_info=True)
    return check_all(user, job.uuid)


def sees_every_account(user):
    from payroll.scope import sees_all_locations
    return bool(user) and not getattr(user, 'is_anonymous', True) and sees_all_locations(user)


def visible_jobs(queryset, user):
    queryset = queryset.exclude(source=AccountCheckSource.PAYMENT_CHANGE)  # shown on the pending update instead
    if sees_every_account(user):
        return queryset
    return queryset.exclude(source=AccountCheckSource.ALL_ACCOUNTS)


def _release_unsent(job, reason):
    return job.rows.filter(result=AccountCheckResult.WAITING, gepg_item__isnull=True,
                           tips_item__isnull=True).update(
        result=AccountCheckResult.NO_ANSWER, reason=reason[:255], answered_at=datetime.now(tz=timezone.utc))


def release_stalled(hours=STALE_BUILD_HOURS):
    from datetime import timedelta
    cutoff = datetime.now(tz=timezone.utc) - timedelta(hours=hours)
    jobs = AccountCheckJob.objects.filter(source=AccountCheckSource.ALL_ACCOUNTS)
    stalled = 0
    for job in jobs.filter(status=AccountCheckStatus.BUILDING, created_at__lt=cutoff):
        job.rows.all().delete()
        AccountCheckJob.objects.filter(id=job.id).update(status=AccountCheckStatus.CANCELLED)
        logger.warning("Account check %s: build never finished, cancelled", job.uuid)
        stalled += 1
    for job in jobs.filter(status=AccountCheckStatus.SENT, sent_at__lt=cutoff):
        released = _release_unsent(job, 'Not sent: sending stopped part-way')
        if released:
            logger.warning("Account check %s: %d row(s) never sent, marked no answer", job.uuid, released)
            complete(job.id)
            stalled += 1
    return stalled


def _build_all(job):
    from tasaf_payment import prefixes

    cache, seen, table = {}, {}, prefixes.table()
    lookups = (job.channel or channel(), *_channel_lookups())
    total = valid = 0
    chunk = []

    def flush():
        _store_rows(chunk)
        chunk.clear()

    for number, (hhid, first, last, recorded, account, fsp) in enumerate(
            all_accounts().iterator(chunk_size=CHUNK), start=1):
        name = f"{first or ''} {last or ''}".strip() or (recorded or '').strip()
        record = {'row_number': number, 'hhid': hhid or '', 'name': name, 'account_number': account or '',
                  'fsp': fsp or ''}
        provider = _provider(record['fsp'], cache) if record['fsp'] else ('', '', '', False)
        problem = _problem(record, provider, seen, table, lookups)
        chunk.append(AccountCheckRow(
            job=job, row_number=number, hhid=record['hhid'][:100], name=record['name'][:255],
            account_number=record['account_number'][:50], fsp=record['fsp'][:100], fsp_code=provider[0],
            fsp_type=provider[2], problem=problem,
            result=AccountCheckResult.INVALID if problem else AccountCheckResult.WAITING))
        total += 1
        valid += not problem
        if len(chunk) >= CHUNK:
            flush()
    if chunk:
        flush()
    return total, valid


def _slices(job, size):
    waiting = job.rows.filter(result=AccountCheckResult.WAITING)
    groups = waiting.order_by().values_list('fsp_code', 'fsp_type').distinct()
    for code, fsp_type in sorted(groups):
        last = 0
        while True:
            part = list(waiting.filter(fsp_code=code, fsp_type=fsp_type, row_number__gt=last)
                        .order_by('row_number')
                        .only('id', 'job_id', 'row_number', 'hhid', 'name', 'account_number', 'fsp',
                              'fsp_code', 'fsp_type')[:size])
            if not part:
                break
            last = part[-1].row_number
            yield part


def check_all(user, job_uuid):
    with transaction.atomic():
        job = AccountCheckJob.objects.select_for_update().filter(
            uuid=job_uuid, source=AccountCheckSource.ALL_ACCOUNTS).first()
        if not job or job.status != AccountCheckStatus.BUILDING:
            return None
        if not job.channel:
            job.channel = channel()
            job.save(update_fields=['channel'])
    channel_name = job.channel
    try:
        total, valid = _build_all(job)
    except Exception as exc:  # noqa: BLE001 — the job must end, and the user hear of it
        from tasaf_payment.events import emit_account_check_done
        logger.exception("Account check %s: building the rows failed", job.uuid)
        job.rows.all().delete()
        AccountCheckJob.objects.filter(id=job.id).update(status=AccountCheckStatus.CANCELLED)
        job.refresh_from_db()
        emit_account_check_done(job)
        return {'requests': 0, 'refused': 0, 'error': f'Could not prepare the check: {exc}', 'channel': channel_name}
    job.row_count, job.valid_count = total, valid
    if not valid:
        from tasaf_payment.events import emit_account_check_done
        job.status = AccountCheckStatus.DONE
        job.finished_at = datetime.now(tz=timezone.utc)
        job.save(update_fields=['row_count', 'valid_count', 'status', 'finished_at'])
        emit_account_check_done(job)
        return {'requests': 0, 'refused': 0, 'error': 'No account could be sent; download the results to see why',
                'channel': channel_name}
    job.status, job.sent_at = AccountCheckStatus.SENT, datetime.now(tz=timezone.utc)
    job.save(update_fields=['row_count', 'valid_count', 'status', 'sent_at'])
    logger.info("Account check %s: %d account(s), %d valid", job.uuid, total, valid)

    if channel_name == 'TIPS':
        from tasaf_payment.tips.sender import TipsLookupSender, _config
        sender, make, name = TipsLookupSender(user), _tips_requests, 'msg_id'
        size = max(1, int(_config('tips_bulk_max_rows', 1000)))
    else:
        from tasaf_payment.apps import TasafPaymentConfig
        from tasaf_payment.gepg.sender import GepgVerificationSender
        sender, make, name = GepgVerificationSender(user), _gepg_requests, 'acc_verif_id'
        size = int(getattr(TasafPaymentConfig, 'verification_batch_max_rows', 0) or 0) or 50000

    sent = refused = 0
    errors = []
    try:
        for part in _slices(job, size):
            for request in make(job, part):
                try:
                    error = sender.send(request)
                except Exception as exc:  # noqa: BLE001 — one bad request must not leave the rest unsent
                    logger.exception("Account check %s: request %s failed", job.uuid, getattr(request, name))
                    error = sender.fail(request, f'Could not send: {exc}')
                sent += 1
                if error:
                    refused += 1
                    errors.append(error)
    except Exception as exc:  # noqa: BLE001 — rows left without a request would keep the check open forever
        logger.exception("Account check %s: sending stopped part-way", job.uuid)
        released = _release_unsent(job, f'Not sent: {exc}')
        errors.append(f'Sending stopped; {released} account(s) not sent')
    complete(job.id)
    return {'requests': sent, 'refused': refused, 'error': '; '.join(errors[:3]) or None, 'channel': channel_name}


# ── GePG answers ────────────────────────────────────────────────────────────

ROW_ANSWER_FIELDS = ['provider_name', 'answered_at', 'result', 'reason', 'match_score']


def _decide(row, code, desc, name, retry_codes, now):
    from tasaf_payment import name_match
    from tasaf_payment.gepg import message as gepg_message

    row.provider_name, row.answered_at = name[:150], now
    if code in retry_codes:
        row.result, row.reason = AccountCheckResult.PROVIDER_ERROR, f'GePG {code}: {desc or "not checked"}'[:255]
    elif code != gepg_message.SUCCESS or not name:
        row.result = AccountCheckResult.DORMANT if 'dormant' in (desc or '').lower() else AccountCheckResult.NOT_FOUND
        row.reason = f"GePG {code or '(no code)'}: {desc or 'account could not be verified'}"[:255]
    else:
        match = name_match.decide(row.name, name)
        row.match_score = match.score
        row.result = {name_match.VERIFIED: AccountCheckResult.VERIFIED,
                      name_match.MANUAL: AccountCheckResult.REVIEW}.get(match.decision,
                                                                       AccountCheckResult.NAME_MISMATCH)
        row.reason = '' if row.result == AccountCheckResult.VERIFIED else match.reason.replace('_', ' ').lower()


def bulk_set(objs, fields, batch_size=2000):
    """bulk_update as one UPDATE … FROM (VALUES …) per batch."""
    from django.db import connection
    if not objs:
        return
    model = type(objs[0])
    if connection.vendor != 'postgresql':
        model.objects.bulk_update(objs, fields, batch_size=batch_size)
        return
    meta, quote = model._meta, connection.ops.quote_name
    columns = [meta.get_field(f) for f in fields]
    casts = [meta.pk.rel_db_type(connection)] + [c.db_type(connection) for c in columns]
    values_row = '(' + ', '.join(f'%s::{cast}' for cast in casts) + ')'
    assign = ', '.join(f'{quote(c.column)} = v.{quote(c.column)}' for c in columns)
    names = ', '.join([quote('pk__')] + [quote(c.column) for c in columns])
    with connection.cursor() as cursor:
        for start in range(0, len(objs), batch_size):
            part = objs[start:start + batch_size]
            params = [value for obj in part for value in
                      [obj.pk] + [c.get_db_prep_save(getattr(obj, c.attname), connection) for c in columns]]
            cursor.execute(f'UPDATE {quote(meta.db_table)} AS t SET {assign} '
                           f'FROM (VALUES {", ".join([values_row] * len(part))}) AS v({names}) '
                           f'WHERE t.{quote(meta.pk.column)} = v.{quote("pk__")}', params)


def apply_answers(answers, retry_codes):
    """GePG's answers [(item, code, desc, name)] for check rows, read once and written in batches."""
    rows = {r.gepg_item_id: r for r in AccountCheckRow.objects.filter(gepg_item_id__in=[a[0].id for a in answers])}
    now, changed = datetime.now(tz=timezone.utc), []
    for item, code, desc, name in answers:
        row = rows.get(item.id)
        if row is None:
            item.decision = 'IGNORED'
            continue
        _decide(row, code, desc, name, retry_codes, now)
        item.decision = row.result[:10]
        changed.append(row)
    bulk_set(changed, ROW_ANSWER_FIELDS)


def _decide_tips(row, result, now):
    from tasaf_payment import name_match
    from tasaf_payment.tips import message as tips_message

    name = (result.get('full_name') or '').strip()
    code, desc = result.get('error_code') or '', result.get('error_description') or ''
    row.provider_name, row.answered_at = name[:150], now
    if result['outcome'] == tips_message.EMPTY:
        row.result, row.reason = AccountCheckResult.PROVIDER_ERROR, f'TIPS {code or "(no code)"}: not checked'[:255]
    elif result['outcome'] != tips_message.FOUND or not name:
        row.result = AccountCheckResult.DORMANT if 'dormant' in desc.lower() else AccountCheckResult.NOT_FOUND
        row.reason = f"TIPS {code or '(no code)'}: {desc or 'account could not be found'}"[:255]
    else:
        match = name_match.decide(row.name, name)
        row.match_score = match.score
        row.result = {name_match.VERIFIED: AccountCheckResult.VERIFIED,
                      name_match.MANUAL: AccountCheckResult.REVIEW}.get(match.decision,
                                                                       AccountCheckResult.NAME_MISMATCH)
        row.reason = '' if row.result == AccountCheckResult.VERIFIED else match.reason.replace('_', ' ').lower()


def apply_tips_answers(answers):
    """TIPS answers [(item, result)] for check rows, read once and written in batches."""
    rows = {r.tips_item_id: r for r in AccountCheckRow.objects.filter(tips_item_id__in=[a[0].id for a in answers])}
    now, changed = datetime.now(tz=timezone.utc), []
    for item, result in answers:
        row = rows.get(item.id)
        if row is None:
            item.decision = 'IGNORED'
            continue
        _decide_tips(row, result, now)
        item.decision = row.result[:10]
        changed.append(row)
    bulk_set(changed, ROW_ANSWER_FIELDS)


def release_tips(items, reason):
    AccountCheckRow.objects.filter(tips_item__in=items, result=AccountCheckResult.WAITING).update(
        result=AccountCheckResult.NO_ANSWER, reason=reason[:255], answered_at=datetime.now(tz=timezone.utc))


def release(items, reason):
    AccountCheckRow.objects.filter(gepg_item__in=items, result=AccountCheckResult.WAITING).update(
        result=AccountCheckResult.NO_ANSWER, reason=reason[:255], answered_at=datetime.now(tz=timezone.utc))


def complete(job_id):
    from tasaf_payment.events import emit_account_check_done
    from django.db.models import Max
    with transaction.atomic():
        job = AccountCheckJob.objects.select_for_update().filter(id=job_id).first()
        if job and job.source == AccountCheckSource.PAYMENT_CHANGE and \
                not job.rows.filter(result=AccountCheckResult.WAITING).exists():
            from tasaf_payment.payment_change_check import on_done
            transaction.on_commit(lambda: on_done(job.id))
        if job and job.status == AccountCheckStatus.DONE:
            # A late answer after "No answer": finished at that answer.
            last = job.rows.aggregate(last=Max('answered_at'))['last']
            if last and (job.finished_at is None or last > job.finished_at):
                job.finished_at = last
                job.save(update_fields=['finished_at'])
            return False
        if not job or job.status != AccountCheckStatus.SENT or \
                job.rows.filter(result=AccountCheckResult.WAITING).exists():
            return False
        job.status = AccountCheckStatus.DONE
        job.finished_at = datetime.now(tz=timezone.utc)
        job.save(update_fields=['status', 'finished_at'])
        if job.source != AccountCheckSource.PAYMENT_CHANGE:
            emit_account_check_done(job)
    logger.info("Account check %s done", job.uuid)
    return True


# ── Retention ───────────────────────────────────────────────────────────────

def retention_days():
    from tasaf_payment.apps import TasafPaymentConfig
    return int(getattr(TasafPaymentConfig, 'account_check_retention_days', 30) or 30)


def unsent_retention_days():
    from tasaf_payment.apps import TasafPaymentConfig
    return int(getattr(TasafPaymentConfig, 'account_check_unsent_retention_days', 7) or 7)


def prune(days=None, apply=False, unsent_days=None):
    from datetime import timedelta
    from django.db.models import Q
    from tasaf_payment.models import GepgVerificationItem, GepgVerificationRequest, TipsLookupRequest

    now = datetime.now(tz=timezone.utc)
    cutoff = now - timedelta(days=days or retention_days())
    unsent_cutoff = now - timedelta(days=unsent_days or unsent_retention_days())
    old = AccountCheckJob.objects.filter(
        Q(status__in=[AccountCheckStatus.DONE, AccountCheckStatus.CANCELLED], created_at__lt=cutoff)
        | Q(status=AccountCheckStatus.VALIDATED, created_at__lt=unsent_cutoff))
    rows = list(old.values('id', 'uuid', 'file_name', 'status', 'created_by', 'created_at', 'row_count'))
    if apply and rows:
        ids = [r['id'] for r in rows]
        with transaction.atomic():
            AccountCheckRow.objects.filter(job_id__in=ids).delete()
            GepgVerificationItem.objects.filter(request__check_job_id__in=ids).delete()
            GepgVerificationRequest.objects.filter(check_job_id__in=ids).delete()
            TipsLookupRequest.objects.filter(check_job_id__in=ids).delete()
            AccountCheckJob.objects.filter(id__in=ids).delete()
        logger.info("Account checks pruned: %d job(s) (finished before %s, unsent before %s)",
                    len(rows), cutoff.date(), unsent_cutoff.date())
    return rows


# ── Download ────────────────────────────────────────────────────────────────

def export(user, job):
    from django.core.files.base import ContentFile
    from core.models import ExportableQueryModel

    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(EXPORT_COLUMNS)
    for row in job.rows.order_by('row_number').iterator(chunk_size=2000):
        writer.writerow([row.hhid, row.name, number_for(user, row.account_number), row.fsp_code or row.fsp,
                         row.provider_name,
                         '' if row.match_score is None else row.match_score,
                         RESULT_LABELS.get(row.result, row.result), row.problem or row.reason])
    filename = f"{_uuid.uuid4()}.csv"
    record = ExportableQueryModel(
        name=filename, model='AccountCheckRow', content=ContentFile(out.getvalue().encode('utf-8'), filename),
        user=user, sql_query=f'tasaf_payment.account_check.export {job.uuid}',
        file_format=ExportableQueryModel.FileFormat.CSV)
    record.save()
    return record.name
