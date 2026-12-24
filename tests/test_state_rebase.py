"""`flowscout state rebase`: the baseline is made from a run the operator chose."""
from __future__ import annotations

import argparse
import json
from types import SimpleNamespace

import pytest

from flowscout import build_info, project_state
from flowscout.models import RunResult


def as_built_by(monkeypatch, version="1.0", commit="aaa1111", dirty=False):
    monkeypatch.setattr(build_info, "describe", lambda browser_version="": {"version": version, "commit": commit, "dirty": dirty})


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
    cli._finish_run(run, argparse.Namespace(out=str(tmp_path / "o"), tcms=None, gap_threshold=0.5, no_state=True, state_readonly=False))
    assert written["run"].built_by == {"version": "3.1", "commit": "fff9999", "dirty": False}


def test_record_run_takes_the_build_from_the_run_not_from_the_process(monkeypatch, tmp_path):
    monkeypatch.setattr(project_state, "PROJECTS_DIR", tmp_path / "projects")
    as_built_by(monkeypatch, version="9.9", commit="zzz0000")             # the build running the command
    run = SimpleNamespace(project="p", config={}, start_url="http://x.test/", states={}, flows=[],
                          built_by={"version": "1.0", "commit": "old1111", "dirty": False}, testable_flows=list)
    project_state.record_run(run, "r1")
    assert project_state.load("p").last_built_by["commit"] == "old1111"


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
                           transitions=transitions, stopped_at_depth=False, by_shorter_path=False)


def test_the_state_keeps_what_an_identity_is_made_of_and_the_scope(projects, monkeypatch):
    monkeypatch.setattr(project_state, "flow_identity", lambda f, s, masker=None: f"id-{f.id}")
    run = SimpleNamespace(project="p", start_url="http://x/", built_by={},
                          config={"limits": {"max_flows": 7}, "personas": [{"name": "admin"}]},
                          states={"s": SimpleNamespace(url_pattern="/orders/*")}, flows=[flow(1, persona="admin")])
    run.testable_flows = lambda: run.flows
    project_state.record_run(run, "r1")
    state = project_state.load("p")
    rec = state.flows["id-1"]
    assert (rec.persona, rec.end_url_pattern, rec.mutations) == ("admin", "/orders/*", [])
    assert state.scope["personas"] == ["admin"] and state.scope["limits"]["max_flows"] == 7


def test_orphans_survive_save_and_load_and_a_file_without_them_loads(projects):
    state = project_state.ProjectState(project="p")
    state.orphans["old"] = project_state.FlowRecord(identity="old", tcms_links=[{"id": "TC-1", "covers": "whole"}], orphaned_by="r9")
    project_state.save(state)
    again = project_state.load("p")
    assert again.orphans["old"].tcms_id == "TC-1" and again.orphans["old"].orphaned_by == "r9"
    path = project_state.state_path("p")
    data = json.loads(path.read_text(encoding="utf-8"))
    del data["orphans"], data["scope"]
    path.write_text(json.dumps(data), encoding="utf-8")
    old = project_state.load("p")
    assert old.orphans == {} and old.scope == {}


# ============================================================================================ the rebase itself
from flowscout import cli, state_rebase                                                     # noqa: E402
from flowscout.models import Flow, FlowStatus, Risk, StateNode, Transition                   # noqa: E402
from flowscout.project_state import FlowRecord                                               # noqa: E402

BUILD = {"version": "1.0", "commit": "abc1234", "dirty": False}


def real_run(specs, project="p", start="http://x.test/", config=None, built_by=BUILD, status="complete", states=True):
    """specs: [(end_url_pattern, step label, mutating?, persona)] -> a RunResult with real models and identities."""
    run = RunResult(project=project, start_url=start, config=config if config is not None else {})
    run.built_by, run.run_status = built_by, status
    for i, spec in enumerate(specs, 1):
        url, label = spec[0], spec[1]
        mutating = spec[2] if len(spec) > 2 else False
        persona = spec[3] if len(spec) > 3 else "default"
        fp = f"fp-{url}"
        if states:
            run.states[fp] = StateNode(fingerprint=fp, url_pattern=url, raw_url=url, title="t")
        run.flows.append(Flow(id=i, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", persona=persona,
                              end_state_fp=fp, transitions=[Transition(
                                  from_fp="start", to_fp=fp, action_label=label, action_norm_signature=label.lower(),
                                  risk=Risk.MUTATING if mutating else Risk.SAFE)]))
    return run


