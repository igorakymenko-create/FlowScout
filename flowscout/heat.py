"""Production heat (Stage 4 of the "Backend footprint and production heat via
OpenTelemetry" roadmap entry): how often production traffic hits the API
calls behind the steps and flows FlowScout found.

Heat is READ-ONLY context. It lives in `RunResult.production_heat` and
nowhere else: it never reaches a state fingerprint, a flow identity, dedup
or change detection (those read action signatures and candidate sets only).

The input is a neutral file, not a backend. Whoever makes the file -- a
Tempo/Prometheus/Jaeger reader, a script, a person -- does the aggregation
and the exclusions; FlowScout only matches. The file format
("flowscout-heat/1"), JSON:

    {"format": "flowscout-heat/1",
     "source": "tempo 2.6 at https://...",             # where the numbers come from
     "query": "{resource.service.name=\"frontend\" && kind=server} | count_over_time() by (span.http.route)",
     "period": {"from": "2026-12-01T00:00:00Z", "to": "2026-12-02T00:00:00Z"},
     "sampled": true,                                  # true / false / "unknown"
     "count_unit": "requests",                         # a count of REQUESTS, never of spans
     "excluded_windows": [{"from": "...", "to": "...", "reason": "FlowScout crawl"}],
     "traffic": "load generator, plus FlowScout runs",   # optional: whose requests these are, in words
     "routes": [{"method": "GET", "route": "/api/products/{productId}", "count": 4120},
                {"method": "POST", "path": "/api/checkout", "count": 31}]}   # no route on this request: its url.path

`count` is requests, not spans: a request that produced two spans (an old
and a new HTTP semantic-convention span, a client and a server span) must
be counted once -- that is the writer's job and the importer cannot undo it.
The same goes for the exclusion of the crawler's own traffic: an aggregate
cannot be subtracted from, so the writer excludes the windows and records
them in `excluded_windows`; the importer only warns when the file's period
overlaps a known run and the header does not say it was excluded.

A row with no `route` (instrumentation that sets none, e.g. POST requests on
a Next.js server) may give its concrete `path` (url.path) instead. Ids in it
are folded to a placeholder, and it is matched as a path, not a template, so
it never ranks above medium confidence.

Which call is a step's OWN (only an own call gives a step its count and rank): a mutating one (POST, PUT, PATCH,
DELETE), or a read of one object, i.e. its route has a parameter (`/api/products/{id}`). Every other read is the
page's work (a header cart, recommendations, currencies, a list): confidence `shared` when several steps make it,
`page` when one does; kept and shown, NOT ranked, not "hot" and not a weight in `blast`. An own call that several
steps make gives each of them the same count: the total of that call, not the step's share (`of` names what was
counted). A GraphQL operation is a POST whether it reads or writes, so it is own only when one step makes it.
Calls are counted as the same by the file's ROUTE they match, not by their raw path.

Limits: a parameterised read every page makes (`/api/users/{id}`, `/{locale}/menu`) is taken for the step's own.

A CSV file is accepted too (columns `method,route,count`, `path` may replace
`route`): `# key: value` header lines (period_from,
period_to, source, query, sampled, count_unit, excluded_windows as JSON),
then a `method,route,count` table (`traffic` is a header too).
"""
from __future__ import annotations

import csv
import dataclasses
import hashlib
import io
import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .api_calls import PLACEHOLDER, _is_identifier_segment, normalize_api_path
from .keys import page_of, step_key

FORMAT = "flowscout-heat/1"
DEFAULT_HOT_QUANTILE = 0.75
DEFAULT_MIN_COUNT = 1
MAX_UNSEEN_LISTED = 30
MAX_STEPS_LISTED = 25
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
# Routes that are never somebody's flow: probes, metrics, static assets.
# fnmatch patterns on the route; extendable with `ignore_routes`.
DEFAULT_IGNORE = (
    "/health", "/healthz", "/ready", "/readyz", "/live", "/livez", "/ping", "/metrics",
    "/favicon.ico", "/robots.txt", "/static/*", "/assets/*", "/_next/*", "/_nuxt/*",
    "*.js", "*.css", "*.map", "*.png", "*.jpg", "*.jpeg", "*.gif", "*.svg", "*.ico", "*.woff", "*.woff2",
)
_NO_ROUTE = {"", "nil", "null", "none", "(none)", "unknown", "<unknown>", "-"}
_PARAM = re.compile(r"^(\{[^}]*\}|\[[^\]]*\]|<[^>]*>|:[A-Za-z_][\w-]*|\*)$")


