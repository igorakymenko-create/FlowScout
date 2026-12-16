"""A crawl keeps and reports that it focused an off-screen element before clicking it (see
test_action_failures.py). On its own: a crawl starts its own Playwright. Skipped without a Chromium."""
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout.crawler import crawl
from flowscout.report import render_html
from tests.test_action_failures import OFF_SCREEN


def _chromium_or_skip():
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright
    try:
        with sync_playwright() as pw:
            pw.chromium.launch().close()
    except Exception:
        pytest.skip("Playwright Chromium is not available")


class _Site(BaseHTTPRequestHandler):
    def do_GET(self):
        body = OFF_SCREEN.replace('href="#main"', 'href="/next"')      # a same-page anchor that changes nothing makes no flow
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *a):
        pass


def test_a_crawl_records_and_reports_that_it_focused_first():
    _chromium_or_skip()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/"
        run = crawl({"project": "skip", "start_url": url, "allowed_domains": ["127.0.0.1"],
                     "limits": {"max_depth": 1, "max_breadth_per_state": 10, "max_states": 6, "max_flows": 20,
                                "action_timeout_ms": 3000}})
    finally:
        server.shutdown()
    steps = {t.action_label: t for f in run.flows for t in f.transitions}
    # (the fixed link parked above the window is not listed by discovery at all)
    by_name = {label.split('"')[1]: t for label, t in steps.items()}
    for name in ("Jump left", "Jump above"):
        assert by_name[name].outcome != "error" and by_name[name].focused_first
    assert by_name["Never shown"].outcome == "error"
    assert not by_name["Pinned"].focused_first and not by_name["Far below"].focused_first
    assert "off-screen until focused" in render_html(run)
