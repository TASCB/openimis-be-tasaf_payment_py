from django.test import SimpleTestCase

from tasaf_payment.muse import inbound as mi


class MuseInboundPureTest(SimpleTestCase):
    def test_bank_reference_from_status_text(self):
        self.assertEqual(mi.bank_reference(
            'Settled through TIPS on 2026-02-27 with Banking Reference DBR9N68VM0T'), 'DBR9N68VM0T')
        self.assertIsNone(mi.bank_reference('Beneficiary name mismatch'))
        self.assertIsNone(mi.bank_reference(None))

    def test_ack_follows_muses_shape(self):
        ack = mi.ack_message('PAYMENT_STATUS', 'SP84E202745958')['message']
        self.assertEqual({k: ack['messageHeader'][k] for k in ('sender', 'receiver', 'messageType')},
                         {'sender': 'TASAFMIS', 'receiver': 'MUSE', 'messageType': 'ACK'})
        self.assertRegex(ack['messageHeader']['msgId'], r'^TA[0-9A-F]{14}$')
        self.assertEqual(ack['messageSummary'], {'orgMessageType': 'PAYMENT_STATUS', 'orgMsgId': 'SP84E202745958',
                                                 'status': 'RECEIVED', 'statusDesc': 'Received Successfully'})

    def test_both_spellings_of_sent_to_bank(self):
        for raw in ('SENT TO BANK', 'SENT_TO_BANK', 'sent to bank'):
            self.assertEqual(mi.BATCH_STATUSES[mi.batch_status_key(raw)], 'SENT_TO_BANK')

    def test_muses_bank_and_mno_wording(self):
        sent = {'Sent to Bank': 'SENT_TO_BANK', 'Sent to MNO': 'SENT_TO_BANK',
                'Accepted by Bank': 'ACCEPTED_BY_BANK', ' Processed  by Bank ': 'PROCESSED_BY_BANK',
                'REJECTED': 'REJECTED', 'Accepted': 'ACCEPTED', 'Received': 'RECEIVED'}
        for raw, status in sent.items():
            self.assertEqual(mi.BATCH_STATUSES.get(mi.batch_status_key(raw)), status, raw)

    def test_ignored_batch_status_says_why(self):
        self.assertEqual(mi._ignored_note('SENT_TO_BANK', 'ACCEPTED_BY_BANK'),
                         'Ignored: older than the current status (accepted by bank)')
        self.assertEqual(mi._ignored_note('ACCEPTED', 'CLOSED'), 'Ignored: paylist is already closed')
        self.assertEqual(mi._ignored_note('REJECTED', 'SENT_TO_BANK'),
                         'Rejection ignored: paylist is already sent to bank; check with MUSE')

    def test_rejected_ack_carries_the_reason(self):
        ack = mi.ack_message('RESPONSE', 'SP1', 'No paylist was sent with msgId', status='REJECTED')['message']
        self.assertEqual(ack['messageSummary'], {'orgMessageType': 'RESPONSE', 'orgMsgId': 'SP1',
                                                 'status': 'REJECTED',
                                                 'statusDesc': 'No paylist was sent with msgId'})


class MuseInboundReplyTest(SimpleTestCase):
    """handle() never answers with an HTTP code: GovESB drops non-2xx bodies."""

    def _message(self, **parts):
        return {'message': {'messageHeader': {'msgId': 'MU1', 'messageType': 'RESPONSE'}, **parts}}

    def test_not_a_muse_message_is_a_failure(self):
        self.assertEqual(mi.handle({'hello': 1}), (False, 'Not a MUSE message: no message.messageHeader'))

    def test_refusal_is_a_rejected_ack(self):
        ok, body = mi.handle(self._message(messageSummary={'status': 'LOST', 'orgMsgId': 'X'}))
        self.assertTrue(ok)
        self.assertEqual(body['message']['messageSummary'],
                         {'orgMessageType': 'RESPONSE', 'orgMsgId': 'MU1', 'status': 'REJECTED',
                          'statusDesc': "Unknown batch status: 'LOST'"})

    def test_batch_status_in_message_details_goes_to_the_batch(self):
        from unittest import mock
        details = {'statusDesc': 'Accepted Successfully in MUSE', 'orgMsgId': 'TM75BE9E7575C401',
                   'orgReferenceNo': 'TP261008-75BE9E75', 'endToEndId': None, 'status': 'Accepted'}
        with mock.patch.object(mi, '_batch', return_value=(None, mi.Reply(200, {'ok': 1}))) as batch, \
                mock.patch.object(mi, '_payment') as payment, mock.patch.object(mi, '_log'):
            self.assertEqual(mi.handle({'message': {
                'messageHeader': {'msgId': 'MU1', 'messageType': 'BULK_PAYMENT_STATUS'},
                'messageDetails': details}}), (True, {'ok': 1}))
        batch.assert_called_once_with('RESPONSE', mock.ANY, details)
        payment.assert_not_called()

    def test_feedback_reads_musess_verdict_from_summary_or_details(self):
        import json
        summary = {'message': {'messageHeader': {'sender': 'MUSE'},
                               'messageSummary': {'status': 'REJECTED', 'statusDesc': 'Payee Bank BIC does not exist!'}}}
        details = {'message': {'messageHeader': {'sender': 'MUSE'},
                               'messageDetails': {'status': 'Accepted', 'statusDesc': 'Accepted Successfully in MUSE',
                                                  'endToEndId': None}}}
        self.assertEqual(mi.muse_feedback(json.dumps(summary)), 'REJECTED — Payee Bank BIC does not exist!')
        self.assertEqual(mi.muse_feedback(json.dumps(details)), 'Accepted — Accepted Successfully in MUSE')
        self.assertEqual(mi.muse_feedback(json.dumps(details)[:-20]), 'Accepted — Accepted Successfully in MUSE')

    def test_feedback_ignores_our_own_ack_and_non_muse_bodies(self):
        import json
        ours = mi.ack_message('RESPONSE', 'MU1')
        self.assertIsNone(mi.muse_feedback(json.dumps(ours)))
        self.assertIsNone(mi.muse_feedback(json.dumps(ours)[:-10]))
        for body in ('{"demo": true}', '', None, 'HTTP 502 Bad Gateway'):
            self.assertIsNone(mi.muse_feedback(body))

    def test_message_without_summary_or_details_is_rejected(self):
        ok, body = mi.handle(self._message())
        self.assertTrue(ok)
        self.assertEqual(body['message']['messageSummary']['status'], 'REJECTED')


