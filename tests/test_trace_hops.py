"""Redirect-leak detection from the browser's own Network events (CDP), hop by
hop. Playwright with a route installed sometimes does not report a redirect hop
at all; the browser still sends the headers there."""
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout.trace_propagation import HopWatcher, TraceInjector

APP, EXT = "app.test:80", "ext.test:80"


def sent(rid, url):
    return {"requestId": rid, "request": {"url": url}}


def resp(rid, status):
    return {"requestId": rid, "response": {"status": status}}


def watcher(allowed=(APP,)):
    return HopWatcher(list(allowed))


# --- the pure part ---------------------------------------------------------------------

def test_a_hop_to_a_host_outside_the_app_is_a_leak_even_when_the_chain_comes_back():
    w = watcher()
    w.on_sent(sent("1", f"http://{APP}/api/bounce"))
    w.on_response(resp("1", 302))
    w.on_sent(sent("1", f"http://{EXT}/idp"))              # the header has been to a third party ...
    w.on_response(resp("1", 302))
    w.on_sent(sent("1", f"http://{APP}/api/back"))         # ... and the chain ENDS on the app's own host
    w.on_response(resp("1", 200))
    assert w.leak_hosts({f"http://{APP}/api/bounce"}) == [EXT]


def test_a_redirect_inside_the_app_is_no_leak():
    w = watcher()
    w.on_sent(sent("1", f"http://{APP}/a"))
    w.on_sent(sent("1", f"http://{APP}/b"))
    assert w.leak_hosts({f"http://{APP}/a"}) == []


def test_a_chain_we_did_not_tag_is_not_ours_to_report():
    w = watcher()
    w.on_sent(sent("1", f"http://{APP}/a"))
    w.on_sent(sent("1", f"http://{EXT}/x"))
    assert w.leak_hosts({f"http://{APP}/other"}) == []


def test_the_chain_id_not_the_url_ties_the_hops_together():
    w = watcher()
    w.on_sent(sent("1", f"http://{APP}/a"))
    w.on_sent(sent("2", f"http://{EXT}/unrelated-request"))      # a different request to the same host: no hop of "a"
    assert w.leak_hosts({f"http://{APP}/a"}) == []


def test_pending_until_a_final_answer_a_redirect_answer_is_not_final():
    w = watcher()
    tagged = {f"http://{APP}/a"}
    w.on_sent(sent("1", f"http://{APP}/a"))
    assert w.pending(tagged) == 1
    w.on_response(resp("1", 302))
    assert w.pending(tagged) == 1, "a 302 means the next hop is still to come"
    w.on_sent(sent("1", f"http://{EXT}/x"))
    w.on_response(resp("1", 200))
    assert w.pending(tagged) == 0


def test_a_failed_or_finished_chain_is_not_pending():
    w = watcher()
    tagged = {f"http://{APP}/a"}
    w.on_sent(sent("1", f"http://{APP}/a"))
    w.on_end({"requestId": "1"})
    assert w.pending(tagged) == 0


def test_garbage_events_never_raise():
    w = watcher()
    for fn in (w.on_sent, w.on_response, w.on_end):
        fn({}), fn({"requestId": None}), fn({"requestId": "9", "request": None, "response": None})


# --- finish_hops: what is waited for ---------------------------------------------------------

class FakeRequest:
    def __init__(self, url):
        self.url = url


class FakePage:
    def __init__(self, on_wait=None):
        self.waits, self.on_wait = 0, on_wait

    def wait_for_timeout(self, ms):
        self.waits += 1
        if self.on_wait:
            self.on_wait(self.waits)


def _injector_with(url):
    inj = TraceInjector([APP], "run", "step")
    inj._injected.add(FakeRequest(url))
    return inj


def test_a_redirect_that_comes_while_we_wait_is_caught():
    inj = _injector_with(f"http://{APP}/a")
    w = watcher()
    w.on_sent(sent("1", f"http://{APP}/a"))

    def later(n):
        if n == 2:
            w.on_response(resp("1", 302))
            w.on_sent(sent("1", f"http://{EXT}/x"))
            w.on_response(resp("1", 200))
    inj.finish_hops(w, FakePage(later))
    assert inj.redirect_leak_hosts == [EXT]


def test_nothing_in_flight_costs_no_wait():
    inj = _injector_with(f"http://{APP}/a")
    w = watcher()
    w.on_sent(sent("1", f"http://{APP}/a"))
    w.on_response(resp("1", 200))
    page = FakePage()
    inj.finish_hops(w, page)
    assert page.waits == 0 and inj.redirect_leak_hosts == []


def test_a_request_that_never_answers_costs_at_most_the_cap(monkeypatch):
    import flowscout.trace_propagation as tp
    clock = [0.0]
    monkeypatch.setattr(tp.time, "monotonic", lambda: clock[0])
    inj = _injector_with(f"http://{APP}/a")
    w = watcher()
    w.on_sent(sent("1", f"http://{APP}/a"))
    inj.finish_hops(w, FakePage(lambda n: clock.__setitem__(0, clock[0] + 0.025)), max_ms=2000)
    assert 1.9 <= clock[0] <= 2.1


