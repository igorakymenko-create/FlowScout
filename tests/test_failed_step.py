"""A step that was tried and raised reads "failed": never "not reached by a limit", "changed" or "missing"."""
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout import change_detection, cli, project_state, state_rebase, unreached
from flowscout.crawler import crawl
from flowscout.models import Flow, FlowStatus, Risk, RunResult, StateNode, Transition
from flowscout.report import render_html

SITE = "http://x.test"


def step(src, dst, label, outcome="ok", detail=""):
    return Transition(from_fp=src, to_fp=dst, action_label=label, action_norm_signature=label, risk=Risk.SAFE,
                      outcome=outcome, detail=detail)


def flow(n, *steps, status=FlowStatus.UNIQUE, reason=""):
    return Flow(id=n, transitions=list(steps), status=status, duplicate_of=None, dedup_reason=reason,
                end_state_fp=steps[-1].to_fp or steps[-1].from_fp)


def make_run(flows, failed=(), skipped=()):
    states = {fp: StateNode(fingerprint=fp, url_pattern=f"{SITE}/{path}", raw_url=f"{SITE}/{path}", title=fp)
              for fp, path in (("home", ""), ("item", "item"), ("item2", "item"), ("cart", "cart"), ("done", "done"))}
    run = RunResult(project="p", start_url=SITE + "/", config={}, states=states, flows=flows)
    run.failed_steps, run.skipped_candidates = list(failed), list(skipped)
    return run


OPEN, ADD, PICK = step("home", "item", "Open"), step("item", "item2", "Add"), step("item2", "done", "Pick")
BROKEN = step("item2", None, "Pick", "error", "not found: select #2\nmore")
FAILED = {"path": ["Open", "Add", "Pick"], "state_fp": "item2", "label": "Pick", "detail": "not found: select #2"}
# the same control was also left at max_depth on the same page: what made the failure read "not reached"
LEFT = {"state_fp": "item", "label": "Pick", "reason": "max_depth limit reached", "risk": "safe"}


@pytest.fixture
def baseline(tmp_path, monkeypatch):
    monkeypatch.setattr(project_state, "PROJECTS_DIR", tmp_path / "projects")
    return project_state.record_run(make_run([flow(1, OPEN, ADD, PICK)]), "base")


def broken_run(**kw):
    return make_run([flow(1, OPEN, ADD, BROKEN, status=FlowStatus.BLOCKED,
                          reason="Terminated: action 'Pick' raised an error")], **kw)


def kinds(run):
    return [(e.kind, e.error) for e in change_detection.detect_changes(run).events]


@pytest.mark.parametrize("failed", [(FAILED,), ()], ids=["recorded", "a run saved before failed_steps"])
def test_a_failed_step_is_failed_even_where_a_limit_would_explain_it(baseline, failed):
    run = broken_run(failed=failed, skipped=[LEFT])
    assert kinds(run) == [("failed", "Pick: not found: select #2")]
    report = change_detection.detect_changes(run)
    assert report.summary()["failed"] == 1 and report.summary()["not_reached"] == 0
    html = render_html(run, changes=report)
    assert "Failed: 1" in html and "not found: select #2" in html


def test_without_a_failure_the_same_run_reads_as_before(baseline):
    run = make_run([flow(1, OPEN, ADD)], skipped=[LEFT])
    assert [k for k, _ in kinds(run) if k != "new"] == ["not_reached"]


def other_way(**kw):
    """Another path with the same identity, so the baseline flow is found with another content."""
    jump = step("home", "done", "Jump")
    return make_run([flow(2, jump)], **kw)


def test_another_path_standing_in_is_failed_not_changed_and_is_not_recorded(baseline):
    assert [k for k, _ in kinds(other_way())] == ["changed"]
    run = other_way(failed=[FAILED])
    assert [k for k, _ in kinds(run)] == ["failed"]
    before = {i: (r.steps, r.last_seen_content_hash, r.last_seen_run) for i, r in baseline.flows.items()}
    after = project_state.record_run(run, "second")
    assert {i: (r.steps, r.last_seen_content_hash, r.last_seen_run) for i, r in after.flows.items()} == before


def test_a_failure_of_an_earlier_step_and_of_another_route(baseline):
    record = next(iter(baseline.flows.values()))
    early = {"path": ["Open"], "state_fp": "home", "label": "Open", "detail": "timeout"}
    assert unreached.failed_step(record, make_run([], failed=[early])) == "Open: timeout"
    detour = {"path": ["Elsewhere", "Pick"], "state_fp": "item2", "label": "Pick", "detail": "gone"}
    assert unreached.failed_step(record, make_run([flow(1, OPEN, ADD)], failed=[detour])) == "Pick: gone"
    elsewhere = {**detour, "state_fp": "cart"}
    assert unreached.failed_step(record, make_run([flow(1, OPEN, ADD)], failed=[elsewhere])) == ""


