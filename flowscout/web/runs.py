"""Reading and removing the saved runs for the web UI. A view: it starts no run and records nothing (that is
assemble.py, which stays in the crawl hash). The run list survives a server restart by reading the directory."""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Optional

from . import assemble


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
        if handle is not None and handle.status == "running":
            raise ValueError("cannot delete a run that is still in progress")

    out_dir = assemble.RUNS_DIR / run_id
    existed_on_disk = out_dir.exists()
    if existed_on_disk:
        shutil.rmtree(out_dir)

    with assemble._lock:
        existed_in_memory = assemble._runs.pop(run_id, None) is not None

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
    with assemble._lock:
        h = assemble._runs.get(run_id)
        if h and h.status != "done":
            return {
                "run_id": run_id, "status": h.status, "error": h.error, "summary": h.summary,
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
