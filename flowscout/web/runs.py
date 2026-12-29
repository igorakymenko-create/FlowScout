"""Run lifecycle management for the local operator UI.

No job queue, no database -- this is a single local process. A run is a
background thread (crawler.crawl() is synchronous/blocking, built on
sync Playwright, so it can't run directly on FastAPI's event loop
without freezing every other request). State lives in memory while a
run is in flight and on disk (runs/<run_id>/) once it's written, so the
run list survives a server restart by re-scanning the directory.
"""
from __future__ import annotations

import json
import shutil
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .. import personas as personas_module
from .. import project_state as project_state_module
from ..change_detection import detect_changes
from ..crawler import crawl, explore_combination, explore_combinations_pairwise, resume_flow, run_handoff_scenario
from ..gap_analysis import DEFAULT_THRESHOLD, analyze_gaps
from ..models import ChangeEvent, ChangeReport, GapAnalysis, RunResult
from ..redaction import MissingValues, shown
from ..run_loading import load_run
from ..report import render_html
from .. import scenarios as scenarios_module
from ..semantic_dedup import DEFAULT_THRESHOLD as SEMANTIC_DEDUP_THRESHOLD, apply_semantic_dedup
from ..tcms import TcmsItem, load_tcms_csv

RUNS_DIR = Path("runs")


@dataclass
class RunHandle:
    run_id: str
    config: dict
    status: str = "running"  # running | done | error
    error: Optional[str] = None
    summary: Optional[dict] = None
    started_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None
    # Non-fatal: a bad TCMS file (or GEMINI_API_KEY not set) shouldn't lose
    # a completed crawl -- see _execute. Set only when a tcms_path was given
    # and gap analysis itself couldn't run; the crawl's own status is
    # unaffected.
    gap_error: Optional[str] = None


_runs: dict[str, RunHandle] = {}
_lock = threading.Lock()


def _slugify(project: str) -> str:
    safe = "".join(c if c.isalnum() or c in "-_" else "-" for c in project.strip().lower())
    return safe.strip("-") or "run"


def start_run(config: dict, tcms_path: Optional[str] = None, gap_threshold: float = DEFAULT_THRESHOLD,
              tcms_encoding: Optional[str] = None, check: bool = False) -> str:
    """`tcms_path` (Aug 2026): attach a TCMS export at crawl-creation time
    so a single API call produces a complete report -- flows AND gap
    analysis -- with nothing left for a human to do afterward. The step
    that makes this usable from CI, not just the local operator UI: the
    post-hoc `/api/runs/{id}/gap` upload still exists for a run that
    didn't have one attached, but CI wants one request with one response
    it can check, not "start a crawl, poll for it, then make a second
    call and poll for THAT.\"

    `check`: compare with the project's baseline and record nothing into it. A project that has no baseline yet takes
    this run as its first one: there is nothing to lose, and without it no later run has anything to compare with."""
    project = config.get("project") or "run"
    run_id = f"{_slugify(project)}-{int(time.time())}-{uuid.uuid4().hex[:6]}"
    handle = RunHandle(run_id=run_id, config=config)
    with _lock:
        _runs[run_id] = handle
    threading.Thread(target=_execute, args=(run_id, config, tcms_path, gap_threshold, tcms_encoding, check),
                     daemon=True).start()
    return run_id


