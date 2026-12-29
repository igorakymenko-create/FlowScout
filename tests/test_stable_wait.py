"""The wait after a step includes "the page has stopped changing" (Dec 2026).

Found on private site: after a click on an SPA, `load` has already fired and the route change starts a few hundred
ms later, so the state was sometimes read before it. The window only catches a change that begins INSIDE it
(test_a_change_that_starts_after_the_window_is_not_caught pins that limit down). Needs Chromium; skipped
when it cannot be launched."""
import json
import time

import pytest

from flowscout.actions import (DEFAULT_STABLE_QUIET_MS, _wait_for_api_calls, discover_candidates, note_settle,
                               perform_action, stable_quiet_ms_from)
from flowscout.models import RunResult

BASE = "http://fixture.test"


def _html(body: str, script: str = "") -> str:
    return f"<!doctype html><title>t</title><body><button id=go>Go</button><div id=out></div>{body}<script>{script}</script></body>"


def _page_with(browser, script: str, body: str = "", other: dict | None = None, path: str = "/start"):
    ctx = browser.new_context()
    pages = {"/start": _html(body, script)}
    for k, v in (other or {}).items():
        pages[k] = v
    ctx.route("**/*", lambda route: route.fulfill(
        status=200 if route.request.url.replace(BASE, "").split("?")[0] in pages else 404,
        content_type="text/html", body=pages.get(route.request.url.replace(BASE, "").split("?")[0], "nope")))
    pg = ctx.new_page()
    pg.goto(BASE + path)
    pg.wait_for_load_state("load")
    return pg


@pytest.fixture(scope="module")
def browser():
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright
    pw = sync_playwright().start()
    try:
        b = pw.chromium.launch()
    except Exception:
        pw.stop()
        pytest.skip("Playwright Chromium is not available")
    yield b
    b.close()
    pw.stop()


def _go_meta(pg):
    for c in discover_candidates(pg, "fixture.test", ["fixture.test"])[0]:
        meta = json.loads(c.selector)
        if meta.get("text") == "Go":
            return meta
    raise AssertionError("no Go button")


def _step(pg, stable_ms, ceiling=1500):
    settle: dict = {}
    t = time.monotonic()
    perform_action(pg, _go_meta(pg), {}, api_wait_ms=ceiling, stable_quiet_ms=stable_ms, settle=settle)
    return time.monotonic() - t, settle


ROUTE_AFTER = """document.getElementById('go').onclick = () => setTimeout(() => {{
    history.pushState({{}}, '', '/next'); document.getElementById('out').innerHTML = '<a href="/x">next page</a>';
}}, {delay});"""


def test_without_the_check_a_slow_route_change_is_read_too_early(browser):
    """The control: this is the bug. The click returns, `load` is already there, the route changes 450 ms later."""
    pg = _page_with(browser, ROUTE_AFTER.format(delay=450))
    _step(pg, 0)
    assert pg.url.endswith("/start")


def test_a_route_change_that_starts_inside_the_window_is_waited_for(browser):
    pg = _page_with(browser, ROUTE_AFTER.format(delay=450))
    elapsed, settle = _step(pg, 700)
    assert pg.url.endswith("/next") and "next page" in pg.inner_text("body")
    assert settle == {"quiet_ms": 700, "steps": 1}                      # stable, not at the ceiling
    assert elapsed < 1.5


def test_a_change_that_starts_after_the_window_is_not_caught(browser):
    """The boundary of the method, on record: a change that begins after the window has run out looks like a
    stable page. Not a defect to tune away: the window is chosen from measured delays (ROADMAP)."""
    pg = _page_with(browser, ROUTE_AFTER.format(delay=1000))
    _, settle = _step(pg, 400)
    assert pg.url.endswith("/start")
    assert settle == {"quiet_ms": 400, "steps": 1}


def test_a_delayed_redirect_is_waited_for(browser):
    pg = _page_with(browser, "document.getElementById('go').onclick = () => setTimeout(() => location.replace('/login?next=%2Fa'), 400);",
                    other={"/login": _html("<p>Sign in</p>")})
    _step(pg, 700)
    assert "/login" in pg.url


def test_a_static_page_costs_about_the_window(browser):
    pg = _page_with(browser, "")
    elapsed, settle = _step(pg, 400)
    assert settle == {"quiet_ms": 400, "steps": 1}
    assert 0.35 <= elapsed < 1.2


def test_a_text_ticker_does_not_keep_the_page_unstable(browser):
    """The signature has no text: a clock must not push every step to the ceiling."""
    pg = _page_with(browser, "let n = 0; setInterval(() => { document.getElementById('out').textContent = 'tick '.repeat(1 + (n++ % 7)); }, 40);")
    elapsed, settle = _step(pg, 400)
    assert settle == {"quiet_ms": 400, "steps": 1}
    assert elapsed < 1.2


def test_elements_that_come_and_go_without_being_interactive_do_not_keep_the_page_unstable(browser):
    """What the private site does for 1.4 s after every load (+1, +1, -1 elements in body, nothing interactive): version 1
    counted all elements, 29 % of the steps ended at the ceiling. A limit of the method on record: a page that
    only changes non-interactive elements is not waited for."""
    pg = _page_with(browser, "let n = 0; const o = document.getElementById('out'); setInterval(() => { "
                             "if (n++ % 3 == 2) o.lastChild && o.lastChild.remove(); else o.appendChild(document.createElement('i')); }, 350);")
    elapsed, settle = _step(pg, 400, ceiling=1500)
    assert settle == {"quiet_ms": 400, "steps": 1}
    assert elapsed < 1.2


