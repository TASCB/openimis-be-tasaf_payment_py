from django.core.cache import cache
from django.db.models import Count
from django.test import TestCase

from tasaf_payment.models import (Disbursement, DisbursementStatus, Paylist, PaylistItem, PaylistStatus,
                                  PaymentAccount, PreAuditStatus, VerificationStatus)
from tasaf_payment.services import ALL_BATCH_TYPES, PaylistService, not_on_a_paylist

AUDITOR = 'Disbursement Signer - DIA'
SIGNERS = ('Disbursement Signer - Director of Programs', 'Disbursement Signer - Executive Director',
           'Disbursement Signer - DFA')


def _user(login):
    from core.models import User
    return User.objects.filter(username=login).select_related('i_user').first()


def _give_role(user, role_name):
    from core.models import Role, UserRole
    role = Role.objects.get(name=role_name, validity_to__isnull=True)
    UserRole.objects.get_or_create(user=user.i_user, role=role, validity_to=None, defaults={'audit_user_id': 1})


class DisbursementFixture(TestCase):
    """A payroll with payees, the tz_* signers in their roles; no tests of its own."""

    def setUp(self):
        from payroll.models import BenefitConsumption, Payroll
        cache.clear()
        # Saved records are cached and a rollback does not undo that; leave nothing for later tests.
        self.addCleanup(cache.clear)
        payrolls = (PaylistItem.objects.filter(is_deleted=False, paylist__is_deleted=False,
                                               paylist__payroll__isnull=False)
                    .values('paylist__payroll_id').annotate(n=Count('paylist__batch_type', distinct=True))
                    .order_by('-n').values_list('paylist__payroll_id', flat=True))
        self.payroll_id = payrolls.first()
        users = [_user(login) for login in ('tz_pct_manager', 'tz_auditor', 'tz_dp', 'tz_approver', 'tz_approver2')]
        if not self.payroll_id or not all(users):
            self.skipTest('needs a payroll with paylists and the tz_* test users')
        self.maker, self.auditor, self.dp, self.ed, self.dfa = users
        _give_role(self.auditor, AUDITOR)
        for user, role in zip((self.dp, self.ed, self.dfa), SIGNERS):
            _give_role(user, role)
        _give_role(self.maker, 'PCT Manager')
        self.releaser = _user('tz_finance') or _user('Admin')
        _give_role(self.releaser, 'Disbursement Manager')
        self.use_flow(release_step=True)
        Paylist.objects.filter(payroll_id=self.payroll_id).update(status=PaylistStatus.REJECTED_AT_APPROVAL)
        Payroll.objects.filter(id=self.payroll_id).update(status='APPROVE_FOR_PAYMENT')
        items = PaylistItem.objects.filter(paylist__payroll_id=self.payroll_id, is_deleted=False)
        BenefitConsumption.objects.filter(id__in=items.values('benefit_consumption_id')).update(status='ACCEPTED')
        PaymentAccount.objects.filter(id__in=items.values('payment_account_id')).update(
            verification_status=VerificationStatus.VERIFIED, pre_audit_status=PreAuditStatus.PASSED)

    # ---- helpers ------------------------------------------------------------------------
    def use_flow(self, release_step):
        """The sign-off flow as seeded from code; without the release step it is the flow before 12-17."""
        from approval.apps import DEFAULT_FLOWS, _flow_config
        from approval.models import ApprovalFlow
        from core.models import Role
        from tasaf_payment.disbursement import RELEASE_STEP, flow_code
        roles = {r.name: r.id for r in Role.objects.filter(validity_to__isnull=True).order_by('id')}
        flow = next(f for f in DEFAULT_FLOWS if f['code'] == 'DISBURSEMENT_APPROVAL')
        config = _flow_config(flow, roles)
        if not release_step:
            config['steps'] = [step for step in config['steps'] if step['code'] != RELEASE_STEP]
        ApprovalFlow.objects.filter(code=flow_code()).update(config=config, is_active=True)

    def generate(self):
        with self.captureOnCommitCallbacks(execute=False):
            result = PaylistService(self.maker).generate_sync(self.payroll_id, ALL_BATCH_TYPES, None, 'MUSE')
        self.assertTrue(result['success'], result.get('error'))
        return Disbursement.objects.get(id=result['disbursement_id'])

    def request(self, disbursement):
        from tasaf_payment.disbursement import latest_request
        return latest_request(disbursement)

    def sign(self, user, disbursement, approve=True, comment=None):
        from approval.services import ApprovalService
        req = self.request(disbursement)
        step = req.steps.get(order=req.current_step_order)
        service = ApprovalService(user)
        res = (service.approve if approve else service.reject)(str(req.id), str(step.id), comment=comment)
        disbursement.refresh_from_db()
        return res


