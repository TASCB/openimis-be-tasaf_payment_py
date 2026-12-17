from unittest import mock

from django.test import TestCase

from tasaf_payment.apps import TasafPaymentConfig
from tasaf_payment.models import Paylist, PaylistItem, PaylistItemStatus, PaylistStatus
from tasaf_payment.muse import message as muse_message
from tasaf_payment.tests import test_muse_rejection_db as rejection_tests
from tasaf_payment.unapplied import assign_end_to_end_ids, stamp_suffixed_ids


def suffix(value):
    return mock.patch.object(TasafPaymentConfig, 'muse_end_to_end_suffix', value)


class EndToEndSuffixDbTest(TestCase):
    setUp = rejection_tests.MuseRejectionDbTest.setUp
    receive = rejection_tests.MuseRejectionDbTest.receive

    def test_a_duplicate_gets_a_new_id_and_stays_on_the_paylist(self):
        old = muse_message.end_to_end_id(self.bad)
        with suffix('U1'):
            self.receive(f'A record with end to end id of {old} already exist in MUSE')
        item = PaylistItem.objects.get(id=self.bad.id)
        record = Paylist.objects.get(id=self.paylist.id).json_ext['muse_rejections'][0]
        self.assertEqual(item.status, PaylistItemStatus.PENDING)
        self.assertNotEqual(item.end_to_end_id, old)
        self.assertTrue(item.end_to_end_id.endswith('U1') and len(item.end_to_end_id) <= 16)
        self.assertEqual((record['withdrawn'], record['kept']), (0, 1))
        self.assertEqual(record['payees'][0]['new_end_to_end_id'], item.end_to_end_id)

    def test_without_a_suffix_a_duplicate_is_still_withdrawn(self):
        old = muse_message.end_to_end_id(self.bad)
        with suffix(''):
            self.receive(f'A record with end to end id of {old} already exist in MUSE')
        self.assertEqual(PaylistItem.objects.get(id=self.bad.id).status, PaylistItemStatus.WITHDRAWN)

    def test_a_rejected_paylist_is_stamped_with_suffixed_ids_once(self):
        PaylistItem.objects.filter(paylist_id=self.paylist.id).update(end_to_end_id=None)
        Paylist.objects.filter(id=self.paylist.id).update(status=PaylistStatus.REJECTED)
        with suffix(''):
            self.assertEqual(stamp_suffixed_ids(self.paylist), 0)
        with suffix('U1'):
            stamped = stamp_suffixed_ids(self.paylist)
            self.assertGreater(stamped, 0)
            self.assertEqual(stamp_suffixed_ids(self.paylist), 0)
        ids = list(PaylistItem.objects.filter(paylist_id=self.paylist.id, is_deleted=False)
                   .exclude(status=PaylistItemStatus.WITHDRAWN).values_list('end_to_end_id', flat=True))
        self.assertTrue(all(i and i.endswith('U1') and len(i) <= 16 for i in ids))
        self.assertEqual(len(ids), len(set(ids)))

    def test_new_payees_get_the_suffix_at_generation(self):
        items = list(PaylistItem.objects.filter(paylist_id=self.paylist.id).select_related('benefit_consumption')[:3])
        for item in items:
            item.end_to_end_id = None
        with suffix('U1'), mock.patch('tasaf_payment.unapplied._sent_counts', return_value={}):
            assign_end_to_end_ids(items)
        for item in items:
            self.assertEqual(item.end_to_end_id[:-2], item.benefit_consumption.code[:14])
            self.assertTrue(item.end_to_end_id.endswith('U1'))

    def test_a_benefit_code_longer_than_muse_allows_is_shortened_not_refused(self):
        class Item:
            benefit_consumption_id, end_to_end_id = 'b-1', None
        item = Item()
        item.benefit_consumption = Item()
        item.benefit_consumption.id, item.benefit_consumption.code = 'b-1', 'W1216101500001XYZ'
        with suffix(''), mock.patch('tasaf_payment.unapplied._sent_counts', return_value={}):
            assign_end_to_end_ids([item])
        self.assertEqual(len(item.end_to_end_id), 16)
        self.assertTrue(item.end_to_end_id.startswith('W1'))