def ident(run, n):
    return project_state.observations(run)[n].identity


def baseline_state(projects, run, decisions=None, scope=True):
    """Record `run` as the baseline, then add operator decisions {n: dict(tcms_id=..., approved=...)}."""
    project_state.record_run(run, "old-run")
    state = project_state.load(run.project, project_state.variant_of(run.config))
    for n, d in (decisions or {}).items():
        identity = ident(run, n)
        if d.get("tcms_id"):
            state.confirm_tcms_link(identity, d["tcms_id"])
        if d.get("approved"):
            state.set_approved(identity, True)
    if not scope:
        state.scope = {}
    project_state.save(state)
    return project_state.load(run.project, project_state.variant_of(run.config))


def plan_for(state, run, **kw):
    return state_rebase.make_plan(state, run, "runs/check", **kw)


A = ("/a", "open a"); B = ("/b", "open b"); C = ("/c", "open c"); D = ("/d", "open d", True)


# ------------------------------------------------------------------------------------------------- the run is checked
@pytest.mark.parametrize("make,fragment", [
    (lambda: real_run([A], status="stopped: the browser closed"), "did not finish"),
    (lambda: real_run([A], states=False), "found no page"),
    (lambda: real_run([A], project="other"), "project 'other'"),
    (lambda: real_run([A], start="http://staging.test/"), "started at http://staging.test/"),
    (lambda: real_run([A], built_by={}), "does not say which FlowScout build"),
])
def test_a_run_that_cannot_be_a_baseline_is_refused_with_its_reason(projects, make, fragment):
    state = baseline_state(projects, real_run([A, B]))
    plan = plan_for(state, make())
    assert plan.refused and any(fragment in r for r in plan.refusals)
    assert plan.render().startswith("REFUSED") and fragment in plan.render()


def test_the_refusals_about_start_url_and_build_have_an_override(projects):
    state = baseline_state(projects, real_run([A, B]))
    assert not plan_for(state, real_run([A], start="http://staging.test/"), allow_other_start_url=True).refused
    assert not plan_for(state, real_run([A], built_by={}), allow_unknown_build=True).refused


def test_a_baseline_that_does_not_exist_yet_accepts_any_start_url(projects):
    state = project_state.ProjectState(project="p")
    assert not plan_for(state, real_run([A]), state_exists=False).refused


# ------------------------------------------------------------------------------------------ the scope of the run
def test_other_personas_refuse_and_the_override_says_so_in_the_plan(projects):
    cfg_old = {"personas": [{"name": "admin"}, {"name": "user"}]}
    state = baseline_state(projects, real_run([A, B], config=cfg_old))
    narrow = real_run([A], config={"personas": [{"name": "user"}]})
    plan = plan_for(state, narrow)
    assert plan.refused and "personas ['admin', 'user']" in plan.refusals[0]
    allowed = plan_for(state, narrow, allow_other_personas=True)
    assert not allowed.refused and allowed.scope_lines[0].startswith("SCOPE DIFFERS (allowed)")


def test_narrower_limits_are_the_first_line_of_the_plan_with_the_number_of_identities_lost(projects):
    state = baseline_state(projects, real_run([A, B, C], config={"limits": {"max_flows": 120}}),
                           decisions={2: {"tcms_id": "TC-1"}})
    plan = plan_for(state, real_run([A], config={"limits": {"max_flows": 60}}))
    first = plan.render().splitlines()[0]
    assert first.startswith("SCOPE DIFFERS") and "max_flows 120 -> 60" in first and "2 identities will be dropped or orphaned" in first


