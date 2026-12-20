import json
import socket
import ssl
import unittest
from io import BytesIO
from urllib.parse import urlsplit, parse_qs
from urllib.error import HTTPError, URLError

import providers
from catalog import diff, logical_records


def page(items, total=1, n=1, size=300):
    return {"response": {"header": {"resultCode": "00"},
                         "body": {"items": {"item": items}, "totalCount": total,
                                  "pageNo": n, "numOfRows": size}}}


def responses(*objects):
    items = iter(objects)
    return lambda *args: next(items)


def scripted_client(*payloads):
    requests = []
    now = [0]
    def advance(delay):
        now[0] += delay
    def send(req, timeout):
        params = parse_qs(urlsplit(req.full_url).query)
        requests.append((params["pageNo"][0], now[0]))
        payload = payloads[len(requests) - 1]
        if isinstance(payload, Exception):
            raise payload
        body = BytesIO(json.dumps(payload).encode())
        body.status = 200
        return body
    return providers.Client(send, lambda: now[0], advance), requests


class ProviderTests(unittest.TestCase):
    def test_bis_error_document_never_changes_host(self):
        for city in providers.BIS:
            with self.subTest(city=city):
                calls = []
                def send(req, timeout):
                    calls.append(req.host)
                    body = BytesIO(b"<html>Service unavailable</html>")
                    body.status = 200
                    return body
                with self.assertRaises(ValueError):
                    providers.collect(city, providers.Client(send, lambda: 0, lambda _: None))
                self.assertEqual(calls, [urlsplit(providers.BIS[city]).hostname])


    def test_bis_roster_permutations_keep_hash_but_not_actual_edits(self):
        roster = [{"routeId": rid, "routeNm": number} for rid, number in
                  [("z", "2"), ("b", "10"), ("c", "2-10"), ("a", "2"),
                   ("x", "마을10"), ("y", "마을2"), ("d", "2-3")]]
        stops = [{"stationNm": "B", "stationOrder": 2}, {"stationNm": "A", "stationOrder": 1}]
        for city in ("gangneung", "samcheok", "sokcho"):
            with self.subTest(city=city):
                def collect(rows, order=stops):
                    def fetch(url, query, headers):
                        if "routeId" not in query:
                            return {"list": rows}
                        return {"stationList": order if query["routeId"] == "z" else []}
                    return providers.collect(city, fetch)
                original = collect(roster)
                shuffled = collect(roster[::-1])
                digest = logical_records(city, original)[0]
                self.assertEqual(logical_records(city, shuffled)[0], digest)
                self.assertEqual([r.id for r in original.routes], ["a", "z", "d", "c", "b", "y", "x"])
                self.assertFalse(diff(original, shuffled)["order_changed"])
                renamed = collect([dict(roster[0], startName="New"), *roster[1:]])
                self.assertNotEqual(logical_records(city, renamed)[0], digest)
                self.assertEqual(diff(original, renamed)["route_edits"], ["z"])
                reordered = collect(roster, stops[::-1])
                self.assertNotEqual(logical_records(city, reordered)[0], digest)
                self.assertEqual(diff(original, reordered)["stop_edits"], ["z"])

    def test_tago_preserves_provider_roster_order(self):
        roster = page([{"routeid": "z", "routeno": "10"}, {"routeid": "a", "routeno": "2"}], 2)
        data = providers.collect("wonju", responses(roster, page([], 0), page([], 0)), "fake")
        self.assertEqual([r.id for r in data.routes], ["z", "a"])

    def test_transport_reports_final_cause_without_urls_and_preserves_limits(self):
        for event, expected, count in [
            (403, "HTTP403", 1), (404, "HTTP4xx", 1), (503, "HTTP5xx", 3), (429, "HTTP429", 1),
            (TimeoutError, "Timeout", 3), (socket.gaierror, "DNS", 3), (ConnectionError, "Network", 3),
            (ssl.SSLCertVerificationError, "TLSVerification", 1), (ssl.SSLError, "TLSFailure", 1),
        ]:
            with self.subTest(event=event):
                calls = []
                def send(req, timeout):
                    calls.append(1)
                    if isinstance(event, int):
                        raise HTTPError(req.full_url, event, "private", {"Retry-After": "7200"}, BytesIO())
                    if len(calls) == 1 and count > 1:
                        raise URLError(ConnectionError("private"))
                    raise URLError(event(req.full_url))
                client = providers.Client(send, lambda: 0, lambda _: None)
                with self.assertRaises(OSError) as failure:
                    providers.collect("samcheok", client)
                self.assertEqual(len(calls), count)
                self.assertEqual(providers.error_diagnostic(failure.exception), expected + " (list 0/0)")

    def test_tago_diagnostic_counts_only_finished_routes_and_redacts_provider_messages(self):
        roster = page([{"routeid": "secret-A", "routeno": 1}, {"routeid": "secret-B", "routeno": 2}], 2)
        for code, token, count in [("04", "TAGO04", 3), ("99", "TAGO99", 6),
                                   ("22", "TAGOQuota", 1), ("31", "TAGOAccess", 1),
                                   ("secret", "TAGORejected", 1), (None, "TAGOPortal", 1)]:
            with self.subTest(code=code):
                failure = ({"response": {"header": {"resultCode": code, "resultMsg": "private"}}}
                           if code else {"OpenAPI_ServiceResponse": {"cmmMsgHeader": {"returnReasonCode": "secret"}}})
                client, requests = scripted_client(roster, page([], 0), *([failure] * count))
                with self.assertRaises((OSError, ValueError)) as raised:
                    providers.collect("wonju", client, "fake")
                self.assertEqual(len(requests), count + 2)
                suffix = " [RecoveryFailed]" if code == "99" else ""
                self.assertEqual(providers.error_diagnostic(raised.exception), token + " (stops 1/2)" + suffix)

    def test_non_json_html_and_portal_are_diagnosed_without_body(self):
        for body, expected in [(b"<html>private</html>", "NonJSON"),
                               (b"<OpenAPI_ServiceResponse>private</OpenAPI_ServiceResponse>", "TAGOPortal")]:
            def send(req, timeout):
                result = BytesIO(body)
                result.status = 200
                return result
            with self.assertRaises(ValueError) as raised:
                providers.tago_rows("taebaek", providers.Client(send), "private")
            self.assertEqual(providers.error_diagnostic(raised.exception), expected)

    def test_invalid_data_progress_does_not_expose_arbitrary_exception_text(self):
        self.assertIsNone(providers.error_diagnostic(ValueError("secret")))
        roster = {"list": [{"routeId": "private", "routeNm": "X"}]}
        with self.assertRaises(ValueError) as raised:
            providers.collect("samcheok", responses(roster, {}))
        self.assertEqual(providers.error_diagnostic(raised.exception), "InvalidPayload (stops 0/1)")

    def test_diagnostic_rejects_unsafe_progress(self):
        with self.assertRaises(ValueError) as raised:
            providers.collect("samcheok", responses({}))
        failure = raised.exception
        for progress in [(0, 10001), (1, 0), (-1, 0), ("private", 2), (True, 1), (0,), [0, 1]]:
            failure._provider_progress = progress
            self.assertEqual(providers.error_diagnostic(failure), "InvalidPayload")
        failure._provider_progress = (9999, 10000)
        self.assertEqual(providers.error_diagnostic(failure), "InvalidPayload (stops 9999/10000)")

    def test_transport_diagnostic_rejects_untrusted_reason_attributes(self):
        failure = ValueError("private")
        failure._provider_reason = failure
        failure.name = "private"
        client, _ = scripted_client(failure)
        with self.assertRaises(ValueError):
            providers.collect("wonju", client, "private")
        self.assertEqual(client.tago_diagnostic("wonju"),
                         "sends=1 retry99=0 cooldowns=0 recovered=0 last=InvalidPayload")

    def test_non_tago_request_still_allows_no_query(self):
        def send(request, timeout):
            self.assertEqual(request.full_url, "https://example.test/")
            result = BytesIO(b'{"list": []}')
            result.status = 200
            return result
        self.assertEqual(providers.Client(send)("https://example.test/", None, {}), {"list": []})

    def test_bulk_tago_99_delays_only_failed_page_once(self):
        unknown = {"response": {"header": {"resultCode": "99"}}}
        roster = page({"routeid": "R", "routeno": "1"})
        for city in ("wonju", "taebaek", "chuncheon"):
            with self.subTest(city=city):
                client, requests = scripted_client(roster, page([{"nodenm": "A"}] * 300, 301),
                                                   unknown, unknown, unknown, page({"nodenm": "B"}, 301, 2))
                try:
                    data = providers.collect(city, client, "fake")
                except providers.TagoStopError99:
                    self.fail("missing delayed recovery")
                self.assertEqual(len(data.stops["R"]), 301)
                self.assertEqual(requests, [("1", 0), ("1", .5), ("2", 1), ("2", 2), ("2", 4), ("2", 19)])
                self.assertEqual(client.tago_diagnostic(city),
                                 "sends=6 retry99=3 cooldowns=1 recovered=1 last=TAGO99/TAGO99/TAGO99/OK")

    def test_bulk_tago_mixed_failures_then_99_recover_same_roster_and_stop_pages(self):
        unknown = {"response": {"header": {"resultCode": 99, "resultMsg": "private"}}}
        busy = {"response": {"header": {"resultCode": "04"}}}
        roster = page({"routeid": "private", "routeno": "1"})
        for city in providers.TAGO:
            with self.subTest(city=city):
                client, requests = scripted_client(TimeoutError("private"), busy, unknown, unknown, unknown,
                                                   roster, busy, unknown, unknown, page({"nodenm": "stop"}))
                try:
                    data = providers.collect(city, client, "private")
                except ValueError:
                    self.fail("mixed transient errors must not disable bulk 99 recovery")
                self.assertEqual(len(data.stops["private"]), 1)
                self.assertEqual([t for _, t in requests], [0, 1, 3, 18, 78, 258, 258.5, 259.5, 260.5, 275.5])
                self.assertEqual(client.tago_diagnostic(city),
                                 "sends=10 retry99=5 cooldowns=4 recovered=2 last=TAGO04/TAGO99/TAGO99/OK")

    def test_last_retry_sequence_survives_single_success_and_is_isolated_by_city(self):
        roster = page({"routeid": "private", "routeno": "1"})
        busy = {"response": {"header": {"resultCode": "04"}}}
        client, _ = scripted_client(busy, roster, page([], 0), roster, page([], 0))
        for city in ("wonju", "taebaek"):
            providers.collect(city, client, "private")
        self.assertEqual(client.tago_diagnostic("wonju"), "sends=3 retry99=0 cooldowns=0 recovered=0 last=TAGO04/OK")
        self.assertEqual(client.tago_diagnostic("taebaek"), "sends=2 retry99=0 cooldowns=0 recovered=0 last=-")
        self.assertEqual(client.tago_diagnostic("chuncheon"), "sends=0 retry99=0 cooldowns=0 recovered=0 last=-")

    def test_bulk_tago_delayed_recovery_counts_toward_both_caps(self):
        unknown = {"response": {"header": {"resultCode": "99"}}}
        ok = page([], 0)
        # At 40 prior successes, the city can afford a 13th retry, but
        # the first two failing pages exhausted the six long retries.
        for prior, limit, done, sends, cooldowns in [(40, "RecoveryLimit", 42, 56, 6),
                                                    (0, "CityBudget", 1, 11, 4)]:
            roster = page([{"routeid": str(i)} for i in range(prior + 3)], prior + 3)
            client, requests = scripted_client(roster, *([ok] * prior), *([unknown] * 5 + [ok]) * 3)
            with self.assertRaises(providers.TagoStopError99) as raised:
                providers.collect("wonju", client, "fake")
            self.assertEqual(len(requests), sends)
            self.assertIn(f"cooldowns={cooldowns} ", client.tago_diagnostic("wonju"))
            self.assertEqual(providers.error_diagnostic(raised.exception),
                             f"TAGO99 (stops {done}/{prior + 3}) [{limit}]")

    def test_bulk_tago_recovery_has_no_further_transport_or_provider_retries(self):
        unknown = {"response": {"header": {"resultCode": "99"}}}
        roster = page({"routeid": "R"})
        client, requests = scripted_client(roster, unknown, unknown, unknown,
                                           {"response": {"header": {"resultCode": "04"}}})
        with self.assertRaises((ValueError, OSError)) as raised:
            providers.collect("wonju", client, "fake")
        self.assertEqual(len(requests), 5)
        self.assertIn("cooldowns=1 recovered=0 ", client.tago_diagnostic("wonju"))
        self.assertEqual(providers.error_diagnostic(raised.exception), "TAGO04 (stops 0/1)")

    def test_no_extended_recovery_for_nonbulk_or_denied_responses(self):
        unknown = {"response": {"header": {"resultCode": "99"}}}
        roster = page({"routeid": "R"})
        for route in (None, "R"):
            client, requests = scripted_client(unknown, unknown, unknown)
            with self.assertRaises(ValueError) as failure:
                providers.tago_rows("wonju", client, "fake", route)
            self.assertEqual(len(requests), 3)
            self.assertEqual(providers.error_diagnostic(failure.exception), "TAGO99 [PageLimit]")
        for code in ("22", "23", "30", "099", 99.0):
            with self.subTest(code=code):
                other = {"response": {"header": {"resultCode": code}}}
                client, requests = scripted_client(roster, unknown, unknown, other, page([], 0))
                with self.assertRaises(ValueError):
                    providers.collect("wonju", client, "fake")
                self.assertEqual(len(requests), 4)

    def test_http429_blocks_extended_recovery_even_if_followed_by_99(self):
        unknown = {"response": {"header": {"resultCode": "99"}}}
        limited = HTTPError("", 429, "private", {"Retry-After": "30"}, BytesIO())
        client, requests = scripted_client(limited, unknown, unknown, page({"routeid": "R"}))
        with self.assertRaises(ValueError) as raised:
            providers.collect("wonju", client, "private")
        self.assertEqual(requests, [("1", 0), ("1", 30), ("1", 31)])
        self.assertEqual(providers.error_diagnostic(raised.exception), "TAGO99 (list 0/0) [PageLimit]")
        self.assertEqual(client.tago_diagnostic("wonju"),
                         "sends=3 retry99=1 cooldowns=0 recovered=0 last=HTTP429/TAGO99/TAGO99")

    def test_99_recovery_stops_immediately_on_denial_or_untrusted_result(self):
        unknown = {"response": {"header": {"resultCode": "99"}}}
        for event, expected in [
            (dict(unknown, OpenAPI_ServiceResponse={}), "TAGOPortal"),
            ({"response": {"header": {"resultCode": "23"}}}, "TAGOQuota"),
            ({"response": {"header": {"resultCode": 30}}}, "TAGOAccess"),
            (HTTPError("", 403, "private", {}, BytesIO()), "HTTP403"),
            (HTTPError("", 429, "private", {"Retry-After": "15"}, BytesIO()), "HTTP429"),
            (ssl.SSLCertVerificationError("private"), "TLSVerification"),
            (TimeoutError("private"), "TimeoutRequest"),
        ]:
            with self.subTest(expected=expected):
                client, requests = scripted_client(unknown, unknown, unknown, event, page({"routeid": "R"}))
                with self.assertRaises((OSError, ValueError)):
                    providers.collect("wonju", client, "private")
                self.assertEqual(len(requests), 4)
                self.assertEqual(client.tago_diagnostic("wonju"),
                                 "sends=4 retry99=3 cooldowns=1 recovered=0 last=TAGO99/TAGO99/TAGO99/" + expected)

    def test_tago_99_retries_only_failed_stop_page_for_each_city(self):
        unknown = {"response": {"header": {"resultCode": "99"}}}
        for city in ("wonju", "taebaek", "chuncheon"):
            with self.subTest(city=city):
                client, requests = scripted_client(page([{}] * 300, 301), unknown, unknown,
                                                   page({"nodenm": "last"}, 301, 2))
                try:
                    items = providers.tago_rows(city, client, "fake", "route")
                except ValueError:
                    self.fail("transient 99 should retry the failed page")
                self.assertEqual(len(items), 301)
                self.assertEqual(items[-1], {"nodenm": "last"})
                self.assertEqual(requests, [("1", 0), ("2", .5), ("2", 1.5), ("2", 3.5)])

    def test_tago_99_bounded_across_routes_and_isolated_by_city(self):
        unknown = {"response": {"header": {"resultCode": "99"}}}
        success = page([], 0)
        client, requests = scripted_client(*([unknown] * 3 * 4), unknown, unknown, success)
        for i in range(5):
            with self.assertRaises(ValueError):
                providers.tago_rows("taebaek", client, "fake", str(i))
        self.assertEqual(len(requests), 13)
        self.assertEqual(providers.tago_rows("wonju", client, "fake", "0"), [])
        self.assertEqual(len(requests), 15)

    def test_tago_99_budget_shared_between_pages_of_same_route(self):
        unknown = {"response": {"header": {"resultCode": "99"}}}
        client, requests = scripted_client(unknown, unknown, page([{}] * 300, 301), unknown)
        with self.assertRaises(ValueError) as raised:
            providers.tago_rows("chuncheon", client, "fake", "R")
        self.assertEqual(requests, [("1", 0), ("1", 1), ("1", 3), ("2", 3.5)])
        self.assertEqual(providers.error_diagnostic(raised.exception), "TAGO99 [RouteLimit]")

    def test_tago_99_credits_unique_valid_stop_pages_only_and_caps_at_32(self):
        unknown = {"response": {"header": {"resultCode": "99"}}}
        empty = page([], 0)
        invalid = page([], 1)
        for successes, budget in [(7, 8), (8, 9), (90, 19), (200, 32)]:
            with self.subTest(successes=successes):
                client, requests = scripted_client(*([empty] * successes), empty, page({"routeid": "R"}),
                                                   invalid, *([unknown, invalid] * (budget + 1)))
                def fetch(rid=None):
                    return providers.tago_rows("chuncheon", client, "fake", rid)
                for i in range(successes):
                    fetch(str(i))
                fetch("0")  # duplicate
                fetch()  # roster
                with self.assertRaises(ValueError):
                    fetch("invalid")
                for i in range(budget):
                    with self.assertRaises(ValueError) as failure:
                        fetch(f"retry-{i}")
                    self.assertNotIsInstance(failure.exception, providers.TagoStopError99)
                with self.assertRaises(providers.TagoStopError99) as raised:
                    fetch("exhausted")
                self.assertEqual(providers.error_diagnostic(raised.exception), "TAGO99 [CityBudget]")
                self.assertEqual(len(requests), successes + 3 + budget * 2 + 1)

    def test_tago_roster_recovers_99_for_each_city(self):
        unknown = {"response": {"header": {"resultCode": "99"}}}
        roster = page({"routeid": "R", "routeno": "1"})
        for city in ("wonju", "taebaek", "chuncheon"):
            with self.subTest(city=city):
                client, requests = scripted_client(unknown, unknown, roster, page([], 0))
                try:
                    data = providers.collect(city, client, "fake")
                except ValueError:
                    self.fail("expected roster recovery")
                self.assertEqual(data.stops, {"R": []})
                self.assertEqual(requests, [("1", 0), ("1", 1), ("1", 3), ("1", 3.5)])

    def test_tago_roster_limit_preserves_stage_and_rejects_partial_pages(self):
        unknown = {"response": {"header": {"resultCode": "99"}}}
        first = page([{"routeid": str(i)} for i in range(300)], total=301)
        for payloads, pages, reason in [
            ([unknown] * 6, ["1"] * 6, "RecoveryFailed"),
            ([unknown, unknown, first, unknown], ["1", "1", "1", "2"], "RosterLimit"),
            ([{"response": {"header": {"resultCode": "04"}}}] + [unknown] * 5, ["1"] * 6, "RecoveryFailed"),
        ]:
            client, requests = scripted_client(*payloads)
            with self.assertRaises(ValueError) as raised:
                providers.collect("wonju", client, "fake")
            self.assertEqual(providers.error_diagnostic(raised.exception), f"TAGO99 (list 0/0) [{reason}]")
            self.assertEqual([n for n, _ in requests], pages)

    def test_tago_roster_and_stops_share_eight_retries(self):
        unknown = {"response": {"header": {"resultCode": "99"}}}
        roster = page([{"routeid": str(i)} for i in range(4)], total=4)
        client, requests = scripted_client(unknown, unknown, roster, *([unknown, unknown, page([], 0)] * 4))
        with self.assertRaises(ValueError) as raised:
            providers.collect("wonju", client, "fake")
        self.assertEqual(providers.error_diagnostic(raised.exception), "TAGO99 (stops 3/4) [CityBudget]")
        self.assertEqual(len(requests), 13)

    def test_tago_no_retry_for_other_endpoints_cities_portal_rejection_or_auth(self):
        unknown = {"response": {"header": {"resultCode": "99"}}}
        for route in (None, "R"):
            for result in [dict(unknown, OpenAPI_ServiceResponse={}),
                           {"OpenAPI_ServiceResponse": {"cmmMsgHeader": {"returnReasonCode": "99"}}},
                           {"response": {"header": {"resultCode": "30"}}},
                           {"response": {"header": {"resultCode": "22"}}}]:
                client, requests = scripted_client(result)
                with self.assertRaises(ValueError):
                    providers.tago_rows("taebaek", client, "fake", route)
                self.assertEqual(requests, [("1", 0)])
        for url, city in [(providers.TAGO_BASE + "getRouteNoList", "00000"),
                          ("https://other.test/getRouteNoList", "32020")]:
            client, requests = scripted_client(unknown)
            try:
                client(url, {"cityCode": city, "pageNo": 1}, {})
            except ValueError:
                pass
            self.assertEqual(requests, [("1", 0)])

    def test_bis_queries_and_order(self):
        for city, base, path in [
            ("gangneung", "https://bis.gn.go.kr", "/search/route/map"),
            ("samcheok", "https://samcheokbis.busrang.com/bis", "/search/route/map"),
            ("sokcho", "https://bis.sokcho.go.kr", "/sokcho/search/route/map"),
        ]:
            def fetch(url, query, headers):
                self.assertEqual(headers["Referer"], base + "/search")
                if url == base + "/search/route":
                    self.assertEqual(query, {"keyword": "", "searchBy": "route"} if city == "gangneung" else {})
                    return {"list": [{"routeId": 12, "routeNm": " 3 ", "startName": "A"}]}
                self.assertEqual(url, base + path)
                self.assertEqual(query["routeId"], "12")
                return {"stationList": [{"stationNm": "B", "stationOrder": 0, "seq": 9, "stationId2": "X",
                                         "coordnatesy": "37.1", "coordnatesx": 127},
                                        {"stationName": "C", "stationId": "X", "GPSX": 0, "GPSY": 0}]}
            data = providers.collect(city, fetch)
            self.assertEqual(data.routes, [("12", "3", "3", "A", None)])
            self.assertEqual(data.stops["12"], [("12", 9 if city == "gangneung" else 1, "X", "B", 37.1, 127),
                                                ("12", 2, "X", "C", None, None)])

    def test_only_operator_duplicates_allowed(self):
        r = {"routeId": "R", "routeNm": "1"}
        roster = {"list": [r, dict(r, companyNm="B")]}
        data = providers.collect("samcheok", responses(roster, {"list": []}))
        self.assertEqual(data.stops, {"R": []})
        for city, obj in [("sokcho", roster), ("samcheok", {"list": [r, dict(r, stStaNm="A")]})]:
            with self.assertRaises(ValueError):
                providers.collect(city, responses(obj, {"list": []}, {"list": []}))

    def test_missing_or_partial_is_not_empty(self):
        roster = {"list": [{"routeId": "R", "routeNm": "1"}]}
        for inputs in [({"list": []},), (roster, {}), (dict(roster, totalCount=2),),
                       (roster, {"stationList": [{}]}),
                       (roster, {"stationList": [{"stationNm": "X", "stationOrder": 1}] * 2})]:
            with self.assertRaises(ValueError):
                providers.collect("gangneung", responses(*inputs))

    def test_wonju_variants_and_unnamed_stops(self):
        data = providers.collect("wonju", responses(
            page({"routeid": "R"}), page([{"nodeid": "A", "nodeord": 2},
            {"nodeid": "A", "updowncd": 1, "nodeord": 1},
            {"nodenm": "B", "updowncd": 0, "nodeord": 1}], 3)), "fake")
        self.assertEqual(data.routes[0].number, "")
        self.assertEqual(data.stops["R"], [("R#updown=1", 1, "A", "", None, None),
                                           ("R#updown=0", 1, None, "B", None, None),
                                           ("R", 2, "A", "", None, None)])

    def test_tago_codes_and_pagination(self):
        for city, code in [("wonju", "32020"), ("chuncheon", "32010"), ("taebaek", "32050")]:
            def fetch(url, q, headers):
                self.assertEqual(q["cityCode"], code)
                self.assertEqual(q["numOfRows"], 300)
                if url.endswith("/getRouteNoList"):
                    return page({"routeid": "R", "routeno": 1})
                self.assertTrue(url.endswith("/getRouteAcctoThrghSttnList"))
                self.assertEqual(q["routeId"], "R")
                if q["pageNo"] == 1:
                    return page([{"nodenm": str(i)} for i in range(300)], 301)
                return page({"nodeName": "last"}, 301, 2)
            data = providers.collect(city, fetch, "fake")
            self.assertEqual(data.stops["R"][-1], ("R", 300, None, "last", None, None))

    def test_bad_pages_identity_and_headers(self):
        roster = page({"routeid": "R", "routeno": "1"})
        for response in [page(None), page([], 1), page([], 0, 2), page([], 0, size=1),
                         page({"routeid": "R", "routeId": "Y", "nodenm": "B"}),
                         {"response": {"header": {"resultCode": "22"}, "body": ""}},
                         {"response": {"header": {"resultCode": "00"}}}]:
            with self.assertRaises(ValueError):
                providers.collect("chuncheon", responses(roster, response), "fake")

    def test_only_verified_zero_total_can_publish_an_empty_tago_route(self):
        roster = page({"routeid": "R", "routeno": "1"})
        missing = {"response": {"header": {"resultCode": "00"}, "body": ""}}
        with self.assertRaises(ValueError):
            providers.collect("taebaek", responses(roster, missing), "fake")
        empty = page([], total=0)
        self.assertEqual(providers.collect("taebaek", responses(roster, empty), "fake").stops, {"R": []})

    def test_optional_null_tago_route_is_not_a_mismatch(self):
        roster = page({"routeid": "R", "routeno": "1"})
        payload = page({"routeId": None, "nodenm": "A"})
        self.assertEqual(providers.collect("chuncheon", responses(roster, payload), "fake").stops["R"],
                         [("R", 0, None, "A", None, None)])

    def test_cross_route_bis_rows_cannot_replace_catalog(self):
        roster = {"list": [{"routeId": "R", "routeNm": "1"}]}
        stops = {"stationList": [{"routeId": "X", "stationNm": "A"}]}
        with self.assertRaises(ValueError):
            providers.collect("sokcho", responses(roster, stops))

    def test_tls_failures_are_sanitized_and_never_retried(self):
        for error in (ssl.SSLCertVerificationError, ssl.SSLError):
            for wrapped in (True, False):
                with self.subTest(error=error, wrapped=wrapped):
                    calls = []
                    def send(req, timeout):
                        calls.append(1)
                        reason = error(req.full_url)
                        raise URLError(reason) if wrapped else reason

                    client = providers.Client(send, lambda: 0, lambda _: None)
                    with self.assertRaises(OSError) as raised:
                        client("https://example.test", {"serviceKey": "sensitive"}, {})
                    self.assertEqual(len(calls), 1)
                    self.assertIs(type(raised.exception), providers.TLSFailure)
                    self.assertNotIn("sensitive", str(raised.exception))
                    self.assertNotIn("example.test", str(raised.exception))
                    self.assertTrue(raised.exception.__suppress_context__)

    def test_http_encoding_retry_limit_and_pacing(self):
        starts = []
        now = [0]
        def advance(seconds):
            now[0] += seconds
        def send(req, timeout):
            starts.append(now[0])
            self.assertEqual(parse_qs(urlsplit(req.full_url).query)["serviceKey"], ["+/="])
            if len(starts) == 2:
                result = BytesIO(b'{"ok":1}')
                result.status = 200
                return result
            raise URLError("transport")
        client = providers.Client(send, lambda: now[0], advance)
        args = ("https://example.test", {"serviceKey": "+/="}, {})
        self.assertEqual(client(*args), {"ok": 1})
        with self.assertRaises(OSError):
            client(*args)
        self.assertEqual(len(starts), 5)
        self.assertTrue(all(b-a >= 0.25 for a,b in zip(starts, starts[1:])))

    def test_long_retry_after_blocks_only_shared_tago_host_until_expiry(self):
        for value in ("7200", "Mon, 21 Dec 2026 08:00:00 GMT"):
            with self.subTest(value=value):
                starts = []
                now = [0]
                def advance(seconds):
                    now[0] += seconds
                def send(req, timeout):
                    starts.append((req.host, now[0]))
                    if len(starts) == 1:
                        raise HTTPError(req.full_url, 429, "limited", {"Retry-After": value}, BytesIO())
                    result = BytesIO(b'{"ok":1}')
                    result.status = 200
                    return result

                client = providers.Client(send, lambda: now[0], advance,
                                          wall_clock=lambda: 1797832800 + now[0])
                with self.assertRaises(OSError):
                    client("https://apis.data.go.kr/routes", {"cityCode": "32020"}, {})
                self.assertEqual(client("https://bis.gn.go.kr/routes", {}, {}), {"ok": 1})
                self.assertEqual(starts, [("apis.data.go.kr", 0), ("bis.gn.go.kr", 0.5)])
                now[0] = 7199
                with self.assertRaises(OSError):
                    client("https://apis.data.go.kr/stops", {"cityCode": "32050"}, {})
                self.assertEqual(now[0], 7199)
                self.assertEqual(len(starts), 2)
                now[0] = 7200
                self.assertEqual(client("https://apis.data.go.kr/routes", {}, {}), {"ok": 1})

    def test_short_retry_after_http_date_uses_wall_clock_and_bounded_retries(self):
        starts = []
        now = [0]
        def advance(seconds):
            now[0] += seconds
        def send(req, timeout):
            starts.append(now[0])
            date = "Mon, 21 Dec 2026 06:00:30 GMT"
            raise HTTPError(req.full_url, 429, "limited", {"Retry-After": date}, BytesIO())

        client = providers.Client(send, lambda: now[0], advance, wall_clock=lambda: 1797832800 + now[0])
        with self.assertRaises(OSError):
            client("https://example.test", {}, {})
        self.assertEqual(starts, [0, 30, 40])