def test_a_page_that_keeps_getting_new_controls_ends_at_the_ceiling_and_says_which_part(browser):
    pg = _page_with(browser, "setInterval(() => { const b = document.createElement('button'); b.textContent = 'x'; document.getElementById('out').appendChild(b); }, 60);")
    elapsed, settle = _step(pg, 400, ceiling=1200)
    assert settle["unsettled"] == 1 and settle["parts"] == {"interactive": 1}
    assert 1.15 <= elapsed < 1.9


def test_a_title_that_keeps_changing_is_named(browser):
    pg = _page_with(browser, "setInterval(() => { document.title = 'n' + Math.random(); }, 60);")
    _, settle = _step(pg, 400, ceiling=1000)
    assert settle["parts"] == {"title": 1}


def test_a_url_that_keeps_changing_is_named(browser):
    pg = _page_with(browser, "let n = 0; setInterval(() => history.replaceState({}, '', '/start?n=' + (n++)), 60);")
    _, settle = _step(pg, 400, ceiling=1000)
    assert settle["parts"] == {"url": 1}


def test_it_is_one_wait_under_one_ceiling(browser):
    """With calls pending AND a page that never settles the step still ends at the ceiling, not at twice it."""
    class Never:
        def settled(self, _):
            return False

        def give_up(self, age_s):
            pass
    pg = _page_with(browser, "setInterval(() => { const b = document.createElement('button'); document.getElementById('out').appendChild(b); }, 60);")
    t = time.monotonic()
    _wait_for_api_calls(pg, Never(), max_wait_ms=1000, stable_ms=400, also_pending=lambda: 1)
    assert time.monotonic() - t < 1.4


def test_a_step_with_nothing_tracked_still_waits_for_stability(browser):
    """The old early return ("no recorder, no hops: nothing to wait for") must not skip the new condition."""
    pg = _page_with(browser, "")
    t = time.monotonic()
    _wait_for_api_calls(pg, None, max_wait_ms=1500, stable_ms=500)
    assert time.monotonic() - t >= 0.45
    t = time.monotonic()
    _wait_for_api_calls(pg, None, max_wait_ms=1500, stable_ms=0)
    assert time.monotonic() - t < 0.1


def test_a_page_that_cannot_be_read_counts_as_changing():
    class Broken:
        def evaluate(self, *_):
            raise RuntimeError("Execution context was destroyed")

        def wait_for_timeout(self, ms):
            time.sleep(ms / 1000)
    settle: dict = {}
    _wait_for_api_calls(Broken(), None, max_wait_ms=300, stable_ms=100, settle=settle)
    assert settle["unsettled"] == 1 and settle["parts"] == {p: 1 for p in ("url", "title", "interactive")}


# --- configuration, summary -------------------------------------------------------------------------------

def test_the_default_window_is_longer_than_the_measured_slowest_start():
    assert DEFAULT_STABLE_QUIET_MS > 469          # the largest "load -> URL change" delay measured on the private site (72 tries), see ROADMAP


def test_stable_quiet_ms_from_defaults_validates_and_never_exceeds_the_ceiling():
    assert stable_quiet_ms_from({}) == DEFAULT_STABLE_QUIET_MS
    assert stable_quiet_ms_from({"limits": {"stable_quiet_ms": 0}}) == 0
    assert stable_quiet_ms_from({"limits": {"stable_quiet_ms": 400}}) == 400
    # a config from before the setting, with the wait turned off or kept short, keeps running as configured
    assert stable_quiet_ms_from({"limits": {"api_wait_ms": 0}}) == 0
    assert stable_quiet_ms_from({"limits": {"api_wait_ms": 500}}) == 500
    for bad in (-1, 1.5, "300", True, None):
        with pytest.raises(ValueError, match="stable_quiet_ms"):
            stable_quiet_ms_from({"limits": {"stable_quiet_ms": bad}})
    with pytest.raises(ValueError, match="never be seen as stable"):
        stable_quiet_ms_from({"limits": {"api_wait_ms": 1000, "stable_quiet_ms": 1500}})


def test_note_settle_counts_and_roundtrips_through_the_run_file():
    s: dict = {}
    note_settle(s, 700, None)
    note_settle(s, 700, ("url",))
    note_settle(s, 700, ("url", "title"))
    note_settle(None, 700, ("url",))                                   # no summary asked for: nothing happens
    assert s == {"quiet_ms": 700, "steps": 3, "unsettled": 2, "parts": {"url": 2, "title": 1}}
    run = RunResult(project="p", start_url="http://x", config={})
    run.settle = s
    assert RunResult.from_json(json.loads(json.dumps(run.to_json()))).settle == s
    assert "settle" not in RunResult(project="p", start_url="http://x", config={}).to_json()


def test_the_report_says_how_many_steps_did_not_settle_and_which_part():
    from flowscout.report import _settle_note
    run = RunResult(project="p", start_url="http://x", config={})
    assert _settle_note(run) == ""                                      # wait off: nothing to say
    run.settle = {"quiet_ms": 700, "steps": 40}
    assert "every one settled" in _settle_note(run) and "40 steps" in _settle_note(run)
    run.settle = {"quiet_ms": 700, "steps": 40, "unsettled": 3, "parts": {"interactive": 3, "url": 1}}
    note = _settle_note(run)
    assert "3 of 40 steps" in note and "interactive 3, url 1" in note
