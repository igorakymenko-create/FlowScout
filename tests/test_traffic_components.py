"""Load of services, databases and queues (plan item 16): each count is established, or left out with its reason.

`FakeShop` answers the queries over spans whose right answers are known. `traffic_tempo_components.json.gz` holds the
answers of a real Tempo 3.0.0 (the OpenTelemetry demo, 2026-12-11 14:04-14:06Z), reduced to the fields the reader looks
at."""
import gzip
import json
import re
import urllib.parse
from collections import Counter
from pathlib import Path

import pytest

from flowscout import cli, heat, traffic
from flowscout import traffic_components as tc
from flowscout.otel import backend_from_config

T0 = traffic.epoch("2026-12-10T10:00:00Z")
CFG = backend_from_config({"kind": "tempo", "url": "http://tempo:3200"})
FIXTURE = Path(__file__).parent / "fixtures" / "traffic_tempo_components.json.gz"
N = 120                                      # requests of the synthetic shop: the route reading needs 100 server spans


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    monkeypatch.setattr(traffic.time, "time", lambda: traffic.epoch("2026-12-20T00:00:00Z"))


def span(service, trace, sid, parent, start, kind="server", name="op", library=None, language="go", **attrs):
    return {"service": service, "library": library or f"{service}-{kind}", "trace": trace, "id": sid, "parent": parent,
            "start": start, "kind": kind, "name": name, "language": language,
            "attrs": {k.replace("__", "."): v for k, v in attrs.items()}}


class FakeShop:
    def __init__(self, spans):
        self.spans = spans

    def _have(self, s, name):
        own = {"resource.service.name": s["service"], "instrumentation:name": s["library"], "name": s["name"],
               "kind": s["kind"], "resource.telemetry.sdk.language": s["language"]}
        return own[name] if name in own else s["attrs"].get(name.removeprefix("span."))

    def _matches(self, s, condition):
        if condition.startswith("("):
            return any(self._matches(s, c) for c in condition[1:-1].split(" || "))
        if condition.startswith("nestedSetParent"):               # -1 is a span with no parent span id
            return {"nestedSetParent<0": not s["parent"], "nestedSetParent>=0": bool(s["parent"])}[condition]
        name, op, value = re.fullmatch(r"([\w.:]+)\s?(!=|=~|=)\s?(.+)", condition).groups()
        have = self._have(s, name)
        if value == "nil":
            return (have is None) == (op == "=")
        if have is None:
            return False
        value = value[1:-1] if value.startswith('"') else value
        return {"=": have == value, "!=": have != value, "=~": bool(re.search(value, have))}[op]

    def _select(self, q, start, end):
        body = q[q.index("{") + 1:q.index("}")]
        return [s for s in self.spans
                if start <= s["start"] < end and all(self._matches(s, c) for c in body.split(" && ") if c)]

    def get(self, path, params):
        if path == "/api/status/buildinfo":
            return {"version": "v3.0.0"}
        if path == "/api/search":
            found = self._select(params["q"], params["start"], params["end"])
            return {"traces": [{"traceID": t} for t in list(dict.fromkeys(s["trace"] for s in found))[: params["limit"]]]}
        if path.startswith("/api/traces/"):
            trace = path.rsplit("/", 1)[1]
            text = lambda v: {"stringValue": v}  # noqa: E731
            return {"batches": [
                {"resource": {"attributes": [{"key": "service.name", "value": text(s["service"])},
                                             {"key": "telemetry.sdk.language", "value": text(s["language"])}]},
                 "scopeSpans": [{"scope": {"name": s["library"]}, "spans": [
                     {"spanId": s["id"], "parentSpanId": s["parent"], "name": s["name"],
                      "kind": "SPAN_KIND_" + s["kind"].upper(), "startTimeUnixNano": str(int(s["start"] * 1e9)),
                      "attributes": [{"key": k, "value": text(str(v))} for k, v in s["attrs"].items()]}]}]}
                for s in self.spans if s["trace"] == trace]}
        if path == "/api/metrics/query_range":
            series = [{"timestampMs": str(t * 1000), "value": n} for t in range(params["start"], params["end"] + 1, 60)
                      if (n := len(self._select(params["q"], t - 60, t)))]
            return {"series": [{"labels": [], "samples": series}] if series else []}
        q = params["q"]
        by = q.split(" by (", 1)[1].rstrip(")").split(", ") if " by (" in q else []
        assert len(by) <= 5, "Tempo refuses more than 5 group-by attributes"
        groups = Counter(tuple(self._have(s, a) if self._have(s, a) is not None else "nil" for a in by)
                         for s in self._select(q, params["start"], params["end"]))
        return {"series": [{"labels": [{"key": a, "value": {"stringValue": str(v)}} for a, v in zip(by, k)], "value": n}
                           for k, n in groups.items()]}

    def read(self, **kw):
        kw.setdefault("start", T0)
        kw.setdefault("end", T0 + 600)
        kw.setdefault("service", "web")
        kw.setdefault("traffic", "load")
        kw.setdefault("no_gateway_check", True)
        kw.setdefault("kinds", tc.KINDS)
        return traffic.read(traffic.Tempo(CFG, self.get), traffic.Options(**kw))[0]


def shop(n=N):
    """gateway -> web -> cart -> redis, one health check of cart, and an order published and consumed, per request."""
    out = []
    for i in range(n):
        t, at = f"t{i}", T0 + i * 600 // n
        out += [
            span("load", t, f"{i}l", "", at, "client", "GET"),
            span("gateway", t, f"{i}g", f"{i}l", at, name="GET"),
            span("gateway", t, f"{i}gc", f"{i}g", at, "client", upstream_cluster="web"),
            span("web", t, f"{i}w", f"{i}gc", at, name="GET /api/cart", http__request__method="GET",
                 http__route="/api/cart"),
            span("web", t, f"{i}wc", f"{i}w", at, "client", rpc__service="CartService"),
            span("cart", t, f"{i}c", f"{i}wc", at, name="CartService/Get"),
            span("cart", t, f"{i}r", f"{i}c", at, "client", db__system="redis", server__address="valkey",
                 server__port="6379"),
            span("cart", t, f"{i}p", f"{i}c", at, "producer", messaging__system="kafka",
                 messaging__destination__name="orders", messaging__operation="publish"),
            span("books", t, f"{i}b", f"{i}p", at, "consumer", messaging__system="kafka",
                 messaging__destination__name="orders", messaging__operation="receive"),
            span("cart", f"h{i}", f"{i}h", "", at, name="grpc.health.v1.Health/Check"),
        ]
    return out


