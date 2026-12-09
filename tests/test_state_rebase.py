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
