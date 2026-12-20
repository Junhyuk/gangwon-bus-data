"""Live dry run by default. Only the dedicated Actions repository may publish."""

import argparse
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone

from catalog import (Catalog, MAX_BYTES, MAX_OCCURRENCES, MAX_ROUTES, NAMESPACES,
                     diff, json_bytes, read_previous, tag, write_snapshot)
from providers import BIS, TAGO, Client, TLSFailure, TagoStopError99, collect, error_diagnostic

REPO = "Junhyuk/gangwon-bus-data"
ATTRIBUTION = """자료 출처 및 이용 안내

노선 및 경유 정류장 원자료를 정렬·정규화하여 도시별 SQLite로 가공한 비공식 자료입니다. 실시간 차량·도착 정보는 포함하지 않습니다. 재사용 시 해당 원자료의 출처와 가공 사실을 밝혀 주세요.

- 강릉: [강릉시 버스정보시스템](https://bis.gn.go.kr/)
- 삼척: [삼척시 버스정보시스템](https://samcheokbis.busrang.com/bis/)
- 속초: [속초시 버스정보시스템](https://bis.sokcho.go.kr/)
- 원주·태백·춘천: [국토교통부 (TAGO) 버스노선정보 · 공공데이터포털](https://www.data.go.kr/data/15098529/openapi.do)"""


def error_category(exc):
    diagnostic = error_diagnostic(exc)
    if diagnostic is not None:
        return diagnostic
    for category in (TagoStopError99, TLSFailure, PermissionError, TimeoutError, OSError,
                     json.JSONDecodeError, ValueError, sqlite3.Error, subprocess.SubprocessError):
        if isinstance(exc, category):
            return category.__name__
    return "UnknownError"


def allowed(mode="publish"):
    event = os.getenv("GITHUB_EVENT_NAME")
    switch = {"check": "CATALOG_COLLECTION_ENABLED", "retry-failed": "CATALOG_COLLECTION_ENABLED",
              "publish": "CATALOG_RELEASE_ENABLED"}[mode]
    requested = ((event == "schedule" and mode != "retry-failed")
                 or (event == "workflow_dispatch" and os.getenv("CATALOG_MODE") == mode))
    return (requested and os.getenv("GITHUB_ACTIONS") == "true" and os.getenv("GITHUB_REPOSITORY") == REPO
            and os.getenv("GITHUB_REF") == "refs/heads/main"
            and os.getenv(switch) == "true")


def check_previous(city, previous, epoch):
    if (previous["namespace"] != NAMESPACES[city]
            or not re.fullmatch(r"v[0-9]{8}-[0-9]{6}", previous["tag"])
            or not all(re.fullmatch(r"[a-f0-9]{64}", previous[k]) for k in ("content_sha256", "sha256"))
            or not all(type(previous[k]) is int for k in
                       ("route_count", "occurrence_count", "size_bytes", "verified_at", "changed_at"))
            or not 1 <= previous["route_count"] <= MAX_ROUTES
            or not 0 <= previous["occurrence_count"] <= MAX_OCCURRENCES
            or not 1 <= previous["size_bytes"] <= MAX_BYTES
            or not 0 < previous["changed_at"] <= previous["verified_at"] < epoch):
        raise ValueError("invalid baseline or outdated run")


def prepare(old, folder, epoch, source, download):
    latest = old.copy()
    changes = {}
    errors = {}
    for city in NAMESPACES:
        try:
            if city in old:
                check_previous(city, old[city], epoch)
            data = source(city)
            entry = write_snapshot(folder, city, data, epoch)
            if city in old:
                previous = old[city]
                baseline = read_previous(download(city, previous), city, previous)
                if entry["content_sha256"] == previous["content_sha256"]:
                    if baseline != data:
                        raise ValueError("inconsistent release contents")
                    latest[city] = dict(previous, verified_at=epoch)
                    continue
            else:
                baseline = Catalog([], {})
            changes[city] = diff(baseline, data)
            latest[city] = entry
        except Exception as exc:
            # Never log the raw exception, URL, response or credential.
            errors[city] = error_category(exc)
    return latest, changes, errors


def run(root, *args):
    subprocess.run(list(args), cwd=root, check=True, capture_output=True, timeout=180)


