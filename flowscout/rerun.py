"""`flowscout rerun` (Stage 5b): replay the flows a blast file selected against the live app and RECORD
what every step did. Nothing is compared or judged here: the verdicts (Stage 5c, `verify`) live
elsewhere, so the way they are reached can change without re-running an experiment.

What is written, `rerun.json` (`flowscout-rerun/1`):
  - a header that lets `verify` refuse to compare things that are not comparable: the reference
    run (path, run id, a hash of its STRUCTURE), the blast file (a hash of its bytes), the
    parameters, the label (control or fault), the FlowScout commit, the times;
  - the backend the reference run was configured with (`otel_backend`, no secret: the NAME of the environment
    variable) and `otel_status`: the footprint read pass at the end of a rerun, like a crawl's, fills each
    step's `observation.backend_footprint`; `flowscout footprint --rerun` can repeat it later;
  - per flow, per step: what the step was in the reference, whether it ran, failed, was not reached,
    or was withheld and why, and (for steps that ran) the observation: API calls, trace ids, answer
    status, the state it left behind and its validation signals.

Safe by default: a step the reference classed as mutating is NOT run unless `include_mutating`; a
destructive one never is. A flow is replayed up to the first step that cannot be (withheld, never
executed in the reference); the steps after it are "not reached".

Not part of identity: this module imports nothing that decides a fingerprint, a flow identity,
dedup or change detection, and nothing in them imports it.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import time
from pathlib import Path

from types import SimpleNamespace

from . import blast as blast_mod
from . import otel
from .models import Risk, RunResult

FORMAT = "flowscout-rerun/1"
DEFAULT_WAIT_MS = 10_000
LABELS = ("control", "fault")
HANDOFF_NOTE = "Multi-actor handoff scenario"

# the status of a step in a rerun
RAN, FAILED, NOT_REACHED = "ran", "failed", "not_reached"
WITHHELD_MUTATING, WITHHELD_DESTRUCTIVE = "withheld_mutating", "withheld_destructive"
NOT_EXECUTED_IN_REFERENCE = "not_executed_in_reference"
HANDOFF_NOT_REPLAYED = "handoff_not_replayed"


class RerunError(ValueError):
    """The rerun cannot start (the inputs do not belong together, or are unreadable)."""


def sha256_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def load_blast(path: Path) -> dict:
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RerunError(f"cannot read {path}: {exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("set"), dict):
        raise RerunError(f"{path} has no replay set: write it with `flowscout blast --component ...` "
                         "(a blast.json from before Stage 5b cannot be replayed)")
    return doc


def check_reference(run: RunResult, blast_doc: dict) -> None:
    """The blast file must have been drawn from THIS run, or its flow ids mean something else."""
    ref = (blast_doc["set"].get("reference") or {})
    here = blast_mod.structure_hash(run)
    if ref.get("structure_sha256") != here:
        raise RerunError("this blast file was drawn from a different run than the one given with --run "
                         f"(its reference: run id {ref.get('run_id') or '-'!r}, structure {str(ref.get('structure_sha256'))[:12]}; "
                         f"this run: run id {run.run_id or '-'!r}, structure {here[:12]})")


def set_groups(blast_doc: dict) -> list[tuple[int, str]]:
    """(flow id, group) in a fixed order: touched, unknown, negative."""
    s = blast_doc["set"]
    out = [(fid, "touched") for fid in s.get("touched", [])]
    out += [(fid, "unknown") for fid in s.get("unknown", [])]
    out += [(fid, "negative") for fid in (s.get("negatives") or {}).get("flows", [])]
    ids = [fid for fid, _ in out]
    if len(ids) != len(set(ids)):
        raise RerunError("a flow appears in two groups of the replay set")
    return out


# ----------------------------------------------------------------------------- the plan

def plan_flow(flow, include_mutating: bool) -> dict:
    """Which steps of a flow can be replayed, and why the others cannot. The runnable steps are a
    PREFIX of the flow: the first step that cannot run ends it (a later step needs the state the
    earlier one would have made)."""
    steps = []
    stop = ""                                   # why the flow's replay ends before its last step
    handoff = flow.origin_note == HANDOFF_NOTE
    for i, t in enumerate(flow.transitions):
        status, why = "", ""
        if stop:
            status, why = NOT_REACHED, f"after step {len(steps)}: {stop}"
        elif handoff:
            status, why = HANDOFF_NOT_REPLAYED, ("a handoff flow continues a session captured by earlier steps of its "
                                                 "scenario and cannot be replayed from the start page alone")
            stop = "handoff flow"
        elif t.outcome not in ("ok", "revisit"):
            status, why = NOT_EXECUTED_IN_REFERENCE, f"the reference crawl did not execute this step (outcome {t.outcome})"
            stop = why
        elif t.risk == Risk.DESTRUCTIVE:
            status, why = WITHHELD_DESTRUCTIVE, "a destructive step is never replayed"
            stop = why
        elif t.risk == Risk.MUTATING and not include_mutating:
            status, why = WITHHELD_MUTATING, "a mutating step: run with --include-mutating to replay it"
            stop = why
        steps.append({
            "index": i, "label": t.action_label, "signature": t.action_norm_signature,
            "risk": t.risk.value, "reference_outcome": t.outcome, "reference_from_fp": t.from_fp,
            "reference_to_fp": t.to_fp, "status": status or "pending", "why": why, "observation": None,
        })
    return {"flow_id": flow.id, "persona": flow.persona, "origin_note": flow.origin_note,
            "reference_steps": len(flow.transitions), "steps": steps,
            "runnable": sum(1 for _ in _prefix(steps))}


def _prefix(steps: list):
    """The runnable steps. They must be a PREFIX of the flow (everything after the first step that cannot run is
    not pending): the replay hands the runner `transitions[:n]`, so a gap would replay the wrong steps. Checked,
    not assumed: a change to how statuses are assigned that breaks it fails here, loudly."""
    ended = False
    for s in steps:
        if s["status"] != "pending":
            ended = True
        elif ended:
            raise AssertionError(f"runnable steps are not a prefix: step {s['index']} is pending after a step that cannot run")
        else:
            yield s


# --------------------------------------------------------------------------------- the replay

def _credentials(config: dict) -> dict[str, dict]:
    personas = config.get("personas") or [{"name": "default", "credentials": config.get("credentials", {})}]
    return {p.get("name", "default"): p.get("credentials", {}) for p in personas}


def _replay_config(run: RunResult, wait_ms: int) -> dict:
    """The reference run's own config (already carrying the sandbox card fields and the personas), with what a
    rerun needs on: tagging and recording on every step, and the wait ceiling asked for."""
    cfg = dict(run.config)
    cfg["otel_propagation"] = True
    cfg["record_api_calls"] = True
    cfg["limits"] = {**(run.config.get("limits") or {}), "api_wait_ms": wait_ms}
    return cfg


def _observation(o) -> dict:
    return {"api_calls": o.api_calls, "api_calls_truncated": o.api_calls_truncated, "trace_ids": o.trace_ids,
            "trace_note": o.trace_note, "own_trace_id": o.own_trace_id, "response_status": o.response_status,
            "state_fp": o.state_fp, "url_pattern": o.url_pattern, "validation_errors": o.validation_errors,
            "captcha_detected": o.captcha_detected, "state_note": o.state_note,
            "backend_footprint": None}


def apply_log(plan: dict, log: list, checkpoints: list) -> None:
    """Write what a replay observed into the plan: each runnable step is ran / failed / not reached."""
    runnable = [s for s in plan["steps"] if s["status"] == "pending"]
    for step, obs in zip(runnable, log):
        if obs.error:
            step["status"], step["why"] = FAILED, obs.error
        else:
            step["status"] = RAN
        step["observation"] = _observation(obs)
    for step in runnable[len(log):]:
        step["status"] = NOT_REACHED
    failed = next((s for s in runnable if s["status"] == FAILED), None)
    for step in runnable:
        if step["status"] == NOT_REACHED:
            step["why"] = (f"step {failed['index'] + 1} failed" if failed
                           else "the start page could not be loaded" if not log else "the replay stopped")
    plan["checkpoints"] = [{"kind": c.kind, "message": c.message, "detail": c.detail} for c in checkpoints]


def real_runner(browser):
    """The replay of one flow's runnable steps in a fresh browser context (the crawl's own `_run_path`)."""
    from .crawler import _run_path

    def run(transitions: list, cfg: dict, credentials: dict, scratch: RunResult):
        log: list = []
        _run_path(browser, cfg, transitions, scratch, credentials, step_log=log)
        return log
    return run


def flowscout_commit() -> dict:
    """The commit this FlowScout is, and whether it has uncommitted changes ("" / None when it is not a checkout)."""
    here = Path(__file__).resolve().parent.parent
    try:
        commit = subprocess.run(["git", "-C", str(here), "rev-parse", "--short", "HEAD"], capture_output=True,
                                text=True, timeout=10).stdout.strip()
        dirty = bool(subprocess.run(["git", "-C", str(here), "status", "--porcelain", "--", "flowscout"],
                                    capture_output=True, text=True, timeout=10).stdout.strip())
        return {"commit": commit, "dirty": dirty if commit else None}
    except (OSError, subprocess.SubprocessError):
        return {"commit": "", "dirty": None}


class _StepView:
    """A rerun step seen the way `otel.read_footprints` reads a crawl step: its trace ids, its API calls and a
    `backend_footprint` that is read from and written to the step's observation."""

    def __init__(self, step: dict, persona: str):
        self._obs = step["observation"]
        self.trace_ids = self._obs.get("trace_ids") or []
        self.api_calls = self._obs.get("api_calls")
        self.from_fp = step.get("reference_from_fp")
        self.action_norm_signature = step.get("signature")
        self.persona = persona

    @property
    def backend_footprint(self):
        return self._obs.get("backend_footprint")

    @backend_footprint.setter
    def backend_footprint(self, value):
        self._obs["backend_footprint"] = value


