"""Route frequency from sessions (plan item 17): the reader is exact or refuses, matching rules, privacy, and the map."""
import json
import re
import urllib.parse
from collections import Counter

import pytest

from flowscout import flow_map, traffic
from flowscout import traffic_sessions as ts
from flowscout.otel import backend_from_config
from tests.test_flow_map import COMET, ECLIPSE, SOLAR, build, by_label, heat_file, shop_run  # noqa: F401

CFG = backend_from_config({"kind": "tempo", "url": "http://tempo:3200"})
T0 = traffic.epoch("2026-12-10T10:00:00Z")
PRODUCT, ADD, ORDER, CART = "GET /api/products/[productId]", "POST /api/cart", "POST /api/checkout", "GET /api/cart"
SENTINELS = ("SESS-AAA-111", "SESS-BBB-222", "SESS-CCC-333", "SESS-DDD-444")


def status_attr(s):
    return [{"key": "http.response.status_code", "value": {"intValue": str(s["status"])}}] if s.get("status") else []


class Backend:
    """Tempo's search with `select` and its metrics count over spans we know. `overlap`: a search returns every span of
    a trace that has one inside the window (as Tempo does), not only the ones inside it."""

    def __init__(self, spans, overlap=True, off_by=0, spss_max=100):
        self.spans, self.overlap, self.off_by, self.spss_max = spans, overlap, off_by, spss_max
        self.asked = []

    def _in(self, s, a, b):
        return a <= s["t"] < b

    def get(self, path, params):
        self.asked.append(path)
        if path == "/api/search":
            assert params["spss"] <= self.spss_max, "Tempo refuses more than 100 spans per span set"
            mine = [s for s in self.spans if "session" in s and self._in(s, params["start"], params["end"])]
            traces = list(dict.fromkeys(s["trace"] for s in mine))[: params["limit"]]
            out = []
            for t in traces:
                spans = [s for s in self.spans if s["trace"] == t and "session" in s and not s.get("lost")
                         and (self.overlap or self._in(s, params["start"], params["end"]))]
                out.append({"traceID": t, "spanSets": [{"matched": len(spans), "spans": [
                    {"startTimeUnixNano": str(int(s["t"] * 1e9)), "attributes": [
                        {"key": "session.id", "value": {"stringValue": s["session"]}},
                        {"key": "http.route", "value": {"stringValue": s["route"]}},
                        {"key": "http.request.method", "value": {"stringValue": s["method"]}},
                        {"key": "url.path", "value": {"stringValue": s.get("path", "")}}]
                       + status_attr(s)} for s in spans[:params["spss"]]]}]})
            return {"traces": out}
        if path.startswith("/api/traces/"):                               # the whole trace, parts put together
            trace = urllib.parse.unquote(path.rsplit("/", 1)[1])
            return {"batches": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "web"}}]},
                                 "scopeSpans": [{"scope": {"name": "http-lib"}, "spans": [
                                     {"spanId": f"{i}", "kind": "SPAN_KIND_SERVER", "startTimeUnixNano": str(int(s["t"] * 1e9)),
                                      "attributes": [{"key": "session.id", "value": {"stringValue": s["session"]}},
                                                     {"key": "http.route", "value": {"stringValue": s["route"]}},
                                                     {"key": "http.request.method", "value": {"stringValue": s["method"]}},
                                                     {"key": "url.path", "value": {"stringValue": s.get("path", "")}}]
                                      + status_attr(s)}
                                     for i, s in enumerate(self.spans) if s["trace"] == trace and "session" in s]}]}]}
        assert path == "/api/metrics/query"
        n = sum(1 for s in self.spans if "session" in s and self._in(s, params["start"], params["end"])) + self.off_by
        return {"series": [{"labels": [], "value": n}]} if n else {"series": []}


def span(session, t, call, trace=None, **extra):
    method, route = call.split(" ", 1)
    return {"trace": trace or f"tr{t}{call}", "t": T0 + t, "method": method, "route": route, "session": session, **extra}


def options(**kw):
    kw.setdefault("service", "web")
    kw.setdefault("traffic", "load")
    kw.setdefault("sessions", True)
    return traffic.Options(start=T0, end=T0 + 300, **kw)


def rows_for(spans, extra=None):
    """What the route counts would be for these spans (every span has a route here), plus requests with no session."""
    c = Counter()
    for s in spans:
        c[(s["method"], "route", s["route"])] += 1
    for call, n in (extra or {}).items():
        m, r = call.split(" ", 1)
        c[(m, "route", r)] += n
    return c


def read(spans, patterns, extra=None, backend=None, **kw):
    b = backend or Backend(spans)
    pats = [{"calls": p, "route": f"r{i}", "n": len(p)} for i, p in enumerate(patterns)]
    return ts.read_sessions(traffic.Tempo(CFG, b.get), options(**kw), [(T0, T0 + 300)], [], rows_for(spans, extra), pats,
                            [{"run_id": "r1", "started_at": "t"}])