class DisbursementDbTest(DisbursementFixture):
    def test_preview_counts_what_generate_creates(self):
        preview = PaylistService(self.maker).preview_generation(self.payroll_id, ALL_BATCH_TYPES, 'MUSE')
        self.assertTrue(preview['success'], preview.get('error'))
        self.assertEqual(sum(c['included'] for c in preview['channels']), preview['included'])
        for channel in preview['channels']:
            self.assertEqual(channel['totals']['items'], channel['included'])
        disbursement = self.generate()
        items = PaylistItem.objects.filter(paylist__disbursement=disbursement, is_deleted=False)
        self.assertEqual(items.count(), preview['included'])
        for channel in preview['channels']:
            self.assertEqual(items.filter(paylist__batch_type=channel['batch_type']).count(), channel['included'])

    def test_signers_review_matches_the_generated_payees(self):
        from tasaf_payment.disbursement import live_items, report
        disbursement = self.generate()
        items = live_items(disbursement)
        result = report(disbursement, items)
        self.assertEqual(result['code'], disbursement.code)
        self.assertEqual(sum(c['totals']['items'] for c in result['channels']), items.count())
        for channel in result['channels']:
            self.assertEqual(channel['totals']['items'], items.filter(paylist__batch_type=channel['batch_type']).count())

    def test_picker_lists_payroll_until_everything_is_on_a_paylist(self):
        def listed():
            return {p['id'] for p in PaylistService(self.maker).payrolls_to_generate()}
        self.assertIn(str(self.payroll_id), listed())
        self.generate()
        preview = PaylistService(self.maker).preview_generation(self.payroll_id, ALL_BATCH_TYPES)
        if preview.get('excluded', {}).keys() - {'ALREADY_ON_PAYLIST', 'OTHER_FSP', 'UNAPPLIED_RESEND'}:
            return
        self.assertNotIn(str(self.payroll_id), listed())

    def test_household_is_paid_once_from_its_one_primary_account(self):
        from django.db import IntegrityError, transaction
        item = (PaylistItem.objects.filter(paylist__payroll_id=self.payroll_id, is_deleted=False,
                                           payment_account__fsp_type='BANK')
                .select_related('payment_account').first())
        if not item:
            self.skipTest('needs a BANK payee on the payroll')
        bank = item.payment_account

        def mobile(primary):
            return PaymentAccount(group_beneficiary_id=bank.group_beneficiary_id, account_number='255712345678',
                                  fsp_type='MOBILE', fsp_name='M-Pesa', is_primary=primary,
                                  verification_status=VerificationStatus.VERIFIED,
                                  pre_audit_status=PreAuditStatus.PASSED)
        with self.assertRaises(IntegrityError), transaction.atomic():
            mobile(True).save(username='Admin')
        mobile = mobile(False)
        mobile.save(username='Admin')
        preview = PaylistService(self.maker).preview_generation(self.payroll_id, ALL_BATCH_TYPES, 'MUSE')
        disbursement = self.generate()
        items = PaylistItem.objects.filter(paylist__disbursement=disbursement, is_deleted=False)
        self.assertEqual(items.filter(benefit_consumption_id=item.benefit_consumption_id).count(), 1)
        self.assertFalse(items.filter(payment_account=mobile).exists())
        self.assertEqual(items.count(), preview['included'])

    def test_one_generate_gives_one_disbursement_with_every_paylist(self):
        disbursement = self.generate()
        paylists = Paylist.objects.filter(disbursement=disbursement)
        self.assertGreater(paylists.count(), 0)
        self.assertEqual(set(paylists.values_list('status', flat=True)), {PaylistStatus.PENDING_APPROVAL})
        self.assertEqual(disbursement.status, DisbursementStatus.PENDING_APPROVAL)
        req = self.request(disbursement)
        self.assertEqual([s.label for s in req.steps.order_by('order')],
                         ['Director of Internal Audit clearance', 'Director of Programs', 'Executive Director',
                          'Director of Finance and Administration', 'Disbursement Manager release'])

    def test_the_disbursement_manager_releases_from_the_inbox_after_the_signatures(self):
        disbursement = self.generate()
        for user in (self.auditor, self.dp, self.ed, self.dfa):
            self.assertTrue(self.sign(user, disbursement)['success'])
        self.assertEqual(disbursement.status, DisbursementStatus.PENDING_APPROVAL)
        self.assertEqual(set(disbursement.paylists.values_list('status', flat=True)), {PaylistStatus.PENDING_APPROVAL})
        with self.captureOnCommitCallbacks(execute=False):
            self.assertTrue(self.sign(self.releaser, disbursement)['success'])
        self.assertEqual(disbursement.status, DisbursementStatus.RELEASED)
        self.assertEqual(disbursement.json_ext['released']['by'], self.releaser.username)
        self.assertEqual(set(disbursement.paylists.filter(is_deleted=False).values_list('status', flat=True)),
                         {PaylistStatus.APPROVED})
        self.assertEqual(disbursement.json_ext['signed']['payees'],
                         PaylistItem.objects.filter(paylist__disbursement=disbursement, is_deleted=False).count())

    def test_a_request_made_before_the_release_step_waits_for_the_paylists_page(self):
        self.use_flow(release_step=False)
        disbursement = self.generate()
        for user in (self.auditor, self.dp, self.ed, self.dfa):
            self.assertTrue(self.sign(user, disbursement)['success'])
        self.assertEqual(disbursement.status, DisbursementStatus.APPROVED)
        self.assertEqual(set(disbursement.paylists.values_list('status', flat=True)), {PaylistStatus.PENDING_APPROVAL})

    def test_only_the_current_signer_sees_the_decision(self):
        from types import SimpleNamespace
        from approval.gql_queries import ApprovalRequestGQLType as T
        disbursement = self.generate()

        def can(user):
            req = self.request(disbursement)
            return T.resolve_can_decide(req, SimpleNamespace(context=SimpleNamespace(user=user)))
        self.assertEqual([can(u) for u in (self.auditor, self.dp, self.ed)], [True, False, False])
        self.sign(self.auditor, disbursement)
        self.assertEqual([can(u) for u in (self.auditor, self.dp, self.ed)], [False, True, False])
        self.sign(self.dp, disbursement)
        self.assertEqual([can(u) for u in (self.dp, self.ed)], [False, True])

    def test_an_internal_auditor_without_the_dia_role_cannot_clear(self):
        auditor = _user('tz_council')
        if not auditor:
            self.skipTest('needs the tz_council test user')
        from core.models import Role
        _give_role(auditor, 'Internal Auditor')
        disbursement = self.generate()
        first = self.request(disbursement).steps.get(order=1)
        self.assertEqual(Role.objects.get(id=first.assigned_role_id).name, AUDITOR)
        self.assertFalse(self.sign(auditor, disbursement)['success'])
        self.assertTrue(self.sign(self.auditor, disbursement)['success'])

    def test_the_release_tells_the_submitter(self):
        from unittest import mock
        disbursement = self.generate()
        with mock.patch('tasaf_payment.events.emit_disbursement_event') as emit:
            for user in (self.auditor, self.dp, self.ed, self.dfa):
                self.sign(user, disbursement)
            emit.assert_not_called()
            self.sign(self.releaser, disbursement)
        emit.assert_called_once()
        self.assertEqual(emit.call_args.args[1], 'released')
        self.assertEqual(emit.call_args.kwargs['paylists'], disbursement.paylists.filter(is_deleted=False).count())

    def test_each_step_is_its_signer_roles_only(self):
        disbursement = self.generate()
        self.assertFalse(self.sign(self.dp, disbursement)['success'])
        self.assertFalse(self.sign(self.maker, disbursement)['success'])
        self.assertTrue(self.sign(self.auditor, disbursement)['success'])
        self.assertFalse(self.sign(self.auditor, disbursement)['success'])
        self.assertFalse(self.sign(self.ed, disbursement)['success'])
        self.assertTrue(self.sign(self.dp, disbursement)['success'])
        self.assertFalse(self.sign(self.dp, disbursement)['success'])
        self.assertEqual(disbursement.status, DisbursementStatus.PENDING_APPROVAL)

    def test_a_payment_approver_without_the_signer_role_cannot_sign(self):
        from core.models import UserRole
        disbursement = self.generate()
        self.sign(self.auditor, disbursement)
        UserRole.objects.filter(user=self.dp.i_user, role__name=SIGNERS[0]).delete()
        cache.clear()
        self.assertFalse(self.sign(self.dp, disbursement)['success'])

    def test_paylist_cannot_be_approved_on_its_own(self):
        disbursement = self.generate()
        paylist = disbursement.paylists.first()
        result = PaylistService(self.dp).approve(str(paylist.uuid))
        self.assertEqual(result['error'], 'tasaf_payment.error.signed_on_disbursement')

    def test_reject_sends_it_back_to_pct_m_and_resubmit_starts_again(self):
        from tasaf_payment.disbursement import DisbursementService
        disbursement = self.generate()
        self.sign(self.auditor, disbursement)
        self.sign(self.dp, disbursement)
        self.sign(self.ed, disbursement, approve=False, comment='Check Monduli totals')
        self.assertEqual(disbursement.status, DisbursementStatus.RETURNED)
        self.assertEqual(disbursement.json_ext['returned']['comment'], 'Check Monduli totals')
        self.assertEqual(set(disbursement.paylists.values_list('status', flat=True)),
                         {PaylistStatus.PENDING_APPROVAL})
        self.assertTrue(DisbursementService(self.maker).resubmit(disbursement.id)['success'])
        disbursement.refresh_from_db()
        self.assertEqual(disbursement.status, DisbursementStatus.PENDING_APPROVAL)
        self.assertEqual(self.request(disbursement).current_step_order, 1)

    def test_the_auditor_sees_and_hears_why_a_later_signer_rejected(self):
        from notifications.models import Notification
        from tasaf_payment.disbursement import DisbursementService, returns
        disbursement = self.generate()
        self.sign(self.auditor, disbursement)
        with self.captureOnCommitCallbacks(execute=True):
            self.sign(self.dp, disbursement, approve=False, comment='Remove the P3 duplicates')
        self.assertTrue(DisbursementService(self.maker).resubmit(disbursement.id)['success'])
        self.assertEqual([(r['decision'], r['comment']) for r in returns(disbursement)],
                         [('REJECTED', 'Remove the P3 duplicates')])
        notice = Notification.objects.filter(recipient=self.auditor, type__code='approval.stopped_after_you').first()
        self.assertIsNotNone(notice)
        self.assertIn('Remove the P3 duplicates', notice.body)
        self.assertFalse(Notification.objects.filter(recipient=self.dp, type__code='approval.stopped_after_you'))

    def test_removed_payees_free_their_benefits(self):
        from tasaf_payment.disbursement import DisbursementService
        disbursement = self.generate()
        self.sign(self.auditor, disbursement, approve=False, comment='Wrong household in Monduli')
        self.assertEqual(disbursement.json_ext['returned']['step'], 'Director of Internal Audit clearance')
        item = PaylistItem.objects.filter(paylist__disbursement=disbursement, is_deleted=False).first()
        result = DisbursementService(self.maker).remove_payees(disbursement.id, [item.id], 'Wrong household')
        self.assertTrue(result['success'], result.get('error'))
        from payroll.models import BenefitConsumption
        self.assertTrue(not_on_a_paylist(BenefitConsumption.objects.filter(id=item.benefit_consumption_id)).exists())

    def test_household_named_by_the_signer_is_flagged_and_dropped_on_resubmit(self):
        from tasaf_payment.disbursement import NAMED, DisbursementService, flagged_payees
        disbursement = self.generate()
        item = (PaylistItem.objects.filter(paylist__disbursement=disbursement, is_deleted=False)
                .select_related('payment_account__group_beneficiary__group').first())
        hhid = item.payment_account.group_beneficiary.group.code
        self.sign(self.auditor, disbursement, approve=False, comment=f'Remove {hhid.lower()} please')
        flagged = {f['uuid']: f['reasons'] for f in flagged_payees(disbursement)}
        self.assertIn(NAMED, flagged[str(item.id)])
        result = DisbursementService(self.maker).resubmit(disbursement.id, [item.id], 'Named by audit')
        self.assertTrue(result['success'], result.get('error'))
        disbursement.refresh_from_db()
        self.assertEqual(disbursement.status, DisbursementStatus.PENDING_APPROVAL)
        self.assertTrue(PaylistItem.objects.get(id=item.id).is_deleted)

    def test_resubmit_that_would_empty_the_disbursement_removes_nobody(self):
        from tasaf_payment.disbursement import DisbursementService, live_items
        disbursement = self.generate()
        self.sign(self.auditor, disbursement, approve=False, comment='Remove everyone')
        uuids = list(live_items(disbursement).values_list('id', flat=True))
        result = DisbursementService(self.maker).resubmit(disbursement.id, uuids, 'All of them')
        self.assertEqual(result['error'], 'tasaf_payment.error.disbursement_empty')
        self.assertEqual(live_items(disbursement).count(), len(uuids))

    def test_cancel_releases_every_benefit(self):
        from tasaf_payment.disbursement import DisbursementService
        disbursement = self.generate()
        self.sign(self.auditor, disbursement, approve=False)
        benefits = PaylistItem.objects.filter(paylist__disbursement=disbursement).values('benefit_consumption_id')
        self.assertTrue(DisbursementService(self.maker).cancel(disbursement.id, 'Wrong window')['success'])
        disbursement.refresh_from_db()
        self.assertEqual(disbursement.status, DisbursementStatus.CANCELLED)
        self.assertEqual(set(disbursement.paylists.values_list('status', flat=True)),
                         {PaylistStatus.REJECTED_AT_APPROVAL})
        from payroll.models import BenefitConsumption
        self.assertEqual(not_on_a_paylist(BenefitConsumption.objects.filter(id__in=benefits)).count(),
                         BenefitConsumption.objects.filter(id__in=benefits).count())

    def test_pct_m_cannot_change_a_disbursement_being_signed(self):
        from tasaf_payment.disbursement import DisbursementService
        disbursement = self.generate()
        result = DisbursementService(self.maker).cancel(disbursement.id)
        self.assertEqual(result['error'], 'tasaf_payment.error.disbursement_not_returned')

    def test_review_does_not_query_once_per_payee(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from tasaf_payment.disbursement import live_items, report
        disbursement = self.generate()
        items = live_items(disbursement)
        if items.count() < 30:
            self.skipTest('needs a disbursement of at least 30 payees')
        from payroll.models import BenefitConsumption
        for benefit in BenefitConsumption.objects.filter(id__in=items.values('benefit_consumption_id')):
            ext = {k: v for k, v in (benefit.json_ext or {}).items() if k != 'beneficiary_group_id'}
            BenefitConsumption.objects.filter(id=benefit.id).update(json_ext=ext)
        with CaptureQueriesContext(connection) as queries:
            report(disbursement, items)
        self.assertLess(len(queries), 25, f'{len(queries)} queries for {items.count()} payees')

    def test_signer_sees_every_payee_district_staff_only_theirs(self):
        from unittest import mock
        from tasaf_payment.disbursement import live_items, visible_items
        from tasaf_payment.tests.test_scope_db import ALLOWED, DISTRICT, district_user
        disbursement = self.generate()
        items = live_items(disbursement)
        districts = list(items.values_list(DISTRICT, flat=True).distinct())
        if len(districts) < 2:
            self.skipTest('needs payees in two districts')
        staff = district_user()
        staff.has_perms = lambda perms: False
        with mock.patch(ALLOWED, return_value=[districts[0]]):
            self.assertEqual(self.dp.has_perms(['270305']), True)
            self.assertEqual(visible_items(disbursement, self.dp).count(), items.count())
            mine = visible_items(disbursement, staff)
            self.assertLess(mine.count(), items.count())
            self.assertFalse(mine.exclude(**{DISTRICT: districts[0]}).exists())

    def test_too_many_payees_to_remove_is_refused(self):
        from tasaf_payment.disbursement import MAX_REMOVE, DisbursementService
        disbursement = self.generate()
        Disbursement.objects.filter(id=disbursement.id).update(status=DisbursementStatus.RETURNED)
        import uuid
        res = DisbursementService(self.maker).remove_payees(disbursement.id, [uuid.uuid4()] * (MAX_REMOVE + 1))
        self.assertFalse(res['success'])
        self.assertEqual(res['error'], 'tasaf_payment.error.too_many_payees_to_remove')


class StalePaylistOutcomeDbTest(TestCase):
    def setUp(self):
        self.addCleanup(cache.clear)

    def test_late_cancel_never_reopens_a_sent_paylist(self):
        from tasaf_payment.approval_adapter import PaylistApprovalAdapter
        from approval.models import ApprovalFlow, ApprovalRequest
        from django.contrib.contenttypes.models import ContentType
        from core.models import User
        paylist = Paylist.objects.filter(is_deleted=False, status=PaylistStatus.CLOSED).first()
        flow = ApprovalFlow.objects.filter(code='PAYMENT_APPROVAL').first()
        if not paylist or not flow:
            self.skipTest('needs a CLOSED paylist and the PAYMENT_APPROVAL flow')
        req = ApprovalRequest(flow=flow, content_type=ContentType.objects.get_for_model(Paylist),
                              object_id=str(paylist.id), status='CANCELLED', current_step_order=1)
        req.save(username='Admin')
        cls = type('S', (), {'user': User.objects.filter(username='Admin').first()})
        PaylistApprovalAdapter.on_finalized(result={'data': {'domain': 'tasaf_payment.Paylist', 'id': str(req.id),
                                                             'decision': 'CANCELLED'}}, cls_=cls)
        paylist.refresh_from_db()
        self.assertEqual(paylist.status, PaylistStatus.CLOSED)
