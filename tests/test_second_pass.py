"""limits.second_pass: after the walk, each control the breadth limit cut and nobody clicked is tried once, and
what is still left is listed with the reason (Dec 2026). Needs a Playwright Chromium; skipped without one."""
import json
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout import cli
from flowscout.crawler import crawl, second_pass_from
from flowscout.models import FlowStatus, RunResult
from flowscout.report import render_html


def _links(*names):
    return " ".join(f'<a href="/{name.lower()}">{name}</a>' for name in names)


class _Site(BaseHTTPRequestHandler):
    pages: dict = {}
    hits: Counter = Counter()

    def do_GET(self):
        path = self.path.split("?")[0]
        type(self).hits[path] += 1
        body = type(self).pages.get(path, "<p>end</p>")
        if callable(body):
            body = body(type(self).hits[path])
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(f"<!doctype html><title>{path}</title>{body}".encode())

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module", autouse=True)
def chromium():
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright
    try:
        with sync_playwright() as pw:
            pw.chromium.launch().close()
    except Exception:
        pytest.skip("Playwright Chromium is not available")


@pytest.fixture
def site():
    _Site.hits, _Site.pages = Counter(), {}
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/"
    server.shutdown()


def _config(url, **limits):
    base = {"max_depth": 3, "max_breadth_per_state": 2, "max_states": 40, "max_flows": 80,
            "action_timeout_ms": 2000, "second_pass": True}
    return {"project": "secondpass", "start_url": url, "allowed_domains": ["127.0.0.1"], "limits": {**base, **limits}}


def _last(flow):
    return flow.transitions[-1].action_label.split('"')[1]


def _clicked(run):
    return {t.action_label.split('"')[1] for f in run.flows for t in f.transitions}


def _left(run):
    return {s["label"].split('"')[1]: s["reason"] for s in run.second_pass["left"]}


def _second(run):
    return [f for f in run.flows if f.origin_note.startswith("second pass")]


def test_the_cut_controls_are_clicked_once_and_their_pages_not_expanded(site):
    _Site.pages = {"/": _links("Alpha", "Beta", "Gamma", "Delta"),
                   "/gamma": _links("Inside", "Other")}
    run = crawl(_config(site))
    assert [_last(f) for f in _second(run)] == ["Gamma", "Delta"]
    assert all(f.status == FlowStatus.UNIQUE for f in _second(run))
    assert run.second_pass == {"taken": 2, "left": []}
    withheld = [s["label"] for s in run.skipped_candidates if s["reason"] == "breadth limit exceeded"]
    assert not [label for label in withheld if "Gamma" in label or "Delta" in label]
    assert "Inside" not in _clicked(run) and _Site.hits["/inside"] == 0
    assert {s.url_pattern.rsplit("/", 1)[1] for s in run.states.values()} >= {"gamma", "delta"}


def test_off_it_is_the_run_it_was(site):
    _Site.pages = {"/": _links("Alpha", "Beta", "Gamma")}
    off = crawl(_config(site, second_pass=False))
    assert "Gamma" not in _clicked(off) and off.second_pass == {} and not _second(off)
    assert "second_pass" not in off.to_json() and "Left untried" not in render_html(off)


def test_a_control_clicked_elsewhere_is_not_tried_again_and_one_cut_twice_is_tried_once(site):
    _Site.pages = {"/": _links("Alpha", "Beta", "Gamma"),
                   "/alpha": _links("Deeper", "Gamma", "Delta"),
                   "/beta": _links("Deeper", "Third", "Delta")}
    run = crawl(_config(site, max_depth=2))
    names = [_last(f) for f in _second(run)]
    assert names.count("Gamma") <= 1 and names.count("Delta") <= 1
    assert _Site.hits["/gamma"] == 1
    walk_only = crawl(_config(site, max_depth=2, second_pass=False))
    assert not (set(names) & _clicked(walk_only))


def test_what_is_left_says_why(site):
    _Site.pages = {"/": _links("Alpha", "Beta") + '<button>Delete account</button><button>Add to cart</button>'}
    run = crawl({**_config(site), "allow_mutating": False})
    left = _left(run)
    assert left["Delete account"].startswith("risk:") and left["Add to cart"].startswith("risk: mutating")
    assert run.second_pass["taken"] == 0
    allowed = crawl({**_config(site), "allow_mutating": True})
    assert "Add to cart" not in _left(allowed) and "Delete account" in _left(allowed)


