"""One config, run from the web UI and from the command line, writes the same record. The verification round is made
by the command line and cannot say anything about the web's way of running; this test does."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout import cli
from flowscout.models import ChangeReport
from flowscout.web import assemble, runs

PAGE = b"""<!doctype html><title>shop</title><h1>Shop</h1>
<a href="/about">About</a> <button onclick="document.body.insertAdjacentHTML('beforeend','<p>added</p>')">Add</button>"""
ABOUT = b"""<!doctype html><title>about</title><h1>About</h1><a href="/">Home</a>"""


@pytest.fixture(scope="module")
def address():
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
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(ABOUT if self.path == "/about" else PAGE)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/"
    srv.shutdown()


def config_for(address):
    return {"project": "same-record", "start_url": address, "allow_mutating": True, "credentials": {},
            "limits": {"max_depth": 5, "max_breadth_per_state": 4, "max_states": 20, "max_flows": 30},
            "allowed_domains": [address.split("//")[1].rstrip("/")]}


def by_command_line(folder, config, monkeypatch):
    folder.mkdir()
    monkeypatch.chdir(folder)
    (folder / "config.json").write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["flowscout", "crawl", "--config", "config.json", "--out", "out"])
    try:
        cli.main()
    except SystemExit as done:
        assert done.code in (None, 0, 3), done.code
    return folder / "out"


def by_web(folder, config, monkeypatch):
    folder.mkdir()
    monkeypatch.chdir(folder)
    run_id = assemble.start_run(dict(config))
    for _ in range(600):
        status = runs.get_run_status(run_id)
        if status["status"] != "running":
            break
        time.sleep(0.2)
    assert status["status"] == "done", status
    return folder / "runs" / run_id


def record(folder):
    """The project's state without what differs between any two runs: the run's name and the moment."""
    path = folder / "projects" / "same-record" / "state.json"
    if not path.exists():
        return None
    state = json.loads(path.read_text(encoding="utf-8"))
    for flow in state["flows"].values():
        for key in ("first_seen_run", "last_seen_run", "first_seen_at", "last_seen_at"):
            flow.pop(key, None)
    return state


def test_both_ways_write_the_same_record(address, tmp_path, monkeypatch):
    config = config_for(address)
    out_cli = by_command_line(tmp_path / "cli", config, monkeypatch)
    out_web = by_web(tmp_path / "web", config, monkeypatch)
    a, b = record(tmp_path / "cli"), record(tmp_path / "web")
    assert a and a["flows"]
    assert set(a) == set(b) and {k for k in a if a[k] != b[k]} == set(), [(k, a[k], b[k]) for k in a if a[k] != b[k]]
    flows = [json.loads((out / "flows.json").read_text(encoding="utf-8")) for out in (out_cli, out_web)]
    assert flows[0]["built_by"] == flows[1]["built_by"]


def test_a_run_that_was_not_compared_is_recorded_by_neither(address, tmp_path, monkeypatch):
    """A run in another primary locale, or one that never reached the application, must not enter the baseline."""
    refused = lambda run, gap=None: ChangeReport(project=run.project, baseline=False, not_compared="another locale")
    monkeypatch.setattr(cli, "detect_changes", refused)
    monkeypatch.setattr(assemble, "detect_changes", refused)
    config = config_for(address)
    by_command_line(tmp_path / "cli", config, monkeypatch)
    by_web(tmp_path / "web", config, monkeypatch)
    assert record(tmp_path / "cli") is None and record(tmp_path / "web") is None


def test_a_threshold_that_is_not_a_number_is_refused_before_any_run(monkeypatch):
    started = []
    monkeypatch.setattr(assemble, "start_run", lambda *a, **k: started.append(a) or "r1")
    with pytest.raises(ValueError, match="gap_threshold"):
        assemble.create_run({"start_url": "http://x.test/"}, gap_threshold="high")
    assert not started
