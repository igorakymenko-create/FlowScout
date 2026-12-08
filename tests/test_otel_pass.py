"""Stage 3's client and post-crawl pass: against a local HTTP server that
serves the real (sanitized) Jaeger/Tempo answers, and against fake fetch
functions with a fake clock for the polling rules."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from flowscout import otel
from flowscout.models import Flow, FlowStatus, Risk, RunResult, StateNode, Transition
from flowscout.otel import (
    BackendConfig, OtelBackendError, backend_from_config, fetch_trace, parse_spans, read_footprints,
)

FIX = Path(__file__).parent / "fixtures" / "otel"
SECRET = "S3CRET-TOKEN-VALUE"
JAEGER_BODY = (FIX / "jaeger_v3_trace.json").read_text(encoding="utf-8")
TEMPO_BODY = (FIX / "tempo_v1_trace.json").read_text(encoding="utf-8")
TRACE_ID = parse_spans(JAEGER_BODY)[0]["trace_id"]
OTHER_ID = "f" * 32
REJECTED_ID = "b" * 32


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = 0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        self.sleeps += 1
        assert self.sleeps < 500, "runaway polling: the wait ceiling did not stop the loop"


def _step(ids, footprint=None):
    return Transition(from_fp="a", to_fp="b", action_label="Place order", action_norm_signature="place-order",
                      risk=Risk.MUTATING, trace_ids=list(ids), backend_footprint=footprint)


def _run(*steps):
    run = RunResult(project="p", start_url="https://app.test/", config={"allowed_domains": ["app.test"]})
    run.states["a"] = StateNode(fingerprint="a", url_pattern="https://app.test/", raw_url="https://app.test/",
                                title="Home", candidates=[])
    run.flows.append(Flow(id=1, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=list(steps)))
    return run


def _cfg(**kw):
    kw.setdefault("quiet_s", 10.0)
    kw.setdefault("poll_s", 3.0)
    kw.setdefault("max_wait_s", 60.0)
    return BackendConfig(kind="jaeger", url="http://x", **kw)


# ---------------------------------------------------------------- polling rules

def test_a_trace_is_complete_only_after_its_span_count_held_still_for_the_quiet_period():
    clock = FakeClock()
    fetches = []

    def fetch(trace_id):
        fetches.append(clock.now)
        return parse_spans(JAEGER_BODY)

    step = _step([TRACE_ID])
    status = read_footprints(_run(step), _cfg(), fetch=fetch, clock=clock, sleep=clock.sleep)
    assert status.startswith("ok:") and step.backend_footprint["status"] == "complete"
    assert clock.now >= 10.0 and len(fetches) >= 4                  # kept looking for the whole quiet period
    assert step.backend_footprint["span_count"] == 62 and step.backend_footprint["traces_found"] == 1


def test_a_trace_still_growing_at_the_deadline_is_partial_not_complete():
    clock = FakeClock()
    spans = parse_spans(JAEGER_BODY)
    calls = [0]

    def fetch(trace_id):
        calls[0] += 1
        return spans[:calls[0]]                                       # one more span every poll, forever

    step = _step([TRACE_ID])
    status = read_footprints(_run(step), _cfg(), fetch=fetch, clock=clock, sleep=clock.sleep)
    assert step.backend_footprint["status"] == "partial" and status.startswith("incomplete:")
    assert clock.now <= 60.0 + 3.0                                    # max_wait_s is a ceiling, not a pause


def test_a_trace_that_never_appears_is_not_found_and_the_run_waits_only_up_to_the_ceiling():
    clock = FakeClock()
    step = _step([TRACE_ID])
    status = read_footprints(_run(step), _cfg(max_wait_s=20), fetch=lambda t: None, clock=clock, sleep=clock.sleep)
    assert step.backend_footprint == {"status": "not_found", "traces_found": 0, "traces_total": 1}
    assert status.startswith("incomplete:") and clock.now <= 23.0


def test_some_traces_found_and_some_not_is_partial_with_the_counts():
    clock = FakeClock()
    step = _step([TRACE_ID, OTHER_ID])
    read_footprints(_run(step), _cfg(max_wait_s=15),
                    fetch=lambda t: parse_spans(JAEGER_BODY) if t == TRACE_ID else None, clock=clock, sleep=clock.sleep)
    fp = step.backend_footprint
    assert fp["status"] == "partial" and (fp["traces_found"], fp["traces_total"]) == (1, 2) and fp["span_count"] == 62


def test_a_step_without_trace_ids_is_left_alone_and_a_run_without_any_says_why():
    run = _run(Transition(from_fp="a", to_fp="b", action_label="x", action_norm_signature="x", risk=Risk.SAFE))
    assert read_footprints(run, _cfg(), fetch=lambda t: 1 / 0).startswith("skipped: no step has trace ids")


# -------------------------------------------------------- repeating the pass

def test_a_complete_step_is_never_read_again_and_a_partial_one_is_finished():
    clock = FakeClock()
    done = _step(["1" * 32], footprint={"status": "complete", "services": ["kept"], "db_instances": [], "client_services": [], "traces_found": 1, "traces_total": 1})
    todo = _step([TRACE_ID], footprint={"status": "partial", "traces_found": 0, "traces_total": 1})
    asked = []

    def fetch(trace_id):
        asked.append(trace_id)
        return parse_spans(JAEGER_BODY)

    read_footprints(_run(done, todo), _cfg(), fetch=fetch, clock=clock, sleep=clock.sleep)
    assert set(asked) == {TRACE_ID} and done.backend_footprint["services"] == ["kept"]
    assert todo.backend_footprint["status"] == "complete"


def test_a_late_run_against_a_dead_backend_destroys_nothing():
    good = {"status": "complete", "services": ["a"], "traces_found": 1, "traces_total": 1}
    partial = {"status": "partial", "services": ["a", "b"], "span_count": 9, "traces_found": 1, "traces_total": 2}
    step = _step([TRACE_ID, OTHER_ID], footprint=dict(partial))

    def dead(trace_id):
        raise OtelBackendError("backend is unreachable (ConnectionRefusedError)")

    clock = FakeClock()
    status = read_footprints(_run(step), _cfg(), fetch=dead, clock=clock, sleep=clock.sleep)
    assert status.startswith("unavailable: backend is unreachable")
    assert step.backend_footprint == partial                          # a worse (not_found) reading did not replace it
    assert good["status"] == "complete"


def test_a_worse_reading_never_replaces_a_better_one():
    better = {"status": "partial", "services": ["a"], "span_count": 5, "traces_found": 1, "traces_total": 2}
    step = _step([TRACE_ID, OTHER_ID], footprint=dict(better))
    clock = FakeClock()
    read_footprints(_run(step), _cfg(max_wait_s=5), fetch=lambda t: None, clock=clock, sleep=clock.sleep)
    assert step.backend_footprint == better


def test_an_error_midway_keeps_what_was_found_as_partial():
    clock = FakeClock()
    step = _step([TRACE_ID, OTHER_ID])

    def fetch(trace_id):
        if trace_id == OTHER_ID:
            raise OtelBackendError("backend answered HTTP 500")
        return parse_spans(JAEGER_BODY)

    status = read_footprints(_run(step), _cfg(), fetch=fetch, clock=clock, sleep=clock.sleep)
    assert status.startswith("unavailable:") and step.backend_footprint["status"] == "partial"
    assert step.backend_footprint["traces_found"] == 1


def test_one_trace_shared_by_two_steps_is_fetched_once():
    clock = FakeClock()
    asked = []
    a, b = _step([TRACE_ID]), _step([TRACE_ID])
    read_footprints(_run(a, b), _cfg(), fetch=lambda t: asked.append(t) or parse_spans(JAEGER_BODY),
                    clock=clock, sleep=clock.sleep)
    first_round = asked[:1]
    assert first_round == [TRACE_ID] and asked.count(TRACE_ID) == len(asked)
    assert a.backend_footprint["status"] == b.backend_footprint["status"] == "complete"


# ----------------------------------------------------------- the real client

class _Backend(BaseHTTPRequestHandler):
    """Jaeger-shaped under /jaeger/ui, Tempo-shaped at /tempo; both optionally behind a bearer token."""
    log = []
    require_token = None

    def log_message(self, *a):
        pass

    def _reply(self, code, body="", ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        _Backend.log.append((self.path, self.headers.get("Authorization"), self.headers.get("X-Scope-OrgID")))
        if _Backend.require_token and self.headers.get("Authorization") != f"Bearer {_Backend.require_token}":
            return self._reply(401, "unauthorized: " + (self.headers.get("Authorization") or ""))
        path = self.path
        if path.startswith("/jaeger/ui/api/v3/traces/"):
            tid = path.rsplit("/", 1)[1]
            if tid == REJECTED_ID:
                return self._reply(400, '{"error":{"httpCode":400,"message":"invalid trace id"}}')
            if tid == TRACE_ID:
                return self._reply(200, JAEGER_BODY)
            return self._reply(404, '{"error":{"httpCode":404,"message":"No traces found"}}\n')
        if path.startswith("/tempo/api/traces/"):
            tid = path.rsplit("/", 1)[1]
            return self._reply(200, TEMPO_BODY) if tid == TRACE_ID else self._reply(404, "")
        if path.startswith("/down/"):
            return self._reply(503, "busy")
        if path.startswith("/notjson/"):
            return self._reply(200, "<html>login</html>", "text/html")
        return self._reply(404, "404 page not found\n", "text/plain")        # a wrong route is not a missing trace


@pytest.fixture(scope="module")
def backend():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Backend)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def test_both_real_formats_over_http_give_the_same_footprint(backend):
    jaeger = BackendConfig(kind="jaeger", url=backend + "/jaeger/ui")
    tempo = BackendConfig(kind="tempo", url=backend + "/tempo")
    assert otel.reduce_footprint(fetch_trace(jaeger, TRACE_ID)) == otel.reduce_footprint(fetch_trace(tempo, TRACE_ID))
    assert fetch_trace(jaeger, OTHER_ID) is None and fetch_trace(tempo, OTHER_ID) is None      # "no such trace"


def test_a_wrong_base_path_is_an_error_not_a_trace_that_does_not_exist(backend):
    with pytest.raises(OtelBackendError, match="not 'trace not found'"):
        fetch_trace(BackendConfig(kind="jaeger", url=backend + "/wrong"), TRACE_ID)
    step = _step([TRACE_ID])
    clock = FakeClock()
    status = read_footprints(_run(step), BackendConfig(kind="jaeger", url=backend + "/wrong"), clock=clock, sleep=clock.sleep)
    assert status.startswith("unavailable:") and step.backend_footprint is None          # not "not_found" for every step


def test_the_token_is_sent_but_never_appears_in_an_error_or_the_saved_run(backend):
    _Backend.require_token = SECRET
    try:
        env = {"MY_OTEL_TOKEN": SECRET}
        cfg = backend_from_config({"kind": "jaeger", "url": backend + "/jaeger/ui", "auth": "bearer",
                                   "secret_env": "MY_OTEL_TOKEN", "tenant": "acme"}, env)
        _Backend.log.clear()
        assert fetch_trace(cfg, TRACE_ID)
        assert _Backend.log[-1][1] == f"Bearer {SECRET}" and _Backend.log[-1][2] == "acme"
        wrong = backend_from_config({"kind": "jaeger", "url": backend + "/jaeger/ui", "auth": "bearer",
                                     "secret_env": "MY_OTEL_TOKEN"}, {"MY_OTEL_TOKEN": "wrong-" + SECRET})
        with pytest.raises(OtelBackendError) as err:
            fetch_trace(wrong, TRACE_ID)
        assert "refused the credentials" in str(err.value)
        assert SECRET not in str(err.value) and "wrong-" not in str(err.value)       # not even echoed from the response
        step = _step([TRACE_ID])
        run = _run(step)
        run.config["otel_backend"] = {"kind": "jaeger", "url": backend + "/jaeger/ui", "auth": "bearer", "secret_env": "MY_OTEL_TOKEN"}
        clock = FakeClock()
        run.otel_status = read_footprints(run, cfg, clock=clock, sleep=clock.sleep)
        from flowscout.report import render_html
        dumped = json.dumps(run.to_json()) + render_html(run) + repr(cfg)
        assert SECRET not in dumped and "MY_OTEL_TOKEN" in dumped        # the NAME is config, the value never is
    finally:
        _Backend.require_token = None


def test_a_busy_backend_is_retried_then_reported_and_html_is_not_a_trace(backend):
    sleeps = []
    with pytest.raises(OtelBackendError, match="HTTP 503"):
        fetch_trace(BackendConfig(kind="jaeger", url=backend + "/down"), TRACE_ID, sleep=sleeps.append)
    assert len(sleeps) == 2                                                      # two retries, then the error
    with pytest.raises(OtelBackendError, match="not JSON"):
        fetch_trace(BackendConfig(kind="jaeger", url=backend + "/notjson"), TRACE_ID)


def test_an_unreachable_backend_names_the_host_not_the_url_path():
    with pytest.raises(OtelBackendError, match=r"127\.0\.0\.1:1 is unreachable"):
        fetch_trace(BackendConfig(kind="jaeger", url="http://127.0.0.1:1/some/secret/path", timeout_s=2), TRACE_ID)


# -------------------------------------------------------------- configuration

@pytest.mark.parametrize("block,fragment", [
    ({"kind": "zipkin", "url": "http://x"}, "kind"),
    ({"kind": "jaeger"}, "url"),
    ({"kind": "jaeger", "url": "ftp://x"}, "http(s)"),
    ({"kind": "jaeger", "url": "http://user:pw@x"}, "credentials"),
    ({"kind": "jaeger", "url": "http://x/?token=abc"}, "query string"),
    ({"kind": "jaeger", "url": "http://x", "auth": "bearer"}, "secret_env"),
    ({"kind": "jaeger", "url": "http://x", "auth": "bearer", "secret_env": "NOPE"}, "NOPE is not set"),
    ({"kind": "jaeger", "url": "http://x", "auth": "basic", "secret_env": "T"}, 'user:password'),
    ({"kind": "jaeger", "url": "http://x", "auth": "magic"}, "auth"),
    ({"kind": "jaeger", "url": "http://x", "max_wait_s": True}, "max_wait_s"),
    ({"kind": "jaeger", "url": "http://x", "poll_s": 0}, "poll_s"),
])
def test_configuration_mistakes_are_named_and_never_echo_a_secret(block, fragment):
    with pytest.raises(OtelBackendError) as err:
        backend_from_config(block, {"T": "no-colon-here"})
    assert fragment in str(err.value)
    assert "no-colon-here" not in str(err.value) and "pw" not in str(err.value).replace("password", "")


def test_a_valid_basic_block_builds_and_the_secret_is_not_in_repr():
    cfg = backend_from_config({"kind": "tempo", "url": "https://t.example/", "auth": "basic", "secret_env": "T"},
                              {"T": "me:hunter2"})
    assert cfg.url == "https://t.example" and "hunter2" not in repr(cfg)
    assert otel._headers(cfg)["Authorization"].startswith("Basic ")


# ---------------------------------------------------------- crawler and CLI wiring

def test_the_pass_never_raises_and_does_nothing_without_a_backend_block():
    from flowscout.crawler import run_footprint_pass
    run = _run(_step([TRACE_ID]))
    run_footprint_pass(run, {})
    assert run.otel_status == "not run" and run.flows[0].transitions[0].backend_footprint is None
    run_footprint_pass(run, {"otel_backend": {"kind": "nope", "url": "x"}})
    assert run.otel_status.startswith("unavailable:") and "kind" in run.otel_status
    run_footprint_pass(run, {"otel_backend": "not-an-object"})
    assert run.otel_status.startswith("unavailable:")


def test_footprint_and_status_round_trip_through_flows_json_and_the_report_says_what_it_read(backend):
    from flowscout.report import render_html
    step = _step([TRACE_ID])
    run = _run(step)
    clock = FakeClock()
    run.otel_status = read_footprints(run, BackendConfig(kind="jaeger", url=backend + "/jaeger/ui", quiet_s=0.0, poll_s=0.1),
                                      clock=clock, sleep=clock.sleep)
    back = RunResult.from_json(json.loads(json.dumps(run.to_json())))
    assert back.otel_status == run.otel_status
    fp = back.flows[0].transitions[0].backend_footprint
    assert fp["status"] == "complete" and fp["db_systems"] == ["postgresql", "redis"]
    html = render_html(back)
    assert "checkout" in html and "kafka" in html and "postgresql" in html
    old = json.loads(json.dumps(RunResult(project="p", start_url="u", config={}).to_json()))
    assert "otel_status" not in old                                           # a run that never used it serializes as before


def test_the_footprint_command_finishes_a_saved_run_and_leaves_complete_steps_alone(backend, tmp_path):
    from flowscout import cli
    step = _step([TRACE_ID])
    run = _run(step)
    run.config["otel_backend"] = {"kind": "jaeger", "url": backend + "/jaeger/ui", "quiet_s": 0, "poll_s": 0.1, "max_wait_s": 5}
    (tmp_path / "flows.json").write_text(json.dumps(run.to_json()), encoding="utf-8")

    class Args:
        pass
    args = Args()
    args.run, args.out, args.url, args.wait, args.rerun = str(tmp_path), None, None, None, None
    cli.cmd_footprint(args)
    saved = json.loads((tmp_path / "flows.json").read_text(encoding="utf-8"))
    assert saved["otel_status"].startswith("ok:")
    fp = saved["flows"][0]["transitions"][0]["backend_footprint"]
    assert fp["status"] == "complete" and (tmp_path / "report.html").exists()
    _Backend.log.clear()
    cli.cmd_footprint(args)                                                   # second run: nothing left to read
    assert not [p for p, *_ in _Backend.log if "/api/v3/traces/" in p]
    assert json.loads((tmp_path / "flows.json").read_text(encoding="utf-8"))["otel_status"].startswith("ok: all 1")


# ------------------------------------------------ rules added after code review

def test_an_app_trace_the_backend_never_holds_does_not_keep_the_pass_open_for_the_whole_ceiling():
    clock = FakeClock()
    step = _step([TRACE_ID, OTHER_ID])                     # ours is there; the app's own id never arrives
    read_footprints(_run(step), _cfg(), fetch=lambda t: parse_spans(JAEGER_BODY) if t == TRACE_ID else None,
                    clock=clock, sleep=clock.sleep)
    assert step.backend_footprint["status"] == "partial" and step.backend_footprint["traces_found"] == 1
    assert clock.now <= 2 * 10.0 + 2 * 3.0                 # settled, one quiet period, one poll -- not the 60 s ceiling


def test_a_trace_id_the_backend_rejects_is_that_traces_problem_not_the_passs(backend):
    cfg = BackendConfig(kind="jaeger", url=backend + "/jaeger/ui", quiet_s=0.0, poll_s=0.1)
    assert fetch_trace(cfg, REJECTED_ID) is None           # HTTP 400 for one id: no such trace
    step = _step([TRACE_ID, REJECTED_ID])
    clock = FakeClock()
    status = read_footprints(_run(step), cfg, clock=clock, sleep=clock.sleep)
    assert not status.startswith("unavailable") and step.backend_footprint["traces_found"] == 1
    assert step.backend_footprint["span_count"] == 62


def test_two_partial_readings_keep_the_one_that_found_more():
    older = {"status": "partial", "services": ["a", "b"], "span_count": 40, "traces_found": 2, "traces_total": 3}
    step = _step([TRACE_ID, OTHER_ID, "e" * 32], footprint=dict(older))
    clock = FakeClock()
    read_footprints(_run(step), _cfg(max_wait_s=15),
                    fetch=lambda t: parse_spans(JAEGER_BODY) if t == TRACE_ID else None, clock=clock, sleep=clock.sleep)
    assert step.backend_footprint == older                 # 1 of 3 is partial too, but worse than 2 of 3
    better = _step([TRACE_ID, OTHER_ID], footprint={"status": "partial", "services": [], "span_count": 1,
                                                    "traces_found": 0, "traces_total": 2})
    clock2 = FakeClock()
    read_footprints(_run(better), _cfg(max_wait_s=15),
                    fetch=lambda t: parse_spans(JAEGER_BODY) if t == TRACE_ID else None, clock=clock2, sleep=clock2.sleep)
    assert better.backend_footprint["traces_found"] == 1   # a better partial does replace it


def test_a_ceiling_shorter_than_the_quiet_period_is_refused_because_nothing_could_complete():
    with pytest.raises(OtelBackendError, match="shorter than"):
        backend_from_config({"kind": "jaeger", "url": "http://x", "max_wait_s": 5})
    backend_from_config({"kind": "jaeger", "url": "http://x", "max_wait_s": 5, "quiet_s": 2})      # fine


def test_a_mistyped_url_on_a_rerun_keeps_the_good_status_the_stored_url_and_exits_nonzero(backend, tmp_path):
    from flowscout import cli
    step = _step([TRACE_ID])
    run = _run(step)
    good_url = backend + "/jaeger/ui"
    run.config["otel_backend"] = {"kind": "jaeger", "url": good_url, "quiet_s": 0, "poll_s": 0.1, "max_wait_s": 5}
    run.otel_status = "ok: 1 complete, 0 partial, 0 not found (of 1 steps read)"
    step.backend_footprint = {"status": "partial", "services": ["kept"], "span_count": 1, "traces_found": 0, "traces_total": 1}
    (tmp_path / "flows.json").write_text(json.dumps(run.to_json()), encoding="utf-8")

    class Args:
        run, out, url, wait, rerun = str(tmp_path), None, "http://127.0.0.1:1", None, None
    with pytest.raises(SystemExit) as exit_info:
        cli.cmd_footprint(Args)
    assert exit_info.value.code == 1
    saved = json.loads((tmp_path / "flows.json").read_text(encoding="utf-8"))
    assert saved["otel_status"].startswith("ok: 1 complete")                       # the good status survived
    assert saved["config"]["otel_backend"]["url"] == good_url                      # the typo was not persisted
    assert saved["flows"][0]["transitions"][0]["backend_footprint"]["services"] == ["kept"]


# ---------------------------------------- a reading is not undone by a worse answer; nothing-found stops early

def test_a_trace_read_once_is_not_dropped_when_the_backend_later_says_not_found():
    clock = FakeClock()
    spans = parse_spans(JAEGER_BODY)
    calls = [0]

    def fetch(trace_id):
        calls[0] += 1
        return spans if calls[0] == 1 else None             # a flapping querier: found once, then "no such trace"

    step = _step([TRACE_ID])
    status = read_footprints(_run(step), _cfg(), fetch=fetch, clock=clock, sleep=clock.sleep)
    assert step.backend_footprint["status"] == "complete" and step.backend_footprint["span_count"] == 62
    assert status.startswith("ok:")


def test_a_smaller_answer_does_not_replace_a_larger_one_and_does_not_restart_the_quiet_period():
    clock = FakeClock()
    spans = parse_spans(JAEGER_BODY)
    answers = [spans, spans[:5], spans[:5], spans]

    def fetch(trace_id):
        return answers.pop(0) if len(answers) > 1 else answers[0]

    step = _step([TRACE_ID])
    read_footprints(_run(step), _cfg(), fetch=fetch, clock=clock, sleep=clock.sleep)
    assert step.backend_footprint["span_count"] == 62 and step.backend_footprint["status"] == "complete"
    steady = FakeClock()
    read_footprints(_run(_step([TRACE_ID])), _cfg(), fetch=lambda t: spans, clock=steady, sleep=steady.sleep)
    assert clock.now == steady.now                           # the dip cost no extra waiting


def test_a_trace_that_grows_still_restarts_the_quiet_period():
    clock = FakeClock()
    spans = parse_spans(JAEGER_BODY)
    calls = [0]

    def fetch(trace_id):
        calls[0] += 1
        return spans[:20] if calls[0] < 5 else spans

    step = _step([TRACE_ID])
    read_footprints(_run(step), _cfg(), fetch=fetch, clock=clock, sleep=clock.sleep)
    assert step.backend_footprint["span_count"] == 62
    assert clock.now >= 12.0 + 10.0 - 3.0                    # growth at the 5th poll, then a full quiet period


def test_when_no_trace_is_ever_found_the_pass_stops_at_half_the_ceiling_not_the_whole_of_it():
    clock = FakeClock()
    step = _step([TRACE_ID, OTHER_ID])
    status = read_footprints(_run(step), _cfg(), fetch=lambda t: None, clock=clock, sleep=clock.sleep)
    assert step.backend_footprint["status"] == "not_found"
    assert status.startswith("incomplete:")
    assert 30.0 <= clock.now <= 34.0                         # half of max_wait_s (60), not all of it


def test_an_unreachable_backend_is_not_cut_short_as_if_nothing_were_there():
    clock = FakeClock()

    def fetch(trace_id):
        raise OtelBackendError("the backend is unreachable")
    step = _step([TRACE_ID])
    status = read_footprints(_run(step), _cfg(), fetch=fetch, clock=clock, sleep=clock.sleep)
    assert status.startswith("unavailable:") and step.backend_footprint is None


def test_the_nothing_found_grace_never_exceeds_the_ceiling():
    clock = FakeClock()
    step = _step([TRACE_ID])
    read_footprints(_run(step), _cfg(max_wait_s=12), fetch=lambda t: None, clock=clock, sleep=clock.sleep)
    assert clock.now <= 12.0 + 3.0


def test_an_explicit_long_wait_for_a_slow_ingest_path_is_not_cut_short():
    """`flowscout footprint --wait 300`: the traces arrive after 100 s."""
    clock = FakeClock()
    spans = parse_spans(JAEGER_BODY)

    def fetch(trace_id):
        return spans if clock.now >= 100 else None
    clock.sleeps = -10_000                                   # this scenario legitimately polls a few hundred times
    step = _step([TRACE_ID])
    read_footprints(_run(step), _cfg(max_wait_s=300), fetch=fetch, clock=clock, sleep=clock.sleep)
    assert step.backend_footprint["status"] == "complete"


# ------------------------------------------- a shared step after flows.json is reloaded

def _reloaded_shared_run():
    """Two flows sharing one step, as flows.json holds them: separate, identical copies."""
    step = _step([TRACE_ID])
    run = _run(step)
    run.flows.append(Flow(id=2, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=[step]))
    return RunResult.from_json(json.loads(json.dumps(run.to_json())))


def test_a_step_shared_by_flows_is_read_once_after_a_reload_and_every_copy_gets_the_result():
    run = _reloaded_shared_run()
    assert run.flows[0].transitions[0] is not run.flows[1].transitions[0]
    asked = []
    clock = FakeClock()

    def fetch(trace_id):
        asked.append(trace_id)
        return parse_spans(JAEGER_BODY)

    status = read_footprints(run, _cfg(), fetch=fetch, clock=clock, sleep=clock.sleep)
    assert "(of 1 steps read)" in status
    assert len(set(asked)) == 1
    first, second = (f.transitions[0].backend_footprint for f in run.flows)
    assert first and first == second and first["status"] == "complete"


def test_an_already_read_copy_is_shared_with_the_others_without_asking_the_backend():
    run = _reloaded_shared_run()
    run.flows[0].transitions[0].backend_footprint = {"status": "complete", "span_count": 3, "db_instances": [], "client_services": [], "traces_found": 1, "traces_total": 1}
    status = read_footprints(run, _cfg(), fetch=lambda t: 1 / 0)
    assert status.startswith("ok: all 1 traced steps were already complete")
    assert run.flows[1].transitions[0].backend_footprint["span_count"] == 3


def test_two_executions_of_one_action_with_different_trace_ids_stay_two_steps():
    run = _run(_step([TRACE_ID]), _step([OTHER_ID]))
    clock = FakeClock()
    status = read_footprints(run, _cfg(), fetch=lambda t: parse_spans(JAEGER_BODY) if t == TRACE_ID else None,
                             clock=clock, sleep=clock.sleep)
    assert "(of 2 steps read)" in status


def test_footprint_command_without_a_configured_backend_says_so_even_with_overrides(tmp_path, capsys):
    from flowscout.cli import main
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "flows.json").write_text(json.dumps(_run(_step([TRACE_ID])).to_json()), encoding="utf-8")
    for extra in (["--wait", "5"], ["--url", "http://127.0.0.1:1"], []):
        with pytest.raises(SystemExit) as exc:
            main(["footprint", "--run", str(run_dir), *extra])
        assert exc.value.code == 2 and 'no "otel_backend"' in capsys.readouterr().err


def test_copies_of_a_shared_step_do_not_share_their_nested_footprint_data():
    run = _reloaded_shared_run()
    clock = FakeClock()
    read_footprints(run, _cfg(), fetch=lambda t: parse_spans(JAEGER_BODY), clock=clock, sleep=clock.sleep)
    first, second = (f.transitions[0].backend_footprint for f in run.flows)
    first["services"].append("changed-in-one-copy")
    assert "changed-in-one-copy" not in second["services"]


# ----------------------------- "complete" is about the trace, not about the request having ended

def _step_with_calls(calls, ids=(TRACE_ID,)):
    t = _step(ids)
    t.api_calls = calls
    return t


def test_unfinished_calls_are_the_pending_and_failed_ones_only():
    t = _step_with_calls([{"method": "POST", "path": "/api/checkout", "status": None, "count": 1, "pending": True},
                          {"method": "GET", "path": "/api/cart", "status": 200, "count": 1},
                          {"method": "GET", "path": "/api/x", "status": None, "count": 1, "failed": True}])
    assert otel.unfinished_calls(t) == ["GET /api/x", "POST /api/checkout"]
    assert otel.unfinished_calls(_step_with_calls([])) == [] and otel.unfinished_calls(_step_with_calls(None)) == []


def test_a_complete_footprint_of_a_pending_request_carries_the_flag():
    step = _step_with_calls([{"method": "POST", "path": "/api/checkout", "status": None, "count": 1, "pending": True}])
    clock = FakeClock()
    read_footprints(_run(step), _cfg(), fetch=lambda t: parse_spans(JAEGER_BODY), clock=clock, sleep=clock.sleep)
    assert step.backend_footprint["status"] == "complete"
    assert step.backend_footprint["unfinished_calls"] == ["POST /api/checkout"]


def test_a_finished_or_unrecorded_step_has_no_flag():
    for calls in ([{"method": "GET", "path": "/a", "status": 200, "count": 1}], None):
        step = _step_with_calls(calls)
        clock = FakeClock()
        read_footprints(_run(step), _cfg(), fetch=lambda t: parse_spans(JAEGER_BODY), clock=clock, sleep=clock.sleep)
        assert "unfinished_calls" not in step.backend_footprint


def test_the_report_marks_the_unfinished_request_even_for_a_footprint_read_before_the_flag_existed():
    from flowscout.report import render_html
    step = _step_with_calls([{"method": "POST", "path": "/api/checkout", "status": None, "count": 1, "pending": True}])
    step.backend_footprint = {"status": "complete", "services": ["frontend"], "db_systems": [], "messaging": [],
                              "span_count": 4, "error_spans": 0, "traces_found": 1, "traces_total": 1}
    run = _run(step)
    run.otel_status = "ok: 1 complete"
    html = render_html(run)
    assert "had not finished: POST /api/checkout" in html and "not that the request ended" in html


def test_a_complete_footprint_from_before_database_addresses_is_read_again_and_a_vanished_trace_keeps_the_old_one():
    old = {"status": "complete", "services": ["cart"], "db_systems": ["redis"], "span_count": 9, "traces_found": 1, "traces_total": 1}
    step = _step([TRACE_ID], footprint=dict(old))
    clock = FakeClock()
    read_footprints(_run(step), _cfg(), fetch=lambda t: parse_spans(JAEGER_BODY), clock=clock, sleep=clock.sleep)
    assert "db_instances" in step.backend_footprint and step.backend_footprint["span_count"] != 9
    gone = _step([TRACE_ID], footprint=dict(old))
    clock = FakeClock()
    read_footprints(_run(gone), _cfg(max_wait_s=15), fetch=lambda t: None, clock=clock, sleep=clock.sleep)
    assert gone.backend_footprint == old                                    # the trace is gone: the old reading stays
