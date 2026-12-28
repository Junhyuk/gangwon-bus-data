from contextlib import closing
from http.client import RemoteDisconnected
from io import BytesIO
import ssl
import unittest
from unittest.mock import patch
from providers import Client, TAGO_ROUTES, TAGO_STOPS, TLSFailure, error_diagnostic

class TagoTransportTests(unittest.TestCase):
    def reply(self, status=200, body=b'{"ok": 1}'):
        response = BytesIO(body)
        response.status = status
        response.headers = {"Location": "https://example.invalid"}
        return response

    @patch("providers.HTTPSConnection")
    def test_tago_timeouts_distinguish_request_headers_and_body_without_details(self, connection):
        session = connection.return_value
        session.request.side_effect = [TimeoutError("private"), None, None]
        slow_body = self.reply()
        def read(size):
            raise TimeoutError("private")
        slow_body.read = read
        session.getresponse.side_effect = [TimeoutError("private"), slow_body]
        with closing(Client(sleep=lambda _: None)) as client:
            with self.assertRaises(OSError) as raised:
                client(TAGO_ROUTES, {"serviceKey": "private", "cityCode": "32020"}, {}, bulk_city="wonju")
            self.assertEqual(error_diagnostic(raised.exception), "Timeout")
            self.assertEqual(client.tago_diagnostic("wonju"),
                             "sends=3 retry99=0 cooldowns=0 recovered=0 last=TimeoutRequest/TimeoutHeaders/TimeoutBody")

    @patch("providers.HTTPSConnection")
    def test_tago_timeout_backoff_resets_on_next_page(self, connection):
        session = connection.return_value
        session.getresponse.side_effect = [TimeoutError(), TimeoutError(), self.reply(), self.reply()]
        with closing(Client(sleep=lambda _: None)) as client:
            for page in (1, 2):
                client(TAGO_ROUTES, {"cityCode": "32020", "pageNo": page}, {})
        self.assertEqual([c.kwargs["timeout"] for c in connection.call_args_list], [20, 40, 60, 20])
        self.assertEqual(session.request.call_count, 4)

    @patch("providers.HTTPSConnection")
    def test_each_long_cooldown_releases_connection_before_waiting(self, connection):
        session = connection.return_value
        session.getresponse.side_effect = [
            *(self.reply(body=b'{"response":{"header":{"resultCode":"99"}}}') for _ in range(5)),
            self.reply(body=b'{"response":{"header":{"resultCode":"00"}}}'),
        ]
        waits = []
        def sleep(delay):
            if delay >= 15:
                waits.append((delay, session.close.call_count))

        with closing(Client(clock=lambda: 0, sleep=sleep)) as client:
            try:
                result = client(TAGO_STOPS, {"routeId": "private", "cityCode": "32020"}, {}, bulk_city="wonju")
            except ValueError:
                self.fail("missing another cooldown after persistent TAGO 99")
            self.assertEqual(result["response"]["header"]["resultCode"], "00")
        self.assertEqual(waits, [(15, 1), (60, 2), (180, 3)])
        self.assertEqual(connection.call_count, 4)
        self.assertEqual(session.close.call_count, 4)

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
