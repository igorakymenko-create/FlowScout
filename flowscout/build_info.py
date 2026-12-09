"""Which FlowScout this is: its version and, in a git checkout, the commit.

Written next to what a run produces (project state, a rerun's header) so a reader can tell that two things were made
by different FlowScouts. It imports nothing of FlowScout: it feeds no identity, fingerprint, dedup or detection rule.
"""
from __future__ import annotations

import subprocess
from importlib import metadata
from pathlib import Path


def version() -> str:
    try:
        return metadata.version("flowscout")
    except metadata.PackageNotFoundError:
        return ""


def git_commit() -> dict:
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


def describe() -> dict:
    return {"version": version(), **git_commit()}


def label(info: dict | None) -> str:
    """"0.6.2 @ a1b2c3d" (+ " with uncommitted changes"); "an unknown FlowScout" when nothing was recorded."""
    if not info or not (info.get("version") or info.get("commit")):
        return "an unknown, older FlowScout (it did not record which)"
    text = " @ ".join(x for x in (info.get("version"), info.get("commit")) if x)
    return text + (" with uncommitted changes" if info.get("dirty") else "")


def differs(a: dict | None, b: dict | None) -> bool:
    """Whether two builds are different FlowScouts: another version, or another commit when both are known. A
    recording that is missing counts as different (it predates the recording). Uncommitted changes alone do not."""
    if not a or not b or not (a.get("version") or a.get("commit")):
        return True
    if (a.get("version") or "") != (b.get("version") or ""):
        return True
    return bool(a.get("commit") and b.get("commit") and a["commit"] != b["commit"])
