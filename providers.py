"""Sequential BIS and TAGO static route/stop collection only."""

import json
import math
import re
import socket
import ssl
import time
from contextlib import contextmanager
from datetime import timezone
from email.utils import parsedate_to_datetime
from enum import Enum
from http.client import HTTPException, HTTPSConnection
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from catalog import Catalog, MAX_ROUTES, Route, Stop

BIS = {"gangneung": "https://bis.gn.go.kr", "samcheok": "https://samcheokbis.busrang.com/bis",
       "sokcho": "https://bis.sokcho.go.kr"}
TAGO = {"wonju": "32020", "taebaek": "32050", "chuncheon": "32010"}
TAGO_BASE = "https://apis.data.go.kr/1613000/BusRouteInfoInqireService/"
TAGO_ROUTES = TAGO_BASE + "getRouteNoList"
TAGO_STOPS = TAGO_BASE + "getRouteAcctoThrghSttnList"

_Reason = Enum("_Reason", "HTTP403 HTTP429 HTTP4xx HTTP5xx HTTPError TLSVerification TLSFailure "
                         "Timeout DNS Network NonJSON TAGO04 TAGO99 TAGOQuota TAGOAccess "
                         "TAGOPortal TAGORejected InvalidPayload")
_Limit = Enum("_Limit", "PageLimit RouteLimit RosterLimit CityBudget")


def error_diagnostic(exc) -> str | None:
    """Emit only a fixed category and optional completed/total route counts."""
    reason = getattr(exc, "_provider_reason", None)
    if not isinstance(reason, _Reason):
        return None
    limit = getattr(exc, "_tago_limit", None)
    suffix = f" [{limit.name}]" if isinstance(limit, _Limit) else ""
    progress = getattr(exc, "_provider_progress", None)
    if (type(progress) is not tuple or len(progress) != 2
            or not all(type(n) is int for n in progress)
            or not 0 <= progress[0] <= progress[1] <= MAX_ROUTES):
        return reason.name + suffix
    done, total = progress
    return f"{reason.name} ({'stops' if total else 'list'} {done}/{total}){suffix}"


def _mark(exc, reason):
    exc._provider_reason = reason
    return exc


def _http_reason(status):
    if status == 403:
        return _Reason.HTTP403
    if status == 429:
        return _Reason.HTTP429
    if 400 <= status < 500:
        return _Reason.HTTP4xx
    if 500 <= status < 600:
        return _Reason.HTTP5xx
    return _Reason.HTTPError


def _tago_reason(code, portal=False):
    if code in ("22", "23", 22, 23):
        return _Reason.TAGOQuota
    if code in ("20", "30", "31", "32", "33", 20, 30, 31, 32, 33):
        return _Reason.TAGOAccess
    if portal:
        return _Reason.TAGOPortal
    if code in ("99", 99):
        return _Reason.TAGO99
    return _Reason.TAGO04 if code == "04" else _Reason.TAGORejected


class TagoStopError99(ValueError):
    """A stop page still failed after the allowed recovery attempts."""


