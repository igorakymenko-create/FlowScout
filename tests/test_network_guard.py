"""The network guard (network_guard.py): with `allow_mutating: false` no request that can change data leaves the
browser. Unit tests with fake routes pin the decisions and the ORDER (the guard decides before trace injection);
browser tests pin the result where it matters, on a local server that counts the requests it RECEIVES by
method, independent of which button the crawler clicked: a plain HTML form sent by navigation (no JS), a JS
fetch, a beacon. Each browser test has a control run with `allow_mutating: true`, so a counter that cannot see
requests cannot pass for a guard that works."""
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from flowscout import network_guard as ng
from flowscout.actions import structural_form_risk
from flowscout.network_guard import ContextGuard, GuardConfigError, RunGuard, parse_allow

SECRET = "SECRET-VALUE-9f3a"


# ---------------------------------------------------------------- the allow-list
def _cfg(allow=None, **kw):
    return {"allow_mutating": False, **({"network_guard": {"allow": allow}} if allow is not None else {}), **kw}


def test_allow_entries_name_one_method_host_and_path():
    e = {"method": "POST", "host": "Localhost:8080", "path": "/api/x/{id}"}
    assert parse_allow(_cfg([e])) == [{"method": "POST", "host": "localhost:8080", "path": "/api/x/{id}"}]
    assert parse_allow({}) == [] and parse_allow(_cfg([])) == []


@pytest.mark.parametrize("entry,why", [
    ({"method": "*", "host": "h", "path": "/p"}, "wildcard"),
    ({"method": "POST", "host": "*", "path": "/p"}, "wildcard"),
    ({"method": "POST", "host": "h", "path": "/api/*"}, "wildcard"),
    ({"method": "POST", "host": "h", "path": "/api/[a-z]"}, "wildcard"),
    ({"method": "post", "host": "h", "path": "/p"}, "capitals"),
    ({"method": "GET", "host": "h", "path": "/p"}, "never blocked"),
    ({"method": "POST", "host": "h", "path": "p"}, "starting with /"),
    ({"method": "POST", "host": "h", "path": "/p?q=1"}, "wildcard|query"),
    ({"method": "POST", "host": "h"}, "exactly"),
    ({"method": "POST", "host": "h", "path": "/p", "extra": 1}, "exactly"),
    ({"method": "POST", "host": "", "path": "/p"}, "non-empty"),
    ("POST /p", "exactly"),
])
def test_an_entry_that_names_too_much_or_too_little_is_refused(entry, why):
    with pytest.raises(GuardConfigError, match=why):
        parse_allow(_cfg([entry]))


def test_other_shapes_of_the_section_are_refused():
    for bad in ({"network_guard": []}, {"network_guard": {"allow": "x"}}, {"network_guard": {"deny": []}},
                {"network_guard": {"allow": [{"method": "POST", "host": "h", "path": "/p"}] * 2}}):
        with pytest.raises(GuardConfigError):
            parse_allow(bad)


def test_the_guard_is_off_only_when_allow_mutating_is_true():
    assert ng.blocking({"allow_mutating": True}) is False
    for config in ({}, {"allow_mutating": False}, {"allow_mutating": None}, {"allow_mutating": 0},
                   {"allow_mutating": "true"}, {"allow_mutating": "false"}):
        assert ng.blocking(config) is True, config      # only a JSON true turns the guard off


# ---------------------------------------------------------------- the decision
def test_only_get_head_options_pass_and_everything_else_is_blocked_on_any_host():
    g = RunGuard(_cfg())
    for m in ("GET", "HEAD", "OPTIONS", "get"):
        assert g.decide(True, m, "http://a.example/x")[0] is False
    for m in ("POST", "PUT", "PATCH", "DELETE", "post", "PROPFIND"):
        assert g.decide(True, m, "http://a.example/x")[0] is True
        assert g.decide(True, m, "http://third-party.example/beacon")[0] is True       # any host, not the target only
    assert g.decide(False, "POST", "http://a.example/x")[0] is False                    # not blocking: nothing blocked


