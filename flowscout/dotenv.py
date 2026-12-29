"""Minimal .env loader -- no python-dotenv dependency, just enough to
pull GEMINI_API_KEY (and similar) out of a local, gitignored file
instead of requiring it set in the shell every session.

Precedence: real environment variables win over both files; .env.local
wins over .env. Neither file is required to exist.
"""
from __future__ import annotations

import os
import threading
from pathlib import Path

_from_files: dict[str, str] = {}       # what this process took from a file, so a later read may change or drop it
_lock = threading.Lock()


def read(*paths: str, base_dir: Path | None = None) -> dict[str, str]:
    """{name: value} of the files; an earlier file wins. Neither file is required to exist."""
    base = base_dir or Path.cwd()
    found: dict[str, str] = {}
    for name in paths:
        path = base / name
        if not path.exists():
            continue
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key:
                found.setdefault(key, value)
    return found


def load_dotenv(*paths: str, base_dir: Path | None = None) -> None:
    for key, value in read(*paths, base_dir=base_dir).items():
        if key not in os.environ:                     # existing env vars always win
            os.environ[key] = _from_files[key] = value


def reload_dotenv(*paths: str, base_dir: Path | None = None) -> None:
    """Read the files again, for a process that stays up (the web UI). A name set in the shell still wins; a name a
    file gave earlier takes the file's value of now, or goes when the file no longer has it."""
    with _lock:
        now = read(*paths, base_dir=base_dir)
        for key in [k for k, v in _from_files.items() if k not in now and os.environ.get(k) == v]:
            del os.environ[key], _from_files[key]
        for key, value in now.items():
            if key not in os.environ or os.environ[key] == _from_files.get(key):
                os.environ[key] = _from_files[key] = value