def rows(section, key="service"):
    return {r[key]: r for r in section["rows"]}


def test_services_are_counted_once_and_checked_against_their_callers():
    doc = FakeShop(shop()).read()
    got = rows(doc["services"])
    assert {s: r["count"] for s, r in got.items()} == {"gateway": N, "web": N, "cart": 2 * N}
    assert got["cart"]["no_caller"] == {"count": N, "operations": ["grpc.health.v1.Health/Check"]}
    assert got["cart"]["check"] == f"{N} with a caller, {N} sent by web"
    assert got["web"]["check"] == f"{N} with a caller, {N} sent by gateway"
    assert got["gateway"]["check"].startswith("no independent check: called from outside")
    assert doc["services"]["entry"]["services"] == ["gateway", "web"]        # web: the service whose routes are counted
    assert doc["services"]["excluded"] == [] and "no parent span" in doc["services"]["no_caller_rule"]


def test_a_service_nothing_calls_is_not_an_entry_service():
    spans = shop() + [span("docs", f"d{i}", f"d{i}", "", T0 + i * 5, name="GET") for i in range(N)]
    services = FakeShop(spans).read()["services"]
    assert "docs" not in services["entry"]["services"]
    assert rows(services)["docs"]["check"] == "nothing called it in the sampled traces"


def test_databases_and_queues():
    doc = FakeShop(shop()).read()
    assert doc["databases"]["rows"] == [{"unit": "db:redis@valkey:6379", "count": N, "callers": {"cart": N}}]
    assert doc["databases"]["check"].startswith("no independent check")
    assert doc["queues"]["rows"] == [{"unit": "queue:kafka:orders", "published": {"cart": N},
                                      "consumed": {"books": N}, "count": N}]


def test_only_the_asked_kinds_are_written_and_heat_reads_the_file(tmp_path):
    doc = FakeShop(shop()).read(kinds=("databases",))
    assert "databases" in doc and "services" not in doc and "queues" not in doc
    path = tmp_path / "h.json"
    path.write_text(json.dumps(FakeShop(shop()).read()))
    assert [(r.route, r.count) for r in heat.load_heat_file(path).rows] == [("/api/cart", N)]


def test_a_service_whose_callers_disagree_is_left_out_not_approximated():
    spans = shop() + [span("web", f"x{i}", f"{i}x", "", T0 + i * 7, "client", rpc__service="CartService")
                      for i in range(10)]
    doc = FakeShop(spans).read()
    assert "cart" not in rows(doc["services"])
    assert {"service": "cart", "why": f"{N} requests with a caller, but its callers (web) sent {N + 10}"} \
        in doc["services"]["excluded"]
    assert rows(doc["services"])["web"]["count"] == N                      # the others are unaffected


def _orphans(n, name="CartService/Get", service="cart"):
    return [span(service, f"o{i}", f"{i}o", "", T0 + i * 5, name=name) for i in range(n)]


def test_requests_without_a_parent_span_are_a_named_line_and_stay_in_the_total():
    """An operation with parented and parentless spans is not one of the operations shown apart. The callers are checked
    against the requests that have a parent span; the others are named with their count, and the total stays the total."""
    adds = [span("cart", f"a{i}", f"{i}a", "", T0 + i * 5, name="CartService/Add") for i in range(4)]
    doc = FakeShop(shop() + _orphans(30) + adds).read()
    cart = rows(doc["services"])["cart"]
    assert not [e for e in doc["services"]["excluded"] if e["service"] == "cart"]
    # CartService/Add is too rare for the sample to show that nothing calls it: it is counted here too
    assert cart["count"] == N + 34 + cart["no_caller"]["count"]                 # the total stays the total
    assert cart["no_parent"] == {"count": 34, "operations": ["CartService/Add", "CartService/Get"]}
    assert cart["check"] == (f"{N + 34} requests: {N} with a caller, 34 without a parent span (mostly CartService/Get: 30), "
                             f"{N} sent by web")
    assert "difference" not in cart
    few = rows(FakeShop(shop() + _orphans(1)).read()["services"])["cart"]
    assert few["check"] == (f"{N + 1} requests: {N} with a caller, 1 without a parent span "
                            f"(mostly CartService/Get: 1), {N} sent by web")
    assert few["no_parent"]["count"] == 1
    assert few["no_caller"] == {"count": N, "operations": ["grpc.health.v1.Health/Check"]}   # said once, apart
    plain = rows(FakeShop(shop()).read()["services"])["cart"]
    assert "no_parent" not in plain


def test_parentless_requests_do_not_hide_a_real_mismatch_of_the_callers():
    adds = [span("cart", f"a{i}", f"{i}a", "", T0 + i * 5, name="CartService/Add") for i in range(4)]
    extra = [span("web", f"x{i}", f"{i}x", "", T0 + i * 7, "client", rpc__service="CartService") for i in range(10)]
    doc = FakeShop(shop() + _orphans(30) + adds + extra).read()
    why = next(e["why"] for e in doc["services"]["excluded"] if e["service"] == "cart")
    assert why == (f"{N + 34} requests: {N} with a caller, 34 without a parent span (mostly CartService/Get: 30), "
                   f"but its callers (web) sent {N + 10}")


def test_a_call_without_a_server_span_inside_the_tolerance_is_named_in_the_row():
    extra = [span("web", "x0", "0x", "", T0 + 3, "client", rpc__service="CartService")]
    cart = rows(FakeShop(shop() + extra).read()["services"])["cart"]
    assert cart["difference"] == {"calls_without_server_span": 1}
    assert cart["check"].endswith(f"{N + 1} sent by web; 1 call without a server span "
                                  f"(allowed: within the tolerance or {traffic.TOLERANCE_FLOOR} requests)")


def test_a_server_span_with_a_parent_but_no_counted_call_is_named_in_the_row():
    extra = [span("web", "y0", "0y", "", T0 + 3, "internal"),
             span("cart", "y0", "0yc", "0y", T0 + 3, name="CartService/Get")]
    cart = rows(FakeShop(shop() + extra).read()["services"])["cart"]
    assert cart["difference"] == {"server_spans_without_call": 1}
    assert "; 1 server span with a parent but no call counted (allowed: within the tolerance or" in cart["check"]