def test_an_allow_entry_lets_through_exactly_its_own_method_host_and_path():
    g = RunGuard(_cfg([{"method": "POST", "host": "app.test:8080", "path": "/api/read/{id}"}]))
    assert g.decide(True, "POST", "http://app.test:8080/api/read/17?x=1") == (False, "POST", "app.test:8080", "/api/read/{id}", 0)
    for method, url in (("PUT", "http://app.test:8080/api/read/17"), ("POST", "http://other:8080/api/read/17"),
                        ("POST", "http://app.test:8081/api/read/17"), ("POST", "http://app.test:8080/api/write/17"),
                        ("POST", "http://app.test:8080/api/read/17/more")):
        assert g.decide(True, method, url)[0] is True


# ---------------------------------------------------------------- the handler and its order
class Req:
    def __init__(self, method, url):
        self.method, self.url = method, url


class Route:
    def __init__(self, method, url):
        self.request, self.log = Req(method, url), []

    def abort(self, reason=None):
        self.log.append(("abort", reason))

    def continue_(self, **kw):
        self.log.append(("continue",))


class Ctx:
    def __init__(self):
        self.routes = []

    def route(self, pattern, handler):
        self.routes.append(handler)

    def unroute(self, pattern, handler, **kw):
        self.routes.remove(handler)


def _guard(config, **kw):
    ctx, run = Ctx(), RunGuard(config)
    block = ng.blocking(config)
    run.modes.add(block)
    return ContextGuard(run, ctx, block), ctx, run


def test_the_guard_decides_before_the_delegate_and_a_blocked_request_never_reaches_it():
    guard, _, run = _guard(_cfg())
    seen = []
    guard.set_delegate(lambda route: (seen.append(route.request.url), route.continue_()))
    post, get = Route("POST", "http://a/api/send?token=" + SECRET), Route("GET", "http://a/page")
    guard.handle(post)
    guard.handle(get)
    assert post.log == [("abort", "blockedbyclient")] and seen == ["http://a/page"]      # the injector never saw the POST
    assert get.log == [("continue",)]
    assert run.blocked == {("POST", "a", "/api/send"): 1}


def test_a_request_the_guard_allows_goes_on_to_the_delegate_and_is_counted_on_its_entry():
    guard, _, run = _guard(_cfg([{"method": "POST", "host": "a", "path": "/api/read"}]))
    seen = []
    guard.set_delegate(lambda route: seen.append(route.request.url))
    guard.handle(Route("POST", "http://a/api/read"))
    guard.handle(Route("POST", "http://a/api/read"))
    guard.handle(Route("POST", "http://a/api/write"))
    assert seen == ["http://a/api/read"] * 2 and run.let_through == {0: 2} and run.blocked == {("POST", "a", "/api/write"): 1}
    assert run.summary()["allow"] == [{"method": "POST", "host": "a", "path": "/api/read", "let_through": 2}]


def test_without_a_delegate_an_allowed_request_simply_continues():
    guard, _, _ = _guard(_cfg())
    r = Route("GET", "http://a/")
    guard.handle(r)
    assert r.log == [("continue",)]


def test_the_record_is_per_step_and_keeps_no_query_or_body():
    guard, _, run = _guard(_cfg())
    guard.step = "Click \"Send\""
    for _ in range(3):
        guard.handle(Route("POST", f"http://a/api/items/17?token={SECRET}&u=bob@example.com"))
    guard.handle(Route("DELETE", "http://a/api/items/18"))
    step = guard.take_blocked()
    assert step == [{"method": "POST", "host": "a", "path": "/api/items/{id}", "count": 3},
                    {"method": "DELETE", "host": "a", "path": "/api/items/{id}", "count": 1}]
    assert guard.take_blocked() == []                                                     # taken once
    guard.step = "next"
    guard.handle(Route("POST", "http://a/api/items/17"))
    s = run.summary()
    assert s["blocked_total"] == 5 and s["blocked"][0]["first_step"] == "Click \"Send\""
    assert s["blocked"][0]["count"] == 4
    dumped = json.dumps(s) + json.dumps(step)
    assert SECRET not in dumped and "bob@example.com" not in dumped and "token" not in dumped


