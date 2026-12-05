from types import SimpleNamespace
from unittest import mock

from django.test import TestCase

from core.models import InteractiveUser
from tasaf_payment.models import Paylist, PaylistItem, PaymentAccount
from tasaf_payment.scope import (
    HOUSEHOLD_LOCATION, ITEM_HOUSEHOLD_LOCATION, scope, visible_paylist, visible_paylists,
)

DISTRICT = 'payment_account__group_beneficiary__group__location__parent__parent_id'
ALLOWED = 'location.models.LocationManager.get_allowed_ids'


def district_user():
    i_user = InteractiveUser(login_name='scope_test')
    return SimpleNamespace(_u=i_user, is_imis_admin=False, is_anonymous=False)


class PaymentScopeDbTest(TestCase):
    def setUp(self):
        districts = (PaylistItem.objects.filter(is_deleted=False, **{f'{DISTRICT}__isnull': False})
                     .values_list(DISTRICT, flat=True).distinct())
        self.district = districts.first()
        if self.district is None:
            self.skipTest('needs paylist payees with a village location')
        self.items = PaylistItem.objects.filter(is_deleted=False)

    def test_district_user_sees_only_payees_in_their_district(self):
        with mock.patch(ALLOWED, return_value=[self.district]):
            mine = scope(self.items, district_user(), ITEM_HOUSEHOLD_LOCATION)
            outside = mine.exclude(**{DISTRICT: self.district}).exclude(
                payment_account__group_beneficiary__group__location__isnull=True)
            self.assertGreater(mine.count(), 0)
            self.assertFalse(outside.exists())

    def test_paylists_listed_are_those_with_a_payee_in_the_district(self):
        expected = set(self.items.filter(**{DISTRICT: self.district}).values_list('paylist_id', flat=True))
        with mock.patch(ALLOWED, return_value=[self.district]):
            seen = set(visible_paylists(Paylist.objects.filter(is_deleted=False), district_user())
                       .values_list('id', flat=True))
        self.assertTrue(expected <= seen)
        self.assertTrue(seen <= set(self.items.values_list('paylist_id', flat=True)))

    def test_paylist_outside_the_district_is_not_opened(self):
        other = (Paylist.objects.filter(is_deleted=False)
                 .exclude(items__in=self.items.filter(**{DISTRICT: self.district})).first())
        if other is None or not other.items.filter(is_deleted=False).exists():
            self.skipTest('every paylist has a payee in this district')
        with mock.patch(ALLOWED, return_value=[self.district]):
            self.assertIsNone(visible_paylist(district_user(), uuid=other.uuid))

    def test_user_without_districts_sees_nothing(self):
        with mock.patch(ALLOWED, return_value=[]):
            self.assertFalse(scope(PaymentAccount.objects.all(), district_user(), HOUSEHOLD_LOCATION)
                             .exclude(group_beneficiary__group__location__isnull=True).exists())

    def test_admin_and_anonymous(self):
        admin = SimpleNamespace(is_imis_admin=True, is_anonymous=False)
        self.assertEqual(scope(self.items, admin, ITEM_HOUSEHOLD_LOCATION).count(), self.items.count())
        anonymous = SimpleNamespace(is_anonymous=True)
        self.assertFalse(scope(self.items, anonymous, ITEM_HOUSEHOLD_LOCATION).exists())
