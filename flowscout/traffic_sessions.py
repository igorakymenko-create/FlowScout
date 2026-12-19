"""Route frequency from sessions for `flowscout traffic --kinds sessions` (plan item 17).

What is counted: for each ROUTE PATTERN (the ordered own calls of a route's steps, in the route templates of the same
traffic file; see `flow_map.route_patterns`), the sessions that made those calls in that order (other calls in between
allowed), and how many times, without overlap, they walked it.

- A session is the value of one span attribute (`session.id` by default) on the SERVER spans of the service (the outer
  instrumentation library only, as in the route counts). A request without it is counted, never dropped: per call of a
  pattern the file says how many requests had a session and how many had none.
- The calls of a session are read with a trace SEARCH (metrics cannot order requests), in slices; each slice is EXACT or
  refused: the spans the search returns for the slice (by their own start time: a trace that overlaps the slice edge
  brings spans from outside it) must be as many as the metrics count of the same selector, no trace list may reach the
  backend's limit, and no span set may hold fewer spans than it matched. A slice that fails is cut in two; one second
  that still fails refuses the whole section. Never a sample.
- Session ids live in memory only: not in the file, a message, an error, a log or a temp file. The output is counts.
- Not exclusive: one session counts on every pattern it contains. A walk counts only if all its calls fall in the
  period (and outside the excluded windows).
"""
from __future__ import annotations

from collections import Counter, defaultdict

from . import traffic
from .api_calls import normalize_api_path
from .heat import _template_segments
from .traffic import TrafficError, _fold, _label_value, _quoted, _route_name, selector

LIMIT = 1000                    # traces one search may return (Tempo 3.0.0 accepts at least this)
SPSS = 100                      # spans per span set: the most Tempo 3.0.0 accepts
SLICE_S = 60
MIN_SLICE_S = 1
CLOSE_NS = 5_000_000            # two calls of one session this close have an order the clock cannot give

SESSION_RULE = ("the server spans of the service (outer instrumentation library) that carry the session attribute, read by "
                "trace search in slices and put in order by start time; a route is walked by a session when its own "
                "calls are in the session's calls in that order")
SESSION_CHECK = ("every slice: the spans read (by their start time) are as many as the metrics count of the same selector; "
                 "no trace list reached the limit; no span set held fewer spans than it matched; a second in which the "
                 "search is short of the metrics (Tempo keeps one part of a trace stored in several blocks) is read from "
                 "the whole traces, and refuses if it still differs")
MERGE_RULE = ("one user action is not always one request: a page can ask for the same thing twice. Two requests of one "
              "session with the same method GET, the same route and the same concrete path, the second no later than "
              "the merge threshold after the previous one, are ONE step of a walk. Only reads are merged: two identical "
              "writes are two actions. The request counts are not touched, and the concrete path is used in memory only")
EDGE_RULE = ("a walk counts only if all its calls are inside the period (outside the excluded windows); a session that "
             "began before the period is seen from its start")


def _text(span: dict, name: str) -> str:
    for a in span.get("attributes") or []:
        if a.get("key") == name:
            return _label_value(a)
    return ""


def _spansets(trace: dict) -> list:
    return trace.get("spanSets") or ([trace["spanSet"]] if trace.get("spanSet") else [])


def _search(backend, query: str, a: int, b: int, attribute: str):
    """(rows, trace ids, trace list full, a span set cut) of one slice. A row: (session, start ns, method, route, path)."""
    doc = backend.get("/api/search", {"q": query, "start": a, "end": b, "limit": LIMIT, "spss": SPSS})
    traces = doc.get("traces") or []
    rows, cut = [], False
    for t in traces:
        for ss in _spansets(t):
            spans = ss.get("spans") or []
            if int(ss.get("matched") or len(spans)) > len(spans):
                cut = True
            for sp in spans:
                ns = int(sp.get("startTimeUnixNano") or 0)
                if not (a * 10**9 <= ns < b * 10**9):
                    continue                                          # a span of an overlapping trace, outside the slice
                rows.append(_row(sp, ns, attribute))
    return rows, [str(t["traceID"]) for t in traces if t.get("traceID")], len(traces) >= LIMIT, cut


def _row(span: dict, ns: int, attribute: str) -> tuple:
    return (_text(span, attribute), ns, (_text(span, "http.request.method") or _text(span, "http.method")).upper(),
            _text(span, "http.route"), _text(span, "url.path") or _text(span, "http.target"),
            _text(span, "http.response.status_code"))