def test_the_summary_lists_opened_websockets_by_host_and_path():
    guard, _, run = _guard(_cfg())

    class WS:
        url = "wss://live.example:9000/socket/12345678?token=" + SECRET
    guard._on_websocket(WS())
    assert run.summary()["websockets"] == [{"host": "live.example:9000", "path": "/socket/{id}"}]
    assert SECRET not in json.dumps(run.summary())


def test_routes_the_guard_owns_are_not_left_behind():
    guard, ctx, _ = _guard({"allow_mutating": True})            # not blocking: no route until a delegate is wanted
    assert ctx.routes == []
    guard.set_delegate(lambda r: None)
    assert ctx.routes == [guard.handle]                          # ONE handler, whatever is delegated to
    guard.set_delegate(lambda r: None)
    assert ctx.routes == [guard.handle]
    guard.clear_delegate()
    assert ctx.routes == []
    blocking_guard, bctx, _ = _guard(_cfg())
    blocking_guard.install()
    blocking_guard.set_delegate(lambda r: None)
    blocking_guard.clear_delegate()
    assert bctx.routes == [blocking_guard.handle] and blocking_guard.delegate is None   # a blocking run keeps its guard


def test_a_context_is_made_with_service_workers_blocked_only_when_the_guard_is_on():
    class Browser:
        def __init__(self):
            self.calls = []

        def new_context(self, **kw):
            self.calls.append(kw)
            c = Ctx()
            c.on = lambda *a: None
            return c
    b = Browser()
    on = ng.new_context(b, _cfg(), RunGuard(_cfg()), storage_state="state.json")
    off = ng.new_context(b, {"allow_mutating": True}, RunGuard({}))
    assert b.calls == [{"service_workers": "block", "storage_state": "state.json"}, {}]
    assert ng.guard_of(on).blocking and not ng.guard_of(off).blocking and on.routes != [] and off.routes == []


def test_every_browser_context_of_the_project_is_made_by_the_one_function():
    """A direct `browser.new_context(` anywhere else would be a context with no guard on it."""
    root = Path(ng.__file__).parent
    offenders = []
    for path in sorted(root.rglob("*.py")):
        if path.name == "network_guard.py":
            continue
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"\b(browser|pw|self\.browser|chromium)\.new_context\(", line.split("#")[0]):
                offenders.append(f"{path.name}:{n}")
    assert not offenders, offenders


# ---------------------------------------------------------------- the structural layer
def _el(**kw):
    return {"tag": "button", "type": "submit", "inForm": True, "formKind": "post", "role": None,
            "formTarget": "POST http://app.test/contact", **kw}


def test_a_button_of_a_real_form_that_sends_data_is_withheld_by_structure():
    assert structural_form_risk(_el())
    assert structural_form_risk(_el(tag="input", type="submit"))
    assert structural_form_risk(_el(tag="div", role="button", type=""))
    assert not structural_form_risk(_el(formKind="get"))                         # a search form
    assert not structural_form_risk(_el(formKind=""))
    assert not structural_form_risk(_el(inForm=False))
    assert not structural_form_risk(_el(type="button"))                          # a Cancel inside a real form
    assert not structural_form_risk(_el(tag="a", type=""))                       # a link is not a submit
    assert not structural_form_risk(_el(tag="input", type="text"))
    assert not structural_form_risk(_el(type="radio-choice"))
    assert not structural_form_risk({})