def test_seed_urls_count_as_scope_too(projects):
    state = baseline_state(projects, real_run([A, B], config={"seed_urls": ["http://x.test/a"]}))
    plan = plan_for(state, real_run([A], config={}))
    assert "seed URLs 1 -> 0" in plan.scope_lines[0]


def test_the_same_scope_says_nothing_and_an_unrecorded_scope_says_so(projects):
    same = baseline_state(projects, real_run([A, B]))
    assert plan_for(same, real_run([A])).scope_lines == []
    unknown = baseline_state(projects, real_run([A, B]), scope=False)
    assert unknown.scope == {}
    assert plan_for(unknown, real_run([A])).scope_lines[0].startswith("SCOPE UNKNOWN")


# ------------------------------------------------------------------------------------------ what happens to whom
def test_every_record_goes_to_exactly_one_place(projects):
    base = real_run([A, B, C, D])
    state = baseline_state(projects, base, decisions={1: {"tcms_id": "TC-2"}, 3: {"approved": True}})
    project_state_orphan = FlowRecord(identity="earlier", tcms_links=[{"id": "TC-9", "covers": "whole"}], last_seen_summary="earlier orphan")
    state.orphans["earlier"] = project_state_orphan
    project_state.save(state)
    state = project_state.load("p")
    new = real_run([A, B, ("/e", "open e")])                 # A, B again; C (plain) and D (approved) gone; E new
    plan = plan_for(state, new)
    assert [r.identity for r in plan.kept] == [ident(base, 0), ident(base, 1)]
    assert [r.identity for r in plan.dropped] == [ident(base, 2)]
    assert [o.record.identity for o in plan.orphaned] == [ident(base, 3)]
    assert [o.identity for o in plan.added] == [ident(new, 2)]
    assert [r.identity for r in plan.still_orphans] == ["earlier"] and plan.restored == []


def test_an_orphan_found_again_is_restored(projects):
    base = real_run([A, B])
    state = baseline_state(projects, base)
    state.orphans[ident(base, 1)] = state.flows.pop(ident(base, 1))
    state.orphans[ident(base, 1)].tcms_id = "TC-3"
    project_state.save(state)
    plan = plan_for(project_state.load("p"), real_run([A, B]))
    assert [r.identity for r in plan.restored] == [ident(base, 1)]
    state_rebase.apply_plan(plan, project_state.load("p"))
    after = project_state.load("p")
    assert after.flows[ident(base, 1)].tcms_id == "TC-3" and after.orphans == {}


def test_the_plan_shows_examples_of_what_is_dropped_not_only_the_number(projects):
    base = real_run([(f"/p{i}", f"open page {i}") for i in range(12)])
    state = baseline_state(projects, base)
    text = plan_for(state, real_run([("/p0", "open page 0")])).render()
    assert "dropped (seen only): 11 identities" in text
    assert "open page 8" in text and "open page 9" not in text and "... and 3 more" in text         # 8 examples, then the rest as a number


def test_the_plan_names_every_orphan_with_what_is_lost(projects):
    base = real_run([A, B])
    state = baseline_state(projects, base, decisions={1: {"tcms_id": "TC-5", "approved": True}})
    text = plan_for(state, real_run([A])).render()
    assert "ORPHANED" in text and "TCMS TC-5" in text and "approved for codegen" in text and "open b" in text


# --------------------------------------------------------------------------------------------------- candidates
def obs(identity, summary, persona="default", end="/x", mutations=()):
    return Observation(identity, "h", summary, persona, end, list(mutations))


Observation = project_state.Observation


def test_candidates_come_from_gap_analysis_first_then_structure_then_text():
    rec = FlowRecord(identity="old", tcms_links=[{"id": "TC-17", "covers": "whole"}], last_seen_summary="login > open profile", persona="user",
                     end_url_pattern="/profile", mutations=["save"])
    new = [obs("n-text", "login > open profile page"), obs("n-struct", "totally different", "user", "/profile", ["save"]),
           obs("n-gap", "unrelated words", "user", "/elsewhere")]
    got = state_rebase.candidates_for(rec, new, {"TC-17": "n-gap"})
    assert [(c["identity"], c["source"]) for c in got] == [
        ("n-gap", "gap analysis"), ("n-struct", "same end page and actions"), ("n-text", "similar text")]
    assert "TC-17" in got[0]["detail"]


