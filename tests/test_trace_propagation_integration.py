"""Stage 2 wiring against real servers that log the headers they receive.
Needs a Playwright Chromium; skipped when it can't be launched.

Three origins: the APP under test, an IDP it redirects documents to (an
SSO hop, an approved excursion), and an EXT API an XHR gets redirected to."""
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

LOG = []     # (server, method, path, traceparent, baggage)
APP_PAGE = """<!doctype html><title>Shop</title><body><h1>Shop</h1>
<a href="/login">Sign in</a> <a href="/about">About</a>
<button data-test="add-item">Add item</button><button data-test="redirected">Redirected call</button>
<button data-test="waterfall">Waterfall</button>
<button data-test="telemetry">Telemetry</button><button data-test="ownctx">Own context</button>
<script>
document.querySelector('[data-test=add-item]').onclick = async () => { await fetch('/api/items', {method: 'POST', body: '{}'}); };
document.querySelector('[data-test=waterfall]').onclick = async () => { await fetch('/api/first'); await fetch('/api/second'); };
document.querySelector('[data-test=telemetry]').onclick = async () => {
  await fetch('/otlp-http/v1/traces', {method: 'POST', body: '{}'}); await fetch('/api/real'); };
document.querySelector('[data-test=ownctx]').onclick = async () => {
  await fetch('/api/own', {headers: {traceparent: '00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-bbbbbbbbbbbbbbbb-01'}}); };
document.querySelector('[data-test=redirected]').onclick = async () => { try { await fetch('/api/redir'); } catch (e) {} };
</script></body>"""
ABOUT_PAGE = """<!doctype html><title>About</title><h1>About</h1>
<button data-test="ping">Ping</button>
<script>document.querySelector('[data-test=ping]').onclick = async () => { await fetch('/api/ping', {method: 'POST', body: '{}'}); };</script>"""
PORTS = {}


def _make_handler(name):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _log(self):
            LOG.append((name, self.command, self.path.split("?")[0], self.headers.get("traceparent"),
                        self.headers.get("baggage")))

        def _send(self, body="", ctype="text/html", code=200, extra=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "*")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body.encode())

        def do_GET(self):
            self._log()
            path = self.path.split("?")[0]
            if name == "app" and path == "/":
                self._send(APP_PAGE)
            elif name == "app" and path == "/api/first":        # slow, so the second request of the
                time.sleep(0.5)                                 # waterfall starts AFTER the settle window
                self._send("{}", "application/json")
            elif name == "app" and path == "/about":            # a second level, so a step has a replayed prefix
                self._send(ABOUT_PAGE)
            elif name == "app" and path == "/login":            # an SSO hop: document -> IDP
                self._send(code=302, extra={"Location": f"http://127.0.0.1:{PORTS['idp']}/authorize"})
            elif name == "app" and path == "/api/redir":        # an XHR redirected outside the app
                self._send(code=302, extra={"Location": f"http://127.0.0.1:{PORTS['ext']}/data"})
            elif path.startswith("/api/") or path == "/data":
                self._send("{}", "application/json")
            else:
                self._send(f"<!doctype html><title>{name}</title><h1>{name} {path}</h1>")

        def do_POST(self):
            self._log()
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self._send("{}", "application/json")

        def do_OPTIONS(self):
            self._log()
            self._send(code=204)
    return Handler


@pytest.fixture(scope="module")
def servers():
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright
    try:
        with sync_playwright() as pw:
            pw.chromium.launch().close()
    except Exception:
        pytest.skip("Playwright Chromium is not available")
    started = []
    for name in ("app", "idp", "ext"):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(name))
        PORTS[name] = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        started.append(srv)
    yield PORTS
    for srv in started:
        srv.shutdown()


def _config(ports, propagate, record=True):
    app = f"127.0.0.1:{ports['app']}"
    return {"project": "secret-project-name", "start_url": f"http://{app}/", "allow_mutating": True,
            "limits": {"max_depth": 2, "max_breadth_per_state": 8, "max_states": 12, "max_flows": 16},
            "allowed_domains": [app], "excursion_domains": [f"127.0.0.1:{ports['idp']}"],
            "seed_urls": [f"http://{app}/about"], "semantic_dedup": {"enabled": False},
            "record_api_calls": record, "otel_propagation": propagate}


def _shape(run):
    return [(f.status.value, [(t.action_norm_signature, t.outcome) for t in f.transitions]) for f in run.flows]