class HeatFileError(ValueError):
    """The heat file cannot be used; the message says why and where."""


@dataclass
class HeatRow:
    method: str          # upper-case, "" = the file does not say
    route: str
    count: int
    concrete: bool = False    # a request path (url.path) given because the source had no route template


@dataclass
class HeatFile:
    source: str = ""
    query: str = ""
    period_from: str = ""
    period_to: str = ""
    sampled: object = None                     # True / False / None (unknown)
    traffic: str = ""                          # whose requests were counted, in the writer's words
    gateway_checked: bool | None = None        # False: the writer says it checked against no gateway; None: silent
    excluded_windows: list = field(default_factory=list)
    rows: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    rows_without_route: int = 0
    requests_without_route: int = 0
    components: dict = field(default_factory=dict)        # "services" / "databases" / "queues" sections (plan item 16)
    kinds_missing: dict = field(default_factory=dict)
    sessions: dict = field(default_factory=dict)          # route frequency from sessions (plan item 17), counts only
    read_options: dict = field(default_factory=dict)      # how `flowscout traffic` read it; {} = not recorded (older file)
    written_by: dict = field(default_factory=dict)        # the FlowScout build that wrote the file, as it says
    file_name: str = ""                                   # the file's name only, never its path
    file_sha256: str = ""


# ---------------------------------------------------------------- reading

def _count(value, where: str) -> int:
    if isinstance(value, bool) or value is None:
        raise HeatFileError(f"{where}: count must be a whole number of requests, got {value!r}")
    if isinstance(value, str):
        value = value.strip().replace("_", "")
        if not re.fullmatch(r"\d+(\.0+)?", value):
            raise HeatFileError(f"{where}: count must be a whole number of requests, got {value!r}")
        value = float(value)
    if isinstance(value, float):
        if not math.isfinite(value) or value != int(value):
            raise HeatFileError(f"{where}: count must be a whole number of requests, got {value!r}")
        value = int(value)
    if not isinstance(value, int) or value < 0:
        raise HeatFileError(f"{where}: count must be a whole, non-negative number, got {value!r}")
    return value


def _sampled(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "yes"):
        return True
    if isinstance(value, str) and value.strip().lower() in ("false", "no"):
        return False
    return None


