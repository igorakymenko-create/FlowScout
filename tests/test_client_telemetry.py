"""Browser telemetry is not a backend footprint: spans from a resource whose telemetry SDK language is a browser
one are kept in `client_services`, out of the server set (`services`, databases, queues, span and error
counts) that blast and verify work with. Bodies are synthetic OTLP (structure only)."""
import json

import pytest

from flowscout import blast, otel
from flowscout.models import Flow, FlowStatus, Risk, RunResult, StateNode, Transition
from flowscout.otel import BackendConfig, parse_spans, read_footprints, reduce_footprint
from flowscout.report import render_html


def resource(service, language=None, spans=2, error=False, db=None):
    attrs = [{"key": "service.name", "value": {"stringValue": service}}]
    if language is not None:
        attrs.append({"key": "telemetry.sdk.language", "value": {"stringValue": language}})
    out = []
    for i in range(spans):
        span = {"traceId": "a" * 32, "spanId": f"{sum(map(ord, service)) * 31 % 0xffff:04x}{i:012x}", "name": "x", "kind": 1,
                "status": {"code": 2} if error else {}, "attributes": []}
        if db:
            span["attributes"] = [{"key": "db.system", "value": {"stringValue": db}}]
        out.append(span)
    return {"resource": {"attributes": attrs}, "scopeSpans": [{"scope": {}, "spans": out}]}


def body(*resources):
    return json.dumps({"result": {"resourceSpans": list(resources)}})


def footprint(*resources):
    return reduce_footprint(parse_spans(body(*resources)))


def test_the_browsers_spans_are_kept_apart_from_the_servers():
    fp = footprint(resource("frontend", "nodejs", 3), resource("cart", "dotnet", 2, db="redis"), resource("frontend-web", "webjs", 4))
    assert fp["services"] == ["cart", "frontend"] and fp["client_services"] == ["frontend-web"]
    assert fp["span_count"] == 5 and fp["client_span_count"] == 4, "the server count does not include the page's own spans"
    assert fp["db_systems"] == ["redis"]


def test_an_error_in_the_browser_is_not_a_backend_error():
    fp = footprint(resource("cart", "dotnet", 2), resource("frontend-web", "webjs", 3, error=True))
    assert fp["error_spans"] == 0 and fp["client_services"] == ["frontend-web"]
    assert footprint(resource("cart", "dotnet", 2, error=True))["error_spans"] == 2


@pytest.mark.parametrize("language", ["WEBJS", " webjs ", "webjs"])
def test_the_language_is_compared_without_case_or_padding(language):
    assert footprint(resource("fw", language))["client_services"] == ["fw"]


@pytest.mark.parametrize("language", [None, "", "nodejs", "java", "go", "cpp", "dotnet", "python", "js"])
def test_anything_else_is_a_server(language):
    fp = footprint(resource("svc", language))
    assert fp["services"] == ["svc"] and fp["client_services"] == [] and fp["client_span_count"] == 0


def test_a_trace_with_only_browser_spans_has_an_empty_server_footprint_not_a_missing_one():
    fp = footprint(resource("frontend-web", "webjs", 2))
    assert fp["services"] == [] and fp["span_count"] == 0 and fp["client_services"] == ["frontend-web"]


def test_the_language_attribute_is_a_recognised_one_so_fixtures_may_carry_it():
    assert "telemetry.sdk.language" in otel.RECOGNISED_ATTRIBUTES


def test_the_browser_marks_are_a_set_to_extend_not_a_special_case():
    assert otel.CLIENT_SDK_LANGUAGES == frozenset({"webjs"})


# ---------------------------------------------------------------- what reads footprints

def _step(footprint=None, ids=("a" * 32,)):
    return Transition(from_fp="a", to_fp="b", action_label="Open", action_norm_signature="open", risk=Risk.SAFE,
                      trace_ids=list(ids), backend_footprint=footprint)


def _run(*steps):
    run = RunResult(project="p", start_url="https://app.test/", config={})
    run.states["a"] = StateNode(fingerprint="a", url_pattern="https://app.test/", raw_url="https://app.test/", title="h", candidates=[])
    run.flows.append(Flow(id=1, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=list(steps)))
    return run


