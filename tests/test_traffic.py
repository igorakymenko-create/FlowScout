"""`flowscout traffic`: the counts and the header are true, or there is no file.

`FakeTempo` runs the command's own queries over spans whose right answers are known; `tests/fixtures/traffic_tempo.json`
holds answers recorded from a real Tempo 3.0 (allow-listed fields) with `frontend-proxy` as the independent count."""
import json
import re
import urllib.parse
from collections import Counter
from pathlib import Path

import pytest

from flowscout import cli, flow_map, heat, traffic
from flowscout.otel import backend_from_config

T0 = traffic.epoch("2026-12-10T10:00:00Z")
HTTP, NEXT, ENVOY = "@opentelemetry/instrumentation-http", "next.js", "envoy"
CFG = backend_from_config({"kind": "tempo", "url": "http://tempo:3200"})


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    """The command refuses a period that has only just ended: tests stand a day after theirs."""
    monkeypatch.setattr(traffic.time, "time", lambda: T0 + 86_400)


def _quoted(text):
    return text[1:-1].replace('\\"', '"').replace("\\\\", "\\")


class FakeTempo:
    def __init__(self, spans):
        self.spans = spans
        self.asked = []

    # the TraceQL the command builds, and nothing more
    def _matches(self, span, condition):
        if condition.startswith("("):
            return any(self._matches(span, c) for c in condition[1:-1].split(" || "))
        if condition == "kind=server":
            return span["kind"] == "SPAN_KIND_SERVER"
        name, op, value = re.fullmatch(r"([\w.:]+)\s?(!=|=~|=)\s?(.+)", condition).groups()
        have = {"resource.service.name": span["service"], "instrumentation:name": span["library"]}.get(name)
        if name.startswith("span."):
            have = span["attrs"].get(name[5:])
        if value == "nil":
            return (have is None) == (op == "=")
        if have is None:
            return False
        value = _quoted(value)
        return {"=": have == value, "!=": have != value, "=~": bool(re.search(value, have))}[op]

    def _select(self, q, start, end):
        body = q[1:q.index("} | ")]
        return [s for s in self.spans if start <= s["start"] < end and all(self._matches(s, c) for c in body.split(" && "))]

    def get(self, path, params):
        self.asked.append((path, dict(params)))
        if path == "/api/status/buildinfo":
            return {"version": "v3.0.0"}
        if path == "/api/search":
            found = self._select(params["q"] + " | ", params["start"], params["end"])
            return {"traces": [{"traceID": t} for t in list(dict.fromkeys(s["trace"] for s in found))[: params["limit"]]]}
        if path.startswith("/api/traces/"):
            trace = path.rsplit("/", 1)[1]
            mine = [s for s in self.spans if s["trace"] == trace]
            return {"batches": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": s["service"]}},
                                                         {"key": "telemetry.sdk.language", "value": {"stringValue": s.get("language", "go")}}]},
                                 "scopeSpans": [{"scope": {"name": s["library"]}, "spans": [
                                     {"spanId": s["id"], "parentSpanId": s["parent"], "kind": s["kind"]}]}]} for s in mine]}
        if path == "/api/metrics/query_range":
            series = []
            for t in range(params["start"], params["end"] + 1, 60):
                n = len(self._select(params["q"], t - 60, t))
                if n:
                    series.append({"timestampMs": str(t * 1000), "value": n})
            return {"series": [{"labels": [], "samples": series}] if series else []}
        q = params["q"]
        by = q.split(" by (", 1)[1].rstrip(")").split(", ") if " by (" in q else []
        groups = Counter()
        for s in self._select(q, params["start"], params["end"]):
            groups[tuple(s["attrs"].get(a[5:], "nil") for a in by)] += 1
        return {"series": [{"labels": [{"key": a, "value": {"stringValue": v}} for a, v in zip(by, k)], "value": n}
                           for k, n in groups.items()]}

    def read(self, **kw):
        kw.setdefault("start", T0)
        kw.setdefault("end", T0 + 600)
        kw.setdefault("service", "frontend")
        kw.setdefault("traffic", "load generator")
        return traffic.read(traffic.Tempo(CFG, self.get), traffic.Options(**kw))