def test_the_header_says_what_the_service_check_compares_and_that_differences_are_named():
    check = FakeShop(shop()).read()["services"]["check"]
    assert "requests with a parent span" in check and "`no_parent`" in check and "`difference`" in check


def test_no_operation_is_called_the_main_one_without_a_majority():
    check = rows(FakeShop(shop() + _orphans(1) + _orphans(1, "CartService/Add")).read()["services"])["cart"]["check"]
    assert "(the most: CartService/" in check and "mostly" not in check


@pytest.mark.parametrize("fault", ["lost", "refused"])
def test_a_split_that_cannot_be_established_claims_no_caller(fault):
    class Broken(FakeShop):
        def get(self, path, params):
            out = super().get(path, params)
            if path == "/api/metrics/query" and "nestedSetParent<0" in params["q"]:
                if fault == "refused":
                    raise traffic.TrafficError("no")
                out["series"] = out["series"][1:]
            return out
    services = Broken(shop()).read()["services"]
    assert rows(services)["cart"]["check"] == (f"{N} requests (how many of them have a parent span could not be "
                                              f"established), {N} sent by web")
    assert rows(services)["cart"]["count"] == 2 * N                       # the counting itself is untouched


def test_a_difference_within_the_tolerance_is_accepted():
    spans = shop() + [span("web", "x1", "x1", "", T0 + 5, "client", rpc__service="CartService")]
    assert rows(FakeShop(spans).read()["services"])["cart"]["check"] == (
        f"{N} with a caller, {N + 1} sent by web; 1 call without a server span "
        f"(allowed: within the tolerance or {traffic.TOLERANCE_FLOOR} requests)")


def test_callers_that_cannot_be_told_apart_are_said_so():
    spans = shop()
    for s in spans:
        if s["id"].endswith("gc"):
            s["attrs"] = {}
    for i in range(N):
        spans += [span("gateway", f"t{i}", f"{i}gc2", f"{i}g", T0 + i, "client"),
                  span("other", f"t{i}", f"{i}o", f"{i}gc2", T0 + i)]
    why = {e["service"]: e["why"] for e in FakeShop(spans).read()["services"]["excluded"]}
    assert "goes to more than one service" in why["web"] and "goes to more than one service" in why["other"]


def _urls(spans, host="web", key="http.url"):
    """The gateway names no target, only a URL; `load` of `other` goes through the same library."""
    for s in spans:
        if s["id"].endswith("gc"):
            s["attrs"] = {key: f"http://user:secret@{host}:8080/api/cart?token=secret"}
    for i in range(N):
        spans += [span("gateway", f"t{i}", f"{i}gc2", f"{i}g", T0 + i * 5, "client", **{key.replace(".", "__"): "http://other/x"}),
                  span("other", f"t{i}", f"{i}o", f"{i}gc2", T0 + i * 5)]
    return spans


@pytest.mark.parametrize("key", ["http.url", "url.full"])
def test_a_client_span_without_a_target_is_attributed_by_host(key):
    services = FakeShop(_urls(shop(), key=key)).read()["services"]
    assert rows(services)["web"]["check"] == f"{N} with a caller, {N} sent by gateway"
    assert rows(services)["other"]["check"] == f"{N} with a caller, {N} sent by gateway"
    assert services["excluded"] == []
    bare = services["no_target"]
    assert (bare["total"], bare["resolved"], bare["unresolved"]) == (3 * N, 2 * N, N)       # `load` has no URL
    assert bare["by_caller"] == [
        {"caller": "gateway", "library": "gateway-client", "hosts": {"other": N, "web": N}, "unresolved": 0},
        {"caller": "load", "library": "load-client", "hosts": {}, "unresolved": N}]
    assert "secret" not in json.dumps(services) and "/api/cart" not in json.dumps(services)


def test_what_has_no_host_is_shown_as_unresolved_not_dropped():
    spans = _urls(shop())
    spans += [span("gateway", f"u{i}", f"u{i}", "", T0 + i * 9, "client", **extra)
              for i, extra in enumerate([{}, {"http__url": "/relative"}, {"http__url": "http://[bad"}])]
    bare = FakeShop(spans).read()["services"]["no_target"]
    assert (bare["total"], bare["resolved"], bare["unresolved"]) == (3 * N + 3, 2 * N, N + 3)
    assert bare["by_caller"][0]["unresolved"] == 3


def test_a_span_without_a_library_name_stays_unresolved():
    spans = _urls(shop()) + [dict(span("gateway", "n", "n", "", T0 + 5, "client", http__url="http://web/"), library="")]
    bare = FakeShop(spans).read()["services"]["no_target"]
    assert bare["by_caller"][0] == {"caller": "gateway", "library": "", "hosts": {}, "unresolved": 1}


def test_one_library_with_and_without_targets_and_a_callee_reached_without_one():
    spans = shop()
    for s in spans:
        if s["id"].endswith("gc"):
            s["attrs"] = {}                      # web is still reached: by spans that say nothing about their target
    spans += [span("gateway", f"t{i}", f"{i}gx", f"{i}g", T0 + i * 5, "client", server__address="elsewhere")
              for i in range(N)]
    services = FakeShop(spans).read()["services"]
    assert rows(services)["web"]["check"] == f"{N} with a caller, {N} sent by gateway"
    assert services["no_target"]["total"] == 2 * N == services["no_target"]["unresolved"]      # gateway and load


def test_host_grouping_that_does_not_add_up_refuses_the_services():
    class LosesOne(FakeShop):                  # the same span is lost with and without grouping: only the sum shows it
        def _select(self, q, start, end):
            found = super()._select(q, start, end)
            return found[1:] if 'instrumentation:name="gateway-client"' in q else found
    doc = LosesOne(_urls(shop())).read()
    assert "services" not in doc and "in the other" in doc["kinds_missing"]["services"]


def test_a_host_grouping_at_the_series_limit_is_left_unresolved(monkeypatch):
    class Cut(FakeShop):
        def get(self, path, params):
            out = super().get(path, params)
            if path == "/api/metrics/query" and "span.http.url" in params["q"]:
                out["series"] = out["series"] * traffic.SERIES_LIMIT
            return out
    services = Cut(_urls(shop())).read()["services"]
    row = services["no_target"]["by_caller"][0]
    assert row["unresolved"] == 2 * N and row["hosts"] == {} and "series" in row["why"]
    assert {e["service"] for e in services["excluded"]} >= {"web", "other"}


