"""Reading and removing the saved runs for the web UI. A view: it starts no run and records nothing (that is
assemble.py, which stays in the crawl hash). The run list survives a server restart by reading the directory."""
from __future__ import annotations

import json
import re
import shutil
import time
from calendar import timegm
from pathlib import Path
from typing import Optional

from . import assemble
from .. import personas as personas_module
from .. import progress
from ..defaults import MAX_FLOWS, MAX_STATES
from ..models import MAX_FLOWS_STOP
from ..unreached import MAX_STATES_SKIP, limit_of_reason


def get_run_dir(run_id: str) -> Path:
    return assemble.get_run_dir(run_id)


def get_handle(run_id: str) -> Optional[assemble.RunHandle]:
    return assemble._runs.get(run_id)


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
    with assemble._lock:
        handle = assemble._runs.get(run_id)
        if run_id in assemble._active or (handle is not None and handle.status == "running"):
            raise ValueError("cannot delete a run that is still in progress")

    out_dir = assemble.RUNS_DIR / run_id
    existed_on_disk = out_dir.exists()
    if existed_on_disk:
        shutil.rmtree(out_dir)

    with assemble._lock:
        existed_in_memory = assemble._runs.pop(run_id, None) is not None

    if not existed_on_disk and not existed_in_memory:
        raise FileNotFoundError(f"no run '{run_id}'")


INTERRUPTED = "interrupted"


# what a run that raised says about a setting -> (the page's words, the field to go to)
_SETTINGS = (("The address opens another site", "elsewhere", "allowed_domains"),
             ("the start page did not load", "start_page", "start_url"),
             ("network_guard", "setting", "guard_allow"),
             ("locales.", "setting", "locales"),
             ("link_cluster", "setting", "collapse_link_clusters"),
             ("limits.api_wait_ms", "setting", "api_wait"),
             ("stable_quiet_ms", "setting", "stable_quiet"),
             ("limits.second_pass", "setting", "second_pass"),
             ("a guest has no credentials", "setting", "users"),
             ('"guest" must be', "setting", "users"))


def reason(run_status: str | None, error: str | None) -> dict:
    """Why a run did not finish: {"why": a key of the page's plain words or None, "field": the setting to correct or
    None, "host": the other site the address opened}."""
    said = {"why": None, "field": None, "host": None}
    if run_status == progress.STOPPED:
        return {**said, "why": "stopped"}
    if run_status == INTERRUPTED:
        return {**said, "why": "interrupted"}
    if run_status:
        return {**said, "why": "browser"}
    if not error:
        return said
    message = error.split("\n\n")[0]              # not the traceback under it: its file names match anything
    if "which is not set" in message:
        return {**said, "why": "sign_in_value", "field": "sandbox" if "payment_sandbox" in message else "users"}
    for words, why, field in _SETTINGS:
        if words in message:
            host = re.search(r"opens another site: (.+?)\. If it is", message)
            return {**said, "why": why, "field": field, "host": host.group(1) if host else None}
    return {**said, "why": "no_browser" if "Executable doesn't exist" in error else "other"}


def _unfinished(run_id: str, d: Path) -> Optional[dict]:
    """A run that raised, or one whose server went away while it ran: neither has a result to show."""
    for name, run_status in ((assemble.FAILED_FILE, None), (assemble.RUNNING_FILE, INTERRUPTED)):
        path = d / name
        if not path.exists() or (run_status and run_id in assemble._runs):
            continue                  # this server knows its own runs: theirs is not interrupted
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        error = data.get("error") or ("the server was closed or crashed while this run was going" if run_status else "")
        return {"run_id": run_id, "project": data.get("project", run_id), "status": "error", "run_status": run_status,
                **reason(run_status, error), "summary": None, "error": error, "started_at": data.get("started_at"),
                "finished_at": data.get("finished_at"), "has_report": False, "has_gap_analysis": False,
                "has_change_report": False}
    return None


