"""Unapplied-withdrawn payments carried one window forward; suspension after two windows in a row."""
import logging
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal

from django.db.models import Q

logger = logging.getLogger(__name__)

CARRIED_KEY = 'carried_to'
SUSPEND_REASON = 'UNAPPLIED_WITHDRAWN_TWICE'


def previous_cycle(payment_cycle, benefit_plan_id):
    """The latest earlier window in which this benefit plan had a payroll that was not rejected."""
    from payment_cycle.models import PaymentCycle
    from payroll.models import Payroll, PayrollStatus

    if payment_cycle is None or benefit_plan_id is None:
        return None
    cycles = (Payroll.objects
              .filter(is_deleted=False, payment_plan__benefit_plan_id=benefit_plan_id,
                      payment_cycle__start_date__lt=payment_cycle.start_date)
              .exclude(status=PayrollStatus.REJECTED).values('payment_cycle_id'))
    return (PaymentCycle.objects.filter(id__in=cycles, is_deleted=False)
            .order_by('-start_date', '-end_date').first())


def withdrawn_unpaid(payment_cycle, benefit_plan_id):
    """Unapplied payments of that window and plan the PCT withdrew from MUSE and that were not paid again."""
    from tasaf_payment.models import UNAPPLIED_ACTION_KEY, PaylistItem, PaylistItemStatus, UnappliedAction
    from tasaf_payment.returned import paid_elsewhere_q

    return PaylistItem.objects.filter(
        ~paid_elsewhere_q(),
        status=PaylistItemStatus.UNAPPLIED, is_deleted=False, paylist__is_deleted=False,
        paylist__payroll__payment_cycle=payment_cycle,
        paylist__payroll__payment_plan__benefit_plan_id=benefit_plan_id,
        **{f'json_ext__{UNAPPLIED_ACTION_KEY}__action': UnappliedAction.WITHDRAW},
    )


def own_entitlement(benefit):
    """The benefit without any amount it had itself carried in."""
    breakdown = ((benefit.json_ext or {}).get('pct_breakdown') or {}) if benefit else {}
    amount = Decimal(str(benefit.amount or 0)) if benefit else Decimal('0')
    return amount - Decimal(str(breakdown.get('uncollected_amount') or 0))


def _live_payroll_ids(ids):
    from payroll.models import Payroll, PayrollStatus
    return {str(i) for i in Payroll.objects.filter(id__in=ids, is_deleted=False)
            .exclude(status=PayrollStatus.REJECTED).values_list('id', flat=True)}


def uncollected_by_beneficiary(payment_cycle, benefit_plan_id, payroll=None):
    """{group_beneficiary_id: {'amount': Decimal, 'from': [...]}} to add to this window's benefits."""
    previous = previous_cycle(payment_cycle, benefit_plan_id)
    if previous is None:
        return {}
    items = list(withdrawn_unpaid(previous, benefit_plan_id).filter(payment_account__isnull=False)
                 .select_related('benefit_consumption', 'paylist', 'payment_account'))
    targets = {(i.json_ext or {}).get(CARRIED_KEY, {}).get('payroll') for i in items} - {None}
    live = _live_payroll_ids(targets) - ({str(payroll.id)} if payroll else set())
    carry = defaultdict(lambda: {'amount': Decimal('0'), 'from': []})
    for item in items:
        if (item.json_ext or {}).get(CARRIED_KEY, {}).get('payroll') in live:
            continue  # already carried into another payroll of a later window
        amount = own_entitlement(item.benefit_consumption)
        if amount <= 0:
            continue
        row = carry[item.payment_account.group_beneficiary_id]
        row['amount'] += amount
        row['from'].append({'item': str(item.uuid), 'paylist': item.paylist.muse_batch_reference,
                            'cycle': previous.code, 'amount': float(amount)})
    _add_held_by_paa(carry, previous, benefit_plan_id, payroll)
    return dict(carry)