def test_the_flush_runs_before_the_hosts_are_read():
    inj = _injector_with(f"http://{APP}/a")
    w = watcher()
    w.on_sent(sent("1", f"http://{APP}/a"))
    w.on_response(resp("1", 200))
    inj.finish_hops(w, FakePage(), flush=lambda: w.on_sent(sent("1", f"http://{EXT}/late")))
    assert inj.redirect_leak_hosts == [EXT]


# --- a real browser, Playwright's own request events switched off -------------------------------

PAGE = ("<!doctype html><title>a</title><button id=b>go</button><button id=pop>popup</button><script>"
        "document.getElementById('b').onclick = async () => { try { await fetch('/api/bounce'); } catch (e) {} };"
        "document.getElementById('pop').onclick = () => { window.open('/popup'); };</script>")
POPUP = ("<!doctype html><title>p</title><h1>sign in</h1><script>"
         "setTimeout(async () => { try { await fetch('/api/bounce'); } catch (e) {} }, 300);</script>")
PORTS, SEEN = {}, []


def _handler(name):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, body="", code=200, extra=None):
            self.send_response(code)
            self.send_header("Content-Type", "text/html")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "*")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body.encode())

        def do_OPTIONS(self):
            self._send(code=204)

        def do_GET(self):
            SEEN.append((name, self.path, self.headers.get("traceparent")))
            if name == "app" and self.path == "/":
                self._send(PAGE)
            elif name == "app" and self.path == "/popup":
                self._send(POPUP)
            elif name == "app" and self.path == "/api/bounce":          # out to a third party ...
                self._send(code=302, extra={"Location": f"http://127.0.0.1:{PORTS['ext']}/idp"})
            elif name == "ext" and self.path == "/idp":                 # ... and straight back to the app
                self._send(code=302, extra={"Location": f"http://127.0.0.1:{PORTS['app']}/api/back"})
            else:
                self._send("{}")
    return H


@pytest.fixture(scope="module")
def servers():
    pytest.importorskip("playwright.sync_api")
    started = []
    for name in ("app", "ext"):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), _handler(name))
        PORTS[name] = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        started.append(srv)
    yield PORTS
    for srv in started:
        srv.shutdown()


@pytest.fixture
def page(servers):
    from playwright.sync_api import sync_playwright
    pw = sync_playwright().start()
    try:
        # Local Network Access would block loopback -> loopback hops before anything is sent
        browser = pw.chromium.launch(args=["--disable-features=LocalNetworkAccessChecks,BlockInsecurePrivateNetworkRequests"])
    except Exception as exc:
        pw.stop()
        pytest.skip(f"Chromium unavailable: {exc}")
    try:
        yield browser.new_context().new_page()
    finally:
        browser.close()
        pw.stop()


def test_a_chain_that_leaves_and_returns_is_caught_from_the_browsers_own_events(page, servers):
    from flowscout.actions import _capture_trace_context
    SEEN.clear()
    injector = TraceInjector([f"127.0.0.1:{servers['app']}"], "run1", "step1")
    remove = _capture_trace_context(page, injector)
    page.context.remove_listener("request", injector.on_request)       # Playwright's own events: switched OFF
    page.goto(f"http://127.0.0.1:{servers['app']}/")
    page.click("#b")
    page.wait_for_timeout(300)
    remove()
    assert [e for e in SEEN if e[0] == "ext" and e[1] == "/idp" and e[2]], ("the header really went to the third party", SEEN)
    assert injector.redirect_leak_hosts == [f"127.0.0.1:{servers['ext']}"]


def test_a_redirect_that_answers_after_the_click_returned_is_still_caught(page, servers):
    """The hop is still ahead when the click returns: the step's one wait holds for it."""
    from flowscout.actions import _capture_trace_context, _wait_for_api_calls
    SEEN.clear()
    injector = TraceInjector([f"127.0.0.1:{servers['app']}"], "run1", "step1")
    remove = _capture_trace_context(page, injector)
    page.context.remove_listener("request", injector.on_request)
    page.goto(f"http://127.0.0.1:{servers['app']}/")
    page.click("#b")                                   # no wait for the chain: it is in flight
    for _ in range(400):
        # only until the request has left the page: on a loaded machine the click returns before it has, and a wait
        # that finds nothing tagged yet ends at once (seen once, under the full suite)
        if any(url.endswith("/api/bounce") for url in injector.tagged_urls()):
            break
        page.wait_for_timeout(5)
    _wait_for_api_calls(page, None, also_pending=remove.pending)
    remove()
    assert injector.redirect_leak_hosts == [f"127.0.0.1:{servers['ext']}"]


