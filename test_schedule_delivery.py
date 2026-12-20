"""Offline delivery tests: no GitHub, provider, credentials, or git processes."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import schedule_delivery as sd

ROWS = [(day, 0, "42001", "300", "4201", "start", "end", "06:00", "22:00")
        for day in ("week", "vacation", "sat", "sun")]
ENV = {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "Junhyuk/gangwon-bus-data",
       "GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_NAME": "schedule",
       "GITHUB_SHA": "a" * 40, "BIS_GANGNEUNG_ENABLED": "true",
       "CATALOG_RELEASE_ENABLED": "true"}


class ScheduleDeliveryTests(unittest.TestCase):
    sd = sd

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / ".git").mkdir()
        self.assets = {}
        self.commands = []
        self.commits = []

    def folder(self, name):
        path = self.root / name
        path.mkdir()
        return path

    def run_fake(self, root, *command):
        self.commands.append(command)
        if command[:3] == ("gh", "release", "create"):
            self.assets[command[3]] = Path(command[4]).read_bytes()
        elif command[:3] == ("gh", "release", "download"):
            (Path(command[command.index("--dir") + 1]) / "gangneung-schedule.sqlite").write_bytes(self.assets[command[3]])
        else:
            self.fail(f"unexpected external command {command[:3]}")

    def commit_fake(self, root, name, payload, version):
        self.commits.append(payload.copy())
        (root / name).write_text(json.dumps(payload), encoding="utf-8")

    def deliver(self, epoch, rows=ROWS):
        with patch.dict(os.environ, ENV, clear=True), patch.object(self.sd, "run", side_effect=self.run_fake), \
                patch.object(self.sd, "commit_json", side_effect=self.commit_fake):
            return self.sd.publish(self.root, self.folder(f"run-{epoch}"), epoch, lambda: list(rows))

    def test_smoke_roundtrips_four_days_without_external_writes(self):
        with patch.object(self.sd, "run", side_effect=AssertionError("unexpected external command")), \
                patch.object(self.sd, "commit_json", side_effect=AssertionError("unexpected commit")):
            result = self.sd.smoke(self.folder("smoke"), lambda: list(ROWS))
        self.assertEqual(result["row_count"], 4)
        self.assertEqual(set(result["counts"]), {"week", "vacation", "sat", "sun"})
        self.assertEqual(len(result["content_sha256"]), 64)

    def test_rejects_noncanonical_declared_types_and_hidden_columns(self):
        for kind, extra in [("INT", ""), ("INTEGER", ",hidden_name TEXT AS (number) VIRTUAL")]:
            with self.subTest(kind=kind, extra=extra):
                path = self.root / f"{kind}.sqlite"
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute("PRAGMA user_version=1")
                    db.execute(f"""CREATE TABLE schedule(day TEXT,position {kind},route_id TEXT,number TEXT,
                                  company_id TEXT,start_name TEXT,end_name TEXT,first_bus TEXT,last_bus TEXT{extra})""")
                    db.executemany("INSERT INTO schedule VALUES (?,?,?,?,?,?,?,?,?)", ROWS)
                with self.assertRaisesRegex(ValueError, "invalid snapshot schema"):
                    self.sd.read_snapshot(path)

    def test_rejects_non_ascii_release_tag_digits(self):
        entry = self.deliver(1700000000)
        for tag in ("gn-schedule-２０２３１１１４-221320", "gn-schedule-20231114-２２１３２０"):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                self.sd.validate_pointer(dict(entry, tag=tag), 1700000100)

    def test_publish_gate_precedes_collection_and_mutation(self):
        for key in ENV:
            with self.subTest(missing=key), patch.dict(os.environ, {**ENV, key: "wrong"}, clear=True), \
                    patch.object(self.sd, "run", side_effect=AssertionError("unexpected external command")), \
                    patch.object(self.sd, "commit_json", side_effect=AssertionError("unexpected commit")):
                with self.assertRaises((ValueError, PermissionError)):
                    self.sd.publish(self.root, self.folder("denied-" + key), 1700000000,
                                    lambda: self.fail("collection must not start"))

    def test_initial_then_unchanged_revalidates_asset_without_release(self):
        first = self.deliver(1700000000)
        self.assertEqual(first["status"], "initial")
        self.assertEqual(first["row_count"], 4)
        command = self.commands[0]
        self.assertEqual(command[:3], ("gh", "release", "create"))
        self.assertIn("--latest=false", command)
        self.assertIn("a" * 40, command)
        second = self.deliver(1700000100, reversed(ROWS))
        self.assertEqual(second["status"], "unchanged")
        self.assertEqual(second["tag"], first["tag"])
        self.assertEqual(second["changed_at"], 1700000000)
        self.assertEqual(second["verified_at"], 1700000100)
        self.assertEqual(sum(c[:3] == ("gh", "release", "create") for c in self.commands), 1)

    def test_bad_previous_asset_and_partial_collection_do_not_publish_or_commit(self):
        first = self.deliver(1700000000)
        self.assets[first["tag"]] = b"corrupt"
        with self.assertRaises(ValueError):
            self.deliver(1700000100)
        self.assertEqual(len(self.commits), 1)
        self.assets[first["tag"]] = (self.root / "run-1700000000" / "gangneung-schedule.sqlite").read_bytes()
        with self.assertRaises(ValueError):
            self.deliver(1700000200, ROWS[:-1])
        self.assertEqual(len(self.commits), 1)
        self.assertEqual(json.loads((self.root / "gangneung-schedule.json").read_text()), first)

    def test_changed_content_creates_release_with_new_change_time(self):
        first = self.deliver(1700000000)
        changed = [(*r[:-1], "23:00") if r[0] == "sat" else r for r in ROWS]
        second = self.deliver(1700000100, changed)
        self.assertEqual(second["status"], "changed")
        self.assertNotEqual(first["content_sha256"], second["content_sha256"])
        self.assertEqual(second["changed_at"], 1700000100)
        self.assertEqual(len(self.commits), 2)

    def test_existing_null_pointer_is_not_treated_as_initial(self):
        (self.root / "gangneung-schedule.json").write_text("null", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.deliver(1700000000)
        self.assertEqual(self.commands, [])
        self.assertEqual(self.commits, [])

    def test_one_day_shrinkage_blocks_release_and_preserves_pointer(self):
        rows = [(day, i, f"{42001 + i}", str(300 + i), "4201", "start", "end", "06:00", "22:00")
                for day in ("week", "vacation", "sat", "sun") for i in range(5)]
        first = self.deliver(1700000000, rows)
        reduced = [r for r in rows if r[0] != "sat" or r[1] < 3]
        with self.assertRaises(ValueError):
            self.deliver(1700000100, reduced)
        self.assertEqual(len(self.commits), 1)
        self.assertEqual(json.loads((self.root / "gangneung-schedule.json").read_text()), first)

    def test_invalid_newly_uploaded_asset_does_not_advance_pointer(self):
        run_fake = self.run_fake
        def corrupted_upload(root, *command):
            run_fake(root, *command)
            if command[:3] == ("gh", "release", "create"):
                self.assets[command[3]] = b"corrupt"
        with patch.dict(os.environ, ENV, clear=True), patch.object(self.sd, "run", side_effect=corrupted_upload), \
                patch.object(self.sd, "commit_json", side_effect=self.commit_fake):
            with self.assertRaises(ValueError):
                self.sd.publish(self.root, self.folder("corrupt-upload"), 1700000000, lambda: list(ROWS))
        self.assertEqual(self.commits, [])
        self.assertFalse((self.root / "gangneung-schedule.json").exists())


if __name__ == "__main__":
    unittest.main()
