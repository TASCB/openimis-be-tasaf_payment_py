from unittest import mock

from django.core.cache import cache
from django.test import TestCase

from tasaf_payment.closure import ClosureService, checklist, is_closed, latest_request
from tasaf_payment.models import CycleClosureStatus, Paylist, PaymentCycleClosure
from tasaf_payment.tests.test_disbursement_db import _give_role, _user

CLEAR = {'blocks': [], 'exceptions': [{'key': 'payees_not_reported', 'count': 2, 'amount': 28000.0}],
         'carry_forward': {'count': 0, 'amount': 0.0}}
BLOCKED = {**CLEAR, 'blocks': [{'key': 'unapplied_undecided', 'count': 1, 'amount': 14000.0}]}


class CycleClosureDbTest(TestCase):

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        paylist = Paylist.objects.filter(is_deleted=False, payment_cycle__isnull=False,
                                         payroll__isnull=False).select_related('payment_cycle').first()
        self.maker, self.finance = _user('tz_maker'), _user('tz_finance')
        if not paylist or not self.maker or not self.finance:
            self.skipTest('needs a paylist in a payment cycle and the tz_maker / tz_finance users')
        self.paylist, self.cycle = paylist, paylist.payment_cycle
        PaymentCycleClosure.objects.filter(payment_cycle=self.cycle).delete()
        _give_role(self.maker, 'Disbursement Maker')
        _give_role(self.finance, 'Finance Manager (Reviewer)')

    def request_close(self, check=CLEAR, note='All payments settled'):
        with mock.patch('tasaf_payment.closure.checklist', return_value=check):
            return ClosureService(self.maker).request_close(self.cycle.id, note)

    def decide(self, user, how='approve', comment='Checked'):
        from approval.services import ApprovalService
        closure = PaymentCycleClosure.objects.get(payment_cycle=self.cycle)
        req = latest_request(closure)
        step = req.steps.get(order=req.current_step_order)
        res = getattr(ApprovalService(user), how)(str(req.id), str(step.id), comment=comment)
        closure.refresh_from_db()
        return res, closure

    def test_the_checklist_reads_the_cycle(self):
        check = checklist(self.cycle)
        self.assertEqual(set(check), {'blocks', 'exceptions', 'carry_forward'})
        self.assertTrue(all(b['count'] for b in check['blocks'] + check['exceptions']))

    def test_a_blocked_cycle_cannot_be_put_up_for_closure(self):
        result = self.request_close(BLOCKED)
        self.assertFalse(result['success'])
        self.assertFalse(is_closed(self.cycle.id))

    def test_a_note_is_required(self):
        self.assertFalse(self.request_close(note=' ')['success'])

    def test_finance_approval_closes_the_cycle_and_locks_user_actions(self):
        from tasaf_payment.services import PaylistService
        self.assertTrue(self.request_close()['success'])
        self.assertEqual(PaymentCycleClosure.objects.get(payment_cycle=self.cycle).status,
                         CycleClosureStatus.PENDING_APPROVAL)
        res, closure = self.decide(self.finance)
        self.assertTrue(res.get('success'), res)
        self.assertEqual(closure.status, CycleClosureStatus.CLOSED)
        self.assertEqual(list(closure.events.values_list('kind', flat=True).order_by('at', 'id')),
                         ['CLOSE_REQUESTED', 'CLOSED'])
        self.assertEqual(PaylistService(self.maker).payroll_status_error(self.paylist.payroll_id),
                         'tasaf_payment.error.cycle_closed')
        self.assertFalse(PaylistService(self.maker).submit(str(self.paylist.uuid))['success'])

    def test_the_requester_cannot_approve_their_own_closure(self):
        self.assertTrue(self.request_close()['success'])
        res, closure = self.decide(self.maker)
        self.assertFalse(res.get('success'))
        self.assertEqual(closure.status, CycleClosureStatus.PENDING_APPROVAL)

    def test_finance_can_send_it_back_open(self):
        self.assertTrue(self.request_close()['success'])
        res, closure = self.decide(self.finance, 'reject', 'Resolve the unreported payees first')
        self.assertTrue(res.get('success'), res)
        self.assertEqual(closure.status, CycleClosureStatus.OPEN)
        self.assertEqual(closure.events.order_by('-at', '-id').first().note, 'Resolve the unreported payees first')

    def test_reopen_needs_finance_and_a_reason(self):
        self.request_close()
        self.decide(self.finance)
        self.assertTrue(self.request_close(note='')['success'] is False)
        with mock.patch('tasaf_payment.closure.checklist', return_value=BLOCKED):
            result = ClosureService(self.maker).request_reopen(self.cycle.id, 'MUSE reported late')
        self.assertTrue(result['success'], result)
        self.assertTrue(is_closed(self.cycle.id))
        res, closure = self.decide(self.finance)
        self.assertEqual(closure.status, CycleClosureStatus.OPEN)
        self.assertFalse(is_closed(self.cycle.id))

    def test_a_system_change_after_closure_is_recorded(self):
        self.request_close()
        _, closure = self.decide(self.finance)
        self.paylist.muse_status_desc = 'Late MUSE answer'
        self.paylist.save(user=self.maker)
        self.assertTrue(closure.events.filter(kind='POST_CLOSURE').exists())
