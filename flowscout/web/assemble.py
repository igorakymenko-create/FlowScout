"""What builds a run's config and starts, resumes or records a run from the web UI. Everything here can change what a
run produces or what a project remembers, so it stays in the crawl hash (build_info.py). The pages, the lists and the
reading of saved runs are in the view modules beside it (app.py, runs.py).

A run is a background thread: crawler.crawl() is synchronous (sync Playwright) and cannot run on the server's event loop.
"""
from __future__ import annotations

import json
import re
import tempfile
import threading
import time
import traceback
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import credentials
from .. import build_info, embeddings, flow_map, progress, redaction
from .. import personas as personas_module
from .. import project_state as project_state_module
from ..actions import api_wait_ms_from
from ..change_detection import detect_changes
from ..crawler import crawl, explore_combination, explore_combinations_pairwise, resume_flow, run_handoff_scenario
from ..defaults import (ACTION_TIMEOUT_MS, MAX_ACTION_REPEAT, MAX_BREADTH_PER_STATE, MAX_DEPTH, MAX_FLOWS,
                        MAX_STATES)
from ..gap_analysis import DEFAULT_THRESHOLD, analyze_gaps
from ..models import ChangeReport, GapAnalysis, RunResult
from ..redaction import MissingValues, shown
from ..run_loading import load_run
from ..report import keep_numbers, render_html
from .. import scenarios as scenarios_module
from ..semantic_dedup import DEFAULT_THRESHOLD as SEMANTIC_DEDUP_THRESHOLD, apply_semantic_dedup
from ..tcms import TcmsItem, load_tcms_csv

CONFIGS_DIR = Path("configs")


def config_path(name: str) -> Path:
    """Anything but letters, digits, - and _ is dropped, which rules path traversal out by construction."""
    safe = "".join(c for c in name.strip() if c.isalnum() or c in "-_")
    if not safe:
        raise ValueError("invalid config name")
    return CONFIGS_DIR / f"{safe}.json"


def stored_config(path: Path | None) -> dict | None:
    if path is None or not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def save_config(name: str, config: dict) -> str:
    path = config_path(name)
    config = credentials.from_page(config, stored_config(path))
    CONFIGS_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config, indent=2, ensure_ascii=False), encoding="utf-8")
    return path.stem


def delete_config(name: str) -> str:
    path = config_path(name)
    if not path.exists():
        raise FileNotFoundError(name)
    path.unlink()
    return path.stem


def create_run(config: dict, saved: str = "", baseline: str = "record", tcms_path: Optional[str] = None,
               gap_threshold: str | float | None = None, tcms_encoding: Optional[str] = None) -> str:
    """A run from what a page or a script sent: the config is completed here, then the run starts. ValueError says what
    is wrong before any browser opens; the case file, which this owns from now on, is removed in that case."""
    try:
        try:
            threshold = DEFAULT_THRESHOLD if gap_threshold in (None, "") else float(gap_threshold)
        except ValueError:
            raise ValueError("gap_threshold must be a number") from None
        if not config.get("start_url"):
            raise ValueError("start_url is required")
        if baseline not in ("check", "record", "compare"):
            raise ValueError('baseline must be "check", "record" or "compare"')
        config = credentials.from_page(config, stored_config(config_path(saved) if saved else None))
        redaction.resolve_env(config)                   # an unset variable is told now, not in the run's error
        config.setdefault("project", "run")
        config.setdefault("credentials", {})
        config.setdefault("limits", {"max_depth": MAX_DEPTH, "max_breadth_per_state": MAX_BREADTH_PER_STATE,
                                     "max_states": MAX_STATES, "max_flows": MAX_FLOWS,
                                     "max_action_repeat": MAX_ACTION_REPEAT, "action_timeout_ms": ACTION_TIMEOUT_MS})
        config.setdefault("allowed_domains", [])
        config.setdefault("embeddings_provider", embeddings.DEFAULT_PROVIDER)
        (embeddings.require if tcms_path else embeddings.warn_without_key)(config)
    except (ValueError, redaction.ConfigError) as exc:
        if tcms_path:
            Path(tcms_path).unlink(missing_ok=True)
        raise ValueError(str(exc)) from None
    try:
        return start_run(config, tcms_path=tcms_path, gap_threshold=threshold, tcms_encoding=tcms_encoding,
                         check=baseline == "check", keep=baseline == "compare")
    except AlreadyRunning:
        if tcms_path:
            Path(tcms_path).unlink(missing_ok=True)
        raise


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