def journey(session, calls, start=0, step=10):
    return [span(session, start + i * step, c) for i, c in enumerate(calls)]


# ------------------------------------------------------------------------------------------------ matching rules
def test_a_walk_is_the_pattern_in_order_with_anything_between_and_a_walk_does_not_share_calls():
    seq = [PRODUCT, CART, ADD, PRODUCT, ADD, ORDER, CART, ORDER]
    t = list(range(len(seq)))
    assert ts.walks(t, seq, [PRODUCT, ADD, ORDER], None) == 1                  # in between: cart reads
    assert ts.walks(t, seq, [PRODUCT, ADD], None) == 2                        # the same route twice: two walks
    assert ts.walks(t, seq, [ADD, PRODUCT], None) == 1                        # order matters
    assert ts.walks(t, [ORDER, ADD, PRODUCT], [PRODUCT, ADD, ORDER], None) == 0
    assert ts.walks(t, [PRODUCT, PRODUCT, PRODUCT], [PRODUCT, PRODUCT], None) == 1    # a call is in one walk only
    assert ts.walks(t, seq, [], None) == 0


def test_a_gap_bound_needs_the_calls_of_a_walk_close_together_and_finds_a_walk_a_greedy_start_would_miss():
    s = 10**9
    # product at 0 s, product at 100 s, add at 101 s: the walk starts at the SECOND product
    t = [0, 100 * s, 101 * s]
    calls = [PRODUCT, PRODUCT, ADD]
    assert ts.walks(t, calls, [PRODUCT, ADD], None) == 1
    assert ts.walks(t, calls, [PRODUCT, ADD], 5 * s) == 1
    assert ts.walks(t, calls, [PRODUCT, ADD], 0) == 0
    assert ts.walks([0, 50 * s], [PRODUCT, ADD], [PRODUCT, ADD], 10 * s) == 0   # too far apart
    assert ts.walks([0, 50 * s], [PRODUCT, ADD], [PRODUCT, ADD], None) == 1


# ------------------------------------------------------------------------------------------------ the reader
def test_sessions_are_counted_per_pattern_not_exclusively_and_repeats_count_once_as_a_session():
    spans = (journey("A", [PRODUCT, ADD, ORDER]) + journey("B", [PRODUCT, ADD], 100) + journey("C", [ADD], 200)
             + journey("D", [PRODUCT, ADD, PRODUCT, ADD, ORDER, ORDER], 20))
    out = read(spans, [[PRODUCT, ADD, ORDER], [PRODUCT, ADD], [ADD]])
    got = {tuple(p["calls"]): (p["sessions"], p["walks"]) for p in out["patterns"]}
    assert got == {(PRODUCT, ADD, ORDER): (2, 2), (PRODUCT, ADD): (3, 4), (ADD,): (4, 5)}
    assert out["sessions"] == 4 and out["requests_without_session"] == 0


def test_a_request_without_a_session_is_counted_and_named_per_call_never_dropped():
    spans = journey("A", [PRODUCT, ADD])
    out = read(spans, [[PRODUCT, ADD]], extra={ADD: 3, CART: 5})
    calls = {c["call"]: (c["with_session"], c["without_session"]) for c in out["calls"]}
    assert calls == {ADD: (1, 3), PRODUCT: (1, 0)}
    assert out["requests_with_session"] == 2 and out["requests_without_session"] == 8


def test_spans_of_a_trace_that_overlaps_the_slice_edge_are_counted_once_in_their_own_slice():
    # one trace, spans at 55 s and 65 s: the slices are 0-60 and 60-120; the search of each returns both
    spans = [span("A", 55, PRODUCT, trace="x"), span("A", 65, ADD, trace="x")]
    out = read(spans, [[PRODUCT, ADD]])
    assert out["requests_with_session"] == 2 and out["patterns"][0]["sessions"] == 1


def test_a_slice_that_reaches_the_backends_limit_is_cut_and_the_answer_is_the_same(monkeypatch):
    spans = [x for i in range(12) for x in journey(f"S{i}", [PRODUCT, ADD], i * 7, 3)]
    whole = read(spans, [[PRODUCT, ADD]])
    monkeypatch.setattr(ts, "LIMIT", 5)
    cut = read(spans, [[PRODUCT, ADD]])
    assert {k: whole[k] for k in ("patterns", "sessions", "requests_with_session")} == \
           {k: cut[k] for k in ("patterns", "sessions", "requests_with_session")}
    assert cut["slices"] > whole["slices"]


def test_one_second_that_still_reaches_the_limit_refuses_the_section(monkeypatch):
    spans = [span(f"S{i}", 3, ADD, trace=f"x{i}") for i in range(6)]        # six traces in one second
    monkeypatch.setattr(ts, "LIMIT", 5)
    with pytest.raises(traffic.TrafficError, match="limit"):
        read(spans, [[ADD]])