def test_a_library_that_only_nests_is_not_counted_and_a_mixed_one_refuses_its_service():
    nested = [span("cart", f"t{i}", f"{i}n", f"{i}c", T0 + i, library="framework", name="handler") for i in range(N)]
    doc = FakeShop(shop() + nested).read()
    assert rows(doc["services"])["cart"]["count"] == 2 * N
    mixed = shop()
    mixed += [span("cart", f"t{i}", f"{i}n", f"{i}c", T0 + i, library="cart-server", name="handler") for i in range(N)]
    doc = FakeShop(mixed).read()
    assert "both outer and nested" in {e["service"]: e["why"] for e in doc["services"]["excluded"]}["cart"]


def test_a_database_span_around_another_is_one_call():
    """The demo has no ORM-over-driver nesting: the case is synthetic."""
    spans = shop()
    for s in spans:
        if s["id"].endswith("r"):
            s["library"] = "orm"
    spans += [span("cart", f"t{i}", f"{i}rr", f"{i}r", T0 + i, "client", library="driver", db__system="redis",
                   server__address="valkey", server__port="6379") for i in range(N)]
    doc = FakeShop(spans).read()
    assert rows(doc["databases"], "unit")["db:redis@valkey:6379"]["count"] == N
    assert doc["databases"]["libraries_left_out"] == {"cart": ["driver"]}


def test_a_database_library_outer_and_nested_refuses_the_unit():
    spans = shop() + [span("cart", f"t{i}", f"{i}rr", f"{i}r", T0 + i, "client", library="cart-client",
                           db__system="redis", server__address="valkey", server__port="6379") for i in range(N)]
    doc = FakeShop(spans).read()
    assert doc["databases"]["rows"] == []
    assert {e.get("unit") for e in doc["databases"]["excluded"]} >= {"db:redis@valkey:6379"}


def test_a_rare_service_needs_all_of_its_spans_in_the_sample():
    class FewSearched(FakeShop):                       # the search finds only a part of the traces of the rare service
        def get(self, path, params):
            out = super().get(path, params)
            if path == "/api/search" and '"cart"' in params["q"]:
                out["traces"] = out["traces"][:1]
            return out
    assert rows(FakeShop(shop(5) + _filler()).read()["services"])["cart"]["count"] == 10      # 5 traces hold them all
    doc = FewSearched(shop(20) + _filler()).read()
    why = {e["service"]: e["why"] for e in doc["services"]["excluded"]}
    assert "at least 30 traces, or all of the spans" in why["cart"]


def _filler():
    """Enough other requests of `web` for the route reading, which needs its own sample."""
    return [s for i in range(120) for s in (
        span("web", f"f{i}", f"f{i}", "", T0 + i * 5, name="GET /", http__request__method="GET", http__route="/"),)]


@pytest.mark.parametrize("a, b, slices", [(0, 148, 5), (10, 100, 6), (0, 3, 6), (5, 6, 1)])
def test_search_windows_leave_no_second_of_the_period_unsearched(a, b, slices):
    cut = traffic.search_slices(a, b, slices)
    assert cut[0][0] == a and cut[-1][1] == b and len(cut) <= slices
    assert all(x < y for x, y in cut) and all(one[1] == two[0] for one, two in zip(cut, cut[1:]))


def test_a_rare_span_in_the_last_seconds_is_in_the_sample():
    spans = shop() + _filler()
    spans.append(span("rare", "r", "r", "", T0 + 598, name="GET /metrics"))
    assert rows(FakeShop(spans).read(end=T0 + 599)["services"])["rare"]["count"] == 1


def test_spans_outside_the_counted_pieces_are_not_compared_with_the_counts():
    """A trace fetched for the period reaches beyond it: those spans are not in the metric counts either."""
    spans = shop(10) + _filler()
    spans += [span("cart", "t0", "late", "0c", T0 + 700, "client", db__system="redis", server__address="valkey",
                   server__port="6379")]
    assert rows(FakeShop(spans).read()["databases"], "unit")["db:redis@valkey:6379"]["count"] == 10


def test_consumed_counts_process_spans_over_receive_and_refuses_batches_and_shortfalls():
    process = [span("books", f"t{i}", f"{i}bp", f"{i}b", T0 + i, "consumer", messaging__system="kafka",
                    messaging__destination__name="orders", messaging__operation="process") for i in range(N - 1)]
    doc = FakeShop(shop() + process).read()
    assert doc["queues"]["rows"][0]["consumed"] == {"books": N - 1}       # process, not receive + process
    short = [s for s in shop() if not (s["service"] == "books" and int(s["id"][:-1]) < 5)]
    queues = FakeShop(short).read()["queues"]
    assert queues["rows"][0]["consumed"] == {}
    assert queues["excluded"] == [{"unit": "queue:kafka:orders", "service": "books",
                                   "why": f"it received {N - 5}, {N} were published"}]
    spans = shop()
    for s in spans:
        if s["service"] == "books":
            s["attrs"]["messaging.batch.message_count"] = "3"
    assert "batch" in FakeShop(spans).read()["queues"]["excluded"][0]["why"]


def test_old_attribute_names_are_read():
    spans = shop()
    for s in spans:
        a = s["attrs"]
        if "server.address" in a:
            a["net.peer.name"], a["net.peer.port"] = a.pop("server.address"), a.pop("server.port")
        if "messaging.destination.name" in a:
            a["messaging.destination"] = a.pop("messaging.destination.name")
    doc = FakeShop(spans).read()
    assert doc["databases"]["rows"][0]["unit"] == "db:redis@valkey:6379"
    assert doc["queues"]["rows"][0]["unit"] == "queue:kafka:orders"


def test_a_copy_of_any_services_span_refuses_the_whole_file():
    spans = shop()
    spans += [dict(s) for s in spans if s["id"].endswith("r")]
    with pytest.raises(traffic.TrafficError, match="stored more than once"):
        FakeShop(spans).read()


def test_groups_that_do_not_add_up_refuse_that_kind_only():
    class Loses(FakeShop):
        def get(self, path, params):
            out = super().get(path, params)
            if path == "/api/metrics/query" and "span.db.system" in params["q"]:
                for s in out["series"][:1]:
                    s["value"] -= 1
            return out
    with pytest.raises(traffic.TrafficError, match="when grouped"):
        Loses(shop()).read()                              # the database services cannot even be listed
    class LosesQueues(FakeShop):
        def get(self, path, params):
            out = super().get(path, params)
            if path == "/api/metrics/query" and "span.messaging.destination.name" in params["q"]:
                out["series"][0]["value"] -= 1
            return out
    doc = LosesQueues(shop()).read()
    assert "queues" not in doc and "when grouped" in doc["kinds_missing"]["queues"]
    assert doc["services"]["rows"] and doc["databases"]["rows"]