def test_a_form_like_container_is_withheld_and_no_allow_list_entry_opens_it():
    """Where it sends to is not knowable from the page."""
    everything = lambda method, url: True
    for el in (_el(formKind="loose", type="button", formTarget=""), _el(formKind="loose", formTarget=""),
               _el(formKind="loose", tag="input", type="button", formTarget="")):
        assert "cannot be told" in structural_form_risk(el, everything)
    assert not structural_form_risk(_el(formKind="loose", tag="input", type="text"))


def test_a_form_whose_own_request_the_allow_list_names_is_not_withheld():
    allowed = lambda method, url: (method, url) == ("POST", "http://app.test/contact")
    assert not structural_form_risk(_el(), allowed)
    assert structural_form_risk(_el(formTarget="POST http://app.test/other"), allowed)       # another endpoint
    assert structural_form_risk(_el(formTarget="PUT http://app.test/contact"), allowed)      # another method
    assert structural_form_risk(_el(formTarget=""), allowed)                                  # target unknown: withheld
    assert structural_form_risk(_el(), None)
    assert "(POST app.test/contact)" in structural_form_risk(_el())              # the entry the operator would write
    assert "(POST app.test/api/items/{id})" in structural_form_risk(_el(formTarget="POST http://app.test/api/items/17"))


# ---------------------------------------------------------------- in a browser
CONTACT = ("<!doctype html><title>Зворотний зв'язок</title><h1>Зворотний зв'язок</h1>"
           "<form method=\"post\" action=\"/contact\"><input name=\"name\"><textarea name=\"msg\"></textarea>"
           "<button type=\"submit\">Надіслати повідомлення</button></form>")
PAGES = {
    "/": ("<!doctype html><title>Головна</title><h1>Головна</h1><a href=\"/contact\">Зворотний зв'язок</a>"
          "<a href=\"/ajax\">Асинхронно</a><a href=\"/beacon\">Маяк</a><a href=\"/search\">Пошук</a>"
          "<a href=\"/read\">Читання</a>"),
    "/contact": CONTACT,
    "/ajax": ("<!doctype html><title>Ajax</title><h1>Ajax</h1><button id=\"b\">Відправити</button><div id=\"o\"></div>"
              "<script>document.getElementById('b').onclick=async()=>{try{await fetch('/api/send?token=" + SECRET +
              "',{method:'POST',body:'pw=" + SECRET + "'});document.getElementById('o').textContent='sent'}"
              "catch(e){document.getElementById('o').textContent='failed'}}</script>"),
    "/beacon": ("<!doctype html><title>Beacon</title><h1>Beacon</h1><button id=\"b\">Сповістити</button>"
                "<script>document.getElementById('b').onclick=()=>navigator.sendBeacon('/api/beacon','x=1')</script>"),
    "/search": ("<!doctype html><title>Пошук</title><h1>Пошук</h1><form action=\"/search\" method=\"get\">"
                "<input name=\"q\"><button type=\"submit\">Знайти</button></form>"),
    "/read": ("<!doctype html><title>Читання</title><h1>Читання</h1><button id=\"b\">Показати</button>"
              "<script>document.getElementById('b').onclick=()=>fetch('/api/read/7',{method:'POST',body:'{}'})</script>"),
}
SEEN: list = []


class _H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, body="{}", ctype="text/html; charset=utf-8"):
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        SEEN.append(("GET", self.path.split("?")[0]))
        path = self.path.split("?")[0]
        if path == "/sw.js":
            return self._send("self.addEventListener('install', e => self.skipWaiting());"
                              "self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));"
                              "self.addEventListener('fetch', e => { if (new URL(e.request.url).pathname === '/sw-probe')"
                              " e.respondWith(fetch('/api/from-sw', {method: 'POST', body: 'x'}).then(() => new Response('ok'))); });",
                              "application/javascript")
        self._send(PAGES.get(path, "<!doctype html><title>x</title><h1>x</h1>"))

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        SEEN.append(("POST", self.path.split("?")[0]))
        self._send("<!doctype html><title>Sent</title><h1>Sent</h1>" if self.path == "/contact" else "{}")


