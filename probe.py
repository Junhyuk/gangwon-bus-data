"""Read-only, manual Actions diagnostic. Never a full collection."""

import os
from contextlib import closing

from catalog import Catalog, NAMESPACES, validate
from delivery import REPO, error_category
from providers import BIS, Client, bis_routes, bis_rows, bis_stops, tago_routes, tago_rows, tago_stops


class PageLimit(ValueError):
    """Do not fetch a second page during a probe."""


def sample(city, client, key):
    enabled = os.getenv(f"BIS_{city.upper()}_ENABLED") == "true" if city in BIS else bool(key)
    if not enabled:
        return "skipped", "-", "-", "-", "PermissionError"

    def first_page(url, params, headers):
        if params["pageNo"] != 1:
            raise PageLimit()
        return client(url, params, headers)

    stage, count = "list", "-"
    try:
        if city in BIS:
            routes = list(bis_routes(city, bis_rows(city, client)))
        else:
            routes = list(tago_routes(city, tago_rows(city, first_page, key)))
        validate(Catalog(routes, {route.id: [] for route in routes}))
        stage, count = "stops", len(routes)
        rid = routes[0].id
        if city in BIS:
            stops = list(bis_stops(city, rid, bis_rows(city, client, rid)))
        else:
            stops = tago_stops(city, rid, tago_rows(city, first_page, key, rid))
        validate(Catalog(routes[:1], {rid: stops}))
        return "sampled", stage, count, len(stops), "-"
    except PageLimit:
        reason = "PageLimit"
    except Exception as exc:
        reason = error_category(exc)
        if reason == "ValueError":
            reason = "InvalidPayload"
    return "failed", stage, count, "-", reason


def main():
    if not (os.getenv("GITHUB_ACTIONS") == "true" and os.getenv("GITHUB_REPOSITORY") == REPO
            and os.getenv("GITHUB_REF") == "refs/heads/main"
            and os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch"
            and os.getenv("CATALOG_MODE") == "probe" and os.getenv("CATALOG_COLLECTION_ENABLED") == "true"):
        print("Manual probe disabled")
        return 2
    client = Client()
    key = os.environ.pop("TAGO_SERVICE_KEY", "").strip()
    lines = ["### Read-only probe: first route only, not a full collection", "",
             "| City | Result | Stage | Routes | First route stops | Error |",
             "|---|---|---|---:|---:|---|"]
    incomplete = False
    with closing(client):
        for city in NAMESPACES:
            status, stage, count, stops, reason = sample(city, client, key)
            lines.append(f"| {city} | {status} | {stage} | {count} | {stops} | {reason} |")
            incomplete |= status != "sampled"
    report = "\n".join(lines)
    print(report)
    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as stream:
            print(report, file=stream)
    return int(incomplete)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        raise SystemExit("Probe failed: " + error_category(exc)) from None