def test_an_excluded_window_lowers_every_kind():
    window = traffic.Window(T0, T0 + 100, "operator")     # the first 20 of the 120 requests
    doc = FakeShop(shop()).read(windows=[window], pad_s=0)
    assert rows(doc["services"])["cart"]["count"] == 2 * (N - 20)
    assert doc["databases"]["rows"][0]["count"] == N - 20
    assert doc["queues"]["rows"][0]["count"] == N - 20


def test_browser_spans_are_not_a_service():
    spans = shop() + [span("page", f"t{i}", f"{i}pg", "", T0 + i, name="x", language="webjs") for i in range(N)]
    services = FakeShop(spans).read()["services"]
    assert "page" not in rows(services) and "page" not in rows(services, "service") | rows({"rows": services["excluded"]})


def test_operation_names_in_the_file_carry_no_values():
    assert tc._operation_name("GET /users/48213?token=abc") == "GET /users/{id}"
    assert "abc" not in tc._operation_name("fetch?token=abc")


def test_the_real_answers_of_a_tempo_give_the_recorded_sections():
    recorded = json.loads(gzip.decompress(FIXTURE.read_bytes()))
    backend = traffic.Tempo(CFG, lambda path, params: recorded["responses"][
        path + "?" + urllib.parse.urlencode(sorted(params.items()))])
    doc, _ = traffic.read(backend, traffic.Options(service="frontend", start=traffic.epoch(recorded["from"]),
                                                   end=traffic.epoch(recorded["to"]), traffic="demo load generator",
                                                   kinds=tc.KINDS))
    for kind in ("routes", *tc.KINDS):
        assert doc[kind] == recorded["expected"][kind], kind
    services = rows(doc["services"])
    assert services["image-provider"]["no_caller"]["operations"] == ["GET /status"]
    assert services["ad"]["no_caller"]["operations"] == ["GET /metrics"]
    # flagd is counted: its callers against the requests that have a parent, the parentless ones a named line
    assert services["flagd"]["callers"] == {"cart": 173, "frontend-proxy": 68, "load-generator": 14}
    assert services["flagd"]["no_parent"] == {"count": 498, "operations": ["flagd.evaluation.v2.Service/ResolveBoolean"]}
    assert services["flagd"]["count"] == 753 and doc["services"]["excluded"] == []
    load = [r for r in doc["services"]["no_target"]["by_caller"] if r["caller"] == "load-generator"]
    assert set(load[0]["hosts"]) == {"agent", "flagd", "frontend-proxy"} and load[0]["unresolved"] == 0
    units = rows(doc["databases"], "unit")
    assert set(units) == {"db:postgresql@astronomy-db", "db:redis@valkey-cart:6379"}
    assert set(units["db:postgresql@astronomy-db"]["callers"]) == {"accounting", "product-catalog"}
    assert set(doc["queues"]["rows"][0]["consumed"]) == {"accounting", "fraud-detection"}


def test_the_recorded_answers_hold_only_the_fields_the_reader_uses():
    recorded = json.loads(gzip.decompress(FIXTURE.read_bytes()))
    keys = set()
    for path, doc in recorded["responses"].items():
        for rs in doc.get("batches") or []:
            keys |= {a["key"] for a in rs["resource"]["attributes"]}
            for sc in rs["scopeSpans"]:
                for s in sc["spans"]:
                    keys |= {a["key"] for a in s.get("attributes") or []}
                    for a in s.get("attributes") or []:
                        if a["key"] in ("url.full", "http.url"):
                            assert re.fullmatch(r"(https?://[\w.-]+/)?", a["value"]["stringValue"]), a
        for series in doc.get("series") or []:
            for label in series["labels"]:
                if label["key"] in ("span.url.full", "span.http.url"):
                    assert re.fullmatch(r"(https?://[\w.-]+/|nil)?", label["value"].get("stringValue", "")), label
    assert keys <= {"service.name", "telemetry.sdk.language", "rpc.service", "upstream_cluster", "server.address",
                    "db.system", "db.system.name", "url.full", "http.url"}


def test_the_command_says_what_was_attributed_by_host(monkeypatch, tmp_path, capsys):
    fake = FakeShop(_urls(shop()))
    monkeypatch.setattr(traffic.Tempo, "_http", lambda self, path, params: fake.get(path, params))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["flowscout", "traffic", "--url", "http://tempo:3200", "--service", "web",
                                     "--no-gateway-check", "--from", "2026-12-10T10:00:00Z", "--to",
                                     "2026-12-10T10:10:00Z", "--traffic", "load", "--out", "h.json"])
    cli.main()
    assert f"{3 * N} client spans name no target: {2 * N} attributed by URL host, {N} unresolved" in capsys.readouterr().err


def test_the_command_counts_every_kind_by_default_and_refuses_an_unknown_one(monkeypatch, tmp_path, capsys):
    fake = FakeShop(shop())
    monkeypatch.setattr(traffic.Tempo, "_http", lambda self, path, params: fake.get(path, params))
    monkeypatch.chdir(tmp_path)
    base = ["flowscout", "traffic", "--url", "http://tempo:3200", "--service", "web", "--no-gateway-check",
            "--from", "2026-12-10T10:00:00Z", "--to", "2026-12-10T10:10:00Z", "--traffic", "load", "--out", "h.json"]
    monkeypatch.setattr("sys.argv", base)
    cli.main()
    assert set(tc.KINDS) <= set(json.loads((tmp_path / "h.json").read_text()))
    assert "databases: 1 counted" in capsys.readouterr().err
    monkeypatch.setattr("sys.argv", base[:-1] + ["other.json", "--kinds", "routes,caches"])
    with pytest.raises(SystemExit):
        cli.main()
    assert not (tmp_path / "other.json").exists() and "caches" in capsys.readouterr().err
    monkeypatch.setattr("sys.argv", base[:-1] + ["r.json", "--kinds", "routes"])
    cli.main()
    assert not set(tc.KINDS) & set(json.loads((tmp_path / "r.json").read_text()))


