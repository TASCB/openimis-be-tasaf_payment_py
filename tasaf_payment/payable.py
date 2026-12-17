"""Who is paid from which account, decided in the database: the set Review counts and Generate writes."""
from dataclasses import dataclass
from datetime import datetime, timezone

from django.db.models import DateTimeField, Exists, F, OuterRef, Q, QuerySet, Value
from django.db.models.functions import Coalesce, Collate

from tasaf_payment.models import PaymentAccount


ACCOUNT = 'individual__groupindividuals__group__payment_accounts__'
NEWEST = datetime(9999, 12, 31, tzinfo=timezone.utc)


def account_field(field):
    return F(ACCOUNT + field)


def _created(ref):
    return Coalesce(ref, Value(NEWEST, output_field=DateTimeField()))


def chosen(benefits, fsp_type, names=None):
    """Each payee joined to its household's newest eligible account of this channel; an empty date is newest,
    equal dates go to the lower id."""
    from tasaf_payment.services import accounts_of, eligible_accounts
    eligible = eligible_accounts([fsp_type])
    if names is not None:
        eligible = eligible.filter(fsp_name__in=names)
    newer = (accounts_of(eligible_accounts([fsp_type]), OuterRef('individual_id'))
             .annotate(_created=_created(F('date_created')))
             .filter(Q(_created__gt=OuterRef('_account_created'))
                     | Q(_created=OuterRef('_account_created'), id__lt=OuterRef('_account_id'))))
    return benefits.filter(**{'individual__groupindividuals__is_deleted': False,
                              ACCOUNT + 'id__in': eligible.values('id')}).annotate(
        _account_id=account_field('id'), _fsp_name=account_field('fsp_name'),
        _account_created=_created(account_field('date_created'))).filter(~Exists(newer))


@dataclass
class Stage:
    """One channel. candidates: payees not taken by an earlier channel with an eligible account of this one;
    chosen: those whose provider is wanted. Both carry _account_id and _fsp_name."""
    fsp_type: str
    stored_type: str
    candidates: QuerySet
    chosen: QuerySet
    names: list


def stages(benefits, targets, fsp_code=None, codes=None):
    from tasaf_payment.services import fsp_code_of
    codes = {} if codes is None else codes
    out, base = [], benefits
    for fsp_type, stored_type in targets:
        candidates = chosen(base, fsp_type)
        names = list(candidates.order_by().values_list('_fsp_name', flat=True).distinct())
        wanted = [name for name in names if fsp_code_of(name, codes) == fsp_code] if fsp_code else None
        picked = candidates.filter(_fsp_name__in=wanted) if fsp_code else candidates
        out.append(Stage(fsp_type, stored_type, candidates, picked, names))
        base = base.exclude(Exists(chosen(benefits.model.objects.filter(id=OuterRef('id')), fsp_type, wanted)))
    return out


class Hold:
    """PAA review: payees of districts not released, of excluded households, or carried into the next window."""

    def __init__(self, cycle):
        from tasaf_payment.paa import excluded_beneficiaries, released_districts
        from tasaf_payment.carryover import carried_q
        released, excluded = released_districts(cycle.id), excluded_beneficiaries(cycle.id)
        self.q = Q(_district__isnull=True) | ~Q(_district__in=released) | carried_q()
        if excluded:
            self.q |= Q(_gb__in=excluded)

    @staticmethod
    def of(cycle):
        from tasaf_payment.paa import review_required
        return Hold(cycle) if review_required(cycle) else None

    def keep(self, qs):
        from tasaf_payment.paa import GB_DISTRICT
        return qs.annotate(_district=account_field(GB_DISTRICT),
                           _gb=account_field('group_beneficiary_id')).exclude(self.q)


def _waiting_resends(benefits):
    """Unapplied payments of these benefits waiting for a re-send from the Unapplied page."""
    from tasaf_payment.models import UNAPPLIED_ACTION_KEY, PaylistItem, PaylistItemStatus
    from tasaf_payment.unapplied import RESEND_ACTIONS
    return PaylistItem.objects.filter(
        benefit_consumption_id__in=benefits.values('id'), is_deleted=False, status=PaylistItemStatus.UNAPPLIED,
        **{f'json_ext__{UNAPPLIED_ACTION_KEY}__action__in': list(RESEND_ACTIONS)})


def resends_waiting(benefits):
    """Cheap check before pairing payees with accounts."""
    return _waiting_resends(benefits).exists()


def resend_pairs(qs):
    """[(benefit, account)] of the payees in qs with an earlier payment waiting for a re-send."""
    waiting = _waiting_resends(qs).values('benefit_consumption_id')
    benefits = list(qs.filter(id__in=waiting))
    accounts = PaymentAccount.objects.in_bulk({b._account_id for b in benefits})
    return [(b, accounts[b._account_id]) for b in benefits]


def in_pay_order(qs, first=None):
    """Account number (byte order), then benefit: the order Generate writes."""
    qs = qs.annotate(_number=Coalesce(Collate(account_field('account_number'), 'C'), Value('')))
    return qs.order_by(*([Collate(first, 'C')] if first else []), '_number', 'id')
