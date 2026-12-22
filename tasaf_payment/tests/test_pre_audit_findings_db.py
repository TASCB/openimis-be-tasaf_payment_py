import tempfile

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings

from tasaf_payment import findings
from tasaf_payment.findings import FindingError, answer, review, send, without_held
from tasaf_payment.models import PreAuditFinding, PreAuditFindingStatus as S
from tasaf_payment.tests.test_disbursement_db import _user


def _file(name='evidence.pdf', content=b'%PDF-1.4 evidence'):
    return SimpleUploadedFile(name, content, content_type='application/pdf')


@override_settings(MEDIA_ROOT=tempfile.mkdtemp(prefix='preaudit-test-'))
class PreAuditFindingsDbTest(TestCase):

    def setUp(self):
        from payment_cycle.models import PaymentCycle
        from tasaf_payment.window import window_benefits
        cache.clear()
        self.addCleanup(cache.clear)
        self.auditor, self.pct = _user('tz_auditor'), _user('tz_pct_officer')
        if not self.auditor or not self.pct:
            self.skipTest('needs tz_auditor and tz_pct_officer')
        for cycle in PaymentCycle.objects.filter(is_deleted=False):
            benefits = window_benefits(cycle.id).exclude(group_id=None)
            row = benefits.values('group_id').first()
            if row:
                self.cycle, self.benefits, self.group_id = cycle, benefits, str(row['group_id'])
                break
        else:
            self.skipTest('no payment window with households')

    def item(self, kind='OVERPAID', key=None):
        key = key or self.group_id
        return {'kind': kind, 'key': key, 'detail': {'variance': 7000},
                'households': [{'group_id': self.group_id, 'hhid': 'P3-TEST'}]}

    def sent(self):
        send(self.auditor, self.cycle.id, [self.item()], 'Overpaid by 7,000', [_file('query.pdf')])
        return PreAuditFinding.objects.get(payment_cycle=self.cycle, key=self.group_id)

    def held(self):
        return without_held(self.benefits, self.cycle)[1]

    def test_a_sent_finding_holds_its_household_until_the_auditor_accepts(self):
        self.assertEqual(self.held(), 0)
        finding = self.sent()
        self.assertEqual(finding.status, S.WITH_PCT)
        self.assertGreater(self.held(), 0)
        self.assertEqual(send(self.auditor, self.cycle.id, [self.item()])['already_open'], 1)
        answer(self.pct, [finding.id], 'Removed the extra student', [_file()])
        self.assertGreater(self.held(), 0)
        review(self.auditor, [finding.id], findings.ACCEPTED)
        finding.refresh_from_db()
        self.assertEqual(finding.status, S.ACCEPTED)
        self.assertEqual(self.held(), 0)

    def test_send_back_and_exclude_keep_the_hold_and_need_a_reason(self):
        finding = self.sent()
        answer(self.pct, [finding.id], 'Corrected', [_file()])
        with self.assertRaises(FindingError):
            review(self.auditor, [finding.id], findings.SENT_BACK, '')
        review(self.auditor, [finding.id], findings.SENT_BACK, 'The evidence is for another household')
        self.assertGreater(self.held(), 0)
        answer(self.pct, [finding.id], 'Right household now', [_file()])
        review(self.auditor, [finding.id], findings.EXCLUDED, 'Not eligible this window')
        finding.refresh_from_db()
        self.assertEqual(finding.status, S.EXCLUDED)
        self.assertGreater(self.held(), 0)

    def test_pct_must_attach_evidence_and_each_side_keeps_to_its_step(self):
        finding = self.sent()
        with self.assertRaises(FindingError):
            answer(self.pct, [finding.id], 'Corrected', [])
        with self.assertRaises(FindingError):
            answer(self.auditor, [finding.id], 'Corrected', [_file()])
        with self.assertRaises(FindingError):
            send(self.pct, self.cycle.id, [self.item(key='other')])
        with self.assertRaises(FindingError):
            review(self.auditor, [finding.id], findings.ACCEPTED)
        with self.assertRaises(FindingError):
            answer(self.pct, [finding.id], 'Corrected', [_file('run.exe')])

    def test_the_history_keeps_every_note_and_file(self):
        finding = self.sent()
        answer(self.pct, [finding.id], 'Corrected', [_file('a.pdf'), _file('b.png', b'png')])
        detail = findings.finding_detail(finding.id)
        self.assertEqual([m['action'] for m in detail['messages']], ['SENT', 'CORRECTED'])
        self.assertEqual([a['name'] for a in detail['messages'][1]['attachments']], ['a.pdf', 'b.png'])
        stored = findings.attachment(detail['messages'][1]['attachments'][0]['id'])
        self.assertEqual(stored.file.open('rb').read(), b'%PDF-1.4 evidence')
        page = findings.findings_page(self.cycle.id, status=S.CORRECTED)
        self.assertEqual((page['total'], page['rows'][0]['files']), (1, 3))
        self.assertEqual(findings.finding_keys(self.cycle.id)[f'OVERPAID:{self.group_id}']['status'], S.CORRECTED)

    def test_pct_hears_of_new_findings_and_the_auditor_hears_of_the_answer(self):
        from notifications.models import Notification
        with self.captureOnCommitCallbacks(execute=True):
            finding = self.sent()
        self.assertTrue(Notification.objects.filter(recipient=self.pct, type__code='payment.preaudit.sent').exists())
        with self.captureOnCommitCallbacks(execute=True):
            answer(self.pct, [finding.id], 'Corrected', [_file()])
        self.assertTrue(Notification.objects.filter(recipient=self.auditor,
                                                    type__code='payment.preaudit.corrected').exists())

    def test_data_updates_list_the_window_households_changes(self):
        report = findings.data_updates(self.cycle.id)
        self.assertEqual(report['total'], sum(report['counts'].values()))
        self.assertTrue(all(r['hhid'] is not None for r in report['rows']))

    def test_bad_requests_get_a_message_not_a_crash(self):
        from rest_framework.test import APIRequestFactory, force_authenticate
        from tasaf_payment.views import pre_audit_findings
        for call in (lambda: answer(self.pct, [], 'Corrected', [_file()]),
                     lambda: answer(self.pct, ['not-an-id'], 'Corrected', [_file()]),
                     lambda: review(self.auditor, [], findings.ACCEPTED),
                     lambda: send(self.auditor, 'not-an-id', [self.item()]),
                     lambda: send(self.auditor, self.cycle.id, self.item()),
                     lambda: send(self.auditor, self.cycle.id, [{**self.item(), 'households': 'P3-1'}])):
            with self.assertRaises(FindingError):
                call()
        request = APIRequestFactory().post('/pre_audit/findings/', {'action': 'CORRECTED', 'finding_ids': '[]',
                                                                    'note': 'x'}, format='multipart')
        force_authenticate(request, user=self.pct)
        self.assertEqual(pre_audit_findings(request).status_code, 400)

    def test_one_upload_is_stored_once_for_every_finding(self):
        import os
        from django.conf import settings
        from tasaf_payment.models import PreAuditAttachment
        before = sum(len(f) for _, _, f in os.walk(settings.MEDIA_ROOT))
        send(self.auditor, self.cycle.id, [self.item(), self.item('SAME_PERSON', 'NIN-1')], 'Two', [_file('q.pdf')])
        rows = PreAuditAttachment.objects.filter(message__finding__payment_cycle=self.cycle, file_name='q.pdf')
        self.assertEqual(rows.count(), 2)
        self.assertEqual(len({r.file.name for r in rows}), 1)
        self.assertEqual(sum(len(f) for _, _, f in os.walk(settings.MEDIA_ROOT)) - before, 1)
        self.assertEqual(rows.first().file.read(), b'%PDF-1.4 evidence')

    def test_only_one_open_finding_per_kind_and_key(self):
        from django.db import IntegrityError, transaction
        finding = self.sent()
        with self.assertRaises(IntegrityError), transaction.atomic():
            PreAuditFinding(payment_cycle=self.cycle, kind=finding.kind, key=finding.key).save(user=self.auditor)
        answer(self.pct, [finding.id], 'Corrected', [_file()])
        review(self.auditor, [finding.id], findings.ACCEPTED)
        self.assertEqual(send(self.auditor, self.cycle.id, [self.item()])['sent'], 1)


