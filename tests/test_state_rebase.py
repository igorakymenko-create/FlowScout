"""`flowscout state rebase`: the baseline is made from a run the operator chose."""
from __future__ import annotations

import argparse
import json
from types import SimpleNamespace

import pytest

from flowscout import build_info, project_state
from flowscout.models import RunResult


def as_built_by(monkeypatch, version="1.0", commit="aaa1111", dirty=False):
    monkeypatch.setattr(build_info, "describe", lambda: {"version": version, "commit": commit, "dirty": dirty})


# ------------------------------------------------------------------ the build is kept in flows.json (first commit)
def test_a_run_remembers_which_build_took_it_and_an_old_file_still_loads():
    run = RunResult(project="p", start_url="http://x.test/", config={})
    assert "built_by" not in run.to_json()                               # nothing recorded: the file reads as before
    run.built_by = {"version": "1.0", "commit": "abc1234", "dirty": False}
    again = RunResult.from_json(json.loads(json.dumps(run.to_json())))
    assert again.built_by == run.built_by
    old = run.to_json()
    del old["built_by"]
    assert RunResult.from_json(old).built_by == {}


def test_the_cli_stamps_the_run_with_the_build_that_took_it(monkeypatch, tmp_path):
    from flowscout import cli
    as_built_by(monkeypatch, version="3.1", commit="fff9999")
    monkeypatch.setattr(project_state, "PROJECTS_DIR", tmp_path / "projects")
    written = {}
    monkeypatch.setattr(cli, "_write_outputs", lambda run, *a, **k: written.setdefault("run", run))
    run = RunResult(project="p", start_url="http://x.test/", config={})
    cli._finish_run(run, argparse.Namespace(out=str(tmp_path / "o"), tcms=None, gap_threshold=0.5, no_state=True))
    assert written["run"].built_by == {"version": "3.1", "commit": "fff9999", "dirty": False}


def test_record_run_takes_the_build_from_the_run_not_from_the_process(monkeypatch, tmp_path):
    monkeypatch.setattr(project_state, "PROJECTS_DIR", tmp_path / "projects")
    as_built_by(monkeypatch, version="9.9", commit="zzz0000")             # the build running the command
    run = SimpleNamespace(project="p", config={}, start_url="http://x.test/", states={}, flows=[],
                          built_by={"version": "1.0", "commit": "old1111", "dirty": False})
    project_state.record_run(run, "r1")
    assert project_state.load("p").built_by["commit"] == "old1111"


# --------------------------------------------------------------- what the state keeps (scope, structure, orphans)
@pytest.fixture
def projects(tmp_path, monkeypatch):
    monkeypatch.setattr(project_state, "PROJECTS_DIR", tmp_path / "projects")
    return tmp_path / "projects"


def test_scope_names_what_a_run_could_see():
    cfg = {"personas": [{"name": "user"}, {"name": "admin"}], "limits": {"max_depth": 4, "max_flows": 120},
           "seed_urls": ["http://x/a", "http://x/b"], "sitemap_url": "http://x/sitemap.xml"}
    assert project_state.scope_of(cfg) == {"personas": ["admin", "user"],
                                           "limits": {"max_depth": 4, "max_breadth_per_state": 8, "max_states": 30, "max_flows": 120},
                                           "seeds": 3}
    assert project_state.scope_of({})["personas"] == ["default"] and project_state.scope_of({})["seeds"] == 0


def flow(i, persona="default", end="s", mutations=(), status=None, label=None):
    from flowscout.models import FlowStatus
    transitions = [SimpleNamespace(action_label=label or f"step {i}", action_norm_signature=f"sig{i}",
                                   risk=None, is_choice=False)]
    return SimpleNamespace(id=i, status=status or FlowStatus.UNIQUE, persona=persona, end_state_fp=end,
                           transitions=transitions)


def test_the_state_keeps_what_an_identity_is_made_of_and_the_scope(projects, monkeypatch):
    monkeypatch.setattr(project_state, "flow_identity", lambda f, s: f"id-{f.id}")
    run = SimpleNamespace(project="p", start_url="http://x/", built_by={},
                          config={"limits": {"max_flows": 7}, "personas": [{"name": "admin"}]},
                          states={"s": SimpleNamespace(url_pattern="/orders/*")}, flows=[flow(1, persona="admin")])
    project_state.record_run(run, "r1")
    state = project_state.load("p")
    rec = state.flows["id-1"]
    assert (rec.persona, rec.end_url_pattern, rec.mutations) == ("admin", "/orders/*", [])
    assert state.scope["personas"] == ["admin"] and state.scope["limits"]["max_flows"] == 7


def test_orphans_survive_save_and_load_and_a_file_without_them_loads(projects):
    state = project_state.ProjectState(project="p")
    state.orphans["old"] = project_state.FlowRecord(identity="old", tcms_id="TC-1", orphaned_by="r9")
    project_state.save(state)
    again = project_state.load("p")
    assert again.orphans["old"].tcms_id == "TC-1" and again.orphans["old"].orphaned_by == "r9"
    path = project_state.state_path("p")
    data = json.loads(path.read_text(encoding="utf-8"))
    del data["orphans"], data["scope"]
    path.write_text(json.dumps(data), encoding="utf-8")
    old = project_state.load("p")
    assert old.orphans == {} and old.scope == {}
