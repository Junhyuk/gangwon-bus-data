"""First/last departures from Gangneung BIS. No route, stop or live queries."""

import json
import re
import sqlite3
import ssl
import sys
import unicodedata
from contextlib import closing
from html import unescape
from html.parser import HTMLParser
from http.client import HTTPException, HTTPSConnection
from pathlib import Path


DAYS = ("week", "vacation", "sat", "sun")
MAX_BYTES = 2_000_000
MAX_ROWS = 1000
_OPEN = re.compile(
    r"javascript:openTimeTable\(\s*'([0-9]+)'\s*,\s*'gangneung'\s*,\s*"
    r"'([0-9]+)'\s*,\s*'([^']+)'\s*,\s*scheduleType\s*\);?"
)
_DOWNLOAD = re.compile(
    r"javascript:download\(\s*'/schedule/download\?routeId=([0-9]+)&routeNm=([^&']+)&compId=([0-9]+)'\s*\);?"
)
_TIME = re.compile(r"(?:(?:[01]?[0-9]|2[0-3]):[0-5][0-9]|24:00)(?:[ (].+)?")
_SCHEMA = """CREATE TABLE schedule(day TEXT,position INTEGER,route_id TEXT,number TEXT,
             company_id TEXT,start_name TEXT,end_name TEXT,first_bus TEXT,last_bus TEXT)"""


def _fetch(day):
    if day not in DAYS:
        raise ValueError("invalid schedule day")
    path = "/schedule" if day == "week" else f"/schedule/request?scheduleType={day}&orgCd="
    context = ssl.create_default_context()
    if sys.platform == "darwin" and not context.get_ca_certs():
        # Some framework Python installations have no bundled roots.
        context.load_verify_locations(cafile="/etc/ssl/cert.pem")
    try:
        # HTTPSConnection never follows redirects. Do not retry access or quota errors.
        with closing(HTTPSConnection("bis.gn.go.kr", timeout=15, context=context)) as conn:
            conn.request("GET", path, headers={"User-Agent": "GangwonBusSchedule/1.0"})
            with conn.getresponse() as response:
                if response.status != 200:
                    raise ValueError("unexpected schedule status")
                length = response.getheader("Content-Length")
                body = response.read(MAX_BYTES + 1)
                if not 0 < len(body) <= MAX_BYTES or (length is not None and length != str(len(body))):
                    raise ValueError("invalid schedule size")
                return body.decode("utf-8-sig")
    except (HTTPException, OSError):
        raise OSError("schedule connection failed") from None
    except UnicodeError:
        raise ValueError("invalid schedule encoding") from None


def _text(value):
    if not isinstance(value, str):
        raise ValueError("missing schedule field")
    value = unicodedata.normalize("NFC", " ".join(unescape(value).split()))
    if (not value or any(unicodedata.category(c) in ("Cc", "Cf", "Cs") for c in value)
            or len(value.encode()) > 512 or re.search(r"[<>]|://|servicekey=|javascript:", value, re.I)):
        raise ValueError("unsafe schedule field")
    return value


def _time(value):
    text = _text(value)
    if text in ("-", "미운행", "운휴", "운행없음", "운행 없음"):
        return None
    # Notes can include another departure time at an intermediate stop.
    if not _TIME.fullmatch(text) or any(not _TIME.fullmatch(t) for t in re.findall(r"[0-9]+:[0-9]+", text)):
        raise ValueError("invalid schedule time")
    return text


