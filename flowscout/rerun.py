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
import copy
import json
import re
import time
from pathlib import Path

from types import SimpleNamespace

from . import blast as blast_mod
from . import build_info
from . import otel
from . import run_notes
from .models import Risk, RunResult
from .network_guard import new_context as guarded_context, run_guard_for

FORMAT = "flowscout-rerun/1"
DEFAULT_WAIT_MS = 10_000
LABELS = ("control", "fault")
FAULT_KINDS = ("stopped", "errors", "latency", "other")      # said by the operator, never derived
HANDOFF_NOTE = "Multi-actor handoff scenario"

# the status of a step in a rerun
RAN, FAILED, NOT_REACHED = "ran", "failed", "not_reached"
WITHHELD_MUTATING, WITHHELD_DESTRUCTIVE = "withheld_mutating", "withheld_destructive"
NOT_EXECUTED_IN_REFERENCE = "not_executed_in_reference"
HANDOFF_NOT_REPLAYED = "handoff_not_replayed"
WITHHELD_HANDOFF = "withheld_handoff"
_HANDOFF_STEP = re.compile(r"^handoff step (\d+)/(\d+):")
_PLACEHOLDER = re.compile(r"\{(\w+)\}")


def is_handoff_flow(flow) -> bool:
    return flow.origin_note == HANDOFF_NOTE


def continues_a_handoff(flow) -> bool:
    """A flow explored AFTER a handoff step, from that step's live session."""
    return "after the handoff" in (flow.origin_note or "")


def handoff_step_number(flow) -> int | None:
    m = _HANDOFF_STEP.match(flow.dedup_reason or "")
    return int(m.group(1)) if m else None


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

def plan_flow(flow, include_mutating: bool, handoff_blocker: str = "") -> dict:
    """Which steps of a flow can be replayed, and why the others cannot. The runnable steps are a
    PREFIX of the flow: the first step that cannot run ends it (a later step needs the state the
    earlier one would have made). A handoff flow is one step of a scripted multi-actor scenario: it is
    replayed only with `include_mutating` (a scenario changes data, and its earlier steps must be re-run to
    make the session it continues), and only when `handoff_blocker` (from `plan_handoff`) is empty."""
    steps = []
    stop = ""                                   # why the flow's replay ends before its last step
    handoff, after = is_handoff_flow(flow), continues_a_handoff(flow)
    for i, t in enumerate(flow.transitions):
        status, why = "", ""
        if stop:
            status, why = NOT_REACHED, f"after step {len(steps)}: {stop}"
        elif after:
            status, why = HANDOFF_NOT_REPLAYED, ("explored after a handoff step, from that step's live session: it cannot "
                                                 "be replayed from the start page")
            stop = why
        elif handoff and not include_mutating:
            status, why = WITHHELD_HANDOFF, ("a handoff scenario changes data and must re-run its earlier steps: run "
                                             "with --include-mutating to replay it")
            stop = why
        elif handoff and handoff_blocker:
            status, why = HANDOFF_NOT_REPLAYED, handoff_blocker
            stop = why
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


def _replay_config(run: RunResult, wait_ms: int, include_mutating: bool = False) -> dict:
    """The reference run's own config (already carrying the sandbox card fields and the personas), with what a
    rerun needs on: tagging and recording on every step, and the wait ceiling asked for."""
    cfg = dict(run.config)
    cfg["otel_propagation"] = True
    cfg["record_api_calls"] = True
    if include_mutating:
        # The operator asked for the steps that change data: the guard that the reference run's `allow_mutating:
        # false` would set must not undo that. Without the flag the reference run's own setting stands.
        cfg["allow_mutating"] = True
    cfg["limits"] = {**(run.config.get("limits") or {}), "api_wait_ms": wait_ms}
    return cfg


