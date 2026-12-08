"""limits.api_wait_ms: the one ceiling of the wait after a step for the requests it started."""
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout.actions import DEFAULT_API_WAIT_MS, MAX_API_WAIT_MS, api_wait_ms_from


def test_the_default_is_the_old_hard_coded_ceiling():
    assert DEFAULT_API_WAIT_MS == 1500
    assert api_wait_ms_from({}) == 1500
    assert api_wait_ms_from({"limits": {}}) == 1500
    assert api_wait_ms_from({"limits": None}) == 1500


@pytest.mark.parametrize("value", [0, 1, 10_000, MAX_API_WAIT_MS])
def test_valid_values_are_taken_as_they_are(value):
    assert api_wait_ms_from({"limits": {"api_wait_ms": value}}) == value


@pytest.mark.parametrize("value", [-1, MAX_API_WAIT_MS + 1, 1.5, "1500", None, True, [1500]])
def test_an_invalid_value_is_an_error_not_a_silent_default(value):
    with pytest.raises(ValueError, match="api_wait_ms"):
        api_wait_ms_from({"limits": {"api_wait_ms": value}})


def test_crawl_refuses_a_bad_value_before_any_browser_starts(monkeypatch):
    import playwright.sync_api as sync_api
    from flowscout.crawler import crawl

    def no_browser():
        raise AssertionError("a browser was started")
    monkeypatch.setattr(sync_api, "sync_playwright", no_browser)
    with pytest.raises(ValueError, match="api_wait_ms"):
        crawl({"project": "x", "start_url": "http://127.0.0.1:1/", "allowed_domains": ["127.0.0.1"],
               "limits": {"max_depth": 1, "max_breadth_per_state": 1, "max_states": 1, "max_flows": 1,
                          "api_wait_ms": -5}})


# --- the real thing: a request that answers after 700 ms -------------------------------------------

SLOW_S = 0.7
PAGE = """<!doctype html><title>Slow</title><body><h1>Slow</h1><button data-test="go">Load</button>
<select data-test="sel"><option value="a">Alpha</option><option value="b">Beta</option></select>
<script>document.querySelector('[data-test=go]').onclick = () => { fetch('/api/slow'); };
document.querySelector('[data-test=sel]').onchange = () => { fetch('/api/slow'); };</script></body>"""
SEED = "<!doctype html><title>Seed</title><h1>Seed</h1><script>fetch('/api/slow')</script>"


class _H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/api/slow":
            time.sleep(SLOW_S)
            body, ctype = b"{}", "application/json"
        elif self.path == "/seed":
            body, ctype = SEED.encode(), "text/html"
        else:
            body, ctype = PAGE.encode(), "text/html"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass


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


# the wait exists in three places of perform_action (a direct navigation, a select, a click):
# each must take the configured ceiling
STEP_KINDS = {"direct navigation": "open url directly", "click": 'click "load"', "select": "select "}


def _calls(app_url, kind, **limits):
    from flowscout.crawler import crawl
    cfg = {"project": "it", "start_url": app_url + "/", "allow_mutating": True, "seed_urls": [app_url + "/seed"],
           "limits": {"max_depth": 2, "max_breadth_per_state": 6, "max_states": 10, "max_flows": 10, **limits},
           "allowed_domains": ["127.0.0.1"], "semantic_dedup": {"enabled": False}, "record_api_calls": True}
    run = crawl(cfg)
    steps = [t for f in run.flows for t in f.transitions if t.action_label.lower().startswith(STEP_KINDS[kind])]
    assert steps, (kind, [t.action_label for f in run.flows for t in f.transitions])
    return [c for t in steps for c in (t.api_calls or [])]


@pytest.mark.parametrize("kind", list(STEP_KINDS))
def test_the_default_waits_long_enough_for_a_700_ms_answer(app_url, kind):
    calls = _calls(app_url, kind)
    assert calls and all(c["status"] == 200 and not c.get("pending") for c in calls), calls


@pytest.mark.parametrize("kind", list(STEP_KINDS))
def test_a_short_ceiling_gives_up_and_the_call_is_recorded_as_pending(app_url, kind):
    calls = _calls(app_url, kind, api_wait_ms=150)
    assert calls and all(c.get("pending") for c in calls), calls


def test_a_longer_ceiling_changes_nothing_when_nothing_is_pending(app_url):
    """A ceiling, not a pause: the same answer, and the wait ends when the call has answered."""
    t0 = time.monotonic()
    calls = _calls(app_url, "click", api_wait_ms=10_000)
    elapsed = time.monotonic() - t0
    assert calls and all(c["status"] == 200 and not c.get("pending") for c in calls)
    assert elapsed < 9 * 6, f"took {elapsed:.1f}s"          # six steps at most, each ends when nothing is pending
