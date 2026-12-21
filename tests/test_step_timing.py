"""Step timing: each executed step is timed from the click until the page stops changing, the report lists the
slowest ones and says where the run's time went (Dec 2026). Needs a Playwright Chromium; skipped without one."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout import timing
from flowscout.crawler import crawl
from flowscout.models import RunResult, Transition, Risk
from flowscout.report import render_html

# The slow button blocks the page for half a second inside its own click handler: the click cannot return earlier.
_HOME = ('<button onclick="const t=Date.now();while(Date.now()-t<500){};document.body.insertAdjacentHTML('
         "'beforeend','<a href=/after>After</a>')\">Slow</button> <a href=\"/fast\">Fast</a>")


class _Site(BaseHTTPRequestHandler):
    def do_GET(self):
        body = _HOME if self.path == "/" else "<p>end</p>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(f"<!doctype html><title>t</title>{body}".encode())

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def run():
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright
    try:
        with sync_playwright() as pw:
            pw.chromium.launch().close()
    except Exception:
        pytest.skip("Playwright Chromium is not available")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield crawl({"project": "timing", "start_url": f"http://127.0.0.1:{server.server_address[1]}/",
                     "allowed_domains": ["127.0.0.1"], "semantic_dedup": {"enabled": False},
                     "limits": {"max_depth": 2, "max_breadth_per_state": 5, "max_states": 20, "max_flows": 20}})
    finally:
        server.shutdown()


def _row(run, name):
    """The row of this button on the START page. The button is still there on the page the "Slow" click leads to, so
    the table holds a second row with the same label (another state). Rows are ordered slowest first, and the two
    "Slow" rows take about the same time, so picking by label alone picked either one."""
    start = run.flows[0].transitions[0].from_fp
    (row,) = [r for r in run.timing["steps"] if f'"{name}"' in r["label"] and r["state_fp"] == start]
    return row


def test_the_slow_step_is_first_and_carries_its_time(run):
    rows = run.timing["steps"]
    assert '"Slow"' in rows[0]["label"]
    # both carry the quiet window (700 ms by default); the slow one carries its handler's 500 ms on top
    assert rows[0]["max_ms"] >= 1200 and rows[0]["max_ms"] >= _row(run, "Fast")["max_ms"] + 300
    assert rows[0]["failed"] == 0


def test_a_replayed_step_is_counted_each_time_it_runs(run):
    slow = _row(run, "Slow")
    # once as its own trial, again on the way to the link it reveals
    assert slow["runs"] >= 2 and slow["total_ms"] >= 500 * slow["runs"]


def test_the_same_label_on_two_pages_is_two_rows_and_the_start_page_row_does_not_depend_on_their_order(run):
    rows = run.timing["steps"]
    slow = [r for r in rows if '"Slow"' in r["label"]]
    assert len(slow) == 2 and len({r["state_fp"] for r in slow}) == 2
    before = _row(run, "Slow")
    run.timing["steps"] = rows[::-1]
    try:
        assert _row(run, "Slow") is before and before["runs"] >= 2
    finally:
        run.timing["steps"] = rows


def test_each_clicked_transition_has_its_time(run):
    steps = [t for f in run.flows for t in f.transitions]
    assert steps and all(t.ms is not None for t in steps)
    assert max(t.ms for t in steps if '"Slow"' in t.action_label) >= 500


def test_the_totals_add_up(run):
    t = run.timing
    assert t["loads"] >= 1 and t["reads"] >= 1
    assert t["steps_run"] == sum(r["runs"] for r in t["steps"])
    assert t["load_ms"] >= 200 and t["read_ms"] > 0
    assert t["step_ms"] >= sum(r["total_ms"] for r in t["steps"])          # a step's attempt holds its click
    assert t["total_ms"] >= t["load_ms"] + t["step_ms"] + t["read_ms"]
    assert run.timing_on is False


def test_it_survives_flows_json_and_is_in_the_report(run):
    again = RunResult.from_json(json.loads(json.dumps(run.to_json())))
    assert again.timing == run.timing and again.flows[0].transitions[0].ms == run.flows[0].transitions[0].ms
    page = render_html(again)
    assert "Slowest steps" in page and "start page loads" in page and "700 ms in which" in page
    table = page[page.index("Slowest steps"):page.index("<h2>Checkpoints")]
    assert table.index("&quot;Slow&quot;") < table.index("&quot;Fast&quot;")


def test_a_run_without_timing_has_no_section():
    run = RunResult(project="p", start_url="http://x/", config={})
    assert "Slowest steps" not in render_html(run) and "timing" not in run.to_json()


def _step():
    return Transition(from_fp="s", to_fp=None, action_label="Fill form (user: typed-value)",
                      action_norm_signature="click:x", risk=Risk.SAFE)


def test_nothing_is_collected_outside_a_crawl():
    run = RunResult(project="p", start_url="http://x/", config={})
    timing.step(run, _step(), {"tag": "a", "text": "Go"}, 0.0, 5)
    timing.add(run, "load_ms", "loads", 0.0)
    assert run.timing == {}


def test_a_failed_step_takes_its_whole_attempt_and_no_filled_values(monkeypatch):
    run = RunResult(project="p", start_url="http://x/", config={})
    now = [10.0]
    monkeypatch.setattr(timing.time, "monotonic", lambda: now[0])
    timing.start(run)
    began = now[0]
    now[0] += 8.0
    timing.step(run, _step(), {"tag": "a", "text": "Go"}, began, None, failed=True)
    timing.step(run, _step(), {"tag": "a", "text": "Go"}, began, 40)
    timing.finish(run, began)
    (row,) = run.timing["steps"]
    assert (row["runs"], row["failed"], row["max_ms"], row["total_ms"]) == (2, 1, 8000, 8040)
    assert "typed-value" not in json.dumps(run.timing)


def test_a_finished_table_is_not_changed_afterwards():
    """A resume or a replay of a saved run goes through the same step code."""
    run = RunResult(project="p", start_url="http://x/", config={})
    timing.start(run)
    timing.step(run, _step(), {"tag": "a", "text": "Go"}, timing.time.monotonic(), 40)
    timing.finish(run, timing.time.monotonic())
    before = json.dumps(run.timing)
    timing.step(run, _step(), {"tag": "a", "text": "Go"}, timing.time.monotonic(), 90000)
    timing.add(run, "read_ms", "reads", 0.0)
    assert json.dumps(run.timing) == before