def _observation(o) -> dict:
    return {"api_calls": o.api_calls, "api_calls_truncated": o.api_calls_truncated, "trace_ids": o.trace_ids,
            "trace_note": o.trace_note, "own_trace_id": o.own_trace_id, "response_status": o.response_status,
            "state_fp": o.state_fp, "url_pattern": o.url_pattern, "validation_errors": o.validation_errors,
            "captcha_detected": o.captcha_detected, "state_note": o.state_note, "outcome": o.verdict,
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


def plan_handoff(run: RunResult, flows: list) -> dict:
    """Which of the handoff `flows` (in the replay set) can be replayed, and why not. A scenario step can be
    replayed when the reference recorded its path and every step of that path ran there and is not destructive;
    a "find" step whose target depends on a value captured earlier ({name}) cannot (the search is not re-run).
    A flow also needs every EARLIER step of the scenario, because they make the session it continues."""
    scenario = (run.config.get("handoff") or {}).get("steps") or []
    creds = _credentials(run.config)
    recorded: dict[int, object] = {}
    for f in run.flows:
        n = handoff_step_number(f)
        if is_handoff_flow(f) and n is not None and scenario and re.match(rf"^handoff step \d+/{len(scenario)}:", f.dedup_reason):
            recorded.setdefault(n, f)
    problem: dict[int, str] = {}
    for n, step in enumerate(scenario, 1):
        f = recorded.get(n)
        if f is None:
            problem[n] = "the reference run recorded no flow for this scenario step (it failed there?)"
        elif any(t.outcome not in ("ok", "revisit") for t in f.transitions):
            problem[n] = "a step of it was not executed in the reference"
        elif any(t.risk == Risk.DESTRUCTIVE for t in f.transitions):
            problem[n] = "it contains a destructive step, which is never replayed"
        elif step.get("persona", "default") not in creds:
            problem[n] = f"unknown persona {step.get('persona', 'default')!r}"
        elif "find" in step and any(_PLACEHOLDER.search(str(step["find"].get(k, ""))) for k in ("contains", "search_from")):
            problem[n] = "its find target depends on a value captured by an earlier step; the search is not re-run"
    blockers: dict[int, str] = {}
    upto = 0
    for flow in flows:
        n = handoff_step_number(flow)
        if not scenario:
            blockers[flow.id] = "the reference run's config has no handoff scenario to re-run"
        elif n is None or n not in recorded or recorded[n].id != flow.id:
            blockers[flow.id] = "this flow does not match a step of the reference run's handoff scenario"
        else:
            bad = next((j for j in range(1, n + 1) if problem.get(j)), None)
            if bad is None:
                upto = max(upto, n)
            else:
                blockers[flow.id] = (f"scenario step {bad}: {problem[bad]}" if bad == n
                                     else f"it needs scenario step {bad} first, which cannot be replayed: {problem[bad]}")
    return {"steps": scenario, "recorded": recorded, "blockers": blockers, "upto": upto}


# Outcomes of a form submission that was judged not to have happened (step_effect.classify).
JUDGED = ("rejected", "blocked", "no-effect")


def cut_short(run: RunResult, groups: dict) -> list[dict]:
    """The reference run's flows that a replay cannot follow to the end because a step was judged not carried out
    there, with the reason. All of them, in the replay set or not: what is missing from an experiment has to be
    visible in its report."""
    scenario = (run.config.get("handoff") or {}).get("steps") or []
    out = []
    for flow in run.flows:
        if flow.status.value != "unique":
            continue
        i = next((i for i, t in enumerate(flow.transitions) if t.outcome in JUDGED), None)
        if i is None:
            continue
        t = flow.transitions[i]
        n = handoff_step_number(flow) if is_handoff_flow(flow) else None
        out.append({"flow_id": flow.id, "group": groups.get(flow.id, "not in the replay set"), "step": i + 1,
                    "label": t.action_label, "outcome": t.outcome, "reason": t.detail,
                    "steps_not_replayed": len(flow.transitions) - i,
                    "scenario_steps_never_run": list(range(n + 1, len(scenario) + 1)) if n else []})
    return out


def cut_short_lines(entries: list[dict]) -> list[str]:
    lines = []
    for e in entries:
        more = e["scenario_steps_never_run"]
        lines.append(f"flow {e['flow_id']} ({e['group']}): cut short at step {e['step']}, {e['outcome']} in the reference run"
                     + (f" - {e['reason']}" if e["reason"] else "") + f"; {e['steps_not_replayed']} step(s) not replayed"
                     + (f"; scenario step(s) {', '.join(map(str, more))} never ran there" if more else ""))
    return lines


def real_handoff_runner(browser):
    """Re-run a handoff scenario's steps 1..upto IN ORDER (each in its own fresh context, with the session an
    earlier step captured), replaying each step's recorded path with the step log. Mirrors
    `run_handoff_scenario` for the step kinds it can replay: a seed_url (placeholders filled from the values
    captured in THIS replay), a recorded find path; `capture` and `capture_session` as there. Returns
    {step number: {"log", "checkpoints", "error"}}; the scenario stops at the first step that fails."""
    from .actions import Waits, load_and_wait, perform_action, step_meta
    from .crawler import _run_path

    def run(cfg: dict, steps: list, recorded: dict, upto: int, creds_by_persona: dict) -> dict:
        values: dict[str, str] = {}
        sessions: dict[str, dict] = {}
        results: dict[int, dict] = {}
        timeout = (cfg.get("limits") or {}).get("action_timeout_ms", 8000)
        for n in range(1, upto + 1):
            step, flow = steps[n - 1], recorded[n]
            res = results[n] = {"log": [], "checkpoints": [], "error": ""}
            creds = creds_by_persona.get(step.get("persona", "default"), {})
            storage = step.get("storage_state")
            if isinstance(storage, str) and _PLACEHOLDER.fullmatch(storage):
                name = _PLACEHOLDER.fullmatch(storage).group(1)
                if name not in sessions:
                    res["error"] = f"no captured session named {name!r}"
                    return results
                storage = sessions[name]
            step_cfg = {**cfg, "storage_state": storage}
            path = list(flow.transitions)
            if "seed_url" in step and _PLACEHOLDER.search(step["seed_url"]):
                try:
                    url = _PLACEHOLDER.sub(lambda m: str(values[m.group(1)]), step["seed_url"])
                except KeyError as exc:
                    res["error"] = f"references {{{exc.args[0]}}}, never captured by an earlier step"
                    return results
                first = copy.copy(path[0])
                meta = json.loads(first.replay_meta)
                meta["href"] = url
                first.replay_meta = json.dumps(meta)
                path[0] = first
            scratch = RunResult(project=cfg.get("project", ""), start_url=cfg.get("start_url", ""), config=cfg)
            final = _run_path(browser, step_cfg, path, scratch, creds, step_log=res["log"])
            res["checkpoints"] = scratch.checkpoints
            if final is None:
                res["error"] = (res["log"][-1].error if res["log"] and res["log"][-1].error
                                else "the start page could not be loaded")
                return results
            capture = step.get("capture")
            if capture:
                m = re.search(capture["pattern"], final.raw_url)
                if not m:
                    res["error"] = f"the capture pattern {capture['pattern']!r} did not match {final.raw_url!r}"
                    return results
                values[capture["as"]] = m.group(1) if m.groups() else m.group(0)
            name = step.get("capture_session")
            if name:
                context = guarded_context(browser, cfg, run_guard_for(scratch, cfg), storage)
                try:
                    page = context.new_page()
                    load_and_wait(page, cfg["start_url"], cfg, run=scratch)
                    for tr in path:
                        perform_action(page, step_meta(tr.replay_meta, tr.place, cfg), creds, timeout_ms=timeout,
                                       waits=Waits(cfg, scratch))
                    sessions[name] = context.storage_state()
                except Exception as exc:
                    res["error"] = f"could not capture session {name!r}: {str(exc)[:300]}"
                    return results
                finally:
                    context.close()
        return results
    return run


def real_runner(browser):
    """The replay of one flow's runnable steps in a fresh browser context (the crawl's own `_run_path`)."""
    from .crawler import _run_path

    def run(transitions: list, cfg: dict, credentials: dict, scratch: RunResult):
        log: list = []
        _run_path(browser, cfg, transitions, scratch, credentials, step_log=log)
        return log
    return run


def flowscout_build(browser_version: str = "") -> dict:
    """Which FlowScout and which browser took this rerun (build_info.describe()): `verify` compares them."""
    return build_info.describe(browser_version=browser_version)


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


def _not_reached(plan: dict, why: str) -> None:
    for s in plan["steps"]:
        if s["status"] == "pending":
            s["status"], s["why"] = NOT_REACHED, why


def _replay_handoffs(doc, run, handoff, deferred, cfg, creds, handoff_runner, stopped, progress) -> str:
    """Re-run the scenario once, steps 1..upto in order, and give each replayed flow its own step's log. The
    earlier steps that are not in the replay set still run (they make the session the later ones continue):
    `doc["handoff"]` lists every step that ran. Returns the (possibly new) 'stopped' reason."""
    from .crawler import BrowserClosed
    started = _now()
    # A deferred flow is one with runnable steps: with the flag on and no blocker, so its scenario step counts
    # towards `upto`. If that ever stops holding, the planning changed under this function: fail loudly.
    assert handoff and handoff["upto"] > 0, "a handoff flow is deferred but the plan has no scenario step to run"
    if stopped or handoff_runner is None:
        why = stopped or "no handoff replay is available"
        for plan, _ in deferred:
            _not_reached(plan, why)
        return stopped
    progress(f"handoff scenario: steps 1..{handoff['upto']} of {len(handoff['steps'])}")
    try:
        results = handoff_runner(cfg, handoff["steps"], handoff["recorded"], handoff["upto"], creds)
    except BrowserClosed as exc:
        stopped = f"the browser closed: {str(exc)[:300]}"
        doc["run_status"] = f"stopped: {stopped}"
        for plan, _ in deferred:
            _not_reached(plan, stopped)
        return stopped
    except Exception as exc:
        why = f"the replay of the handoff scenario crashed: {type(exc).__name__}: {str(exc)[:300]}"
        for plan, _ in deferred:
            _not_reached(plan, why)
            plan["crashed"] = why
        return stopped
    finished = _now()
    wanted = {flow.id for _, flow in deferred}
    doc["handoff"] = {"started_at": started, "finished_at": finished, "steps": [
        {"step": n, "flow_id": handoff["recorded"][n].id, "in_replay_set": handoff["recorded"][n].id in wanted,
         "ran": not r["error"], "error": r["error"]} for n, r in sorted(results.items())]}
    failed = next((n for n, r in sorted(results.items()) if r["error"]), None)
    for plan, flow in deferred:
        n = handoff_step_number(flow)
        r = results.get(n)
        if r is None:
            _not_reached(plan, f"scenario step {failed} failed: {results[failed]['error']}" if failed
                         else "the scenario stopped before this step")
            continue
        apply_log(plan, r["log"], r["checkpoints"])
        plan["started_at"], plan["finished_at"], plan["replayed"] = started, finished, True
    return stopped


def rerun(run: RunResult, run_dir, blast_doc: dict, blast_path, label: str, include_mutating: bool, wait_ms: int,
          runner, progress=lambda text: None, footprint=None, handoff_runner=None, flags_at_run=None, condition="",
          browser_version: str = "", fault_kind: str = "") -> dict:
    """Replay the set and return the `rerun.json` document. `runner(transitions, cfg, credentials, scratch)`
    returns the step log; the real one drives a browser, a test passes its own. `footprint(doc)`, if given, is the
    footprint read pass that ends the rerun (it writes `otel_status`). `handoff_runner(cfg, steps, recorded, upto,
    credentials)` re-runs a handoff scenario's steps 1..upto and returns {step: {"log", "checkpoints", "error"}}.
    `flags_at_run` (run_notes.read_flags of the flagd file) and `condition` (free text: "docker stop email") record
    the conditions THIS run was taken under; `verify` refuses a control with a flag on."""
    from .crawler import BrowserClosed
    if label not in LABELS:
        raise RerunError(f"--label must be one of {', '.join(LABELS)}")
    if fault_kind and fault_kind not in FAULT_KINDS:
        raise RerunError(f"--fault-kind must be one of {', '.join(FAULT_KINDS)}")
    if fault_kind and label != "fault":
        raise RerunError("--fault-kind says what was done to the system: only a --label fault run has one")
    check_reference(run, blast_doc)
    by_id = {f.id: f for f in run.flows}
    groups = set_groups(blast_doc)
    missing = [fid for fid, _ in groups if fid not in by_id]
    if missing:
        raise RerunError(f"flow(s) {missing} of the replay set are not in this run")
    cfg = _replay_config(run, wait_ms, include_mutating)
    creds = _credentials(run.config)
    doc = {
        "format": FORMAT, "label": label,
        "reference": {"run": str(run_dir), "run_id": run.run_id or "", "structure_sha256": blast_mod.structure_hash(run)},
        "blast": {"path": str(blast_path), "sha256": sha256_file(blast_path), "component": blast_doc["set"].get("component"),
                  "negatives": blast_doc["set"].get("negatives")},
        "params": {"wait_ms": wait_ms, "include_mutating": include_mutating, "flowscout": flowscout_build(browser_version)},
        "reference_notes": run_notes.read(run_dir),
        "flags_at_run": flags_at_run, "condition": condition or "", "fault_kind": fault_kind,
        "otel_backend": run.config.get("otel_backend") or None, "otel_status": "not run",
        "started_at": _now(), "finished_at": "", "run_status": "complete", "notes": [], "flows": [],
    }
    doc["notes"] += run_notes.concerns(doc["reference_notes"])
    if label == "control" and flags_at_run and not flags_at_run["all_off"]:
        doc["notes"].append("this CONTROL rerun was taken with flags on or not evaluated: "
                            + ", ".join([f"{a['flag']}={a['variant']}" for a in flags_at_run["active"]]
                                        + [f"{u['flag']} (not evaluated)" for u in flags_at_run["unevaluated"]]))
    if run.config.get("record_api_calls") is False:
        doc["notes"].append("API calls were recorded for this rerun although record_api_calls is off in the "
                            "reference run's config: a rerun always records them")
    stopped = ""
    handoff_flows = [by_id[fid] for fid, _ in groups if is_handoff_flow(by_id[fid])]
    handoff = plan_handoff(run, handoff_flows) if handoff_flows and include_mutating else None
    plans: list[dict] = []
    deferred: list[tuple[dict, object]] = []              # handoff flows, replayed together after the ordinary ones
    for n, (fid, group) in enumerate(groups, 1):
        flow = by_id[fid]
        plan = plan_flow(flow, include_mutating, handoff["blockers"].get(fid, "") if handoff else "")
        plan["group"] = group
        plan["started_at"], plan["finished_at"], plan["replayed"] = "", "", False
        plans.append(plan)
        if plan["runnable"] == 0:
            continue
        if is_handoff_flow(flow):
            deferred.append((plan, flow))
            continue
        if stopped:
            _not_reached(plan, stopped)
            continue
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
            _not_reached(plan, stopped)
        except Exception as exc:                 # one flow's crash must not lose the others' observations
            why = f"the replay of this flow crashed: {type(exc).__name__}: {str(exc)[:300]}"
            _not_reached(plan, why)
            plan["crashed"] = why
        plan["finished_at"] = _now()
    if deferred:
        stopped = _replay_handoffs(doc, run, handoff, deferred, cfg, creds, handoff_runner, stopped, progress)
    doc["flows"] = plans
    doc["cut_short"] = cut_short(run, dict(groups))
    doc["finished_at"] = _now()
    if footprint is not None:
        progress("reading the backend footprint ...")
        footprint(doc)
    return doc
