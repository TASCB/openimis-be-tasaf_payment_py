import json
from types import SimpleNamespace
from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase, TestCase

from tasaf_payment.masking import contains_mask, json_for, mask, mask_json
from tasaf_payment.models import PaymentAccount

NOBODY = 'core.apps.CoreConfig.gql_query_enable_viewing_masked_data_perms'


class MaskTest(SimpleTestCase):
    def test_keeps_the_last_three_digits(self):
        self.assertEqual(mask('255712345678'), '*********678')
        self.assertEqual(mask('12345'), '*****')
        self.assertEqual(mask(mask('255712345678')), '*********678')
        self.assertTrue(contains_mask(mask('0011223344')))

    def test_json_masks_number_keys_at_any_depth(self):
        data = {'hhid': 'P3-1', 'account': {'account_number': '0011223344', 'fsp_name': 'NMB'},
                'rows': [{'payeeAccountNumber': '255700000001', 'amount': 14000}]}
        masked = mask_json(data)
        self.assertEqual(masked['hhid'], 'P3-1')
        self.assertEqual(masked['account']['account_number'], '*******344')
        self.assertEqual(masked['account']['fsp_name'], 'NMB')
        self.assertEqual(masked['rows'][0], {'payeeAccountNumber': '*********001', 'amount': 14000})

    def test_before_and_after_under_a_number_key_are_masked(self):
        changed = {'fsp_name': {'before': 'Ezy Pesa', 'after': 'Airtel Money'},
                   'account_number': {'before': '2557730651743', 'after': '255785852015'}}
        masked = mask_json(changed)
        self.assertEqual(masked['account_number'], {'before': '**********743', 'after': '*********015'})
        self.assertEqual(masked['fsp_name'], changed['fsp_name'])

    def test_an_account_record_keeps_its_other_details(self):
        account = {'account_number': '0011223344', 'fsp_name': 'NMB', 'verification': 'Verified'}
        self.assertEqual(mask_json({'account': account})['account'], {**account, 'account_number': '*******344'})

    def test_gepg_account_numbers_are_masked(self):
        self.assertEqual(mask_json({'rows': [{'acc_num': '0150000000001'}]}), {'rows': [{'acc_num': '**********001'}]})

    def test_json_text_stays_text(self):
        user = SimpleNamespace(is_authenticated=True, has_perms=lambda perms: False)
        out = json_for(user, json.dumps({'identifier': '255700000001'}))
        self.assertIsInstance(out, str)
        self.assertEqual(json.loads(out), {'identifier': '*********001'})


class MaskedQueryDbTest(TestCase):
    QUERY = '{ paymentAccount(%s) { totalCount edges { node { accountNumber } } } }'

    def setUp(self):
        from core.models import User
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = User.objects.filter(username='tz_auditor').select_related('i_user').first()
        district = 'group_beneficiary__group__location__parent__parent_id'
        self.account = (PaymentAccount.objects.filter(is_deleted=False, date_valid_to__isnull=True,
                                                      account_number__regex=r'^[0-9]{10,}$',
                                                      paylist_items__is_deleted=False,
                                                      **{f'{district}__isnull': False})
                        .order_by('date_created').first())
        if not self.user or not self.account:
            self.skipTest('needs tz_auditor and a payment account in a district')
        allowed = mock.patch('location.models.LocationManager.get_allowed_ids',
                             return_value=[self.account.group_beneficiary.group.location.parent.parent_id])
        allowed.start()
        self.addCleanup(allowed.stop)

    def request(self):
        from django.test import RequestFactory
        request = RequestFactory().post('/api/graphql')
        request.user, request.session = self.user, {}
        return request

    def run_query(self, args):
        from openIMIS.schema import schema
        result = schema.execute(self.QUERY % args, context_value=self.request())
        self.assertIsNone(result.errors, result.errors)
        return result.data['paymentAccount']

    def numbers(self, args):
        return [e['node']['accountNumber'] for e in self.run_query(args)['edges']]

    def test_holder_of_the_right_sees_the_full_number(self):
        self.assertEqual(self.numbers(f'uuid: "{self.account.uuid}"'), [self.account.account_number])

    def test_others_see_the_last_digits_only(self):
        with mock.patch(NOBODY, ['999999']):
            self.assertEqual(self.numbers(f'uuid: "{self.account.uuid}"'), [mask(self.account.account_number)])

    def test_others_cannot_find_a_number_by_its_parts(self):
        number = self.account.account_number
        with mock.patch(NOBODY, ['999999']):
            self.assertEqual(self.run_query(f'accountNumber_Icontains: "{number[2:-2]}"')['totalCount'], 0)
            self.assertGreaterEqual(self.run_query(f'accountNumber_Icontains: "{number}"')['totalCount'], 1)

    def make_gepg_item(self):
        from tasaf_payment.models import GepgVerificationItem, GepgVerificationRequest
        request = GepgVerificationRequest.objects.create(acc_verif_id='MASKTEST1', fsp_code='GEPGTEST')
        GepgVerificationItem.objects.create(request=request, item_id='1', acc_num='0150000000001',
                                            expected_name='Test Payee')

    def test_gepg_items_hide_the_number_and_find_it_only_in_full(self):
        self.make_gepg_item()
        query = '{ gepgVerificationItems(accVerifId: "MASKTEST1", search: "%s") }'
        from openIMIS.schema import schema
        with mock.patch(NOBODY, ['999999']):
            def run(search):
                result = schema.execute(query % search, context_value=self.request())
                self.assertIsNone(result.errors, result.errors)
                return json.loads(result.data['gepgVerificationItems'])
            self.assertEqual(run('0000000')['total'], 0)
            self.assertEqual([r['acc_num'] for r in run('0150000000001')['rows']], ['**********001'])
            self.assertEqual(run('Test Payee')['total'], 1)

    def test_gepg_items_export_is_masked(self):
        from core.models import ExportableQueryModel
        from tasaf_payment.gepg.history import export_items
        self.make_gepg_item()
        with mock.patch(NOBODY, ['999999']):
            name = export_items(self.user, 'MASKTEST1')
        content = ExportableQueryModel.objects.get(name=name).content.read().decode()
        self.assertIn('**********001', content)
        self.assertNotIn('0150000000001', content)

    def test_paylist_export_is_masked(self):
        from core.models import ExportableQueryModel
        from tasaf_payment.models import PaylistItem
        from tasaf_payment.reports import export_paylist_items
        items = PaylistItem.objects.filter(payment_account=self.account, is_deleted=False)
        if not items.exists():
            self.skipTest('the account has no paylist item')
        with mock.patch(NOBODY, ['999999']):
            name = export_paylist_items(self.user, items)
        content = ExportableQueryModel.objects.get(name=name).content.read().decode()
        self.assertNotIn(self.account.account_number, content)
        self.assertIn(mask(self.account.account_number), content)

    def test_task_data_is_masked(self):
        from tasks_management.gql_queries import TaskGQLType
        task = SimpleNamespace(data={'fields': {'account_number': '255766554422'},
                                     'previous': {'account_number': '255799508850'}})
        info = SimpleNamespace(context=SimpleNamespace(user=self.user))
        with mock.patch(NOBODY, ['999999']):
            data = TaskGQLType.resolve_data(task, info)
        self.assertEqual(json.loads(data) if isinstance(data, str) else data,
                         {'fields': {'account_number': '*********422'}, 'previous': {'account_number': '*********850'}})