def test_a_search_that_disagrees_with_the_metrics_refuses_instead_of_guessing():
    spans = journey("A", [PRODUCT, ADD])
    with pytest.raises(traffic.TrafficError, match="cannot be read exactly"):
        read(spans, [[PRODUCT, ADD]], backend=Backend(spans, off_by=1))


def test_a_second_the_search_loses_spans_in_is_read_from_the_whole_traces_and_counted_exactly():
    """Tempo keeps one part of a trace stored in several blocks and says nothing (seen live: a 15 s trace lost its
    checkout span); the metrics still count it."""
    spans = journey("A", [PRODUCT, ADD], 0, 1) + journey("B", [PRODUCT, ADD, ORDER], 100, 1)
    for x in spans:
        x["trace"] = "long" if x["session"] == "B" else x["trace"]
    spans[-1]["lost"] = True                                          # the checkout span of trace "long"
    # the metrics count all, the search misses one: Backend.count must count the lost span too
    class Lossy(Backend):
        def get(self, path, params):
            if path == "/api/metrics/query":
                n = sum(1 for s in self.spans if "session" in s and self._in(s, params["start"], params["end"]))
                return {"series": [{"labels": [], "value": n}]} if n else {"series": []}
            return super().get(path, params)
    out = read(spans, [[PRODUCT, ADD, ORDER], [PRODUCT, ADD]], backend=Lossy(spans))
    got = {tuple(p["calls"]): p["sessions"] for p in out["patterns"]}
    assert got == {(PRODUCT, ADD, ORDER): 1, (PRODUCT, ADD): 2} and out["seconds_from_whole_traces"] >= 1


def test_a_second_whole_traces_cannot_explain_refuses_and_names_the_second():
    spans = journey("A", [PRODUCT, ADD])
    with pytest.raises(traffic.TrafficError, match=r"the whole traces give 1 spans, the metrics 2"):
        read(spans, [[PRODUCT, ADD]], backend=Backend(spans, off_by=1))


def test_a_span_set_that_holds_fewer_spans_than_it_matched_is_read_from_the_whole_traces():
    spans = journey("A", [PRODUCT, ADD])

    class Cut(Backend):
        def get(self, path, params):
            doc = super().get(path, params)
            for t in doc.get("traces", []):
                t["spanSets"][0]["matched"] += 1
            return doc
    out = read(spans, [[PRODUCT, ADD]], backend=Cut(spans))
    assert out["patterns"][0]["sessions"] == 1 and out["seconds_from_whole_traces"] >= 1


def test_the_gap_bound_is_recorded_and_applied():
    spans = journey("A", [PRODUCT, ADD], 0, 100)
    assert read(spans, [[PRODUCT, ADD]])["patterns"][0]["sessions"] == 1
    out = read(spans, [[PRODUCT, ADD]], max_gap=30)
    assert out["patterns"][0]["sessions"] == 0 and out["max_gap_s"] == 30


def test_calls_too_close_for_the_clock_to_order_are_counted_as_a_check_value():
    spans = [span("A", 0, PRODUCT), {**span("A", 0, ADD), "t": T0 + 0.001}]
    assert read(spans, [[PRODUCT, ADD]])["close_pairs"] == 1


# ------------------------------------------------------------------------------------------------ privacy
def test_no_session_id_reaches_the_section_or_an_error_message():
    spans = [x for i, sid in enumerate(SENTINELS) for x in journey(sid, [PRODUCT, ADD], i * 5)]
    out = read(spans, [[PRODUCT, ADD]])
    text = json.dumps(out)
    assert not any(s in text for s in SENTINELS) and out["sessions"] == 4
    with pytest.raises(traffic.TrafficError) as exc:
        read(spans, [[PRODUCT, ADD]], backend=Backend(spans, off_by=1))
    assert not any(s in str(exc.value) for s in SENTINELS)