RUNNING_FILE = "running.json"      # in the run's folder while it goes on; left behind by a server that died
FAILED_FILE = "failed.json"        # a run that raised: what it said, kept for after a restart


class AlreadyRunning(ValueError):
    """One thing at a time per project: two would write the same run or the same baseline."""

    def __init__(self, run_id: str, project: str):
        super().__init__(f"a run of {project} is already going: {run_id}")
        self.run_id = run_id


@dataclass
class Operation:
    """A run, or a continuation of one, that is going on now."""
    run_id: str
    key: str              # the project's state file: the same for everything that may touch one baseline
    project: str
    kind: str             # run | resume | resume all | combination | pairwise
    config: dict
    progress: progress.Progress


_active: dict[str, Operation] = {}


def _longest_wait_s(config: dict) -> float:
    try:
        limits = config.get("limits", {})
        return max(api_wait_ms_from(config), limits.get("action_timeout_ms", ACTION_TIMEOUT_MS)) / 1000
    except (ValueError, TypeError, AttributeError):
        return 0        # a bad setting: the run itself says so


def _claim(run_id: str, project: str, config: dict, kind: str) -> Operation:
    key = str(project_state_module.state_path(project, project_state_module.variant_of(config)))
    with _lock:
        for other in _active.values():
            if other.key == key or other.run_id == run_id:
                raise AlreadyRunning(other.run_id, project)
        operation = Operation(run_id, key, project, kind, config, progress.Progress(_longest_wait_s(config)))
        _active[run_id] = operation
    return operation


def _release(run_id: str) -> None:
    with _lock:
        _active.pop(run_id, None)


@contextmanager
def _continuing(run_id: str, run: RunResult, kind: str):
    operation = _claim(run_id, run.project, run.config, kind)
    try:
        with progress.watching(operation.progress):
            yield operation
    finally:
        _release(run_id)


def request_stop(run_id: str) -> Optional[bool]:
    """None: nothing of that run is going on. False: it is already writing its result."""
    with _lock:
        operation = _active.get(run_id)
    return None if operation is None else operation.progress.request_stop()


def _slugify(project: str) -> str:
    safe = "".join(c if c.isalnum() or c in "-_" else "-" for c in project.strip().lower())
    return safe.strip("-") or "run"


def start_run(config: dict, tcms_path: Optional[str] = None, gap_threshold: float = DEFAULT_THRESHOLD,
              tcms_encoding: Optional[str] = None, check: bool = False, keep: bool = False) -> str:
    """`tcms_path` (Aug 2026): attach a TCMS export at crawl-creation time
    so a single API call produces a complete report -- flows AND gap
    analysis -- with nothing left for a human to do afterward. The step
    that makes this usable from CI, not just the local operator UI: the
    post-hoc `/api/runs/{id}/gap` upload still exists for a run that
    didn't have one attached, but CI wants one request with one response
    it can check, not "start a crawl, poll for it, then make a second
    call and poll for THAT.\"

    `check`: compare with the project's baseline and record nothing into it. A project that has no baseline yet takes
    this run as its first one: there is nothing to lose, and without it no later run has anything to compare with.

    `keep`: record nothing whatever the project has -- the page's "compare only". A first run made so is saved
    later by save_as_baseline, if the operator says so."""
    project = config.get("project") or "run"
    run_id = f"{_slugify(project)}-{int(time.time())}-{uuid.uuid4().hex[:6]}"
    handle = RunHandle(run_id=run_id, config=config)
    _claim(run_id, project, config, "run")
    try:
        out_dir = RUNS_DIR / run_id
        out_dir.mkdir(parents=True, exist_ok=True)
        # the project and the time only: a config can hold credentials, and nothing of it is needed to say
        # "interrupted"
        (out_dir / RUNNING_FILE).write_text(json.dumps({"project": project, "started_at": handle.started_at}),
                                            encoding="utf-8")
    except OSError:
        _release(run_id)
        raise
    with _lock:
        _runs[run_id] = handle
    threading.Thread(target=_execute, args=(run_id, config, tcms_path, gap_threshold, tcms_encoding, check, keep),
                     daemon=True).start()
    return run_id