def parse_time(value) -> datetime | None:
    """An ISO-8601 time (a trailing Z is UTC; a time without a zone is read
    as UTC), or None when it cannot be read."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    # Python < 3.11 reads only 3 or 6 fractional digits: normalise to 6
    text = re.sub(r"(\.\d+)", lambda m: "." + m.group(1)[1:7].ljust(6, "0"), text, count=1)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _plain(value) -> dict:
    """A header block of plain values only (text, numbers, booleans, lists of those): nothing else is carried onto a map."""
    if not isinstance(value, dict):
        return {}
    out = {}
    for k, v in value.items():
        if isinstance(v, (str, int, float, bool)):
            out[str(k)] = v
        elif isinstance(v, list) and all(isinstance(x, (str, int, float, bool)) for x in v):
            out[str(k)] = list(v)
    return out


def _build(header: dict, raw_rows: list) -> HeatFile:
    heat = HeatFile(
        source=str(header.get("source") or ""), query=str(header.get("query") or ""),
        period_from=str(header.get("period_from") or ""), period_to=str(header.get("period_to") or ""),
        sampled=_sampled(header.get("sampled")), traffic=str(header.get("traffic") or ""),
        gateway_checked=header.get("gateway_checked") if isinstance(header.get("gateway_checked"), bool) else None,
        read_options=_plain(header.get("read_options")), written_by=_plain(header.get("flowscout_build")),
    )
    if header.get("count_unit") not in (None, "", "requests"):
        raise HeatFileError(f'count_unit must be "requests" (not spans), got {header.get("count_unit")!r}')
    windows = header.get("excluded_windows") or []
    if not isinstance(windows, list):
        raise HeatFileError("excluded_windows must be a list of {from, to, reason}")
    for w in windows:
        if not isinstance(w, dict) or parse_time(w.get("from")) is None or parse_time(w.get("to")) is None:
            raise HeatFileError(f"excluded_windows entry {w!r} needs ISO-8601 'from' and 'to'")
    heat.excluded_windows = [dict(w) for w in windows]
    for key in ("period_from", "period_to"):
        if getattr(heat, key) and parse_time(getattr(heat, key)) is None:
            raise HeatFileError(f"{key} {getattr(heat, key)!r} is not an ISO-8601 time")
    merged: dict[tuple, int] = {}
    raw_paths: set[tuple] = set()
    duplicates = 0
    for i, raw in enumerate(raw_rows, 1):
        where = f"row {i}"
        if not isinstance(raw, dict):
            raise HeatFileError(f"{where}: expected an object with method, route and count")
        count = _count(raw.get("count"), where)
        route = str(raw.get("route") if raw.get("route") is not None else "").strip()
        concrete = False
        if route.lower() in _NO_ROUTE:
            path = str(raw.get("path") or "").strip()
            if not path:
                heat.rows_without_route += 1
                heat.requests_without_route += count
                continue
            if not path.startswith("/"):
                raise HeatFileError(f"{where}: path {path!r} must start with '/' (a request path, not a URL)")
            route, concrete = normalize_api_path(path), True
        elif not route.startswith("/"):
            raise HeatFileError(f"{where}: route {route!r} must start with '/' (a route template, not a URL)")
        method = str(raw.get("method") or "").strip().upper()
        key = (method, route, concrete)
        # Paths that differ only by an id fold into one row on purpose; the
        # same path listed twice is a repeated row like any other.
        raw_key = (method, route, path if concrete else None)
        if key in merged and (not concrete or raw_key in raw_paths):
            duplicates += 1
        raw_paths.add(raw_key)
        merged[key] = merged.get(key, 0) + count
    if duplicates:
        heat.warnings.append(f"{duplicates} row(s) repeated a method+route and were added together "
                             "(check the file does not count one request under two names)")
    heat.rows = [HeatRow(m, r, c, concrete=k) for (m, r, k), c in merged.items()]
    if not heat.rows:
        raise HeatFileError("the file has no usable route rows")
    if heat.sampled is None:
        heat.warnings.append("the file does not say whether its counts are sampled; read them as relative, not exact")
    elif heat.sampled:
        heat.warnings.append("the counts are sampled: compare routes with each other, not with the real request totals")
    if heat.gateway_checked is False:
        heat.warnings.append("the counts were not checked against a gateway: requests may be counted twice")
    if not heat.source or not heat.query:
        heat.warnings.append("the file header lacks the source and/or the query that produced it; "
                             "nobody will be able to tell later where these numbers came from")
    if not heat.period_from or not heat.period_to:
        heat.warnings.append("the file header has no period (period.from / period.to)")
    return heat


def load_heat_file(path) -> HeatFile:
    path = Path(path)
    try:
        raw = path.read_bytes()
        text = raw.decode("utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise HeatFileError(f"cannot read {path}: {exc}") from exc
    identity = {"file_name": path.name, "file_sha256": hashlib.sha256(raw).hexdigest()}
    if path.suffix.lower() == ".csv":
        return dataclasses.replace(_build(*_parse_csv(text)), **identity)
    try:
        doc = json.loads(text)
    except ValueError as exc:
        raise HeatFileError(f"{path.name} is not valid JSON: {exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("routes"), list):
        raise HeatFileError('the JSON file must be an object with a "routes" list')
    if doc.get("format") not in (None, FORMAT):
        raise HeatFileError(f'unknown format {doc.get("format")!r} (this reader knows {FORMAT!r})')
    period = doc.get("period") or {}
    if not isinstance(period, dict):
        raise HeatFileError('"period" must be {"from": ..., "to": ...}')
    header = {**doc, "period_from": period.get("from"), "period_to": period.get("to")}
    heat = dataclasses.replace(_build(header, doc["routes"]), **identity)
    for name, key in (("services", "service"), ("databases", "unit"), ("queues", "unit")):
        section = doc.get(name)
        if section is None:
            continue
        if not isinstance(section, dict) or not isinstance(section.get("rows"), list) or any(
                not isinstance(r, dict) or not isinstance(r.get(key), str) or not isinstance(r.get("count"), int)
                for r in section["rows"]):
            raise HeatFileError(f'"{name}" must be an object with "rows" of {{{key}, count}}')
        pairs = section.get("pairs") if name == "services" else None
        if name == "services" and "pairs" in section and (not isinstance(pairs, list) or any(
                not isinstance(p, dict) or not isinstance(p.get("caller"), str) or not isinstance(p.get("callee"), str)
                or not isinstance(p.get("count"), int) or not isinstance(p.get("role"), str) for p in pairs)):
            raise HeatFileError('"services.pairs" must be a list of {caller, callee, count, role}')
        heat.components[name] = section
    sess = doc.get("sessions")
    if sess is not None:
        if (not isinstance(sess, dict) or not isinstance(sess.get("patterns"), list) or not isinstance(sess.get("routes_from"), list)
                or any(not isinstance(p, dict) or not isinstance(p.get("calls"), list) or not isinstance(p.get("sessions"), int)
                       or not isinstance(p.get("walks"), int) for p in sess["patterns"])):
            raise HeatFileError('"sessions" must be an object with "patterns" of {calls, sessions, walks} and "routes_from"')
        heat.sessions = sess
    missing = doc.get("kinds_missing")
    heat.kinds_missing = dict(missing) if isinstance(missing, dict) else {}
    return heat


def _parse_csv(text: str) -> tuple[dict, list]:
    header: dict = {}
    body = []
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            key, _, value = line.lstrip()[1:].partition(":")
            key, value = key.strip(), value.strip()
            if key == "excluded_windows" and value:
                try:
                    header[key] = json.loads(value)
                except ValueError as exc:
                    raise HeatFileError(f"excluded_windows header is not valid JSON: {exc}") from exc
            elif key:
                header[key] = value
        else:
            body.append(line)
    reader = csv.DictReader(io.StringIO("\n".join(body)))
    names = reader.fieldnames or []
    if "count" not in names or not ({"route", "path"} & set(names)):
        raise HeatFileError("the CSV table needs the columns method,route,count (path may replace route)")
    return header, list(reader)


# --------------------------------------------------------------- matching

def _segments(path: str) -> list[str]:
    return [s for s in path.split("?", 1)[0].split("/") if s != ""]


def _template_segments(route: str) -> list[tuple[bool, str]]:
    """[(is_param, text)]: a segment is a parameter when written as one
    ({id}, [id], <id>, :id, *) OR when it looks like a concrete per-instance
    value (a file that holds concrete paths still matches)."""
    out = []
    for seg in _segments(route):
        is_param = bool(_PARAM.match(seg)) or _is_identifier_segment(unquote(seg))
        out.append((is_param, seg))
    return out


def _is_placeholder(seg: str) -> bool:
    return seg in (PLACEHOLDER, "*")


def match_literals(call_path: str, template: list[tuple[bool, str]]) -> int | None:
    """How many literal segments of `template` the call path matches, or
    None when it does not match. A call's own {id} placeholder (an unknown
    value) only fits a template PARAMETER: it must not claim a literal
    route such as /api/products/featured."""
    ours = _segments(call_path)
    if len(ours) != len(template):
        return None
    literals = 0
    for seg, (is_param, text) in zip(ours, template):
        if is_param:
            continue
        if seg != text:       # a call placeholder ("{id}", "*") never equals a literal
            return None
        literals += 1
    return literals


def method_fits(call_method: str, row_method: str) -> bool:
    return row_method == "" or row_method == (call_method or "").upper()


def is_ignored(route: str, patterns) -> bool:
    return any(fnmatchcase(route, p) or fnmatchcase(route.rstrip("/") or "/", p) for p in patterns)


def hot_threshold(counts: list[int], quantile: float) -> float | None:
    """The `quantile` of the counts (linear interpolation), None when there
    are none."""
    if not counts:
        return None
    ordered = sorted(counts)
    pos = quantile * (len(ordered) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


class _Matcher:
    def __init__(self, rows: list[HeatRow]):
        self.rows = [(r, _template_segments(r.route)) for r in rows]

    def match(self, method: str, path: str) -> dict | None:
        """The most specific route row for a call: the most literal
        segments wins; a tie between different routes is reported, never
        silently picked. {"route", "count", "literals", "tied", "method_known"}"""
        hits = []
        for row, tpl in self.rows:
            if not method_fits(method, row.method):
                continue
            lit = match_literals(path, tpl)
            if lit is not None:
                hits.append((lit, row))
        if not hits:
            return None
        best = max(lit for lit, _ in hits)
        top = [row for lit, row in hits if lit == best]
        # The same route listed with and without a method is one route, not a tie.
        exact = [r for r in top if r.method]
        pool = exact or top
        routes = {r.route for r in pool}
        if len(routes) == 1:
            # One route, from a route row and/or a path row: the file is
            # expected to put requests that HAVE a route and requests that
            # have none in separate rows, so the two are added -- and said so.
            row = pool[0]
            count = sum(r.count for r in pool)
            kinds = {r.concrete for r in pool}
        else:
            pool = [r for r in pool if not r.concrete] or pool
            row = max(pool, key=lambda r: (r.count, r.route))
            count, kinds = row.count, {row.concrete}
        return {"route": row.route, "count": count, "literals": best, "tied": len(routes) > 1,
                "concrete": True in kinds, "mixed": len(kinds) == 2,
                "tied_routes": sorted(routes) if len(routes) > 1 else [],
                "method_known": bool(row.method)}

    def seen_by(self, calls: list[tuple[str, str]]) -> set[tuple]:
        """The (method, route) rows that at least one call matches."""
        seen = set()
        for row, tpl in self.rows:
            for method, path in calls:
                if method_fits(method, row.method) and match_literals(path, tpl) is not None:
                    seen.add((row.method, row.route, row.concrete))
                    break
        return seen


# ------------------------------------------------------------ the analysis

RULE = "own-call-in-file"                              # written into the stored section: older ones attributed differently

def _is_mutating(method: str) -> bool:
    return (method or "").upper() not in SAFE_METHODS


def is_own(method: str, route: str) -> bool:
    """A step's own call: a mutating one, or a read of one object (its route has a parameter)."""
    return _is_mutating(method) or any(is_param for is_param, _ in _template_segments(route))