def test_a_popup_is_watched_too(page, servers):
    """A sign-in window opened by the click: its requests are tagged by the context-level
    route, and its redirect hops are read from the popup's own CDP session."""
    from flowscout.actions import _capture_trace_context, _wait_for_api_calls
    SEEN.clear()
    injector = TraceInjector([f"127.0.0.1:{servers['app']}"], "run1", "step1")
    remove = _capture_trace_context(page, injector)
    page.context.remove_listener("request", injector.on_request)
    page.goto(f"http://127.0.0.1:{servers['app']}/")
    with page.expect_popup() as popup_info:
        page.click("#pop")
    popup_info.value.wait_for_load_state("load")
    _wait_for_api_calls(page, None, also_pending=remove.pending)
    page.wait_for_timeout(600)                         # the popup fires its fetch a little after load
    _wait_for_api_calls(page, None, also_pending=remove.pending)
    remove()
    assert [e for e in SEEN if e[0] == "ext" and e[1] == "/idp" and e[2]], ("the popup's header went out", SEEN)
    assert injector.redirect_leak_hosts == [f"127.0.0.1:{servers['ext']}"]


def test_the_sessions_are_all_let_go_and_no_listener_stays(page, servers):
    from flowscout.actions import _capture_trace_context
    injector = TraceInjector([f"127.0.0.1:{servers['app']}"], "run1", "step1")
    ctx = page.context
    events = ("page", "request", "requestfinished", "requestfailed")
    before = {ev: len(ctx._impl_obj.listeners(ev)) for ev in events}
    remove = _capture_trace_context(page, injector)
    assert len(ctx._impl_obj.listeners("page")) == before["page"] + 1          # (the check is not vacuous)
    remove()
    after = {ev: len(ctx._impl_obj.listeners(ev)) for ev in events}
    assert before == after


# --- one wait, one ceiling ----------------------------------------------------------------------

def test_the_call_wait_and_the_hop_wait_share_one_ceiling():
    """A recorder that never settles AND a hop that never answers: the step waits max_wait_ms
    once, not once for each."""
    import flowscout.actions as actions
    clock = [0.0]

    class Never:
        def settled(self, quiet):
            return False

        def give_up(self, age_s):
            pass

    class Page_:
        def wait_for_timeout(self, ms):
            clock[0] += ms / 1000
    real = actions.time.monotonic
    actions.time.monotonic = lambda: clock[0]
    try:
        actions._wait_for_api_calls(Page_(), Never(), max_wait_ms=1500, also_pending=lambda: 1)
    finally:
        actions.time.monotonic = real
    assert 1.5 <= clock[0] <= 1.6


def test_either_alone_ends_the_wait_when_it_is_settled():
    import flowscout.actions as actions

    class Settled:
        def settled(self, quiet):
            return True

    class Boom:
        def wait_for_timeout(self, ms):
            raise AssertionError("nothing to wait for")
    actions._wait_for_api_calls(Boom(), Settled(), also_pending=lambda: 0)
    actions._wait_for_api_calls(Boom(), None, also_pending=lambda: 0)
    actions._wait_for_api_calls(Boom(), None, also_pending=None)


def test_a_pending_hop_alone_holds_the_wait_until_it_answers():
    import flowscout.actions as actions
    left = [3]

    class Page_:
        def wait_for_timeout(self, ms):
            left[0] -= 1
    actions._wait_for_api_calls(Page_(), None, also_pending=lambda: left[0] if left[0] > 0 else 0)
    assert left[0] == 0


def test_the_same_request_id_in_two_sessions_is_two_chains():
    w = watcher()
    w.on_sent(sent("7", f"http://{APP}/a"), 0)
    w.on_sent(sent("7", f"http://{EXT}/x"), 1)                   # another page happened to use the same id
    assert w.leak_hosts({f"http://{APP}/a"}) == []
    w.on_sent(sent("7", f"http://{EXT}/y"), 0)
    assert w.leak_hosts({f"http://{APP}/a"}) == [EXT]


def test_every_cdp_session_opened_is_detached_at_the_end(page, servers):
    """Including a popup's: a session left attached would keep Network events flowing."""
    from flowscout.actions import _capture_trace_context
    ctx = page.context
    opened, detached = [], []
    real_new = ctx.new_cdp_session

    def tracking(pg):
        session = real_new(pg)
        real_detach = session.detach
        session.detach = lambda: (detached.append(session), real_detach())[1]
        opened.append(session)
        return session
    ctx.new_cdp_session = tracking
    try:
        injector = TraceInjector([f"127.0.0.1:{servers['app']}"], "run1", "step1")
        remove = _capture_trace_context(page, injector)
        page.goto(f"http://127.0.0.1:{servers['app']}/")
        with page.expect_popup() as pop:
            page.click("#pop")
        pop.value.wait_for_load_state("load")
        remove()
    finally:
        ctx.new_cdp_session = real_new
    assert len(opened) == 2 and detached == opened, "the tab's and the popup's session are both let go"