def span(service, library, trace, sid, parent, start, kind="SPAN_KIND_SERVER", **attrs):
    return {"service": service, "library": library, "trace": trace, "id": sid, "parent": parent, "start": start,
            "kind": kind, "attrs": attrs}


def request(n, start, route="/api/cart", path=None, method="GET", child=True, gateway=True, extra=None):
    """One request through the gateway: envoy server + client, the service's HTTP span, its framework span below."""
    path = path or route
    trace, attrs = f"t{n}", {"http.request.method": method, "url.path": path}
    out = []
    if gateway:
        url = {"http.method": method, "http.url": f"http://shop:8080{path}"}
        out += [span("frontend-proxy", ENVOY, trace, f"{n}a", "", start, **url),
                span("frontend-proxy", ENVOY, trace, f"{n}b", f"{n}a", start, "SPAN_KIND_CLIENT")]
    out.append(span("frontend", HTTP, trace, f"{n}c", f"{n}b" if gateway else "", start, **attrs))
    if child:
        out.append(span("frontend", NEXT, trace, f"{n}d", f"{n}c", start, **{"http.method": method, "http.route": route}))
    return out + (extra or [])


def shop(n=120, **kw):
    """n requests, spread over the 10 minutes."""
    return [s for i in range(n) for s in request(i, T0 + i * 600 // n, **kw)]


def counts(doc):
    return {(r.get("method"), r.get("route") or r.get("path")): r["count"] for r in doc["routes"]}


# ------------------------------------------------------------------------------- one request, one count
def test_one_request_counts_once_though_the_service_records_two_server_spans():
    doc, _ = FakeTempo(shop()).read()
    assert counts(doc) == {("GET", "/api/cart"): 120}
    assert doc["rule_basis"]["excluded_as_only_nested"] == [NEXT]
    assert doc["rule_basis"]["libraries"] == {HTTP: {"outer": 120, "nested": 0, "unknown": 0}, NEXT: {"outer": 0, "nested": 120, "unknown": 0}}
    assert doc["rule_basis"]["traces_sampled"] >= 30 and doc["rule_basis"]["server_spans"] >= 100
    assert 'instrumentation:name != "next.js"' in doc["query"]


def test_a_server_span_under_an_internal_span_of_the_same_service_is_still_nested():
    spans = []
    for i in range(120):
        one = request(i, T0 + i * 5)
        one.append(span("frontend", "other", f"t{i}", f"{i}m", f"{i}c", T0 + i * 5, "SPAN_KIND_INTERNAL"))
        next(s for s in one if s["library"] == NEXT)["parent"] = f"{i}m"
        spans += one
    assert counts(FakeTempo(spans).read()[0]) == {("GET", "/api/cart"): 120}


def test_an_internal_span_above_does_not_make_a_server_span_nested():
    spans = []
    for i in range(120):
        one = request(i, T0 + i * 5)
        one.append(span("frontend", "other", f"t{i}", f"{i}m", f"{i}b", T0 + i * 5, "SPAN_KIND_INTERNAL"))
        next(s for s in one if s["library"] == HTTP)["parent"] = f"{i}m"
        spans += one
    doc, _ = FakeTempo(spans).read()
    assert doc["rule_basis"]["libraries"][HTTP] == {"outer": 120, "nested": 0, "unknown": 0}


def test_many_server_spans_in_too_few_traces_are_not_enough():
    spans = shop()
    for s in spans:
        s["trace"] = f"t{int(s['trace'][1:]) % 29}"
    with pytest.raises(traffic.TrafficError, match="29 traces with 240 server spans"):
        FakeTempo(spans).read()


def test_a_library_that_is_outer_in_one_place_and_nested_in_another_is_refused():
    spans = shop() + [span("frontend", NEXT, "t0", "own", "0b", T0, **{"http.method": "GET", "http.route": "/x"})]
    with pytest.raises(traffic.TrafficError, match="both outer and nested"):
        FakeTempo(spans).read()


def test_a_span_whose_parent_is_not_stored_says_nothing_about_its_library():
    spans = shop()
    spans.append(span("frontend", NEXT, "t0", "lost", "gone", T0, **{"http.method": "GET", "http.route": "/api/cart"}))
    doc, _ = FakeTempo(spans).read(no_gateway_check=True)
    assert doc["rule_basis"]["libraries"][NEXT]["unknown"] == 1 and counts(doc) == {("GET", "/api/cart"): 120}


@pytest.mark.parametrize("n", [29, 49])           # too few traces; enough traces but under 100 server spans
def test_a_sample_too_small_to_learn_the_libraries_is_refused(n):
    with pytest.raises(traffic.TrafficError, match="too small"):
        FakeTempo(shop(n)).read()


def test_enough_traces_and_spans_is_accepted():
    assert counts(FakeTempo(shop(50)).read()[0]) == {("GET", "/api/cart"): 50}


def test_a_span_stored_twice_is_refused():
    spans = shop()
    spans.append(dict(spans[2]))
    with pytest.raises(traffic.TrafficError, match="stored more than once"):
        FakeTempo(spans).read()


# ------------------------------------------------------------------------------- the gateway
def _unsampled_library(extra=40):
    """A library that never shows up in the sampled traces: its spans repeat requests and are counted as outer."""
    return [span("frontend", "rare-lib", f"r{i}", f"r{i}", "", T0 + i * 5, **{"http.request.method": "GET", "url.path": "/api/cart"})
            for i in range(extra)]


class Unsampled(FakeTempo):
    def get(self, path, params):
        out = super().get(path, params)
        if path == "/api/search":
            out["traces"] = [t for t in out["traces"] if not t["traceID"].startswith("r")]
        return out


def test_a_library_the_sample_did_not_see_is_caught_by_the_gateway_check():
    with pytest.raises(traffic.TrafficError, match=r"GET /api/cart: frontend 160, frontend-proxy 120"):
        Unsampled(shop() + _unsampled_library()).read()


def test_without_the_gateway_check_that_library_inflates_and_the_header_says_it_was_not_checked():
    doc, _ = Unsampled(shop() + _unsampled_library()).read(no_gateway_check=True)
    assert counts(doc) == {("GET", "/api/cart"): 160}
    assert doc["gateway_checked"] is False and doc["checks"]["gateway"].startswith("NOT CHECKED AGAINST A GATEWAY")


def test_the_gateway_is_found_in_the_traces_and_checked_by_default():
    doc, _ = FakeTempo(shop()).read()
    assert doc["gateway_checked"] is True and "of frontend-proxy (the only service calling it in the sampled traces)" in doc["checks"]["gateway"]


def test_no_service_calling_it_and_no_flag_is_refused():
    with pytest.raises(traffic.TrafficError, match="--check-against"):
        FakeTempo(shop(gateway=False)).read()
    assert FakeTempo(shop(gateway=False)).read(no_gateway_check=True)[0]["gateway_checked"] is False


def _called_by(name, n=30, language="go"):
    """`n` more requests the service gets straight from another service."""
    out = []
    for i in range(n):
        one = request(2000 + i, T0 + i * 20, route="/api/data", gateway=False)
        one[0]["parent"] = f"{i}x"
        out += one + [{**span(name, "lib", one[0]["trace"], f"{i}x", "", T0 + i * 20, "SPAN_KIND_CLIENT"), "language": language}]
    return out


def test_several_services_calling_it_are_refused_not_the_busiest_taken():
    spans = _called_by("checkout", n=3) + shop()          # first, so the sample holds them
    with pytest.raises(traffic.TrafficError, match=r"several services call frontend \(checkout: 3, frontend-proxy: 117 spans\)"):
        FakeTempo(spans).read()
    doc, _ = FakeTempo(spans).read(check_against="frontend-proxy")
    assert doc["rule_basis"]["callers"] == {"checkout": 3, "frontend-proxy": 117}


def test_a_browser_is_not_a_candidate_for_the_gateway():
    doc, _ = FakeTempo(_called_by("frontend-web", language="webjs") + shop()).read()
    assert "of frontend-proxy (the only service" in doc["checks"]["gateway"]
    assert doc["rule_basis"]["callers"] == {"frontend-proxy": 90}
    assert doc["rule_basis"]["browser_callers"] == {"frontend-web": 30}
    with pytest.raises(traffic.TrafficError, match=r"no service calls frontend apart from browser telemetry \(frontend-web\)"):
        FakeTempo(_called_by("frontend-web", language="WebJS") + shop(gateway=False)).read()


def test_a_gateway_that_saw_nothing_is_not_a_check():
    with pytest.raises(traffic.TrafficError, match="saw none"):
        FakeTempo(shop()).read(check_against="nobody")


@pytest.mark.parametrize("missing, refused", [(2, False), (3, True)])
def test_the_difference_allowed_to_the_gateway(missing, refused):
    spans = shop(60)                                                  # 2 % of 60 is under the floor of 2 requests
    drop = {f"{i}a" for i in range(missing)}
    spans = [s for s in spans if s["id"] not in drop]
    if refused:
        with pytest.raises(traffic.TrafficError, match="differ"):
            FakeTempo(spans).read()
    else:
        assert counts(FakeTempo(spans).read()[0]) == {("GET", "/api/cart"): 60}


def test_a_route_the_gateway_never_saw_is_listed_as_unchecked():
    spans = shop() + [s for i in range(5) for s in request(1000 + i, T0 + 7, route="/internal", gateway=False)]
    doc, _ = FakeTempo(spans).read()
    assert "not checked: GET /internal" in doc["checks"]["gateway"]


# ------------------------------------------------------------------------------- routes and paths
def test_a_route_comes_from_the_nested_span_and_the_path_is_folded_into_it():
    spans = [s for i in range(120) for s in
             request(i, T0 + i * 5, route="/api/products/[productId]/index", path=f"/api/products/OLJ{i % 3}")]
    spans += [s for i in range(200, 204) for s in request(i, T0 + 3, route="/api/products/index", path="/api/products")]
    doc, _ = FakeTempo(spans).read()
    assert counts(doc) == {("GET", "/api/products/[productId]"): 120, ("GET", "/api/products"): 4}
    assert doc["requests_by_path"] == 124


def test_a_path_with_no_route_is_normalised_and_carries_no_query_or_id():
    spans = shop() + [s for i in range(3) for s in
                      request(500 + i, T0 + 9, route="", path=f"/files/123456?token=SECRET{i}", child=False)]
    doc, _ = FakeTempo(spans).read(no_gateway_check=True)
    assert {"method": "GET", "path": "/files/{id}", "count": 3} in doc["routes"]
    assert "SECRET" not in json.dumps(doc) and "123456" not in json.dumps(doc)


def test_the_older_attribute_names_are_read():
    spans = shop()
    for s in spans:
        if s["library"] == HTTP:
            s["attrs"] = {"http.method": "GET", "http.target": "/api/cart"}
    assert counts(FakeTempo(spans).read()[0]) == {("GET", "/api/cart"): 120}


def test_an_outer_span_with_a_route_and_only_the_old_method_attribute_keeps_its_method():
    spans = shop()
    for s in spans:
        if s["library"] == HTTP:
            s["attrs"] = {"http.method": "GET", "http.route": "/api/cart", "http.target": "/api/cart"}
    assert counts(FakeTempo(spans).read()[0]) == {("GET", "/api/cart"): 120}


# ------------------------------------------------------------------------------- excluded windows
def test_traffic_inside_an_excluded_window_is_not_counted():
    run = [s for i in range(7) for s in request(900 + i, T0 + 200 + i)]
    fake = FakeTempo(shop() + run)
    assert counts(fake.read()[0]) == {("GET", "/api/cart"): 127}
    doc, _ = fake.read(windows=[traffic.Window(T0 + 200, T0 + 207, "FlowScout run")], pad_s=0)
    inside = sum(1 for i in range(120) if 200 <= i * 5 < 207)
    assert counts(doc) == {("GET", "/api/cart"): 127 - 7 - inside}
    assert doc["excluded_windows"] == [{"from": "2026-12-10T10:03:20Z", "to": "2026-12-10T10:03:27Z", "reason": "FlowScout run"}]
    assert "ALL requests" in doc["excluded_how"]


def test_the_gateway_is_counted_over_the_same_pieces():
    fake = FakeTempo(shop())
    doc, _ = fake.read(windows=[traffic.Window(T0 + 100, T0 + 300, "operator")], pad_s=0)
    assert counts(doc) == {("GET", "/api/cart"): 80}                 # and no refusal: the gateway lost the same 40


def test_windows_are_widened_merged_and_cut_to_the_period():
    pieces, applied, outside = traffic.cut(1000, 2000, [traffic.Window(990, 1010, "FlowScout run"),
                                           traffic.Window(1025, 1100, "operator"), traffic.Window(3000, 3100, "operator")], 10)
    assert pieces == [(1110, 2000)] and [(w.start, w.end) for w in applied] == [(1000, 1110)]
    assert applied[0].reason == "FlowScout run, operator" and [w.start for w in outside] == [3000]


def test_a_long_period_is_asked_in_pieces_of_a_day():
    day = traffic.MAX_PIECE_S
    assert traffic.cut(0, 2 * day + 5, [], 10)[0] == [(0, day), (day, 2 * day), (2 * day, 2 * day + 5)]


def test_a_window_outside_the_period_is_said_and_not_written():
    doc, notes = FakeTempo(shop()).read(windows=[traffic.Window(T0 - 900, T0 - 800, "operator")])
    assert doc["excluded_windows"] == [] and "excluded_how" not in doc and "outside the period" in notes[0]


def test_windows_over_the_whole_period_are_refused():
    with pytest.raises(traffic.TrafficError, match="whole period"):
        FakeTempo(shop()).read(windows=[traffic.Window(T0, T0 + 600, "operator")])


def test_the_time_of_a_run_comes_from_its_files(tmp_path):
    (tmp_path / "flows.json").write_text(json.dumps({"started_at": "2026-12-10T10:00:00.4Z", "finished_at": "2026-12-10T10:01:00.2Z"}))
    (tmp_path / "rerun.json").write_text(json.dumps({"started_at": "2026-12-10T11:00:00Z", "finished_at": "2026-12-10T11:02:00Z"}))
    got = traffic.run_windows(tmp_path)
    assert [(w.start - T0, w.end - T0) for w in got] == [(0, 61), (3600, 3720)]


@pytest.mark.parametrize("content", [None, {"started_at": "2026-12-10T10:00:00Z", "finished_at": ""}])
def test_a_run_that_does_not_say_when_it_ran_is_refused(tmp_path, content):
    if content:
        (tmp_path / "flows.json").write_text(json.dumps(content))
    with pytest.raises(traffic.TrafficError, match="does not say when" if content else "holds no"):
        traffic.run_windows(tmp_path)


# ------------------------------------------------------------------------------- refusals
def test_a_minute_without_a_server_span_is_refused_and_named():
    spans = [s for s in shop(240) if not 120 <= s["start"] - T0 < 180]
    with pytest.raises(traffic.TrafficError, match=r"1 of 10 minute\(s\), the first 2026-12-10T10:02:00Z"):
        FakeTempo(spans).read()
    doc, _ = FakeTempo(spans).read(allow_idle=True)
    assert "accepted as idle by the operator" in doc["checks"]["coverage"]


def test_a_backend_that_answers_nothing_is_refused():
    with pytest.raises(traffic.TrafficError, match="10 of 10 minute"):
        FakeTempo([]).read()


@pytest.mark.parametrize("answer, words", [
    ({"series": [], "status": "PARTIAL", "message": "max series"}, "partial"),
    ({"series": [{"labels": [], "value": 1}] * traffic.SERIES_LIMIT}, "may be cut")])
def test_a_cut_answer_is_refused(answer, words):
    class Cut(FakeTempo):
        def get(self, path, params):
            return answer if path == "/api/metrics/query" else super().get(path, params)
    with pytest.raises(traffic.TrafficError, match=words):
        Cut(shop()).read()


@pytest.mark.parametrize("since_end, refused", [(119, True), (121, False), (-60, True)])
def test_a_period_that_has_only_just_ended_is_refused(monkeypatch, since_end, refused):
    monkeypatch.setattr(traffic.time, "time", lambda: T0 + 600 + since_end)
    if refused:
        with pytest.raises(traffic.TrafficError, match="may not have arrived"):
            FakeTempo(shop()).read()
    else:
        assert counts(FakeTempo(shop()).read()[0]) == {("GET", "/api/cart"): 120}


def test_the_settle_time_is_the_operators_and_is_recorded(monkeypatch):
    monkeypatch.setattr(traffic.time, "time", lambda: T0 + 600 + 200)
    assert FakeTempo(shop()).read()[0]["settle_s"] == 120
    assert FakeTempo(shop()).read(settle_s=200)[0]["settle_s"] == 200
    with pytest.raises(traffic.TrafficError, match="less than 201 s ago"):
        FakeTempo(shop()).read(settle_s=201)
    with pytest.raises(traffic.TrafficError, match="negative"):
        FakeTempo(shop()).read(settle_s=-1)


def test_the_traffic_description_is_required():
    with pytest.raises(traffic.TrafficError, match="--traffic"):
        FakeTempo(shop()).read(traffic="  ")


# ------------------------------------------------------------------------------- recorded from a real Tempo
def test_the_recorded_answers_of_a_real_tempo_give_the_recorded_file():
    fixture = json.loads((Path(__file__).parent / "fixtures" / "traffic_tempo.json").read_text(encoding="utf-8"))
    asked = lambda path, params: fixture["responses"][path + "?" + urllib.parse.urlencode(sorted(params.items()))]  # noqa: E731
    doc, _ = traffic.read(traffic.Tempo(CFG, asked), traffic.Options(
        service="frontend", start=traffic.epoch("2026-12-10T20:34:00Z"), end=traffic.epoch("2026-12-10T20:40:00Z"),
        traffic="demo load generator"))
    assert doc["routes"] == fixture["routes"]
    assert doc["rule_basis"]["excluded_as_only_nested"] == ["next.js"] and doc["rule_basis"]["traces_sampled"] == 85
    assert doc["checks"]["gateway"].startswith("19 route(s)") and "frontend-proxy" in doc["checks"]["gateway"]
    got = counts(doc)
    assert (got[("GET", "/api/products")], got[("GET", "/api/cart")], got[("GET", "/api/recommendations")]) == (60, 53, 16)


# ------------------------------------------------------------------------------- a filter that loses spans
class LosesSpans(FakeTempo):
    """`attribute = nil` answers only part of the spans that lack it, as Tempo 3.0.0 does."""
    def get(self, path, params):
        out = super().get(path, params)
        if path == "/api/metrics/query" and "span.http.route = nil" in params["q"]:
            for s in out["series"]:
                s["value"] -= 1
        return out


def _unrouted(n=5):
    return [s for i in range(n) for s in request(3000 + i, T0 + i * 7, path="/plain", child=False)]


def test_a_filter_that_loses_spans_is_refused():
    assert sum(counts(FakeTempo(shop() + _unrouted()).read()[0]).values()) == 125
    with pytest.raises(traffic.TrafficError, match="counts 125 requests, but 0 with a route and 123 without one"):
        LosesSpans(shop() + _unrouted()).read(no_gateway_check=True)


def test_the_parts_are_checked_in_every_piece_not_over_the_whole_period():
    class Shifts(FakeTempo):                                  # one piece one short, the other one over
        def get(self, path, params):
            out = super().get(path, params)
            if path == "/api/metrics/query" and "span.http.route = nil" in params["q"] and out["series"]:
                out["series"][0]["value"] += 1 if params["start"] > T0 else -1
            return out
    spans = shop() + _unrouted() + [s for i in range(5) for s in request(4000 + i, T0 + 400 + i, path="/plain", child=False)]
    window = traffic.Window(T0 + 200, T0 + 210, "operator")
    with pytest.raises(traffic.TrafficError, match="filter lost or repeated"):
        Shifts(spans).read(windows=[window], no_gateway_check=True)


def test_the_recorded_loss_of_a_real_tempo_is_refused():
    """Real answers: 441 spans, none with `db.system`, and `db.system = nil` answers 2 (another reading, after a restart, gave 3)."""
    fixture = json.loads((Path(__file__).parent / "fixtures" / "traffic_tempo_nil.json").read_text(encoding="utf-8"))
    backend = traffic.Tempo(CFG, lambda path, params: fixture["responses"][params["q"]])
    start, end = fixture["start"], fixture["end"]
    count = lambda q: sum(backend.count(q, (), start, end).values())  # noqa: E731
    base = fixture["selector"]
    total = count("{" + base + "}")
    has, lacks = count("{" + base + " && span.db.system != nil}"), count("{" + base + " && span.db.system = nil}")
    assert fixture["tempo"] == "3.0.0" and (total, has, lacks) == (441, 0, 2)
    with pytest.raises(traffic.TrafficError, match="counts 441 requests, but 0 with a route and 2 without one"):
        traffic.check_parts(has, lacks, total, start, end)


def test_the_header_records_the_backend_version():
    doc, _ = FakeTempo(shop()).read()
    assert doc["backend"] == {"kind": "tempo", "version": "3.0.0"} and "add up" in doc["checks"]["parts"]


# ------------------------------------------------------------------------------- the command and the readers of its file
def _run(monkeypatch, tmp_path, fake, *extra, env=None):
    monkeypatch.setattr(traffic.Tempo, "_http", lambda self, path, params: fake.get(path, params))
    out = tmp_path / "heat.json"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["flowscout", "traffic", "--from", "2026-12-10T10:00:00Z", "--to", "2026-12-10T10:10:00Z",
                                     "--traffic", "load generator", "--out", str(out), "--kinds", "routes", *extra])
    cli.main()
    return out


def test_the_command_writes_a_file_heat_reads_and_never_the_secret(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("TEMPO_TOKEN", "s3cr3t-token")
    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps({"otel_backend": {"kind": "tempo", "url": "http://tempo:3200", "auth": "bearer", "secret_env": "TEMPO_TOKEN"}}))
    out = _run(monkeypatch, tmp_path, FakeTempo(shop()), "--config", str(cfg))
    loaded = heat.load_heat_file(out)
    assert [(r.method, r.route, r.count) for r in loaded.rows] == [("GET", "/api/cart", 120)]
    assert loaded.traffic == "load generator" and loaded.gateway_checked is True
    assert [w.split(",")[0] for w in loaded.warnings] == ["the file does not say whether its counts are sampled; read them as relative"]
    assert "s3cr3t" not in out.read_text() + capsys.readouterr().err


def test_a_refusal_writes_no_file_and_leaves_an_older_one(monkeypatch, tmp_path, capsys):
    (tmp_path / "heat.json").write_text("older")
    with pytest.raises(SystemExit) as stop:
        _run(monkeypatch, tmp_path, FakeTempo([]), "--url", "http://tempo:3200")
    assert stop.value.code == 2 and (tmp_path / "heat.json").read_text() == "older"
    assert "no file written" in capsys.readouterr().err


@pytest.mark.parametrize("url", ["http://user:pw@tempo:3200", "ftp://tempo"])
def test_a_url_with_credentials_is_refused(monkeypatch, tmp_path, capsys, url):
    with pytest.raises(SystemExit):
        _run(monkeypatch, tmp_path, FakeTempo(shop()), "--url", url)
    assert "pw" not in capsys.readouterr().err and not (tmp_path / "heat.json").exists()


def test_the_command_passes_the_operators_choices_on(monkeypatch, tmp_path):
    out = _run(monkeypatch, tmp_path, FakeTempo(shop()), "--url", "http://tempo:3200", "--no-gateway-check",
               "--exclude-window", "2026-12-10T10:01:00Z/2026-12-10T10:02:00Z", "--pad", "0", "--sampled", "no", "--settle", "7")
    doc = json.loads(out.read_text())
    assert doc["gateway_checked"] is False and doc["sampled"] is False and len(doc["excluded_windows"]) == 1
    assert sum(r["count"] for r in doc["routes"]) == 108 and doc["settle_s"] == 7
    assert "may be counted twice" in " ".join(heat.load_heat_file(out).warnings)


@pytest.mark.parametrize("checked, said", [(False, True), (True, False), (None, False)])
def test_the_map_header_says_when_no_gateway_was_checked_and_when_nothing_was_excluded(checked, said):
    ph = {"source": "s", "period": {"from": "2026-12-10T10:00:00Z", "to": "2026-12-10T10:10:00Z"}, "sampled": False,
          "traffic": "load", "excluded_windows": [], "gateway_checked": checked, "rule": heat.RULE}
    text = flow_map._numbers_line(flow_map._heat_summary(ph))
    assert ("NOT CHECKED AGAINST A GATEWAY" in text) is said
    assert "no time was excluded" in text
    one = flow_map._numbers_line(flow_map._heat_summary({**ph, "excluded_windows": [{}]}))
    assert "1 window(s) excluded" in one and "no time was excluded" not in one


def test_parts_that_add_up_to_more_than_the_whole_are_refused_too():
    with pytest.raises(traffic.TrafficError, match="127 together"):
        traffic.check_parts(120, 7, 125, T0, T0 + 600)
    traffic.check_parts(120, 5, 125, T0, T0 + 600)
