import io
import json
import os
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import probe
import providers


def page(rows, total):
    return {"response": {"header": {"resultCode": "00"},
                         "body": {"items": {"item": rows}, "totalCount": total,
                                  "pageNo": 1, "numOfRows": 300}}}


class ProbeTests(unittest.TestCase):
    def run_probe(self, response, **env):
        config = dict(GITHUB_REPOSITORY="Junhyuk/gangwon-bus-data", GITHUB_REF="refs/heads/main",
                      GITHUB_ACTIONS="true", GITHUB_EVENT_NAME="workflow_dispatch",
                      CATALOG_MODE="probe", CATALOG_COLLECTION_ENABLED="true",
                      BIS_GANGNEUNG_ENABLED="true", BIS_SAMCHEOK_ENABLED="true",
                      BIS_SOKCHO_ENABLED="true", TAGO_SERVICE_KEY="private-key")
        config.update(env)
        starts = []
        now = [0]
        def advance(seconds):
            now[0] += seconds
        def send(request, timeout):
            starts.append(now[0])
            url = urlsplit(request.full_url)
            body = io.BytesIO(json.dumps(response(url.path, parse_qs(url.query))).encode())
            body.status = 200
            return body
        client = providers.Client(send, lambda: now[0], advance)
        with TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary"
            config["GITHUB_STEP_SUMMARY"] = str(summary)
            with patch.dict(os.environ, config, clear=True), patch("probe.Client", return_value=client), \
                 redirect_stdout(io.StringIO()) as log:
                result = probe.main()
            report = summary.read_text() if summary.exists() else ""
            self.assertNotIn("private", log.getvalue() + report)
        return result, starts, report

    def test_only_manual_approved_probe_can_send(self):
        for override in ({"CATALOG_COLLECTION_ENABLED": ""}, {"GITHUB_REF": "refs/heads/test"},
                         {"GITHUB_REPOSITORY": "fork/other"}, {"GITHUB_EVENT_NAME": "schedule"},
                         {"CATALOG_MODE": "publish"}, {"GITHUB_ACTIONS": ""}):
            with self.subTest(override=override):
                code, starts, _ = self.run_probe(lambda *_: {}, **override)
                self.assertNotEqual(code, 0)
                self.assertFalse(starts)

    def test_six_samples_only_first_route_and_explicit_zero(self):
        def reply(path, params):
            if path.endswith("/getRouteNoList"):
                return page([{"routeid": "private-1", "routeno": "1"},
                             {"routeid": "private-2", "routeno": "2"}], 2)
            if path.endswith("/search/route"):
                return {"list": [{"routeId": "private-1", "routeNm": "1"},
                                 {"routeId": "private-2", "routeNm": "2"}]}
            if params.get("routeId") != ["private-1"]:
                return {}
            return page([], 0) if "cityCode" in params else {"stationList": [{"stationNm": "private"}]}
        code, starts, report = self.run_probe(reply, CATALOG_RELEASE_ENABLED="true")
        self.assertEqual(code, 0)
        self.assertEqual(starts, [n * 0.5 for n in range(12)])
        self.assertIn("not a full collection", report)
        self.assertEqual(report.count("sampled"), 6)
        self.assertIn("| wonju | sampled | stops | 2 | 0 |", report)
        self.assertIn("| samcheok | sampled | stops | 2 | 1 |", report)
        code, starts, report = self.run_probe(reply, BIS_SOKCHO_ENABLED="")
        self.assertEqual(code, 1)
        self.assertEqual(len(starts), 10)
        self.assertEqual(report.count("skipped"), 1)

    def test_incomplete_page_stops_at_one_and_errors_are_distinct_from_zero(self):
        def reply(path, params):
            if params.get("cityCode") == ["32020"]:
                return page([{"routeid": str(i), "routeno": "1"} for i in range(300)], 301)
            if "routeId" not in params:
                return page([{"routeid": "private", "routeno": "1"}], 1)
            if params["cityCode"] == ["32050"]:
                return page([], 1)
            return {"response": {"header": {"resultCode": "22", "resultMsg": "private"}}}
        code, starts, report = self.run_probe(reply, BIS_GANGNEUNG_ENABLED="false",
                                             BIS_SAMCHEOK_ENABLED="", BIS_SOKCHO_ENABLED="")
        self.assertEqual(code, 1)
        self.assertEqual(len(starts), 5)
        self.assertEqual(report.count("skipped"), 3)
        self.assertIn("| wonju | failed | list | - | - | PageLimit |", report)
        self.assertIn("| taebaek | failed | stops | 1 | - | InvalidPayload |", report)
        self.assertIn("| chuncheon | failed | stops | 1 | - | TAGOQuota |", report)

    def test_missing_permissions_never_contacts_disabled_cities(self):
        config = dict(BIS_GANGNEUNG_ENABLED="", BIS_SOKCHO_ENABLED="", TAGO_SERVICE_KEY="")
        code, starts, report = self.run_probe(lambda *_: {"list": []}, **config)
        self.assertEqual((code, len(starts)), (1, 1))
        self.assertIn("| samcheok | failed | list | - | - | InvalidPayload |", report)
        code, starts, report = self.run_probe(lambda *_: {}, BIS_SAMCHEOK_ENABLED="", **config)
        self.assertEqual((code, starts), (1, []))
        self.assertEqual(report.count("skipped"), 6)
