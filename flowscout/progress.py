"""How far a run is, and the request to stop it (Dec 2026).

The crawler says what it is doing at each press; whoever watches the thread reads it. A run nobody watches (the command
line) pays one attribute look-up per call and nothing changes. Nothing here reads the browser or waits for anything, so
watching a run cannot change what it finds.

Stop is a request: it is looked at before each replay and each press, so the step in progress is finished first.
`Stopped` is not an `Exception` on purpose -- the crawler turns failures of the site into checkpoints with
`except Exception`, and a stop is not one of those."""
from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager

STOPPED = "stopped by you"

STARTING = "starting"
WALKING = "walking"
SECOND_LOOK = "second look"
LANGUAGES = "checking other languages"
COMPARING = "comparing"
REPORT = "writing the report"


class Stopped(BaseException):
    """Raised at the next replay or press after Stop."""


class Progress:
    """One watched run or continuation. Written by its own thread, read by others."""

    def __init__(self, long_wait_s: float = 0):
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._sealed = False
        self.long_wait_s = long_wait_s          # the longest single wait the settings allow
        self.started = self.last_step = time.monotonic()
        self.stage = STARTING
        self.pages = self.paths = self.pressed = self.errors = 0
        self.now_page = self.now_button = ""
        self.base_pages = 0                     # pages already there when the limit on new pages started to count
        self.on_step = None                     # for tests: called after each look, in the run's own thread

    # -- the watcher's side ------------------------------------------------
    def request_stop(self) -> bool:
        """False when it is too late: the run's result is already being recorded."""
        with self._lock:
            if self._sealed:
                return False
            self._stop.set()
            return True

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    def commit(self, write) -> bool:
        """`write()` unless a stop was asked for; a stop that arrives meanwhile waits, and finds it written."""
        with self._lock:
            if self._stop.is_set():
                return False
            write()
            return True

    def seal(self) -> bool:
        """From here a stop is refused. Returns whether one was asked for before this moment."""
        with self._lock:
            self._sealed = True
            return self._stop.is_set()

    def snapshot(self) -> dict:
        now = time.monotonic()
        with self._lock:
            return {"stage": self.stage, "pages": self.pages, "paths": self.paths, "pressed": self.pressed,
                    "errors": self.errors, "now_page": self.now_page, "now_button": self.now_button,
                    "base_pages": self.base_pages, "elapsed_s": round(now - self.started),
                    "idle_s": round(now - self.last_step), "long_wait_s": round(self.long_wait_s),
                    "stopping": self._stop.is_set()}

    # -- the run's side ----------------------------------------------------
    def look(self, run, page: str | None = None, button: str | None = None, press: bool = False) -> None:
        with self._lock:
            self.last_step = time.monotonic()
            self.pages, self.paths = len(run.states), len(run.flows)
            self.errors = sum(1 for c in run.checkpoints if c.kind == "error")
            self.pressed += press
            if page is not None:
                self.now_page = page
            if button is not None:
                self.now_button = button
        if self.on_step is not None:
            self.on_step(self)
        if self._stop.is_set():
            raise Stopped()


_current = threading.local()


def current() -> Progress | None:
    return getattr(_current, "progress", None)


@contextmanager
def watching(progress: Progress):
    """Every run this thread makes inside the block reports to `progress`."""
    before = current()
    _current.progress = progress
    try:
        yield progress
    finally:
        _current.progress = before


def stage(name: str, run=None) -> None:
    progress = current()
    if progress is not None:
        with progress._lock:
            progress.stage = name
            progress.last_step = time.monotonic()
            if run is not None:             # what the last step added is counted too
                progress.pages, progress.paths = len(run.states), len(run.flows)


def counting_from(pages: int) -> None:
    progress = current()
    if progress is not None and not progress.base_pages:
        progress.base_pages = pages


def look(run) -> None:
    """Before a replay: the counts, and the place where a stop takes effect."""
    progress = current()
    if progress is not None:
        progress.look(run)


def press(run, transition) -> None:
    """Before one press: where and what, in plain words. Never a typed value: the button's own text only."""
    progress = current()
    if progress is None:
        return
    state = run.states.get(transition.from_fp)
    page = (state.title or state.url_pattern) if state is not None else ""
    progress.look(run, page=str(run.masked(page))[:120], button=str(run.masked(_words(transition)))[:80], press=True)


def _words(transition) -> str:
    try:
        meta = json.loads(transition.replay_meta)
    except (TypeError, ValueError):
        return ""
    if meta.get("tag") == "direct-nav":
        return "opening an address"
    if meta.get("tag") in ("input", "textarea") and meta.get("type") not in ("submit", "button", "radio", "checkbox"):
        return "a field"                        # its text may be what was typed into it
    said = " ".join(str(meta.get("text") or meta.get("aria_label") or meta.get("ariaLabel") or "").split())
    return said or "a control with no text"
