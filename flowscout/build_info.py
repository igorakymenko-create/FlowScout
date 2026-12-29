"""Which FlowScout this is: its version, the hash of its code, the browser stack and, in a git checkout, the commit.

Written next to what a run produces (project state, a rerun's header) so a reader can tell that two things were made
by different FlowScouts. What decides "a different build" is the HASH OF THE CODE (and, apart, the browser stack): a
commit that only touches ROADMAP.md is another commit with the same code, and must not raise the warning. The commit
and the dirty flag stay as information for people. It imports nothing of FlowScout: it feeds no identity, fingerprint,
dedup or detection rule.
"""
from __future__ import annotations

import argparse
import functools
import hashlib
import json
import subprocess
import sys
from importlib import metadata
from pathlib import Path
from typing import NamedTuple

# What is NOT part of the hash: only what cannot change the result of a crawl (the review's principle: not a folder by
# its name). The web UI's static page builds a config that is recorded in the run anyway, and `web/__main__.py` only
# starts the server. `web/assemble.py` (the config's defaults and how a run from the UI is started, resumed and
# recorded) DOES change what a run produces and stays in; the routes (`web/app.py`) and the reading of saved runs
# (`web/runs.py`) are views, named below.
_EXCLUDED_DIRS = {"__pycache__"}
_EXCLUDED_SUFFIXES = {".pyc", ".pyo"}
_EXCLUDED_PATHS = {"web/__main__.py"}
_EXCLUDED_PREFIXES = ("web/static/",)

# The VIEW modules: they turn a finished run into something to read (the map, the report, generated tests) and decide
# nothing a crawl, a baseline or a detection records. `crawl_hash()` leaves exactly these out, so a change to a map or a
# report does not make a baseline "another FlowScout". The rule errs to the safe side: a module that is not named here is
# crawler by default (a new module raises the check until someone proves it a view). `tests/test_build_hash.py` keeps the
# list honest: no decision module may import one of these, and every name must be a real file.
VIEW_MODULES = frozenset({"flow_map.py", "map_views.py", "map_load.py", "cascade.py", "report.py", "codegen.py",
                          "testcase_draft.py", "playwright_codegen.py", "draft_text.py",
                          "observed.py", "scenarios.py", "scenario_model.py", "ways.py",
                          "web/app.py", "web/runs.py"})
VERIFIED_FILE = "verified_builds.json"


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


def _code_files(root: Path, crawl: bool = False) -> list[tuple[str, Path]]:
    """Every file that is part of the hash; with `crawl` the view modules are left out as well. Data files (a JS helper,
    a template) are not views: they stay in the crawl hash unless they are in the excluded list above."""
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
        if crawl and posix in VIEW_MODULES:
            continue
        found.append((posix, path))
    return sorted(found)


def hash_code(root: Path, crawl: bool = False) -> str:
    """sha256 over (relative path, content) of every file of the package, sorted by path. Line endings are
    normalised (CRLF -> LF) so a Windows and a Linux checkout of the same code agree; uncommitted changes are in it,
    git is not needed. With `crawl`, the view modules are left out (the crawler side only)."""
    digest = hashlib.sha256()
    for posix, path in _code_files(root, crawl):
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


@functools.lru_cache(maxsize=1)
def crawl_hash() -> str:
    """The hash of the crawler side: the package without the view modules. This is what decides whether a run, a
    baseline or a verification was made by "another FlowScout"; `code_hash()` stays as the whole package."""
    try:
        return hash_code(_package_dir(), crawl=True)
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
            "crawl_hash": crawl_hash(), "playwright_version": playwright_version(), "browser_version": browser_version or ""}


def label(info: dict | None) -> str:
    """"0.6.2 @ a1b2c3d (code 0123456789ab)" (+ " with uncommitted changes"); "an unknown FlowScout" when nothing was
    recorded."""
    if not info or not (info.get("version") or info.get("commit") or info.get("code_hash")):
        return "an unknown, older FlowScout (it did not record which)"
    text = " @ ".join(x for x in (info.get("version"), info.get("commit")) if x)
    if info.get("code_hash"):
        seg = f"code {info['code_hash'][:12]}"
        if info.get("crawl_hash"):
            seg += f", crawler {info['crawl_hash'][:12]}"
        text += f" ({seg})" if text else seg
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
    if a.get("crawl_hash") and b.get("crawl_hash"):                  # both new records: only the crawler side counts
        return Comparison(a["crawl_hash"] != b["crawl_hash"], browser, False)
    if a.get("code_hash") and b.get("code_hash"):                    # an older record on a side: the whole code
        return Comparison(a["code_hash"] != b["code_hash"], browser, False)
    code = (a.get("version") or "") != (b.get("version") or "") or bool(
        a.get("commit") and b.get("commit") and a["commit"] != b["commit"])
    return Comparison(code, browser, True)