def test_the_traffic_file_written_by_the_command_has_no_session_id(tmp_path, monkeypatch, capsys):
    from tests.test_traffic_components import FakeShop, span as sp
    from tests.test_traffic_components import T0 as T
    shop = []
    for i in range(120):
        shop.append(sp("web", f"t{i}", f"{i}w", "", T + i * 5, name="GET /api/cart", http__request__method="GET",
                       http__route="/api/cart", session__id=SENTINELS[i % 4]))
    backend = FakeShop(shop)
    orig = backend.get

    def get(path, params):
        doc = orig(path, params)
        if path == "/api/search" and "select(" in params["q"]:
            found = backend._select(params["q"].split(" | ")[0], params["start"], params["end"])
            doc = {"traces": [{"traceID": s["trace"], "spanSets": [{"matched": 1, "spans": [{
                "startTimeUnixNano": str(int(s["start"] * 1e9)), "attributes": [
                    {"key": "session.id", "value": {"stringValue": s["attrs"]["session.id"]}},
                    {"key": "http.route", "value": {"stringValue": "/api/cart"}},
                    {"key": "http.request.method", "value": {"stringValue": "GET"}}]}]}]} for s in found]}
        return doc
    monkeypatch.setattr(traffic.time, "time", lambda: traffic.epoch("2026-12-20T00:00:00Z"))
    monkeypatch.setattr(ts, "patterns_from_runs", lambda dirs, doc: ([{"calls": ["GET /api/cart"], "route": "r0", "n": 1}],
                                                                     [{"run_id": "r1", "started_at": "t"}]))
    doc, _ = traffic.read(traffic.Tempo(__import__("tests.test_traffic_components", fromlist=["CFG"]).CFG, get),
                          traffic.Options(service="web", start=T, end=T + 600, traffic="load", no_gateway_check=True,
                                          sessions=True, routes_from=("x",), merge_s=0.5))
    assert doc["sessions"]["sessions"] == 4 and doc["sessions"]["patterns"][0]["sessions"] == 4
    assert not any(s in json.dumps(doc) for s in SENTINELS)
    assert "sessions" in doc["read_options"]["kinds"]
    assert doc["read_options"]["session_merge_s"] == 0.5 and doc["sessions"]["merge_s"] == 0.5 and doc["sessions"]["merge_rule"]


def test_a_section_that_cannot_be_exact_is_named_in_kinds_missing_and_the_rest_is_written(tmp_path, monkeypatch):
    from tests.test_traffic_components import CFG as C2, FakeShop, T0 as T, span as sp
    shop = [sp("web", f"t{i}", f"{i}w", "", T + i * 5, name="GET /api/cart", http__request__method="GET",
               http__route="/api/cart", session__id="S") for i in range(120)]
    backend = FakeShop(shop)
    monkeypatch.setattr(traffic.time, "time", lambda: traffic.epoch("2026-12-20T00:00:00Z"))
    doc, _ = traffic.read(traffic.Tempo(C2, backend.get), traffic.Options(service="web", start=T, end=T + 600, traffic="load",
                                                                          no_gateway_check=True, sessions=True))
    assert "sessions" not in doc and "needs --routes-from" in doc["kinds_missing"]["sessions"] and doc["routes"]


# ------------------------------------------------------------------------------------------------ the map
def with_sessions(tmp_path, run, patterns, calls=(), routes_from=None, **extra):
    section = {"attribute": "session.id", "rule": "r", "check": "c", "edge": "e", "slices": 5, "sessions": 9,
               "requests_with_session": 10, "requests_without_session": 0, "calls": list(calls),
               "patterns": [{"calls": list(c), "sessions": s, "walks": w} for c, s, w in patterns], "max_gap_s": None,
               "close_pairs": 0, "routes_from": routes_from if routes_from is not None else [{"run_id": run.run_id, "started_at": run.started_at}]}
    return flow_map.build([("r", run, "d")], heat_file=heat_file(tmp_path, sessions=section, **extra))


def a_run():
    run = shop_run()
    run.run_id, run.started_at = "run-1", "2026-12-10T10:00:00Z"
    return run


def by_text(data, start):
    return next(r for r in data["routes"] if r["text"].startswith(start) or start in r["text"])


def test_a_route_says_how_many_sessions_walked_it_and_how_many_times_in_the_same_line(tmp_path):
    full = (PRODUCT, ADD, ORDER)
    data = with_sessions(tmp_path, a_run(), [(full, 4, 29), ((PRODUCT, PRODUCT), 7, 9)], traffic="demo load generator")
    r = next(r for r in data["routes"] if r["sessions"] and r["sessions"]["calls"] == list(full))
    assert r["sessions"]["text"].startswith("4 visitors (sessions) walked it, 29 times in total in ")
    assert any("traffic: demo load generator" in l and "a session counts on every route it matches" in l for l in r["sessions"]["lines"])
    html = flow_map.render(data)
    assert "4 visitors (sessions) walked it, 29 times in total" in html and "7 visitors (sessions) walked it, 9 times in total" in html


def test_a_route_with_no_request_of_its_own_says_why_and_is_never_zero(tmp_path):
    data = with_sessions(tmp_path, a_run(), [((PRODUCT, ADD, ORDER), 4, 29)])
    quiet = [r for r in data["routes"] if r["sessions"] and not r["sessions"]["calls"]]
    assert quiet and all(r["sessions"]["text"].startswith("no number: no step of this route makes a request of its own")
                         and "0" not in r["sessions"]["text"].split(":")[0] for r in quiet)


def test_a_pattern_the_file_does_not_have_is_no_number_and_says_so(tmp_path):
    data = with_sessions(tmp_path, a_run(), [((CART,), 3, 3)])
    assert all(r["sessions"]["text"].startswith("no number: ") for r in data["routes"])
    assert any("not in this traffic file" in r["sessions"]["text"] for r in data["routes"])


