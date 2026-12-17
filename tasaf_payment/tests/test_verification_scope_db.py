from django.core.exceptions import ValidationError
from django.test import TestCase

from tasaf_payment.tasks import build_account_queryset


def _limited_user():
    from core.models import User
    from payroll.scope import sees_all_locations
    return next((u for u in User.objects.filter(username__startswith='tz_').order_by('username')
                 if not sees_all_locations(u)), None)


class VerificationScopeDbTest(TestCase):
    """A district user (TMO) sends only their districts' accounts and cannot touch whole GePG/TIPS messages."""

    def setUp(self):
        from tasaf_payment.models import PaymentAccount
        self.user = _limited_user()
        if not self.user or not PaymentAccount.objects.filter(is_deleted=False).exists():
            self.skipTest('needs a district-limited tz_* user and payment accounts')

    def test_selected_accounts_outside_the_districts_are_dropped(self):
        from tasaf_payment.models import PaymentAccount
        from tasaf_payment.scope import HOUSEHOLD_LOCATION
        from payroll.scope import location_q
        outside = (PaymentAccount.objects.filter(is_deleted=False)
                   .exclude(location_q(self.user, HOUSEHOLD_LOCATION)).values_list('uuid', flat=True)[:5])
        if not outside:
            self.skipTest('every account is in the user\'s districts')
        self.assertFalse(build_account_queryset({'account_uuids': list(outside)}, self.user).exists())
        self.assertEqual(build_account_queryset({'account_uuids': list(outside)}).count(), len(outside))

    def test_whole_request_resend_needs_country_wide_access(self):
        from unittest import mock
        from tasaf_payment.gql_mutations import _require_whole_request
        with mock.patch.object(self.user, 'has_perms', return_value=True), \
                self.assertRaisesMessage(ValidationError, 'whole_request_country_wide_only'):
            _require_whole_request(self.user)