def test_structure_needs_the_same_persona_end_page_and_actions_and_text_needs_similarity():
    rec = FlowRecord(identity="old", last_seen_summary="alpha", persona="user", end_url_pattern="/p", mutations=["a"])
    new = [obs("other-persona", "zzzz", "admin", "/p", ["a"]), obs("other-page", "zzzz", "user", "/q", ["a"]),
           obs("other-actions", "zzzz", "user", "/p", ["b"]), obs("dissimilar", "qqqqqqqq")]
    assert state_rebase.candidates_for(rec, new, {}) == []


def test_a_record_written_before_structure_was_kept_still_gets_text_candidates_and_no_duplicates():
    rec = FlowRecord(identity="old", tcms_links=[{"id": "TC-1", "covers": "whole"}], last_seen_summary="open cart > checkout")
    new = [obs("n1", "open cart > checkout now")]
    got = state_rebase.candidates_for(rec, new, {"TC-1": "n1"})
    assert [c["identity"] for c in got] == ["n1"] and got[0]["source"] == "gap analysis"      # once, by the best source


def test_candidates_are_capped_and_ignore_identities_the_run_does_not_have():
    rec = FlowRecord(identity="old", tcms_links=[{"id": "TC-1", "covers": "whole"}], last_seen_summary="same text")
    new = [obs(f"n{i}", "same text") for i in range(9)]
    assert len(state_rebase.candidates_for(rec, new, {"TC-1": "not-in-the-run"})) == state_rebase.MAX_CANDIDATES


def test_the_plan_attaches_candidates_to_each_orphan(projects):
    base = real_run([("/profile", "login > open profile", True)])
    state = baseline_state(projects, base, decisions={0: {"tcms_id": "TC-17"}})
    # the mutating action is part of the identity: renamed, the same flow is a new identity and the old one an orphan
    renamed = real_run([("/profile", "login > open profile settings", True)])
    plan = plan_for(state, renamed)
    assert len(plan.orphaned) == 1
    cand = plan.orphaned[0].candidates
    assert [(c["identity"], c["source"]) for c in cand] == [(ident(renamed, 0), "similar text")]
    # an unrelated run: an orphan with no candidates says so
    other = real_run([("/zzz", "qqqq", True)])
    assert plan_for(state, other).orphaned[0].candidates == []
    assert "candidates: none" in plan_for(state, other).render()


# ------------------------------------------------------------------------------------------------------- apply
def test_apply_copies_the_old_file_byte_for_byte_and_writes_the_new_baseline(projects):
    base = real_run([A, B, C, D], config={"limits": {"max_flows": 9}})
    state = baseline_state(projects, base, decisions={0: {"tcms_id": "TC-1", "approved": True}, 3: {"tcms_id": "TC-4"}})
    path = project_state.state_path("p")
    before = path.read_bytes()
    new = real_run([A, B, ("/e", "open e")], config={"limits": {"max_flows": 5}}, built_by={"version": "2.0", "commit": "new0000", "dirty": False})
    backup = state_rebase.apply_plan(plan_for(state, new), state)
    assert backup.read_bytes() == before and ".before-rebase-" in backup.name
    after = project_state.load("p")
    assert set(after.flows) == {ident(new, 0), ident(new, 1), ident(new, 2)}
    kept = after.flows[ident(new, 0)]
    assert (kept.tcms_id, kept.approved_for_codegen, kept.confirmed_at) == ("TC-1", True, state.flows[ident(base, 0)].confirmed_at)
    assert kept.last_seen_run == "check" and after.start_url == "http://x.test/"
    assert after.baseline_built_by["commit"] == after.last_built_by["commit"] == "new0000" and after.scope["limits"]["max_flows"] == 5
    orphan = after.orphans[ident(base, 3)]
    assert orphan.tcms_id == "TC-4" and orphan.orphaned_by == "check" and orphan.orphaned_at
    assert ident(base, 2) not in after.flows and ident(base, 2) not in after.orphans        # C: seen only, dropped