def _whole_traces(backend, ids: list, ctx, a: int, b: int) -> list:
    """The rows of [a, b) taken from WHOLE traces. Tempo's search keeps, for a trace stored in parts (blocks), the spans of
    one part only, and says nothing: the trace API puts the parts together."""
    rows = []
    for trace_id in ids:
        for service, library, span, _ in backend.spans(trace_id):
            ns = int(span.get("startTimeUnixNano") or 0)
            if (service == ctx.service and span.get("kind") == "SPAN_KIND_SERVER" and library not in ctx.excluded
                    and _text(span, ctx.attribute) and a * 10**9 <= ns < b * 10**9):
                rows.append(_row(span, ns, ctx.attribute))
    return rows


class Ctx:
    def __init__(self, service, excluded, attribute, query, counted):
        self.service, self.excluded, self.attribute, self.query, self.counted = service, set(excluded), attribute, query, counted
        self.slices: list = []
        self.whole = 0                                                # seconds read from whole traces


def read_slice(backend, ctx, a: int, b: int) -> list:
    """The rows of [a, b), exact or cut in two. One second whose search is short of the metrics is read from whole traces;
    one that still disagrees (or whose trace list is full) refuses."""
    rows, ids, full, cut = _search(backend, ctx.query, a, b, ctx.attribute)
    counted = sum(backend.count(ctx.counted, (), a, b).values())
    if not full and not cut and len(rows) == counted:
        ctx.slices.append((a, b))
        return rows
    if b - a > MIN_SLICE_S:
        mid = a + (b - a) // 2
        return read_slice(backend, ctx, a, mid) + read_slice(backend, ctx, mid, b)
    if not full:
        rows = _whole_traces(backend, ids, ctx, a, b)
        if len(rows) == counted:
            ctx.slices.append((a, b))
            ctx.whole += 1
            return rows
    why = ("the trace list reached the backend's limit" if full else
           f"the whole traces give {len(rows)} spans, the metrics {counted}")
    raise TrafficError(f"the calls of {traffic.iso(a)} to {traffic.iso(b)} cannot be read exactly: {why}")


def call_key(method: str, route: str, path: str, templates: list) -> str:
    """The call as the route rows name it: METHOD + the route (http.route, else the path folded into a route the service
    reports, else the path)."""
    if route:
        return f"{method} {_route_name(route)}"
    if path.startswith("/"):
        normal = normalize_api_path(path)
        return f"{method} {_fold(normal, templates) or normal}"
    return f"{method} ?"


def status_kind(status: str) -> str:
    """The response status of a request in one word: 2xx ok, 3xx redirected, 4xx/5xx failed, no status (or no number) unknown."""
    try:
        code = int(float(status))
    except (TypeError, ValueError):
        return "unknown"
    return "failed" if code >= 400 else "redirected" if code >= 300 else "ok" if code >= 200 else "unknown"


def walk_ends(times: list, calls: list, pattern: list, max_gap_ns: int | None) -> list:
    """The position of the last call of each walk: the pattern found one time after the other without sharing a call, in
    order, anything between; with a gap bound, two neighbouring calls of the pattern no further apart than it."""
    if not pattern:
        return []
    n, start, found = len(calls), 0, []
    while start < n:
        end = _earliest_end(times, calls, pattern, start, max_gap_ns)
        if end is None:
            break
        found.append(end)
        start = end + 1
    return found


def walks(times: list, calls: list, pattern: list, max_gap_ns: int | None) -> int:
    """How many times the pattern is walked (see walk_ends)."""
    return len(walk_ends(times, calls, pattern, max_gap_ns))


def _earliest_end(times, calls, pattern, start, max_gap_ns):
    if max_gap_ns is None:                                            # the leftmost match also ends first
        i = 0
        for j in range(start, len(calls)):
            if calls[j] == pattern[i]:
                i += 1
                if i == len(pattern):
                    return j
        return None
    reach = [j for j in range(start, len(calls)) if calls[j] == pattern[0]]
    for element in pattern[1:]:
        nxt = set()
        for i in reach:
            for j in range(i + 1, len(calls)):
                if times[j] - times[i] > max_gap_ns:
                    break
                if calls[j] == element:
                    nxt.add(j)
        reach = sorted(nxt)
        if not reach:
            return None
    return reach[0] if reach else None