@pytest.fixture(scope="module")
def runs(servers):
    from flowscout.crawler import crawl
    LOG.clear()
    on = crawl(_config(servers, True))
    on_log = list(LOG)
    LOG.clear()
    off = crawl(_config(servers, False))
    off_log = list(LOG)
    LOG.clear()
    crawl(_config(servers, True, record=False))
    return on, on_log, off, off_log, list(LOG)


def _transitions(run):
    return [t for f in run.flows for t in f.transitions]


def test_propagation_never_changes_what_gets_explored(runs):
    on, _, off, _, _ = runs
    assert _shape(on) == _shape(off) and len(on.states) == len(off.states) and len(on.flows) >= 4


def test_off_means_no_header_anywhere_and_no_trace_fields(runs):
    _, _, off, off_log, _ = runs
    # (the page's own /api/own call carries ITS context by design; FlowScout adds nothing)
    assert all(tp is None and bg is None for _, _, p, tp, bg in off_log if p != "/api/own") and off_log
    assert all(t.trace_ids is None and t.trace_note == "" for t in _transitions(off)) and off.run_id == ""


def test_every_transition_gets_a_distinct_trace_and_the_servers_only_saw_those(runs):
    on, on_log, *_ = runs
    ts = _transitions(on)
    ids = [tid for t in ts for tid in (t.trace_ids or [])]
    assert all(t.trace_ids is not None for t in ts)
    assert all(re.fullmatch(r"[0-9a-f]{32}", i) for i in ids)
    by_object = {id(t): t for t in ts}.values()
    assert len({tuple(t.trace_ids) for t in by_object if t.trace_ids}) == len([t for t in by_object if t.trace_ids])
    seen = {tp.split("-")[1] for srv, _, _, tp, _ in on_log if srv == "app" and tp}
    assert seen and seen <= set(ids)          # nothing was tagged outside a recorded step's window


def test_a_replayed_prefix_step_is_never_tagged_only_the_final_step_is(runs):
    on, on_log, *_ = runs
    # "Ping" lives one level below /about: reaching it replays the /about step as a prefix.
    ping = [t for t in _transitions(on) if "ping" in t.action_label.lower()]
    assert ping and all(t.trace_ids for t in ping)
    abouts = [e for e in on_log if e[0] == "app" and e[2] == "/about"]
    tagged = [e for e in abouts if e[3]]
    assert len(abouts) > len(tagged) >= 1     # /about was requested many times, tagged only when it was final


def test_the_add_item_xhr_and_a_seed_navigation_are_traced(runs):
    on, on_log, *_ = runs
    assert any(srv == "app" and m == "POST" and p == "/api/items" and tp for srv, m, p, tp, _ in on_log)
    seeds = [t for t in _transitions(on) if t.from_fp == ""]
    assert seeds and all(t.trace_ids for t in seeds)                       # direct-nav steps are tagged too
    assert any(srv == "app" and p == "/about" and tp for srv, _, p, tp, _ in on_log)


def test_a_document_redirect_to_an_sso_provider_carries_nothing_to_it(runs):
    on, on_log, *_ = runs
    idp = [e for e in on_log if e[0] == "idp"]
    assert idp, "the crawl never reached the IDP -- the test would prove nothing"
    assert all(tp is None and bg is None for _, _, _, tp, bg in idp)
    assert any(srv == "app" and p == "/login" and tp for srv, _, p, tp, _ in on_log)   # the hop itself was tagged


def test_an_xhr_redirect_outside_the_app_leaks_and_is_detected_and_reported(runs):
    on, on_log, *_ = runs
    leaked = [e for e in on_log if e[0] == "ext" and e[2] == "/data" and e[3]]
    assert leaked, "expected the XHR redirect to carry the headers (it can't be stopped)"
    warnings = [c for c in on.checkpoints if c.kind == "warning" and "redirect" in c.message]
    assert warnings and f"127.0.0.1:{PORTS['ext']}" in warnings[0].message


def test_headers_are_opaque_and_run_id_is_consistent(runs):
    on, on_log, *_ = runs
    baggage = {bg for _, _, _, tp, bg in on_log if bg}
    assert baggage and all(re.fullmatch(r"flowscout\.run_id=[0-9a-f]{16},flowscout\.step=[0-9a-f]{12}", b) for b in baggage)
    assert {b.split(",")[0] for b in baggage} == {f"flowscout.run_id={on.run_id}"}
    assert "secret-project-name" not in "".join(b for b in baggage)