def test_a_second_apply_in_the_same_second_does_not_overwrite_the_first_backup(projects, monkeypatch):
    base = real_run([A, B])
    state = baseline_state(projects, base)
    monkeypatch.setattr(state_rebase.time, "strftime", lambda fmt, *a: "20261208T120000")
    first = state_rebase.apply_plan(plan_for(state, real_run([A])), state)
    second = state_rebase.apply_plan(plan_for(project_state.load("p"), real_run([A])), project_state.load("p"))
    assert first != second and first.exists() and second.exists()


def test_a_refused_plan_is_never_applied(projects):
    state = baseline_state(projects, real_run([A]))
    with pytest.raises(ValueError):
        state_rebase.apply_plan(plan_for(state, real_run([A], status="stopped: x")), state)


def test_apply_without_an_existing_file_makes_no_backup(projects):
    state = project_state.ProjectState(project="p")
    assert state_rebase.apply_plan(plan_for(state, real_run([A]), state_exists=False), state) is None
    assert ident(real_run([A]), 0) in project_state.load("p").flows


# ------------------------------------------------------------------------------------------------------ resolve
def orphaned_state(projects, **decision):
    base = real_run([A, B])
    state = baseline_state(projects, base, decisions={1: decision})
    new = real_run([A, ("/b2", "open b")])
    state_rebase.apply_plan(plan_for(state, new), state)
    return project_state.load("p"), ident(base, 1), ident(new, 1)


def test_resolve_moves_the_link_and_the_approval_onto_a_flow_of_the_baseline(projects):
    state, old, new = orphaned_state(projects, tcms_id="TC-7", approved=True)
    msg = state_rebase.resolve(state, old, to=new)
    assert state.orphans == {} and state.flows[new].tcms_id == "TC-7" and state.flows[new].approved_for_codegen
    assert msg.startswith("moved") and "TC-7" in msg


def test_resolve_keeps_both_records_cases_and_the_targets_word_wins_for_the_same_case(projects):
    state, old, new = orphaned_state(projects, tcms_id="TC-7")
    state.orphans[old].tcms_refused = [{"id": "TC-9", "case_sha256": "h9"}, {"id": "TC-8", "case_sha256": "h8"}]
    state.confirm_tcms_link(new, "TC-8", "part")
    state.confirm_tcms_link(new, "TC-5")
    other = next(i for i in state.flows if i != new)
    state.confirm_tcms_link(other, "TC-7")                                # one case on two flows is allowed
    state_rebase.resolve(state, old, to=new)
    target = state.flows[new]
    assert [(x["id"], x["covers"]) for x in target.tcms_links] == [("TC-8", "part"), ("TC-5", "whole"), ("TC-7", "whole")]
    assert [x["id"] for x in target.tcms_refused] == ["TC-9"]             # the confirmed TC-8 is not also refused
    assert state.orphans == {} and [x["id"] for x in state.flows[other].tcms_links] == ["TC-7"]


def test_a_refusal_is_a_decision_that_a_rebase_keeps(projects):
    base = real_run([A, B])
    state = baseline_state(projects, base)
    state.refuse_tcms_link(ident(base, 0), "TC-1", "h1")
    state.refuse_tcms_link(ident(base, 1), "TC-2", "h2")
    project_state.save(state)
    new = real_run([A, ("/b2", "open b")])
    plan = plan_for(project_state.load("p"), new)
    assert [o.record.identity for o in plan.orphaned] == [ident(base, 1)]
    assert "refused for TCMS TC-2" in plan.render()
    state_rebase.apply_plan(plan, project_state.load("p"))
    after = project_state.load("p")
    assert [x["id"] for x in after.flows[ident(base, 0)].tcms_refused] == ["TC-1"]
    assert [x["id"] for x in after.orphans[ident(base, 1)].tcms_refused] == ["TC-2"]


