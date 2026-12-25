"""One wait rule: every load and every step, replayed or final, waits for the requests it started and for a quiet page."""
import ast
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from flowscout.actions import Waits, load_and_wait, perform_action
from flowscout.api_calls import ApiCallRecorder
from flowscout.crawler import crawl
from flowscout.models import RunResult

SLOW_S = 1.5


class _Site(BaseHTTPRequestHandler):
    """/item draws its size list only when /api/item has answered, which takes SLOW_S; /api/hang never answers in
    time."""

    def do_GET(self):
        kind, body = "text/html", "<p>end</p>"
        if self.path == "/":
            body = "<a href='/item'>item</a>"
        elif self.path == "/item":
            body = ("<div id='d'>loading</div><script>fetch('/api/item').then(r=>r.text()).then(()=>{document"
                    ".getElementById('d').innerHTML=\"<select id='size'><option value='s'>S</option><option value='m'>M"
                    "</option><option value='l'>L</option></select>\"})</script>")
        elif self.path == "/hang":
            body = "<p>hang</p><script>fetch('/api/hang/123')</script>"
        elif self.path.startswith("/api/"):
            time.sleep(4 if "hang" in self.path else SLOW_S)
            kind, body = "application/json", "{}"
        data = (body if kind != "text/html" else f"<!doctype html><title>t</title>{body}").encode()
        try:
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.end_headers()
            self.wfile.write(data)
        except OSError:
            pass

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def base():
    pytest.importorskip("playwright.sync_api")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest.fixture
def page():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch()
        yield browser.new_page()
        browser.close()


def config(base, **limits):
    return {"project": "w", "start_url": base + "/", "allowed_domains": ["127.0.0.1"],
            "semantic_dedup": {"enabled": False},
            "limits": {"max_depth": 2, "max_breadth_per_state": 8, "max_states": 10, "max_flows": 20,
                       "stable_quiet_ms": 200, "api_wait_ms": 6000, **limits}}


def run_of(base):
    return RunResult(project="w", start_url=base + "/", config={})


def click_item(page, base, waits):
    load_and_wait(page, base + "/", config(base))
    return perform_action(page, {"tag": "a", "text": "item", "href": "/item", "role": "link"}, {}, waits=waits,
                          stable_quiet_ms=200)


def test_a_step_that_records_nothing_still_waits_for_its_request(page, base):
    outcome = click_item(page, base, Waits(config(base), run_of(base)))
    assert page.locator("select").count() == 1 and outcome.api_calls is None      # waited for, not recorded


def test_without_the_rule_the_same_step_reads_too_early(page, base):
    click_item(page, base, None)
    assert page.locator("select").count() == 0


def test_a_replay_finds_what_a_slow_answer_draws(base):
    run = crawl(config(base))
    picks = [t for f in run.flows for t in f.transitions if t.action_label.startswith("Select")]
    errors = [c.message for c in run.checkpoints if c.kind == "error"]        # a failed replay step says it here
    assert picks and not errors, errors


def test_a_request_that_reached_the_ceiling_is_not_waited_for_again(page, base):
    cfg = config(base, api_wait_ms=2000)
    run = run_of(base)

    def load():
        began = time.monotonic()
        load_and_wait(page, base + "/hang", cfg, run=run)
        return time.monotonic() - began

    first = load()
    assert first >= 2 and run.unwaited == [{"method": "GET", "path": "/api/hang/{id}"}]
    assert load() < 1.5 and len(run.unwaited) == 1
    assert RunResult.from_json(run.to_json()).unwaited == run.unwaited and "unwaited" not in run_of(base).to_json()
    from flowscout.report import render_html
    assert "Not waited for after the first time" in render_html(run) and "/api/hang/{id}" in render_html(run)


def test_only_a_request_that_was_there_for_half_the_wait_is_blamed():
    now = [0.0]
    class Request:
        resource_type, method, failure = "fetch", "GET", None
        def __init__(self, path):
            self.url = "http://x.test" + path
    unwaited = []
    recorder = ApiCallRecorder(["x.test"], clock=lambda: now[0], unwaited=unwaited)
    recorder.on_request(Request("/old"))
    now[0] = 9.0
    recorder.on_request(Request("/young"))
    now[0] = 10.0
    recorder.give_up(5.0)
    assert unwaited == [{"method": "GET", "path": "/old"}]
    again = ApiCallRecorder(["x.test"], clock=lambda: now[0], unwaited=unwaited)
    again.on_request(Request("/old"))
    assert again.settled(0.3)
    normal = Request("/quick")                            # beside one that is waited for, it still does not hold
    again.on_request(normal)
    assert not again.settled(0.3)
    response = type("Response", (), {"request": normal, "status": 200, "headers": {}})()
    again.on_response(response)
    now[0] += 1
    assert again.settled(0.3)


def test_every_walk_of_a_site_passes_the_rule():
    """A new caller of perform_action or load_and_wait that leaves the rule out reads a page too early."""
    missing = []
    for path in (Path(__file__).parent.parent / "flowscout").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                wanted = {"perform_action": "waits", "load_and_wait": "run"}.get(node.func.id)
                if wanted and wanted not in {k.arg for k in node.keywords}:
                    missing.append(f"{path.name}:{node.lineno} {node.func.id} without {wanted}=")
    assert not missing
