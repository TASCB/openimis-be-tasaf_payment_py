"""Account and phone numbers in full only for holders of core's view-masked-data right (900101)."""
import json
from functools import wraps

import graphene
from django.db.models import Q

MASK = '*'
KEEP = 3
NUMBER_KEYS = frozenset({
    'account_number', 'accountNumber', 'payeeAccountNumber', 'AccNum', 'acc_num', 'account',
    'identifier', 'contact_phone', 'contactPhone', 'msisdn',
})
CHANGE_KEYS = frozenset({'before', 'after'})


def sees_full_numbers(user):
    from core.apps import CoreConfig
    perms = CoreConfig.gql_query_enable_viewing_masked_data_perms
    return bool(perms) and bool(user) and getattr(user, 'is_authenticated', False) and user.has_perms(perms)


def mask(value):
    if value is None or value == '':
        return value
    text = str(value)
    keep = KEEP if len(text) > 2 * KEEP else 0
    return MASK * (len(text) - keep) + (text[-keep:] if keep else '')


def contains_mask(value):
    return MASK in str(value or '')


def number_for(user, value):
    return value if sees_full_numbers(user) else mask(value)


def number_lookup(user):
    return 'icontains' if sees_full_numbers(user) else 'exact'


def _mask_number_value(value):
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        return mask(value)
    if isinstance(value, dict) and value and set(value) <= CHANGE_KEYS:
        return {key: _mask_number_value(change) for key, change in value.items()}
    return mask_json(value)


def search_q(user, field, text):
    return Q(**{f'{field}__{number_lookup(user)}': text})


def mask_json(data):
    if isinstance(data, dict):
        return {key: _mask_number_value(value) if key in NUMBER_KEYS else mask_json(value)
                for key, value in data.items()}
    if isinstance(data, (list, tuple)):
        return [mask_json(value) for value in data]
    return data


def json_for(user, data):
    if sees_full_numbers(user):
        return data
    if isinstance(data, str) and data[:1] in ('{', '['):
        try:
            return json.dumps(mask_json(json.loads(data)))
        except ValueError:
            return data
    return mask_json(data)


def _default_resolver(name):
    def resolve(root, info, **kwargs):
        return root.get(name) if isinstance(root, dict) else getattr(root, name, None)
    return resolve


def _is_json(field_type):
    while hasattr(field_type, 'of_type'):
        field_type = field_type.of_type
    return field_type is graphene.JSONString


def _wrap(gql_type, name, transform):
    resolver = getattr(gql_type, f'resolve_{name}', None) or _default_resolver(name)

    @wraps(resolver)
    def masked(root, info, **kwargs):
        return transform(info.context.user, resolver(root, info, **kwargs))
    setattr(gql_type, f'resolve_{name}', masked)


def mask_json_fields(gql_type):
    """Mask the number keys of every JSON field of a GraphQL type or Query."""
    for name, field in gql_type._meta.fields.items():
        if _is_json(field.type):
            _wrap(gql_type, name, json_for)


def mask_number_fields(gql_type, names=('account_number', 'contact_phone')):
    for name in names:
        _wrap(gql_type, name, number_for)