def _step_key(flow, t) -> tuple:
    return (flow.persona, t.from_fp, t.action_norm_signature)


def _page_path(run, t) -> str:
    node = run.states.get(t.to_fp) if t.to_fp else None
    return urlsplit(node.url_pattern).path if node else ""


def analyze(run, heat: HeatFile, ignore_routes=(), hot_quantile: float = DEFAULT_HOT_QUANTILE,
            min_count: int = DEFAULT_MIN_COUNT, known_runs=()) -> dict:
    """Match the file against the run. Returns the dict stored as
    `run.production_heat` (JSON-able, bounded)."""
    if not 0 < hot_quantile < 1:
        raise HeatFileError("hot_quantile must be between 0 and 1 (exclusive)")
    if isinstance(min_count, bool) or not isinstance(min_count, int) or min_count < 0:
        raise HeatFileError("min_count must be a whole number, 0 or more")
    patterns = tuple(DEFAULT_IGNORE) + tuple(ignore_routes)
    kept = [r for r in heat.rows if not is_ignored(r.route, patterns)]
    ignored = [r for r in heat.rows if is_ignored(r.route, patterns)]
    if not kept:
        raise HeatFileError("every route in the file is on the ignore list; nothing to match")
    matcher = _Matcher(kept)
    threshold = hot_threshold([r.count for r in kept], hot_quantile)

    # Every distinct step that recorded API calls, once however many flows share it.
    steps: dict[tuple, dict] = {}
    for flow in run.flows:
        for t in flow.transitions:
            key = _step_key(flow, t)
            s = steps.setdefault(key, {"t": t, "flows": set(), "calls": None})
            s["flows"].add(flow.id)
            if s["calls"] is None and getattr(t, "api_calls", None) is not None:
                s["calls"] = t.api_calls
    # What a call is counted as: the route of the file it matches, so two ids of one object are one call.
    found: dict[tuple, dict | None] = {}

    def lookup(c) -> dict | None:
        if c not in found:
            found[c] = matcher.match(*c)
        return found[c]

    def identity(c) -> tuple:
        m = lookup(c)
        return (c[0], m["route"] if m else c[1])

    # How many distinct steps make each call.
    users: dict[tuple, int] = {}
    graphql: set[tuple] = set()
    for s in steps.values():
        for c in {identity((c.get("method", ""), c.get("path", ""))) for c in (s["calls"] or [])}:
            users[c] = users.get(c, 0) + 1
        graphql |= {identity((c.get("method", ""), c.get("path", ""))) for c in (s["calls"] or []) if c.get("operation")}

    def own(c) -> bool:
        key = identity(c)
        if key in graphql:
            return users[key] == 1
        return is_own(c[0], key[1])

    def evaluate(s) -> dict:
        t = s["t"]
        calls = [(c.get("method", ""), c.get("path", "")) for c in (s["calls"] or []) if c.get("path")]
        base = {"label": t.action_label, "flows": sorted(s["flows"]),
                "step_key": step_key(page_of(run, t.from_fp), t.action_norm_signature)}
        if calls:
            # Most specific call: the step's own over the page's; among its own, one the file has (a number
            # exists for it); then a mutating one over a read, the one fewest steps share, more literal segments.
            chosen = sorted(set(calls), key=lambda c: (not own(c), own(c) and lookup(c) is None, not _is_mutating(c[0]), users[identity(c)],
                                                       -sum(not _is_placeholder(x) for x in _segments(c[1])), c))[0]
            m = lookup(chosen)
            call = f"{chosen[0]} {chosen[1]}"
            if m is None:
                return {**base, "call": call, "count": None, "confidence": "none", "route": "", "shared_by": users[identity(chosen)],
                        "note": "no route in the file matches this call (not seen in the period, or named differently)"}
            shared = users[identity(chosen)]
            notes = []
            confidence = "high"
            if m["tied"]:
                confidence = "medium"
                notes.append("fits several routes equally: " + ", ".join(m["tied_routes"]))
            if m["concrete"]:
                confidence = "medium"
                notes.append("counted from a request path and a route row added together: an overcount if the "
                             "file counts the same requests in both" if m["mixed"] else
                             "matched by a request path, the file has no route template for it")
            if not m["method_known"]:
                confidence = "medium"
                notes.append("the file gives no method for this route")
            of = f"{chosen[0]} {m['route']}"
            if not own(chosen):
                # A read of the page says nothing about this step: its count is shown ("used by N steps") but never
                # attributed to the step as a rank, and it carries no weight in blast.
                if shared >= 2:
                    confidence = "shared"
                    notes.append(f"shared: {shared} UI steps make this call; not attributed to this step")
                else:
                    confidence = "page"
                    notes.append("a read of the page, not of one object: not attributed to this step")
            elif shared >= 2:
                notes.append(f"the count of all calls of {of}, which {shared} UI steps make: not this step's share")
            return {**base, "call": call, "of": of, "count": m["count"], "confidence": confidence, "route": m["route"],
                    "shared_by": shared, "note": "; ".join(notes)}
        page = _page_path(run, t)
        if page:
            m = matcher.match("GET", page)
            if m is not None:
                return {**base, "call": f"page {page}", "count": m["count"], "confidence": "low", "route": m["route"],
                        "shared_by": 0, "note": "matched by the page's route only (no API call recorded for this step)"}
        return {**base, "call": "", "count": None, "confidence": "none", "route": "", "shared_by": 0,
                "note": "no API call recorded for this step and no page route matched"}

    step_rows = [evaluate(s) for s in steps.values()]
    by_key = dict(zip(steps.keys(), step_rows))

    flow_rows = []
    for flow in run.flows:
        if flow.status.value != "unique" or not flow.transitions:
            continue
        last = by_key[_step_key(flow, flow.transitions[-1])]
        flow_rows.append({"flow_id": flow.id, "label": last["label"], "of": last.get("of", ""), **{k: last[k] for k in
                          ("call", "count", "confidence", "route", "shared_by", "note")}})
    ranked = sorted((f for f in flow_rows if f["confidence"] in ("high", "medium")), key=lambda f: (-f["count"], f["flow_id"]))
    rank, prev = 0, None
    for i, f in enumerate(ranked, 1):
        if f["count"] != prev:
            rank, prev = i, f["count"]
        f["rank"] = rank
        f["hot"] = threshold is not None and f["count"] >= threshold
    for f in flow_rows:
        f.setdefault("rank", None)
        f.setdefault("hot", False)
    flow_rows.sort(key=lambda f: (f["rank"] is None, f["rank"] or 0, f["flow_id"]))

    ranked_steps = sorted((s for s in step_rows if s["confidence"] in ("high", "medium")), key=lambda s: (-s["count"], s["label"]))
    all_calls = [c for s in steps.values() for c in {(c.get("method", ""), c.get("path", "")) for c in (s["calls"] or [])}]
    seen = matcher.seen_by(all_calls)
    unseen_all = sorted((r for r in kept if (r.method, r.route, r.concrete) not in seen and r.count >= min_count),
                        key=lambda r: (-r.count, r.route))

    # A call several steps make (confidence "shared"), listed ONCE with the steps that make it: "used by N steps".
    shared: dict[str, dict] = {}
    for row in step_rows:
        if row["confidence"] == "shared":
            e = shared.setdefault(row["of"], {"call": row["call"], "of": row["of"], "count": row["count"], "route": row["route"],
                                                "shared_by": row["shared_by"], "steps": set(), "flows": set()})
            e["steps"].add(row["label"])
            e["flows"].update(row["flows"])
    shared_calls = [{**e, "steps": sorted(e["steps"])[:MAX_STEPS_LISTED], "flows": sorted(e["flows"])}
                    for e in sorted(shared.values(), key=lambda e: (-e["count"], e["call"]))]

    calls_map: dict[str, dict] = {}
    for method, path in sorted(set(all_calls)):
        m = matcher.match(method, path)
        if m is not None:
            calls_map[f"{method} {path}"] = {"route": m["route"], "count": m["count"], "tied": m["tied"]}

    warnings = list(heat.warnings)
    warnings.extend(_overlap_warnings(run, heat, known_runs))
    return {
        "format": FORMAT, "source": heat.source, "query": heat.query,
        "period": {"from": heat.period_from, "to": heat.period_to},
        "sampled": heat.sampled, "traffic": heat.traffic, "gateway_checked": heat.gateway_checked, "rule": RULE,
        "file": {"name": heat.file_name, "sha256": heat.file_sha256, "read_options": heat.read_options,
                 "written_by": heat.written_by},
        "excluded_windows": heat.excluded_windows, "warnings": warnings,
        "settings": {"hot_quantile": hot_quantile, "hot_threshold": threshold, "min_count": min_count,
                     "ignore_routes": list(patterns)},
        "rows": {"total": len(heat.rows) + heat.rows_without_route, "used": len(kept), "ignored": len(ignored),
                 "without_route": heat.rows_without_route, "requests_used": sum(r.count for r in kept),
                 "requests_ignored": sum(r.count for r in ignored) + heat.requests_without_route},
        "flows": flow_rows,
        "steps": ranked_steps[:MAX_STEPS_LISTED],
        "steps_total": len(ranked_steps),
        "shared_calls": shared_calls,
        "unseen": [{"method": r.method, "route": r.route, "count": r.count, **({"concrete": True} if r.concrete else {})}
                   for r in unseen_all[:MAX_UNSEEN_LISTED]],
        "unseen_total": len(unseen_all),
        "calls": calls_map,
    }