def test_the_services_section_names_the_gateway_only_when_one_was_checked_against():
    spans = shop()
    for s in spans:
        if s["service"] == "gateway" and s["kind"] == "server":
            s["attrs"].update({"http.url": "http://shop/api/cart", "http.request.method": "GET"})
    doc = FakeShop(spans).read(no_gateway_check=False)
    assert doc["services"]["entry"]["gateway"] == "gateway"
    assert "gateway" not in FakeShop(shop()).read()["services"]["entry"]


def test_the_file_records_how_it_was_read_and_the_heat_reader_carries_it_with_the_files_identity(tmp_path, monkeypatch):
    from flowscout import heat
    monkeypatch.setattr(traffic, "check_gateway", lambda *a, **k: "checked (stub)")     # the fake gateway has no URL to compare
    doc = FakeShop(shop()).read()
    assert doc["read_options"] == {"service": "web", "gateway": "", "gateway_how": "not checked (--no-gateway-check)",
                                   "tolerance": traffic.DEFAULT_TOLERANCE, "settle_s": traffic.SETTLE_S, "allow_idle": False,
                                   "pad_s": traffic.DEFAULT_PAD_S, "kinds": list(tc.KINDS), "excluded_windows_given": 0}
    named = FakeShop(shop()).read(no_gateway_check=False, check_against="gateway")["read_options"]
    assert named["gateway"] == "gateway" and named["gateway_how"] == "named (--check-against)"
    found = FakeShop(shop()).read(no_gateway_check=False, service="web")["read_options"]
    assert found["gateway"] == "gateway" and found["gateway_how"] == "found in the sampled traces"
    ignored = FakeShop(shop()).read(no_gateway_check=True, check_against="gateway")["read_options"]
    assert ignored["gateway"] == "" and ignored["gateway_how"].startswith("not checked")
    idle = FakeShop(shop()).read(allow_idle=True, tolerance=0.1)["read_options"]
    assert idle["allow_idle"] is True and idle["tolerance"] == 0.1
    path = tmp_path / "t.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    loaded = heat.load_heat_file(path)
    assert loaded.read_options == doc["read_options"] and loaded.file_name == "t.json"
    assert loaded.file_sha256 == __import__("hashlib").sha256(path.read_bytes()).hexdigest()
    assert loaded.written_by["code_hash"] == doc["flowscout_build"]["code_hash"]
    old = {k: v for k, v in doc.items() if k != "read_options"}
    path.write_text(json.dumps(old), encoding="utf-8")
    assert heat.load_heat_file(path).read_options == {}
# ---------------------------------------------------------------- callers from metrics, not from the sample (Dec 2026)

def _rare(spans, name="batch", target="CartService", library="batch-client", calls=1, at=None, callee="cart"):
    """`calls` requests of a rarely used caller, put last in the last slice: the sample of `callee` does not reach them.
    `callee=None`: the target answers nowhere (no server span)."""
    at = T0 + 599 if at is None else at
    for j in range(calls):
        spans.append(span(name, f"r{name}{j}", f"{j}{name}b", "", at, "client", name="call", library=library,
                          rpc__service=target))
        if callee:
            spans.append(span(callee, f"r{name}{j}", f"{j}{name}c", f"{j}{name}b", at, name="CartService/Get"))
    return spans


def _keys_the_sample_learns(spans, service="cart"):
    sample = tc.take_sample(traffic.Tempo(CFG, FakeShop(spans).get), [(T0, T0 + 600)], [(service, "kind=server")])
    return tc.learnt_keys(sample).get(service, set())


def test_a_rare_caller_absent_from_the_sample_is_resolved_by_a_target_a_frequent_caller_shows():
    """The core case: `batch` sends ONE request to `cart` and is in no sampled trace. The sample only knows that the target
    CartService reaches `cart` (through `web`); the metrics know that `batch` sent a request there."""
    spans = _rare(shop())
    learnt = _keys_the_sample_learns(spans)
    assert ("web", "web-client", "CartService") in learnt                       # seen through the frequent caller
    assert not any(caller == "batch" for caller, _, _ in learnt)               # and the rare one is not in the sample
    services = FakeShop(spans).read()["services"]
    cart = rows(services)["cart"]
    assert cart["callers"] == {"batch": 1, "web": N}
    assert cart["check"] == f"{N + 1} with a caller, {N + 1} sent by batch, web"
    pair = next(p for p in services["pairs"] if p["caller"] == "batch")
    assert (pair["callee"], pair["role"], pair["count"]) == ("cart", "counted", 1)
    assert services["pairs_check"]["unresolved_calls"] == 0 and services["excluded"] == []


def test_the_callers_of_a_service_are_all_the_pairs_that_reach_it_with_their_counts():
    services = FakeShop(_rare(shop(), calls=5)).read()["services"]
    assert rows(services)["cart"]["callers"] == {"batch": 5, "web": N}
    assert rows(services)["web"]["callers"] == {"gateway": N}
    assert services["pairs_check"]["client_spans"] == sum(p["count"] for p in services["pairs"])    # every call is somewhere


def test_a_rare_caller_that_reaches_nothing_the_sample_knows_is_unresolved_with_its_count():
    services = FakeShop(_rare(shop(), calls=7, target="Ghost", callee=None)).read()["services"]
    ghost = [u for u in services["unresolved"] if u["target"] == "Ghost"]
    assert [(u["caller"], u["count"]) for u in ghost] == [("batch", 7)]
    assert "never show this target" in ghost[0]["why"]
    assert services["pairs_check"]["unresolved_calls"] == 7 and services["excluded"] == []
    assert services["pairs_check"]["pairs"]["database"] == 1


def test_a_service_whose_sum_does_not_match_says_which_calls_could_not_be_attributed():
    spans = shop()
    for j in range(40):                                      # `cart` gets 40 more requests, from a caller nobody sees
        spans += [span("ghost", f"g{j}", f"{j}gb", "", T0 + 599, "client", name="call", library="ghost-client",
                       rpc__service="Nowhere"),
                  span("cart", f"g{j}", f"{j}gc", f"{j}gb", T0 + 599, name="CartService/Get")]
    services = FakeShop(spans).read()["services"]
    why = next(e["why"] for e in services["excluded"] if e["service"] == "cart")
    assert why.endswith("; 40 client calls could not be attributed to any service (ghost -> Nowhere 40)")
    assert f"{N + 40} requests with a caller, but its callers (web) sent {N}" in why