def previous_aggregates(path, epoch, retry_failed):
    if not path.exists():
        if retry_failed:
            raise ValueError("missing retry baseline")
        return {}, {}
    payload = json.loads(path.read_bytes())
    if (not isinstance(payload, dict) or payload.get("schema_version") != 1
            or not isinstance(payload.get("checks"), dict)
            or payload["checks"].keys() != NAMESPACES.keys()):
        raise ValueError("invalid check baseline")
    if retry_failed and (payload.keys() != {"schema_version", "checks"} or type(payload["schema_version"]) is not int):
        raise ValueError("unexpected retry baseline")
    previous, retained = {}, {}
    for city, item in payload["checks"].items():
        if (not isinstance(item, dict) or item.get("status") not in ("initial", "changed", "unchanged", "failed")
                or type(item.get("checked_at")) is not int or not 0 < item["checked_at"] < epoch):
            raise ValueError("invalid check or outdated run")
        if item["status"] == "failed" and item.keys() == {"status", "checked_at"}:
            continue
        if (not isinstance(item.get("content_sha256"), str)
                or not re.fullmatch(r"[a-f0-9]{64}", item["content_sha256"])
                or not all(type(item.get(k)) is int for k in ("verified_at", "route_count", "occurrence_count"))
                or not 0 < item["verified_at"] <= item["checked_at"]
                or not 1 <= item["route_count"] <= MAX_ROUTES
                or not 0 <= item["occurrence_count"] <= MAX_OCCURRENCES):
            raise ValueError("invalid check metrics")
        if "changed_at" in item and (type(item["changed_at"]) is not int
                                     or not 0 < item["changed_at"] <= item["verified_at"]):
            raise ValueError("invalid change time")
        previous[city] = {key: item[key] for key in
                          ("content_sha256", "verified_at", "route_count", "occurrence_count")}
        if "changed_at" in item:
            previous[city]["changed_at"] = item["changed_at"]
        elif item["status"] in ("initial", "changed") and item["verified_at"] == item["checked_at"]:
            previous[city]["changed_at"] = item["verified_at"]
        if retry_failed:
            failed = item["status"] == "failed"
            allowed = {"content_sha256", "verified_at", "route_count", "occurrence_count", "checked_at", "status"}
            if "changed_at" in item:
                allowed.add("changed_at")
            if (item.keys() != allowed
                    or failed != (item["verified_at"] < item["checked_at"])):
                raise ValueError("inconsistent retry baseline")
            if not failed:
                retained[city] = item
    return previous, retained


def check_only(root, folder, epoch, source, retry_failed=False):
    old, retained = previous_aggregates(root / "checks.json", epoch, retry_failed)
    latest, changes, errors = old.copy(), set(), {}
    for city in NAMESPACES:
        if city in retained:
            continue
        try:
            data = source(city)
            entry = write_snapshot(folder, city, data, epoch)
            if read_previous(folder / f"{city}.sqlite", city, entry) != data:
                raise ValueError("snapshot round-trip mismatch")
            if city in old:
                baseline = old[city]
                if (entry["route_count"] < 0.8 * baseline["route_count"]
                        or entry["occurrence_count"] < 0.8 * baseline["occurrence_count"]):
                    raise ValueError("unexpected decline")
                if entry["content_sha256"] != baseline["content_sha256"]:
                    changes.add(city)
            latest[city] = {key: entry[key] for key in
                            ("content_sha256", "verified_at", "route_count", "occurrence_count")}
            if city not in old or city in changes:
                latest[city]["changed_at"] = epoch
            elif "changed_at" in old[city]:
                latest[city]["changed_at"] = old[city]["changed_at"]
        except Exception as exc:
            errors[city] = error_category(exc)
    mode = "retry-failed (not a full collection; no release)" if retry_failed else "collection only (no release)"
    checks = report_checks(old, latest, changes, errors, epoch, mode, retained, aggregate=True)
    if len(retained) == len(NAMESPACES):
        return 0
    for city, metrics in latest.items():
        if city not in retained:
            checks[city].update(metrics)
    commit_json(root, "checks.json", {"schema_version": 1, "checks": checks}, tag(epoch))
    return int(bool(errors))


def report_checks(old, latest, changes, errors, epoch, mode, retained=None, aggregate=False):
    checks = {}
    lines = [f"### Catalog comparison: {mode}", "",
             "| City | Status | Routes | Occurrences | Error |", "|---|---|---:|---:|---|"]
    for city in NAMESPACES:
        if retained and city in retained:
            entry = retained[city]
            checks[city] = entry
            lines.append(f"| {city} | retained (checked_at={entry['checked_at']}, verified_at={entry['verified_at']}) "
                         f"| {entry['route_count']} | {entry['occurrence_count']} | - |")
            continue
        if city in errors:
            status = "failed"
        elif city not in old:
            status = "initial"
        elif city in changes:
            status = "changed"
        else:
            status = "unchanged"
        checks[city] = {"status": status, "checked_at": epoch}
        entry = {} if city in errors else latest[city]
        routes, stops = entry.get("route_count", "-"), entry.get("occurrence_count", "-")
        lines.append(f"| {city} | {status} | {routes} | {stops} | {errors.get(city, '-')} |")
    if aggregate:
        kst = timezone(timedelta(hours=9))
        def time_kst(value):
            return datetime.fromtimestamp(value, kst).strftime("%Y-%m-%d %H:%M:%S KST") if value else "unknown"
        lines.extend(["", "Collection run start times (KST), not provider effective dates or completion times.", "",
                      "| City | First seen or last content change | Last successful run | Last check |",
                      "|---|---|---|---|"])
        for city in NAMESPACES:
            entry = (retained or {}).get(city, latest.get(city, {}))
            changed_at = entry.get("changed_at", old.get(city, {}).get("changed_at"))
            lines.append(f"| {city} | {time_kst(changed_at)} | "
                         f"{time_kst(entry.get('verified_at'))} | {time_kst(checks[city]['checked_at'])} |")
    report = "\n".join(lines)
    print(report)
    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as stream:
            print(report, file=stream)
    return checks


