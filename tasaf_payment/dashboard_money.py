"""Money for the Payment dashboard: one payment window, its returned money, channels, FSPs and recent windows."""
from django.db.models import Count, Exists, OuterRef, Q, Sum
from django.db.models.functions import Coalesce

from tasaf_payment.area_reports import RETURN_PARTS, WITHDRAWN, _items, as_number, sent_items, sent_measures
from tasaf_payment.models import PaylistItemStatus

TREND_WINDOWS = 6
WINDOW = Coalesce('paylist__payment_cycle_id', 'paylist__payroll__payment_cycle_id')


def _windows(user):
    from payment_cycle.models import PaymentCycle
    from tasaf_payment.models import Paylist
    payees = _items(user).filter(paylist_id=OuterRef('id'))
    paylists = (Paylist.objects.filter(is_deleted=False)
                .annotate(window=Coalesce('payment_cycle_id', 'payroll__payment_cycle_id')).exclude(window=None)
                .filter(Exists(payees))
                .annotate(sent=Q(muse_msg_id__gt='') & Exists(payees.exclude(WITHDRAWN)))
                .values_list('window', 'sent'))
    ids, sent = set(), set()
    for window, was_sent in paylists:
        ids.add(window)
        if was_sent:
            sent.add(window)
    return [{'id': str(c.id), 'code': c.code, 'start': c.start_date.isoformat(), 'sent': c.id in sent}
            for c in PaymentCycle.objects.filter(id__in=ids).order_by('-start_date', 'code')]


def _money(row):
    return {key: as_number(value) for key, value in row.items()}


def money(user, payment_cycle_id=None):
    from tasaf_payment.returned import resolution_q
    windows = _windows(user)
    if not windows:
        return {'windows': [], 'window': None}
    window = (next((w for w in windows if w['id'] == str(payment_cycle_id)), None)
              or next((w for w in windows if w['sent']), windows[0]))
    measures = {**sent_measures(), 'charges': Sum('charge_amount')}
    generated = _items(user, payment_cycle_id=window['id']).exclude(status=PaylistItemStatus.WITHDRAWN)
    sent = sent_items(user, payment_cycle_id=window['id'])

    totals = _money(generated.aggregate(generated=Count('id'), generated_amount=Sum('amount')))
    totals.update(_money(sent.aggregate(**measures)))

    returned = sent.filter(status=PaylistItemStatus.UNAPPLIED)
    outcomes = []
    for key, resolution in RETURN_PARTS:
        part = returned.filter(resolution_q(resolution)).aggregate(payees=Count('id'), amount=Sum('amount'))
        outcomes.append({'key': key, **_money(part)})
    outcomes.append({'key': 'unexplained',
                     'payees': totals['returned'] - sum(o['payees'] for o in outcomes),
                     'amount': totals['returned_amount'] - sum(o['amount'] for o in outcomes)})

    channels = [{'channel': r.pop('paylist__batch_type'), **_money(r)}
                for r in sent.values('paylist__batch_type').annotate(**measures).order_by('paylist__batch_type')]
    fsps = [{'fsp': r.pop('payment_account__fsp_name') or '', **_money(r)}
            for r in sent.values('payment_account__fsp_name').annotate(**measures).order_by('-sent_amount')]

    recent_windows = [w for w in windows if w['sent']][:TREND_WINDOWS][::-1]
    recent = [w['id'] for w in recent_windows]
    by_window = {str(r.pop('window')): _money(r) for r in sent_items(user).annotate(window=WINDOW)
                 .filter(window__in=recent).values('window').annotate(**sent_measures())}
    trend = [{'id': w['id'], 'code': w['code'], **by_window.get(w['id'], {})} for w in recent_windows]

    return {'windows': windows, 'window': window, 'totals': totals, 'returned': outcomes,
            'channels': channels, 'fsps': fsps, 'trend': trend}
