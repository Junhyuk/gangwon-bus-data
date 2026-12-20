from contextlib import closing
from http.client import RemoteDisconnected
from io import BytesIO
import ssl
import unittest
from unittest.mock import patch
from providers import Client, TAGO_STOPS, TLSFailure, error_diagnostic

class TagoTransportTests(unittest.TestCase):
    def reply(self, status=200):
        response = BytesIO(b'{"ok": 1}')
        response.status = status
        response.headers = {"Location": "https://example.invalid"}
        return response

    @patch("providers.HTTPSConnection")
    def test_reuse_only_verified_tago_host_and_close(self, connection):
        session = connection.return_value
        session.getresponse.side_effect = [self.reply(), self.reply()]
        with closing(Client(sleep=lambda _: None)) as client:
            for i in [1, 2]:
                result = client(TAGO_STOPS, {"serviceKey":"test+/=", "pageNo":i}, {})
                self.assertEqual(result, {"ok": 1})
        connection.assert_called_once_with("apis.data.go.kr", timeout=20)
        self.assertEqual(session.request.call_count, 2)
        self.assertIn("serviceKey=test%2B%2F%3D",session.request.call_args.args[1])
        self.assertTrue(session.request.call_args.args[1].startswith("/1613000/"))
        session.close.assert_called_once()

    @patch("providers.HTTPSConnection")
    def test_expired_connection_retried_but_no_redirect_or_certificate_retry(self, connection):
        session = connection.return_value
        session.getresponse.side_effect = [RemoteDisconnected(), self.reply(), self.reply(302),
                                           ssl.SSLCertVerificationError()]
        with closing(Client(sleep=lambda _: None)) as client:
            self.assertEqual(client(TAGO_STOPS, {}, {}), {"ok": 1})
            self.assertEqual(connection.call_count, 2)
            with self.assertRaises(OSError) as redirect:
                client(TAGO_STOPS, {}, {})
            self.assertEqual(error_diagnostic(redirect.exception), "HTTPError")
            with self.assertRaises(TLSFailure):
                client(TAGO_STOPS, {}, {})
            self.assertEqual(session.request.call_count, 4)
            self.assertEqual(connection.call_count, 3)
