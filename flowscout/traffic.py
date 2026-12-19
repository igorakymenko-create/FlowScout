"""`flowscout traffic`: a `flowscout-heat/1` file read from a trace backend, whose counts and header are true by
construction. What it cannot establish it does not write: no file at all.

Rules (ROADMAP, plan item 18):
- ONE REQUEST, ONE COUNT. Full traces (the trace API returns a trace whole) show which instrumentation libraries make
  only NESTED server spans of the service (under another server span of it); the metrics count server spans without
  those libraries. TraceQL's structural operators are NOT used: on a long trace stored in parts they miss parents and
  count children as outer. A library that is outer in one place and nested in another cannot be told apart by a
  metric: refused. A library the sample did not see is counted, so the gateway check is on unless switched off;
- the route is that span's `http.route`; without one, its path is normalised (`normalize_api_path`) and folded into a
  route template the service reports on any of its spans, else written as a `path` row;
- counts are instant metric queries over pieces of at most 24 h: they add up exactly (a sum of `query_range` points
  does not, each takes in a step at its edge);
- refused: a period that ended less than the settle time ago (SETTLE_S, --settle), a minute with no server span (Tempo answers 200 and nothing outside its data AND with a damaged store), a
  sample too small to learn the libraries from, a sampled trace holding one span twice, a partial answer, no gateway
  to check against (none, or several services call it), a route that differs from the gateway's count. Browser
  telemetry (`otel.CLIENT_SDK_LANGUAGES`) is never taken for the gateway.

- `attribute = nil` in Tempo's metrics can silently lose spans (3.0.0: `db.system = nil` gave 2 or 3 of 441). The route
  split uses `http.route = nil`, so in every piece the requests with a route and without one must add up to all of
  them, counted with no such condition; else no file.

Tempo only. The credential is read from the environment variable the config NAMES and goes only into the request
header: not into the file, not into a message.
"""
from __future__ import annotations

import json
import math
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import build_info, otel
from .api_calls import normalize_api_path
from .heat import FORMAT, _template_segments, match_literals, parse_time

MAX_PIECE_S = 24 * 3600          # Tempo's default limit of one metrics query
SERIES_LIMIT = 1000              # Tempo's default max series: an answer this long may be cut
DEFAULT_PAD_S = 10
DEFAULT_TOLERANCE = 0.02
TOLERANCE_FLOOR = 2              # requests: a request may cross the edge of a piece between gateway and service
SAMPLE_SLICES, SAMPLE_PER_SLICE = 6, 20
# Below this the libraries of the service are not known well enough: one making 10 % of the requests is missed by 30
# traces with a probability of about 4 % (0.9 ** 30), and what is missed counts as outer.
MIN_TRACES, MIN_SERVER_SPANS = 30, 100
# Spans reach the backend after the request: a period that has just ended is counted short, and the gateway lags the same
# way, so its check cannot see it.
SETTLE_S = 120
NOT_CHECKED = "NOT CHECKED AGAINST A GATEWAY: requests may be counted twice"
TIMEOUT_S = 180.0

COUNTING_RULE = ("server spans of the service, without the instrumentation libraries that only make server spans nested "
                 "in another server span of it (learnt from full traces); route from http.route (a trailing /index "
                 "removed), else the path normalised and folded into a route the service reports")


class TrafficError(Exception):
    """Why no file was written."""


class SeriesLimit(TrafficError):
    """A grouped answer as long as the backend's limit: it may be cut."""


@dataclass
class Window:
    start: int
    end: int
    reason: str


@dataclass
class Options:
    service: str
    start: int
    end: int
    traffic: str
    windows: list = field(default_factory=list)
    pad_s: int = DEFAULT_PAD_S
    check_against: str = ""             # "" = found in the sampled traces
    no_gateway_check: bool = False
    tolerance: float = DEFAULT_TOLERANCE
    allow_idle: bool = False
    sampled: object = "unknown"
    settle_s: int = SETTLE_S
    kinds: tuple = ()                   # besides the routes: traffic_components.KINDS
    sessions: bool = False              # route frequency from sessions (traffic_sessions): needs routes_from
    routes_from: tuple = ()             # crawl/handoff directories whose routes are counted
    session_attribute: str = "session.id"
    max_gap: float | None = None        # seconds allowed between two calls of one walk (None: no bound)
    merge_s: float = 1.0                # identical GETs of one session this close are one action (0: never merge)