def test_a_partial_match_says_k_of_n_and_a_full_one_does_not(tmp_path):
    from tests.test_blast import fp, make_run, step
    from tests.test_flow_map import COMMON, with_pairs
    f = lambda: with_pairs(fp(COMMON + ["cart", "catalog"], instances=[]), [])                       # noqa: E731
    call = lambda m, path: {"method": m, "path": path, "status": 200, "count": 1}                    # noqa: E731
    reads = call("GET", "/api/cart")
    run = make_run([step('Open "Cart icon"', f(), [reads], sig="icon"), step(SOLAR, f(), [call("GET", "/api/products/{id}"), reads], sig="solar")],
                   [step(COMET, f(), [call("GET", "/api/products/{id}"), reads], sig="comet"), step('Click "Add To Cart"', f(), [call("POST", "/api/cart"), reads], sig="add")])
    run.run_id, run.started_at = "run-1", "2026-12-10T10:00:00Z"
    data = with_sessions(tmp_path, run, [((PRODUCT,), 7, 9), ((PRODUCT, ADD), 4, 4)])
    partial, full = sorted(data["routes"], key=lambda r: len(r["sessions"]["calls"]))
    assert [l for l in partial["sessions"]["lines"] if l.startswith("matched on")] == ["matched on 1 of 2 steps (the others make no request of their own)"]
    assert not [l for l in full["sessions"]["lines"] if l.startswith("matched on")]


def test_two_routes_with_an_identical_template_are_one_number_marked_cannot_be_told_apart(tmp_path):
    from tests.test_blast import fp, make_run, step
    from tests.test_flow_map import COMMON, with_pairs
    f = lambda: with_pairs(fp(COMMON + ["cart", "catalog"], instances=[]), [])                       # noqa: E731
    call = lambda m, path: {"method": m, "path": path, "status": 200, "count": 1}                    # noqa: E731
    reads = call("GET", "/api/cart")
    run = make_run([step(SOLAR, f(), [call("GET", "/api/products/{id}"), reads], sig="solar")],
                   [step(COMET, f(), [call("GET", "/api/products/{id}"), reads], sig="comet")])
    run.run_id, run.started_at = "run-1", "2026-12-10T10:00:00Z"
    data = with_sessions(tmp_path, run, [((PRODUCT,), 5, 6)])
    a, b = data["routes"]
    assert a["sessions"]["n"] == b["sessions"]["n"] == 5
    for me, other in ((a, b), (b, a)):
        line = next(l for l in me["sessions"]["lines"] if l.startswith("same requests as"))
        assert other["text"] in line and "traffic cannot tell these routes apart" in line and "not of this route alone" in line
    top = [f for f in data["findings"] if f.startswith("Most visitors (sessions)")]
    assert len(top) == 1 and "2 routes" in top[0] and "cannot tell them apart" in top[0]


def test_requests_without_a_session_make_the_number_at_least_and_the_line_says_why(tmp_path):
    full = (PRODUCT, ADD, ORDER)
    data = with_sessions(tmp_path, a_run(), [(full, 4, 29)], calls=[{"call": ORDER, "with_session": 29, "without_session": 3},
                                                                   {"call": ADD, "with_session": 30, "without_session": 0}])
    r = next(r for r in data["routes"] if r["sessions"]["calls"] == list(full))
    assert r["sessions"]["text"].startswith("at least 4 visitors (sessions) walked it, at least 29 times in total")
    assert any("3 requests of POST /api/checkout carried no session" in l for l in r["sessions"]["lines"])
    assert any(f.startswith("Most visitors (sessions), at least 4,") for f in data["findings"])
    assert "so the numbers do not add up" in data["routes_note"] and "needs session data" not in data["routes_note"]


def test_a_file_read_for_other_runs_shows_no_route_numbers_and_says_so_in_words(tmp_path):
    data = with_sessions(tmp_path, a_run(), [((PRODUCT, ADD, ORDER), 4, 29)],
                         routes_from=[{"run_id": "other", "started_at": "2026-01-01T00:00:00Z"}])
    assert all(r["sessions"] is None for r in data["routes"])
    assert "read for other runs than the ones this map is built from" in data["routes_note"] and "other at 2026-01-01" in data["routes_note"]
    assert not any(f.startswith("Most visitors (sessions)") for f in data["findings"])


def test_a_section_that_could_not_be_read_is_named_on_the_map_and_no_section_keeps_the_old_note(tmp_path):
    data = build()
    assert "needs session data" in data["routes_note"] and all(r["sessions"] is None for r in data["routes"])
    run = a_run()
    data = flow_map.build([("r", run, "d")], heat_file=heat_file(tmp_path, kinds_missing={"sessions": "one second reached the limit"}))
    assert data["routes_note"] == "the sessions of the routes were not read: one second reached the limit"


