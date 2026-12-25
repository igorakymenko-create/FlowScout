"""Change detection against a project's baseline: who made the baseline, and a run that never reached the app.
Fake runs (identity and content hash stubbed): what is tested is the comparison and what it says, not the hashing."""
import json
from types import SimpleNamespace

import pytest

from flowscout import build_info, change_detection, project_state
from flowscout.models import ChangeReport, FlowStatus, RunResult


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(project_state, "PROJECTS_DIR", tmp_path / "projects")
    for mod in (project_state,):      # change_detection reads observations() from project_state
        monkeypatch.setattr(mod, "flow_identity", lambda flow, states, masker=None: f"id-{flow.id}")
        monkeypatch.setattr(mod, "content_hash", lambda flow, masker=None: f"hash-{flow.id}")
    monkeypatch.setattr(project_state, "mutating_signature_set", lambda flow: frozenset())


def make_run(flow_ids=(1, 2), states=("s",), project="p"):
    flows = [SimpleNamespace(id=i, status=FlowStatus.UNIQUE, persona="default", end_state_fp="s", stopped_at_depth=False, by_shorter_path=False, transitions=[SimpleNamespace(action_label=f"step {i}", from_fp="s", to_fp="s")]) for i in flow_ids]
    return SimpleNamespace(project=project, config={}, guard=None, unwaited=[], start_url="http://x.test/", testable_flows=lambda: flows, states={name: SimpleNamespace(url_pattern="/") for name in states}, flows=flows,
                           budget_stops=lambda: [], regions={})


def as_built_by(monkeypatch, version="1.0", commit="aaa1111", dirty=False, **extra):
    """What this FlowScout says about itself. Without `code_hash` (the default here) it is an older-style record,
    compared by version and commit, which is what these tests were written about; tests/test_build_hash.py covers
    the hash."""
    monkeypatch.setattr(build_info, "describe", lambda browser_version="": {"version": version, "commit": commit,
                                                                           "dirty": dirty, **extra})


# ------------------------------------------------------------------------------------------- who made the baseline
def test_a_baseline_made_by_the_same_flowscout_says_nothing(monkeypatch):
    as_built_by(monkeypatch)
    project_state.record_run(make_run(), "r1")
    report = change_detection.detect_changes(make_run((1,)))
    assert report.builder_note is None and report.summary()["missing"] == 1


@pytest.mark.parametrize("old,new", [
    (dict(version="1.0", commit="aaa1111"), dict(version="1.1", commit="aaa1111")),
    (dict(version="1.0", commit="aaa1111"), dict(version="1.0", commit="bbb2222")),
    (dict(version="1.0", commit=""), dict(version="1.1", commit="")),
])
def test_a_baseline_made_by_another_flowscout_is_named_with_both_builds(monkeypatch, old, new):
    as_built_by(monkeypatch, **old)
    project_state.record_run(make_run(), "r1")
    as_built_by(monkeypatch, **new)
    report = change_detection.detect_changes(make_run((1,)))
    note = report.builder_note
    assert note and build_info.label(old) in note and build_info.label(new) in note
    assert "can come from FlowScout, not from the application" in note
    assert str(project_state.state_path("p")) in note and "confirmed TCMS links" in note
    assert report.summary()["missing"] == 1                      # the comparison itself is unchanged: a note, not a filter


def test_the_same_version_and_commit_with_uncommitted_changes_is_not_another_flowscout(monkeypatch):
    as_built_by(monkeypatch, dirty=True)
    project_state.record_run(make_run(), "r1")
    as_built_by(monkeypatch, dirty=False)
    assert change_detection.detect_changes(make_run()).builder_note is None


def test_a_baseline_from_before_the_builder_was_recorded_is_said_to_be_older(monkeypatch):
    as_built_by(monkeypatch)
    project_state.record_run(make_run(), "r1")
    path = project_state.state_path("p")
    data = json.loads(path.read_text(encoding="utf-8"))
    del data["last_built_by"], data["baseline_built_by"]          # a state file written by a FlowScout that did not record it
    path.write_text(json.dumps(data), encoding="utf-8")
    assert project_state.load("p").last_built_by == {}
    note = change_detection.detect_changes(make_run()).builder_note
    assert "an unknown, older FlowScout" in note


