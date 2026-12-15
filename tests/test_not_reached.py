"""A baseline flow that a LIMIT kept the crawler from walking is "not_reached", never "missing", whichever limit it was
(Dec 2026): decided from what the run itself recorded as withheld (unreached.py), never guessed. Needs Chromium."""
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout import change_detection, project_state, state_rebase, unreached
from flowscout.crawler import crawl
from flowscout.models import RunResult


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
    extra = limits.pop("extra", {})
    return {"project": "limits", "start_url": base + "/", "allowed_domains": ["127.0.0.1"],
            "semantic_dedup": {"enabled": False}, **extra,
            "limits": {"max_depth": 3, "max_breadth_per_state": 8, "max_states": 20, "max_flows": 20, **limits}}


@pytest.fixture(scope="module")
def runs(site):
    made = {name: crawl(_config(site, **limits)) for name, limits in (
        ("whole", {}), ("breadth", {"max_breadth_per_state": 1}), ("depth", {"max_depth": 1}),
        ("flows", {"max_flows": 1}), ("states", {"max_states": 2}),
        ("excluded", {"extra": {"exclude_patterns": ["*/c"]}}))}
    _Site.links = ["a", "b"]                      # the site itself loses a page
    try:
        made["gone"] = crawl(_config(site))
    finally:
        _Site.links = ["a", "b", "c"]
    return made


@pytest.fixture
def baseline(runs, tmp_path, monkeypatch):
    monkeypatch.setattr(project_state, "PROJECTS_DIR", tmp_path / "projects")
    state = project_state.record_run(runs["whole"], "base")
    assert len(state.flows) >= 5
    return state


def _by_kind(run):
    report = change_detection.detect_changes(run)
    out = {}
    for e in report.events:
        out.setdefault(e.kind, []).append(e)
    return report, out


@pytest.mark.parametrize("name,limit", [("breadth", "max_breadth_per_state"), ("depth", "max_depth"),
                                         ("flows", "max_flows"), ("states", "max_states")])
def test_each_limit_makes_what_it_kept_the_run_from_not_reached(runs, baseline, name, limit):
    report, by = _by_kind(runs[name])
    assert "missing" not in by, [e.summary for e in by.get("missing", [])]
    assert by["not_reached"] and {e.limit for e in by["not_reached"]} == {limit}
    assert report.summary()["missing"] == 0


def test_only_a_budget_that_cut_the_whole_walk_makes_the_run_incomplete(runs, baseline):
    assert change_detection.detect_changes(runs["breadth"]).incomplete is None
    assert change_detection.detect_changes(runs["depth"]).incomplete is None
    assert change_detection.detect_changes(runs["flows"]).incomplete


def test_a_page_the_site_no_longer_offers_is_missing_not_unreached(runs, baseline):
    _report, by = _by_kind(runs["gone"])
    assert {e.summary.split(" > ")[-1] for e in by["missing"]} >= {'Open "c"'}
    assert "not_reached" not in by


def test_a_flow_withheld_for_another_reason_is_missing_too(runs, baseline):
    run = runs["excluded"]
    assert any("exclude pattern" in s["reason"] for s in run.skipped_candidates)
    _report, by = _by_kind(run)
    assert by["missing"] and "not_reached" not in by


def test_a_record_written_before_steps_were_kept_is_walked_from_its_summary(runs, baseline):
    assert all(rec.steps for rec in baseline.flows.values())
    for rec in baseline.flows.values():
        rec.steps = []
    _report, by = _by_kind(runs["breadth"])
    assert "missing" not in by and {e.limit for e in by["not_reached"]} == {"max_breadth_per_state"}


def test_the_walk_follows_the_pages_the_run_actually_took(runs, baseline):
    b = next(r for r in baseline.flows.values() if r.steps == ['Open "b"'])
    assert unreached.limit_that_withheld(b, runs["breadth"]) == "max_breadth_per_state"
    assert unreached.limit_that_withheld(b, runs["whole"]) == ""                  # taken: nothing was withheld
    deep = next(r for r in baseline.flows.values() if len(r.steps) == 2)
    first = deep.steps[0]
    assert unreached.limit_that_withheld(deep, runs["depth"]) in ("max_depth", "")    # whichever page it went through
    deep.steps = [first, 'Open "nowhere"']                                        # a step nothing withheld: not a limit's doing
    assert unreached.limit_that_withheld(deep, runs["depth"]) == ""
    deep.steps = ['Open "nowhere"', first]                                        # the first step is not taken: nothing to walk from
    assert unreached.limit_that_withheld(deep, runs["depth"]) == ""


def test_a_rebase_keeps_what_a_limit_kept_the_run_from_with_its_confirmation(runs, baseline, tmp_path):
    victim = next(r for r in baseline.flows.values() if r.steps == ['Open "b"'])
    victim.tcms_id, victim.confirmed_at = "TC-7", "2026-12-01T00:00:00Z"
    plan = state_rebase.make_plan(baseline, runs["breadth"], "runs/breadth", allow_unknown_build=True)
    assert plan.dropped == [] and plan.orphaned == []
    assert victim.identity in {r.identity for r, _ in plan.unreached}
    assert "kept, not reached in this run" in plan.render() and "[max_breadth_per_state]" in plan.render()
    state_rebase.apply_plan(plan, baseline)
    after = project_state.load("limits")
    assert after.orphans == {} and after.flows[victim.identity].tcms_id == "TC-7"
    assert after.flows[victim.identity].steps == ['Open "b"']


def test_a_rebase_still_drops_what_is_gone(runs, baseline):
    plan = state_rebase.make_plan(baseline, runs["gone"], "runs/gone", allow_unknown_build=True)
    assert plan.dropped and plan.unreached == []


def test_the_report_says_which_limit(runs, baseline):
    from flowscout.report import render_html
    run = runs["breadth"]
    page = render_html(run, None, change_detection.detect_changes(run))
    assert "<b>max_breadth_per_state</b>" in page and "Not reached:" in page
    assert "ncomplete run" not in page


def test_the_saved_report_keeps_the_limit(runs, baseline):
    from flowscout.models import ChangeReport
    report = change_detection.detect_changes(runs["breadth"])
    again = ChangeReport.from_json(report.to_json())
    assert [e.limit for e in again.events if e.kind == "not_reached"] == [e.limit for e in report.events if e.kind == "not_reached"]
    assert RunResult.from_json(runs["breadth"].to_json()).skipped_candidates == runs["breadth"].skipped_candidates


def test_the_command_counts_not_reached_beside_missing(site, tmp_path, monkeypatch, capsys):
    import json
    from flowscout.cli import main
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "c.json"
    config.write_text(json.dumps(_config(site)), encoding="utf-8")
    main(["crawl", "--config", str(config), "--out", str(tmp_path / "base")])
    config.write_text(json.dumps(_config(site, max_breadth_per_state=1)), encoding="utf-8")
    capsys.readouterr()
    main(["crawl", "--config", str(config), "--out", str(tmp_path / "cut"), "--state-readonly"])
    said = capsys.readouterr().err
    assert "0 missing (0 confirmed), " in said and "not reached by a limit (0 confirmed)" in said
    assert "INCOMPLETE RUN" not in said
    summary = json.loads((tmp_path / "cut" / "change_report.json").read_text(encoding="utf-8"))["summary"]
    assert summary["missing"] == 0 and summary["not_reached"] >= 1