# --------------------------------------------------- own traffic (warning)

def run_windows(run) -> list[tuple[datetime, datetime]]:
    start, end = parse_time(run.started_at), parse_time(run.finished_at)
    return [(start, end)] if start and end and end >= start else []


def _covered(window, excluded) -> bool:
    start, end = window
    spans = sorted((parse_time(w["from"]), parse_time(w["to"])) for w in excluded)
    cursor = start
    for lo, hi in spans:
        if lo <= cursor <= hi:
            cursor = max(cursor, hi)
    return cursor >= end


def _overlap_warnings(run, heat: HeatFile, known_runs) -> list[str]:
    start, end = parse_time(heat.period_from), parse_time(heat.period_to)
    if not start or not end:
        return []
    out = []
    for name, windows in [("this run", run_windows(run)), *[(n, w) for n, w in known_runs]]:
        for w in windows:
            if w[0] < end and w[1] > start and not _covered(w, heat.excluded_windows):
                out.append(f"the file's period overlaps {name} ({w[0]:%Y-%m-%d %H:%M}-{w[1]:%H:%M} UTC) and "
                           "excluded_windows does not cover it: FlowScout's own crawl traffic may be inside "
                           "the counts (exclude it when the file is made; counts cannot be corrected afterwards)")
    return out


