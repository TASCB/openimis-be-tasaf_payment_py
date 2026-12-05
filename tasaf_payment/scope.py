from django.db.models import Exists, OuterRef

from payroll.scope import location_q, scope  # noqa: F401 — scope is re-exported for schema.py

HOUSEHOLD_LOCATION = 'group_beneficiary__group__location'
ITEM_HOUSEHOLD_LOCATION = 'payment_account__' + HOUSEHOLD_LOCATION


def visible_paylists(queryset, user):
    q = location_q(user, ITEM_HOUSEHOLD_LOCATION)
    if q is None:
        return queryset
    from tasaf_payment.models import PaylistItem
    mine = PaylistItem.objects.filter(q, paylist=OuterRef('pk'), is_deleted=False)
    return queryset.filter(Exists(mine))


def visible_paylist(user, **lookup):
    from tasaf_payment.models import Paylist
    return visible_paylists(Paylist.objects.filter(is_deleted=False, **lookup), user).first()
