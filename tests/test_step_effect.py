"""A form step is judged by what happened, not by the click: ok, rejected (by the browser, by the page, by the
server), blocked (by the network guard) or no-effect. And a field the page had filled in is left alone. Local
server only; needs a Playwright Chromium, skipped when it can't be launched."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout import blast, verify
from flowscout.personas import Credentials  # noqa: E402
from flowscout.models import Flow, FlowStatus, Risk, RunResult, StateNode, Transition
from flowscout.report import render_html
from flowscout.semantic_dedup import _KEPT_NOTE, _flow_text
from flowscout.step_effect import Effect, classify, redact

SEND = '<button data-test="send">Send</button>'


def form(script, fields='<input name="note">', attrs=""):
    """A form whose submit is handled by `script`, with `f` the form and `post(url)` a fetch of it."""
    return (f'<form {attrs}>{fields}{SEND}</form><p id="out"></p><script>const f = document.forms[0];'
            'const post = (u) => fetch(u, {method: "POST", body: "x"});'
            f"f.addEventListener('submit', async (e) => {{ e.preventDefault(); {script} }});</script>")


PAGES = {
    "/ok": form("await post('/api/ok'); document.querySelector('#out').textContent = 'Saved';"),
    "/quiet-ok": form("await post('/api/ok');"),
    "/422": form("await post('/api/bad');"),
    "/500": form("await post('/api/boom');"),
    "/mixed": form("await post('/api/ok'); await post('/api/bad');"),
    "/native-422": f'<form method="post" action="/api/bad"><input name="note">{SEND}</form>',
    "/native-ok": f'<form method="post" action="/api/ok"><input name="note">{SEND}</form>',
    "/browser": form("await post('/api/ok');", '<input id="card" pattern="\\d{4}">'),
    "/aria": form("f.note.setAttribute('aria-invalid', 'true');"),
    "/alert": form("document.querySelector('#out').innerHTML = '<div role=alert>Pick a date</div>';"),
    "/old-alert": '<div role="alert">Maintenance on Sunday</div>' + form(""),
    "/nothing": form(""),
    "/text": form("document.querySelector('#out').textContent = 'Saved';"),
    "/reset": form("f.reset();", '<input name="note">'),
    "/dialog": form("alert('done');"),
    "/late": form("setTimeout(() => post('/api/ok'), 500);"),
    "/slow": form("await post('/api/slow'); document.querySelector('#out').textContent = 'Saved';"),
    "/other-host": '<form><input name="note">' + SEND + '</form><script>document.forms[0].onsubmit = (e) => {'
                   " e.preventDefault(); fetch(location.origin.replace('127.0.0.1', 'localhost') + '/api/ok',"
                   " {method: 'POST', body: 'x'}).catch(() => {}); };</script>",
    "/prefilled": form("await post('/api/ok');",
                       '<input name="card" value="4444-1111" pattern="[\\d-]+"><input name="empty">'
                       '<input name="spaces" value="   "><input type="password" name="pin" value="1234">'
                       '<select name="month"><option value="1">1</option><option value="2" selected>2</option></select>'
                       '<select name="country"><option value="">Choose</option><option value="ua">Ukraine</option></select>'
                       '<select name="year"><option value="2027">2027</option><option value="2030">2030</option></select>'),
    "/slow-bad": form("await post('/api/slow-bad');"),
    # buttons and lists outside any form: a click, not a submission
    "/plain": '<button data-test="send" onclick="fetch(\'/api/ok\', {method: \'POST\', body: \'x\'})">Send</button>',
    "/plain-elsewhere": '<button data-test="send" onclick="fetch(location.origin.replace(\'127.0.0.1\', '
                        '\'localhost\') + \'/api/ok\', {method: \'POST\', body: \'x\'}).catch(() => {})">Send</button>',
    "/plain-beacon": '<button data-test="send" onclick="navigator.sendBeacon(\'/api/ok\', \'x\')">Send</button>',
    "/plain-nothing": '<button data-test="send">Send</button>',
    "/plain-list": '<select data-test="send" onchange="fetch(\'/api/ok\', {method: \'POST\', body: \'x\'})">'
                   '<option value="a">a</option><option value="b">b</option></select>',
    "/cancel": '<form><input name="note"><button type="button" data-test="send">Send</button></form>',
    "/prefilled-bad": form("await post('/api/ok');", '<input type="email" name="email" value="kim.private-at-home">'),
}


class _H(BaseHTTPRequestHandler):
    received: list = []

    def log_message(self, *a):
        pass

    def _send(self, body, ctype="text/html; charset=utf-8", status=200):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/":
            return self._send('<h1>Home</h1><a href="/nothing">next</a>')
        self._send("<!doctype html><title>t</title>" + PAGES.get(path, "<h1>?</h1>"))

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        _H.received.append((self.path, body))
        if self.path.startswith("/api/slow"):
            time.sleep(2.5)
        status = {"/api/bad": 422, "/api/boom": 500, "/api/slow-bad": 422}.get(self.path, 200)
        self._send("{}", "application/json", status)


@pytest.fixture(scope="module")
def url():
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright
    try:
        with sync_playwright() as pw:
            pw.chromium.launch().close()
    except Exception:
        pytest.skip("Playwright Chromium is not available")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest.fixture
def browser(url):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        yield b
        b.close()


def _config(url, **kw):
    limits = {"api_wait_ms": 5000, "max_depth": 3, "max_breadth_per_state": 6, "max_states": 10, "max_flows": 10, **kw.pop("limits", {})}
    return {"project": "it", "start_url": url + "/", "allowed_domains": ["127.0.0.1"], "limits": limits,
            "semantic_dedup": {"enabled": False}, "allow_mutating": True, **kw}


def _nav(url, path):
    meta = {"tag": "direct-nav", "href": url + path, "text": path}
    return Transition(from_fp="", to_fp=None, action_label="open", action_norm_signature=path,
                      risk=Risk.SAFE, risk_reason="", replay_meta=json.dumps(meta))


def _click():
    meta = {"tag": "button", "dataTest": "send", "text": "Send", "type": "submit", "inForm": True}
    return Transition(from_fp="", to_fp=None, action_label="send", action_norm_signature="send",
                      risk=Risk.MUTATING, risk_reason="", replay_meta=json.dumps(meta))


def submit(browser, url, path, credentials=None, **config):
    """One submission on `path`, the way the crawl takes it: (PathResult, run)."""
    from flowscout.crawler import _run_path
    cfg = _config(url, **config)
    run = RunResult(project="it", start_url=cfg["start_url"], config=cfg)
    before = _run_path(browser, cfg, [_nav(url, path)], run, {})
    assert before is not None, [(c.message, c.detail) for c in run.checkpoints]     # seen twice under the full suite
    click = _click()
    click.from_fp = before.fp
    result = _run_path(browser, cfg, [_nav(url, path), click], run, {} if credentials is None else credentials)
    assert result is not None, [c.detail for c in run.checkpoints]
    return result, run


# --------------------------------------------------------------------------------- the outcomes

@pytest.mark.parametrize("path", ["/ok", "/quiet-ok", "/native-ok", "/mixed", "/text", "/reset", "/dialog", "/late"])
def test_a_submission_that_did_something_keeps_its_outcome(browser, url, path):
    result, _ = submit(browser, url, path, credentials={"note": "typed"})
    assert (result.verdict, result.verdict_detail) == ("", "")


@pytest.mark.parametrize("path,said", [("/422", "POST /api/bad answered 422"), ("/500", "POST /api/boom answered 500"),
                                       ("/native-422", "POST /api/bad answered 422")])
def test_an_error_answer_is_a_rejection(browser, url, path, said):
    result, _ = submit(browser, url, path)
    assert (result.verdict, result.verdict_detail) == ("rejected", "rejected by the server: " + said)


def test_the_browsers_format_check_is_a_rejection_and_names_the_field(browser, url):
    before = len(_H.received)
    result, _ = submit(browser, url, "/browser")
    assert result.verdict == "rejected" and result.verdict_detail == "rejected by the browser: card; no request was sent"
    assert len(_H.received) == before


@pytest.mark.parametrize("path,signal", [("/aria", "invalid-field:note"), ("/alert", "alert:Pick a date")])
def test_the_pages_own_validation_is_a_rejection(browser, url, path, signal):
    result, _ = submit(browser, url, path)
    assert result.verdict == "rejected" and signal in result.verdict_detail


@pytest.mark.parametrize("path", ["/nothing", "/old-alert"])
def test_nothing_observable_is_no_effect_also_beside_an_alert_that_was_already_there(browser, url, path):
    result, _ = submit(browser, url, path)
    assert result.verdict == "no-effect" and "within 700 ms" in result.verdict_detail


@pytest.mark.parametrize("wait,detail", [(5000, ""), (600, "no answer yet: POST /api/slow")])
def test_a_slow_answer_is_never_no_effect(browser, url, wait, detail):
    result, _ = submit(browser, url, "/slow", limits={"api_wait_ms": wait})
    assert (result.verdict, result.verdict_detail) == ("", detail)


def test_a_late_error_answer_is_waited_for_also_with_no_api_record(browser, url):
    result, _ = submit(browser, url, "/slow-bad", record_api_calls=False)
    assert (result.verdict, result.api_calls) == ("rejected", None)


def test_a_cancel_button_of_a_real_form_is_not_a_submission(browser, url):
    from flowscout.crawler import _run_path
    cfg = _config(url)
    run = RunResult(project="it", start_url=cfg["start_url"], config=cfg)
    cancel = _click()
    cancel.replay_meta = json.dumps({**json.loads(cancel.replay_meta), "type": "button"})
    assert _run_path(browser, cfg, [_nav(url, "/cancel"), cancel], run, {}).verdict == ""


def test_the_window_is_waited_out_also_with_the_step_wait_off(browser, url):
    result, _ = submit(browser, url, "/late", limits={"api_wait_ms": 0})
    assert result.verdict == ""


@pytest.mark.parametrize("path", ["/quiet-ok", "/native-ok", "/other-host"])
def test_what_the_network_guard_stops_is_blocked_not_rejected(browser, url, path):
    before = len(_H.received)
    result, _ = submit(browser, url, path, allow_mutating=False)
    assert result.verdict == "blocked" and "stopped by the network guard: POST /api/ok" in result.verdict_detail
    assert len(_H.received) == before


def test_a_click_that_is_not_a_submission_is_not_judged(browser, url):
    from flowscout.crawler import _run_path
    cfg = _config(url)
    run = RunResult(project="it", start_url=cfg["start_url"], config=cfg)
    link = {"tag": "a", "text": "next", "href": "/nothing", "inForm": False, "dataTest": ""}
    t = Transition(from_fp="x", to_fp=None, action_label="next", action_norm_signature="next", risk=Risk.SAFE,
                   risk_reason="", replay_meta=json.dumps(link))
    assert _run_path(browser, cfg, [t], run, {}).verdict == ""


def press(browser, url, path, tag="button", **config):
    """A click (or a choice) that submits no form, the way the crawl takes it."""
    from flowscout.crawler import _run_path
    cfg = _config(url, **config)
    run = RunResult(project="it", start_url=cfg["start_url"], config=cfg)
    before = _run_path(browser, cfg, [_nav(url, path)], run, {})
    meta = {"tag": tag, "dataTest": "send", "text": "Send", "inForm": False, "selectValue": "b"}
    click = Transition(from_fp=before.fp, to_fp=None, action_label="send", action_norm_signature="send",
                       risk=Risk.SAFE, risk_reason="", replay_meta=json.dumps(meta))
    result = _run_path(browser, cfg, [_nav(url, path), click], run, {})
    assert result is not None, [c.detail for c in run.checkpoints]
    return result


@pytest.mark.parametrize("path, tag", [("/plain", "button"), ("/plain-list", "select")])
def test_a_click_outside_a_form_whose_request_the_guard_stops_is_blocked(browser, url, path, tag):
    before = len(_H.received)
    result = press(browser, url, path, tag, allow_mutating=False)
    assert (result.verdict, result.verdict_detail) == (
        "blocked", "stopped by the network guard: POST /api/ok was not sent")
    assert len(_H.received) == before


@pytest.mark.parametrize("path, config", [
    ("/plain", {}),                                               # sent: nothing is said of a click that went through
    ("/plain-elsewhere", {"allow_mutating": False}),              # another host: not a request to the app
    ("/plain-beacon", {"allow_mutating": False}),                 # a beacon is no action of the person's
    ("/plain-nothing", {"allow_mutating": False}),                # never "no-effect" for a plain click
])
def test_nothing_else_is_judged_for_a_click_outside_a_form(browser, url, path, config):
    result = press(browser, url, path, **config)
    assert (result.verdict, result.verdict_detail) == ("", "")


# --------------------------------------------------------------------------- what the filler types

def test_a_filled_field_is_left_alone_an_empty_one_is_filled_and_credentials_win(browser, url):
    result, _ = submit(browser, url, "/prefilled", credentials=Credentials(guest=True))     # it has a password field
    assert result.fill_summary == {"empty": "flowscout_test", "spaces": "flowscout_test", "country": "(selected)"}
    assert result.fields_kept == 4 and result.verdict == ""
    result, _ = submit(browser, url, "/prefilled",
                       credentials=Credentials({"card": "9999", "month": "1", "year": "2030", "pin": "7"}, guest=True))
    assert result.fill_summary["card"] == "9999" and result.fill_summary["pin"] == "•"
    assert {"month", "year"} <= set(result.fill_summary) and result.fields_kept == 0


def test_what_the_selects_and_fields_hold_after_filling(browser, url):
    from flowscout.actions import fill_enclosing_form
    page = browser.new_page()
    page.goto(url + "/prefilled")
    meta = json.loads(_click().replay_meta)
    kept = {}
    fill_enclosing_form(page, meta, Credentials(guest=True), kept)
    held = page.evaluate("() => Object.fromEntries(new FormData(document.forms[0]))")
    assert held == {"card": "4444-1111", "empty": "flowscout_test", "spaces": "flowscout_test", "pin": "1234",
                    "month": "2", "country": "ua", "year": "2027"}
    assert kept == {"card": "4444-1111", "pin": "1234", "month": "2", "year": "2027"}
    fill_enclosing_form(page, meta, Credentials({"month": "1", "year": "2030"}, guest=True))
    assert page.evaluate("() => [document.forms[0].month.value, document.forms[0].year.value]") == ["1", "2030"]
    page.close()


def test_a_kept_value_is_written_nowhere_not_even_through_a_validation_message(browser, url):
    result, _ = submit(browser, url, "/prefilled-bad")
    assert result.verdict == "rejected"
    written = json.dumps([result.verdict_detail, result.validation_errors, result.fill_summary])
    assert "kim.private" not in written and "native-invalid:email" in result.validation_errors


def test_redaction_takes_the_longest_value_first_and_leaves_single_characters():
    assert redact(["'ab-cd' and 'ab' and 'x'"], ["ab", "ab-cd", "x"]) == ["'…' and '…' and 'x'"]


# -------------------------------------------------------------------------------- the crawl record

def test_a_crawl_records_the_verdict_on_the_step_and_the_report_shows_it(url):
    from flowscout.crawler import crawl
    run = crawl(_config(url, start_url=url + "/422", allow_mutating=True))
    steps = [t for f in run.flows for t in f.transitions if "Send" in t.action_label]
    assert steps and {t.outcome for t in steps} == {"rejected"}
    assert steps[0].detail == "rejected by the server: POST /api/bad answered 422"
    assert "POST /api/bad answered 422" in render_html(run)


def test_an_unanswered_submission_is_noted_on_an_ok_step():
    t = Transition(from_fp="a", to_fp="a", action_label="s", action_norm_signature="s", risk=Risk.SAFE,
                   risk_reason="", replay_meta="{}", detail="no answer yet: POST /api/x")
    run = RunResult(project="it", start_url="http://t/", config={})
    run.states["a"] = StateNode(fingerprint="a", url_pattern="http://t/", raw_url="http://t/", title="t",
                                candidates=[], discovered_by_flow=1)
    run.flows.append(Flow(id=1, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=[t],
                          end_state_fp="a", persona="default", origin_note=""))
    assert "no answer yet: POST /api/x" in render_html(run)


# --------------------------------------------------------------------------------------- handoff

def _scenario(url, path, **config):
    return _config(url, allow_mutating=True, record_api_calls=True, handoff={"steps": [
        {"seed_url": url + path, "action": "Send"}, {"seed_url": url + "/text", "action": "Send"}]}, **config)


@pytest.mark.parametrize("path,outcome", [("/browser", "rejected"), ("/nothing", "no-effect")])
def test_a_handoff_stops_at_a_step_that_did_not_happen(url, path, outcome):
    from flowscout.crawler import run_handoff_scenario
    run = run_handoff_scenario(_scenario(url, path))
    assert len(run.flows) == 1
    step = run.flows[0].transitions[-1]
    assert step.outcome == outcome and step.form_fields and step.detail
    assert [c.message for c in run.checkpoints if "did not happen" in c.message] == [
        f"handoff step 1/2: the step did not happen ({outcome}); the scenario stops here"]
    assert run.handoff_stop == outcome


def test_a_handoff_step_records_field_names_and_validation_errors_and_no_values(url):
    from flowscout.crawler import run_handoff_scenario
    run = run_handoff_scenario(_scenario(url, "/browser", credentials={"card": "secret-word"}))
    step = run.flows[0].transitions[-1]
    assert step.action_label == 'Fill form and submit "Send" (card)'
    assert step.form_fields == ["card"] and "native-invalid:card" in step.validation_errors
    assert "secret-word" not in json.dumps([step.action_label, step.validation_errors, step.detail])


@pytest.mark.parametrize("path,code", [("/422", 1), ("/nothing", 5), ("/ok", 0)])
def test_a_plain_handoff_exits_with_the_code_of_what_stopped_it(url, tmp_path, monkeypatch, path, code):
    from flowscout import cli
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps(_scenario(url, path)), encoding="utf-8")
    args = ["flowscout", "handoff", "--config", str(cfg), "--out", str(tmp_path / "out"), "--no-state"]
    monkeypatch.setattr("sys.argv", args)
    try:
        cli.main()
        got = 0
    except SystemExit as exc:
        got = exc.code
    assert got == code and (tmp_path / "out" / "flows.json").exists()


# ------------------------------------------------------------------------- rerun, verify, blast

def test_a_rerun_records_the_verdict_and_does_not_stop_on_it(browser, url):
    from flowscout import rerun
    from flowscout.crawler import _run_path
    cfg = _config(url, record_api_calls=True)
    run = RunResult(project="it", start_url=cfg["start_url"], config=cfg)
    log = []
    _run_path(browser, cfg, [_nav(url, "/422"), _click()], run, {}, step_log=log)
    assert [o.verdict for o in log] == ["", "rejected"] and not log[-1].error
    assert rerun._observation(log[-1])["outcome"] == "rejected"


def test_a_step_that_stops_being_carried_out_is_broken():
    def step(outcome):
        obs = {"api_calls": [], "trace_ids": [], "response_status": None, "state_fp": "s", "validation_errors": "",
               "outcome": outcome}
        return {"status": "ran", "observation": obs}
    for outcome in ("rejected", "blocked", "no-effect"):
        r = verify.compare_step(0, [step("")], step(outcome), "default")
        assert [(c["signal"], verify.impact_of(c["signal"], c["control"], c["fault"])) for c in r["changes"]] == [
            ("outcome", "broken")]
    assert verify.impact_of("outcome", "rejected", "") == "degraded"
    old = step("")
    del old["observation"]["outcome"]                       # a rerun.json from before this field
    assert verify.compare_step(0, [old], old, "default")["changes"] == []


@pytest.mark.parametrize("outcome", ["rejected", "no-effect", "blocked"])
def test_blast_takes_a_step_that_was_not_carried_out_as_not_executed(outcome):
    t = Transition(from_fp="a", to_fp=None, action_label="s", action_norm_signature="s", risk=Risk.SAFE,
                   risk_reason="", replay_meta="{}", outcome=outcome, trace_ids=["x"])
    assert blast.classify_step(t) == (set(), f"not executed ({outcome})")


def test_the_kept_fields_note_does_not_reach_semantic_dedup():
    t = Transition(from_fp="a", to_fp=None, action_norm_signature="s", risk=Risk.SAFE, risk_reason="", replay_meta="{}",
                   action_label='Fill form and submit "X" (2 fields kept as the page had them)')
    flow = Flow(id=1, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=[t],
                end_state_fp="a", persona="default", origin_note="")
    assert _flow_text(flow, {}) == 'On unknown page: Fill form and submit "X"'
    assert _KEPT_NOTE.sub("", 'Fill form and submit "X" (a="1"; 3 fields kept as the page had them)') == (
        'Fill form and submit "X" (a="1")')
    assert _KEPT_NOTE.sub("", 'Fill form and submit "X" (1 field kept as the page had them)') == 'Fill form and submit "X"'


# ------------------------------------------------------------------------------ the rules alone

def _effect(**kw):
    return Effect(window_ms=700, **kw)


def _sent(status, path="/a", failed=False):
    return {"method": "POST", "path": path, "status": status, "failed": failed}


@pytest.mark.parametrize("effect,signals,state_changed,expected", [
    (_effect(requests=2, sent=[_sent(404, "/log"), _sent(302)]), [], False, ("", "")),
    (_effect(requests=1, sent=[_sent(200)], invalid=["a"]), [], False, ("", "")),
    (_effect(requests=1, sent=[_sent(200)]), ["alert:x"], False, ("", "")),
    (_effect(navigated=True, requests=1), ["alert:Saved"], False, ("", "")),
    (_effect(), [], True, ("", "")),
    (_effect(new_page=True), [], False, ("", "")),
    (_effect(download=True), [], False, ("", "")),
    (_effect(requests=1, sent=[_sent(None, failed=True)]), [], False,
     ("", "the request failed without an answer: POST /a")),
    (_effect(requests=1, sent=[_sent(200)], blocked=[{"method": "POST", "path": "/t", "own": True}]), [], False, ("", "")),
    (_effect(changed=True, blocked=[{"method": "POST", "path": "/p", "own": False}]), [], False, ("", "")),
])
def test_the_rules_at_their_edges(effect, signals, state_changed, expected):
    assert classify(effect, signals, state_changed) == expected


def test_telemetry_and_beacons_are_not_the_steps_requests():
    from flowscout.step_effect import SubmitWatch

    class Request:
        def __init__(self, url, method="POST", kind="fetch", failure=None):
            self.url, self.method, self.resource_type, self.failure = url, method, kind, failure
    watch = SubmitWatch({"allowed_domains": ["app.test"]})
    watch.on_request(Request("http://app.test/otlp/v1/traces"))
    watch.on_request(Request("http://elsewhere.test/collect"))
    watch.on_request(Request("http://app.test/beacon", kind="ping"))
    assert watch.effect.requests == 1 and watch.effect.sent == []
    watch.on_failed(Request("http://ads.test/p", kind="ping", failure="net::ERR_BLOCKED_BY_CLIENT"))
    assert watch.effect.blocked == []


def test_a_click_that_also_got_a_request_through_is_not_called_blocked():
    from flowscout.step_effect import Effect, classify
    stopped = [{"method": "POST", "path": "/api/b", "own": True}]
    through = [{"method": "POST", "path": "/api/a", "status": 200, "failed": False}]
    assert classify(Effect(click_only=True, blocked=stopped), [], False)[0] == "blocked"
    assert classify(Effect(click_only=True, blocked=stopped, sent=through), [], False) == ("", "")