class _Week(HTMLParser):
    """Parse actual schedule rows, not the script templates that render other days."""

    def __init__(self):
        super().__init__()
        self.tables = 0
        self.rows = {}
        self.cells = self.cell = None

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if self.cells is None:
            if tag == "table":
                self.tables += 1
            elif tag == "tr" and attributes.get("class") == "schedule-tr":
                if not self.tables or len(self.rows) >= MAX_ROWS:
                    raise ValueError("invalid schedule table")
                self.cells, self.links = [], []
        elif tag == "td" and self.cell is None:
            self.cell = []
        elif tag == "br" and self.cell is not None:
            self.cell.append(" ")
        elif tag == "a" and self.cell is not None and len(self.cells) == 6 + len(self.links):
            self.links.append(attributes.get("href") or "")
        else:
            raise ValueError("unexpected schedule markup")

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag == "table":
            self.tables -= 1
        elif self.cells is not None:
            if tag == "td" and self.cell is not None:
                self.cells.append("".join(self.cell))
                self.cell = None
            elif tag == "tr":
                self._finish_row()
                self.cells = None
            elif tag not in ("a", "br"):
                raise ValueError("unexpected schedule closing tag")

    def _finish_row(self):
        if self.cell is not None or len(self.cells) != 8 or len(self.links) != 2:
            raise ValueError("incomplete schedule row")
        link = _OPEN.fullmatch(self.links[0])
        download = _DOWNLOAD.fullmatch(self.links[1])
        if not link or not download:
            raise ValueError("invalid schedule links")
        company, rid, number = link.groups()
        if (download.groups() != (rid, number, company) or rid in self.rows
                or number != _text(self.cells[0])):
            raise ValueError("conflicting schedule identity")
        _text(self.cells[1])
        self.rows[rid] = (rid, number, company, _text(self.cells[2]), _text(self.cells[3]),
                          _time(self.cells[4]), _time(self.cells[5]))

    def parse(self, html):
        self.feed(html)
        self.close()
        if self.tables or self.cells is not None or not self.rows:
            raise ValueError("missing or incomplete schedule table")
        return self.rows


def _unique_object(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate schedule field")
    return data


def _other_day(body, week):
    try:
        data = json.loads(body, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        raise ValueError("invalid schedule response") from None
    rows = data.get("list") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not 0 < len(rows) <= MAX_ROWS * 5:
        raise ValueError("invalid schedule list")
    companies = {entry[2] for entry in week.values()}
    result = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("routeId"), str):
            raise ValueError("invalid schedule row")
        rid = row["routeId"]
        # The regional response also contains other cities' timetables.
        if rid not in week and row.get("companyId") not in companies:
            continue
        identity = (rid, row.get("routeNm"), row.get("companyId"),
                    _text(row.get("stStaNm")), _text(row.get("edStaNm")))
        if rid in result or rid not in week or identity != week[rid][:5]:
            raise ValueError("unmatched schedule identity")
        result[rid] = (*identity, _time(row.get("firstTime")), _time(row.get("lastTime")))
    if not result:
        raise ValueError("missing Gangneung schedule")
    return result


def collect():
    week = _Week().parse(_fetch("week"))
    rows = []
    for day in DAYS:
        data = week if day == "week" else _other_day(_fetch(day), week)
        # Preserve weekday direction priority, not incidental regional JSON order.
        entries = (data[rid] for rid in week if rid in data)
        rows.extend((day, i, *entry) for i, entry in enumerate(entries))
    validate(rows)
    return rows


def validate(rows):
    by_day = {day: {} for day in DAYS}
    for day, position, rid, number, company, start, end, first, last in rows:
        if (day not in by_day or type(position) is not int or position != len(by_day[day])
                or position >= MAX_ROWS or rid in by_day[day]):
            raise ValueError("invalid schedule position")
        identity = (rid, number, company, start, end)
        if (any(_text(x) != x for x in identity) or not re.fullmatch("[0-9]+", rid)
                or not re.fullmatch("[0-9]+", company)
                or any(x is not None and _time(x) != x for x in (first, last))):
            raise ValueError("invalid schedule fields")
        by_day[day][rid] = identity
    week = by_day["week"]
    for data in by_day.values():
        if not data or list(data.values()) != [week[rid] for rid in week if rid in data]:
            raise ValueError("inconsistent schedule days")


def write_snapshot(path: Path, rows) -> None:
    validate(rows)
    path.touch(exist_ok=False)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA user_version=1")
        db.execute(_SCHEMA)
        db.executemany("INSERT INTO schedule VALUES (?,?,?,?,?,?,?,?,?)", rows)
        if (db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                or db.execute("SELECT * FROM schedule ORDER BY rowid").fetchall() != rows):
            raise ValueError("schedule snapshot verification failed")
