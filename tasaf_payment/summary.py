"""Per-provider payment rows (the "Summary of e-Payment by FSP" layout) summed in the database."""
from django.db.models import Case, CharField, Count, DecimalField, F, Func, IntegerField, Q, Sum, TextField, Value, When
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Cast, Coalesce, NullIf
from django.db.models.lookups import GreaterThan

NUMBER = r'^\s*-?[0-9]*\.?[0-9]+([eE][-+]?[0-9]+)?\s*$'
AMOUNTS = {'pct_payment': 'base_amount', 'child_grant': 'young_child_amount',
           'disability_grant': 'disability_amount', 'component_total': 'raw_total'}
COUNTS = {'primary_student': 'primary_count', 'secondary_student': 'secondary_count'}
UNMAPPED = 'UNMAPPED'


class Numeric(Func):
    template = '(%(expressions)s)::numeric'
    output_field = DecimalField()


class Truncate(Func):
    function = 'TRUNC'
    output_field = DecimalField()


def _number(ext, key):
    """as_decimal of pct_breakdown[key]: anything that is not a number counts as 0."""
    return Case(When(Q(**{f'{ext}__pct_breakdown__{key}__regex': NUMBER}),
                     then=Numeric(KeyTextTransform(key, KeyTransform('pct_breakdown', ext)))),
                default=Value(0), output_field=DecimalField())


def provider_code(fsp_name, cache):
    from tasaf_payment.charges import ChargeError, resolve_fsp_code
    if fsp_name not in cache:
        try:
            cache[fsp_name] = resolve_fsp_code(fsp_name) or UNMAPPED
        except ChargeError:
            cache[fsp_name] = UNMAPPED
    return cache[fsp_name]


def code_of(qs, fsp_name, cache=None, code_for=provider_code, names=None):
    """CASE expression giving each row's EPAYMENT_CODE from its provider name (names: known superset, no query)."""
    cache = {} if cache is None else cache
    if names is None:
        names = qs.order_by().values_list(fsp_name, flat=True).distinct()
    whens = [When(**{fsp_name: name}, then=Value(code_for(name, cache))) for name in names if name]
    blank = Value(code_for(None, cache))
    return Case(*whens, default=blank, output_field=CharField()) if whens else blank


def provider_rows(qs, *, fsp_name, ext, household, net, charge, by=(), code_for=provider_code, cache=None,
                  names=None):
    """{(*by values, code): row in reports.blank_row layout, households already counted}, in one query."""
    from tasaf_payment.reports import blank_row
    sums = {
        'items': Count('pk'),
        'withdrawal_charges': Coalesce(Sum(charge), Value(0), output_field=DecimalField()),
        'total_paid': Coalesce(Sum(net), Value(0), output_field=DecimalField()),
        'households': Count(household, distinct=True),
        'has_child': Sum(Case(When(GreaterThan(Truncate(_number(ext, 'young_child_count')), 0), then=Value(1)),
                              default=Value(0), output_field=IntegerField())),
        **{column: Sum(_number(ext, key)) for column, key in AMOUNTS.items()},
        **{column: Sum(Truncate(_number(ext, key))) for column, key in COUNTS.items()},
    }
    out = {}
    code = code_of(qs, fsp_name, cache, code_for, names)
    for row in qs.order_by().annotate(_code=code).values(*by, '_code').annotate(**sums):
        if not row['items']:
            continue
        key = tuple(row[b] for b in by) + (row['_code'],)
        out[key] = {**blank_row(row['_code']), **{k: row[k] for k in sums},
                    **{k: int(row[k] or 0) for k in ('has_child', *COUNTS)}}
    return out


def household_of(ext, group_id):
    """The household a payment counts for: the benefit's beneficiary_group_id, else the account's household."""
    return Coalesce(NullIf(KeyTextTransform('beneficiary_group_id', ext), Value('')),
                    Cast(F(group_id), TextField()))


def item_rows(items, by=()):
    """provider_rows over paylist items: net and charge as stored on each item."""
    return provider_rows(
        items, fsp_name='payment_account__fsp_name', ext='benefit_consumption__json_ext',
        household=household_of('benefit_consumption__json_ext', 'payment_account__group_beneficiary__group_id'),
        net=Coalesce('net_amount', 'amount'), charge='charge_amount', by=by)