def test_the_key_finding_names_the_most_walked_pattern_with_every_route_that_shares_it(tmp_path):
    data = with_sessions(tmp_path, a_run(), [((PRODUCT, ADD, ORDER), 4, 29), ((PRODUCT, PRODUCT), 7, 9)])
    top = [f for f in data["findings"] if f.startswith("Most visitors (sessions)")]
    assert len(top) == 1 and ", 7," in top[0] and f"{PRODUCT} → {PRODUCT}" in top[0]


def test_a_tie_between_two_patterns_names_both(tmp_path):
    data = with_sessions(tmp_path, a_run(), [((PRODUCT, ADD, ORDER), 7, 29), ((PRODUCT, PRODUCT), 7, 9)])
    assert len([f for f in data["findings"] if f.startswith("Most visitors (sessions)")]) == 2


def test_the_patterns_a_traffic_run_computes_are_the_ones_the_map_looks_up(tmp_path):
    """The reader and the map call one function: a pattern written for a run is found by that run's map."""
    run = a_run()
    data = flow_map.build([("r", run, "d")], heat_file=heat_file(tmp_path))
    pats = flow_map.route_patterns(data)
    patterns = [(tuple(p["calls"]), 3 + i, 3 + i) for i, p in enumerate(pats) if p["calls"]]
    again = with_sessions(tmp_path, run, patterns)
    for p, r in zip(flow_map.route_patterns(again), again["routes"]):
        assert (r["sessions"]["n"] > 0) == bool(p["calls"] and any(tuple(p["calls"]) == c for c, _, _ in patterns))


def test_a_route_named_index_by_next_js_and_a_call_with_only_a_path_are_matched_like_the_route_rows():
    s = span("A", 0, "GET /api/products/[productId]/index") 
    p = {**span("A", 10, ADD), "route": ""}
    p["path"] = "/api/cart"
    q = {**span("A", 20, PRODUCT), "route": ""}
    q["path"] = "/api/products/HQTGWGPNH4"                              # a path with an id: folded into the route template
    spans = [s, p, q]
    b = Backend(spans)
    base = b.get
    spans_by_time = {int(x["t"] * 1e9): x.get("path", "") for x in spans}

    def get(path, params):                                            # the path-only span has no route attribute
        doc = base(path, params)
        for t in doc.get("traces", []):
            for ss in t["spanSets"]:
                for sp in ss["spans"]:
                    if sp["attributes"][1]["value"]["stringValue"] == "":
                        sp["attributes"].append({"key": "url.path", "value": {"stringValue": spans_by_time[int(sp["startTimeUnixNano"])]}})
        return doc
    b.get = get
    rows = Counter({("GET", "route", "/api/products/[productId]"): 2, ("POST", "route", "/api/cart"): 1})
    out = ts.read_sessions(traffic.Tempo(CFG, get), options(), [(T0, T0 + 300)], [], rows,
                           [{"calls": [PRODUCT, ADD, PRODUCT], "route": "r", "n": 3}], [])
    assert out["patterns"][0]["sessions"] == 1 and out["patterns"][0]["walks"] == 1


def test_calls_are_put_in_order_by_time_not_by_the_order_the_backend_returns_them():
    spans = list(reversed(journey("A", [PRODUCT, ADD, ORDER])))
    assert read(spans, [[PRODUCT, ADD, ORDER]])["patterns"][0]["sessions"] == 1


def test_two_routes_with_one_pattern_are_one_row_in_the_file():
    out = read(journey("A", [PRODUCT, ADD]), [[PRODUCT, ADD], [PRODUCT, ADD]])
    assert len(out["patterns"]) == 1


def test_more_requests_with_a_session_than_counted_means_the_two_readings_name_routes_differently_and_refuses():
    spans = journey("A", [PRODUCT, ADD])
    with pytest.raises(traffic.TrafficError, match="route names of the two readings differ"):
        ts.read_sessions(traffic.Tempo(CFG, Backend(spans).get), options(), [(T0, T0 + 300)], [],
                         Counter({("GET", "route", "/api/products/[productId]"): 1}),
                         [{"calls": [PRODUCT, ADD], "route": "r", "n": 2}], [])


def test_a_pattern_nobody_walked_is_a_true_zero_said_in_words_and_never_a_finding(tmp_path):
    data = with_sessions(tmp_path, a_run(), [((PRODUCT, ADD, ORDER), 0, 0)])
    zero = next(r for r in data["routes"] if r["sessions"]["calls"])
    assert zero["sessions"]["text"].startswith("no visitor (session) walked it in ")
    assert not any(f.startswith("Most visitors (sessions)") for f in data["findings"])


# ------------------------------------------------------------------------------------------------ one action, not one request
def at(session, t, call, path, trace=None):
    return {**span(session, t, call, trace=trace or f"x{session}{t}{call}"), "path": path}


