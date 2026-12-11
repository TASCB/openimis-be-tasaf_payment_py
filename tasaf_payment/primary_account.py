"""One primary account per household: finding and clearing households that have more than one.

Plain ORM fields only, so the migration can pass its historical models.
"""
from datetime import datetime, timezone

from django.db.models import Count, OuterRef, Subquery

DEMOTED_KEY = 'primary_demoted'


def household_has_primary(group_beneficiary_id, exclude_id=None):
    from social_protection.models import GroupBeneficiary
    from tasaf_payment.models import PaymentAccount
    group_id = GroupBeneficiary.objects.filter(id=group_beneficiary_id).values_list('group_id', flat=True).first()
    if not group_id:
        return False
    return PaymentAccount.objects.filter(group_id=group_id, is_primary=True, is_deleted=False).exclude(
        id=exclude_id).exists()


def _keep_order(account):
    """Kept first: the account most recently used on a paylist, then a verified and pre-audited one, then the newest."""
    used = account['last_used']
    return (used is not None, used or datetime.min.replace(tzinfo=timezone.utc),
            account['verification_status'] == 1 and account['pre_audit_status'] == 'PASSED',
            account['date_created'], str(account['id']))


def extra_primaries(PaymentAccount, PaylistItem, household='group_id'):
    """[(group_id, kept account, [other primary accounts])] for households with more than one primary account.
    household='group_beneficiary__group_id' works before the group column exists."""
    primaries = PaymentAccount.objects.filter(is_primary=True, is_deleted=False, **{f'{household}__isnull': False})
    households = list(primaries.values(household).annotate(n=Count('id')).filter(n__gt=1)
                      .values_list(household, flat=True))
    if not households:
        return []
    last_used = (PaylistItem.objects.filter(payment_account_id=OuterRef('pk'), is_deleted=False)
                 .order_by('-date_created').values('date_created')[:1])
    by_household = {}
    for account in (primaries.filter(**{f'{household}__in': households}).annotate(last_used=Subquery(last_used))
                    .values('id', household, 'account_number', 'fsp_name', 'verification_status',
                            'pre_audit_status', 'date_created', 'last_used', 'json_ext')):
        by_household.setdefault(account[household], []).append(account)
    out = []
    for group_id, accounts in by_household.items():
        accounts.sort(key=_keep_order, reverse=True)
        out.append((group_id, accounts[0], accounts[1:]))
    return out


def demote_extra_primaries(PaymentAccount, PaylistItem, by='migration'):
    """Keep one primary per household; the others stay, no longer primary, with a note of why. Returns the count."""
    now = datetime.now(tz=timezone.utc).isoformat()
    demoted = 0
    for _group_id, kept, others in extra_primaries(PaymentAccount, PaylistItem):
        for account in others:
            note = {'at': now, 'by': by, 'kept': str(kept['id']), 'rule': 'one primary account per household'}
            PaymentAccount.objects.filter(id=account['id']).update(
                is_primary=False, json_ext={**(account['json_ext'] or {}), DEMOTED_KEY: note})
            demoted += 1
    return demoted
