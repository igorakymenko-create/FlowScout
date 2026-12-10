"""A step's footprint split by the API call behind each trace. Spans are the dicts `parse_spans` makes."""
from flowscout import otel, verify
from flowscout.models import Flow, FlowStatus, Risk, RunResult, StateNode, Transition
from flowscout.otel import BackendConfig, read_footprints, split_by_call

from tests.test_otel_pass import FakeClock


def span(trace, service, **kw):
    base = {"trace_id": trace, "span_id": f"{abs(hash((trace, service, str(kw)))) % 10**16:016x}", "service": service,
            "client": False, "db_system": "", "db_address": "", "messaging_system": "", "messaging_destination": "", "error": False}
    base.update(kw)
    return base


A, B, C, D = "a" * 32, "b" * 32, "c" * 32, "d" * 32
SPANS = {
    A: [span(A, "frontend"), span(A, "cart"), span(A, "cart", db_system="redis", db_address="valkey:6379")],
    B: [span(B, "frontend"), span(B, "recommendation"), span(B, "product-catalog")],
    C: [span(C, "frontend"), span(C, "ad", error=True)],
    D: [span(D, "frontend"), span(D, "currency")],
}


def step(calls, ids=(A, B, C, D)):
    return Transition(from_fp="a", to_fp="b", action_label="Add to cart", action_norm_signature="add", risk=Risk.MUTATING,
                      trace_ids=list(ids), api_calls=calls)


def call(method, path, *ids, **kw):
    return {"method": method, "path": path, "status": 200, "count": max(1, len(ids)), "trace_ids": list(ids), **kw}


def test_each_call_gets_the_services_of_its_own_trace_and_the_rest_is_unattributed():
    s = step([call("POST", "/api/cart", A), call("GET", "/api/recommendations", B)])
    out = split_by_call(s, SPANS)
    assert set(out["calls"]) == {"POST /api/cart", "GET /api/recommendations"}
    assert out["calls"]["POST /api/cart"]["services"] == ["cart", "frontend"]
    assert out["calls"]["POST /api/cart"]["db_instances"] == ["redis@valkey:6379"]
    assert out["calls"]["GET /api/recommendations"]["services"] == ["frontend", "product-catalog", "recommendation"]
    assert out["unattributed"]["services"] == ["ad", "currency", "frontend"]               # C and D: no call names them
    assert out["unattributed"]["traces"] == 2 and out["calls"]["POST /api/cart"]["traces"] == 1


def test_the_same_call_twice_with_two_traces_is_one_group_with_both():
    s = step([call("GET", "/api/cart", A), call("GET", "/api/cart", B, status=500)])
    out = split_by_call(s, SPANS)
    assert list(out["calls"]) == ["GET /api/cart"]
    assert out["calls"]["GET /api/cart"]["traces"] == 2
    assert {"cart", "recommendation"} <= set(out["calls"]["GET /api/cart"]["services"])


def test_a_trace_reused_by_two_calls_belongs_to_neither():
    s = step([call("GET", "/api/a", A, B), call("GET", "/api/b", B, C)])
    out = split_by_call(s, SPANS)
    assert out["calls"]["GET /api/a"]["traces"] == 1 and out["calls"]["GET /api/b"]["traces"] == 1
    assert out["unattributed"]["traces"] == 2                                              # B (shared) and D (named by nobody)
    assert "recommendation" in out["unattributed"]["services"] and "recommendation" not in out["calls"]["GET /api/a"]["services"]


def test_a_graphql_operation_is_part_of_the_call_name():
    s = step([call("POST", "/graphql", A, operation="addItem")])
    assert list(split_by_call(s, SPANS)["calls"]) == ["POST /graphql addItem"]


def test_no_trace_named_by_any_call_means_unknown_not_empty():
    assert split_by_call(step([{"method": "GET", "path": "/x", "status": 200, "count": 1}]), SPANS) is None
    assert split_by_call(step(None), SPANS) is None and split_by_call(step([]), SPANS) is None


def test_a_trace_the_backend_does_not_have_is_counted_not_dropped():
    s = step([call("GET", "/api/x", A, "e" * 32)], ids=(A, "e" * 32))
    out = split_by_call(s, SPANS)
    assert out["calls"]["GET /api/x"]["traces"] == 2 and out["calls"]["GET /api/x"]["traces_found"] == 1


def test_a_trace_cut_off_by_the_cap_is_not_attributed_it_was_never_read():
    s = step([call("GET", "/api/x", A, B)], ids=(A,))                    # B was not in the step's trace ids
    out = split_by_call(s, SPANS)
    assert out["calls"]["GET /api/x"]["traces"] == 1


def test_the_call_name_is_the_one_verify_uses():
    for c in ({"method": "GET", "path": "/a"}, {"method": "POST", "path": "/graphql", "operation": "q"}):
        assert otel.call_key(c) == verify._call_key(c)


def test_the_footprint_read_writes_by_call_and_the_union_is_unchanged():
    clock = FakeClock()
    s = step([call("POST", "/api/cart", A), call("GET", "/api/recommendations", B)], ids=(A, B))
    run = RunResult(project="p", start_url="https://app.test/", config={"allowed_domains": ["app.test"]})
    run.states["a"] = StateNode(fingerprint="a", url_pattern="/", raw_url="/", title="t", candidates=[])
    run.flows.append(Flow(id=1, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=[s]))
    cfg = BackendConfig(kind="jaeger", url="http://x", quiet_s=10.0, poll_s=3.0, max_wait_s=60.0)
    read_footprints(run, cfg, fetch=lambda tid: SPANS[tid], clock=clock, sleep=clock.sleep)
    fp = s.backend_footprint
    assert fp["status"] == "complete" and set(fp["by_call"]["calls"]) == {"POST /api/cart", "GET /api/recommendations"}
    union = set()
    for piece in fp["by_call"]["calls"].values():
        union |= set(piece["services"])
    assert union | set(fp["by_call"]["unattributed"].get("services", [])) == set(fp["services"])     # the split loses nothing
    assert fp["span_count"] == len(SPANS[A]) + len(SPANS[B])


def test_a_step_without_named_traces_gets_no_by_call():
    clock = FakeClock()
    s = step(None, ids=(A,))
    run = RunResult(project="p", start_url="https://app.test/", config={"allowed_domains": ["app.test"]})
    run.states["a"] = StateNode(fingerprint="a", url_pattern="/", raw_url="/", title="t", candidates=[])
    run.flows.append(Flow(id=1, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=[s]))
    cfg = BackendConfig(kind="jaeger", url="http://x", quiet_s=10.0, poll_s=3.0, max_wait_s=60.0)
    read_footprints(run, cfg, fetch=lambda tid: SPANS[tid], clock=clock, sleep=clock.sleep)
    assert "by_call" not in s.backend_footprint and otel.is_legacy_footprint(s.backend_footprint) is False


def test_a_piece_carries_server_side_sets_only_never_browser_telemetry():
    spans = {A: SPANS[A] + [span(A, "frontend-web", client=True)]}
    out = split_by_call(step([call("POST", "/api/cart", A)], ids=(A,)), spans)
    piece = out["calls"]["POST /api/cart"]
    assert "frontend-web" not in piece["services"] and not any(k.startswith("client") for k in piece)
    assert set(piece) <= set(otel._PIECE_KEYS) | {"traces", "traces_found"}