def compared_by(a: dict | None, b: dict | None) -> str:
    """What `compare` decided the code by: "crawl" (both have the crawler hash), "code" (the whole hash), "commit"
    (a side has no hash), "unknown" (a side recorded nothing). `older_record` says a mix of new and old, which is worth
    saying to the reader; two old records are compared as they always were."""
    if not a or not b or not (a.get("version") or a.get("commit") or a.get("code_hash")):
        return "unknown"
    if a.get("crawl_hash") and b.get("crawl_hash"):
        return "crawl"
    if a.get("code_hash") and b.get("code_hash"):
        return "code"
    return "commit"


def older_record(a: dict | None, b: dict | None) -> bool:
    """Exactly one side has the crawler hash: it was compared by the whole code, which can say "different" for a
    change in a view module that the crawler does not feel."""
    return bool(a and b and bool(a.get("crawl_hash")) != bool(b.get("crawl_hash")) and a.get("code_hash")
                and b.get("code_hash"))


def differs(a: dict | None, b: dict | None) -> bool:
    return compare(a, b).any


# ------------------------------------------------------------------------------------------------ verified builds
def verified_path(root: Path | None = None) -> Path:
    return (root or _package_dir().parent) / VERIFIED_FILE


def load_verified(path: Path | None = None) -> list[dict]:
    path = path or verified_path()
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries = doc.get("entries") if isinstance(doc, dict) else None
    return [e for e in entries or [] if isinstance(e, dict) and e.get("crawl_hash")]


def check_verified(current: str, entries: list[dict], projects: list[str] | None = None) -> tuple[bool, str]:
    """(ok, text). ok when the crawler hash `current` has an entry that covers every asked project (all of the entry's
    projects when none is asked). The text says what to do otherwise: that is the post-merge rule, as a command."""
    if not current:
        return False, "this FlowScout has no crawler hash (the package folder could not be read)"
    hit = [e for e in entries if e.get("crawl_hash") == current]
    if not hit:
        known = ", ".join(sorted({e["crawl_hash"][:12] for e in entries})) or "none"
        return False, (f"crawl hash {current[:12]} differs from every verified one ({known}): make one --state-readonly "
                       f"verification run per project from a clean worktree of this commit, then add it to "
                       f"{VERIFIED_FILE}")
    entry = hit[-1]
    covered = entry.get("projects") or {}
    skipped = entry.get("not_checked") or {}                 # {project: why no run was made}
    said = "".join(f"\nnot checked: {p} ({why})" for p, why in skipped.items() if p not in covered)
    missing = [p for p in projects or [] if p not in covered]
    if missing:
        return False, (f"crawl hash {current[:12]} is verified, but not for: {', '.join(missing)} (verified for: "
                       f"{', '.join(covered) or 'no project'}): one --state-readonly run for each of them") + said
    return True, (f"crawl hash {current[:12]} is verified for: {', '.join(covered)} (commit {entry.get('commit', '?')}, "
                  f"{entry.get('date', '?')}): no run needed") + said


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m flowscout.build_info",
                                 description="Which FlowScout this is, and whether its crawler side is verified.")
    ap.add_argument("--check", action="store_true",
                    help=f"compare this crawler hash with {VERIFIED_FILE}; exit 0 verified, 1 not")
    ap.add_argument("--project", action="append", default=[], help="with --check: a project that must be covered")
    ap.add_argument("--file", help=f"with --check: another file than {VERIFIED_FILE} at the repository root")
    args = ap.parse_args(argv)
    if not args.check:
        print(label(describe()))
        return 0
    ok, text = check_verified(crawl_hash(), load_verified(Path(args.file) if args.file else None), args.project)
    print(text)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