def test_what_was_said_about_the_shared_steps_survives_a_rebase_and_is_never_missing(projects):
    from flowscout import change_detection
    base = real_run([A, B])
    state = baseline_state(projects, base)
    state.confirm_tcms_link("shared-steps", "TC-1", "part", "h1")
    project_state.save(state)
    assert change_detection.detect_changes(real_run([A, B])).summary()["missing"] == 0
    plan = plan_for(project_state.load("p"), real_run([A, B]))
    assert plan.orphaned == [] and plan.dropped == []
    state_rebase.apply_plan(plan, project_state.load("p"))
    link = project_state.load("p").flows["shared-steps"].tcms_links[0]
    assert (link["id"], link["covers"], link["case_sha256"]) == ("TC-1", "part", "h1")


def test_resolve_drop_says_what_is_lost_and_the_arguments_are_checked(projects):
    state, old, new = orphaned_state(projects, tcms_id="TC-7")
    with pytest.raises(ValueError, match="exactly one"):
        state_rebase.resolve(state, old)
    with pytest.raises(ValueError, match="exactly one"):
        state_rebase.resolve(state, old, to=new, drop=True)
    with pytest.raises(ValueError, match="not an orphan"):
        state_rebase.resolve(state, new, drop=True)
    with pytest.raises(ValueError, match="not a flow of the baseline"):
        state_rebase.resolve(state, old, to="nope")
    assert "TC-7" in state_rebase.resolve(state, old, drop=True) and state.orphans == {}


# ---------------------------------------------------------------------------- change detection and gap analysis
def test_an_orphan_is_not_a_missing_flow_and_is_counted_for_the_operator(projects):
    from flowscout import change_detection
    state, old, new = orphaned_state(projects, tcms_id="TC-7")
    report = change_detection.detect_changes(real_run([A, ("/b2", "open b")]))
    assert report.summary()["missing"] == 0 and report.awaiting_resolution == 1
    assert ChangeReportRoundTrip(report).awaiting_resolution == 1


def ChangeReportRoundTrip(report):
    from flowscout.models import ChangeReport
    return ChangeReport.from_json(json.loads(json.dumps(report.to_json())))


def test_an_orphan_does_not_take_part_in_the_gap_analysis_pairing(projects):
    state, old, new = orphaned_state(projects, tcms_id="TC-7")
    assert state.confirmed_identity_for_tcms("TC-7") is None


# -------------------------------------------------------------------------------------------------------- the CLI
def write_run(tmp_path, run, name="check"):
    d = tmp_path / name
    d.mkdir()
    (d / "flows.json").write_text(json.dumps(run.to_json()), encoding="utf-8")
    return d


def test_the_cli_prints_the_plan_and_writes_nothing_without_apply(projects, tmp_path, capsys):
    base = real_run([A, B])
    baseline_state(projects, base, decisions={1: {"tcms_id": "TC-1"}})
    path = project_state.state_path("p")
    before = path.read_bytes()
    d = write_run(tmp_path, real_run([A]))
    cli.main(["state", "rebase", "--from-run", str(d)])
    err = capsys.readouterr().err
    assert "ORPHANED" in err and "nothing written" in err
    assert path.read_bytes() == before and not list(path.parent.glob("*.before-rebase-*"))


def test_the_cli_applies_and_points_at_the_orphans(projects, tmp_path, capsys):
    baseline_state(projects, real_run([A, B]), decisions={1: {"tcms_id": "TC-1"}})
    d = write_run(tmp_path, real_run([A]))
    cli.main(["state", "rebase", "--from-run", str(d), "--apply"])
    err = capsys.readouterr().err
    assert "baseline written" in err and "byte for byte" in err and "state orphans --project p" in err
    cli.main(["state", "orphans", "--project", "p"])
    assert "TC-1" in capsys.readouterr().err


