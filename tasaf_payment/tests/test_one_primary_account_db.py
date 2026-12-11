from datetime import datetime, timezone

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase

from tasaf_payment.models import PaymentAccount
from tasaf_payment.primary_account import _keep_order
from tasaf_payment.validation import PaymentAccountValidation


class OnePrimaryAccountDbTest(TestCase):

    def setUp(self):
        from core.models import User
        self.user = User.objects.filter(username='Admin').first()
        self.account = PaymentAccount.objects.filter(is_primary=True, is_deleted=False,
                                                     group_beneficiary__isnull=False).first()
        if not self.user or not self.account:
            self.skipTest('needs the Admin user and a primary account')

    def create_data(self, **extra):
        return {'group_beneficiary_id': self.account.group_beneficiary_id, 'account_number': '255712345678',
                'fsp_type': 'MOBILE', 'fsp_name': 'M-Pesa', **extra}

    def test_save_records_the_household(self):
        PaymentAccount.objects.filter(id=self.account.id).update(group_id=None)
        account = PaymentAccount.objects.get(id=self.account.id)
        account.save(user=self.user)
        self.assertEqual(account.group_id, account.group_beneficiary.group_id)

    def test_a_second_primary_account_is_refused(self):
        with self.assertRaises(ValidationError):
            PaymentAccountValidation.validate_create(self.user, **self.create_data(is_primary=True))

    def test_api_makes_only_a_households_first_account_primary(self):
        from tasaf_payment.services import PaymentAccountService
        result = PaymentAccountService(self.user).create(self.create_data())
        self.assertTrue(result.get('success'), result)
        self.assertFalse(PaymentAccount.objects.get(id=result['data']['id']).is_primary)

    def test_an_account_saved_as_not_primary_stays_not_primary(self):
        other = PaymentAccount(group_beneficiary_id=self.account.group_beneficiary_id, account_number='255712345678',
                               fsp_type='MOBILE', fsp_name='M-Pesa', is_primary=False)
        other.save(user=self.user)
        other.refresh_from_db()
        self.assertFalse(other.is_primary)

    def test_a_second_account_that_is_not_primary_is_allowed(self):
        PaymentAccountValidation.validate_create(self.user, **self.create_data(is_primary=False))

    def test_making_a_second_account_primary_is_refused(self):
        other = PaymentAccount(group_beneficiary_id=self.account.group_beneficiary_id, account_number='255712345678',
                               fsp_type='MOBILE', fsp_name='M-Pesa', is_primary=False)
        other.save(user=self.user)
        with self.assertRaises(ValidationError):
            PaymentAccountValidation.validate_update(self.user, id=other.id, is_primary=True)
        PaymentAccountValidation.validate_update(self.user, id=self.account.id, is_primary=True)


class KeepOrderTest(SimpleTestCase):

    @staticmethod
    def account(name, used=None, verified=False, created=1):
        return {'id': name, 'last_used': used, 'verification_status': 1 if verified else 0,
                'pre_audit_status': 'PASSED' if verified else 'PENDING',
                'date_created': datetime(2026, 1, created, tzinfo=timezone.utc)}

    def kept(self, *accounts):
        return max(accounts, key=_keep_order)['id']

    def test_the_account_used_on_a_paylist_is_kept(self):
        used = datetime(2026, 5, 1, tzinfo=timezone.utc)
        self.assertEqual(self.kept(self.account('paid', used=used), self.account('new', verified=True, created=9)),
                         'paid')

    def test_then_a_verified_and_pre_audited_account(self):
        self.assertEqual(self.kept(self.account('ready', verified=True), self.account('new', created=9)), 'ready')

    def test_then_the_newest(self):
        self.assertEqual(self.kept(self.account('old'), self.account('new', created=9)), 'new')