# --------------------------------------------- order at presentation (step 1 of the integration plan)

WEAK = "calls of the flow's last step: a weak estimate of how often the flow is walked"


def order_flows(run, flows) -> tuple[list, dict]:
    """The flows in the order a reader should meet them, and one record per flow. Presentation only: no decision (gap,
    identity, dedup, change detection) ever reads it. First the flows with a ranked count (confidence high or medium),
    by count, highest first, ties in the order given; then every other flow in the order given, so nothing is hidden or
    dropped. Without `production_heat` the flows come back as they were given and the records are empty: no heat, no
    change. The count is the calls of the flow's LAST step (see `analyze`): not how often the flow is walked."""
    flows = list(flows)
    ph = getattr(run, "production_heat", None)
    rows = {r["flow_id"]: r for r in ((ph or {}).get("flows") or []) if isinstance(r, dict) and "flow_id" in r}
    if not ph or not rows:
        return flows, {}
    of_ranked = sum(1 for r in rows.values() if r.get("rank") is not None)
    records, ranked, rest = {}, [], []
    for i, f in enumerate(flows):
        r = rows.get(f.id)
        usable = bool(r) and r.get("rank") is not None and r.get("confidence") in ("high", "medium") \
            and r.get("count") is not None
        records[f.id] = ({"ranked": True, "count": r["count"], "rank": r["rank"], "hot": bool(r.get("hot")),
                          "confidence": r["confidence"], "call": r.get("call", ""), "of_ranked": of_ranked, "note": r.get("note", "")}
                         if usable else
                         {"ranked": False, "count": None, "rank": None, "hot": False,
                          "confidence": (r or {}).get("confidence", "none"), "call": (r or {}).get("call", ""),
                          "of_ranked": of_ranked,
                          "note": (r or {}).get("note") or "this flow is not in the traffic matching"})
        (ranked if usable else rest).append((-(r["count"]) if usable else 0, i, f))
    ranked.sort(key=lambda t: (t[0], t[1]))
    return [f for _, _, f in ranked] + [f for _, _, f in rest], records