def test_a_first_run_has_no_baseline_to_be_from_another_flowscout(monkeypatch):
    as_built_by(monkeypatch)
    report = change_detection.detect_changes(make_run())
    assert report.baseline and report.builder_note is None


def test_the_builder_is_recorded_with_the_state_and_survives_a_reload(monkeypatch):
    as_built_by(monkeypatch, version="2.0", commit="ccc3333")
    project_state.record_run(make_run(), "r1")
    loaded = project_state.load("p")
    assert loaded.last_built_by == {"version": "2.0", "commit": "ccc3333", "dirty": False}
    assert loaded.baseline_built_by == loaded.last_built_by


# ----------------------------------------------------------------------------------- a run that never reached the app
def test_a_run_that_discovered_no_page_is_not_compared_and_nothing_is_missing(monkeypatch):
    as_built_by(monkeypatch)
    project_state.record_run(make_run((1, 2, 3)), "r1")
    report = change_detection.detect_changes(make_run((), states=()))
    assert report.not_compared and "never reached the application" in report.not_compared
    assert report.events == [] and report.summary()["missing"] == 0
    assert not report.baseline


def test_a_first_run_that_never_reached_the_app_is_not_a_baseline_either():
    report = change_detection.detect_changes(make_run((), states=()))
    assert report.not_compared and report.baseline          # nothing to compare with, and nothing learned


def test_the_cli_neither_compares_nor_remembers_a_run_that_never_reached_the_app(monkeypatch, tmp_path):
    import argparse
    from flowscout import cli
    as_built_by(monkeypatch)
    project_state.record_run(make_run((1, 2)), "r1")
    before = project_state.state_path("p").read_text(encoding="utf-8")
    as_built_by(monkeypatch, version="9.9", commit="ddd4444")      # a later FlowScout: its build must not replace the baseline's
    run = RunResult(project="p", start_url="http://x.test/", config={})
    monkeypatch.setattr(cli, "_write_outputs", lambda *a, **k: None)
    with pytest.raises(SystemExit) as stop:
        cli._finish_run(run, argparse.Namespace(out=str(tmp_path / "out"), tcms=None, gap_threshold=0.5, no_state=False, state_readonly=False))
    assert stop.value.code == 3
    assert project_state.state_path("p").read_text(encoding="utf-8") == before


# ------------------------------------------------------------------------------------------ the saved report and html
def test_the_notes_survive_the_saved_report_and_old_files_without_them_still_load(monkeypatch):
    as_built_by(monkeypatch)
    project_state.record_run(make_run(), "r1")
    as_built_by(monkeypatch, version="1.1")
    report = change_detection.detect_changes(make_run((1,)))
    again = ChangeReport.from_json(json.loads(json.dumps(report.to_json())))
    assert again.builder_note == report.builder_note and again.not_compared is None
    old = report.to_json()
    del old["builder_note"], old["not_compared"]
    assert ChangeReport.from_json(old).builder_note is None


def test_the_html_shows_both_notes():
    from flowscout.report import _change_report_html
    note = ChangeReport(project="p", baseline=False, builder_note="the baseline was made by FlowScout 1.0 @ a and this run by 1.1 @ b")
    assert "Note: the baseline was made by FlowScout 1.0 @ a" in _change_report_html(note)
    skipped = ChangeReport(project="p", baseline=False, not_compared="this run never reached the application")
    html = _change_report_html(skipped)
    assert "Not compared: this run never reached the application" in html and "went missing" not in html


# ---------------------------------------------------------------------------------------------- build_info itself
def test_build_info_label_and_comparison():
    assert build_info.label({"version": "1.0", "commit": "abc", "dirty": True}) == "1.0 @ abc with uncommitted changes"
    assert build_info.label({"version": "1.0"}) == "1.0" and "unknown" in build_info.label({}) and "unknown" in build_info.label(None)
    same = {"version": "1.0", "commit": "abc"}
    assert not build_info.differs(same, dict(same, dirty=True))
    assert build_info.differs(same, {"version": "1.0", "commit": "abd"})
    assert build_info.differs({}, same) and build_info.differs(None, same) and build_info.differs(same, {"version": "2"})
    assert not build_info.differs({"version": "1.0", "commit": ""}, {"version": "1.0", "commit": "abc"})     # one side has no commit: the version decides


# ------------------------------------------------------------------------------ what the finer mutations needed
def test_a_build_record_with_neither_version_nor_commit_is_an_unknown_one():
    assert "unknown" in build_info.label({"dirty": False, "version": "", "commit": ""})


