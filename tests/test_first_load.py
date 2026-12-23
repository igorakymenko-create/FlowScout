"""Step 3b: a page is waited for after its first load as after a click. `load` does not wait for fetch: a page that
asks for its content afterwards was read, and clicked, without it."""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout import report
from flowscout.actions import load_and_wait
from flowscout.crawler import _note_load, _run_path
from flowscout.models import Risk, RunResult, Transition

# the list arrives 1.2 s after `load`: longer than the old 200 ms and than the 700 ms quiet window
PAGE = """<!doctype html><body><div id="rows"></div><script>
addEventListener('load', () => fetch('/items').then(r => r.json()).then(list => {
  for (const n of list) document.getElementById('rows').insertAdjacentHTML('beforeend', '<a href="#x">' + n + '</a>');
}));</script></body>"""


class _Late(BaseHTTPRequestHandler):
    delay = 1.2

    def do_GET(self):
        if self.path == "/items":
            time.sleep(self.delay)
            body, kind = json.dumps(["Lamp"]).encode(), "application/json"
        else:
            body, kind = PAGE.encode(), "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def site():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Late)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/"
    server.shutdown()


@pytest.fixture
def browser():
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as pw:
        try:
            found = pw.chromium.launch()
        except Exception:
            pytest.skip("Playwright Chromium is not available")
        yield found
        found.close()


def config(url, **limits):
    return {"start_url": url, "allowed_domains": ["127.0.0.1"],
            "limits": {"api_wait_ms": 8000, "stable_quiet_ms": 700, **limits}}


def links(page):
    return page.evaluate("() => document.querySelectorAll('a').length")


def test_the_load_waits_for_what_the_page_asks_for(browser, site):
    page = browser.new_page()
    settle: dict = {}
    load_and_wait(page, site, config(site), settle=settle)
    assert links(page) == 1 and settle["steps"] == 1 and not settle.get("unsettled")


def test_waiting_turned_off_keeps_the_short_pause(browser, site):
    page = browser.new_page()
    load_and_wait(page, site, config(site, api_wait_ms=0, stable_quiet_ms=0))
    assert links(page) == 0


def test_a_load_that_ends_at_the_ceiling_is_counted_apart_from_steps(browser, site):
    page = browser.new_page()
    settle: dict = {}
    load_and_wait(page, site, config(site, api_wait_ms=300, stable_quiet_ms=300), settle=settle)
    run = RunResult(project="p", start_url=site, config={})
    _note_load(run, {"quiet_ms": 300, "steps": 1})
    _note_load(run, {"quiet_ms": 300, "steps": 1, "unsettled": 1})
    _note_load(run, {})
    assert run.settle == {"quiet_ms": 300, "loads": 2, "loads_unsettled": 1}
    assert "1 of 2 page loads" in report._settle_note(run)


def test_a_replay_reads_the_start_page_and_clicks_on_it_once_it_is_there(browser, site):
    run = RunResult(project="p", start_url=site, config=config(site))
    root = _run_path(browser, run.config, [], run, {})
    assert [c.label for c in root.candidates if "Lamp" in c.label]
    seen = []
    step = Transition(from_fp=root.fp, to_fp=root.fp, action_label='Open "Lamp"', action_norm_signature="lamp",
                      risk=Risk.SAFE, replay_meta=json.dumps({"tag": "a", "text": "Lamp", "textSource": "text"}))
    _run_path(browser, run.config, [step], run, {}, watch_step=lambda phase, page, *a: seen.append(links(page)))
    assert seen[0] == 1
    assert run.settle["loads"] == 2 and "loads_unsettled" not in run.settle


def test_the_session_capture_of_a_rerun_loads_the_same_way(monkeypatch):
    from types import SimpleNamespace

    from flowscout import actions, crawler, rerun
    loaded = []
    monkeypatch.setattr(actions, "load_and_wait", lambda page, url, config, **kw: loaded.append(url))
    monkeypatch.setattr(crawler, "_run_path", lambda *a, **kw: SimpleNamespace(raw_url="https://app.test/x"))
    context = SimpleNamespace(new_page=lambda: None, storage_state=lambda: {}, close=lambda: None)
    monkeypatch.setattr(rerun, "guarded_context", lambda *a, **kw: context)
    monkeypatch.setattr(rerun, "run_guard_for", lambda *a, **kw: None)
    flow = SimpleNamespace(transitions=[])
    results = rerun.real_handoff_runner(None)({"start_url": "https://app.test/"}, [{"capture_session": "s"}],
                                              {1: flow}, 1, {})
    assert results[1]["error"] == "" and loaded == ["https://app.test/"]