def _add_held_by_paa(carry, previous, benefit_plan_id, payroll):
    """Payees the PAA district review kept out of the previous window: their benefit moves forward."""
    from tasaf_payment.paa import held_queryset

    held = held_queryset(previous, benefit_plan_id)
    targets = {(ext or {}).get(CARRIED_KEY, {}).get('payroll')
               for ext in held.filter(carried_q()).values_list('json_ext', flat=True)} - {None}
    live = _live_payroll_ids(targets) - ({str(payroll.id)} if payroll else set())
    seen = set()
    for benefit in held.order_by('id').iterator(chunk_size=2000):
        if benefit.id in seen or (benefit.json_ext or {}).get(CARRIED_KEY, {}).get('payroll') in live:
            continue
        seen.add(benefit.id)
        amount = own_entitlement(benefit)
        if amount <= 0:
            continue
        row = carry[benefit._gb]
        row['amount'] += amount
        row['from'].append({'benefit': str(benefit.id), 'reason': 'PAA_REVIEW', 'cycle': previous.code,
                            'amount': float(amount)})


def mark_carried(carried, payroll, payment_cycle):
    """Stamp each carried payment, so its old benefit is never paid as well."""
    from payroll.models import BenefitConsumption
    from tasaf_payment.models import PaylistItem

    rows = [row for entry in carried for row in entry['from']]
    uuids = [row['item'] for row in rows if 'item' in row]
    benefit_ids = [row['benefit'] for row in rows if 'benefit' in row]
    stamp = {'payroll': str(payroll.id) if payroll else None,
             'cycle': getattr(payment_cycle, 'code', None), 'at': datetime.now(tz=timezone.utc).isoformat()}
    for item in PaylistItem.objects.filter(uuid__in=uuids):
        PaylistItem.objects.filter(id=item.id).update(json_ext={**(item.json_ext or {}), CARRIED_KEY: stamp})
    for benefit in BenefitConsumption.objects.filter(id__in=benefit_ids):
        BenefitConsumption.objects.filter(id=benefit.id).update(
            json_ext={**(benefit.json_ext or {}), CARRIED_KEY: stamp})
    return len(rows)


def carried_q(prefix=''):
    return Q(**{f'{prefix}json_ext__has_key': CARRIED_KEY})


# ── Two windows in a row ──────────────────────────────────────────────────────

def withdrawn_twice(item):
    """This withdrawn payment's household had a payment withdrawn in the previous window as well."""
    account = item.payment_account
    payroll = getattr(item.paylist, 'payroll', None)
    if account is None or payroll is None:
        return False
    breakdown = ((item.benefit_consumption.json_ext or {}).get('pct_breakdown') or {}
                 if item.benefit_consumption_id else {})
    if Decimal(str(breakdown.get('uncollected_amount') or 0)) > 0:
        return True  # this payment already carried last window's withdrawn payment
    plan = getattr(payroll.payment_plan, 'benefit_plan_id', None) if payroll.payment_plan_id else None
    previous = previous_cycle(payroll.payment_cycle, plan)
    if previous is None:
        return False
    return withdrawn_unpaid(previous, plan).filter(
        payment_account__group_beneficiary_id=account.group_beneficiary_id).exists()


def suspend_if_withdrawn_twice(item, user):
    """Suspend the household (temporary, Case Management) on its second withdrawn window in a row."""
    try:
        if not withdrawn_twice(item):
            return None
        from case_management.models import DeactivationMode
        from case_management.services import HouseholdCaseService
    except ImportError:
        return None
    except Exception:  # noqa: BLE001 — the withdraw decision stands even if the check fails
        logger.exception("Unapplied payment %s: consecutive-withdrawal check failed", item.uuid)
        return None
    beneficiary = item.payment_account.group_beneficiary
    cycle = getattr(item.paylist.payroll.payment_cycle, 'code', '')
    result = HouseholdCaseService(user).deactivate_household(
        beneficiary.group_id, DeactivationMode.TEMPORARY, SUSPEND_REASON,
        datetime.now(tz=timezone.utc).date(),
        reason_text=(f'Unapplied payment withdrawn from MUSE in two payment windows in a row '
                     f'(latest: window {cycle}, batch {item.paylist.muse_batch_reference}).'),
        _approved=True)
    if not (isinstance(result, dict) and result.get('success')):
        logger.error("Unapplied payment %s: household %s not suspended: %s",
                     item.uuid, beneficiary.group_id, result)
        return None
    logger.warning("Household %s suspended: unapplied payment withdrawn in two windows in a row (%s)",
                   beneficiary.group_id, item.uuid)
    return result
