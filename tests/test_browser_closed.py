"""A run whose browser disappears (a CI time limit, the machine out of
memory) must look interrupted, not like an ordinary run with a third of the
data. Found when `timeout N flowscout crawl` left the Python process alive
and its Chromium dead: the report filled with "could not create a browser
context" errors that read like findings."""
import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout import cli, crawler
from flowscout.models import RunResult
from flowscout.report import render_html

PAGE = b"""<!doctype html><title>Home</title><h1>Home</h1>
<a href="/a">Page A</a> <a href="/b">Page B</a> <a href="/c">Page C</a>"""
SUB = b"<!doctype html><title>Sub</title><h1>Sub</h1><a href='/'>Back</a>"


@pytest.fixture(scope="module")
def server():
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright
    try:
        with sync_playwright() as pw:
            pw.chromium.launch().close()
    except Exception:
        pytest.skip("Playwright Chromium is not available")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            body = PAGE if self.path == "/" else SUB
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def _config(host):
    return {"project": "t", "start_url": f"http://{host}/", "allowed_domains": [host],
            "limits": {"max_depth": 2, "max_breadth_per_state": 6, "max_states": 10, "max_flows": 20},
            "semantic_dedup": {"enabled": False}, "record_api_calls": False}


def test_a_crawl_whose_browser_vanishes_stops_and_says_so(server, monkeypatch):
    real = crawler.perform_action
    calls = [0]

    def killing(page, *args, **kwargs):
        calls[0] += 1
        if calls[0] == 3:
            page.context.browser.close()        # what a killed process looks like from here
        return real(page, *args, **kwargs)
    monkeypatch.setattr(crawler, "perform_action", killing)
    run = crawler.crawl(_config(server))
    assert run.run_status.startswith("stopped: the browser closed unexpectedly while replaying")
    assert "flow(s) were recorded before that" in run.run_status
    # no cascade of "could not create a browser context" errors dressed up as findings
    assert run.checkpoints == [], [c.message for c in run.checkpoints]
    assert "replaying" in run.run_status                      # names the step it was in the middle of
    assert run.summary()["run_status"] == run.run_status
    assert run.to_json()["run_status"] == run.run_status


def test_a_crawl_that_finishes_says_nothing_extra(server):
    run = crawler.crawl(_config(server))
    assert run.run_status == "complete"
    assert "run_status" not in run.to_json() and "run_status" not in run.summary()
    assert "did not finish" not in render_html(run)


def test_the_status_survives_a_saved_flows_json_and_heads_the_report():
    run = RunResult(project="t", start_url="http://x/", config={})
    run.run_status = "stopped: the browser closed unexpectedly while replaying 'Open <x>'; 4 flow(s) were recorded before that and the rest of the run did not happen"
    again = RunResult.from_json(json.loads(json.dumps(run.to_json())))
    assert again.run_status == run.run_status
    html = render_html(again)
    assert "This run did not finish." in html and "stopped: the browser closed" in html
    assert html.index("did not finish") < html.index("Run conditions")      # on the first screen, above the conditions


def test_an_interrupted_run_is_neither_compared_nor_remembered_and_exits_nonzero(tmp_path, monkeypatch):
    run = RunResult(project="t", start_url="http://x/", config={})
    run.run_status = "stopped: the browser closed unexpectedly while replaying 'x'; 0 flow(s) were recorded before that and the rest of the run did not happen"

    def boom(*a, **k):
        raise AssertionError("must not be called for an interrupted run")
    monkeypatch.setattr(cli, "detect_changes", boom)
    monkeypatch.setattr(cli.project_state, "record_run", boom)
    args = argparse.Namespace(out=str(tmp_path / "out"), tcms=None, gap_threshold=0.5, no_state=False, state_readonly=False)
    with pytest.raises(SystemExit) as exit_info:
        cli._finish_run(run, args)
    assert exit_info.value.code == 3
    assert (tmp_path / "out" / "report.html").exists() and (tmp_path / "out" / "flows.json").exists()
    assert not (tmp_path / "out" / "change_report.json").exists()


def test_a_handoff_whose_browser_vanishes_stops_and_says_so(server, monkeypatch):
    real = crawler.perform_action

    def killing(page, *args, **kwargs):
        page.context.browser.close()
        return real(page, *args, **kwargs)
    monkeypatch.setattr(crawler, "perform_action", killing)
    cfg = _config(server)
    cfg["handoff"] = {"steps": [{"persona": "default", "seed_url": f"http://{server}/", "action": "Page A"},
                                {"persona": "default", "seed_url": f"http://{server}/", "action": "Page B"}]}
    run = crawler.run_handoff_scenario(cfg)
    assert run.run_status.startswith("stopped: the browser closed unexpectedly")


def test_a_browser_lost_outside_a_replay_still_ends_the_run_cleanly(server, monkeypatch):
    """Not every call goes through _run_path's own failure exits."""
    def dying(browser, *args, **kwargs):
        browser.close()
        raise RuntimeError("Target page, context or browser has been closed")
    monkeypatch.setattr(crawler, "_run_path", dying)
    run = crawler.crawl(_config(server))
    assert run.run_status.startswith("stopped: the browser closed unexpectedly while exploring")
    cfg = _config(server)
    cfg["handoff"] = {"steps": [{"persona": "default", "seed_url": f"http://{server}/", "action": "Page A"}]}
    assert crawler.run_handoff_scenario(cfg).run_status.startswith("stopped:")


def test_an_error_that_is_not_a_lost_browser_is_not_swallowed(server, monkeypatch):
    def failing(browser, *args, **kwargs):
        raise RuntimeError("a real bug")
    monkeypatch.setattr(crawler, "_run_path", failing)
    with pytest.raises(RuntimeError, match="a real bug"):
        crawler.crawl(_config(server))


def test_a_browser_lost_while_creating_the_context_is_a_status_not_a_finding(server, monkeypatch):
    from playwright.sync_api import Browser
    real = Browser.new_context

    def dying(self, *args, **kwargs):
        self.close()
        return real(self, *args, **kwargs)          # raises: the browser is gone
    monkeypatch.setattr(Browser, "new_context", dying)
    run = crawler.crawl(_config(server))
    assert "while creating a browser context" in run.run_status
    assert run.checkpoints == []


def test_closing_a_browser_that_is_already_gone_does_not_replace_the_error():
    class Gone:
        def close(self):
            raise RuntimeError("Target closed")
    crawler._close_quietly(Gone())            # must not raise