def test_serialization_round_trip_and_report(runs):
    from flowscout.models import RunResult
    from flowscout.report import render_html
    on, *_ = runs
    back = RunResult.from_json(json.loads(json.dumps(on.to_json())))
    assert back.run_id == on.run_id
    assert [t.trace_ids for t in _transitions(back)] == [t.trace_ids for t in _transitions(on)]
    html = render_html(back)
    assert "Trace propagation is on" in html and "→ trace" in html
    assert "checkpoint-warning" in html


def test_with_recording_off_a_request_waterfall_is_still_fully_tagged(runs):
    """otel_propagation on, record_api_calls off: the second request of a
    waterfall (fired the moment the first answers) must not go out untagged
    just because nothing was waiting for it."""
    *_, norecord_log = runs
    for path in ("/api/first", "/api/second"):
        assert any(srv == "app" and p == path and tp for srv, _, p, tp, _ in norecord_log), path


def test_the_apps_own_telemetry_export_is_neither_tagged_nor_listed_as_an_api_call(runs):
    on, on_log, *_ = runs
    exports = [e for e in on_log if e[0] == "app" and e[1] == "POST" and e[2] == "/otlp-http/v1/traces"]
    assert exports, "the export request never reached the server -- the test would prove nothing"
    assert all(tp is None and bg is None for _, _, _, tp, bg in exports)      # nothing was added to it
    assert any(e[0] == "app" and e[2] == "/api/real" and e[3] for e in on_log)  # the real call beside it was
    step = [t for t in _transitions(on) if "telemetry" in t.action_label.lower() and t.api_calls is not None]
    assert step and all([c["path"] for c in t.api_calls] == ["/api/real"] for t in step)


def test_the_step_says_which_trace_id_is_ours(runs):
    on, *_ = runs
    add = [t for t in _transitions(on) if "add item" in t.action_label.lower()][0]
    assert add.injected_trace_id and add.injected_trace_id in add.trace_ids
    own = [t for t in _transitions(on) if "own context" in t.action_label.lower()][0]
    assert own.trace_ids == ["a" * 32] and own.injected_trace_id == ""      # the app's id was kept, none of ours sent
    assert own.trace_note == "app-sampled"
    off = [t for t in _transitions(runs[2])]
    assert all(t.injected_trace_id == "" for t in off)


def test_the_report_puts_flowscouts_own_id_first_and_observations_carry_it(runs):
    from flowscout.crawler import PathResult, _record_observations
    from flowscout.models import Transition
    from flowscout.report import _trace_step_note
    class T:                                     # the two fields the note reads
        trace_ids = ["1" * 32, "2" * 32, "3" * 32]
        trace_note = "app-sampled, injected"
        injected_trace_id = "3" * 32
    note = _trace_step_note(T)
    assert note.index("33333333…") < note.index("11111111…")
    assert note.index("3" * 32) < note.index("1" * 32)          # the tooltip lists it first too
    # the single place that copies observations carries the new field too
    fields = PathResult._fields
    assert "injected_trace_id" in fields
    holder = type("H", (), {})()
    res = type("R", (), dict(api_calls=None, api_calls_truncated=False, trace_ids=["x"], trace_note="n",
                             injected_trace_id="x", blocked_requests=None, located=None, focused_first=False,
                             click_ms=None, place=None, storage_changed=None, download=None, selection=None,
                             sent_data=False))()
    _record_observations(holder, res)
    assert holder.injected_trace_id == "x"


def test_a_call_names_the_trace_the_server_saw_for_that_very_path(runs):
    """The id on an api_calls entry is the traceparent the server received on THAT request: per call, not per step."""
    on, on_log, *_ = runs
    seen = {}
    for srv, _, path, tp, _ in on_log:
        if srv == "app" and tp:
            seen.setdefault(path, set()).add(tp.split("-")[1])
    named = [(c["path"], i) for t in _transitions(on) for c in (t.api_calls or []) for i in c.get("trace_ids", [])]
    assert {p for p, _ in named} >= {"/api/first", "/api/second"}
    assert all(i in seen.get(p, set()) for p, i in named)
    first = next(t for t in _transitions(on) if any(c["path"] == "/api/first" for c in t.api_calls or []))
    ids = {c["path"]: c["trace_ids"] for c in first.api_calls}
    assert ids["/api/first"] != ids["/api/second"] and set(ids["/api/first"] + ids["/api/second"]) <= set(first.trace_ids)