def publish(root, folder, manifest, changes, epoch):
    version = tag(epoch)
    paths = []
    if changes:
        assets = [str(folder / f"{city}.sqlite") for city in sorted(changes)]
        run(root, "gh", "release", "create", version, *assets, "--repo", REPO,
            "--target", os.getenv("GITHUB_SHA", "main"), "--title", version,
            "--notes", "Static bus catalog v1: " + ", ".join(sorted(changes)) + "\n\n" + ATTRIBUTION)
        history = root / "history"
        history.mkdir(exist_ok=True)
        filename = f"history/{version}.json"
        with (root / filename).open("xb") as stream:
            stream.write(json_bytes(changes))
        paths.append(filename)
    commit_json(root, "latest.json", manifest, version, *paths)


def commit_json(root, name, manifest, version, *extra):
    paths = [name, *extra]
    temp = root / (name + ".tmp")
    with temp.open("xb") as stream:
        stream.write(json_bytes(manifest))
    temp.replace(root / name)
    run(root, "git", "add", "--", *paths)
    run(root, "git", "-c", "user.name=github-actions[bot]", "-c",
        "user.email=41898282+github-actions[bot]@users.noreply.github.com",
        "commit", "--only", "-m", "Verify catalogs " + version, "--", *paths)
    run(root, "git", "push", "origin", "HEAD:refs/heads/main")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--publish", dest="mode", action="store_const", const="publish")
    modes.add_argument("--check", dest="mode", action="store_const", const="check",
                       help="record aggregate checks only")
    modes.add_argument("--retry-failed", dest="mode", action="store_const", const="retry-failed",
                       help="manually retry failed aggregate checks only")
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    if args.mode and not (allowed(args.mode) and (root / ".git").is_dir()):
        parser.error(args.mode + " disabled")
    client = Client()
    key = os.environ.pop("TAGO_SERVICE_KEY", "").strip()
    epoch = int(time.time())
    with closing(client), TemporaryDirectory() as tmp:
        folder = Path(tmp)
        previous = folder / "previous"
        previous.mkdir()

        def source(city):
            if city in BIS:
                if os.getenv(f"BIS_{city.upper()}_ENABLED") != "true":
                    raise PermissionError("BIS access disabled")
            elif not key:
                raise PermissionError("TAGO key not configured")
            print(f"{city}: collecting {'BIS' if city in BIS else 'TAGO'}", flush=True)
            try:
                data = collect(city, client) if city in BIS else collect(city, client, key)
            except Exception as exc:
                print(f"{city}: {error_category(exc)}", flush=True)
                raise
            finally:
                if city in TAGO:
                    print(f"{city}: transport {client.tago_diagnostic(city)}", flush=True)
            print(f"{city}: fetched {len(data.routes)} routes", flush=True)
            return data

        if args.mode in ("check", "retry-failed"):
            return check_only(root, folder, epoch, source, retry_failed=args.mode == "retry-failed")

        pointer = json.loads((root / "latest.json").read_bytes())
        old = pointer["cities"]
        if pointer["schema_version"] != 1 or not isinstance(old, dict) or not old.keys() <= NAMESPACES.keys():
            raise ValueError("bad manifest")

        def download(city, entry):
            filename = f"{city}.sqlite"
            run(root, "gh", "release", "download", entry["tag"], "--repo", REPO,
                "--pattern", filename, "--dir", str(previous))
            return previous / filename

        latest, changes, errors = prepare(old, folder, epoch, source, download)
        blocked = not old and bool(errors)
        mode = "publish" if args.mode == "publish" else "smoke (no publication)"
        if args.mode == "publish" and blocked:
            mode = "initial publication blocked (requires all six cities)"
        checks = report_checks(old, latest, changes, errors, epoch, mode)
        if args.mode == "publish" and not blocked:
            manifest = {"schema_version": 1, "cities": latest, "checks": checks}
            publish(root, folder, manifest, changes, epoch)
        return int(bool(errors))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        raise SystemExit("Delivery failed: " + error_category(exc)) from None