def iso(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def epoch(text: str, up: bool = False) -> int:
    """Whole seconds of an ISO-8601 time; `up` rounds the fraction up (the end of a window)."""
    when = parse_time(text)
    if when is None:
        raise TrafficError(f"{text!r} is not an ISO-8601 time")
    return math.ceil(when.timestamp()) if up else math.floor(when.timestamp())


def run_windows(run_dir) -> list[Window]:
    """The time FlowScout was at work according to one run directory (flows.json and / or rerun.json)."""
    out = []
    for name in ("flows.json", "rerun.json"):
        path = Path(run_dir) / name
        if not path.is_file():
            continue
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise TrafficError(f"cannot read {name} in {Path(run_dir).name}: {type(exc).__name__}") from exc
        start, end = doc.get("started_at"), doc.get("finished_at")
        if not start or not end:
            raise TrafficError(f"{name} in {Path(run_dir).name} does not say when the run started and finished: its "
                               "requests cannot be excluded")
        out.append(Window(epoch(start), epoch(end, up=True), "FlowScout run"))
    if not out:
        raise TrafficError(f"{Path(run_dir).name} holds no flows.json and no rerun.json")
    return out


def cut(start: int, end: int, windows: list[Window], pad_s: int) -> tuple[list, list, list]:
    """(pieces to count, windows applied, windows outside the period). Applied windows are padded, clipped to the
    period and merged."""
    inside, outside = [], []
    for w in windows:
        a, b = max(start, w.start - pad_s), min(end, w.end + pad_s)
        (inside if a < b else outside).append(Window(a, b, w.reason) if a < b else w)
    merged: list[Window] = []
    for w in sorted(inside, key=lambda w: (w.start, w.end)):
        if merged and w.start <= merged[-1].end:
            last = merged[-1]
            reasons = sorted(set(last.reason.split(", ")) | set(w.reason.split(", ")))
            merged[-1] = Window(last.start, max(last.end, w.end), ", ".join(reasons))
        else:
            merged.append(w)
    pieces, at = [], start
    for w in merged:
        if w.start > at:
            pieces.append((at, w.start))
        at = max(at, w.end)
    if at < end:
        pieces.append((at, end))
    split = [(a, min(a + MAX_PIECE_S, b)) for first, b in pieces for a in range(first, b, MAX_PIECE_S)]
    return split, merged, outside


def _quoted(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def selector(service: str, *extra: str) -> str:
    return "{" + " && ".join(["resource.service.name=" + _quoted(service), "kind=server", *[e for e in extra if e]]) + "}"


def _label_value(label: dict) -> str:
    value = label.get("value") or {}
    text = str(next(iter(value.values()), ""))
    return "" if text == "nil" else text


class Tempo:
    """The few things asked of Tempo. `get(path, params) -> dict` is replaceable (tests)."""

    def __init__(self, cfg: otel.BackendConfig, get=None):
        self.cfg = cfg
        self._get = get or self._http

    def _http(self, path: str, params: dict) -> dict:
        url = f"{self.cfg.url}{path}" + ("?" + urllib.parse.urlencode(params) if params else "")
        request = urllib.request.Request(url, headers=otel._headers(self.cfg))
        try:
            with otel._open(request, TIMEOUT_S) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:200].strip()
            raise TrafficError(f"the backend answered {exc.code} to {path}: {body}") from exc
        except otel.OtelBackendError as exc:
            raise TrafficError(str(exc)) from exc
        except (OSError, ValueError) as exc:
            raise TrafficError(f"the backend could not be read ({path}): {type(exc).__name__}") from exc

    def get(self, path: str, params: dict | None = None) -> dict:
        doc = self._get(path, params or {})
        if not isinstance(doc, dict):
            raise TrafficError(f"the backend answered something unexpected to {path}")
        if str(doc.get("status") or "").upper() == "PARTIAL":
            raise TrafficError(f"the backend gave a partial answer to {path}: {str(doc.get('message') or '')[:200]}")
        return doc

    def version(self) -> str:
        return str(self.get("/api/status/buildinfo").get("version") or "").lstrip("v")

    def _series(self, path: str, params: dict) -> list:
        series = self.get(path, params).get("series") or []
        if len(series) >= SERIES_LIMIT:
            raise SeriesLimit(f"the answer has {len(series)} series, the backend's limit: it may be cut, so the counts "
                               "cannot be trusted (a shorter period has fewer different paths)")
        return series

    def count(self, query: str, by: tuple, start: int, end: int) -> Counter:
        """{(value of each `by` attribute): spans} over one piece ("" for an attribute a span lacks)."""
        q = query + " | count_over_time()" + (f" by ({', '.join(by)})" if by else "")
        out: Counter = Counter()
        for s in self._series("/api/metrics/query", {"q": q, "start": start, "end": end}):
            labels = {l.get("key"): _label_value(l) for l in s.get("labels") or []}
            out[tuple(labels.get(a, "") for a in by)] += int(round(float(s.get("value") or 0)))
        return out

    def minutes(self, query: str, first: int, last: int) -> set:
        """The ends (epoch seconds) of the minutes in (first, last] that hold at least one span."""
        series = self._series("/api/metrics/query_range",
                              {"q": query + " | count_over_time()", "start": first, "end": last, "step": "60s"})
        return {int(x.get("timestampMs", 0)) // 1000 for s in series for x in s.get("samples") or []
                if float(x.get("value") or 0) > 0}

    def search(self, query: str, start: int, end: int, limit: int) -> list[str]:
        doc = self.get("/api/search", {"q": query, "start": start, "end": end, "limit": limit})
        return [str(t["traceID"]) for t in doc.get("traces") or [] if t.get("traceID")]

    def spans(self, trace_id: str) -> list[tuple[str, str, dict, bool]]:
        """(service name, instrumentation library, span, is browser telemetry) of every stored span of one trace,
        copies included."""
        doc = self.get("/api/traces/" + urllib.parse.quote(trace_id, safe=""))
        out = []
        for rs in doc.get("batches") or doc.get("resourceSpans") or []:
            attributes = (rs.get("resource") or {}).get("attributes") or []
            service = next((_label_value(a) for a in attributes if a.get("key") == "service.name"), "")
            language = next((_label_value(a) for a in attributes if a.get("key") == otel.SDK_LANGUAGE), "")
            client = language.strip().lower() in otel.CLIENT_SDK_LANGUAGES
            for scope in rs.get("scopeSpans") or []:
                library = (scope.get("scope") or {}).get("name") or ""
                out += [(service, library, span, client) for span in scope.get("spans") or []]
        return out


# ---------------------------------------------------------------- checks

def check_coverage(backend, opts: Options) -> str:
    first, last = math.ceil(opts.start / 60) * 60, math.floor(opts.end / 60) * 60
    expected = list(range(first + 60, last + 1, 60))
    seen: set = set()
    for a in range(first, last, MAX_PIECE_S):
        seen |= backend.minutes(selector(opts.service), a, min(a + MAX_PIECE_S, last))
    empty = [t for t in expected if t not in seen]
    if not empty:
        return "every whole minute of the period has server spans"
    where = f"{len(empty)} of {len(expected)} minute(s), the first {iso(empty[0] - 60)}, the last ending {iso(empty[-1])}"
    if opts.allow_idle:
        return f"no server span in {where}; accepted as idle by the operator (--allow-idle)"
    raise TrafficError(f"no server span of {opts.service} in {where}: outside what the backend keeps, a damaged store, "
                       "or no traffic. Narrow the period, or --allow-idle if the application really was idle")


def search_slices(a: int, b: int, slices: int) -> list[tuple[int, int]]:
    """(a, b) cut into search windows that leave nothing out: the last one takes what whole seconds do not divide."""
    width = max(1, (b - a) // slices)
    starts = [a + k * width for k in range(slices) if a + k * width < b]
    return list(zip(starts, [*starts[1:], b]))


def sample_ids(backend, opts: Options, pieces: list) -> list[str]:
    """Trace ids spread over the period."""
    total = sum(b - a for a, b in pieces)
    ids: list[str] = []
    for a, b in pieces:
        slices = max(1, round(SAMPLE_SLICES * (b - a) / total))
        for start, end in search_slices(a, b, slices):
            ids += backend.search(selector(opts.service), start, end, SAMPLE_PER_SLICE)
    return list(dict.fromkeys(ids))


def _place(span: dict, by_id: dict, service: str) -> tuple[str, str, bool]:
    """("nested" | "outer" | "unknown", the other service that called it, whether that one is a browser) of one
    server span in its whole trace."""
    parent, seen = span.get("parentSpanId") or "", set()
    while parent and parent not in seen:
        seen.add(parent)
        found = by_id.get(parent)
        if found is None:
            return "unknown", "", False                             # the parent is not stored: says nothing
        owner, above, client = found
        if owner != service:
            return "outer", owner, client
        if above.get("kind") == "SPAN_KIND_SERVER":
            return "nested", "", False
        parent = above.get("parentSpanId") or ""
    return "outer", "", False


def study(backend, opts: Options, pieces: list) -> dict:
    """What the sampled full traces show: copies (refused), the libraries making the service's server spans and which
    of them only make nested ones, and which service calls it."""
    ids = sample_ids(backend, opts, pieces)
    libraries: dict[str, Counter] = {}
    callers: Counter = Counter()
    browsers: Counter = Counter()
    traces = spans = copied = 0
    for trace_id in ids:
        whole = backend.spans(trace_id)
        mine = [s for service, _, s, _ in whole if service == opts.service]
        if not mine:
            continue
        stored = Counter(s.get("spanId") for s in mine)
        spans += len(stored)
        copied += sum(1 for n in stored.values() if n > 1)
        by_id = {s.get("spanId"): (service, s, client) for service, _, s, client in whole}
        servers = {s.get("spanId"): (library, s) for service, library, s, _ in whole
                   if service == opts.service and s.get("kind") == "SPAN_KIND_SERVER"}
        traces += bool(servers)
        for library, span in servers.values():
            place, caller, browser = _place(span, by_id, opts.service)
            libraries.setdefault(library, Counter())[place] += 1
            if caller:
                (browsers if browser else callers)[caller] += 1
    if not spans:
        raise TrafficError(f"no trace of {opts.service} could be sampled, so copies of spans cannot be ruled out")
    if copied:
        raise TrafficError(f"{copied} of {spans} spans of {opts.service} in {len(ids)} sampled traces are stored more "
                           "than once (an exporter that retried?): every count over this period would be inflated")
    server_spans = sum(sum(c.values()) for c in libraries.values())
    if traces < MIN_TRACES or server_spans < MIN_SERVER_SPANS:
        raise TrafficError(f"the sample is too small to learn how {opts.service} is instrumented: {traces} traces with "
                           f"{server_spans} server spans, at least {MIN_TRACES} and {MIN_SERVER_SPANS} are needed. "
                           "Take a longer period")
    mixed = sorted(n for n, c in libraries.items() if c["nested"] and c["outer"])
    if mixed:
        raise TrafficError(f"the library {mixed[0]!r} makes both outer and nested server spans of {opts.service}: a "
                           "metric cannot count one request once")
    excluded = sorted(n for n, c in libraries.items() if c["nested"])
    if excluded and not all(excluded):
        raise TrafficError("the nested server spans name no instrumentation library, so they cannot be left out")
    return {"traces_sampled": traces, "server_spans": server_spans,
            "libraries": {n: {k: c[k] for k in ("outer", "nested", "unknown")} for n, c in sorted(libraries.items())},
            "excluded_as_only_nested": excluded, "copies": copied, "spans": spans,
            "callers": dict(sorted(callers.items())), "browser_callers": dict(sorted(browsers.items()))}


# ---------------------------------------------------------------- counting

def _route_name(route: str) -> str:
    """Next.js names the routes of a directory `.../index`."""
    return (route[: -len("/index")] or "/") if route.endswith("/index") else route


def _fold(path: str, templates: list) -> str | None:
    """The one route template this path fits best, None when none or several do."""
    hits = [(lit, route) for route, tpl in templates if (lit := match_literals(path, tpl)) is not None]
    if not hits:
        return None
    best = max(lit for lit, _ in hits)
    top = [route for lit, route in hits if lit == best]
    return top[0] if len(top) == 1 else None


def check_parts(with_route: int, without_route: int, total: int, start: int, end: int) -> None:
    """The two halves of a split by `attribute != nil` / `= nil` must be the whole: Tempo's `= nil` can lose spans."""
    if with_route + without_route != total:
        raise TrafficError(f"from {iso(start)} to {iso(end)} the backend counts {total} requests, but {with_route} with "
                           f"a route and {without_route} without one ({with_route + without_route} together): a filter "
                           "lost or repeated spans, so the counts cannot be trusted")


def count_routes(backend, opts: Options, pieces: list, excluded: list) -> tuple[Counter, int, list[str]]:
    """({(method, "route" | "path" | "", value): requests}, requests whose route came from the path, the queries)."""
    without = [f"instrumentation:name != {_quoted(n)}" for n in excluded]
    routed = selector(opts.service, *without, "span.http.route != nil")
    unrouted = selector(opts.service, *without, "span.http.route = nil")
    vocabulary = selector(opts.service, "span.http.route != nil")          # templates may sit on the nested spans
    method = ("span.http.request.method", "span.http.method")
    by_route = ("span.http.route", *method)
    by_path = ("span.url.path", "span.http.target", *method)
    every = selector(opts.service, *without)                              # no condition on the route
    queries = [f"{routed} | count_over_time() by ({', '.join(by_route)})",
               f"{unrouted} | count_over_time() by ({', '.join(by_path)})",
               f"{vocabulary} | count_over_time() by (span.http.route)",
               f"{every} | count_over_time()"]
    rows: Counter = Counter()
    names: set = set()
    paths: Counter = Counter()
    for a, b in pieces:
        with_route = backend.count(routed, by_route, a, b)
        for (route, new, old), n in with_route.items():
            rows[((new or old).upper(), "route", _route_name(route))] += n
        names |= {_route_name(r) for (r,), n in backend.count(vocabulary, ("span.http.route",), a, b).items() if r}
        without_route = backend.count(unrouted, by_path, a, b)
        for (url_path, target, new, old), n in without_route.items():
            paths[((new or old).upper(), url_path or target)] += n
        check_parts(sum(with_route.values()), sum(without_route.values()),
                    sum(backend.count(every, (), a, b).values()), a, b)
    names |= {value for _, kind, value in rows if kind == "route"}
    templates = [(r, _template_segments(r)) for r in sorted(names) if r.startswith("/")]
    from_path = 0
    for (http_method, raw), n in sorted(paths.items()):
        if not raw.startswith("/"):
            rows[(http_method, "", "")] += n                       # neither a route nor a path: counted, not matched
            continue
        path = normalize_api_path(raw)                              # never a query string, never an id, in the file
        route = _fold(path, templates)
        rows[(http_method, "route" if route else "path", route or path)] += n
        from_path += n
    return rows, from_path, queries


def _is_literal(path: str) -> bool:
    return not any(is_param for is_param, _ in _template_segments(path))


def _url_pattern(value: str) -> tuple[str, str]:
    """(regex of a full URL, regex of a path) for a route template or a normalised path."""
    parts = ["[^/?#]+" if is_param else re.escape(seg) for is_param, seg in _template_segments(value)]
    path = "/" + "/".join(parts) + ("/?" if parts else "")
    return rf"^[a-z]+://[^/]+{path}([?#].*)?$", rf"^{path}$"


def check_gateway(backend, opts: Options, gateway_name: str, pieces: list, rows: Counter, found: str = "") -> str:
    """Every row against the gateway's own server spans. A route the gateway never saw is listed as unchecked."""
    keys = [k for k in sorted(rows) if k[1]]
    checked, unseen, wrong = 0, [], []
    for method, kind, value in keys:
        url_re, path_re = _url_pattern(value)
        cond = (f"(span.url.full =~ {_quoted(url_re)} || span.http.url =~ {_quoted(url_re)} || "
                f"span.url.path =~ {_quoted(path_re)})")
        if method:
            cond += (f" && (span.http.request.method = {_quoted(method)} || span.http.method = {_quoted(method)})")
        query = selector(gateway_name, cond)
        gateway = sum(sum(backend.count(query, (), a, b).values()) for a, b in pieces)
        # the gateway's pattern also takes in the requests of a literal row that fits this template
        tpl = _template_segments(value)
        ours = sum(n for (m, k, v), n in rows.items()
                   if k and (not method or m == method) and (v == value or (_is_literal(v) and match_literals(v, tpl) is not None)))
        name = f"{method or 'ANY'} {value}"
        if not gateway:
            unseen.append(name)
            continue
        checked += 1
        if abs(gateway - ours) > max(TOLERANCE_FLOOR, opts.tolerance * max(gateway, ours)):
            wrong.append(f"{name}: {opts.service} {ours}, {gateway_name} {gateway}")
    if wrong:
        raise TrafficError(f"{len(wrong)} route(s) differ from {gateway_name} by more than "
                           f"{opts.tolerance:.0%}: " + "; ".join(wrong[:10]))
    if not checked:
        raise TrafficError(f"{gateway_name} saw none of the routes: not the gateway of {opts.service}, or it "
                           "records no URL")
    text = f"{checked} route(s) within {opts.tolerance:.0%} (or {TOLERANCE_FLOOR} requests) of {gateway_name}{found}"
    return text + (f"; not seen there, so not checked: {', '.join(unseen[:20])}" + (" and more" if len(unseen) > 20 else "")
                   if unseen else "")


# ---------------------------------------------------------------- the file

def read(backend, opts: Options) -> tuple[dict, list[str]]:
    """(the flowscout-heat/1 document, notes for the operator). Raises TrafficError instead of writing less."""
    if not opts.traffic.strip():
        raise TrafficError("--traffic must say whose requests these are")
    if opts.end <= opts.start:
        raise TrafficError("the period is empty: --to must be after --from")
    if opts.settle_s < 0:
        raise TrafficError("--settle cannot be negative")
    if opts.end > time.time() - opts.settle_s:
        raise TrafficError(f"the period ends less than {opts.settle_s} s ago (or in the future): its last spans may not have "
                           "arrived yet, and a short count looks like a full one. Wait, or move --to back")
    pieces, applied, outside = cut(opts.start, opts.end, opts.windows, opts.pad_s)
    if not pieces:
        raise TrafficError("the excluded windows cover the whole period")
    notes = [f"a window to exclude ({iso(w.start)} to {iso(w.end)}) lies outside the period: nothing to exclude there"
             for w in outside]
    version = backend.version()
    coverage = check_coverage(backend, opts)
    seen = study(backend, opts, pieces)
    rows, from_path, queries = count_routes(backend, opts, pieces, seen["excluded_as_only_nested"])
    if not sum(rows.values()):
        raise TrafficError(f"no request of {opts.service} was counted")
    gateway_name, found = opts.check_against, ""
    if opts.no_gateway_check:
        gateway = NOT_CHECKED
    else:
        if not gateway_name:
            candidates = seen["callers"]
            if len(candidates) != 1:
                who = ("no service calls" if not candidates else "several services call") + f" {opts.service}"
                if candidates:
                    who += " (" + ", ".join(f"{n}: {c}" for n, c in candidates.items()) + " spans)"
                elif seen["browser_callers"]:
                    who += " apart from browser telemetry (" + ", ".join(seen["browser_callers"]) + ")"
                raise TrafficError(f"{who} in the sampled traces, so which one is its gateway cannot be told: name it "
                                   "with --check-against, or --no-gateway-check")
            gateway_name, found = next(iter(candidates)), " (the only service calling it in the sampled traces)"
        gateway = check_gateway(backend, opts, gateway_name, pieces, rows, found)
    routes = []
    for (method, kind, value), count in sorted(rows.items(), key=lambda kv: (-kv[1], kv[0])):
        if count:
            routes.append({**({"method": method} if method else {}), **({kind: value} if kind else {}), "count": count})
    doc = {
        "format": FORMAT,
        "backend": {"kind": "tempo", "version": version},
        "source": f"tempo {version} at {backend.cfg.url} (service {opts.service})",
        "query": "; ".join(queries),
        "period": {"from": iso(opts.start), "to": iso(opts.end)},
        "excluded_windows": [{"from": iso(w.start), "to": iso(w.end), "reason": w.reason} for w in applied],
        "traffic": opts.traffic.strip(), "sampled": opts.sampled, "count_unit": "requests",
        "counting_rule": COUNTING_RULE,
        "requests_by_path": from_path,
        "rule_basis": {k: seen[k] for k in ("traces_sampled", "server_spans", "libraries", "excluded_as_only_nested",
                                            "callers", "browser_callers")},
        "settle_s": opts.settle_s,
        "gateway_checked": not opts.no_gateway_check,
        "read_options": {         # how this file was read, so a map can say which read its numbers come from
            "service": opts.service,
            "gateway": "" if opts.no_gateway_check else gateway_name,
            "gateway_how": ("not checked (--no-gateway-check)" if opts.no_gateway_check else
                            "named (--check-against)" if opts.check_against else "found in the sampled traces"),
            "tolerance": opts.tolerance, "settle_s": opts.settle_s, "allow_idle": opts.allow_idle,
            "pad_s": opts.pad_s, "kinds": [*opts.kinds, *(["sessions"] if opts.sessions else [])],
            "excluded_windows_given": len(opts.windows),
            **({"session_merge_s": opts.merge_s, "session_max_gap_s": opts.max_gap} if opts.sessions else {})},
        "checks": {"coverage": coverage,
                   "parts": "requests with and without a route add up to all of them, in every piece",
                   "copies": f"{seen['spans']} spans of the service in {seen['traces_sampled']} sampled traces, none "
                             "stored twice (a sample, not a guarantee)",
                   "gateway": gateway},
        "flowscout_build": build_info.describe(),
        "routes": routes,
    }
    missing: dict = {}
    if opts.kinds:
        from . import traffic_components
        sections, missing = traffic_components.read_components(
            backend, pieces, opts.kinds, {opts.service, *([gateway_name] if gateway_name else [])}, opts.tolerance)
        doc.update(sections)
        if gateway_name and "services" in sections:
            doc["services"]["entry"]["gateway"] = gateway_name      # the map says more of the gateway than of an entry service
    if opts.sessions:
        from . import traffic_sessions
        try:
            patterns, routes_from = traffic_sessions.patterns_from_runs(opts.routes_from, doc)
            doc["sessions"] = traffic_sessions.read_sessions(backend, opts, pieces, seen["excluded_as_only_nested"], rows,
                                                             patterns, routes_from)
        except TrafficError as exc:
            missing["sessions"] = str(exc)
    if missing:
        doc["kinds_missing"] = missing
    if applied:
        doc["excluded_how"] = (f"the period was cut around the windows (each widened by {opts.pad_s} s) and the pieces "
                               "added; ALL requests of those times are left out, not FlowScout's alone")
    return doc, notes
