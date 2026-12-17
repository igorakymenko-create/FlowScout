"""Where a run's time went: the time of each executed step (click to stable) and the run's totals.

Collected only while crawl() runs (run.timing_on), so a replay or a resume of a saved run leaves its table
alone. It describes the run's conditions, not the site: nothing in identity reads it."""
from __future__ import annotations

import time

from .actions import describe_action

SLOWEST_SHOWN = 10


def _ms(began: float) -> int:
    return int((time.monotonic() - began) * 1000)


def start(run) -> None:
    run.timing = {"total_ms": 0, "load_ms": 0, "loads": 0, "step_ms": 0, "steps_run": 0,
                  "read_ms": 0, "reads": 0, "steps": {}}
    run.timing_on = True


def add(run, part: str, count: str, began: float) -> None:
    """One start-page load ("load_ms", "loads") or page read ("read_ms", "reads") that started at `began`."""
    if run.timing_on:
        run.timing[part] += _ms(began)
        run.timing[count] += 1


def step(run, t, el_meta: dict, began: float, click_ms: "int | None", failed: bool = False) -> None:
    """One execution of a step, replays included. The row takes click to stable; a step that raised has no such
    moment and takes the time of its whole attempt, so a click that timed out shows as slow as it was."""
    if not run.timing_on:
        return
    attempt = _ms(began)
    run.timing["step_ms"] += attempt
    run.timing["steps_run"] += 1
    ms = attempt if failed or click_ms is None else click_ms
    label = describe_action(el_meta, None)              # never the filled values
    row = run.timing["steps"].setdefault(
        (t.from_fp, t.action_norm_signature, label),
        {"state_fp": t.from_fp, "label": label, "runs": 0, "max_ms": 0, "total_ms": 0, "failed": 0})
    row["runs"] += 1
    row["total_ms"] += ms
    row["max_ms"] = max(row["max_ms"], ms)
    row["failed"] += int(failed)


def finish(run, began: float) -> None:
    """The run is over: the rows become a list, slowest single execution first."""
    run.timing["total_ms"] = _ms(began)
    run.timing["steps"] = sorted(run.timing["steps"].values(), key=lambda r: (-r["max_ms"], -r["total_ms"], r["label"]))
    run.timing_on = False
