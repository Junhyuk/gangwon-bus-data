"""Version 1 snapshot interchange. Python 3.10+; no third-party modules."""

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple


NAMESPACES = {"gangneung": "bis.gangneung", "samcheok": "bis.samcheok",
              "sokcho": "bis.sokcho", "wonju": "tago", "taebaek": "tago", "chuncheon": "tago"}
MAX_BYTES = 64 * 1024 * 1024
MAX_ROUTES = 10_000
MAX_OCCURRENCES = 500_000


class Route(NamedTuple):
    id: str
    number: str
    name: str | None = None
    start: str | None = None
    end: str | None = None


class Stop(NamedTuple):
    variant: str
    sequence: int
    id: str | None
    name: str
    latitude: float | None = None
    longitude: float | None = None


class Catalog(NamedTuple):
    routes: list[Route]
    stops: dict[str, list[Stop]]


def digest(blob):
    return hashlib.sha256(blob).hexdigest()


def tag(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("v%Y%m%d-%H%M%S")


def validate(data):
    if len(data.routes) > MAX_ROUTES or sum(map(len, data.stops.values())) > MAX_OCCURRENCES:
        raise ValueError("too many records")
    ids = [r.id for r in data.routes]
    if not ids or len(ids) != len(set(ids)) or set(ids) != data.stops.keys():
        raise ValueError("incomplete catalog")
    for rid in ids:
        items = data.stops[rid]
        if len({(s.variant, s.sequence) for s in items}) != len(items):
            raise ValueError("duplicate occurrence")
        for raw in [rid, *(s.id for s in items if s.id is not None)]:
            if not 1 <= len(raw.encode()) <= 512 or re.search(r"[\x00-\x1f\x7f]", raw):
                raise ValueError("invalid ID")
        for stop in items:
            if type(stop.sequence) is not int or not 0 <= stop.sequence < 2**63:
                raise ValueError("invalid sequence")
            lat, lon = stop.latitude, stop.longitude
            if (lat is not None or lon is not None) and not (
                lat is not None and lon is not None and -90 <= lat <= 90 and -180 <= lon <= 180
            ):
                raise ValueError("invalid coordinate")
    for row in [*data.routes, *(s for items in data.stops.values() for s in items)]:
        if any(isinstance(x, str) and ("\x00" in x or len(x.encode()) > 4096) for x in row):
            raise ValueError("invalid text")


def logical_records(city: str, data: Catalog):
    validate(data)
    namespace = NAMESPACES[city]
    routes = [(i, *r, len(data.stops[r.id])) for i, r in enumerate(data.routes)]
    stops = [(r.id, j, *s) for r in data.routes for j, s in enumerate(data.stops[r.id])]
    logical = [1, city, namespace, routes, stops]
    content = digest(json.dumps(logical, ensure_ascii=False, separators=(",", ":"),
                                allow_nan=False).encode())
    return content, routes, stops


def write_snapshot(folder: Path, city: str, data: Catalog, epoch: int):
    if type(epoch) is not int or epoch <= 0:
        raise ValueError("invalid epoch")
    content, routes, stops = logical_records(city, data)
    namespace = NAMESPACES[city]
    path = folder / f"{city}.sqlite"
    path.touch(exist_ok=False)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            PRAGMA user_version=1;
            CREATE TABLE metadata(city TEXT,namespace TEXT,content_sha256 TEXT);
            CREATE TABLE route(route_index INTEGER,route_id TEXT,number TEXT,
                name TEXT,start_name TEXT,end_name TEXT,stop_count INTEGER);
            CREATE TABLE occurrence(route_id TEXT,position INTEGER,variant_id TEXT,
                sequence INTEGER,stop_id TEXT,name TEXT,latitude REAL,longitude REAL);
        """)
        db.execute("INSERT INTO metadata VALUES (?,?,?)", (city, namespace, content))
        db.executemany("INSERT INTO route VALUES (?,?,?,?,?,?,?)", routes)
        db.executemany("INSERT INTO occurrence VALUES (?,?,?,?,?,?,?,?)", stops)
    size = path.stat().st_size
    if not 1 <= size <= MAX_BYTES:
        raise ValueError("oversized snapshot")
    return dict(namespace=namespace, tag=tag(epoch), content_sha256=content,
                sha256=digest(path.read_bytes()), size_bytes=size,
                route_count=len(routes), occurrence_count=len(stops),
                verified_at=epoch, changed_at=epoch)


def json_bytes(obj):
    return (json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()


def read_previous(path: Path, city, entry):
    if path.stat().st_size != entry["size_bytes"] or digest(path.read_bytes()) != entry["sha256"]:
        raise ValueError("bad previous asset")
    uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        if (db.execute("PRAGMA user_version").fetchone() != (1,)
                or db.execute("PRAGMA quick_check(1)").fetchall() != [("ok",)]):
            raise ValueError("bad asset schema or integrity")
        if db.execute("SELECT * FROM metadata").fetchall() != [
            (city, NAMESPACES[city], entry["content_sha256"])
        ]:
            raise ValueError("wrong asset")
        routes, stops, counts = [], {}, {}
        for row in db.execute("SELECT * FROM route ORDER BY route_index"):
            if row[0] != len(routes) or row[1] in stops:
                raise ValueError("invalid route index")
            routes.append(Route(*row[1:-1]))
            stops[row[1]] = []
            counts[row[1]] = row[-1]
        for row in db.execute("SELECT * FROM occurrence ORDER BY route_id,position"):
            if row[0] not in stops or row[1] != len(stops[row[0]]):
                raise ValueError("invalid occurrence position")
            stops[row[0]].append(Stop(*row[2:]))
        if any(len(items) != counts[rid] for rid, items in stops.items()):
            raise ValueError("incorrect route stop count")
    if len(routes) != entry["route_count"] or sum(map(len, stops.values())) != entry["occurrence_count"]:
        raise ValueError("wrong counts")
    result = Catalog(routes, stops)
    validate(result)
    return result


def diff(old: Catalog, new: Catalog):
    before = {r.id: r for r in old.routes}
    after = {r.id: r for r in new.routes}
    common = before.keys() & after.keys()
    if (len(common) < 0.8 * len(before)
            or sum(map(len, new.stops.values())) < 0.8 * sum(map(len, old.stops.values()))
            or any(len(new.stops[k]) < 0.5 * len(old.stops[k]) for k in common)):
        raise ValueError("unexpected decline")
    return {
        "added": sorted(after.keys() - before.keys()),
        "removed": sorted(before.keys() - after.keys()),
        "route_edits": sorted(k for k in common if before[k] != after[k]),
        "stop_edits": sorted(k for k in common if old.stops[k] != new.stops[k]),
        "order_changed": [k for k in before if k in common] != [k for k in after if k in common],
    }
