"""Live dry run by default. Only the dedicated Actions repository may publish."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import time

from catalog import (Catalog, MAX_BYTES, MAX_OCCURRENCES, MAX_ROUTES, NAMESPACES,
                     diff, json_bytes, read_previous, tag, write_snapshot)
from providers import BIS, Client, collect

REPO = "Junhyuk/gangwon-bus-data"


def allowed():
    event = os.getenv("GITHUB_EVENT_NAME")
    requested = event == "schedule" or (event == "workflow_dispatch" and os.getenv("CATALOG_MODE") == "publish")
    return (requested and os.getenv("GITHUB_ACTIONS") == "true" and os.getenv("GITHUB_REPOSITORY") == REPO
            and os.getenv("GITHUB_REF") == "refs/heads/main"
            and os.getenv("CATALOG_RELEASE_ENABLED") == "true")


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
            errors[city] = type(exc).__name__
    return latest, changes, errors


def run(root, *args):
    subprocess.run(list(args), cwd=root, check=True, capture_output=True, timeout=180)


def report_checks(old, latest, changes, errors, epoch, mode):
    checks = {}
    lines = [f"### Catalog comparison: {mode}", "",
             "| City | Status | Routes | Occurrences | Error |", "|---|---|---:|---:|---|"]
    for city in NAMESPACES:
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
    report = "\n".join(lines)
    print(report)
    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as stream:
            print(report, file=stream)
    return checks


def publish(root, folder, manifest, changes, epoch):
    version = tag(epoch)
    paths = ["latest.json"]
    if changes:
        assets = [str(folder / f"{city}.sqlite") for city in sorted(changes)]
        run(root, "gh", "release", "create", version, *assets, "--repo", REPO,
            "--target", os.getenv("GITHUB_SHA", "main"), "--title", version,
            "--notes", "Static bus catalog v1: " + ", ".join(sorted(changes)))
        history = root / "history"
        history.mkdir(exist_ok=True)
        filename = f"history/{version}.json"
        with (root / filename).open("xb") as stream:
            stream.write(json_bytes(changes))
        paths.append(filename)
    temp = root / "latest.json.tmp"
    with temp.open("xb") as stream:
        stream.write(json_bytes(manifest))
    temp.replace(root / "latest.json")
    run(root, "git", "add", "--", *paths)
    run(root, "git", "-c", "user.name=github-actions[bot]", "-c",
        "user.email=41898282+github-actions[bot]@users.noreply.github.com",
        "commit", "--only", "-m", "Verify catalogs " + version, "--", *paths)
    run(root, "git", "push", "origin", "HEAD:refs/heads/main")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    if args.publish and not (allowed() and (root / ".git").is_dir()):
        parser.error("publication disabled")
    pointer = json.loads((root / "latest.json").read_bytes())
    old = pointer["cities"]
    if pointer["schema_version"] != 1 or not isinstance(old, dict) or not old.keys() <= NAMESPACES.keys():
        raise ValueError("bad manifest")
    client = Client()
    key = os.environ.pop("TAGO_SERVICE_KEY", "").strip()
    epoch = int(time.time())
    with TemporaryDirectory() as tmp:
        folder = Path(tmp)
        previous = folder / "previous"
        previous.mkdir()

        def source(city):
            if city in BIS:
                if os.getenv(f"BIS_{city.upper()}_ENABLED") != "true":
                    raise PermissionError("BIS access disabled")
                return collect(city, client)
            if not key:
                raise PermissionError("TAGO key not configured")
            return collect(city, client, key)

        def download(city, entry):
            filename = f"{city}.sqlite"
            run(root, "gh", "release", "download", entry["tag"], "--repo", REPO,
                "--pattern", filename, "--dir", str(previous))
            return previous / filename

        latest, changes, errors = prepare(old, folder, epoch, source, download)
        blocked = not old and bool(errors)
        mode = "publish" if args.publish else "smoke (no publication)"
        if args.publish and blocked:
            mode = "initial publication blocked (requires all six cities)"
        checks = report_checks(old, latest, changes, errors, epoch, mode)
        if args.publish and not blocked:
            manifest = {"schema_version": 1, "cities": latest, "checks": checks}
            publish(root, folder, manifest, changes, epoch)
        return int(bool(errors))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        raise SystemExit("Delivery failed: " + type(exc).__name__) from None