def test_a_page_asking_for_the_same_read_twice_within_the_threshold_is_one_step():
    spans = [at("A", 0, PRODUCT, "/api/products/P1"), at("A", 0.01, PRODUCT, "/api/products/P1"), at("A", 5, ADD, "/api/cart")]
    out = read(spans, [[PRODUCT], [PRODUCT, PRODUCT], [PRODUCT, ADD]])
    got = {tuple(p["calls"]): (p["sessions"], p["walks"], p["merged_requests"]) for p in out["patterns"]}
    assert got == {(PRODUCT,): (1, 1, 1), (PRODUCT, PRODUCT): (0, 0, 1), (PRODUCT, ADD): (1, 1, 1)}
    assert out["requests_with_session"] == 3                             # the request counts are not touched


def test_the_same_read_of_another_object_or_after_the_threshold_is_another_action():
    other = [at("A", 0, PRODUCT, "/api/products/P1"), at("A", 0.5, PRODUCT, "/api/products/P2")]
    assert read(other, [[PRODUCT, PRODUCT]])["patterns"][0]["sessions"] == 1
    late = [at("A", 0, PRODUCT, "/api/products/P1"), at("A", 1.5, PRODUCT, "/api/products/P1")]
    out = read(late, [[PRODUCT, PRODUCT]])
    assert out["patterns"][0]["sessions"] == 1 and out["patterns"][0]["merged_requests"] == 0


def test_identical_writes_are_never_merged_two_adds_are_two_actions():
    spans = [at("A", 0, ADD, "/api/cart"), at("A", 0.01, ADD, "/api/cart")]
    out = read(spans, [[ADD, ADD], [ADD]])
    got = {tuple(p["calls"]): (p["sessions"], p["walks"], p["merged_requests"]) for p in out["patterns"]}
    assert got == {(ADD, ADD): (1, 1, 0), (ADD,): (1, 2, 0)}


def test_the_threshold_is_a_setting_zero_merges_nothing_and_it_is_recorded_with_the_rule():
    spans = [at("A", 0, PRODUCT, "/api/products/P1"), at("A", 0.01, PRODUCT, "/api/products/P1")]
    assert read(spans, [[PRODUCT, PRODUCT]], merge_s=0)["patterns"][0]["sessions"] == 1
    out = read(spans, [[PRODUCT, PRODUCT]], merge_s=0.005)
    assert out["patterns"][0]["sessions"] == 1 and out["merge_s"] == 0.005 and "ONE step of a walk" in out["merge_rule"]
    assert read(spans, [[PRODUCT, PRODUCT]])["merge_s"] == 1.0


def test_a_request_with_no_path_is_never_merged_there_is_nothing_to_say_it_is_the_same():
    spans = [at("A", 0, PRODUCT, ""), at("A", 0.01, PRODUCT, "")]
    assert read(spans, [[PRODUCT, PRODUCT]])["patterns"][0]["sessions"] == 1


def test_repeats_chain_each_within_the_threshold_of_the_one_before():
    spans = [at("A", i * 0.6, PRODUCT, "/api/products/P1") for i in range(4)]
    out = read(spans, [[PRODUCT]])
    assert out["patterns"][0]["walks"] == 1 and out["patterns"][0]["merged_requests"] == 3


def test_the_concrete_path_stays_in_memory_the_section_and_an_error_do_not_carry_it():
    secret = "/api/products/SECRETPRODUCT-9"
    spans = [at("A", 0, PRODUCT, secret), at("A", 0.01, PRODUCT, secret)]
    out = read(spans, [[PRODUCT]])
    assert "SECRETPRODUCT" not in json.dumps(out) and out["patterns"][0]["merged_requests"] == 1
    with pytest.raises(traffic.TrafficError) as exc:
        read(spans, [[PRODUCT]], backend=Backend(spans, off_by=1))
    assert "SECRETPRODUCT" not in str(exc.value)


def test_the_map_says_how_many_requests_were_merged_and_under_what_rule(tmp_path):
    data = with_sessions(tmp_path, a_run(), [((PRODUCT, ADD, ORDER), 4, 29)])
    assert not any("merged as repeats" in l for r in data["routes"] for l in (r["sessions"] or {}).get("lines", []))
    from tests.test_flow_map import heat_file as hf
    run = a_run()
    sec = {"attribute": "session.id", "rule": "r", "check": "c", "edge": "e", "slices": 1, "sessions": 1, "requests_with_session": 1,
           "requests_without_session": 0, "calls": [], "merge_s": 1.0, "close_pairs": 0, "max_gap_s": None,
           "patterns": [{"calls": [PRODUCT, ADD, ORDER], "sessions": 4, "walks": 29, "merged_requests": 7}],
           "routes_from": [{"run_id": run.run_id, "started_at": run.started_at}]}
    data = flow_map.build([("r", run, "d")], heat_file=hf(tmp_path, sessions=sec))
    mine = next(r for r in data["routes"] if r["sessions"]["calls"] == [PRODUCT, ADD, ORDER])
    assert any(l == "7 requests of these calls were merged as repeats (identical reads of one session within 1 s are one action)"
               for l in mine["sessions"]["lines"])