class MuseMessageViewTest(SimpleTestCase):
    """The endpoint GovESB calls: always HTTP 200 and a reply signed with our key."""

    def setUp(self):
        import base64
        import tempfile
        from pathlib import Path
        from ellipticcurve import PrivateKey
        self.ours, self.esb = PrivateKey(), PrivateKey()
        key_path = Path(tempfile.mkdtemp()) / 'client.pem'
        key_path.write_text(self.ours.toPem())
        self.settings_esb = {'ENABLED': True, 'CLIENT_PRIVATE_KEY': str(key_path),
                             'GOV_ESB_PUBLIC_KEY_B64': base64.b64encode(self.esb.publicKey().toDer()).decode()}

    def _post(self, esb_body, tamper=False):
        import json
        from django.test import RequestFactory, override_settings
        from ellipticcurve import Ecdsa
        from tasaf_payment.views import MuseMessageView
        data_text = json.dumps({'esbBody': esb_body})
        signature = Ecdsa.sign(data_text, self.esb).toBase64()
        if tamper:
            data_text = data_text.replace('MU1', 'MU2')
        raw = '{"data": ' + data_text + ', "signature": "' + signature + '"}'
        request = RequestFactory().post('/api/tasaf_payment/muse/message/', raw, content_type='application/json')
        with override_settings(ESB=self.settings_esb):
            return MuseMessageView.as_view()(request)

    def _verified_data(self, response):
        import json
        from ellipticcurve import Ecdsa
        from ellipticcurve import Signature as EcSignature
        from coremis_app_integration.esb_client.envelope import raw_json_member
        text = response.content.decode()
        self.assertTrue(Ecdsa.verify(raw_json_member(text, 'data'),
                                     EcSignature.fromBase64(json.loads(text)['signature']), self.ours.publicKey()))
        return json.loads(text)['data']

    def test_refusal_comes_back_signed_as_rejected_ack(self):
        response = self._post({'message': {'messageHeader': {'msgId': 'MU1', 'messageType': 'RESPONSE'},
                                           'messageSummary': {'status': 'LOST'}}})
        self.assertEqual(response.status_code, 200)
        data = self._verified_data(response)
        self.assertTrue(data['success'])
        self.assertEqual(data['esbBody']['message']['messageSummary']['status'], 'REJECTED')

    def test_bad_signature_is_http_200_success_false(self):
        response = self._post({'message': {'messageHeader': {'msgId': 'MU1'}}}, tamper=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._verified_data(response), {'success': False, 'message': 'Invalid GovESB signature'})


class FindItemOrgMsgIdTest(SimpleTestCase):
    """MUSE's spec sends orgMsgId as null, our msgId, or the payment's own reference."""

    def _run(self, matches_our_batch):
        from unittest import mock
        items, narrowed = mock.MagicMock(name='items'), mock.MagicMock(name='narrowed')
        narrowed.exists.return_value = matches_our_batch
        items.filter.side_effect = lambda **kw: narrowed if 'paylist__muse_msg_id' in kw else items
        narrowed.filter.side_effect = lambda **kw: narrowed
        with mock.patch('tasaf_payment.models.PaylistItem.objects') as objects:
            objects.filter.return_value.exclude.return_value.select_related.return_value = items
            mi._find_item('P84E20274', 'P84E20274')
        return items, narrowed

    def test_reference_that_is_not_our_msg_id_does_not_narrow(self):
        items, narrowed = self._run(False)
        self.assertTrue(items.order_by.called)
        self.assertFalse(narrowed.order_by.called)

    def test_our_msg_id_narrows(self):
        items, narrowed = self._run(True)
        self.assertTrue(narrowed.order_by.called)
        self.assertFalse(items.order_by.called)


class PaymentIdSpellingTest(SimpleTestCase):
    def _matched_id(self, details):
        from unittest import mock
        with mock.patch.object(mi, '_find_item', return_value=None) as find:
            mi._payment('PAYMENT_STATUS', {'msgId': 'M1'}, {'status': 'SETTLED', **details})
        return find.call_args[0][0]

    def test_muse_spelling(self):
        self.assertEqual(self._matched_id({'endtoEndId': 'PCT2607001'}), 'PCT2607001')

    def test_older_spelling_still_matched(self):
        self.assertEqual(self._matched_id({'endToEndId': 'PCT2607002'}), 'PCT2607002')