def _execute(run_id: str, config: dict, tcms_path: Optional[str] = None,
             gap_threshold: float = DEFAULT_THRESHOLD, tcms_encoding: Optional[str] = None,
             check: bool = False) -> None:
    handle = _runs[run_id]
    out_dir = RUNS_DIR / run_id
    try:
        # A "handoff" config runs the scripted multi-actor orchestrator
        # instead of the ordinary autonomous crawl -- see
        # run_handoff_scenario()'s own docstring. Everything downstream
        # (to_json, gap analysis, change detection, project_state,
        # report rendering) treats the RunResult identically either way.
        run = run_handoff_scenario(config) if config.get("handoff") else crawl(config)
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "flows.json").write_text(json.dumps(run.to_json(), indent=2), encoding="utf-8")

        gap: Optional[GapAnalysis] = None
        if tcms_path:
            # A malformed TCMS file (or no GEMINI_API_KEY) must not lose an
            # otherwise-successful crawl -- same "degrade, don't fail the
            # whole run" convention as semantic dedup. analyze_gaps() itself
            # already degrades gracefully for a missing key; this catches
            # load_tcms_csv() raising on a genuinely bad file.
            try:
                tcms_items = load_tcms_csv(tcms_path, tcms_encoding)
                state = project_state_module.load(run.project, project_state_module.variant_of(run.config), run.masker)
                gap = analyze_gaps(run, tcms_items, tcms_source=tcms_path,
                                    threshold=gap_threshold, project_state=state)
                (out_dir / "gap_analysis.json").write_text(json.dumps(run.masked(gap.to_json()), indent=2), encoding="utf-8")
            except Exception as exc:
                handle.gap_error = shown(str(exc), True)[:500]
            # what the gap analysis sent is part of the run's record
            (out_dir / "flows.json").write_text(json.dumps(run.to_json(), indent=2), encoding="utf-8")

        # Must run before record_run() below overwrites what it compares
        # against. Runs AFTER gap analysis (Aug 2026) so a brand-new flow
        # that happens to match a TCMS item this same run gets linked in
        # the change report too, not left looking as unexplained as a
        # "new" flow with no TCMS attached at all -- see
        # detect_changes()'s own gap parameter.
        # A run that did not finish (its report says so on the first screen)
        # is neither compared with earlier runs nor remembered by the project.
        stopped = run.run_status != "complete"
        changes = None if stopped else detect_changes(run, gap)
        readonly = check and project_state_module.state_path(
            run.project, project_state_module.variant_of(run.config)).exists()
        if changes is not None and readonly:
            changes.state_recorded = False
        if changes is not None:
            (out_dir / "change_report.json").write_text(json.dumps(run.masked(changes.to_json()), indent=2), encoding="utf-8")

        (out_dir / "report.html").write_text(render_html(run, gap, changes, run_id=run_id,
                                                  scenarios=scenarios_module.stored(run, out_dir)), encoding="utf-8")
        if not stopped and not readonly:
            project_state_module.record_run(run, run_id=run_id)
        handle.summary = run.summary()
        handle.status = "done"
    except Exception as exc:
        handle.status = "error"
        handle.error = shown(f"{exc}\n\n{traceback.format_exc()[-2000:]}", True)
    finally:
        handle.finished_at = time.time()
        if tcms_path:
            Path(tcms_path).unlink(missing_ok=True)


def get_run_dir(run_id: str) -> Path:
    return RUNS_DIR / run_id


def _load_run(run_id: str, require: str = "") -> RunResult:
    """A saved run with its credential values put back from the config this server started it with. After a restart
    the server no longer has it: a replay then asks for a new run."""
    handle = _runs.get(run_id)
    try:
        return load_run(get_run_dir(run_id), config=handle.config if handle else None, require=require)
    except MissingValues as exc:            # its own words name --config, which this page has no way to give
        raise MissingValues(f"{require}: this server no longer holds the credential values of this run (it was "
                            "restarted since): start a new run from the saved config") from exc


def get_handle(run_id: str) -> Optional[RunHandle]:
    return _runs.get(run_id)


def delete_run(run_id: str) -> None:
    """Deletes a run's on-disk directory (runs/<run_id>/) and drops its
    in-memory handle, if any -- the only run-management operation this
    UI has at all today (Aug 2026): no pagination, no sort/filter by
    project, found missing entirely when asked directly. Deletion was
    the one worth building first (irreversible data hanging around
    forever is the actual pain point; browsing a long list is milder).

    Refuses a still-running crawl: `_execute()` only creates the output
    directory *after* `crawl()` returns, so there's nothing on disk to
    delete yet, and clearing the in-memory handle out from under a live
    background thread would just orphan it, not stop it -- this isn't a
    cancel feature.

    project_state/ (the durable, cross-run record keyed by project name,
    not run_id -- see M3.5) is deliberately untouched: it's meant to
    survive any single run's deletion by design, the same way it already
    survives a run simply aging out of the runs/ listing."""
    with _lock:
        handle = _runs.get(run_id)
        if handle is not None and handle.status == "running":
            raise ValueError("cannot delete a run that is still in progress")

    out_dir = RUNS_DIR / run_id
    existed_on_disk = out_dir.exists()
    if existed_on_disk:
        shutil.rmtree(out_dir)

    with _lock:
        existed_in_memory = _runs.pop(run_id, None) is not None

    if not existed_on_disk and not existed_in_memory:
        raise FileNotFoundError(f"no run '{run_id}'")


