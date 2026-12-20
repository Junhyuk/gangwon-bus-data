"""Collect the Gangneung schedule; publish only from the dedicated CI workflow."""

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
import time

import gn_schedule
from delivery import REPO, allowed, commit_json, error_category, run


ASSET = "gangneung-schedule.sqlite"
POINTER = "gangneung-schedule.json"
MAX_BYTES = 16 * 1024 * 1024
FIELDS = (("day", "TEXT"), ("position", "INTEGER"), ("route_id", "TEXT"), ("number", "TEXT"),
          ("company_id", "TEXT"), ("start_name", "TEXT"), ("end_name", "TEXT"),
          ("first_bus", "TEXT"), ("last_bus", "TEXT"))
NOTES = ("강릉시 버스정보시스템 시간표 원자료를 정렬·정규화해 가공한 비공식 자료입니다. "
         "출처: https://bis.gn.go.kr/schedule")


def content_hash(rows):
    gn_schedule.validate(rows)
    canonical = sorted(rows, key=lambda row: (row[0], row[1]))
    payload = json.dumps([1, "gangneung", canonical], ensure_ascii=False,
                         separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(payload).hexdigest()


def read_snapshot(path):
    size = path.stat().st_size
    if not 1 <= size <= MAX_BYTES:
        raise ValueError("invalid asset size")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        if (db.execute("PRAGMA user_version").fetchone() != (1,)
                or db.execute("PRAGMA quick_check(1)").fetchall() != [("ok",)]
                or db.execute("SELECT name, type FROM sqlite_schema").fetchall() != [("schedule", "table")]):
            raise ValueError("invalid snapshot schema")
        # Match the iOS importer: table_info omits hidden and generated columns.
        columns = db.execute("PRAGMA table_xinfo(schedule)").fetchall()
        if any(row[6] != 0 for row in columns) or tuple((row[1], row[2].upper()) for row in columns) != FIELDS:
            raise ValueError("invalid snapshot schema")
        rows = db.execute("SELECT day, position, route_id, number, company_id, start_name, end_name, "
                          "first_bus, last_bus FROM schedule ORDER BY day, position LIMIT 4001").fetchall()
    gn_schedule.validate(rows)
    return rows


def snapshot(folder, source):
    rows = source()
    gn_schedule.validate(rows)
    path = folder / ASSET
    gn_schedule.write_snapshot(path, rows)
    restored = read_snapshot(path)
    if sorted(rows, key=lambda row: (row[0], row[1])) != restored:
        raise ValueError("snapshot round-trip mismatch")
    return {"content_sha256": content_hash(restored), "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "size_bytes": path.stat().st_size, "row_count": len(restored)}, restored


def smoke(folder, source=gn_schedule.collect):
    entry, rows = snapshot(folder, source)
    counts = dict(Counter(row[0] for row in rows))
    print("Gangneung schedule smoke: " + ", ".join(f"{day}={counts[day]}" for day in gn_schedule.DAYS))
    print(f"rows={entry['row_count']} content_sha256={entry['content_sha256']}")
    return dict(entry, counts=counts)


def validate_pointer(entry, epoch):
    fields = {"schema_version", "tag", "content_sha256", "sha256", "size_bytes", "row_count",
              "verified_at", "changed_at", "status"}
    if (not isinstance(entry, dict) or entry.keys() != fields or type(entry["schema_version"]) is not int
            or entry["schema_version"] != 1 or entry["status"] not in ("initial", "changed", "unchanged")
            or not isinstance(entry["tag"], str) or not re.fullmatch(r"gn-schedule-[0-9]{8}-[0-9]{6}", entry["tag"])
            or not all(isinstance(entry[k], str) and re.fullmatch(r"[a-f0-9]{64}", entry[k])
                       for k in ("sha256", "content_sha256"))
            or not all(type(entry[k]) is int for k in ("size_bytes", "row_count", "verified_at", "changed_at"))
            or not 1 <= entry["row_count"] <= 4000 or not 1 <= entry["size_bytes"] <= MAX_BYTES
            or not 0 < entry["changed_at"] <= entry["verified_at"] < epoch):
        raise ValueError("invalid previous pointer")


def check_asset(path, entry):
    if (not path.is_file() or path.stat().st_size != entry["size_bytes"]
            or hashlib.sha256(path.read_bytes()).hexdigest() != entry["sha256"]):
        raise ValueError("invalid release asset")
    rows = read_snapshot(path)
    if len(rows) != entry["row_count"] or content_hash(rows) != entry["content_sha256"]:
        raise ValueError("inconsistent release asset")
    return rows


def download(root, folder, entry):
    folder.mkdir()
    run(root, "gh", "release", "download", entry["tag"], "--repo", REPO,
        "--pattern", ASSET, "--dir", str(folder))
    return check_asset(folder / ASSET, entry)


def publish(root, folder, epoch, source=gn_schedule.collect):
    sha = os.getenv("GITHUB_SHA", "")
    if (not allowed("publish") or os.getenv("BIS_GANGNEUNG_ENABLED") != "true"
            or not re.fullmatch(r"[a-f0-9]{40}", sha) or not (root / ".git").is_dir()):
        raise PermissionError("schedule publication disabled")
    if type(epoch) is not int or epoch <= 0:
        raise ValueError("invalid epoch")
    pointer = root / POINTER
    previous = None
    old_rows = None
    if pointer.exists():
        previous = json.loads(pointer.read_bytes())
        validate_pointer(previous, epoch)
        old_rows = download(root, folder / "previous", previous)
    entry, rows = snapshot(folder, source)
    if old_rows is not None:
        old_counts = Counter(row[0] for row in old_rows)
        counts = Counter(row[0] for row in rows)
        if any(counts[day] * 5 < old_counts[day] * 4 for day in gn_schedule.DAYS):
            raise ValueError("unexpected schedule decline")
        if entry["content_sha256"] == previous["content_sha256"]:
            if rows != old_rows:
                raise ValueError("inconsistent logical hash")
            unchanged = dict(previous, verified_at=epoch, status="unchanged")
            commit_json(root, POINTER, unchanged, previous["tag"])
            return unchanged
    version = datetime.fromtimestamp(epoch, timezone.utc).strftime("gn-schedule-%Y%m%d-%H%M%S")
    entry.update(schema_version=1, tag=version, verified_at=epoch, changed_at=epoch,
                 status="initial" if previous is None else "changed")
    run(root, "gh", "release", "create", version, str(folder / ASSET), "--repo", REPO,
        "--target", sha, "--title", version, "--notes", NOTES, "--latest=false")
    download(root, folder / "published", entry)
    commit_json(root, POINTER, entry, version)
    return entry


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    with TemporaryDirectory() as temporary:
        folder = Path(temporary)
        if args.publish:
            result = publish(root, folder, int(time.time()))
            print(f"Gangneung schedule: {result['status']}, rows={result['row_count']}")
        else:
            smoke(folder)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        raise SystemExit("Schedule delivery failed: " + error_category(exc)) from None