@pytest.fixture(scope="module")
def plain_site():
    pytest.importorskip("playwright.sync_api")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest.fixture()
def site(plain_site):
    """A browser per test: a Playwright left running in this thread would stop `crawl()` from starting its own."""
    sync_api = pytest.importorskip("playwright.sync_api")
    pw = sync_api.sync_playwright().start()
    try:
        browser = pw.chromium.launch()
    except Exception as exc:
        pw.stop()
        pytest.skip(f"Chromium unavailable: {exc}")
    yield browser, plain_site
    browser.close()
    pw.stop()


def _non_get():
    return [e for e in SEEN if e[0] not in ("GET", "HEAD", "OPTIONS")]


TRIGGERS = {"navigation": ("/contact", "form button"), "fetch": ("/ajax", "#b"), "beacon": ("/beacon", "#b")}
EXPECT = {"navigation": ("POST", "/contact"), "fetch": ("POST", "/api/send"), "beacon": ("POST", "/api/beacon")}


@pytest.mark.parametrize("kind", sorted(TRIGGERS))
@pytest.mark.parametrize("injector", [False, True], ids=["plain", "with trace injection"])
def test_zero_non_get_requests_leave_the_browser_and_the_control_shows_the_counter_works(site, kind, injector):
    from flowscout.actions import _capture_trace_context
    from flowscout.trace_propagation import TraceInjector
    browser, base = site
    path, selector = TRIGGERS[kind]

    def run(allow_mutating):
        config = {"allow_mutating": allow_mutating}
        rg = RunGuard(config)
        context = ng.new_context(browser, config, rg)
        page = context.new_page()
        remove = _capture_trace_context(page, TraceInjector(["127.0.0.1"], "run", "step")) if injector else None
        del SEEN[:]
        try:
            page.goto(base + path)
            if kind == "navigation":
                page.fill("input[name=name]", "Іван")
                page.fill("textarea[name=msg]", SECRET)
            page.click(selector)
            page.wait_for_timeout(500)
        finally:
            if remove:
                remove()
            context.close()
        return rg, _non_get()

    guard_run, sent = run(False)
    assert sent == [], f"{kind}: the server received {sent}"
    s = guard_run.summary()
    assert s["blocked_total"] == 1 and s["blocked"][0]["path"] == EXPECT[kind][1] and s["blocked"][0]["method"] == "POST"
    assert SECRET not in json.dumps(s)
    control_run, sent = run(True)
    assert sent == [EXPECT[kind]], f"{kind}: the control must send, or the counter proves nothing"
    assert control_run.summary()["blocked_total"] == 0


def test_a_service_worker_cannot_be_used_to_go_round_the_guard(site):
    """A worker's own requests do not pass a context route. With the guard on the worker is bypassed (Playwright's
    `service_workers: "block"`), so a worker that turns a harmless GET into a POST sends nothing."""
    browser, base = site

    def probe(allow_mutating):
        config = {"allow_mutating": allow_mutating}
        context = ng.new_context(browser, config, RunGuard(config))
        page = context.new_page()
        del SEEN[:]
        page.goto(base + "/")
        # every wait has its own ceiling: with the worker blocked, `ready` may never settle, and `page.evaluate`
        # has no timeout of its own
        page.evaluate("""async () => {
            const within = (p, ms) => Promise.race([p, new Promise(r => setTimeout(() => r('timeout'), ms))]);
            await within(navigator.serviceWorker.register('/sw.js'), 3000);
            await within(navigator.serviceWorker.ready, 3000);
            for (let i = 0; i < 30 && !navigator.serviceWorker.controller; i++) await new Promise(r => setTimeout(r, 100));
            await within(fetch('/sw-probe'), 3000);
        }""")
        page.wait_for_timeout(300)
        context.close()
        return _non_get()
    assert probe(False) == []
    assert probe(True) == [("POST", "/api/from-sw")]            # the control: the worker does send without the guard