def test_a_path_that_was_walked_after_all_is_not_failed(baseline):
    record = next(iter(baseline.flows.values()))
    run = make_run([flow(1, OPEN, ADD, PICK)], failed=[FAILED])
    assert unreached.failed_step(record, run) == "" and kinds(run) == []


def test_rebase_keeps_a_failed_flow_and_names_a_stand_in(baseline):
    plan = state_rebase.make_plan(baseline, broken_run(failed=[FAILED]), "runs/x", allow_unknown_build=True)
    assert [why for _, why in plan.unreached] == ["a step failed"] and not plan.dropped
    plan = state_rebase.make_plan(baseline, other_way(failed=[FAILED]), "runs/x", allow_unknown_build=True)
    assert any("another path stands in" in n for n in plan.notes)


def test_the_saved_run_keeps_the_failed_steps():
    run = broken_run(failed=[FAILED])
    assert RunResult.from_json(run.to_json()).failed_steps == [FAILED]
    assert "failed_steps" not in make_run([]).to_json()


class _Vanishing(BaseHTTPRequestHandler):
    """/p offers two links the first time it is served and one ever after: the replay to the second one fails."""
    served = 0

    def do_GET(self):
        body = "<p>end</p>"
        if self.path == "/":
            body = "<a href='/p'>p</a>"
        elif self.path == "/p":
            type(self).served += 1
            body = "<a href='/a'>a</a>" + ("<a href='/b'>b</a>" if type(self).served == 1 else "")
        data = f"<!doctype html><title>{self.path}</title>{body}".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


def test_the_crawler_records_the_step_that_raised():
    pytest.importorskip("playwright.sync_api")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Vanishing)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        run = crawl({"project": "v", "start_url": base + "/", "allowed_domains": ["127.0.0.1"],
                     "semantic_dedup": {"enabled": False},
                     "limits": {"max_depth": 3, "max_breadth_per_state": 8, "max_states": 20, "max_flows": 20}})
    finally:
        server.shutdown()
    assert [(f["label"], len(f["path"])) for f in run.failed_steps] == [('Open "b"', 2)], run.failed_steps
    assert run.failed_steps[0]["state_fp"] in run.states and run.failed_steps[0]["detail"]


def run_cli(monkeypatch, tmp_path, run, command="crawl"):
    """The exit code of `crawl` / `handoff` on a finished `run`, against the baseline in place."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "c.json").write_text('{"project": "p", "start_url": "http://x.test/", "handoff": {"steps": []}}',
                                     encoding="utf-8")
    monkeypatch.setattr(cli, "crawl", lambda config: run)
    monkeypatch.setattr(cli, "run_handoff_scenario", lambda config: run)
    try:
        cli.main([command, "--config", "c.json", "--out", str(tmp_path / "out"), "--state-readonly"])
    except SystemExit as exc:
        return exc.code
    return 0


def test_a_failed_flow_is_the_first_thing_said_and_the_run_does_not_pass(baseline, tmp_path, monkeypatch, capsys):
    assert run_cli(monkeypatch, tmp_path, broken_run(failed=[FAILED])) == cli.EXIT_FAILED_FLOWS == 9
    err = capsys.readouterr().err
    assert "FAILED: 1 flow(s)" in err and "not found: select #2" in err
    assert err.index("FAILED: 1 flow(s)") < err.index("change detection:")
    html = (tmp_path / "out" / "report.html").read_text(encoding="utf-8")
    section = html[html.index("<h2>Change detection</h2>"):]
    assert section.index("Failed: 1") < section.index('<div class="metrics">')


def test_without_a_failure_the_exit_code_is_as_before(baseline, tmp_path, monkeypatch):
    assert run_cli(monkeypatch, tmp_path, make_run([flow(1, OPEN, ADD, PICK)])) == 0
    assert run_cli(monkeypatch, tmp_path, make_run([flow(1, OPEN, ADD)])) == 0          # missing: 0, as it was


def test_a_handoff_keeps_its_own_code(baseline, tmp_path, monkeypatch):
    run = broken_run(failed=[FAILED])
    run.handoff_stop = "error"
    assert run_cli(monkeypatch, tmp_path, run, "handoff") == cli.HANDOFF_EXIT["error"]


def test_failures_come_first_in_the_report_confirmed_ones_before_others(tmp_path, monkeypatch):
    monkeypatch.setattr(project_state, "PROJECTS_DIR", tmp_path / "projects")
    other = step("home", "cart", "Cart")
    state = project_state.record_run(make_run([flow(1, other), flow(2, OPEN, ADD, PICK)]), "base")
    assert len(state.flows) == 2
    run = broken_run(failed=[FAILED])                              # "Cart" is missing, the other failed
    assert [e.kind for e in change_detection.detect_changes(run).events if e.kind != "new"] == ["failed", "missing"]