def test_two_libraries_of_one_call_are_counted_once_the_one_the_sample_shows_as_outer():
    spans = shop()
    for s in list(spans):                                    # web -> grpc client -> http client -> cart
        if s["id"].endswith("wc"):
            inner = span("web", s["trace"], s["id"] + "i", s["id"], s["start"], "client", library="web-http",
                         rpc__service="CartService")
            for c in spans:
                if c["parent"] == s["id"]:
                    c["parent"] = inner["id"]
            spans.append(inner)
    services = FakeShop(spans).read()["services"]
    by_library = {p["library"]: p["role"] for p in services["pairs"] if p["caller"] == "web"}
    assert by_library == {"web-client": "nested library", "web-http": "counted"}
    assert rows(services)["cart"]["callers"] == {"web": N}


def test_a_rare_caller_with_two_libraries_none_shown_as_outer_is_unresolved_not_guessed():
    spans = _rare(shop(), calls=3)
    for s in spans:
        if s["id"].endswith("batchb") and s["parent"] == "":
            spans.append(span("batch", s["trace"], s["id"] + "x", "", s["start"], "client", library="batch-other",
                              rpc__service="CartService"))
            break
    services = FakeShop(spans).read()["services"]
    batch = [p for p in services["pairs"] if p["caller"] == "batch"]
    assert {p["role"] for p in batch} == {"unresolved"} and sum(p["count"] for p in batch) == 4
    assert "which is the outer" in batch[0]["why"]
    why = next(e["why"] for e in services["excluded"] if e["service"] == "cart")
    assert "4 client calls could not be attributed to any service" in why         # refused, with the calls named


class _Capped(FakeShop):
    """Answers a grouping of client spans with as many series as the backend's limit."""

    def __init__(self, spans, all_callers=True, only=()):
        super().__init__(spans)
        self.all_callers, self.only = all_callers, only

    def get(self, path, params):
        q = params.get("q", "")
        if path == "/api/metrics/query" and q.startswith("{kind=client") and " by (resource.service.name, " \
                "instrumentation:name, span.rpc.service" in q:
            per_caller = "resource.service.name=" in q.split("|")[0]
            if (self.all_callers and not per_caller) or any(f'"{c}"' in q.split("|")[0] for c in self.only):
                return {"series": [{"labels": [], "value": 1}] * traffic.SERIES_LIMIT}
        return super().get(path, params)


def test_over_the_series_limit_the_callers_are_grouped_one_by_one_and_nothing_changes():
    spans = _rare(shop())
    plain = FakeShop(spans).read()["services"]
    got = _Capped(spans).read()["services"]
    assert got["rows"] == plain["rows"] and got["pairs"] == plain["pairs"]


def test_a_caller_still_over_the_limit_is_one_unresolved_entry_and_the_section_is_still_written():
    spans = _rare(shop())
    doc = _Capped(spans, only=("web",)).read()
    services = doc["services"]
    web = [p for p in services["pairs"] if p["caller"] == "web"]
    assert [(p["role"], p["count"], p["why"]) for p in web] == [("unresolved", N, tc.CAPPED_WHY)]
    assert "services" in doc and "services" not in doc.get("kinds_missing", {})
    assert rows(services)["web"]["callers"] == {"gateway": N}                  # what others send is still counted
    why = next(e["why"] for e in services["excluded"] if e["service"] == "cart")
    assert "outside the application, but web (in it) could not be attributed" in why        # not "called from outside only"
    assert "cart" not in services["entry"]["services"]


class _Lossy(FakeShop):
    def get(self, path, params):
        out = super().get(path, params)
        if path == "/api/metrics/query" and params["q"] == "{kind=client} | count_over_time() by (resource.service.name)":
            out["series"][0]["value"] -= 1
        return out


def test_callers_that_do_not_add_up_to_the_client_spans_refuse_the_services_section_only():
    doc = _Lossy(shop()).read()
    assert "services" not in doc and "lost or repeated" in doc["kinds_missing"]["services"]
    assert "databases" in doc and "queues" in doc


class _OnePerCaller(FakeShop):
    """A backend that counts one caller's spans differently when grouped by target than by caller."""

    def get(self, path, params):
        out = super().get(path, params)
        q = params.get("q", "")
        if path == "/api/metrics/query" and q.startswith("{kind=client} | count_over_time() by (resource.service.name, "
                                                         "instrumentation:name, span.rpc"):
            out["series"][0]["value"] += 1
        return out


def test_groups_that_do_not_add_up_to_their_caller_refuse_the_services_section():
    doc = _OnePerCaller(shop()).read()
    assert "services" not in doc and "lost or repeated" in doc["kinds_missing"]["services"]


def test_a_call_to_a_database_is_not_an_unresolved_call():
    services = FakeShop(shop()).read()["services"]
    assert [(p["caller"], p["target"], p["count"]) for p in services["pairs"] if p["role"] == "database"] == [("cart", "valkey", N)]
    assert all(u["target"] != "valkey" for u in services["unresolved"])


def test_the_map_lists_the_callers_with_counts_and_says_what_is_unresolved():
    from flowscout import map_load
    services = FakeShop(_rare(shop(), calls=7, target="Ghost", callee=None)).read()
    load = map_load.build({k: services[k] for k in ("services", "databases", "queues")}, {}, "in 10 minutes", set())
    assert "from web: 120" in load["components"]["service:cart"]["detail"]
    assert any(f.startswith("Unresolved: 7 client calls could not be attributed") and "batch to Ghost 7" in f
               for f in load["findings"])


def test_a_services_section_written_before_the_pairs_existed_still_reads_on_the_map():
    from flowscout import map_load
    old = {"services": {"rows": [{"service": "cart", "count": 5, "check": "5 with a caller, 5 sent by web"}],
                        "excluded": [], "entry": {"services": []}}, "databases": {"rows": [], "excluded": []},
           "queues": {"rows": [], "excluded": []}}
    load = map_load.build(old, {}, "in 10 minutes", set())
    assert "check: 5 with a caller, 5 sent by web" in load["components"]["service:cart"]["detail"]
    assert not any(line.startswith("from ") for line in load["components"]["service:cart"]["detail"])
    assert not any(f.startswith("Unresolved") for f in load["findings"])