@pytest.mark.parametrize("limits, reason", [({"max_flows": 3}, "budget: max_flows"),
                                            ({"max_states": 2}, "budget: max_states")])
def test_a_spent_budget_stops_it_and_is_not_an_incomplete_walk(site, limits, reason):
    _Site.pages = {"/": _links("Alpha", "Beta", "Gamma", "Delta"), "/alpha": "<p>a</p>", "/beta": "<p>a</p>",
                   "/gamma": "<p>g</p><button>g</button>", "/delta": "<button>d</button>"}
    run = crawl(_config(site, **limits))
    assert reason in _left(run).values()
    assert run.budget_stops() == []


def test_a_page_at_max_depth_is_not_clicked_from(site):
    _Site.pages = {"/": _links("Alpha"), "/alpha": _links("One", "Two", "Three")}
    run = crawl(_config(site, max_depth=1))
    assert not _second(run)
    deeper = crawl(_config(site, max_depth=2))
    assert [_last(f) for f in _second(deeper)] == ["Three"]


def test_a_control_gone_from_the_page_is_said_to_be_gone(site):
    _Site.pages = {"/": lambda n: _links("Alpha", "Beta") + (" " + _links("Fleeting") if n == 1 else "")}
    run = crawl(_config(site))
    assert _left(run) == {"Fleeting": "no longer on the page"}
    assert not _second(run) and run.second_pass["taken"] == 0


def test_a_page_that_cannot_be_reached_again_is_said_so(site):
    _Site.pages = {"/": lambda n: _links("Alpha") if n <= 3 else "<p>gone</p>",
                   "/alpha": _links("One", "Two", "Three")}
    run = crawl(_config(site))
    assert _left(run) == {"Three": "the page could not be reached again"}, (
        dict(_Site.hits), [(f.status.value, [t.action_label for t in f.transitions]) for f in run.flows])


def test_a_control_that_fails_is_a_blocked_flow_as_in_the_walk(site):
    _Site.pages = {"/": _links("Alpha", "Beta") + ' <a href="/x" style="position:absolute;left:-9999px">Stuck</a>'}
    run = crawl(_config(site))
    stuck = _second(run)
    assert [(f.status, f.transitions[-1].outcome) for f in stuck] == [(FlowStatus.BLOCKED, "error")]
    assert run.second_pass == {"taken": 1, "left": []}


def test_an_anchor_that_changes_nothing_gets_no_flow_here_either(site):
    _Site.pages = {"/": _links("Alpha", "Beta") + ' <a href="#here">Skip</a><div id="here">x</div>'}
    run = crawl(_config(site))
    assert not _second(run) and [c["label"].split('"')[1] for c in run.anchor_clicks] == ["Skip"]
    assert run.second_pass == {"taken": 1, "left": []}


@pytest.mark.parametrize("value", ["yes", 1, None])
def test_the_setting_is_true_or_false(value):
    with pytest.raises(ValueError, match="second_pass must be true or false"):
        second_pass_from({"limits": {"second_pass": value}})
    assert second_pass_from({}) is False and second_pass_from({"limits": {"second_pass": True}}) is True


def test_the_run_says_what_it_did(site, tmp_path, capsys):
    _Site.pages = {"/": _links("Alpha", "Beta", "Gamma") + '<button>Delete account</button>'}
    path = tmp_path / "c.json"
    path.write_text(json.dumps(_config(site)), encoding="utf-8")
    cli.main(["crawl", "--config", str(path), "--out", str(tmp_path / "out"), "--no-state"])
    err = capsys.readouterr().err
    assert "second pass: 1 control(s) cut by the breadth limit clicked, 1 left untried (risk 1)" in err
    saved = json.loads((tmp_path / "out" / "flows.json").read_text(encoding="utf-8"))
    run = RunResult.from_json(saved)
    assert run.second_pass == saved["second_pass"]
    assert "cut_controls" not in saved and "tried_signatures" not in saved
    html = render_html(run)
    assert "Left untried" in html and "Delete account" in html
