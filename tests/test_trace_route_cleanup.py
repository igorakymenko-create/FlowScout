"""A route that outlives its action would switch off the HTTP cache and CORS
preflight for everything after it, and keep tagging requests. These tests
pin that perform_action leaves ZERO routes on the context on every path,
including when the action raises. Real Chromium; skipped if unavailable."""
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout.actions import _capture_trace_context, perform_action
from flowscout.trace_propagation import TraceInjector

SEEN = []


class _H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        SEEN.append((self.path, self.headers.get("traceparent")))
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"<!doctype html><title>x</title><h1>x</h1>")


@pytest.fixture(scope="module")
def page_and_url():
    sync_api = pytest.importorskip("playwright.sync_api")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    pw = sync_api.sync_playwright().start()
    try:
        browser = pw.chromium.launch()
    except Exception as exc:
        pw.stop()
        srv.shutdown()
        pytest.skip(f"Chromium unavailable: {exc}")
    page = browser.new_context().new_page()
    page.goto(f"http://127.0.0.1:{srv.server_address[1]}/")      # no test relies on an earlier one having opened a page
    yield page, f"http://127.0.0.1:{srv.server_address[1]}"
    browser.close()
    pw.stop()
    srv.shutdown()


def _routes(page):
    routes = getattr(getattr(page.context, "_impl_obj", None), "_routes", None)
    if routes is None:                              # Playwright internals changed: don't fake a leak
        pytest.skip("cannot count context routes on this Playwright version")
    return len(routes)


def _injector():
    return TraceInjector(["127.0.0.1"], "run", "step")


def test_a_failing_action_leaves_no_route_behind(page_and_url):
    page, url = page_and_url
    assert _routes(page) == 0
    with pytest.raises(Exception):      # nothing listens on port 1 -> goto raises inside the action
        perform_action(page, {"tag": "direct-nav", "href": "http://127.0.0.1:1/"}, {},
                       timeout_ms=3000, trace_injector=_injector())
    assert _routes(page) == 0
    SEEN.clear()
    page.goto(url + "/after")           # later traffic: untagged, as if propagation had never run
    assert SEEN and SEEN[-1][1] is None


def test_a_successful_action_leaves_no_route_behind(page_and_url):
    page, url = page_and_url
    perform_action(page, {"tag": "direct-nav", "href": url + "/ok"}, {}, timeout_ms=3000,
                   trace_injector=_injector())
    assert _routes(page) == 0


def test_a_registration_that_fails_half_way_takes_the_route_back_out(page_and_url):
    page, _ = page_and_url
    context = page.context
    real_on = context.on

    def boom(*a, **k):
        raise RuntimeError("listener registration failed")
    context.on = boom
    try:
        with pytest.raises(RuntimeError):
            _capture_trace_context(page, _injector())
    finally:
        context.on = real_on
    assert _routes(page) == 0


def test_a_registration_failing_inside_perform_action_cleans_up_everything_before_it(page_and_url):
    """The trace registration raises AFTER the api listeners were attached:
    perform_action's finally must still remove those, and the route."""
    from flowscout.api_calls import ApiCallRecorder
    page, url = page_and_url
    recorder = ApiCallRecorder(["127.0.0.1"])
    context = page.context
    real_on = context.on
    def only_request_fails(event, *a, **k):     # _capture_new_page registers "page" first: let that through
        if event == "request":
            raise RuntimeError("no listener")
        return real_on(event, *a, **k)
    context.on = only_request_fails
    try:
        with pytest.raises(RuntimeError, match="no listener"):
            perform_action(page, {"tag": "direct-nav", "href": url + "/x"}, {}, timeout_ms=3000,
                           api_recorder=recorder, trace_injector=_injector())
    finally:
        context.on = real_on
    assert _routes(page) == 0
    page.evaluate("fetch('/z')")                 # an XHR after the action: a stale listener would record it
    page.wait_for_timeout(300)
    assert recorder.result()[0] == []
