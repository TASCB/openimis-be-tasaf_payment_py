from datetime import date

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.test import TestCase

from tasaf_payment.creation_approval import DOMAIN, check_payroll, require_usable


def _user(login):
    from core.models import User
    return User.objects.filter(username=login).select_related('i_user').first()


class CreationApprovalDbTest(TestCase):
    """A PCT Officer's programme, payment plan or window is blocked until the PCT Manager approves it."""

    def setUp(self):
        from approval.apps import DEFAULT_FLOWS, _flow_config
        from approval.models import ApprovalFlow
        from core.models import Role
        cache.clear()
        self.addCleanup(cache.clear)
        self.officer, self.manager = _user('tz_pct_officer'), _user('tz_pct_manager')
        if not self.officer or not self.manager or not self.manager.has_perms(['270311']):
            self.skipTest('needs tz_pct_officer and tz_pct_manager with migration 0081')
        roles = {r.name: r.id for r in Role.objects.filter(validity_to__isnull=True).order_by('id')}
        flow = next(f for f in DEFAULT_FLOWS if f['code'] == 'PCT_CREATION_APPROVAL')
        ApprovalFlow.objects.filter(code=flow['code']).update(config=_flow_config(flow, roles), is_active=True)

    def window(self, user, code='PCT-TEST-WIN'):
        from payment_cycle.models import PaymentCycle
        window = PaymentCycle(code=code, start_date=date(2027, 1, 1), end_date=date(2027, 1, 31), status='ACTIVE')
        window.save(user=user)
        return window

    def request(self, obj):
        from approval.models import ApprovalRequest
        return ApprovalRequest.objects.filter(object_id=str(obj.id), flow__domain=DOMAIN).first()

    def decide(self, obj, approve):
        from approval.services import ApprovalService
        req = self.request(obj)
        step = req.steps.get(order=req.current_step_order)
        service = ApprovalService(self.manager)
        return (service.approve if approve else service.reject)(str(req.id), str(step.id), comment='test')

    def test_an_officers_window_waits_for_the_manager(self):
        window = self.window(self.officer)
        req = self.request(window)
        self.assertEqual(req.status, 'PENDING')
        self.assertEqual(req.summary['kind'], 'payment_window')
        with self.assertRaisesMessage(ValidationError, 'payment_window_waiting_approval'):
            check_payroll(data=[[{'payment_cycle_id': window.id, 'payment_plan_id': None}], {}])

    def test_approval_unblocks_and_rejection_keeps_it_blocked(self):
        approved, rejected = self.window(self.officer, 'PCT-TEST-A'), self.window(self.officer, 'PCT-TEST-R')
        self.assertTrue(self.decide(approved, True)['success'])
        self.assertTrue(self.decide(rejected, False)['success'])
        require_usable(payment_cycle_id=approved.id)
        with self.assertRaisesMessage(ValidationError, 'payment_window_rejected'):
            require_usable(payment_cycle_id=rejected.id)

    def test_the_officer_cannot_approve_their_own(self):
        from approval.services import ApprovalService
        req = self.request(self.window(self.officer))
        step = req.steps.get(order=1)
        self.assertFalse(ApprovalService(self.officer).approve(str(req.id), str(step.id))['success'])

    def test_the_managers_own_window_needs_no_approval(self):
        window = self.window(self.manager)
        self.assertIsNone(self.request(window))
        require_usable(payment_cycle_id=window.id)

    def test_no_enrolment_into_a_programme_waiting_for_approval(self):
        from individual.models import Group
        from social_protection.models import BenefitPlan, GroupBeneficiary
        group = Group.objects.filter(is_deleted=False).first()
        if not group:
            self.skipTest('needs a household')
        programme = BenefitPlan(code='PCTTSTBP', name='Test programme', type='GROUP')
        programme.save(user=self.officer)
        self.assertEqual(self.request(programme).summary['kind'], 'programme')
        with self.assertRaisesMessage(ValidationError, 'programme_waiting_approval'):
            GroupBeneficiary(group=group, benefit_plan=programme, status='ACTIVE').save(user=self.officer)

    def test_without_the_flow_the_record_is_not_kept(self):
        from approval.models import ApprovalFlow
        from payment_cycle.models import PaymentCycle
        ApprovalFlow.objects.filter(code='PCT_CREATION_APPROVAL').update(is_active=False)
        with self.assertRaisesMessage(ValidationError, 'creation_approval_not_ready'):
            self.window(self.officer, 'PCT-TEST-NOFLOW')
        self.assertFalse(PaymentCycle.objects.filter(code='PCT-TEST-NOFLOW', is_deleted=False).exists())