def _execute(run_id: str, config: dict, tcms_path: Optional[str] = None,
             gap_threshold: float = DEFAULT_THRESHOLD, tcms_encoding: Optional[str] = None,
             check: bool = False, keep: bool = False) -> None:
    handle = _runs[run_id]
    out_dir = RUNS_DIR / run_id
    operation = _active.get(run_id) or _claim(run_id, config.get("project") or "run", config, "run")
    watched = operation.progress
    failed = None
    try:
        # A "handoff" config runs the scripted multi-actor orchestrator
        # instead of the ordinary autonomous crawl -- see
        # run_handoff_scenario()'s own docstring. Everything downstream
        # (to_json, gap analysis, change detection, project_state,
        # report rendering) treats the RunResult identically either way.
        with progress.watching(watched):
            run = run_handoff_scenario(config) if config.get("handoff") else crawl(config)
        # From here the result is being written: a stop is refused. One that came after the last step of the walk
        # still counts -- a stopped run is never recorded.
        if watched.seal() and run.run_status == "complete":
            run.run_status = progress.STOPPED
        with progress.watching(watched):
            progress.stage(progress.COMPARING)
        run.built_by = build_info.describe(browser_version=getattr(run, "browser_version", ""))
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "flows.json").write_text(json.dumps(run.to_json(), indent=2), encoding="utf-8")

        gap: Optional[GapAnalysis] = None
        if tcms_path and run.run_status != progress.STOPPED:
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
        readonly = keep or (check and project_state_module.state_path(
            run.project, project_state_module.variant_of(run.config)).exists())
        if changes is not None and readonly:
            changes.state_recorded = False
        if changes is not None:
            (out_dir / "change_report.json").write_text(json.dumps(run.masked(changes.to_json()), indent=2), encoding="utf-8")

        with progress.watching(watched):
            progress.stage(progress.REPORT)
        (out_dir / "report.html").write_text(render_html(run, gap, changes, run_id=run_id,
                                                  scenarios=scenarios_module.stored(run, out_dir)), encoding="utf-8")
        # A run that was not compared (another primary locale, the application never reached) is not remembered
        # either: the command line does the same.
        if changes is not None and not changes.not_compared and not readonly:
            project_state_module.record_run(run, run_id=run_id)
        handle.summary = run.summary()
    except Exception as exc:
        failed = shown(f"{exc}\n\n{traceback.format_exc()[-2000:]}", True)
    finally:
        handle.finished_at = time.time()
        if tcms_path:
            Path(tcms_path).unlink(missing_ok=True)
        if failed is None and handle.summary is None:
            failed = "the run ended without a result"
        try:
            if failed is not None:
                (out_dir / FAILED_FILE).write_text(json.dumps(
                    {"project": config.get("project") or "run", "error": failed, "started_at": handle.started_at,
                     "finished_at": handle.finished_at}), encoding="utf-8")
            (out_dir / RUNNING_FILE).unlink(missing_ok=True)
        finally:
            # in one step: who sees it gone from what is running finds it ended, and may start the next one
            with _lock:
                handle.error = failed
                handle.status = "done" if failed is None else "error"
                _active.pop(run_id, None)