def test_the_path_in_the_note_is_the_one_of_the_variant_the_run_belongs_to(monkeypatch):
    as_built_by(monkeypatch)
    run = make_run()
    run.config = {"variant": "tenant-a"}
    project_state.record_run(run, "r1")
    as_built_by(monkeypatch, version="1.1")
    note = change_detection.detect_changes(run).builder_note
    assert str(project_state.state_path("p", "tenant-a")) in note and "tenant-a" in note


def test_a_skipped_comparison_survives_the_saved_report():
    report = ChangeReport(project="p", baseline=False, not_compared="never reached")
    assert ChangeReport.from_json(json.loads(json.dumps(report.to_json()))).not_compared == "never reached"


def _finish(monkeypatch, tmp_path, run):
    import argparse
    from flowscout import cli
    monkeypatch.setattr(cli, "_write_outputs", lambda *a, **k: None)
    cli._finish_run(run, argparse.Namespace(out=str(tmp_path / "out"), tcms=None, gap_threshold=0.5, no_state=False, state_readonly=False))


def test_the_console_says_when_the_baseline_is_from_another_flowscout(monkeypatch, tmp_path, capsys):
    as_built_by(monkeypatch)
    project_state.record_run(make_run((1,)), "r1")
    as_built_by(monkeypatch, version="1.1")
    run = RunResult(project="p", start_url="http://x.test/", config={})
    monkeypatch.setattr(change_detection, "detect_changes", lambda r, g=None: ChangeReport(
        project="p", baseline=False, builder_note="the baseline was made by FlowScout old"))
    from flowscout import cli
    monkeypatch.setattr(cli, "detect_changes", change_detection.detect_changes)
    _finish(monkeypatch, tmp_path, run)
    assert "change detection: NOTE: the baseline was made by FlowScout old" in capsys.readouterr().err


def test_the_console_says_when_the_run_was_not_compared(monkeypatch, tmp_path, capsys):
    as_built_by(monkeypatch)
    with pytest.raises(SystemExit) as stop:
        _finish(monkeypatch, tmp_path, RunResult(project="p", start_url="http://x.test/", config={}))
    err = capsys.readouterr().err
    assert stop.value.code == 3                              # the same code as an interrupted run: CI must see it
    assert "change detection: NOT COMPARED: this run never reached the application" in err and "baseline run" not in err
    assert "RUN DID NOT REACH THE APPLICATION" in err


def with_summary(run):
    run.run_status = "complete"
    run.summary = lambda: dict(states_discovered=1, flows_total=0, flows_unique=0, flows_duplicate=0,
                               flows_blocked=0, checkpoints=0, skipped_candidates=0)
    return run


def test_a_complete_run_that_reached_the_app_still_exits_normally(monkeypatch, tmp_path):
    as_built_by(monkeypatch)
    run = with_summary(make_run((1, 2)))
    _finish(monkeypatch, tmp_path, run)                      # no SystemExit
    assert project_state.state_path("p").exists()


def test_no_state_compares_nothing_and_records_nothing(monkeypatch, tmp_path, capsys):
    import argparse
    from flowscout import cli
    as_built_by(monkeypatch)
    project_state.record_run(make_run((1, 2)), "r1")
    path = project_state.state_path("p")
    before = path.read_bytes()
    as_built_by(monkeypatch, version="9.9", commit="ddd4444")
    monkeypatch.setattr(cli, "_write_outputs", lambda *a, **k: None)
    monkeypatch.setattr(cli, "detect_changes", lambda *a, **k: pytest.fail("compared although --no-state"))
    cli._finish_run(with_summary(make_run((7, 8, 9))), argparse.Namespace(out=str(tmp_path / "out"), tcms=None, gap_threshold=0.5,
                                                            no_state=True, state_readonly=False))
    assert path.read_bytes() == before
    assert "--no-state" in capsys.readouterr().err


def test_no_state_is_a_flag_of_crawl_and_handoff():
    from flowscout import cli
    for command in ("crawl", "handoff"):
        args = cli.build_parser().parse_args([command, "--config", "c.json", "--out", "o", "--no-state"])
        assert args.no_state is True
        assert cli.build_parser().parse_args([command, "--config", "c.json", "--out", "o"]).no_state is False
