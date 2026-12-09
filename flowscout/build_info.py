"""Which FlowScout this is: its version, the hash of its code, the browser stack and, in a git checkout, the commit.

Written next to what a run produces (project state, a rerun's header) so a reader can tell that two things were made
by different FlowScouts. What decides "a different build" is the HASH OF THE CODE (and, apart, the browser stack): a
commit that only touches ROADMAP.md is another commit with the same code, and must not raise the warning. The commit
and the dirty flag stay as information for people. It imports nothing of FlowScout: it feeds no identity, fingerprint,
dedup or detection rule.
"""
from __future__ import annotations

import functools
import hashlib
import subprocess
from importlib import metadata
from pathlib import Path
from typing import NamedTuple

# What is NOT part of the hash: only what cannot change the result of a crawl (the review's principle: not a folder by
# its name). The web UI's static page builds a config that is recorded in the run anyway, and `web/__main__.py` only
# starts the server. `web/app.py` (defaults of the config it takes) and `web/runs.py` (how a run from the UI is
# assembled: crawl, change detection, dedup, resume) DO change what a run produces and stay in.
_EXCLUDED_DIRS = {"__pycache__"}
_EXCLUDED_SUFFIXES = {".pyc", ".pyo"}
_EXCLUDED_PATHS = {"web/__main__.py"}
_EXCLUDED_PREFIXES = ("web/static/",)


def version() -> str:
    try:
        return metadata.version("flowscout")
    except metadata.PackageNotFoundError:
        return ""


def playwright_version() -> str:
    try:
        return metadata.version("playwright")
    except metadata.PackageNotFoundError:
        return ""


def _package_dir() -> Path:
    return Path(__file__).resolve().parent


def _code_files(root: Path) -> list[tuple[str, Path]]:
    found = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if _EXCLUDED_DIRS & set(rel.parts) or path.suffix in _EXCLUDED_SUFFIXES:
            continue
        posix = rel.as_posix()                        # "/" on every OS: a "\" would give Windows another hash
        if posix in _EXCLUDED_PATHS or posix.startswith(_EXCLUDED_PREFIXES):
            continue
        found.append((posix, path))
    return sorted(found)


def hash_code(root: Path) -> str:
    """sha256 over (relative path, content) of every file of the package, sorted by path. Line endings are
    normalised (CRLF -> LF) so a Windows and a Linux checkout of the same code agree; uncommitted changes are in it,
    git is not needed."""
    digest = hashlib.sha256()
    for posix, path in _code_files(root):
        digest.update(posix.encode("utf-8") + b"\0")
        digest.update(path.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return digest.hexdigest()


@functools.lru_cache(maxsize=1)
def code_hash() -> str:
    """The hash of the code this process runs (computed once: the process runs what it loaded)."""
    try:
        return hash_code(_package_dir())
    except OSError:
        return ""


def git_commit(here: Path | None = None) -> dict:
    """The commit this FlowScout is, and whether it has uncommitted changes ("" / None when it is not a checkout).
    A package that merely sits INSIDE another repository (a venv in someone's project) is not that repository's
    commit: the commit is taken only when the repository's top level is the folder above the package."""
    here = (here or _package_dir().parent).resolve()
    try:
        top = subprocess.run(["git", "-C", str(here), "rev-parse", "--show-toplevel"], capture_output=True,
                             text=True, timeout=10).stdout.strip()
        if not top or Path(top).resolve() != here:
            return {"commit": "", "dirty": None}
        commit = subprocess.run(["git", "-C", str(here), "rev-parse", "--short", "HEAD"], capture_output=True,
                                text=True, timeout=10).stdout.strip()
        dirty = bool(subprocess.run(["git", "-C", str(here), "status", "--porcelain", "--", "flowscout"],
                                    capture_output=True, text=True, timeout=10).stdout.strip())
        return {"commit": commit, "dirty": dirty if commit else None}
    except (OSError, subprocess.SubprocessError):
        return {"commit": "", "dirty": None}


def describe(browser_version: str = "") -> dict:
    """`browser_version` is what the browser the run used says (`browser.version`): only whoever launched it knows,
    so it is passed in, never kept here."""
    return {"version": version(), **git_commit(), "code_hash": code_hash(),
            "playwright_version": playwright_version(), "browser_version": browser_version or ""}


def label(info: dict | None) -> str:
    """"0.6.2 @ a1b2c3d (code 0123456789ab)" (+ " with uncommitted changes"); "an unknown FlowScout" when nothing was
    recorded."""
    if not info or not (info.get("version") or info.get("commit") or info.get("code_hash")):
        return "an unknown, older FlowScout (it did not record which)"
    text = " @ ".join(x for x in (info.get("version"), info.get("commit")) if x)
    if info.get("code_hash"):
        text += f" (code {info['code_hash'][:12]})" if text else f"code {info['code_hash'][:12]}"
        if not info.get("commit"):
            text += ", commit unknown"
    return text + (" with uncommitted changes" if info.get("dirty") else "")


def browser_label(info: dict | None) -> str:
    info = info or {}
    parts = []
    if info.get("playwright_version"):
        parts.append(f"Playwright {info['playwright_version']}")
    if info.get("browser_version"):
        parts.append(f"Chromium {info['browser_version']}")
    return ", ".join(parts) or "an unrecorded browser"


class Comparison(NamedTuple):
    code: bool            # the code differs (or, for an older record, may differ)
    browser: bool         # the browser stack differs (only when both sides recorded it)
    by_commit: bool       # the code was compared by version and commit: a side has no code hash (an older record)

    @property
    def any(self) -> bool:
        return self.code or self.browser


def compare(a: dict | None, b: dict | None) -> Comparison:
    """Whether two builds are different FlowScouts. The code decides by its hash. A record that predates the hash falls
    back to version and commit (when both are known), and says so; a record that is missing altogether counts as
    different. The browser stack is compared only where both sides recorded it, and is a difference of its own."""
    if not a or not b or not (a.get("version") or a.get("commit") or a.get("code_hash")):
        return Comparison(True, False, True)
    browser = any(a.get(k) and b.get(k) and a[k] != b[k] for k in ("playwright_version", "browser_version"))
    if a.get("code_hash") and b.get("code_hash"):
        return Comparison(a["code_hash"] != b["code_hash"], browser, False)
    code = (a.get("version") or "") != (b.get("version") or "") or bool(
        a.get("commit") and b.get("commit") and a["commit"] != b["commit"])
    return Comparison(code, browser, True)


def differs(a: dict | None, b: dict | None) -> bool:
    return compare(a, b).any
