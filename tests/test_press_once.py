"""A press is sent once, however long the answer takes; what covers a button for a moment is still waited out."""
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from playwright.sync_api import sync_playwright

from flowscout.actions import _press_once

FORM = "<form method=post action=/pay><button id=pay>Pay</button></form><a id=go href=/slow>go</a>"


@contextmanager
def _slow_server(posts: list, seconds: float):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _answer(self, body):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body.encode())

        def do_GET(self):
            if self.path == "/":
                return self._answer(FORM)
            time.sleep(seconds)
            self._answer("<h1>arrived</h1>")

        def do_POST(self):
            posts.append(self.path)
            time.sleep(seconds)
            self._answer(FORM)          # the same button again: a repeated press would find it

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/"
    finally:
        server.shutdown()


def test_a_slow_answer_is_not_pressed_for_twice():
    posts: list = []
    with _slow_server(posts, 2.5) as start, sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        page.goto(start)
        _press_once(page.locator("#pay"), 8000)
        page.wait_for_timeout(1000)
        page.goto(start)
        _press_once(page.locator("#go"), 8000)
        assert page.inner_text("h1") == "arrived"       # the press waited for where it leads
        browser.close()
    assert posts == ["/pay"]


def test_a_button_covered_for_a_moment_is_pressed_once_when_it_is_free():
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        page.set_content("<button id=b onclick='window.n=(window.n||0)+1'>x</button>"
                         "<div id=c style='position:fixed;inset:0'></div>"
                         "<script>setTimeout(()=>document.getElementById('c').remove(), 2000)</script>")
        _press_once(page.locator("#b"), 8000)
        assert page.evaluate("window.n") == 1
        browser.close()
