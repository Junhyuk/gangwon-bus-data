import hashlib
import json
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory


class SyntheticTest(unittest.TestCase):
    def test_six_city_interchange(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for epoch in (1797832800, 1797832801):
                folder = root / str(epoch)
                run = subprocess.run([sys.executable, "-B", Path(__file__).with_name("synthetic.py"), folder,
                                      "--epoch", str(epoch)], capture_output=True)
                self.assertEqual(run.returncode, 0, run.stderr)
                manifest = json.loads((folder / "latest.json").read_bytes())
                self.assertEqual(manifest["schema_version"], 1)
                self.assertEqual(set(manifest["cities"]),
                                 {"wonju", "taebaek", "chuncheon", "sokcho", "gangneung", "samcheok"})
                for city, entry in manifest["cities"].items():
                    db = folder / f"{city}.sqlite"
                    self.assertEqual(entry["verified_at"], epoch)
                    self.assertEqual(entry["sha256"], hashlib.sha256(db.read_bytes()).hexdigest())
                    self.assertEqual(entry["size_bytes"], db.stat().st_size)
                    self.assertEqual((entry["route_count"], entry["occurrence_count"]), (2, 3))
                    with closing(sqlite3.connect(db)) as conn:
                        self.assertEqual(conn.execute("PRAGMA user_version").fetchone(), (1,))
                        self.assertEqual(conn.execute("SELECT * FROM metadata").fetchall(),
                                         [(city, entry["namespace"], entry["content_sha256"])])
                        self.assertEqual(conn.execute("SELECT route_index,stop_count FROM route ORDER BY route_index").fetchall(),
                                         [(0, 3), (1, 0)])
                        self.assertEqual(conn.execute("SELECT position,variant_id,sequence,stop_id FROM occurrence ORDER BY position").fetchall(),
                                         [(0, "out", 1, "A"), (1, "out", 2, None), (2, "back", 1, "A")])
                    self.assertEqual(db.read_bytes(), (root / "1797832800" / db.name).read_bytes())