# ------------------------------------------------------------------------------------------------ success of the last step
def test_the_last_call_of_each_walk_is_counted_ok_redirected_failed_or_unknown():
    spans = []
    for i, status in enumerate([200, 500, 308, None, 404, 201]):
        spans += [span(f"S{i}", 0, PRODUCT), span(f"S{i}", 10, ORDER, **({"status": status} if status else {}))]
    got = read(spans, [[PRODUCT, ORDER]])["patterns"][0]
    assert got["walks"] == 6 and got["last_status"] == {"ok": 2, "redirected": 1, "failed": 2, "unknown": 1}


def test_a_status_is_taken_from_the_last_call_of_the_walk_not_from_an_earlier_one():
    spans = [span("S", 0, PRODUCT, status=500), span("S", 10, ORDER, status=200), span("T", 0, PRODUCT, status=200),
             span("T", 10, ORDER, status=503)]
    assert read(spans, [[PRODUCT, ORDER]])["patterns"][0]["last_status"] == {"ok": 1, "redirected": 0, "failed": 1, "unknown": 0}


def test_a_status_read_from_whole_traces_is_counted_too():
    spans = [span("S", 0, PRODUCT, trace="a"), span("S", 10, ORDER, trace="b", status=500, lost=True)]
    got = read(spans, [[PRODUCT, ORDER]])
    assert got["seconds_from_whole_traces"] >= 1 and got["patterns"][0]["last_status"]["failed"] == 1


@pytest.mark.parametrize("code,kind", [("200", "ok"), ("204", "ok"), ("300", "redirected"), ("301", "redirected"), ("308", "redirected"), ("399", "redirected"),
                                       ("400", "failed"), ("500", "failed"), ("", "unknown"), ("x", "unknown"), ("100", "unknown")])
def test_status_kind_boundaries(code, kind):
    assert ts.status_kind(code) == kind


def with_status(tmp_path, status, last=None):
    run = a_run()
    full = (PRODUCT, ADD, ORDER)
    section = {"attribute": "session.id", "rule": "r", "check": "c", "edge": "e", "slices": 5, "sessions": 9,
               "requests_with_session": 10, "requests_without_session": 0, "calls": [],
               "patterns": [{"calls": list(full), "sessions": 4, "walks": 29, **({"last_status": status} if status is not None else {})}],
               "max_gap_s": None, "close_pairs": 0, "routes_from": [{"run_id": run.run_id, "started_at": run.started_at}]}
    data = flow_map.build([("r", run, "d")], heat_file=heat_file(tmp_path, sessions=section))
    return next(r for r in data["routes"] if r["sessions"]["calls"] == list(full))


def test_the_count_says_how_many_of_the_walks_failed_and_how_many_were_redirected(tmp_path):
    r = with_status(tmp_path, {"ok": 24, "redirected": 3, "failed": 2, "unknown": 0})
    assert r["sessions"]["text"].startswith("4 visitors (sessions) walked it, 29 times in total, of which 2 failed (status 400 or more) and 3 redirected in ")
    r = with_status(tmp_path, {"ok": 29, "redirected": 0, "failed": 0, "unknown": 0})
    assert ", of which 0 failed (status 400 or more) in " in r["sessions"]["text"] and "redirected" not in r["sessions"]["text"]


def test_a_success_that_cannot_be_known_is_said_not_shown_as_zero_failures(tmp_path):
    r = with_status(tmp_path, {"ok": 0, "redirected": 0, "failed": 0, "unknown": 29})
    assert "failed" not in r["sessions"]["text"] and any("carried no response status" in l for l in r["sessions"]["lines"])
    r = with_status(tmp_path, None)
    assert "failed" not in r["sessions"]["text"] and any("no response statuses" in l for l in r["sessions"]["lines"])
    r = with_status(tmp_path, {"ok": 20, "redirected": 0, "failed": 1, "unknown": 8})
    assert "of which 1 failed" in r["sessions"]["text"] and any("success unknown for 8 of the 29" in l for l in r["sessions"]["lines"])


def test_a_route_whose_last_step_makes_no_request_of_its_own_is_not_checked(tmp_path):
    run = a_run()
    data = flow_map.build([("r", run, "d")], heat_file=heat_file(tmp_path))
    pats = flow_map.route_patterns(data)
    by_id = {x["id"]: x for x in data["steps"]}
    assert pats and all(p["last"] is (by_id[r["steps"][-1]]["heat"] is not None) for p, r in zip(pats, data["routes"]))
    text, note = flow_map._outcome({"ok": 5, "redirected": 0, "failed": 0, "unknown": 0}, False, 5)
    assert text == "" and "last step of this route makes no request of its own" in note
