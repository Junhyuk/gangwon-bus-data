import hashlib
import io
import json
import os
import shutil
import sqlite3
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from catalog import Catalog, Route, Stop, write_snapshot

import delivery


def sample(name="A"):
    return Catalog([Route("r", "1", name), Route("s", "2")], {
        "r": [Stop("r", i, "a", "가") for i in range(5)], "s": []})


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.assets = self.root / "output"
        self.assets.mkdir()
        self.old = {city: write_snapshot(self.root, city, sample(), 100)
                    for city in ["wonju", "sokcho", "taebaek", "gangneung"]}
        self.manifest = {"schema_version": 1, "cities": self.old}

    def previous(self, city, entry):
        return self.root / (city + ".sqlite")

    def scheduled_run(self, old, source, *, smoke=False, check=False, manual=False,
                      enabled=True, epoch=200, retry=False, reject_push=False):
        pointer = self.root / "latest.json"
        pointer.write_text(json.dumps({"schema_version": 1, "cities": old}))
        (self.root / ".git").mkdir(exist_ok=True)
        summary = self.root / f"summary-{epoch}.md"
        env = dict(GITHUB_REPOSITORY="Junhyuk/gangwon-bus-data", GITHUB_REF="refs/heads/main",
                   GITHUB_ACTIONS="true", CATALOG_RELEASE_ENABLED="false" if check else "true",
                   CATALOG_COLLECTION_ENABLED="true" if enabled else "false",
                   GITHUB_EVENT_NAME="workflow_dispatch" if smoke or manual else "schedule",
                   CATALOG_MODE="smoke" if smoke else ("check" if manual else ""),
                   GITHUB_STEP_SUMMARY=str(summary),
                   BIS_SOKCHO_ENABLED="true", BIS_GANGNEUNG_ENABLED="true",
                   BIS_SAMCHEOK_ENABLED="true", TAGO_SERVICE_KEY="fake")

        if retry:
            env["CATALOG_MODE"] = "retry-failed"
        self.commands = []
        def offline_command(root, *args):
            self.commands.append(args)
            if reject_push and args[:2] == ("git", "push"):
                raise OSError("non-fast-forward")
            if args[:3] == ("gh", "release", "download"):
                name = args[args.index("--pattern") + 1]
                shutil.copyfile(root / name, Path(args[args.index("--dir") + 1]) / name)

        argv = ["delivery.py"] if smoke else ["delivery.py", "--check" if check else "--publish"]
        if retry:
            argv = ["delivery.py", "--retry-failed"]
        with patch.dict(os.environ, env, clear=True), patch("sys.argv", argv), \
             patch("delivery.__file__", str(self.root / "delivery.py")), \
             patch("delivery.collect", side_effect=lambda city, *_: source(city)), \
             patch("delivery.run", offline_command), patch("time.time", return_value=epoch), \
             redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()):
            try:
                code = delivery.main()
            except SystemExit as exc:
                code = exc.code
        self.safe_log = output.getvalue()
        return code, json.loads(pointer.read_text()), summary.read_text() if summary.exists() else ""

    def test_aggregate_logs_report_tago_transport_only_for_attempted_cities(self):
        def fail_one(city):
            if city == "wonju":
                raise TimeoutError("private-url")
            return sample()

        code, _, _ = self.scheduled_run({}, fail_one, check=True)
        self.assertEqual(code, 1)
        self.assertEqual(self.safe_log.count("transport sends="), 3)
        self.assertIn("wonju: transport sends=0", self.safe_log)
        self.assertNotIn("private-url", self.safe_log)
        self.assertNotIn("transport", (self.root / "checks.json").read_text())
        code, _, _ = self.scheduled_run({}, lambda _: sample(), retry=True, manual=True, epoch=300)
        self.assertEqual(code, 0)
        self.assertEqual(self.safe_log.count("transport sends="), 1)
        self.assertIn("wonju: transport sends=0", self.safe_log)
        self.assertNotIn("taebaek: transport", self.safe_log)

    def test_retry_failed_preserves_prior_checks_and_retries_remaining_only(self):
        def first(city):
            if city == "wonju":
                raise OSError
            return sample()
        def second(city):
            if city in ("wonju", "taebaek", "chuncheon"):
                raise OSError
            return sample()
        self.scheduled_run({}, first, check=True, epoch=100)
        self.scheduled_run({}, second, check=True, epoch=200)
        file = self.root / "checks.json"
        before = json.loads(file.read_text())["checks"]
        calls = []
        def recover(city):
            calls.append(city)
            if city == "taebaek":
                raise OSError
            return sample()
        code, pointer, summary = self.scheduled_run(self.old, recover, retry=True, manual=True, epoch=300)
        self.assertEqual(code, 1)
        self.assertCountEqual(calls, ["wonju", "taebaek", "chuncheon"])
        self.assertEqual(pointer, self.manifest)
        self.assertEqual(self.commands[0], ("git", "add", "--", "checks.json"))
        self.assertTrue(all(cmd[0] == "git" for cmd in self.commands))
        after = json.loads(file.read_text())["checks"]
        for city in ("gangneung", "samcheok", "sokcho"):
            self.assertEqual(after[city], before[city])
            self.assertIn(f"| {city} | retained", summary)
        self.assertIn("checked_at=200", summary)
        self.assertIn("not a full collection", summary)
        self.assertEqual(after["wonju"]["status"], "initial")
        self.assertEqual(after["chuncheon"]["status"], "unchanged")
        self.assertEqual(after["taebaek"], dict(before["taebaek"], checked_at=300))
        calls.clear()
        code, _, _ = self.scheduled_run({}, lambda c: calls.append(c) or sample(),
                                        retry=True, manual=True, epoch=400)
        self.assertEqual((code, calls), (0, ["taebaek"]))
        final = file.read_bytes()
        code, _, summary = self.scheduled_run({}, calls.append, retry=True, manual=True, epoch=500)
        self.assertEqual((code, calls), (0, ["taebaek"]))
        self.assertEqual(summary.count("retained"), 6)
        self.assertFalse(self.commands)
        self.assertEqual(file.read_bytes(), final)

    def test_retry_failed_rejects_missing_or_corrupt_baseline_before_collection(self):
        file = self.root / "checks.json"
        calls = []
        with self.assertRaises(ValueError):
            self.scheduled_run({}, calls.append, retry=True, manual=True)
        self.assertFalse(file.exists())
        self.scheduled_run({}, lambda _: sample(), check=True, epoch=100)
        valid = json.loads(file.read_text())
        for bad_item in [dict(valid["checks"]["wonju"], extra="private"),
                         dict(valid["checks"]["wonju"], verified_at=98),
                         {"status": "failed", "checked_at": 105, "route_count": 1}]:
            payload = dict(valid, checks=dict(valid["checks"], wonju=bad_item))
            file.write_text(json.dumps(payload))
            with self.assertRaises(ValueError):
                self.scheduled_run({}, calls.append, retry=True, manual=True)
            self.assertEqual(json.loads(file.read_text()), payload)
            self.assertFalse(self.commands)
        self.assertFalse(calls)

    def test_retry_failed_requires_manual_collection_permission_and_never_forces_push(self):
        def fail(city):
            raise OSError
        self.scheduled_run({}, fail, check=True, epoch=100)
        calls = []
        for manual, enabled in [(False, True), (True, False)]:
            code, _, _ = self.scheduled_run({}, calls.append, retry=True, manual=manual, enabled=enabled)
            self.assertEqual(code, 2)
            self.assertFalse(self.commands)
            self.assertFalse(calls)
        with self.assertRaisesRegex(OSError, "non-fast-forward"):
            self.scheduled_run({}, lambda _: sample(), retry=True, manual=True, reject_push=True)
        self.assertEqual([cmd for cmd in self.commands if cmd[:2] == ("git", "push")],
                         [("git", "push", "origin", "HEAD:refs/heads/main")])

    def test_scheduled_check_commits_only_aggregate_fields(self):
        code, pointer, summary = self.scheduled_run(self.old, lambda _: sample("private"), check=True)
        self.assertEqual(code, 0)
        self.assertEqual(pointer, self.manifest)
        self.assertFalse((self.root / "history").exists())
        self.assertIn("collection", summary)
        payload = json.loads((self.root / "checks.json").read_text())
        self.assertEqual(set(payload), {"schema_version", "checks"})
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(set(payload["checks"]),
                         {"gangneung", "samcheok", "sokcho", "wonju", "taebaek", "chuncheon"})
        for entry in payload["checks"].values():
            self.assertEqual(set(entry), {"status", "checked_at", "verified_at", "changed_at", "route_count",
                                          "occurrence_count", "content_sha256"})
            self.assertRegex(entry["content_sha256"], r"^[0-9a-f]{64}$")
            self.assertEqual(entry["status"], "initial")
            self.assertEqual(entry["checked_at"], 200)
            self.assertEqual(entry["verified_at"], 200)
            self.assertEqual(entry["changed_at"], 200)
            self.assertEqual((entry["route_count"], entry["occurrence_count"]), (2, 5))
        self.assertNotIn("private", str(payload) + summary + str(self.commands))
        self.assertTrue(all(args[0] == "git" for args in self.commands))
        self.assertEqual(self.commands[0], ("git", "add", "--", "checks.json"))
        self.assertEqual(self.commands[1][self.commands[1].index("--") + 1:], ("checks.json",))

    def test_aggregate_change_time_preserves_unchanged_and_failed(self):
        self.scheduled_run({}, lambda _: sample(), check=True, epoch=100)
        def update(city):
            if city == "taebaek":
                raise OSError("private")
            return sample("changed") if city == "wonju" else sample()
        code, _, summary = self.scheduled_run({}, update, check=True, epoch=200)
        self.assertEqual(code, 1)
        checks = json.loads((self.root / "checks.json").read_text())["checks"]
        self.assertIn("changed_at", checks["wonju"])
        self.assertEqual((checks["wonju"]["status"], checks["wonju"]["changed_at"]), ("changed", 200))
        self.assertEqual((checks["sokcho"]["status"], checks["sokcho"]["changed_at"]), ("unchanged", 100))
        self.assertEqual((checks["taebaek"]["status"], checks["taebaek"]["verified_at"], checks["taebaek"]["changed_at"]), ("failed", 100, 100))
        self.assertIn("1970-01-01 09:03:20 KST", summary)
        self.assertIn("1970-01-01 09:01:40 KST", summary)
        self.assertIn("Collection run start times", summary)
        self.assertIn("First seen or last content change", summary)
        self.assertNotIn("private", summary)

    def test_legacy_change_time_only_when_definitely_known(self):
        self.scheduled_run({}, lambda _: sample(), check=True, epoch=100)
        path = self.root / "checks.json"
        payload = json.loads(path.read_text())
        for entry in payload["checks"].values():
            entry.pop("changed_at", None)
        payload["checks"]["wonju"]["status"] = "unchanged"
        payload["checks"]["taebaek"].update(status="failed", checked_at=150)
        payload["checks"]["chuncheon"]["status"] = "changed"
        path.write_text(json.dumps(payload))
        code, _, summary = self.scheduled_run({}, lambda _: sample(), check=True, epoch=200)
        self.assertEqual(code, 0)
        checks = json.loads(path.read_text())["checks"]
        self.assertIn("changed_at", checks["gangneung"])
        self.assertEqual(checks["gangneung"]["changed_at"], 100)
        self.assertEqual(checks["chuncheon"]["changed_at"], 100)
        self.assertNotIn("changed_at", checks["wonju"])
        self.assertNotIn("changed_at", checks["taebaek"])
        self.assertIn("unknown", summary.lower())

    def test_aggregate_bad_change_time_rejected_before_any_collection(self):
        self.scheduled_run({}, lambda _: sample(), check=True, epoch=100)
        path = self.root / "checks.json"
        valid = json.loads(path.read_text())
        for bad in (0, 101, True, "100"):
            payload = dict(valid, checks=dict(valid["checks"], wonju=dict(valid["checks"]["wonju"], changed_at=bad)))
            path.write_text(json.dumps(payload))
            calls = []
            with self.assertRaises(ValueError):
                self.scheduled_run({}, calls.append, check=True, epoch=200)
            self.assertEqual(calls, [])
            self.assertEqual(json.loads(path.read_text()), payload)

    def test_retry_retains_legacy_record_and_reports_known_change_time(self):
        self.scheduled_run({}, lambda _: sample(), check=True, epoch=100)
        path = self.root / "checks.json"
        payload = json.loads(path.read_text())
        for entry in payload["checks"].values():
            entry.pop("changed_at", None)
        payload["checks"]["wonju"] = {"status": "failed", "checked_at": 100}
        path.write_text(json.dumps(payload))
        before = payload["checks"]["gangneung"].copy()
        code, _, summary = self.scheduled_run({}, lambda _: sample(), retry=True, manual=True, epoch=200)
        self.assertEqual(code, 0)
        after = json.loads(path.read_text())["checks"]
        self.assertEqual(after["gangneung"], before)
        self.assertIn("| gangneung | 1970-01-01 09:01:40 KST |", summary)

    def test_check_reopens_private_snapshots_and_rejects_corruption(self):
        paths = []
        def altered_snapshot(folder, city, data, epoch):
            entry = write_snapshot(folder, city, data, epoch)
            path = folder / f"{city}.sqlite"
            paths.append(path)
            if city == "taebaek":
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute("UPDATE route SET name='altered'")
                entry["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
                entry["size_bytes"] = path.stat().st_size
            return entry
        with patch("delivery.write_snapshot", altered_snapshot):
            code, _, summary = self.scheduled_run({}, lambda _: sample(), check=True)
        self.assertEqual(code, 1)
        self.assertEqual(len(paths), 6)
        self.assertTrue(all(not path.exists() and not path.is_relative_to(self.root) for path in paths))
        checks = json.loads((self.root / "checks.json").read_text())["checks"]
        self.assertEqual(checks["taebaek"], {"status": "failed", "checked_at": 200})
        self.assertEqual(checks["wonju"]["status"], "initial")
        self.assertNotIn("altered", summary)
        self.assertNotIn(".sqlite", str(self.commands))

    def test_check_summary_only_uses_allowlisted_error_categories(self):
        custom = type("PrivateIdentifier", (Exception,), {})
        def source(city):
            if city == "wonju":
                raise PermissionError("https://private.example/key")
            if city == "taebaek":
                raise custom("private")
            raise OSError("private")
        code, _, summary = self.scheduled_run({}, source, check=True)
        self.assertEqual(code, 1)
        self.assertIn("PermissionError", summary)
        self.assertIn("OSError", summary)
        self.assertIn("UnknownError", summary)
        self.assertNotIn("private", summary.lower())
        self.assertNotIn("https", summary)
        self.assertNotIn("Error", (self.root / "checks.json").read_text())

    def test_job_reports_only_safe_provider_stage_not_the_response(self):
        import providers
        def source(city):
            def fake(*args):
                if city == "wonju":
                    raise providers.TagoStopError99("private")
                return {"private": "private"}
            return providers.collect(city, fake, "private")
        code, _, summary = self.scheduled_run({}, source, check=True)
        self.assertEqual(code, 1)
        self.assertIn("InvalidPayload (list 0/0)", summary)
        self.assertNotIn("private", summary.lower())
        self.assertNotIn("InvalidPayload", (self.root / "checks.json").read_text())

    def test_manual_check_compares_last_success_even_after_failures(self):
        def first(city):
            if city == "gangneung":
                raise ValueError("private")
            return sample()

        def second(city):
            if city == "wonju":
                return sample("B")
            if city == "sokcho":
                return Catalog([Route("r", "1")], {"r": sample().stops["r"]})
            if city == "taebaek":
                raise OSError("private")
            return sample()

        file = self.root / "checks.json"
        code, _, _ = self.scheduled_run({}, first, check=True, manual=True)
        self.assertEqual(code, 1)
        old = json.loads(file.read_text())["checks"]
        self.assertEqual(old["gangneung"], {"status": "failed", "checked_at": 200})
        code, _, summary = self.scheduled_run({}, second, check=True, epoch=300)
        self.assertEqual(code, 1)
        current = json.loads(file.read_text())["checks"]
        self.assertEqual(current["wonju"]["status"], "changed")
        self.assertEqual(current["samcheok"]["status"], "unchanged")
        self.assertEqual(current["gangneung"]["status"], "initial")
        for city in ("sokcho", "taebaek"):
            self.assertEqual(current[city], dict(old[city], status="failed", checked_at=300))
        self.assertNotIn("private", summary + file.read_text())
        code, _, _ = self.scheduled_run({}, lambda _: sample(), check=True, epoch=400)
        self.assertEqual(code, 0)
        recovered = json.loads(file.read_text())["checks"]
        self.assertEqual(recovered["taebaek"]["status"], "unchanged")
        self.assertEqual(recovered["taebaek"]["verified_at"], 400)

    def test_disabled_manual_check_does_not_collect_or_write(self):
        contacted = []
        code, _, _ = self.scheduled_run({}, contacted.append, check=True, manual=True, enabled=False)
        self.assertEqual(code, 2)
        self.assertFalse(contacted)
        self.assertFalse(self.commands)
        self.assertFalse((self.root / "checks.json").exists())

    def test_malformed_aggregate_baseline_is_not_overwritten(self):
        file = self.root / "checks.json"
        bad = '{"schema_version":1,"checks":{"wonju":{"content_sha256":"private"}}}'
        file.write_text(bad)
        with self.assertRaises(ValueError):
            self.scheduled_run({}, lambda _: sample(), check=True)
        self.assertEqual(file.read_text(), bad)
        self.assertFalse(self.commands)

    def test_first_release_records_six_initial_checks(self):
        code, pointer, summary = self.scheduled_run({}, lambda _: sample())
        self.assertEqual(code, 0)
        cities = {"gangneung", "samcheok", "sokcho", "wonju", "taebaek", "chuncheon"}
        self.assertEqual(set(pointer["cities"]), cities)
        self.assertEqual(pointer.get("checks"), {
            city: {"status": "initial", "checked_at": 200} for city in cities})
        self.assertIn("wonju", summary)
        self.assertIn("initial", summary)

    def test_first_release_blocked_on_one_failed_city(self):
        def source(city):
            if city == "samcheok":
                raise OSError("private")
            return sample()
        code, pointer, summary = self.scheduled_run({}, source)
        self.assertEqual(code, 1)
        self.assertEqual(pointer, {"schema_version": 1, "cities": {}})
        self.assertFalse((self.root / "history").exists())
        self.assertIn("blocked", summary)
        self.assertNotIn("private", summary)

    def test_scheduled_checks_distinguish_changes_from_failure(self):
        def source(city):
            if city == "wonju":
                return sample("B")
            if city == "sokcho":
                return sample()
            raise OSError("private")
        code, pointer, summary = self.scheduled_run(self.old, source)
        self.assertEqual(code, 1)
        checks = pointer.get("checks", {})
        self.assertEqual(checks.get("wonju"), {"status": "changed", "checked_at": 200})
        self.assertEqual(checks.get("sokcho"), {"status": "unchanged", "checked_at": 200})
        self.assertEqual(checks.get("taebaek"), {"status": "failed", "checked_at": 200})
        self.assertEqual(pointer["cities"]["taebaek"], self.old["taebaek"])
        history = json.loads(next((self.root / "history").glob("*.json")).read_text())
        self.assertEqual(set(history), {"wonju"})
        self.assertIn("failed", summary)
        self.assertNotIn("private", summary)

    def test_all_failed_checks_advance_without_changing_assets(self):
        def fail(city):
            raise OSError("private")
        code, pointer, _ = self.scheduled_run(self.old, fail)
        self.assertEqual(code, 1)
        self.assertEqual(pointer["cities"], self.old)
        self.assertEqual(pointer.get("checks"), {
            city: {"status": "failed", "checked_at": 200}
            for city in ("gangneung", "samcheok", "sokcho", "wonju", "taebaek", "chuncheon")})
        self.assertFalse((self.root / "history").exists())

    def test_smoke_reports_six_cities_without_publication_even_when_enabled(self):
        code, pointer, summary = self.scheduled_run({}, lambda _: sample(), smoke=True)
        self.assertEqual(code, 0)
        self.assertEqual(pointer, {"schema_version": 1, "cities": {}})
        self.assertFalse((self.root / "history").exists())
        self.assertIn("smoke", summary)
        for city in ("gangneung", "samcheok", "sokcho", "wonju", "taebaek", "chuncheon"):
            self.assertIn(city, summary)

    def test_update_only_changed_preserve_failed_and_unchanged(self):
        def source(city):
            if city == "wonju":
                result = sample("new")
                result.stops["r"][1] = Stop("r", 1, "b", "나")
                return result
            if city == "sokcho":
                return sample()
            raise OSError("private detail")
        latest, changes, errors = delivery.prepare(self.old, self.assets, 200, source, self.previous)
        self.assertEqual(set(changes), {"wonju"})
        self.assertEqual(changes["wonju"]["route_edits"], ["r"])
        self.assertEqual(changes["wonju"]["stop_edits"], ["r"])
        self.assertEqual(latest["wonju"]["changed_at"], 200)
        self.assertEqual(latest["sokcho"], dict(self.old["sokcho"], verified_at=200))
        self.assertEqual(latest["taebaek"], self.old["taebaek"])
        self.assertNotIn("chuncheon", latest)
        self.assertEqual(set(errors), {"gangneung", "samcheok", "taebaek", "chuncheon"})
        self.assertNotIn("private", str(errors))

    def test_decline_or_invalid_data_never_advances_pointer(self):
        cases = [Catalog([], {}), Catalog([Route("r", "1")], {"r": sample().stops["r"]}),
                 Catalog(sample().routes, {"r": sample().stops["r"]}),
                 Catalog(sample().routes, {"r": [], "s": []}),
                 Catalog([Route("bad\x00id", "1")], {"bad\x00id": []}),
                 Catalog([Route("r", "1")], {"r": [Stop("r", 1, "x", "X")]*2})]
        for i, data in enumerate(cases):
            out = self.assets / str(i)
            out.mkdir()
            def source(city):
                if city == "wonju":
                    return data
                raise ValueError
            latest, changes, errors = delivery.prepare(self.old, out, 200, source, self.previous)
            self.assertEqual(latest, self.old)
            self.assertFalse(changes)
            self.assertIn("wonju", errors)

    def test_corrupt_baseline_rejects_diff(self):
        self.old["wonju"]["sha256"] = "0"*64
        latest, changes, _ = delivery.prepare(self.old, self.assets, 200, lambda _: sample("B"), self.previous)
        self.assertEqual(latest["wonju"], self.old["wonju"])
        self.assertNotIn("wonju", changes)
        self.assertIn("samcheok", changes)

    def test_unchanged_requires_intact_release_before_reverification(self):
        self.old["wonju"]["sha256"] = "0" * 64
        def download(city, entry):
            if city == "taebaek":
                raise FileNotFoundError
            return self.previous(city, entry)
        latest, changes, errors = delivery.prepare(self.old, self.assets, 200, lambda _: sample(), download)
        for city in ("taebaek", "wonju"):
            self.assertEqual(latest[city], self.old[city])
            self.assertIn(city, errors)
            self.assertNotIn(city, changes)
        self.assertEqual(latest["sokcho"], dict(self.old["sokcho"], verified_at=200))

    def test_consumer_descriptor_limits(self):
        for key, size in [("size_bytes", 64 * 1024 * 1024),
                          ("route_count", 10_000), ("occurrence_count", 500_000)]:
            with self.subTest(key=key):
                entry = dict(self.old["wonju"])
                entry[key] = size
                delivery.check_previous("wonju", entry, 200)
                entry[key] += 1
                with self.assertRaises(ValueError):
                    delivery.check_previous("wonju", entry, 200)

    def test_reuse_rejects_invalid_positions_and_counts_even_if_file_hash_matches(self):
        cases = {"wonju": "UPDATE route SET stop_count=0",
                 "sokcho": "UPDATE occurrence SET position=position+1",
                 "taebaek": "UPDATE route SET route_index=route_index+1"}
        for city, sql in cases.items():
            path = self.previous(city, self.old[city])
            with closing(sqlite3.connect(path)) as db, db:
                db.execute(sql)
            self.old[city]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        latest, _, errors = delivery.prepare(self.old, self.assets, 200, lambda _: sample(), self.previous)
        self.assertEqual(errors.keys(), cases.keys())
        for city in cases:
            self.assertEqual(latest[city], self.old[city])

    def test_first_snapshot_must_fit_consumer_limits(self):
        routes = [Route(str(i), "1") for i in range(10_001)]
        many = Catalog(routes, {r.id: [] for r in routes})
        long_stop = Catalog([Route("r", "1")], {"r": [Stop("r", 1, None, "가" * 1366)]})
        missing_lon = Catalog([Route("r", "1")], {"r": [Stop("r", 1, None, "A", 37.0, None)]})
        for i, data in enumerate([many, sample("x" * 4097), long_stop, missing_lon]):
            with self.subTest(i=i), TemporaryDirectory() as tmp, self.assertRaises(ValueError):
                write_snapshot(Path(tmp), "wonju", data, 100)

    def test_invalid_previous_descriptor_cannot_be_refreshed(self):
        self.old["wonju"]["tag"] = "../unexpected"
        latest, _, errors = delivery.prepare(self.old, self.assets, 200, lambda _: sample(), self.previous)
        self.assertEqual(latest["wonju"], self.old["wonju"])
        self.assertIn("wonju", errors)

    def test_release_precedes_pointer_no_shell_interpolation(self):
        events = []
        def run(args, **kwargs):
            self.assertFalse(kwargs.get("shell"))
            events.append(args)
            if args[:3] == ["gh", "release", "create"]:
                self.assertFalse((self.root / "latest.json").exists())
                self.assertIn(str(self.assets / "wonju.sqlite"), args)
                self.assertNotIn(str(self.assets / "sokcho.sqlite"), args)
        changes = {"wonju": {"added": ["$(example)"]}}
        with patch("subprocess.run", run):
            delivery.publish(self.root, self.assets, self.manifest, changes, 100)
        self.assertEqual(events[0][:3], ["gh", "release", "create"])
        notes = events[0][events[0].index("--notes") + 1]
        for source in ("bis.gn.go.kr", "samcheokbis.busrang.com", "bis.sokcho.go.kr",
                       "www.data.go.kr/data/15098529", "가공", "출처"):
            self.assertIn(source, notes)
        self.assertNotIn("serviceKey", notes)
        self.assertEqual(events[-1][:2], ["git", "push"])
        self.assertNotIn("example", str(events))
        manifest = json.loads((self.root / "latest.json").read_text())
        self.assertEqual(manifest["cities"], self.old)
        self.assertEqual(json.loads(next((self.root / "history").glob("*.json")).read_text()), changes)

    def test_failed_release_never_replaces_pointer(self):
        with patch("subprocess.run", side_effect=OSError), self.assertRaises(OSError):
            delivery.publish(self.root, self.assets, self.manifest, {"wonju": {}}, 100)
        self.assertFalse((self.root / "latest.json").exists())

    def test_no_release_when_unchanged(self):
        with patch("subprocess.run") as run:
            delivery.publish(self.root, self.assets, self.manifest, {}, 100)
        self.assertTrue(all(call.args[0][0] == "git" for call in run.call_args_list))
        self.assertFalse((self.root / "history").exists())

    def test_opt_in_and_repository_guard(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(delivery.allowed())
            os.environ.update(GITHUB_REPOSITORY="Junhyuk/gangwon-bus-data", GITHUB_REF="refs/heads/main",
                              GITHUB_ACTIONS="true", CATALOG_RELEASE_ENABLED="true",
                              GITHUB_EVENT_NAME="workflow_dispatch", CATALOG_MODE="smoke")
            self.assertFalse(delivery.allowed())
            os.environ["CATALOG_MODE"] = "publish"
            self.assertTrue(delivery.allowed())
            os.environ.update(GITHUB_EVENT_NAME="schedule", CATALOG_MODE="")
            self.assertTrue(delivery.allowed())
            os.environ["GITHUB_REF"] = "refs/heads/topic"
            self.assertFalse(delivery.allowed())

    def test_only_approved_bis_city_may_be_contacted_in_live_smoke(self):
        (self.root / "latest.json").write_text('{"schema_version":1,"cities":{}}')
        with patch.dict(os.environ, {"BIS_SOKCHO_ENABLED": "true"}, clear=True), \
             patch("delivery.__file__", str(self.root / "delivery.py")), \
             patch("sys.argv", ["delivery.py"]), patch("delivery.collect", return_value=sample()) as contact, \
             patch("delivery.publish") as upload, patch("builtins.print"):
            delivery.main()
        self.assertEqual([call.args[0] for call in contact.call_args_list], ["sokcho"])
        upload.assert_not_called()