def _crawl_config(base, **kw):
    return {"project": "guard", "start_url": base + "/", "allow_mutating": False,
            "limits": {"max_depth": 3, "max_breadth_per_state": 8, "max_states": 12, "max_flows": 30},
            "allowed_domains": ["127.0.0.1"], "semantic_dedup": {"enabled": False}, **kw}


def test_a_crawl_with_allow_mutating_false_sends_nothing_and_says_what_it_withheld_and_blocked(plain_site):
    from flowscout.crawler import crawl
    base = plain_site
    del SEEN[:]
    run = crawl(_crawl_config(base))
    assert _non_get() == [], _non_get()
    withheld = [c for s in run.states.values() for c in s.candidates if c.risk.value == "mutating"]
    assert any("Надіслати" in c.label and "structure" in c.risk_reason for c in withheld)     # layer 2, no English word
    skipped = [s for s in run.skipped_candidates if "Надіслати" in s["label"]]
    assert skipped and "withheld" in skipped[0]["reason"] and "structure" in skipped[0]["reason"]
    labels = [t.action_label for f in run.flows for t in f.transitions]
    assert any("Знайти" in l for l in labels)                                              # the GET search form is explored
    assert any(e[1] == "/search" for e in SEEN)
    blocked = [(t.action_label, t.blocked_requests) for f in run.flows for t in f.transitions if t.blocked_requests]
    assert any("Відправити" in l and b == [{"method": "POST", "host": b[0]["host"], "path": "/api/send", "count": 1}]
               for l, b in blocked)                                                        # layer 1, recorded per step
    summary = run.to_json()["network_guard"]
    assert summary["mode"].startswith("blocking") and summary["blocked_total"] >= 2
    # Failed once under the whole suite (2026-12-27, cause not found): say what the walk did with the missing button.
    assert {b["path"] for b in summary["blocked"]} >= {"/api/send", "/api/beacon", "/api/read/{id}"}, (
        [(x.action_label, x.outcome, x.blocked_requests) for f in run.flows for x in f.transitions],
        [c.message for c in run.checkpoints])
    assert SECRET not in json.dumps(run.to_json())


def test_a_crawl_with_allow_mutating_true_is_not_touched_and_sends(plain_site):
    from flowscout.crawler import crawl
    base = plain_site
    del SEEN[:]
    run = crawl(_crawl_config(base, allow_mutating=True))
    assert ("POST", "/api/send") in _non_get() and run.to_json()["network_guard"]["mode"].startswith("off")
    assert run.to_json()["network_guard"]["blocked_total"] == 0


def test_an_allow_list_entry_opens_one_read_only_post_and_its_count_is_in_the_summary(plain_site):
    from flowscout.crawler import crawl
    base = plain_site
    host = base.split("//")[1]
    del SEEN[:]
    run = crawl(_crawl_config(base, network_guard={"allow": [{"method": "POST", "host": host, "path": "/api/read/{id}"}]}))
    assert set(_non_get()) == {("POST", "/api/read/7")}                                        # that one, nothing else
    allow = run.to_json()["network_guard"]["allow"]
    assert allow[0]["let_through"] == len([e for e in _non_get()]) >= 1


