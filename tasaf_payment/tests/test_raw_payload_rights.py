from unittest import mock

from django.test import SimpleTestCase

from tasaf_payment.apps import TasafPaymentConfig
from tasaf_payment.schema import Query

PAYLIST = TasafPaymentConfig.gql_paylist_search_perms[0]
VERIFY = TasafPaymentConfig.gql_run_verification_perms[0]
SETTINGS = TasafPaymentConfig.gql_muse_settings_search_perms[0]


def info_for(*held):
    info = mock.Mock()
    info.context.user.has_perms.side_effect = lambda perms: all(p in held for p in perms)
    return info


class RawPayloadRightsTest(SimpleTestCase):
    """Raw MUSE messages and replies are for integration staff (270901) only."""

    def paylist_preview(self, *held):
        with mock.patch('tasaf_payment.schema.Paylist.objects') as paylists:
            paylists.filter.return_value.first.return_value = None
            return Query.resolve_paylist_muse_preview(None, info_for(*held), paylist_uuid='x')

    def test_paylist_message_refused_with_paylist_search_alone(self):
        with self.assertRaises(PermissionError):
            self.paylist_preview(PAYLIST)

    def test_paylist_message_allowed_with_the_settings_right(self):
        with self.assertRaisesMessage(ValueError, 'paylist_not_found'):
            self.paylist_preview(SETTINGS)

    def test_verification_payload_refused_with_verify_alone(self):
        with self.assertRaises(PermissionError):
            Query.resolve_verification_batch_preview(None, info_for(VERIFY))

    def test_verification_payload_allowed_with_both_rights(self):
        with self.assertRaisesMessage(ValueError, 'requires_filter'):
            Query.resolve_verification_batch_preview(None, info_for(VERIFY, SETTINGS))

    def muse_log_body(self, *held):
        row = mock.Mock(response_body='{"raw": 1}', amount=None)
        paylist = mock.Mock(uuid='u', muse_msg_id=None)
        with mock.patch('tasaf_payment.schema.visible_paylist', return_value=paylist), \
                mock.patch('muse_payment_adaptor.models.MuseTransactionLog.objects') as logs:
            logs.filter.return_value.order_by.return_value = [row]
            return Query.resolve_paylist_muse_log(None, info_for(*held), paylist_uuid='u')[0].response_body

    def test_muse_reply_body_hidden_without_the_settings_right(self):
        self.assertEqual(self.muse_log_body(PAYLIST), '')

    def test_muse_reply_body_shown_with_the_settings_right(self):
        self.assertEqual(self.muse_log_body(PAYLIST, SETTINGS), '{"raw": 1}')