def test_database_spans_without_an_address_do_not_break_the_attribution_of_the_calls_that_name_a_url_only():
    spans = _urls(shop())                                    # the gateway names only a URL, in one library
    for i in range(7):                                       # and the same library also makes database spans with no address
        spans.append(span("gateway", f"d{i}", f"{i}gd", "", T0 + i, "client", library="gateway-client", db__system="redis"))
    services = FakeShop(spans).read()["services"]
    gateway = next(r for r in services["no_target"]["by_caller"] if r["caller"] == "gateway")
    assert gateway["hosts"] == {"other": N, "web": N} and gateway["unresolved"] == 0
    assert (("gateway", "gateway-client", ""), 7) in [((p["caller"], p["library"], p["target"]), p["count"])
                                                       for p in services["pairs"] if p["role"] == "database"]


def test_a_client_group_with_a_target_is_not_taken_for_the_database_calls_at_its_address():
    """`cart` makes 5 calls that name an rpc service and carry the database's address too: not database calls."""
    odd = [span("cart", f"k{i}", f"{i}k", "", T0 + i, "client", library="cart-client", rpc__service="Svc",
                server__address="valkey") for i in range(5)]
    services = FakeShop(odd + shop()).read()["services"]            # the group with the target comes first
    got = {(p["target"], p["role"]): p["count"] for p in services["pairs"] if p["caller"] == "cart"}
    assert got == {("Svc", "unresolved"): 5, ("valkey", "database"): N}


class _OtherAddress(FakeShop):
    """The grouping that tells database calls says another address than the grouping by target does."""

    def get(self, path, params):
        out = super().get(path, params)
        if path == "/api/metrics/query" and "span.db.system" in params.get("q", "") and " by (" in params["q"]:
            for s in out["series"]:
                for label in s["labels"]:
                    if label["key"] == "span.server.address" and label["value"]["stringValue"] == "valkey":
                        label["value"]["stringValue"] = "elsewhere"
        return out


def test_database_calls_that_the_two_groupings_place_differently_refuse_the_services_section():
    doc = _OtherAddress(shop()).read()
    assert "services" not in doc and "second grouping are not in the first" in doc["kinds_missing"]["services"]


class _Shifted(FakeShop):
    """One client span moved from one caller to another in the count by caller: the total is the same."""

    def get(self, path, params):
        out = super().get(path, params)
        if path == "/api/metrics/query" and params["q"] == "{kind=client} | count_over_time() by (resource.service.name)":
            out["series"][0]["value"] += 1
            out["series"][1]["value"] -= 1
        return out


def test_a_caller_whose_groups_do_not_add_up_to_its_count_refuses_even_when_the_total_agrees():
    doc = _Shifted(shop()).read()
    assert "services" not in doc and "client spans, but" in doc["kinds_missing"]["services"]


class _Ungrouped(FakeShop):
    """The second count of all client spans (the first is the database check's, the second the callers') is one too many."""
    asked = 0

    def get(self, path, params):
        out = super().get(path, params)
        if path == "/api/metrics/query" and params["q"] == "{kind=client} | count_over_time()":
            self.asked += 1
            if self.asked == 2:
                out["series"][0]["value"] += 1
        return out


def test_the_callers_that_add_up_to_less_than_all_client_spans_refuse_the_services_section():
    doc = _Ungrouped(shop()).read()
    assert "services" not in doc and "when grouped by caller" in doc["kinds_missing"]["services"]


def test_a_capped_caller_that_also_makes_database_calls_leaves_none_of_them_behind():
    doc = _Capped(shop(), only=("cart",)).read()
    services = doc["services"]
    assert "services" not in doc.get("kinds_missing", {})
    assert [(p["role"], p["count"]) for p in services["pairs"] if p["caller"] == "cart"] == [("unresolved", N)]


def test_the_map_names_the_requests_without_a_parent_span_and_the_difference():
    from flowscout import map_load
    extra = [span("web", "x0", "0x", "", T0 + 3, "client", rpc__service="CartService")]
    services = FakeShop(shop() + _orphans(30) + extra).read()
    load = map_load.build({k: services[k] for k in ("services", "databases", "queues")}, {}, "in 10 minutes", set())
    detail = load["components"]["service:cart"]["detail"]
    assert "30 of them had no parent span: CartService/Get" in detail
    assert any("1 call without a server span (allowed: within the tolerance or" in line for line in detail)


def test_a_difference_of_two_is_said_in_plural():
    extra = [span("web", f"x{i}", f"{i}x", "", T0 + 3 + i, "client", rpc__service="CartService") for i in range(2)]
    cart = rows(FakeShop(shop() + extra).read()["services"])["cart"]
    assert cart["difference"] == {"calls_without_server_span": 2} and "; 2 calls without a server span" in cart["check"]


def _finding(rows_, when="in 10 minutes"):
    from flowscout import map_load
    services = {"rows": rows_, "excluded": [], "entry": {"services": ["gw"], "gateway": "gw"}}
    return map_load._findings(services, {"rows": []}, [], when)[0]


def test_the_busiest_finding_shows_the_split_when_most_requests_have_no_parent_span():
    row = {"service": "flagd", "count": 4644, "no_parent": {"count": 3110, "operations": ["x"]}}
    other = {"service": "cart", "count": 100}
    assert _finding([row, other, {"service": "gw", "count": 9999}]) == (
        "Busiest after entry services (gw): flagd, 4,644 requests (3,110 without a parent span) in 10 minutes.")


def test_the_busiest_finding_says_nothing_of_a_split_at_half_or_less_or_with_none():
    half = {"service": "flagd", "count": 100, "no_parent": {"count": 50, "operations": ["x"]}}
    assert _finding([half, {"service": "gw", "count": 999}]) == "Busiest after entry services (gw): flagd, 100 requests in 10 minutes."
    assert "without" not in _finding([{"service": "cart", "count": 7}, {"service": "gw", "count": 999}])
    # the split is of the busiest service only
    small = {"service": "x", "count": 60, "no_parent": {"count": 60, "operations": ["x"]}}
    assert "without" not in _finding([{"service": "cart", "count": 70}, small, {"service": "gw", "count": 999}])


def test_the_busiest_finding_names_each_of_tied_services_with_a_split():
    a = {"service": "a", "count": 10, "no_parent": {"count": 9, "operations": ["x"]}}
    b = {"service": "b", "count": 10}
    assert _finding([a, b, {"service": "gw", "count": 99}]) == (
        "Busiest after entry services (gw): a, b, 10 requests (without a parent span: a 9) in 10 minutes.")