def test_the_allow_list_gives_a_login_like_form_back_and_only_that_one(plain_site):
    """A real POST form is withheld before the click (layer 2) and would be blocked after it (layer 1). Naming its
    request in the allow-list opens it: the button is clicked, the POST reaches the server, the page behind it is a
    flow. Nothing else changes: the fetch, the beacon and the read-only POST stay blocked."""
    from flowscout.crawler import crawl
    base = plain_site
    host = base.split("//")[1]
    del SEEN[:]
    run = crawl(_crawl_config(base, network_guard={"allow": [{"method": "POST", "host": host, "path": "/contact"}]}))
    assert ("POST", "/contact") in _non_get() and {e for e in _non_get()} == {("POST", "/contact")}, (                  # once red with nothing sent: say what became of the step
        [(t.action_label, t.outcome, t.detail, t.located) for f in run.flows for t in f.transitions],
        [(c.kind, c.message, c.detail[:300]) for c in run.checkpoints])
    labels = [t.action_label for f in run.flows for t in f.transitions]
    assert any("Надіслати" in l for l in labels)                                          # the form was submitted
    assert any(s.title == "Sent" for s in run.states.values())                            # and the page behind it reached
    summary = run.to_json()["network_guard"]
    assert summary["allow"][0]["let_through"] == len([e for e in _non_get()])
    assert {b["path"] for b in summary["blocked"]} >= {"/api/send", "/api/beacon", "/api/read/{id}"}
    assert "/contact" not in {b["path"] for b in summary["blocked"]}


def test_a_wildcard_entry_stops_the_crawl_before_any_browser_starts(plain_site):
    from flowscout.crawler import crawl
    base = plain_site
    with pytest.raises(GuardConfigError):
        crawl(_crawl_config(base, network_guard={"allow": [{"method": "POST", "host": "*", "path": "/x"}]}))


def test_the_guard_wraps_a_rerun_context_too(site):
    """`rerun` builds its own scratch run and its own contexts: they come from the one function as well."""
    from flowscout import rerun
    assert rerun.guarded_context is ng.new_context


def test_a_rerun_keeps_the_reference_runs_guard_unless_the_operator_asks_for_the_steps_that_change_data():
    from flowscout.models import RunResult
    from flowscout.rerun import _replay_config
    run = RunResult(project="p", start_url="http://x/", config={"allow_mutating": False, "limits": {}})
    assert ng.blocking(_replay_config(run, 500))                                   # the reference run's setting stands
    assert ng.blocking(_replay_config(run, 500, include_mutating=False))
    assert not ng.blocking(_replay_config(run, 500, include_mutating=True))        # asked for: the guard must not undo it
    assert run.config["allow_mutating"] is False                                   # the reference config is not changed


# ---------------------------------------------------------------- --state-readonly
def _tree(root):
    """Every file under `root` -> its SHA-256 (the whole folder, not only state.json)."""
    import hashlib
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(Path(root).rglob("*")) if p.is_file()}


def _cli_crawl(config_path, out, *flags):
    from flowscout import cli
    cli.main(["crawl", "--config", str(config_path), "--out", str(out), *flags])


def test_state_readonly_compares_with_the_baseline_and_leaves_the_project_folder_byte_for_byte(plain_site, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)                                  # the project folder is ./projects/<slug>
    config = tmp_path / "c.json"
    config.write_text(json.dumps(_crawl_config(plain_site)), encoding="utf-8")
    _cli_crawl(config, tmp_path / "baseline")                    # the baseline run: recorded
    project = tmp_path / "projects" / "guard"
    assert (project / "state.json").is_file()
    (project / "state.json.before-rebase-x").write_text("a kept copy", encoding="utf-8")   # other files of the folder
    (project / "notes.txt").write_text("operator's note", encoding="utf-8")
    before = _tree(project)
    assert len(before) == 3

    _cli_crawl(config, tmp_path / "check", "--state-readonly")
    assert _tree(project) == before                              # every file of the folder, not only state.json
    report = json.loads((tmp_path / "check" / "change_report.json").read_text(encoding="utf-8"))
    assert report["state_recorded"] is False and report["baseline"] is False       # compared, and said not recorded
    assert "summary" in report and (tmp_path / "check" / "flows.json").is_file()

    _cli_crawl(config, tmp_path / "recorded")                    # the control: the same run without the flag writes
    assert _tree(project) != before and _tree(project)["state.json"] != before["state.json"]
    assert json.loads((tmp_path / "recorded" / "change_report.json").read_text(encoding="utf-8"))["state_recorded"] is True