def order_summary(run, records: dict) -> dict | None:
    """What a reader is told once about the order: the file, its period, how many of these flows have a count, and the
    file's own warnings (sampled counts, not checked against a gateway) which bear on how far the order can be trusted.
    None when there is no heat."""
    ph = getattr(run, "production_heat", None)
    if not ph or not records:
        return None
    period = ph.get("period") or {}
    return {"file": (ph.get("file") or {}).get("name") or "the traffic file", "from": period.get("from") or "?",
            "to": period.get("to") or "?", "ranked": sum(1 for r in records.values() if r["ranked"]),
            "of": len(records), "warnings": list(ph.get("warnings") or [])}


def summary_text(s: dict) -> str:
    return (f"ordered by production traffic from {s['file']} ({s['from']} to {s['to']}): {s['ranked']} of {s['of']} "
            f"flows have a count, the others follow in crawl order; a count is the {WEAK}")


def record_text(rec: dict | None) -> str:
    """One line per flow: the count with its wording, or why there is none. Empty when there is no record."""
    if not rec:
        return ""
    if rec["ranked"]:
        call = f" of {rec['call']}" if rec.get("call") else ""
        return (f"production: {rec['count']} calls{call}, rank {rec['rank']} of {rec['of_ranked']}"
                f"{', hot' if rec.get('hot') else ''} ({WEAK})")
    return f"production: no usable count ({rec['note']}); listed after the counted flows, in crawl order"