def get_run_dir(run_id: str) -> Path:
    return RUNS_DIR / run_id


def _load_run(run_id: str, require: str = "") -> RunResult:
    """A saved run with its credential values put back from the config this server started it with. After a restart
    the server no longer has it: a replay then asks for a new run."""
    handle = _runs.get(run_id)
    try:
        run = load_run(get_run_dir(run_id), config=handle.config if handle else None, require=require)
        if require == "resume":
            keep_numbers(run)               # more paths may come: those shown so far keep their numbers
        return run
    except MissingValues as exc:            # its own words name --config, which this page has no way to give
        raise MissingValues(f"{require}: this server no longer holds the credential values of this run (it was "
                            "restarted since): start a new run from the saved config") from exc


def _load_change_report(out_dir: Path) -> Optional[ChangeReport]:
    path = out_dir / "change_report.json"
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    return ChangeReport.from_json(data)     # every field: a report drawn again must say what the first one said


def download_report(run_id: str) -> tuple[str, str]:
    """(file name, HTML) of a report to keep or send: one file that needs neither FlowScout nor the network, so
    nothing in it calls back. Drawn from the run's saved, masked files."""
    out_dir = get_run_dir(run_id)
    if not (out_dir / "flows.json").exists():
        raise FileNotFoundError(f"no completed run at {run_id}")
    run = _load_run(run_id)
    gap_path = out_dir / "gap_analysis.json"
    gap = GapAnalysis.from_json(json.loads(gap_path.read_text(encoding="utf-8"))) if gap_path.exists() else None
    html = render_html(run, gap, _load_change_report(out_dir), scenarios=scenarios_module.stored(run, out_dir))
    project = re.sub(r"[^A-Za-z0-9_-]+", "-", run.project).strip("-") or "project"
    return f"{project}-{str(run.started_at)[:10]}-report.html", html


def map_page(run_id: str) -> str:
    """The map of one run, as `flowscout map` draws it."""
    out_dir = get_run_dir(run_id)
    if not (out_dir / "flows.json").exists():
        raise FileNotFoundError(f"no completed run at {run_id}")
    run = flow_map.load_run(out_dir)
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "map.html"
        flow_map.write(out, [(flow_map.default_label(run), run, out_dir)], name=run.project)
        return out.read_text(encoding="utf-8")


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

    with _continuing(run_id, run, "resume") as operation:
        run = _load_run(run_id, require="resume")             # as it is now that nothing else can write it
        flow = next(f for f in run.flows if f.id == flow_id)
        before = run.summary()
        credentials = _credentials_for_persona(run.config, flow.persona)
        try:
            resume_flow(run, flow, limit_overrides, credentials)
        except progress.Stopped:                              # nothing is written: the run is as it was
            return {"run": _load_run(run_id, require="resume"), "delta": _flow_delta(before, before),
                    "stopped": True}
        if operation.progress.seal():                         # stopped in its last seconds
            return {"run": _load_run(run_id, require="resume"), "delta": _flow_delta(before, before),
                    "stopped": True}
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

    with _continuing(run_id, _load_run(run_id, require="resume"), "resume all") as operation:
        run = _load_run(run_id, require="resume")
        before = run.summary()
        targets = [f for f in run.flows if f.resumable]
        results: list[dict] = []
        stopped = False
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
            except progress.Stopped:
                # the flow in progress is dropped: the file holds what the finished ones added
                run, stopped = _load_run(run_id, require="resume"), True
                break
            except Exception as exc:
                # One flow failing to resume (a genuine site error, not a
                # bug in this loop) shouldn't lose whatever the rest of the
                # batch already accomplished -- recorded per-flow instead
                # of aborting the whole run.
                results.append({"flow_id": flow.id, "status": "error", "detail": shown(str(exc), True)[:300]})
            # Written after EACH flow, not only once at the end -- so a
            # crash or timeout partway through a large batch doesn't lose
            # whatever earlier flows in it already succeeded.
            if not operation.progress.commit(lambda: flows_path.write_text(
                    json.dumps(run.to_json(), indent=2), encoding="utf-8")):
                run, stopped = _load_run(run_id, require="resume"), True     # stopped in its last seconds
                results.pop()
                break

        stopped = operation.progress.seal() or stopped      # from here a stop is refused
        sem_cfg = run.config.get("semantic_dedup", {})
        if sem_cfg.get("enabled", True) and not stopped:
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
    return {"run": run, "results": results, "delta": _flow_delta(before, run.summary()),
            **({"stopped": True} if stopped else {})}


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

    with _continuing(run_id, run, "combination") as operation:
        run = _load_run(run_id, require="resume")
        before = run.summary()
        credentials = _credentials_for_persona(run.config, persona_name)
        try:
            explore_combination(run, state_fp, candidate_indices, limit_overrides, credentials, persona_name)
        except progress.Stopped:                              # nothing is written
            return {"run": _load_run(run_id, require="resume"), "delta": _flow_delta(before, before),
                    "stopped": True}
        if operation.progress.seal():                         # stopped in its last seconds
            return {"run": _load_run(run_id, require="resume"), "delta": _flow_delta(before, before),
                    "stopped": True}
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

    with _continuing(run_id, run, "pairwise") as operation:
        run = _load_run(run_id, require="resume")
        before = run.summary()
        credentials = _credentials_for_persona(run.config, persona_name)
        try:
            pairwise_summary = explore_combinations_pairwise(run, state_fp, limit_overrides, credentials, persona_name)
        except progress.Stopped:                              # nothing is written
            return {"run": _load_run(run_id, require="resume"), "delta": _flow_delta(before, before),
                    "stopped": True, "pairwise": {"groups": [], "group_sizes": [], "full_factorial_size": 0, "combinations_tried": 0, "results": []}}
        if operation.progress.seal():                         # stopped in its last seconds
            return {"run": _load_run(run_id, require="resume"), "delta": _flow_delta(before, before),
                    "stopped": True, "pairwise": {"groups": [], "group_sizes": [], "full_factorial_size": 0,
                                "combinations_tried": 0, "results": []}}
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


