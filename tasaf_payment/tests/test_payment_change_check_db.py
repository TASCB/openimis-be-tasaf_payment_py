from unittest import mock

from django.core.cache import cache
from django.test import TestCase

from tasaf_payment import account_check
from tasaf_payment.models import (AccountCheckJob, AccountCheckResult, AccountCheckRow, AccountCheckSource,
                                  PaymentAccount, VerificationStatus)

NEW_NUMBER = '99887766554433'


def _user(login):
    from core.models import User
    return User.objects.filter(username=login).select_related('i_user').first()


def _give_rights(user, role_name, rights):
    from core.models import Role, RoleRight, UserRole
    role = Role.objects.filter(name=role_name, validity_to__isnull=True).first()
    if role is None:
        role = Role(name=role_name, is_system=0, is_blocked=False, audit_user_id=1)
        role.save()
    for right in rights:
        RoleRight.objects.get_or_create(role=role, right_id=right, validity_to=None, defaults={'audit_user_id': 1})
    UserRole.objects.get_or_create(user=user.i_user, role=role, validity_to=None, defaults={'audit_user_id': 1})


@mock.patch('tasaf_payment.account_check.queue_send', return_value=None)
class PaymentChangeCheckDbTest(TestCase):
    """The TMO's approval checks the proposed account; a full match is verified without the queue."""

    def setUp(self):
        from case_management.models import PendingDataUpdate, PendingStatus
        from location.models import UserDistrict
        from tasaf_payment.services import account_payment_in_flight
        cache.clear()
        self.addCleanup(cache.clear)
        self.maker, self.tmo, self.hq = _user('tz_paaf'), _user('tz_tmo'), _user('tz_auditor')
        self.account = next((a for a in PaymentAccount.objects.filter(
            is_deleted=False, fsp_type='BANK', group_beneficiary__group__location__parent__parent__name='Monduli')
            .select_related('group_beneficiary__group__location__parent__parent')
            if not account_payment_in_flight(a.id)), None) if all((self.maker, self.tmo, self.hq)) else None
        if self.account is None:
            self.skipTest('needs tz_paaf, tz_tmo, tz_auditor and a Monduli bank account with no payment in flight')
        _give_rights(self.maker, 'PAA Facilitator', [290203])
        _give_rights(self.tmo, 'TMO', [290501, 290502, 290504])
        _give_rights(self.hq, 'HQ approver (test)', [290501, 290503])
        UserDistrict.objects.get_or_create(user=self.hq.i_user,
                                           location=self.account.group_beneficiary.group.location.parent.parent,
                                           validity_to=None, defaults={'audit_user_id': 1})
        PendingDataUpdate.objects.filter(group=self.account.group_beneficiary.group,
                                         status=PendingStatus.PENDING).update(status=PendingStatus.CANCELLED)
        cache.clear()

    def propose_and_tmo_approve(self):
        from case_management import services
        from case_management.models import PendingDataUpdate, PendingStatus, UpdateType
        result = services.PaymentChangeService(self.maker).update_details(
            self.account.id, {'account_number': NEW_NUMBER}, reason_code='BENEFICIARY_REQUEST',
            reason_text='Beneficiary opened a new account')
        self.assertTrue(result['success'], result)
        record = PendingDataUpdate.objects.get(group=self.account.group_beneficiary.group,
                                               update_type=UpdateType.PAYMENT_CHANGE, status=PendingStatus.PENDING)
        self.assertTrue(services.PendingUpdateService(self.tmo).decide(record.id, True)['success'])
        record.refresh_from_db()
        return record

    def hq_approve(self, record):
        from case_management import services
        self.assertTrue(services.PendingUpdateService(self.hq).decide(record.id, True)['success'])
        record.refresh_from_db()
        self.account.refresh_from_db()

    def answer(self, record, result=AccountCheckResult.VERIFIED, name=None):
        from tasaf_payment.services import household_names
        row = AccountCheckRow.objects.get(job__uuid=record.summary['account_check']['job'])
        AccountCheckJob.objects.filter(id=row.job_id).update(status='SENT')
        row.result, row.provider_name = result, household_names(self.account)[0] if name is None else name
        row.save()
        with self.captureOnCommitCallbacks(execute=True):
            account_check.complete(row.job_id)
        record.refresh_from_db()
        self.account.refresh_from_db()

    def test_tmo_approval_checks_the_proposed_number_out_of_sight(self, sent):
        record = self.propose_and_tmo_approve()
        row = AccountCheckRow.objects.get(job__uuid=record.summary['account_check']['job'])
        self.assertEqual((row.account_number, row.job.source), (NEW_NUMBER, AccountCheckSource.PAYMENT_CHANGE))
        self.assertEqual(sent.call_count, 1)
        self.assertFalse(account_check.visible_jobs(AccountCheckJob.objects.filter(id=row.job_id), self.hq).exists())

    def test_a_match_before_hq_approval_verifies_without_the_queue(self, _):
        record = self.propose_and_tmo_approve()
        self.answer(record)
        self.assertNotEqual(self.account.account_number, NEW_NUMBER)  # the change waits for HQ
        self.hq_approve(record)
        self.assertEqual((self.account.account_number, self.account.verification_status),
                         (NEW_NUMBER, VerificationStatus.VERIFIED))
        self.assertEqual(record.summary['account_check']['applied'], VerificationStatus.VERIFIED)

    def test_a_match_after_hq_approval_still_verifies(self, _):
        record = self.propose_and_tmo_approve()
        self.hq_approve(record)
        self.assertEqual(self.account.verification_status, VerificationStatus.PENDING)
        self.answer(record)
        self.assertEqual(self.account.verification_status, VerificationStatus.VERIFIED)

    def test_no_account_at_the_provider_leaves_it_to_the_queue(self, _):
        record = self.propose_and_tmo_approve()
        self.answer(record, AccountCheckResult.NOT_FOUND, name='')
        self.hq_approve(record)
        self.assertEqual(self.account.verification_status, VerificationStatus.PENDING)
        self.assertEqual(record.summary['account_check']['result'], AccountCheckResult.NOT_FOUND)

    def test_an_answer_for_a_rejected_change_touches_nothing(self, _):
        from case_management import services
        record = self.propose_and_tmo_approve()
        before = (self.account.account_number, self.account.verification_status)
        self.assertTrue(services.PendingUpdateService(self.hq).decide(record.id, False, note='wrong')['success'])
        self.answer(record)
        self.assertEqual((self.account.account_number, self.account.verification_status), before)