def test_the_cli_exits_2_on_a_refused_run_and_writes_nothing(projects, tmp_path, capsys):
    baseline_state(projects, real_run([A, B]))
    path = project_state.state_path("p")
    before = path.read_bytes()
    d = write_run(tmp_path, real_run([A], status="stopped: x"))
    with pytest.raises(SystemExit) as stop:
        cli.main(["state", "rebase", "--from-run", str(d), "--apply"])
    assert stop.value.code == 2 and path.read_bytes() == before
    assert "REFUSED" in capsys.readouterr().err


def test_the_cli_exits_2_when_the_run_directory_has_no_flows_json(projects, tmp_path):
    with pytest.raises(SystemExit) as stop:
        cli.main(["state", "rebase", "--from-run", str(tmp_path)])
    assert stop.value.code == 2


def test_the_cli_resolves_and_reports_errors_with_exit_2(projects, tmp_path, capsys):
    base = real_run([A, B])
    baseline_state(projects, base, decisions={1: {"tcms_id": "TC-1"}})
    d = write_run(tmp_path, real_run([A, ("/b2", "open b")]))
    cli.main(["state", "rebase", "--from-run", str(d), "--apply"])
    with pytest.raises(SystemExit) as stop:
        cli.main(["state", "resolve", "--project", "p", "--identity", "nope", "--drop"])
    assert stop.value.code == 2
    new = ident(real_run([A, ("/b2", "open b")]), 1)
    cli.main(["state", "resolve", "--project", "p", "--identity", ident(base, 1), "--to", new])
    assert project_state.load("p").flows[new].tcms_id == "TC-1" and project_state.load("p").orphans == {}


def test_the_console_of_a_crawl_names_the_confirmations_that_wait(projects, tmp_path, capsys, monkeypatch):
    orphaned_state(projects, tcms_id="TC-7")
    monkeypatch.setattr(cli, "_write_outputs", lambda *a, **k: None)
    run = real_run([A, ("/b2", "open b")])
    cli._finish_run(run, argparse.Namespace(out=str(tmp_path / "o"), tcms=None, gap_threshold=0.5, no_state=False, state_readonly=False))
    assert "1 confirmations await resolution" in capsys.readouterr().err


def test_an_orphan_nobody_settled_survives_the_next_rebase(projects):
    state, old, new = orphaned_state(projects, tcms_id="TC-7")
    again = real_run([A, ("/b2", "open b"), ("/c", "open c")])
    state_rebase.apply_plan(plan_for(state, again), state)
    after = project_state.load("p")
    assert after.orphans[old].tcms_id == "TC-7" and after.orphans[old].orphaned_by == "check"


def test_tcms_matches_pair_each_case_with_its_closest_possible_flow(monkeypatch):
    from flowscout import gap_analysis
    from flowscout.models import GapAnalysis, TcmsCoverage

    def case(tcms_id, *candidates):
        return TcmsCoverage(tcms_id=tcms_id, tcms_title="a", status="possible", matched_flow_id=None, score=0.0,
                            candidates=[{"identity": i, "possible": p} for i, p in candidates])

    gap = GapAnalysis(tcms_source="x", threshold=0.7, status="ok", tcms_coverage=[
        case("TC-1", ("first", True), ("second", True)), case("TC-2", ("weak", False)), case("TC-3")])
    seen = {}
    monkeypatch.setattr(gap_analysis, "analyze_gaps", lambda r, items, **kw: seen.update(kw) or gap)
    matches, note = state_rebase.tcms_matches_for(real_run([A, B]), [object()], 0.7)
    assert matches == {"TC-1": "first"} and note == ""
    assert seen["project_state"] is None                           # earlier confirmations are what is being re-attached


def test_a_gap_analysis_that_fails_leaves_the_other_candidate_sources(monkeypatch):
    from flowscout import gap_analysis

    def boom(*a, **k):
        raise RuntimeError("no embeddings key")
    monkeypatch.setattr(gap_analysis, "analyze_gaps", boom)
    matches, note = state_rebase.tcms_matches_for(real_run([A]), [object()], 0.7)
    assert matches == {} and "no embeddings key" in note and "structure and text" in note


