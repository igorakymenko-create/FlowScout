"""`_run_path(..., step_log=[])`, the replay mode of `flowscout rerun`: every step of a path is
observed (API calls, trace ids), not the final one only. With no step_log nothing differs from a
plain crawl. Needs a Playwright Chromium; skipped when it can't be launched."""
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

HOME = """<!doctype html><title>Home</title><h1>Home</h1><a href="/about">About</a>
<button data-test="hello">Hello</button><script>
document.querySelector('[data-test=hello]').onclick = async () => { await fetch('/api/hello', {method: 'POST', body: '{}'}); };
</script>"""
ABOUT = """<!doctype html><title>About</title><h1>About</h1><button data-test="ping">Ping</button><script>
fetch('/api/about-load');
document.querySelector('[data-test=ping]').onclick = async () => { await fetch('/api/ping', {method: 'POST', body: '{}'}); };
</script>"""


class _H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, body, ctype="text/html"):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        if self.path.startswith("/api/"):
            return self._send("{}", "application/json")
        self._send(ABOUT if self.path == "/about" else HOME)

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self._send("{}", "application/json")


@pytest.fixture(scope="module")
def app_url():
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright
    try:
        with sync_playwright() as pw:
            pw.chromium.launch().close()
    except Exception:
        pytest.skip("Playwright Chromium is not available")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def _config(app_url, propagate=True):
    return {"project": "it", "start_url": app_url + "/", "allow_mutating": True,
            "limits": {"max_depth": 3, "max_breadth_per_state": 6, "max_states": 10, "max_flows": 10},
            "allowed_domains": ["127.0.0.1"], "semantic_dedup": {"enabled": False},
            "record_api_calls": True, "otel_propagation": propagate}


@pytest.fixture(scope="module")
def crawled(app_url):
    from flowscout.crawler import crawl
    run = crawl(_config(app_url))
    two = [f for f in run.flows if len(f.transitions) == 2 and "about" in f.transitions[0].action_label.lower()
           and "ping" in f.transitions[1].action_label.lower()]
    assert two, [[t.action_label for t in f.transitions] for f in run.flows]
    return run, two[0]


def _replay(app_url, run, flow, step_log, propagate=True):
    from playwright.sync_api import sync_playwright
    from flowscout.crawler import _run_path
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            return _run_path(browser, _config(app_url, propagate), flow.transitions, run, {}, step_log=step_log)
        finally:
            browser.close()


def _calls(calls):
    """The calls without the trace ids: those are new random ids in every replay."""
    return [{k: v for k, v in c.items() if k != "trace_ids"} for c in calls]


def test_every_step_is_observed_with_its_own_calls_and_trace(app_url, crawled):
    run, flow = crawled
    log = []
    result = _replay(app_url, run, flow, log)
    assert result is not None and [o.label for o in log] == [t.action_label for t in flow.transitions]
    first, second = log
    assert _calls(first.api_calls) == [{"method": "GET", "path": "/api/about-load", "status": 200, "count": 1}]
    assert _calls(second.api_calls) == [{"method": "POST", "path": "/api/ping", "status": 200, "count": 1}]
    assert [len(c["trace_ids"]) for c in first.api_calls + second.api_calls] == [1, 1]      # the call names its trace
    assert set(first.api_calls[0]["trace_ids"]) <= set(first.trace_ids)
    assert first.trace_ids and second.trace_ids and set(first.trace_ids).isdisjoint(second.trace_ids), \
        "one trace per step, not one for the whole path"
    assert all(o.error == "" for o in log)


def test_the_last_log_entry_is_what_the_plain_replay_reports_for_the_final_step(app_url, crawled):
    run, flow = crawled
    log = []
    with_log = _replay(app_url, run, flow, log)
    plain = _replay(app_url, run, flow, None)
    assert _calls(log[-1].api_calls) == _calls(with_log.api_calls) == _calls(plain.api_calls)
    assert with_log.fp == plain.fp and with_log.url_pattern == plain.url_pattern
    assert len(with_log.candidates) == len(plain.candidates)


