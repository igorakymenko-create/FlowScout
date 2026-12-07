"""Stage 1: api_calls survive flows.json round-trips, an old flows.json
without the field still loads, and the report shows them without ever
containing anything sensitive."""
import json

from flowscout.models import Flow, FlowStatus, Risk, RunResult, StateNode, Transition
from flowscout.report import render_html

SECRET = "tok_LEAK_9f86d081884c7d659a2feaa0c55ad015"


def _run(calls_a, calls_b=None):
    run = RunResult(project="p", start_url="https://app.test/", config={"allowed_domains": ["app.test"],
                    "limits": {}})
    run.states["s1"] = StateNode(fingerprint="s1", url_pattern="https://app.test/", raw_url="https://app.test/",
                                  title="Home", candidates=[])
    t1 = Transition(from_fp="s1", to_fp="s2", action_label="Add to cart", action_norm_signature="add-to-cart-*",
                    risk=Risk.MUTATING, api_calls=calls_a)
    t2 = Transition(from_fp="s2", to_fp="s3", action_label="Checkout", action_norm_signature="checkout",
                    risk=Risk.MUTATING, api_calls=calls_b)
    run.flows.append(Flow(id=1, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=[t1, t2]))
    run.flows.append(Flow(id=2, status=FlowStatus.DUPLICATE, duplicate_of=1, dedup_reason="", transitions=[t1]))
    return run


CALLS = [{"method": "POST", "path": "/api/cart/{id}", "status": 200, "count": 2},
         {"method": "GET", "path": "/api/stock", "status": 503, "count": 1},
         {"method": "POST", "path": "/graphql", "status": 200, "count": 1, "operation": "Checkout"}]


def test_round_trip_keeps_api_calls_and_distinguishes_none_from_empty():
    run = _run(CALLS, [])
    back = RunResult.from_json(json.loads(json.dumps(run.to_json())))
    t1, t2 = back.flows[0].transitions
    assert t1.api_calls == CALLS and t1.api_calls_truncated is False
    assert t2.api_calls == []
    assert _run(None).flows[0].transitions[0].api_calls is None


def test_old_flows_json_without_the_field_still_loads():
    data = json.loads(json.dumps(_run(CALLS).to_json()))
    for f in data["flows"]:
        for t in f["transitions"]:
            t.pop("api_calls"); t.pop("api_calls_truncated")
    back = RunResult.from_json(data)
    assert back.flows[0].transitions[0].api_calls is None
    html = render_html(back)
    # nothing recorded -> no section and no claim about what was recorded
    assert "API endpoints by UI step" not in html
    assert "same-domain XHR/fetch" not in html


def test_report_shows_calls_errors_and_run_level_table():
    html = render_html(RunResult.from_json(json.loads(json.dumps(_run(CALLS, []).to_json()))))
    assert "API calls (4, 1 failed or 4xx/5xx)" in html
    assert "POST /api/cart/{id}" in html and "HTTP 503" in html and "[Checkout]" in html
    assert "no same-domain API calls observed" in html           # the empty recording is stated, not omitted
    assert "API endpoints by UI step" in html
    assert "same-domain XHR/fetch" in html               # the run-conditions disclosure
    # the shared step appears in 2 flows but is ONE step for the endpoint
    row = next(r for r in html.split("<tr") if "POST /api/cart/{id}" in r and "<td" in r)
    assert '<td class="num">1</td><td class="num">2</td><td class="num">2</td>' in row


def test_recording_off_is_stated_and_nothing_is_claimed():
    run = _run(None)
    run.config["record_api_calls"] = False
    html = render_html(run)
    assert "not recorded for this run" in html
    assert "API endpoints by UI step" not in html


def test_report_and_json_never_contain_a_secret():
    calls = [{"method": "GET", "path": "/api/search", "status": 200, "count": 1}]
    run = _run(calls)
    assert SECRET not in json.dumps(run.to_json()) and SECRET not in render_html(run)


def test_same_endpoint_with_two_statuses_in_one_shared_step_is_counted_once_per_step():
    calls = [{"method": "GET", "path": "/api/x", "status": 200, "count": 3},
             {"method": "GET", "path": "/api/x", "status": 503, "count": 1}]
    html = render_html(_run(calls))
    row = next(r for r in html.split("<tr") if "GET /api/x" in r and "<td" in r)
    assert '<td class="num">1</td><td class="num">2</td><td class="num">4</td>' in row  # 1 step, 2 flows, 4 calls


def test_warning_checkpoints_are_listed_but_not_counted_as_raised_checkpoints():
    from flowscout.models import Checkpoint
    run = _run(None)
    assert run.summary()["checkpoints"] == 0 and "checkpoint_warnings" not in run.summary()    # unchanged shape
    run.checkpoints.append(Checkpoint(kind="warning", flow_id=None, state_fp=None, message="Trace headers followed a redirect"))
    summary = run.summary()
    assert summary["checkpoints"] == 0 and summary["checkpoint_warnings"] == 1
    html = render_html(run)
    assert "Trace headers followed a redirect" in html and "only the warning(s) below" in html
    run.checkpoints.append(Checkpoint(kind="error", flow_id=None, state_fp=None, message="boom"))
    assert run.summary()["checkpoints"] == 1


def test_a_call_the_browser_cancelled_is_worded_so_and_is_not_styled_as_an_error():
    from flowscout.report import _api_call_is_error, _api_call_line
    cancelled = {"method": "POST", "path": "/beacon", "status": None, "count": 1, "failed": True, "aborted": True}
    failed = {"method": "POST", "path": "/api/x", "status": None, "count": 1, "failed": True}
    assert not _api_call_is_error(cancelled) and _api_call_is_error(failed)
    assert "cancelled by the browser" in _api_call_line(cancelled) and "request failed" in _api_call_line(failed)


def test_the_endpoint_table_says_cancelled_for_a_call_the_browser_cancelled():
    from flowscout.report import _api_endpoints_html
    run = _run([{"method": "POST", "path": "/beacon", "status": None, "count": 1, "failed": True, "aborted": True}], [])
    html = _api_endpoints_html(run)
    assert "cancelled" in html and "failed" not in html
