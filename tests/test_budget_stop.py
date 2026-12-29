"""A walk that max_flows / max_states cut proves nothing by absence: what it did not find is "not_reached", never
"missing", and every report of it says "incomplete run" (Dec 2026). Needs a Playwright Chromium."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout import change_detection, project_state, state_rebase
from flowscout.cli import main
from flowscout.crawler import crawl
from flowscout.models import INCOMPLETE_RUN, ChangeReport, RunResult
from flowscout.report import render_html
from flowscout.web.assemble import _load_change_report

PHRASE = "incomplete run — missing flows were not checked"


class _Site(BaseHTTPRequestHandler):
    links = ["a", "b", "c"]

    def do_GET(self):
        name = self.path.strip("/")
        body = ("".join(f"<a href='/{n}'>{n}</a> " for n in self.links) if not name
                else f"<h1>{name}</h1><a href='/{name}/x'>{name}x</a>" if "/" not in name else "<p>end</p>")
        data = f"<!doctype html><title>{name}</title>{body}".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def site():
    pytest.importorskip("playwright.sync_api")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def _config(base, **limits):
    return {"project": "cut", "start_url": base + "/", "allowed_domains": ["127.0.0.1"],
            "semantic_dedup": {"enabled": False},
            "limits": {"max_depth": 3, "max_breadth_per_state": 8, "max_states": 20, "max_flows": 20, **limits}}


@pytest.fixture(scope="module")
def runs(site):
    return {name: crawl(_config(site, **limits)) for name, limits in
            (("whole", {}), ("flows", {"max_flows": 1}), ("states", {"max_states": 2}))}


@pytest.fixture
def baseline(runs, tmp_path, monkeypatch):
    monkeypatch.setattr(project_state, "PROJECTS_DIR", tmp_path / "projects")
    state = project_state.record_run(runs["whole"], "base")
    assert len(state.flows) >= 3
    return state


def test_the_limit_that_cut_the_walk_is_named_and_a_walk_that_ended_names_none(runs):
    assert runs["whole"].budget_stops() == []
    assert runs["flows"].budget_stops() == ["max_flows"]
    assert runs["states"].budget_stops() == ["max_states"]
    for name in ("flows", "states"):               # also from the saved document
        assert RunResult.from_json(runs[name].to_json()).budget_stops() == runs[name].budget_stops()


@pytest.mark.parametrize("cut,limit", [("flows", "max_flows"), ("states", "max_states")])
def test_what_a_cut_walk_did_not_find_is_not_reached_never_missing(runs, baseline, cut, limit):
    report = change_detection.detect_changes(runs[cut])
    s = report.summary()
    assert s["missing"] == 0 and s["not_reached"] >= 1
    assert report.incomplete == f"{PHRASE} (the run stopped at {limit})" and INCOMPLETE_RUN == PHRASE
    assert ChangeReport.from_json(report.to_json()).incomplete == report.incomplete


def test_the_same_flows_gone_from_a_walk_that_ended_are_missing(runs, baseline):
    whole = RunResult.from_json(runs["whole"].to_json())
    whole.flows = whole.flows[:1]
    report = change_detection.detect_changes(whole)
    assert report.summary()["missing"] >= 1 and report.summary()["not_reached"] == 0 and report.incomplete is None


def test_the_report_says_it_at_the_top_and_in_the_change_section(runs, baseline):
    run = runs["flows"]
    changes = change_detection.detect_changes(run)
    page = render_html(run, None, changes)
    assert "<b>Incomplete run — missing flows were not checked.</b>" in page
    assert page.index("Incomplete run") < page.index("max depth")                  # above the run's own figures
    assert f"Not reached: {changes.summary()['not_reached']}" in page and page.count("not checked</div>") == 2
    assert "Missing since last run</h3>" not in page and "Nothing previously seen went missing" not in page
    whole = render_html(runs["whole"], None, change_detection.detect_changes(runs["whole"]))
    assert "ncomplete run" not in whole and "Missing since last run</h3>" in whole
    assert "<b>Incomplete run" in render_html(run)                                 # with nothing compared, too


def test_the_web_ui_reads_the_report_back_with_the_notice(runs, baseline, tmp_path):
    report = change_detection.detect_changes(runs["flows"])
    (tmp_path / "change_report.json").write_text(json.dumps(report.to_json()), encoding="utf-8")
    assert _load_change_report(tmp_path).incomplete == report.incomplete


def test_the_command_says_it_and_counts_not_reached(site, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "c.json"
    config.write_text(json.dumps(_config(site)), encoding="utf-8")
    main(["crawl", "--config", str(config), "--out", str(tmp_path / "base")])
    config.write_text(json.dumps(_config(site, max_flows=1)), encoding="utf-8")
    capsys.readouterr()
    main(["crawl", "--config", str(config), "--out", str(tmp_path / "cut"), "--state-readonly"])
    said = capsys.readouterr().err
    assert "INCOMPLETE RUN — MISSING FLOWS WERE NOT CHECKED (stopped at max_flows)" in said
    assert "not reached (0 confirmed)" in said and "0 missing" not in said
    summary = json.loads((tmp_path / "cut" / "change_report.json").read_text(encoding="utf-8"))["summary"]
    assert summary["missing"] == 0 and summary["not_reached"] >= 1


def test_a_rebase_from_a_cut_run_says_that_dropped_may_be_unreached(runs, baseline):
    plan = state_rebase.make_plan(baseline, runs["flows"], "runs/cut", allow_unknown_build=True)     # crawl() alone stamps no build
    text = plan.render()
    assert plan.incomplete == "max_flows" and "INCOMPLETE RUN" in text and "kept, not dropped" in text
    assert plan.dropped == [] and len(plan.unreached) == len(baseline.flows) - len(plan.kept)
    assert "INCOMPLETE RUN" not in state_rebase.make_plan(baseline, runs["whole"], "runs/whole", allow_unknown_build=True).render()