def test_without_a_step_log_only_the_final_step_is_observed_as_before(app_url, crawled):
    """Neutrality, from the inside: the first step of a plain replay gets no recorder and no trace tag."""
    import flowscout.crawler as crawler
    run, flow = crawled
    seen = []
    real = crawler.perform_action

    def spy(page, el_meta, credentials, **kw):
        seen.append((kw.get("api_recorder") is not None, kw.get("trace_injector") is not None))
        return real(page, el_meta, credentials, **kw)
    crawler.perform_action = spy
    try:
        _replay(app_url, run, flow, None)
        plain = list(seen)
        seen.clear()
        _replay(app_url, run, flow, [])
        logged = list(seen)
    finally:
        crawler.perform_action = real
    assert plain == [(False, False), (True, True)]
    assert logged == [(True, True), (True, True)]


def test_a_step_that_raises_is_logged_and_the_replay_stops_there(app_url, crawled):
    import json
    from flowscout.models import Transition
    run, flow = crawled
    broken = Transition(**{**flow.transitions[1].__dict__})
    meta = json.loads(broken.replay_meta)
    meta["dataTest"], meta["testId"], meta["id"], meta["text"], meta["ariaLabel"] = "nope", "nope", "nope", "Nope", "Nope"
    broken.replay_meta = json.dumps(meta)
    flow_like = type("F", (), {"transitions": [flow.transitions[0], broken]})()
    log = []
    from playwright.sync_api import sync_playwright
    from flowscout.crawler import _run_path
    cfg = _config(app_url)
    cfg["limits"]["action_timeout_ms"] = 1500
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            result = _run_path(browser, cfg, flow_like.transitions, run, {}, step_log=log)
        finally:
            browser.close()
    assert result is None
    assert len(log) == 2 and log[0].error == "" and log[0].api_calls and log[1].error and log[1].api_calls is None


def test_a_step_log_records_the_calls_even_when_the_config_does_not(app_url, crawled):
    """A rerun needs every step's calls whatever the crawl config said: record_api_calls off and
    propagation off, the log still carries the calls; the trace ids are None (propagation is off)."""
    from playwright.sync_api import sync_playwright
    from flowscout.crawler import _run_path
    run, flow = crawled
    cfg = _config(app_url, propagate=False)
    cfg["record_api_calls"] = False
    log = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            assert _run_path(browser, cfg, flow.transitions, run, {}, step_log=log) is not None
        finally:
            browser.close()
    assert [o.api_calls for o in log] == [[{"method": "GET", "path": "/api/about-load", "status": 200, "count": 1}],
                                          [{"method": "POST", "path": "/api/ping", "status": 200, "count": 1}]]
    assert all(o.trace_ids is None for o in log)


def test_each_step_logs_the_state_it_left_and_it_is_the_state_the_crawl_recorded(app_url, crawled):
    """The fingerprint after step i is the crawl's own `to_fp` for that step: a rerun of an unchanged app
    reproduces the reference states exactly, so a difference later means something."""
    run, flow = crawled
    log = []
    _replay(app_url, run, flow, log)
    assert [o.state_fp for o in log] == [t.to_fp for t in flow.transitions]
    assert all(o.url_pattern and o.state_note == "" for o in log)
    assert [o.validation_errors for o in log] == [t.validation_errors for t in flow.transitions]


def test_the_state_is_read_after_every_step_only_when_a_step_log_is_asked_for(app_url, crawled):
    import flowscout.crawler as crawler
    run, flow = crawled
    calls = []
    real = crawler._discover_state

    def counting(*a, **kw):
        calls.append(1)
        return real(*a, **kw)
    crawler._discover_state = counting
    try:
        _replay(app_url, run, flow, None)
        plain = len(calls)
        calls.clear()
        _replay(app_url, run, flow, [])
        logged = len(calls)
    finally:
        crawler._discover_state = real
    assert plain == 1 and logged == len(flow.transitions) + 1


def test_a_discovery_that_fails_is_noted_on_the_step_and_does_not_stop_the_replay(app_url, crawled):
    import flowscout.crawler as crawler
    run, flow = crawled
    real = crawler._discover_state
    state = {"n": 0}

    def flaky(*a, **kw):
        state["n"] += 1
        if state["n"] == 1:
            raise RuntimeError("discovery broke")
        return real(*a, **kw)
    crawler._discover_state = flaky
    try:
        log = []
        assert _replay(app_url, run, flow, log) is not None
    finally:
        crawler._discover_state = real
    assert "discovery broke" in log[0].state_note and log[0].state_fp == ""
    assert log[1].state_note == "" and log[1].state_fp