def _read_disk_run(run_id: str, d: Path) -> Optional[dict]:
    unfinished = _unfinished(run_id, d)
    if unfinished is not None:
        return unfinished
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
        **reason(data.get("run_status") if data.get("run_status", "complete") != "complete" else None, None),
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
    if assemble.RUNS_DIR.exists():
        for d in sorted(assemble.RUNS_DIR.iterdir()):
            if not d.is_dir():
                continue
            info = _read_disk_run(d.name, d)
            if info:
                by_id[d.name] = info
    with assemble._lock:
        for run_id, h in assemble._runs.items():
            if h.status == "running":
                by_id[run_id] = {
                    "run_id": run_id,
                    "project": h.config.get("project", run_id),
                    "status": "running",
                    "run_status": None,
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
                    "run_status": None,
                    "summary": None,
                    "error": h.error,
                    **reason(None, h.error),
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
    with assemble._lock:
        h = assemble._runs.get(run_id)
        if h and h.status != "done":
            return {
                "run_id": run_id, "status": h.status, "error": h.error, "summary": h.summary,
                **reason(None, h.error), "project": h.config.get("project", run_id),
                "started_at": h.started_at, "finished_at": h.finished_at, "gap_error": h.gap_error,
            }
    info = _read_disk_run(run_id, assemble.RUNS_DIR / run_id)
    # gap_error only lives on the in-memory handle (not persisted to disk) --
    # surfaced here so a CI script polling this endpoint can tell "the crawl
    # finished but the TCMS file it was given couldn't be used" apart from
    # "no TCMS was ever attached", rather than both looking like a silent
    # has_gap_analysis: false.
    if info is not None and h is not None and h.gap_error:
        info["gap_error"] = h.gap_error
    return info


def _seconds(stamp) -> Optional[int]:
    try:
        return timegm(time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ"))
    except (TypeError, ValueError):
        return None


_last: dict[str, Optional[int]] = {}        # run id of a run going on -> how long the one before it took


def last_duration(run_id: str, project: str, config: dict) -> Optional[int]:
    """How long the newest complete run of this project with the same limits took, in seconds; None when there is
    none. Read once per run going on."""
    if run_id not in _last:
        best: tuple[int, int] | None = None
        for d in assemble.RUNS_DIR.iterdir() if assemble.RUNS_DIR.exists() else ():
            if d.name == run_id or not (d / "flows.json").exists() or (d / assemble.RUNNING_FILE).exists():
                continue
            try:
                data = json.loads((d / "flows.json").read_text(encoding="utf-8"))
                if (data.get("project") != project or data.get("run_status", "complete") != "complete"
                        or data["config"].get("limits") != config.get("limits")
                        or data["config"].get("handoff") != config.get("handoff")):
                    continue
                start, end = _seconds(data.get("started_at")), _seconds(data.get("finished_at"))
            except Exception:
                continue
            if start is not None and end is not None and (best is None or end > best[0]):
                best = (end, end - start)
        _last[run_id] = best[1] if best else None
    return _last[run_id]


def active() -> list[dict]:
    """What is going on now, for the page. Nothing of a config beyond the project's name leaves here."""
    with assemble._lock:
        operations = list(assemble._active.values())
    found = []
    for op in operations:
        snap = op.progress.snapshot()
        base = snap.pop("base_pages")
        max_paths = max_pages = last = None
        if op.kind == "run":
            last = last_duration(op.run_id, op.project, op.config)
            if not op.config.get("handoff"):        # a scripted scenario has no one limit on the whole run
                try:
                    persons = len(personas_module.of(op.config))
                    limits = op.config.get("limits", {})
                    max_paths = int(limits.get("max_flows", MAX_FLOWS)) * persons
                    max_pages = base + int(limits.get("max_states", MAX_STATES)) * persons
                except Exception:
                    pass                            # a bad setting: the run itself says so
        found.append({"run_id": op.run_id, "project": op.project, "kind": op.kind, **snap,
                      "max_paths": max_paths, "max_pages": max_pages, "last_run_s": last})
    for run_id in [r for r in _last if r not in {o.run_id for o in operations}]:
        del _last[run_id]
    return found


_SHOWN_PER_GROUP = 30


def _group_of(skip: dict) -> str:
    reason = str(skip.get("reason", ""))
    limit = limit_of_reason(reason)
    if limit:
        return limit
    if skip.get("risk") == "destructive":
        return "destructive"
    if reason.startswith("mutating action withheld"):
        return "mutating"
    if reason.startswith("obstructed by another element"):
        return "covered"
    if reason == personas_module.NO_CREDENTIALS:
        return "no_credentials"
    return "other"


def _limit_stops(data: dict) -> list[dict]:
    """Which limit on the whole run cut it, with what was used of it: the two that make a run incomplete
    (RunResult.budget_stops). A cut of one page (breadth, depth) is listed with what was not opened."""
    stops = []
    config = data.get("config", {})
    persons = len(personas_module.of(config))
    for field, cut, default, used in (
            ("max_flows", any(str(c.get("message", "")).startswith(MAX_FLOWS_STOP) for c in data.get("checkpoints", [])),
             MAX_FLOWS, len(data.get("flows", []))),
            ("max_states", any(s.get("reason") == MAX_STATES_SKIP for s in data.get("skipped_candidates", [])),
             MAX_STATES, len(data.get("states", {})))):
        if cut:
            most = int(config.get("limits", {}).get(field, default)) * persons
            stops.append({"field": field, "used": min(used, most), "max": most})
    return stops


def found(run_id: str) -> Optional[dict]:
    """What one run found and what it did not open, grouped by why. None when the run has no result."""
    d = assemble.RUNS_DIR / run_id
    if _unfinished(run_id, d) is not None or not (d / "flows.json").exists():
        return None
    data = json.loads((d / "flows.json").read_text(encoding="utf-8"))
    groups: dict[str, dict] = {}
    seen = set()
    left = list(data.get("skipped_candidates", [])) + list((data.get("second_pass") or {}).get("left", []))
    for skip in left:
        key = (skip.get("state_fp"), skip.get("label"))
        if key in seen:
            continue
        seen.add(key)
        group = groups.setdefault(_group_of(skip), {"why": _group_of(skip), "count": 0, "items": []})
        group["count"] += 1
        if len(group["items"]) < _SHOWN_PER_GROUP:
            page = (data.get("states", {}).get(skip.get("state_fp")) or {})
            group["items"].append({"label": str(skip.get("label", ""))[:160], "reason": str(skip.get("reason", ""))[:200],
                                   "page": str(page.get("title") or page.get("url_pattern") or "")[:120]})
    changes = None
    path = d / "change_report.json"
    if path.exists():
        report = json.loads(path.read_text(encoding="utf-8"))
        changes = {"baseline": report.get("baseline"), "not_compared": report.get("not_compared"),
                   "recorded": report.get("state_recorded", True), "incomplete": report.get("incomplete"),
                   "events": [{k: e.get(k) for k in ("kind", "summary", "previous_summary", "tcms_id", "limit", "error")}
                              for e in report.get("events", [])]}
    status = data.get("run_status", "complete")
    start, end = _seconds(data.get("started_at")), _seconds(data.get("finished_at"))
    return {"run_id": run_id, "project": data.get("project"), "summary": data.get("summary"),
            **reason(None if status == "complete" else status, None),
            "run_status": None if status == "complete" else status,
            "changed_data": bool((data.get("mutating") or {}).get("allowed", data.get("config", {}).get("allow_mutating"))),
            "duration_s": end - start if start is not None and end is not None else None,
            "limit_stops": _limit_stops(data),
            "errors": [{"message": c.get("message"), "detail": str(c.get("detail", "")).split("\n")[0][:200]}
                       for c in data.get("checkpoints", []) if c.get("kind") == "error"][:_SHOWN_PER_GROUP],
            "not_opened": sorted(groups.values(), key=lambda g: -g["count"]), "changes": changes}