class Clock:
    now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, s):
        self.now += s
        assert self.now < 500


def _read(step, spans):
    clock = Clock()
    return read_footprints(_run(step), BackendConfig(kind="jaeger", url="http://x", quiet_s=1, poll_s=1, max_wait_s=20),
                           fetch=lambda t: spans, clock=clock, sleep=clock.sleep)


def test_a_complete_footprint_read_before_the_split_is_read_again_and_loses_the_browser_from_its_services():
    old = {"status": "complete", "services": ["cart", "frontend-web"], "db_instances": [], "span_count": 5,
           "traces_found": 1, "traces_total": 1}
    step = _step(dict(old))
    _read(step, parse_spans(body(resource("cart", "dotnet", 2), resource("frontend-web", "webjs", 3))))
    assert step.backend_footprint["services"] == ["cart"] and step.backend_footprint["client_services"] == ["frontend-web"]


def test_the_old_reading_stays_when_the_trace_has_gone():
    old = {"status": "complete", "services": ["cart", "frontend-web"], "db_instances": [], "span_count": 5,
           "traces_found": 1, "traces_total": 1}
    step = _step(dict(old))
    _read(step, None)
    assert step.backend_footprint == old


def test_a_current_footprint_is_not_read_again():
    current = {"status": "complete", "services": ["cart"], "db_instances": [], "client_services": [], "span_count": 2,
               "traces_found": 1, "traces_total": 1}
    step = _step(dict(current))
    asked = []
    clock = Clock()
    read_footprints(_run(step), BackendConfig(kind="jaeger", url="http://x", quiet_s=1, poll_s=1, max_wait_s=20),
                    fetch=lambda t: asked.append(t), clock=clock, sleep=clock.sleep)
    assert asked == [] and step.backend_footprint == current


def test_the_quality_of_a_reading_counts_the_browsers_spans_too_so_the_split_does_not_look_like_a_loss():
    split = {"status": "complete", "traces_found": 1, "span_count": 3, "client_span_count": 4}
    whole = {"status": "complete", "traces_found": 1, "span_count": 7}
    assert otel._quality(split) == otel._quality(whole) and otel._quality(split) > otel._quality({**split, "client_span_count": 1})


def test_blast_works_from_the_server_set_and_calls_an_unsplit_footprint_legacy():
    split = {"status": "complete", "services": ["cart"], "db_systems": [], "messaging": [], "db_instances": [],
             "db_unaddressed": [], "client_services": ["frontend-web"], "span_count": 2, "traces_found": 1, "traces_total": 1}
    assert blast.footprint_components(split) == {"service:cart"}
    run = _run(_step(split), _step({**split, "client_services": None}))
    del run.flows[0].transitions[1].backend_footprint["client_services"]
    run.blast = blast.analyze(run)
    assert run.blast["legacy_footprints"] == 1


def test_the_report_names_the_browser_telemetry_as_not_backend():
    fp = {"status": "complete", "services": ["cart"], "db_systems": [], "messaging": [], "db_instances": [],
          "client_services": ["frontend-web"], "span_count": 2, "client_span_count": 3, "traces_found": 1, "traces_total": 1}
    run = _run(_step(fp))
    run.otel_status = "ok: 1 complete"
    html = render_html(run)
    assert "browser telemetry (not backend) frontend-web" in html and "services cart" in html


def test_a_blast_report_over_unsplit_footprints_says_browser_telemetry_may_be_listed_and_what_to_do():
    old = {"status": "complete", "services": ["cart", "frontend-web"], "db_systems": [], "messaging": [], "span_count": 2,
           "traces_found": 1, "traces_total": 1}
    run = _run(_step(old))
    run.blast = blast.analyze(run)
    html = render_html(run)
    assert "1 footprint(s) were read by an older reader" in html and "browser telemetry may be listed" in html
    split = {**old, "services": ["cart"], "db_instances": [], "client_services": ["frontend-web"], "client_span_count": 1}
    fresh = _run(_step(split))
    fresh.blast = blast.analyze(fresh)
    assert "older reader" not in render_html(fresh)
