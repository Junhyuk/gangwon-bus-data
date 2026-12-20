"""Offline checks for the independent Gangneung first/last-departure snapshot."""

import json
import sqlite3
import ssl
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import gn_schedule as gn


def tr(route="42001", company="4201", start="기점", end="종점", first="06:05", last="24:00"):
    return f"""<tr class="schedule-tr">
      <td>300</td><td>회사</td><td>{start}</td><td>{end}</td><td>{first}</td><td>{last}</td>
      <td><a href="javascript:openTimeTable('{company}','gangneung','{route}', '300', scheduleType)"></a></td>
      <td><a href="javascript:download('/schedule/download?routeId={route}&amp;routeNm=300&amp;compId={company}');"></a></td>
    </tr>"""


MAIN = dict(routeId="42001", routeNm="300", companyId="4201", stStaNm="기점",
            edStaNm="종점", firstTime="6:05\n (기점발)", lastTime="22:15")
BACK = dict(MAIN, routeId="42002", companyId="4202", stStaNm="종점", edStaNm="기점",
            firstTime="미운행", lastTime="-")
FOREIGN = dict(MAIN, routeId="43101", companyId="4311")
HTML = ("<table><tbody>" + tr(first="07:10<br> (강고발)", last="21:00(경유)")
        + tr("42002", "4202", "종점", "기점") + "</tbody></table>")


def collect(week=HTML, vacation=None):
    weekend = json.dumps({"list": [FOREIGN, MAIN]}, ensure_ascii=False)
    docs = {"week": week, "vacation": vacation if vacation is not None else weekend,
            "sat": weekend, "sun": weekend}
    with patch.object(gn, "_fetch", side_effect=docs.__getitem__):
        return gn.collect()