# -------------------------------------------------------- an orphan found again by an ordinary crawl is restored
def test_an_ordinary_run_restores_an_orphan_with_its_confirmation_and_does_not_call_it_new(projects):
    from flowscout import change_detection
    state, old, new = orphaned_state(projects, tcms_id="TC-7", approved=True)
    back = real_run([A, B])                                       # the original B again: the orphan's own identity
    assert ident(back, 1) == old
    report = change_detection.detect_changes(back)
    assert report.restored_from_orphans == 1 and report.awaiting_resolution == 0
    assert all(e.identity != old for e in report.events)           # not "new"
    project_state.record_run(back, "r2")
    after = project_state.load("p")
    assert after.orphans == {} and after.flows[old].tcms_id == "TC-7" and after.flows[old].approved_for_codegen
    assert after.flows[old].orphaned_by is None and after.flows[old].candidates == []


def test_orphans_that_did_not_come_back_keep_waiting_and_the_counts_say_so(projects):
    from flowscout import change_detection
    state, old, new = orphaned_state(projects, tcms_id="TC-7")
    report = change_detection.detect_changes(real_run([A, ("/b2", "open b")]))
    assert report.restored_from_orphans == 0 and report.awaiting_resolution == 1
    again = ChangeReportRoundTrip(change_detection.detect_changes(real_run([A, B])))
    assert again.restored_from_orphans == 1


def test_the_console_and_the_report_say_what_was_restored(projects, tmp_path, capsys, monkeypatch):
    from flowscout import report as report_mod
    from flowscout.models import ChangeReport
    state, old, new = orphaned_state(projects, tcms_id="TC-7")
    monkeypatch.setattr(cli, "_write_outputs", lambda *a, **k: None)
    cli._finish_run(real_run([A, B]), argparse.Namespace(out=str(tmp_path / "o"), tcms=None, gap_threshold=0.5, no_state=False, state_readonly=False))
    assert "restored from orphans: 1" in capsys.readouterr().err
    html = report_mod._change_report_html(ChangeReport(project="p", baseline=False, restored_from_orphans=2))
    assert "Restored from orphans: 2" in html


def test_the_plan_counts_add_up_when_several_flows_share_one_identity(projects):
    """Flows and identities are told apart in the header and the categories sum to the identities of the run."""
    run = real_run([("/a", "Open A"), ("/b", "Open B"), ("/b", "Open B"), ("/c", "Open C")])
    old = real_run([("/a", "Open A"), ("/z", "Open Z")])
    project_state.record_run(old, "old")
    state = project_state.load(old.project, project_state.variant_of(old.config))
    plan = state_rebase.make_plan(state, run, "dir/r1")
    assert len(plan.observations) == 4 and len(plan.added) == 2          # /b once, not twice
    text = plan.render() if hasattr(plan, "render") else str(plan)
    assert "4 unique flows = 3 identities" in text
    assert "= 3 identities in the new baseline" in text
    assert len(plan.kept) + len(plan.added) == 3


def test_the_total_line_counts_restored_orphans(projects):
    run = real_run([("/a", "Open A"), ("/b", "Open B")])
    old = real_run([("/a", "Open A"), ("/b", "Open B")])
    project_state.record_run(old, "old")
    state = project_state.load(old.project, project_state.variant_of(old.config))
    rec = state.flows.pop(ident(old, 1))
    state.orphans[rec.identity] = rec
    plan = state_rebase.make_plan(state, run, "dir/r1")
    assert len(plan.kept) == 1 and len(plan.restored) == 1
    assert "= 2 identities in the new baseline" in str(plan.render() if hasattr(plan, "render") else plan)


def test_a_rebase_records_the_depth_mark(projects):
    state = baseline_state(projects, real_run([A]))
    new = real_run([A, B])
    new.flows[1].status = FlowStatus.BLOCKED
    new.flows[1].dedup_reason = "Truncated: max_depth limit reached with 1 further action(s) available from here"
    state_rebase.apply_plan(plan_for(state, new), state)
    after = project_state.load("p")
    assert [after.flows[ident(new, i)].stops_at for i in (0, 1)] == ["", "max_depth"]