def _views(doc: dict):
    flows = [SimpleNamespace(persona=f.get("persona", ""), transitions=[
        _StepView(s, f.get("persona", "")) for s in f["steps"]
        if s.get("observation") and s["observation"].get("trace_ids")]) for f in doc["flows"]]
    return SimpleNamespace(flows=flows)


def read_footprints_into(doc: dict, block, **kw) -> str:
    """Ask the trace backend what each traced step of the rerun touched and write it into the steps. Never
    raises: a missing config, an unreachable backend or a bug ends as an `otel_status`. Safe to repeat (a step
    already complete is not read again, a worse reading never replaces a better one). `kw` is for tests."""
    if not block:
        status = "skipped: the reference run's config has no otel_backend"
    else:
        try:
            status = otel.read_footprints(_views(doc), otel.backend_from_config(block), **kw)
        except otel.OtelBackendError as exc:
            status = f"unavailable: {exc}"
        except Exception as exc:
            status = f"error: {type(exc).__name__}"
    doc["otel_status"] = status
    return status


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def rerun(run: RunResult, run_dir, blast_doc: dict, blast_path, label: str, include_mutating: bool, wait_ms: int,
          runner, progress=lambda text: None, footprint=None) -> dict:
    """Replay the set and return the `rerun.json` document. `runner(transitions, cfg, credentials, scratch)`
    returns the step log; the real one drives a browser, a test passes its own. `footprint(doc)`, if given, is the
    footprint read pass that ends the rerun (it writes `otel_status`)."""
    from .crawler import BrowserClosed
    if label not in LABELS:
        raise RerunError(f"--label must be one of {', '.join(LABELS)}")
    check_reference(run, blast_doc)
    by_id = {f.id: f for f in run.flows}
    groups = set_groups(blast_doc)
    missing = [fid for fid, _ in groups if fid not in by_id]
    if missing:
        raise RerunError(f"flow(s) {missing} of the replay set are not in this run")
    cfg = _replay_config(run, wait_ms)
    creds = _credentials(run.config)
    doc = {
        "format": FORMAT, "label": label,
        "reference": {"run": str(run_dir), "run_id": run.run_id or "", "structure_sha256": blast_mod.structure_hash(run)},
        "blast": {"path": str(blast_path), "sha256": sha256_file(blast_path), "component": blast_doc["set"].get("component"),
                  "negatives": blast_doc["set"].get("negatives")},
        "params": {"wait_ms": wait_ms, "include_mutating": include_mutating, "flowscout": flowscout_commit()},
        "otel_backend": run.config.get("otel_backend") or None, "otel_status": "not run",
        "started_at": _now(), "finished_at": "", "run_status": "complete", "notes": [], "flows": [],
    }
    if run.config.get("record_api_calls") is False:
        doc["notes"].append("API calls were recorded for this rerun although record_api_calls is off in the "
                            "reference run's config: a rerun always records them")
    stopped = ""
    for n, (fid, group) in enumerate(groups, 1):
        flow = by_id[fid]
        plan = plan_flow(flow, include_mutating)
        plan["group"] = group
        plan["started_at"], plan["finished_at"] = "", ""
        if stopped:
            for s in plan["steps"]:
                if s["status"] == "pending":
                    s["status"], s["why"] = NOT_REACHED, stopped
            plan["replayed"] = False
        elif plan["runnable"] == 0:
            plan["replayed"] = False
        else:
            progress(f"flow {fid} ({group}, {n}/{len(groups)}): {plan['runnable']} of {len(flow.transitions)} step(s)")
            plan["started_at"] = _now()
            scratch = RunResult(project=run.project, start_url=run.start_url, config=cfg)
            try:
                log = runner(flow.transitions[:plan["runnable"]], cfg, creds.get(flow.persona, {}), scratch)
                apply_log(plan, log, scratch.checkpoints)
                plan["replayed"] = True
            except BrowserClosed as exc:
                stopped = f"the browser closed: {str(exc)[:300]}"
                doc["run_status"] = f"stopped: {stopped}"
                for s in plan["steps"]:
                    if s["status"] == "pending":
                        s["status"], s["why"] = NOT_REACHED, stopped
                plan["replayed"] = False
            except Exception as exc:                 # one flow's crash must not lose the others' observations
                why = f"the replay of this flow crashed: {type(exc).__name__}: {str(exc)[:300]}"
                for s in plan["steps"]:
                    if s["status"] == "pending":
                        s["status"], s["why"] = NOT_REACHED, why
                plan["replayed"] = False
                plan["crashed"] = why
            plan["finished_at"] = _now()
        doc["flows"].append(plan)
    doc["finished_at"] = _now()
    if footprint is not None:
        progress("reading the backend footprint ...")
        footprint(doc)
    return doc