class ScheduleTests(unittest.TestCase):
    def test_keeps_operator_direction_notes_and_explicit_nonservice(self):
        templates = f"<script>append('{tr()}')</script><!--{tr()}-->"
        rows = collect(templates + HTML, json.dumps({"list": [BACK, FOREIGN, MAIN]}))
        self.assertEqual(rows[0], ("week", 0, "42001", "300", "4201", "기점", "종점", "07:10 (강고발)", "21:00(경유)"))
        self.assertEqual(rows[1], ("week", 1, "42002", "300", "4202", "종점", "기점", "06:05", "24:00"))
        self.assertEqual(rows[2], ("vacation", 0, "42001", "300", "4201", "기점", "종점", "6:05 (기점발)", "22:15"))
        self.assertEqual(rows[3], ("vacation", 1, "42002", "300", "4202", "종점", "기점", None, None))
        self.assertEqual([r[:3] for r in rows[4:]], [("sat", 0, "42001"), ("sun", 0, "42001")])
        self.assertEqual(rows, collect(HTML, json.dumps({"list": [MAIN, BACK]})))

    def test_rejects_bad_weekday_links_partial_tables_or_markup(self):
        for week in ["", HTML[:HTML.index("</tbody>")], HTML.replace("'gangneung'", "'other'"),
                     HTML.replace("routeId=42001", "routeId=42002"),
                     HTML.replace("42002", "42001"), HTML.replace("'300'", "'301'"),
                     HTML.replace("06:05", "26:15"), HTML.replace("06:05", ""),
                     HTML.replace("기점", "&lt;script&gt;"), HTML.replace("기점", "<script>alert(1)</script>기점"),
                     HTML.replace("기점", "기점\u202e"), HTML.replace("기점", "가" * 180)]:
            with self.subTest(case=len(week)), self.assertRaises(ValueError):
                collect(week)

    def test_rejects_empty_unknown_duplicate_and_mismatched_rows(self):
        for items in ([], [FOREIGN], [MAIN, MAIN], [MAIN, None],
                      [MAIN, dict(BACK, companyId="4311")], [MAIN, dict(BACK, routeNm="301")],
                      [MAIN, dict(BACK, stStaNm="기점")], [MAIN, dict(BACK, edStaNm="종점")],
                      [MAIN, dict(BACK, routeId="42003")]):
            with self.assertRaises(ValueError):
                collect(vacation=json.dumps({"list": items}))
        for invalid in ("", "  ", None, 123, "24:01", "08:60", "08:000", "08:00 <script>", "08:00 (우회 25:01)",
                        "08:00 https://invalid", "08:00 serviceKey=secret", "08:00\u0000"):
            with self.assertRaises(ValueError):
                collect(vacation=json.dumps({"list": [dict(MAIN, lastTime=invalid)]}))

    def test_json_identity_is_exact_and_markup_is_not_a_time_note(self):
        for changes in (dict(routeId=" 42001"), dict(companyId="4201 "), dict(routeNm=" 300"),
                        dict(lastTime="08:00 &lt;script&gt;"), dict(firstTime="08:00 javascript:bad()")):
            with self.subTest(field=next(iter(changes))), self.assertRaises(ValueError):
                collect(vacation=json.dumps({"list": [dict(MAIN, **changes)]}))
        duplicate = json.dumps({"list": [MAIN]}).replace('"routeId":', '"routeId":"other","routeId":')
        with self.assertRaises(ValueError):
            collect(vacation=duplicate)

    def test_snapshot_validation_fails_before_creating_an_invalid_file(self):
        rows = collect()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "invalid.sqlite"
            for invalid in [rows[:-1], rows + [rows[-1]], [("week", 1, *rows[0][2:]), *rows[1:]],
                            [*rows[:-1], (*rows[-1][:-1], "25:30")],
                            [*rows[:-1], (*rows[-1][:5], "other", *rows[-1][6:])]]:
                with self.assertRaises(ValueError):
                    gn.write_snapshot(path, invalid)
                self.assertFalse(path.exists())

    def test_writes_one_table_exactly_and_never_overwrites(self):
        rows = collect(vacation=json.dumps({"list": [BACK, MAIN]}))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "test.sqlite"
            gn.write_snapshot(path, rows)
            with self.assertRaises(FileExistsError):
                gn.write_snapshot(path, rows)
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (1,))
                self.assertEqual(db.execute("SELECT name FROM sqlite_schema").fetchall(), [("schedule",)])
                columns = db.execute("PRAGMA table_info(schedule)").fetchall()
                self.assertEqual([c[1] for c in columns], "day position route_id number company_id start_name end_name first_bus last_bus".split())
                self.assertEqual([c[2] for c in columns], ["TEXT", "INTEGER"] + ["TEXT"] * 7)
                self.assertEqual(db.execute("SELECT * FROM schedule ORDER BY rowid").fetchall(), rows)
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))

    @patch.object(gn, "HTTPSConnection")
    def test_only_verified_get_no_redirects_and_bounded_reads(self, connect):
        conn = connect.return_value
        response = conn.getresponse.return_value.__enter__.return_value
        response.getheader.return_value = None
        response.status = 302
        with self.assertRaises(ValueError):
            gn._fetch("week")
        response.read.assert_not_called()
        conn.request.assert_called_once()
        self.assertEqual(conn.request.call_args.args[:2], ("GET", "/schedule"))
        self.assertEqual(connect.call_args.args[0], "bis.gn.go.kr")
        context = connect.call_args.kwargs["context"]
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertGreater(connect.call_args.kwargs["timeout"], 0)
        response.status = 200
        response.read.return_value = b"x" * (gn.MAX_BYTES + 1)
        with self.assertRaises(ValueError):
            gn._fetch("sat")
        response.read.assert_called_once_with(gn.MAX_BYTES + 1)
        self.assertEqual(conn.request.call_args.args[:2], ("GET", "/schedule/request?scheduleType=sat&orgCd="))
        response.read.return_value = b"\xff"
        with self.assertRaises(ValueError):
            gn._fetch("vacation")
        with self.assertRaises(ValueError):
            gn._fetch("unexpected")