def _read_disk_run(run_id: str, d: Path) -> Optional[dict]:
    flows_path = d / "flows.json"
    if not flows_path.exists():
        return None
    try:
        data = json.loads(flows_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return {
        "run_id": run_id,
        "project": data.get("project", run_id),
        # `status` stays "done" -- a script polling for done/error must still end --
        # and `run_status` says when the run was cut short (its browser vanished);
        # the page shows that as "stopped", because a third of the data must not look done.
        "status": "done",
        "run_status": data.get("run_status") if data.get("run_status", "complete") != "complete" else None,
        "summary": data.get("summary"),
        "error": None,
        "started_at": data.get("started_at"),
        "finished_at": data.get("finished_at"),
        "has_report": (d / "report.html").exists(),
        "has_gap_analysis": (d / "gap_analysis.json").exists(),
        "has_change_report": (d / "change_report.json").exists(),
    }


def list_runs() -> list[dict]:
    by_id: dict[str, dict] = {}
    if RUNS_DIR.exists():
        for d in sorted(RUNS_DIR.iterdir()):
            if not d.is_dir():
                continue
            info = _read_disk_run(d.name, d)
            if info:
                by_id[d.name] = info
    with _lock:
        for run_id, h in _runs.items():
            if h.status == "running":
                by_id[run_id] = {
                    "run_id": run_id,
                    "project": h.config.get("project", run_id),
                    "status": "running",
                    "summary": None,
                    "error": None,
                    "started_at": h.started_at,
                    "finished_at": None,
                    "has_report": False,
                    "has_gap_analysis": False,
                    "has_change_report": False,
                }
            elif h.status == "error":
                by_id[run_id] = {
                    "run_id": run_id,
                    "project": h.config.get("project", run_id),
                    "status": "error",
                    "summary": None,
                    "error": h.error,
                    "started_at": h.started_at,
                    "finished_at": h.finished_at,
                    "has_report": False,
                    "has_gap_analysis": False,
                    "has_change_report": False,
                }
            # status == "done": the on-disk scan above already has it with full data.

    def sort_key(r: dict):
        return str(r.get("finished_at") or r.get("started_at") or "")

    return sorted(by_id.values(), key=sort_key, reverse=True)


def get_run_status(run_id: str) -> Optional[dict]:
    with _lock:
        h = _runs.get(run_id)
        if h and h.status != "done":
            return {
                "run_id": run_id, "status": h.status, "error": h.error, "summary": h.summary,
                "started_at": h.started_at, "finished_at": h.finished_at, "gap_error": h.gap_error,
            }
    info = _read_disk_run(run_id, RUNS_DIR / run_id)
    # gap_error only lives on the in-memory handle (not persisted to disk) --
    # surfaced here so a CI script polling this endpoint can tell "the crawl
    # finished but the TCMS file it was given couldn't be used" apart from
    # "no TCMS was ever attached", rather than both looking like a silent
    # has_gap_analysis: false.
    if info is not None and h is not None and h.gap_error:
        info["gap_error"] = h.gap_error
    return info


def _load_change_report(out_dir: Path) -> Optional[ChangeReport]:
    path = out_dir / "change_report.json"
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    return ChangeReport.from_json(data)     # every field: a report drawn again must say what the first one said


def run_gap_analysis(run_id: str, tcms_path: str, threshold: float = DEFAULT_THRESHOLD,
                     tcms_encoding: Optional[str] = None) -> GapAnalysis:
    out_dir = get_run_dir(run_id)
    flows_path = out_dir / "flows.json"
    if not flows_path.exists():
        raise FileNotFoundError(f"no completed run at {run_id}")
    run = _load_run(run_id)
    tcms_items: list[TcmsItem] = load_tcms_csv(tcms_path, tcms_encoding)
    state = project_state_module.load(run.project, project_state_module.variant_of(run.config), run.masker)
    gap = analyze_gaps(run, tcms_items, tcms_source=tcms_path, threshold=threshold, project_state=state)
    flows_path.write_text(json.dumps(run.to_json(), indent=2), encoding="utf-8")
    (out_dir / "gap_analysis.json").write_text(json.dumps(run.masked(gap.to_json()), indent=2), encoding="utf-8")
    # Regenerating report.html here shouldn't silently drop a change-report
    # section the original crawl already produced.
    changes = _load_change_report(out_dir)
    (out_dir / "report.html").write_text(render_html(run, gap, changes, run_id=run_id,
                                                  scenarios=scenarios_module.stored(run, out_dir)), encoding="utf-8")
    return gap


def _credentials_for_persona(config: dict, persona_name: str) -> dict:
    everyone = personas_module.of(config)
    for p in everyone:
        if p["name"] == persona_name:
            return p["credentials"]
    return personas_module.of({k: v for k, v in config.items() if k != "personas"})[0]["credentials"]


def _flow_delta(before: dict, after: dict) -> dict:
    """{flows_total/unique/duplicate/blocked} before vs after one
    operator action (resume/resume-all/explore-combination), as a
    caller-facing summary -- added directly from a real report: an
    operator ran "Resume all blocked flows" on 12 flows and it
    genuinely worked (98 new flows, 11 newly unique), but the response
    only ever said `{"summary": run.summary()}` -- aggregate totals for
    the WHOLE run, indistinguishable from "this action did nothing" to
    anyone who didn't already know the run's exact prior counts."""
    return {
        "new_flows": after["flows_total"] - before["flows_total"],
        "new_unique": after["flows_unique"] - before["flows_unique"],
        "new_duplicate": after["flows_duplicate"] - before["flows_duplicate"],
        "new_blocked": after["flows_blocked"] - before["flows_blocked"],
    }


def resume_flow_in_run(run_id: str, flow_id: int, limit_overrides: dict) -> dict:
    """Loads a completed run from disk, continues exploring from one
    specific BLOCKED (resumable) flow with adjusted limits (see
    crawler.resume_flow), and writes the result back in place -- same
    flows.json/report.html, extended rather than replaced (the original
    blocked flow stays as-is; new flows/states get appended).

    Synchronous, unlike start_run()'s background-thread + poll pattern:
    a resume continues from ONE already-reached state, not a whole site
    from scratch, so it's expected to be much shorter -- if that turns
    out wrong in practice, that's a real measurement to revisit this
    with, not a guess to build ahead of. The web layer awaits this via
    asyncio.to_thread (same pattern /api/detect-fields already uses for
    a similarly one-shot, synchronous Playwright call)."""
    out_dir = get_run_dir(run_id)
    flows_path = out_dir / "flows.json"
    if not flows_path.exists():
        raise FileNotFoundError(f"no completed run at {run_id}")
    run = _load_run(run_id, require="resume")

    flow = next((f for f in run.flows if f.id == flow_id), None)
    if flow is None:
        raise ValueError(f"no flow #{flow_id} in run {run_id}")

    before = run.summary()
    credentials = _credentials_for_persona(run.config, flow.persona)
    resume_flow(run, flow, limit_overrides, credentials)
    delta = _flow_delta(before, run.summary())

    flows_path.write_text(json.dumps(run.to_json(), indent=2), encoding="utf-8")

    # Gap analysis, if this run had one, is now stale relative to the
    # flows resume_flow() just added -- the original TCMS file isn't
    # kept around after the initial run (see _execute's own cleanup in
    # this file), so it can't be silently re-run here. Kept visible
    # rather than dropped (GapAnalysis.from_json), with the status line
    # saying so explicitly; a fresh POST /api/runs/{id}/gap re-attaches
    # a current one when the operator wants it.
    gap: Optional[GapAnalysis] = None
    gap_path = out_dir / "gap_analysis.json"
    if gap_path.exists():
        gap = GapAnalysis.from_json(json.loads(gap_path.read_text(encoding="utf-8")))
        gap.status += (" (stale: this run was extended by resuming a flow since this gap "
                        "analysis ran -- re-upload the TCMS to refresh it)")

    changes = _load_change_report(out_dir)
    (out_dir / "report.html").write_text(render_html(run, gap, changes, run_id=run_id,
                                                  scenarios=scenarios_module.stored(run, out_dir)), encoding="utf-8")
    return {"run": run, "delta": delta}


def resume_all_blocked_in_run(run_id: str, depth_increment: int = 5,
                               allow_mutating: Optional[bool] = None) -> dict:
    """Automates what "Resume this flow" already does, one flow at a
    time, for EVERY currently-resumable flow in one run, instead of an
    operator clicking through each one by hand.

    Deliberately sequential, not parallel -- and not just as an
    implementation shortcut. Every resume reads, mutates and writes
    back the SAME run.states/run.flows graph and the SAME on-disk
    flows.json (see resume_flow_in_run above); two of these running at
    once against the same run would race on that shared state and
    silently clobber whichever one wrote last. There genuinely is no
    "resume N at once" for a single run -- correctness requires exactly
    one at a time, which this just automates rather than working
    around.

    `depth_increment`: added to EACH flow's own current depth
    (`len(flow.transitions) + depth_increment`), not one flat
    `max_depth` applied to every flow -- resumable flows commonly sit
    at very different depths already, and a single shared number could
    easily do nothing for whichever ones it doesn't exceed. Mirrors the
    same `+ 5` default the single-flow "Resume this flow" box already
    suggests, just computed per flow instead of once.

    `allow_mutating`: applied uniformly to every flow in the batch when
    given -- covers the OTHER real resumable reason (a dead end from
    risk-policy/repeat-cap withholding, not depth truncation), which
    raising depth alone never fixes.

    Takes a snapshot of which flows are resumable BEFORE starting --
    deliberately does not chase newly-discovered blocked flows a
    resume in THIS batch might itself produce (e.g. a resumed flow
    hitting its own new max_depth truncation one level deeper). Bounded,
    predictable work per click; a second click picks up whatever's
    newly resumable afterward, with the operator able to see what
    happened in between rather than an uncontrolled cascade."""
    out_dir = get_run_dir(run_id)
    flows_path = out_dir / "flows.json"
    if not flows_path.exists():
        raise FileNotFoundError(f"no completed run at {run_id}")
    run = _load_run(run_id, require="resume")

    before = run.summary()
    targets = [f for f in run.flows if f.resumable]
    results: list[dict] = []
    for flow in targets:
        limit_overrides: dict = {"max_depth": len(flow.transitions) + depth_increment}
        if allow_mutating is not None:
            limit_overrides["allow_mutating"] = allow_mutating
        credentials = _credentials_for_persona(run.config, flow.persona)
        try:
            # run_semantic_dedup=False: semantic dedup re-embeds EVERY
            # currently-unique flow from scratch on each call (see
            # semantic_dedup.py) -- doing that after each of N resumes
            # in this loop would redundantly re-embed an ever-growing
            # flow list up to N times for one click. Run it ONCE, after
            # the whole batch, instead -- found directly from a live
            # report: a 12-flow "Resume all" hit Gemini's free-tier
            # DAILY quota (not just the per-minute one from before),
            # and this loop's own repeat-embedding was a real, avoidable
            # contributor to that, not just normal usage.
            resume_flow(run, flow, limit_overrides, credentials, run_semantic_dedup=False)
            results.append({"flow_id": flow.id, "status": "ok"})
        except Exception as exc:
            # One flow failing to resume (a genuine site error, not a
            # bug in this loop) shouldn't lose whatever the rest of the
            # batch already accomplished -- recorded per-flow instead
            # of aborting the whole run.
            results.append({"flow_id": flow.id, "status": "error", "detail": shown(str(exc), True)[:300]})
        # Written after EACH flow, not only once at the end -- so a
        # crash or timeout partway through a large batch doesn't lose
        # whatever earlier flows in it already succeeded.
        flows_path.write_text(json.dumps(run.to_json(), indent=2), encoding="utf-8")

    sem_cfg = run.config.get("semantic_dedup", {})
    if sem_cfg.get("enabled", True):
        try:
            apply_semantic_dedup(run, threshold=sem_cfg.get("threshold", SEMANTIC_DEDUP_THRESHOLD))
        except Exception as exc:  # never let a dedup-pass bug take down an otherwise-successful batch
            run.semantic_dedup_status = f"error on resume-all: {exc}"
        flows_path.write_text(json.dumps(run.to_json(), indent=2), encoding="utf-8")

    gap: Optional[GapAnalysis] = None
    gap_path = out_dir / "gap_analysis.json"
    if gap_path.exists():
        gap = GapAnalysis.from_json(json.loads(gap_path.read_text(encoding="utf-8")))
        gap.status += (" (stale: this run was extended by resuming blocked flows since this gap "
                        "analysis ran -- re-upload the TCMS to refresh it)")

    changes = _load_change_report(out_dir)
    (out_dir / "report.html").write_text(render_html(run, gap, changes, run_id=run_id,
                                                  scenarios=scenarios_module.stored(run, out_dir)), encoding="utf-8")
    return {"run": run, "results": results, "delta": _flow_delta(before, run.summary())}


def explore_combination_in_run(run_id: str, state_fp: str, candidate_indices: list[int],
                                limit_overrides: dict) -> dict:
    """Same shape as resume_flow_in_run() (loads from disk, mutates,
    writes back in place) but seeds from a user-chosen SET of is_choice
    candidates on one already-known state instead of an existing
    blocked flow's own path -- see crawler.explore_combination()'s own
    docstring for why this exists and what it deliberately doesn't do.

    Persona: a combination is anchored to a STATE, not a flow, and a
    state can in principle have been reached by more than one persona
    if personas converge -- but StateNode itself doesn't record which
    persona(s) reached it, only discovered_by_flow. Uses that flow's
    own persona (the one that originally discovered this exact state),
    same credentials-resolution reasoning as resume_flow_in_run above."""
    out_dir = get_run_dir(run_id)
    flows_path = out_dir / "flows.json"
    if not flows_path.exists():
        raise FileNotFoundError(f"no completed run at {run_id}")
    run = _load_run(run_id, require="resume")

    node = run.states.get(state_fp)
    if node is None:
        raise ValueError(f"no state {state_fp} in run {run_id}")
    persona_name = "default"
    if node.discovered_by_flow is not None:
        owner = next((f for f in run.flows if f.id == node.discovered_by_flow), None)
        if owner is not None:
            persona_name = owner.persona

    before = run.summary()
    credentials = _credentials_for_persona(run.config, persona_name)
    explore_combination(run, state_fp, candidate_indices, limit_overrides, credentials, persona_name)
    delta = _flow_delta(before, run.summary())

    flows_path.write_text(json.dumps(run.to_json(), indent=2), encoding="utf-8")

    gap: Optional[GapAnalysis] = None
    gap_path = out_dir / "gap_analysis.json"
    if gap_path.exists():
        gap = GapAnalysis.from_json(json.loads(gap_path.read_text(encoding="utf-8")))
        gap.status += (" (stale: this run was extended by testing a parameter combination since "
                        "this gap analysis ran -- re-upload the TCMS to refresh it)")

    changes = _load_change_report(out_dir)
    (out_dir / "report.html").write_text(render_html(run, gap, changes, run_id=run_id,
                                                  scenarios=scenarios_module.stored(run, out_dir)), encoding="utf-8")
    return {"run": run, "delta": delta}


def explore_combinations_pairwise_in_run(run_id: str, state_fp: str, limit_overrides: dict) -> dict:
    """Same shape as explore_combination_in_run() above, but seeds an
    automatically-generated PAIRWISE covering set of combinations
    across every is_choice group at `state_fp` instead of one
    human-chosen set -- see crawler.explore_combinations_pairwise()'s
    own docstring. Returns {"run", "delta", "pairwise": <the summary
    dict from explore_combinations_pairwise() itself>} so the caller
    can report which specific combinations found what, not just an
    aggregate delta."""
    out_dir = get_run_dir(run_id)
    flows_path = out_dir / "flows.json"
    if not flows_path.exists():
        raise FileNotFoundError(f"no completed run at {run_id}")
    run = _load_run(run_id, require="resume")

    node = run.states.get(state_fp)
    if node is None:
        raise ValueError(f"no state {state_fp} in run {run_id}")
    persona_name = "default"
    if node.discovered_by_flow is not None:
        owner = next((f for f in run.flows if f.id == node.discovered_by_flow), None)
        if owner is not None:
            persona_name = owner.persona

    before = run.summary()
    credentials = _credentials_for_persona(run.config, persona_name)
    pairwise_summary = explore_combinations_pairwise(run, state_fp, limit_overrides, credentials, persona_name)
    delta = _flow_delta(before, run.summary())

    flows_path.write_text(json.dumps(run.to_json(), indent=2), encoding="utf-8")

    gap: Optional[GapAnalysis] = None
    gap_path = out_dir / "gap_analysis.json"
    if gap_path.exists():
        gap = GapAnalysis.from_json(json.loads(gap_path.read_text(encoding="utf-8")))
        gap.status += (" (stale: this run was extended by testing pairwise parameter combinations since "
                        "this gap analysis ran -- re-upload the TCMS to refresh it)")

    changes = _load_change_report(out_dir)
    (out_dir / "report.html").write_text(render_html(run, gap, changes, run_id=run_id,
                                                  scenarios=scenarios_module.stored(run, out_dir)), encoding="utf-8")
    return {"run": run, "delta": delta, "pairwise": pairwise_summary}


def confirm_tcms_link(project: str, identity: str, tcms_id: str, variant: str = "") -> None:
    state = project_state_module.load(project, variant)
    state.confirm_tcms_link(identity, tcms_id)
    project_state_module.save(state)


def set_approved(project: str, identity: str, approved: bool, variant: str = "") -> None:
    state = project_state_module.load(project, variant)
    state.set_approved(identity, approved)
    project_state_module.save(state)