@override_settings(MEDIA_ROOT=tempfile.mkdtemp(prefix='preaudit-test-'))
class PreAuditHoldAtReviewDbTest(TestCase):

    def test_review_counts_the_payees_a_finding_holds(self):
        from payroll.models import BenefitConsumption, BenefitConsumptionStatus, Payroll, PayrollBenefitConsumption
        from tasaf_payment.services import ALL_BATCH_TYPES, PaylistService, not_on_a_paylist
        from tasaf_payment.window import household_of_benefit
        cache.clear()
        auditor, admin = _user('tz_auditor'), _user('Admin')
        if not auditor or not admin:
            self.skipTest('needs tz_auditor and Admin')
        service = PaylistService(admin)
        for payroll in Payroll.objects.filter(is_deleted=False, payment_cycle__isnull=False) \
                .order_by('-date_created')[:10]:
            unpaid = not_on_a_paylist(BenefitConsumption.objects.filter(
                id__in=PayrollBenefitConsumption.objects.filter(payroll=payroll, is_deleted=False)
                .values('benefit_id'), is_deleted=False,
                status=BenefitConsumptionStatus.ACCEPTED)).annotate(_hh=household_of_benefit()).exclude(_hh=None)
            group_id = unpaid.values_list('_hh', flat=True).first()
            before = service.preview_generation(payroll.id, ALL_BATCH_TYPES) if group_id else {}
            if before.get('success'):
                break
        else:
            self.skipTest('no payroll with unpaid payees to review')
        self.assertNotIn('PRE_AUDIT_FINDING', before['excluded'])
        send(auditor, payroll.payment_cycle_id, [{'kind': 'DATA_ERROR', 'key': str(group_id),
                                                  'households': [{'group_id': str(group_id)}]}])
        after = service.preview_generation(payroll.id, ALL_BATCH_TYPES)
        self.assertGreaterEqual(after['excluded'].get('PRE_AUDIT_FINDING', 0), 1)
        self.assertLessEqual(after['included'], before['included'])