def save_as_baseline(run_id: str) -> None:
    """Record a finished run as the FIRST baseline of its project: the run was made with "compare only" and there
    was nothing to compare with. A project that has a baseline by now is left alone."""
    out_dir = get_run_dir(run_id)
    if not (out_dir / "flows.json").exists():
        raise FileNotFoundError(f"no completed run at {run_id}")
    with _continuing(run_id, _load_run(run_id, require="baseline"), "baseline"):
        run = _load_run(run_id, require="baseline")
        if run.run_status != "complete":
            raise ValueError("this run did not finish: it cannot be a baseline")
        if project_state_module.state_path(run.project, project_state_module.variant_of(run.config)).exists():
            raise ValueError("this project has a baseline already")
        gap_path = out_dir / "gap_analysis.json"
        gap = GapAnalysis.from_json(json.loads(gap_path.read_text(encoding="utf-8"))) if gap_path.exists() else None
        changes = detect_changes(run, gap)
        if changes.not_compared:
            raise ValueError(changes.not_compared)
        project_state_module.record_run(run, run_id=run_id)
        (out_dir / "change_report.json").write_text(json.dumps(run.masked(changes.to_json()), indent=2), encoding="utf-8")
        (out_dir / "report.html").write_text(render_html(run, gap, changes, run_id=run_id,
                                                  scenarios=scenarios_module.stored(run, out_dir)), encoding="utf-8")


def confirm_tcms_link(project: str, identity: str, tcms_id: str, variant: str = "") -> None:
    state = project_state_module.load(project, variant)
    state.confirm_tcms_link(identity, tcms_id)
    project_state_module.save(state)


def set_approved(project: str, identity: str, approved: bool, variant: str = "") -> None:
    state = project_state_module.load(project, variant)
    state.set_approved(identity, approved)
    project_state_module.save(state)