def read_sessions(backend, opts, pieces: list, excluded: list, rows: Counter, patterns: list, routes_from: list) -> dict:
    """The `sessions` section of the traffic file; raises TrafficError when it cannot be exact."""
    attribute = opts.session_attribute
    without = [f"instrumentation:name != {_quoted(n)}" for n in excluded]
    counted = selector(opts.service, *without, f"span.{attribute} != \"\"")
    query = (counted + f" | select(span.{attribute}, span.http.route, span.http.request.method, span.http.method, "
                       "span.url.path, span.http.target, span.http.response.status_code)")
    names = {v for _, kind, v in rows if kind == "route"}
    templates = [(r, _template_segments(r)) for r in sorted(names) if r.startswith("/")]
    ctx = Ctx(opts.service, excluded, attribute, query, counted)
    by_session: dict[str, list] = defaultdict(list)
    with_session: Counter = Counter()
    for a, b in pieces:
        for t in range(a, b, SLICE_S):
            for session, ns, method, route, path, status in read_slice(backend, ctx, t, min(t + SLICE_S, b)):
                key = call_key(method, route, path, templates)
                by_session[session].append((ns, key, path, status))
                with_session[key] += 1
    total = Counter()
    for (method, _kind, value), n in rows.items():
        total[f"{method} {value}"] += n
    wanted = sorted({c for p in patterns for c in p["calls"]})
    for c in wanted:
        if with_session[c] > total[c]:
            raise TrafficError(f"{c}: {with_session[c]} requests have a session but only {total[c]} were counted: the "
                               "route names of the two readings differ, so the requests without a session cannot be told")
    gap = None if opts.max_gap is None else int(opts.max_gap * 10**9)
    merge = int(opts.merge_s * 10**9)
    sequences, close, merged = [], 0, Counter()
    for calls in by_session.values():
        calls.sort()
        close += sum(1 for (t0, *_), (t1, *_) in zip(calls, calls[1:]) if t1 - t0 < CLOSE_NS)
        events, last = [], {}
        for ns, key, path, status in calls:
            ident = (key, path)
            if merge and path and key.startswith("GET ") and ident in last and ns - last[ident] <= merge:
                last[ident] = ns                                      # the same read again: the same action
                merged[key] += 1
                continue
            last[ident] = ns
            events.append((ns, key, status))
        sequences.append(([t for t, _, _ in events], [c for _, c, _ in events], [x for _, _, x in events]))
    out = []
    seen_patterns: set = set()
    for p in patterns:
        key = tuple(p["calls"])
        if not key or key in seen_patterns:
            continue
        seen_patterns.add(key)
        n_sessions = n_walks = 0
        outcome = Counter()                                           # the last call of each walk: ok / redirected / failed / unknown
        for times, calls, statuses in sequences:
            ends = walk_ends(times, calls, list(key), gap)
            n_sessions += bool(ends)
            n_walks += len(ends)
            for j in ends:
                outcome[status_kind(statuses[j])] += 1
        out.append({"calls": list(key), "sessions": n_sessions, "walks": n_walks,
                    "last_status": {k: outcome[k] for k in ("ok", "redirected", "failed", "unknown")},
                    "merged_requests": sum(merged[c] for c in set(key))})
    all_with = sum(with_session.values())
    return {
        "attribute": attribute, "rule": SESSION_RULE, "check": SESSION_CHECK, "edge": EDGE_RULE,
        "slices": len(ctx.slices), "seconds_from_whole_traces": ctx.whole, "sessions": len(sequences),
        "requests_with_session": all_with, "requests_without_session": sum(total.values()) - all_with,
        "calls": [{"call": c, "with_session": with_session[c], "without_session": total[c] - with_session[c],
                   "merged_requests": merged[c]} for c in wanted],
        "merge_rule": MERGE_RULE, "merge_s": opts.merge_s,
        "patterns": out, "max_gap_s": opts.max_gap, "close_pairs": close, "routes_from": routes_from,
    }


def patterns_from_runs(dirs, doc: dict) -> tuple[list, list]:
    """(route patterns, which runs they came from) for the routes of crawl/handoff directories, in the route templates
    of the traffic document read so far: the same code the map uses, so the file and the map agree by construction."""
    import json
    import tempfile
    from pathlib import Path

    from . import flow_map, heat
    if not dirs:
        raise TrafficError("--kinds sessions needs --routes-from: the routes whose sessions are counted")
    runs, info = [], []
    try:
        for i, d in enumerate(dirs, 1):
            run = flow_map.load_run(d)
            if not run.run_id or not run.started_at:
                raise TrafficError(f"{Path(d).name}: the run has no run id or start time, so the map cannot tell later "
                                   "that it is the same run")
            runs.append((f"run {i}", run, str(d)))
            info.append({"run_id": run.run_id, "started_at": run.started_at})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "heat.json"
            path.write_text(json.dumps({k: v for k, v in doc.items() if k != "sessions"}), encoding="utf-8")
            data = flow_map.build(runs, heat_file=path)
    except (flow_map.MapError, heat.HeatFileError, OSError, ValueError) as exc:
        raise TrafficError(f"the routes could not be read: {exc}") from exc
    return flow_map.route_patterns(data), info
