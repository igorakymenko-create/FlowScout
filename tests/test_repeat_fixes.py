"""What the OrangeHRM run showed (ROADMAP 2026-12-28): a background request read as a click's effect, a control read
under a loading overlay, a menu name masked as the user name, "+ Add" never pressed, a "Submit ..." tab withheld, and
flows spent on replays that failed before the control."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from flowscout import actions, network_guard, redaction
from flowscout.crawler import STEP_FAILURES, crawl
from flowscout.models import RunResult, StateNode
from flowscout.step_effect import SubmitWatch

PAGES: dict = {}
GOT: list = []


@pytest.fixture()
def server():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = ("<!doctype html><meta charset=utf-8>" + PAGES.get(self.path.split("?")[0], "<h1>end</h1>")).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            GOT.append(self.path)
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            pass

    PAGES.clear()
    del GOT[:]
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def walked(server, allow_mutating=False, depth=3, **more):
    config = {"project": "r", "start_url": server + "/", "allowed_domains": [server.split("//")[1]],
              "allow_mutating": allow_mutating, "semantic_dedup": {"enabled": False},
              "limits": {"max_depth": depth, "max_breadth_per_state": 10, "max_states": 10, "max_flows": 20}, **more}
    return crawl(config)


def steps(run, word):
    return [t for f in run.flows for t in f.transitions if word in t.action_label]


def left(run, word):
    return [s["reason"] for s in run.skipped_candidates if word in s["label"]]


# ------------------------------------------------------------------ 4: a request sent without a press
def push(path, body="{}"):
    return f"<script>fetch('{path}', {{method: 'POST', body: '{body}'}}).catch(() => {{}})</script>"


@pytest.mark.parametrize("path, body, counted", [
    ("/events/push", "{}", False),                                        # sent by the page itself
    ("/graphql", '{"operationName": "Ping"}', False),                     # named: the same operation
    ("/graphql", "{}", True),                                             # a shared address with no name
    ("/api/rpc", "[]", True),
])
def test_what_the_page_sends_without_a_press_is_not_the_clicks_effect(server, path, body, counted):
    PAGES["/"] = '<a href="/home">Home</a>'
    PAGES["/home"] = "<h1>Home</h1>" + push(path, body)
    run = walked(server, depth=1)
    step = steps(run, "Home")[0]
    assert bool(step.blocked_requests) is counted and (step.outcome == "blocked") is counted, \
        (step.outcome, step.blocked_requests)
    assert not GOT                                                        # still blocked either way


def test_what_only_a_press_sends_is_the_clicks_effect(server):
    PAGES["/"] = '<a href="/home">Home</a>'
    PAGES["/home"] = ('<h1>Home</h1><a href="#" id="s">Send it</a><script>s.onclick = () => '
                      'fetch("/act", {method: "POST"}).catch(() => {})</script>')
    run = walked(server, depth=2)
    step = steps(run, "Send it")[0]
    assert step.outcome == "blocked" and step.blocked_requests, (step.outcome, step.detail)


def test_a_known_background_request_is_no_evidence_of_the_click():
    # Kept out as it arrives: an effect that holds it is no longer quiet, and the wait for the click's own would end.
    watch = SubmitWatch({"allowed_domains": ["h"]}, lambda method, url, operation: url.endswith("/ping"))
    for url in ("http://other/ping", "http://other/act"):
        watch.on_failed(SimpleNamespace(method="POST", url=url, resource_type="fetch", post_data="",
                                        failure="net::ERR_BLOCKED_BY_CLIENT"))
    assert [b["path"] for b in watch.effect.blocked] == ["/act"]


def test_the_operation_is_read_from_the_body():
    read = lambda body: network_guard.operation_of(SimpleNamespace(post_data=body))
    assert read('{"operationName": "Save"}') == "Save" and read("action=delete&x=1") == "delete"
    assert read('{"jsonrpc": "2.0", "method": "user.add"}') == "user.add"
    assert read('{"method": "user.add"}') == read("[{}]") == read("{bad") == read(None) == ""


# ------------------------------------------------------------------ 5: a covered control
OVERLAY = ('<button type="button">Behind</button><div id="o" style="position:fixed;left:0;top:0;width:100%;'
           'height:80px;background:#fff" class="loader"></div>')


def test_a_cover_that_goes_is_waited_for_and_the_control_is_pressed(server):
    PAGES["/"] = OVERLAY + "<script>setTimeout(() => o.remove(), 1500)</script>"
    run = walked(server, allow_mutating=True, depth=1)
    assert steps(run, "Behind") and not left(run, "Behind")


def test_a_cover_that_stays_is_listed_and_waited_for_once(server):
    PAGES["/"] = '<a href="/a">Alpha</a><a href="/b">Beta</a>'
    PAGES["/a"] = OVERLAY + '<a style="position:fixed;top:200px" href="/b">Beta</a>'
    PAGES["/b"] = OVERLAY + '<a style="position:fixed;top:200px" href="/a">Alpha</a>'
    run = walked(server, allow_mutating=True, depth=3)
    assert any("obstructed by another element" in r for r in left(run, "Behind"))
    covers = run.timing["covers"]
    assert covers and all(row["waits"] == row["stayed"] <= 2 for row in covers.values()), covers


# ------------------------------------------------------------------ 6: a menu name is not the user name
def test_a_quoted_control_name_is_not_masked_as_the_user_name():
    config = {"credentials": {"username": "Admin", "password": "Secr3t-pass"}}
    run = RunResult(project="p", start_url="http://h/", config=config)
    run.masker = redaction.from_config(config)
    run.states = {"s": StateNode(fingerprint="s", url_pattern="h/", raw_url="http://h/", title="t", candidates=[
        SimpleNamespace(label="Admin")])}
    doc = run.masked({"message": 'Action \'Open "Admin"\' raised an error', "detail": 'typed "Admin"',
                      "url": "http://h/u/Admin", "reason": 'Admin said "Secr3t-pass"'})
    assert doc["message"] == 'Action \'Open "Admin"\' raised an error'
    assert "Admin" not in doc["detail"] + doc["url"] + doc["reason"] and "Secr3t-pass" not in doc["reason"]
    run.states = {}
    run.masker.names.clear()
    assert "Admin" not in run.masked({"message": 'Open "Admin"'})["message"]


# ------------------------------------------------------------------ 7: a button that opens a form
def meta(text, **more):
    return {"tag": "button", "type": "button", "formKind": "loose", "text": text, **more}


@pytest.mark.parametrize("el, opens", [
    (meta("Add"), True), (meta("+ Add"), True), (meta("New user"), True), (meta("+"), True),
    (meta("Create"), True), (meta("", ariaLabel="Add item"), True), (meta("Address"), False),
    (meta("Save"), False), (meta("Add and pay"), False), (meta("Remove new"), False), (meta("Confirm new"), False),
    (meta("Add", type="submit"), False), (meta("Add", formKind="post"), False), (meta("Add", tag="div"), False),
])
def test_which_button_opens_a_form(el, opens):
    assert actions.opens_a_form(el) is opens


FORM = """<div><input name="q" placeholder="Search"><button type="button" id="a">+ Add</button>
<button type="button" id="s">Apply</button></div><p id="seen"></p>
<script>a.onclick = () => { seen.outerHTML = '<h2>New entry</h2><p>typed:' +
  document.querySelector('input').value + '</p>'; fetch('/made', {method: 'POST'}).catch(() => {}) }</script>"""


def test_add_is_pressed_with_nothing_filled_and_what_it_sends_is_blocked(server):
    PAGES["/"] = FORM
    run = walked(server, depth=1)
    added = steps(run, "Add")
    assert added and not added[0].form_fields and added[0].blocked_requests and not GOT
    assert left(run, "Apply") and not steps(run, "Apply")                  # the other button stays as before
    shown = [s for s in run.states.values() if any(c.label == "+ Add" for c in s.candidates)]
    assert shown


@pytest.mark.parametrize("el, navigates", [
    ({"tag": "a", "text": "Submit Claim", "linkGroup": True}, True),
    ({"tag": "a", "text": "Submit Claim"}, False),                                   # no sibling links
    ({"tag": "a", "text": "Submit Claim", "linkGroup": True, "inForm": True}, False),
    ({"tag": "a", "text": "Submit and delete", "linkGroup": True}, False),
])
def test_which_link_only_navigates(el, navigates):
    assert actions.only_navigates(el) is navigates


def test_a_submit_tab_is_followed_with_the_guard_on(server):
    PAGES["/"] = '<ul><li><a href="/mine">My claims</a></li><li><a href="/new">Submit Claim</a></li></ul>'
    PAGES["/new"] = "<h1>New claim</h1>"
    assert steps(walked(server, depth=1), "Submit Claim")


# ------------------------------------------------------------------ 8: a replay that fails before the control
def test_a_way_that_fails_is_no_flow_and_is_given_up_after_three_times(server):
    # "Once" is there on the first load of the browser only: every replay through it fails.
    PAGES["/"] = ('<div id="d"></div><script>if (!document.cookie.includes("x") && !window.name) {'
                  'd.innerHTML = \'<p style="cursor:pointer" onclick="location.href=\\\'/in\\\'">Once</p>\'}</script>')
    PAGES["/in"] = "".join(f'<a href="/p{i}">P{i}</a>' for i in range(8))
    calls = {"n": 0}

    def page_once(path):
        calls["n"] += 1
        return PAGES["/"] if calls["n"] <= 2 else "<h1>gone</h1>"

    class Once(dict):
        def get(self, path, default=None):
            return page_once(path) if path == "/" else dict.get(self, path, default)

    once = Once(PAGES)
    import tests.test_repeat_fixes as here
    here.PAGES, kept = once, here.PAGES
    try:
        run = walked(server, allow_mutating=True, depth=3)
    finally:
        here.PAGES = kept
    assert not [f for f in run.flows if "raised an error" in f.dedup_reason], [f.dedup_reason for f in run.flows]
    why = [s["reason"] for s in run.skipped_candidates if s["label"].startswith('Open "P')]
    assert sum("failed at" in r for r in why) == STEP_FAILURES and any("failed 3 times" in r for r in why), why


def test_look_alike_controls_that_fail_are_given_up(server):
    PAGES["/"] = "".join(f'<button class="row" type="button" disabled-on-click onclick="1">Row {i}</button>'
                         for i in range(8))
    PAGES["/"] += "<script>let n = +sessionStorage.n || 0</script>"
    import flowscout.crawler as crawler
    real = crawler.perform_action

    def failing(page, el_meta, *a, **k):
        if el_meta.get("className") == "row":
            raise RuntimeError("covered")
        return real(page, el_meta, *a, **k)

    crawler.perform_action = failing
    try:
        run = walked(server, allow_mutating=True, depth=1)
    finally:
        crawler.perform_action = real
    failed = [f for f in run.flows if "raised an error" in f.dedup_reason]
    assert len(failed) == STEP_FAILURES, len(failed)
    assert sum("like this one failed" in r for r in left(run, "Row")) == 8 - STEP_FAILURES


# ------------------------------------------------------------------ branches the tests above did not hold
def test_an_address_from_graphql_paths_needs_an_operation_name():
    guard = network_guard.RunGuard({"graphql_paths": ["/query"]})
    assert not guard.nameable(("POST", "h", "/api/query", "")) and guard.nameable(("POST", "h", "/api/query", "Ping"))
    assert guard.nameable(("POST", "h", "/events/push", ""))


def test_another_operation_to_the_same_address_is_the_clicks_effect(server):
    send = lambda name: f"fetch('/graphql', {{method: 'POST', body: '{{\"operationName\": \"{name}\"}}'}}).catch(() => {{}})"
    PAGES["/"] = '<a href="/home">Home</a>'
    PAGES["/home"] = (f'<h1>Home</h1><a href="#" id="s">Store it</a><script>{send("Ping")};'
                      f's.onclick = () => {{ {send("Ping")}; {send("Store")} }}</script>')
    run = walked(server, depth=2)
    step = steps(run, "Store it")[0]
    assert step.outcome == "blocked" and [b.get("operation") for b in step.blocked_requests] == ["Store"], \
        (step.outcome, step.blocked_requests)
    assert any(b.get("without_a_press") for b in run.guard.summary()["blocked"])


def test_what_the_start_page_sends_as_it_loads_is_known_without_another_load(server):
    # /home sends it only when reached by a press (it has a referrer), so only the start page's load can show it
    # is sent without one.
    PAGES["/"] = '<a href="/home">Home</a>' + push("/events/push")
    PAGES["/home"] = ("<h1>Home</h1><script>if (document.referrer) fetch('/events/push', {method: 'POST'})"
                      ".catch(() => {})</script>")
    step = steps(walked(server, depth=1), "Home")[0]
    assert step.outcome != "blocked" and not step.blocked_requests, (step.outcome, step.blocked_requests)


def test_add_is_not_pressed_after_a_field_of_that_page_was_filled(server):
    PAGES["/"] = ('<form method="get" action="/"><input name="q" placeholder="Search"><button>Search</button></form>'
                  '<div id="d"></div><script>if (location.search) d.innerHTML = '
                  '\'<input name="n" placeholder="Name"><button type="button">+ Add</button>\'</script>')
    run = walked(server, depth=2)
    assert steps(run, "Search") and not steps(run, "Add")
    assert any("was filled on the way" in r for r in left(run, "Add")), run.skipped_candidates


def test_a_single_submit_link_to_nowhere_is_not_followed(server):
    PAGES["/"] = '<p><a href="#">Submit Claim</a></p>'
    run = walked(server, depth=1)
    assert not steps(run, "Submit Claim") and left(run, "Submit Claim")


def test_a_single_submit_link_with_an_address_is_followed(server):
    PAGES["/"] = '<p><a href="/new">Submit Claim</a></p>'
    assert steps(walked(server, depth=1), "Submit Claim")


def test_a_role_button_opens_a_form_too():
    assert actions.opens_a_form(meta("Add", tag="div", role="button"))


def test_only_controls_with_a_class_look_alike():
    import flowscout.crawler as crawler
    assert crawler._alike("s", {"tag": "a"}) is None
    assert crawler._alike("s", {"tag": "a", "className": "row"}) == crawler._alike("s", {"tag": "a", "className": "row"})


def test_a_secret_stays_masked_even_as_a_control_name():
    masker = redaction.from_config({"credentials": {"username": "Admin", "password": "Secr3t-pass"}})
    masker.names.update({"Admin", "Secr3t-pass"})
    assert "Secr3t-pass" not in masker.mask({"message": 'Open "Secr3t-pass"'})["message"]


@pytest.mark.parametrize("to, pressed", [("Go", True), ("Away", False)])
def test_a_broken_way_is_replaced_by_another_recorded_one(server, monkeypatch, to, pressed):
    # "Once" is there for the first two loads only. The other way (a link to the same page, or to another one) is
    # handed to the walk as a recorded route.
    import flowscout.crawler as crawler
    loads = {"n": 0}
    first = '<p style="cursor:pointer" onclick="location.href=\'/in\'">Once</p>'
    links = '<a href="/in">Go</a><a href="/away">Away</a>'

    class Root(dict):
        def get(self, path, default=None):
            if path != "/":
                return dict.get(self, path, default)
            loads["n"] += 1
            return (first if loads["n"] <= 2 else "") + links

    def other_way(run, persona, fp, max_depth, limit=1):
        root = next(s for s in run.states.values() if s.raw_url.rstrip("/") == server)
        c = next(c for c in root.candidates if c.label == to)
        return [[crawler.Transition(from_fp=root.fingerprint, to_fp=fp, action_label=f'Open "{to}"',
                                    action_norm_signature=c.norm_signature, risk=c.risk, risk_reason="",
                                    replay_meta=c.selector)]]

    pages = Root(PAGES)
    pages["/in"] = "".join(f'<a href="/p{i}">P{i}</a>' for i in range(6))
    pages["/away"] = "<h1>Away</h1><a href='/'>Back</a>"
    monkeypatch.setitem(globals(), "PAGES", pages)
    monkeypatch.setattr(crawler, "_shorter_routes", other_way)
    run = walked(server, allow_mutating=True, depth=2)
    reasons = [s["reason"] for s in run.skipped_candidates if s["label"].startswith('Open "P')]
    assert bool(steps(run, "P5")) is pressed, reasons
    if pressed:                                     # the flow records the way that was walked, not the broken one
        flow = next(f for f in run.flows if any('P5' in t.action_label for t in f.transitions))
        assert [t.action_label for t in flow.transitions] == ['Open "Go"', 'Open "P5"']
    assert any("different page state" in r for r in reasons) is not pressed, reasons