class TLSFailure(OSError):
    """Non-retryable TLS failure, sanitized for delivery diagnostics."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def retry_after(value, now):
    value = value.strip()
    if re.fullmatch(r"[0-9]+", value):
        return max(10, float(value))
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return max(10, date.timestamp() - now)
    except (ValueError, TypeError, OverflowError, OSError):
        return 60


class Client:
    """One instance shared across all cities, pages and retries."""

    def __init__(self, send=None, clock=time.monotonic, sleep=time.sleep, wall_clock=time.time):
        self._open = build_opener(NoRedirect()).open
        self.send = send or self._send
        self._tago = None
        self.clock, self.sleep = clock, sleep
        self.wall_clock = wall_clock
        self.ready = 0
        self.host_ready = {}
        self.city_retries = {}
        self.route_retries = {}
        self.valid_stop_pages = {code: set() for code in TAGO.values()}

    def close(self):
        if self._tago is not None:
            self._tago.close()
            self._tago = None

    @contextmanager
    def _send(self, request, timeout):
        # Keep one verified connection for serial TAGO requests; never follow redirects.
        if not request.full_url.startswith(TAGO_BASE):
            with self._open(request, timeout=timeout) as response:
                yield response
            return
        if self._tago is None:
            self._tago = HTTPSConnection("apis.data.go.kr", timeout=timeout)
        try:
            self._tago.request("GET", request.selector, headers=dict(request.header_items()))
            with self._tago.getresponse() as response:
                if response.status != 200:
                    raise HTTPError("", response.status, "TAGO HTTP error", response.headers, response)
                yield response
        except Exception:
            self.close()
            raise

    def __call__(self, url, params, headers):
        host = urlsplit(url).hostname
        if self.host_ready.get(host, 0) > self.clock():
            raise _mark(OSError("host rate limited"), _Reason.HTTP429)
        request = Request(url + ("?" + urlencode(params) if params else ""), headers=headers)
        retry_at = 0
        for attempt in range(3):
            self.sleep(max(0, max(self.ready, retry_at, self.host_ready.get(host, 0)) - self.clock()))
            self.ready = self.clock() + 0.5
            try:
                with self.send(request, timeout=20) as response:
                    if response.status != 200:
                        raise _mark(ValueError("unexpected HTTP status"), _http_reason(response.status))
                    body = response.read(8_000_001)
                if len(body) > 8_000_000:
                    raise ValueError("oversize response")
                try:
                    result = json.loads(body)
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    last = _Reason.NonJSON
                    if url.startswith(TAGO_BASE) and b"<OpenAPI_ServiceResponse" in body[:8192]:
                        code = re.search(rb"<returnReasonCode>\s*([0-9]{1,4})\s*</returnReasonCode>", body[:8192])
                        last = _tago_reason(code[1].decode() if code else None, portal=True)
                    raise _mark(exc, last)
                if not isinstance(result, dict):
                    raise ValueError("invalid response")
                # TAGO can signal temporary service errors even on HTTP 200.
                if "OpenAPI_ServiceResponse" in result:
                    return result
                code = result.get("response", {}).get("header", {}).get("resultCode")
                if url in (TAGO_ROUTES, TAGO_STOPS) and code in ("99", 99):
                    city = params.get("cityCode")
                    if city not in TAGO.values() or (url == TAGO_ROUTES and "routeId" in params):
                        return result
                    # The roster shares the city's budget but has its own two retries across pages.
                    route = (city, params.get("routeId"))
                    used = self.route_retries.get(route, 0)
                    total = self.city_retries.get(city, 0)
                    if url == TAGO_STOPS and not route[1]:
                        return result
                    budget = min(32, 8 + len(self.valid_stop_pages[city]) // 8)
                    if attempt == 2 or used >= 2 or total >= budget:
                        error = TagoStopError99() if url == TAGO_STOPS else ValueError("TAGO error")
                        if attempt == 2:
                            error._tago_limit = _Limit.PageLimit
                        elif used >= 2:
                            error._tago_limit = _Limit.RouteLimit if route[1] else _Limit.RosterLimit
                        else:
                            error._tago_limit = _Limit.CityBudget
                        raise _mark(error, _Reason.TAGO99)
                    self.route_retries[route] = used + 1
                    self.city_retries[city] = total + 1
                    retry_at = self.clock() + 2 ** used
                    continue
                if code != "04":
                    return result
                last = _Reason.TAGO04
            except HTTPError as exc:
                exc.close()
                last = _http_reason(exc.code)
                if exc.code == 429:
                    delay = retry_after(exc.headers.get("Retry-After", ""), self.wall_clock())
                    self.host_ready[host] = self.clock() + delay
                    if delay > 60:
                        raise _mark(OSError("host rate limited"), last) from None
                elif exc.code not in {408, 500, 502, 503, 504}:
                    raise _mark(exc, last)
            except (OSError, HTTPException) as exc:
                reason = exc.reason if isinstance(exc, URLError) else exc
                if isinstance(reason, ssl.SSLError):
                    last = (_Reason.TLSVerification if isinstance(reason, ssl.SSLCertVerificationError)
                            else _Reason.TLSFailure)
                    raise _mark(TLSFailure("TLS connection failed"), last) from None
                last = (_Reason.Timeout if isinstance(reason, TimeoutError) else
                        _Reason.DNS if isinstance(reason, socket.gaierror) else _Reason.Network)
            retry_at = self.clock() + 2 ** attempt
        raise _mark(OSError("retry limit"), last)


def field(row, *keys):
    for key in keys:
        x = row.get(key)
        if type(x) in (str, int, float):
            return str(x) or None
    return None


def display(row, *keys):
    return (field(row, *keys) or "").strip() or None


def integer(row, *keys, default=None):
    for key in keys:
        value = field(row, key)
        if value and re.fullmatch(r"[+-]?[0-9]+", value):
            return int(value)
    return default


def coordinate(row, bis=False):
    def number(keys):
        for key in keys:
            try:
                x = float(field(row, key) or "")
                if math.isfinite(x):
                    return x
            except ValueError:
                continue
        return None

    lat = ["gpslati", "gpslatitude"]
    lon = ["gpslong", "gpslongitude"]
    if bis:
        lat = ["coordnatesy", "vertexY", "GPSY", "gpsY", *lat, "latitude"]
        lon = ["coordnatesx", "vertexX", "GPSX", "gpsX", *lon, "longitude"]
    y, x = number(lat), number(lon)
    if y is None or x is None or abs(y) > 90 or abs(x) > 180 or (bis and y == x == 0):
        return None, None
    return y, x


def rows(items):
    if not isinstance(items, list) or any(not isinstance(x, dict) for x in items):
        raise ValueError("missing rows")
    return items


def bis_rows(city, fetch, route=None):
    base = BIS[city]
    path = "/search/route"
    params = {}
    if route is not None:
        path = ("/sokcho" if city == "sokcho" else "") + path + "/map"
        params["routeId"] = route
    if city == "gangneung":
        params["keyword"] = ""
        if route is None:
            params["searchBy"] = "route"
    obj = fetch(base + path, params, {
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Referer": base + "/search", "X-Requested-With": "XMLHttpRequest",
        "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                      "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1",
    })
    key = "stationList" if route is not None and "stationList" in obj else "list"
    values = rows(obj.get(key))
    if "totalCount" in obj and integer(obj, "totalCount") != len(values):
        raise ValueError("partial BIS response")
    if route and "routeId" in obj and field(obj, "routeId") != route:
        raise ValueError("wrong BIS route")
    return values


def bis_routes(city, items):
    seen = {}
    for row in items:
        rid = field(row, "routeId", "routeid", "ROUTEID")
        number = display(row, "routeNm", "routeName", "routeno", "SNAME")
        if not rid or not number:
            raise ValueError("bad BIS route")
        canonical = {k: v for k, v in row.items() if k not in ("companyNm", "companyNmEn")}
        if rid in seen:
            if city != "samcheok" or seen[rid] != canonical:
                raise ValueError("ambiguous route")
            continue
        seen[rid] = canonical
        yield Route(rid, number, display(row, "routeName", "routeNm", "routeno"),
                    display(row, "stStaNm", "startnodenm", "START_ROUTE", "startName"),
                    display(row, "edStaNm", "endnodenm", "END_ROUTE", "endName"))


def bis_stops(city, route, items):
    for i, row in enumerate(items, 1):
        if any(row.get(k) is not None and field(row, k) != route for k in ("routeid", "routeId", "ROUTEID")):
            raise ValueError("wrong BIS route")
        name = display(row, "stationNm", "stationName", "nodenm", "nodeNm")
        if name is None:
            raise ValueError("unnamed BIS stop")
        order = integer(row, "stationOrder", "nodeord", "seq", default=i)
        if city == "gangneung" and integer(row, "stationOrder") == 0:
            order = integer(row, "seq", default=i)
        sid = field(row, "stationId2", "stationId", "nodeid", "nodeId")
        yield Stop(route, max(0 if city == "gangneung" else 1, order), sid, name,
                   *coordinate(row, bis=True))


def tago_rows(city, fetch, key, route=None):
    if not key:
        raise ValueError("no service key")
    url = TAGO_ROUTES if route is None else TAGO_STOPS
    params = dict(serviceKey=key, _type="json", cityCode=TAGO[city], numOfRows=300)
    if route is not None:
        params["routeId"] = route
    result = []
    total = None
    for n in range(1, 21):
        obj = fetch(url, dict(params, pageNo=n), {"Accept": "application/json"})
        response = obj.get("response", {})
        if "OpenAPI_ServiceResponse" in obj:
            portal = obj["OpenAPI_ServiceResponse"]
            header = portal.get("cmmMsgHeader") if isinstance(portal, dict) else None
            code = header.get("returnReasonCode") if isinstance(header, dict) else None
            raise _mark(ValueError("TAGO error"), _tago_reason(code, portal=True))
        code = response.get("header", {}).get("resultCode")
        if code not in ("00", "0000"):
            raise _mark(ValueError("TAGO error"), _tago_reason(code))
        body = response.get("body")
        if not isinstance(body, dict) or integer(body, "pageNo") != n or integer(body, "numOfRows") != 300:
            raise ValueError("missing page")
        count = integer(body, "totalCount")
        if count is None or not 0 <= count <= 6000 or (total is not None and count != total):
            raise ValueError("invalid total")
        total = count
        items = body.get("items")
        if isinstance(items, dict) and "item" in items:
            items = items["item"]
            if isinstance(items, dict):
                items = [items]
        if total == 0 and items in (None, "", {}):
            items = []
        chunk = rows(items)
        if len(chunk) != min(300, total - len(result)):
            raise ValueError("incomplete page")
        if route and isinstance(fetch, Client):
            # Only complete, validated stop pages earn credit. Saturate after 24 increments.
            pages = fetch.valid_stop_pages[TAGO[city]]
            if len(pages) < 24 * 8:
                pages.add((route, n))
        result.extend(chunk)
        if len(result) == total:
            return result
    raise ValueError("too many pages")


def tago_routes(city, items):
    for row in items:
        rid = field(row, "routeid", "routeId")
        number = field(row, "routeno", "routeNo")
        if not rid or (not number and city != "wonju"):
            raise ValueError("bad TAGO route")
        yield Route(rid, number or "", display(row, "routenm", "routeNm", "routeName"),
                    display(row, "startnodenm", "startNodeNm"), display(row, "endnodenm", "endNodeNm"))


def tago_stops(city, route, items):
    result = []
    for i, row in enumerate(items):
        if any(row.get(k) is not None and row[k] != route for k in ("routeid", "routeId")):
            raise ValueError("wrong TAGO route")
        sid = field(row, "nodeid", "nodeId")
        name = display(row, "nodenm", "nodeName")
        if name is None and not (city == "wonju" and sid):
            raise ValueError("unnamed TAGO stop")
        sequence = max(0, integer(row, "nodeord", "nodeOrd", default=i))
        direction = field(row, "updowncd") if city == "wonju" else None
        variant = f"{route}#updown={direction}" if direction else route
        result.append(Stop(variant, sequence, sid, name or "", *coordinate(row)))
    if city == "wonju":
        result.sort(key=lambda stop: stop.sequence)
    return result


def _bis_route_order(route):
    # BIS list order varies across requests. Compare digit runs numerically (2-3 before 2-10).
    parts = re.split(r"([0-9]+)", route.number.casefold())
    return tuple(int(part) if i % 2 else part for i, part in enumerate(parts)), route.id


def collect(city, fetch, key=None):
    total = 0
    stops = {}
    try:
        if city in BIS:
            roster = list(bis_routes(city, bis_rows(city, fetch)))
        else:
            roster = list(tago_routes(city, tago_rows(city, fetch, key)))
        if not roster or len({r.id for r in roster}) != len(roster):
            raise ValueError("empty or duplicate roster")
        if city in BIS:
            roster.sort(key=_bis_route_order)
        total = len(roster)
        for r in roster:
            if city in BIS:
                items = list(bis_stops(city, r.id, bis_rows(city, fetch, r.id)))
            else:
                items = tago_stops(city, r.id, tago_rows(city, fetch, key, r.id))
            if len({(s.variant, s.sequence) for s in items}) != len(items):
                raise ValueError("duplicate stop position")
            stops[r.id] = items
    except (ValueError, OSError, TypeError, AttributeError) as exc:
        if not hasattr(exc, "_provider_reason"):
            _mark(exc, _Reason.Network if isinstance(exc, OSError) else _Reason.InvalidPayload)
        exc._provider_progress = (len(stops), total)
        raise
    return Catalog(roster, stops)