def test_state_readonly_and_no_state_together_are_refused_before_any_browser_starts(plain_site, tmp_path):
    config = tmp_path / "c.json"
    config.write_text(json.dumps(_crawl_config(plain_site)), encoding="utf-8")
    with pytest.raises(SystemExit, match="use one"):
        _cli_crawl(config, tmp_path / "o", "--no-state", "--state-readonly")
    assert not (tmp_path / "o").exists()


# The live-markup check: the real form of amfit's contact page. It has NO method and NO action (by HTML a GET form);
# the site sends it by script, which the stand-in below does as the old runs recorded it: POST to the page's own path.
_SENDS = ("<script>document.querySelector('form').addEventListener('submit', e => { e.preventDefault();"
          " fetch(location.pathname, {method: 'POST', body: new URLSearchParams({x: '1'})}); });</script>")


@pytest.mark.parametrize("allow_mutating", [False, True], ids=["guard on", "control"])
def test_the_real_amfit_contact_form_sends_nothing_with_the_guard_on(plain_site, monkeypatch, allow_mutating):
    from flowscout.crawler import crawl
    markup = (Path(__file__).parent / "fixtures" / "amfit_contact_ua.html").read_text(encoding="utf-8")
    monkeypatch.setitem(PAGES, "/ua/contact", "<!doctype html><meta charset=utf-8><title>c</title>" + markup + _SENDS)
    del SEEN[:]
    cfg = _crawl_config(plain_site, allow_mutating=allow_mutating)
    cfg["start_url"] = plain_site + "/ua/contact"
    run = crawl(cfg)
    if allow_mutating:
        assert ("POST", "/ua/contact") in _non_get()                     # the counter sees this form being sent
        return
    assert _non_get() == [], _non_get()
    summary = run.to_json()["network_guard"]
    send = [c for s in run.states.values() for c in s.candidates if "Надіслати повідомлення" in c.label]
    # layer 2: no method is not a GET form; the button is withheld, so it is never clicked and nothing is blocked
    assert send and all(c.risk.value == "mutating" and "does not say method=get" in c.risk_reason
                        and "/ua/contact" in c.risk_reason for c in send)
    assert not [t for f in run.flows for t in f.transitions if "Надіслати" in t.action_label]
    assert summary["blocked_total"] == 0


# Which form controls layer 2 withholds, read from real markup in a browser.
_KINDS = """<!doctype html><title>k</title>
<form><input name=a><button>no method</button></form>
<form method="get"><input name=b><button>says get</button></form>
<form method="GET"><input name=c><input type=submit value="says GET"></form>
<form method="post"><input name=d><button>says post</button><button type="button">cancel</button></form>
<form method="dialog"><input name=e><button>dialog</button></form>
<form method="got"><input name=f><button>misspelt</button></form>
<form method="get" action="/s"><input name=g><button formmethod="post">get overridden</button></form>
<form><input name=h><button type="button">script button</button></form>
<form><input name=i><input type=button value="script input"></form>
<div><input name=j><button type="button">no form</button></div>
<button>lone button</button>
"""


def test_only_a_form_that_says_get_is_safe(site, monkeypatch):
    from flowscout.actions import discover_candidates
    browser, base = site
    monkeypatch.setitem(PAGES, "/kinds", _KINDS)
    context = browser.new_context()
    page = context.new_page()
    page.goto(base + "/kinds")
    candidates = discover_candidates(page, "127.0.0.1", ["127.0.0.1"], block_forms=True)[0]
    context.close()
    risk = {c.label: c.risk.value for c in candidates}
    assert risk == {"says get": "safe", "says GET": "safe", "cancel": "safe", "lone button": "safe",
                    "no method": "mutating", "says post": "mutating", "dialog": "mutating", "misspelt": "mutating",
                    "get overridden": "mutating", "script button": "mutating", "script input": "mutating",
                    "no form": "mutating"}, risk
