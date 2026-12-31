"""The network guard: with `allow_mutating: false`, no request that can change data leaves the browser.

Why this is not a word list. `risk.py` classifies a control by its label, and a label is in any language: a
Ukrainian "Переслати лист" ("Send message") was `safe`, and five `POST /uk/contact` reached a live site
in one run with `allow_mutating: false`. The guarantee therefore sits at the network: every request whose method
is not GET, HEAD or OPTIONS is aborted, whatever sent it (a form submitted by navigation, fetch, a beacon), to
any host, unless an entry of `network_guard.allow` names it.

One handler, one order. A browser context gets exactly ONE route handler, `ContextGuard.handle`. The guard's
decision comes first; only a request the guard lets through reaches the `delegate` (trace injection, see
`trace_propagation.py`). The delegate is set and removed through the guard, so a handler added later cannot get
round the guard by the order it was registered in. With `allow_mutating` true the guard blocks nothing
and, until a delegate is wanted, installs no route at all: routing turns the HTTP cache off, which must not
happen to a run that does not need it.

What it records (run summary `network_guard`, and per step `Transition.blocked_requests`): method, host and the
NORMALIZED path of each blocked request, how often, and the step; per allow-list entry, how many requests it let
through; the WebSocket connections that were opened (host + path). Never a query string, a header or a body: a
WebSocket is not governed by the method, so it is a known limitation that is reported, not blocked.

Leaving the app. After a press (`ContextGuard.armed`), a top-level navigation to a host that is neither in
`allowed_domains` nor in `excursion_domains` is aborted, so the outside page is never loaded; its host is kept in
`ContextGuard.left`. A server's redirect is not seen by a route handler: the crawler also reads the address after
the press. A sign-in that leaves and comes back by redirects is therefore not broken; one that leaves by a script,
a link or a form needs its host in `excursion_domains`. A run that changes data has no route (see above), so it
only learns where it landed.

Nothing here imports Playwright: a context is any object with `route`, `unroute`, `on` and `new_page` events, so
the decisions are testable with fake requests.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from urllib.parse import parse_qsl, urlsplit

from .defaults import allows_mutating
from .risk import _domain_matches_excursion, domain_allowed

from .api_calls import normalize_api_path

SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
MAX_BLOCKED_KEPT = 200          # distinct (method, host, path) entries kept in the run summary
ALLOW_KEYS = ("method", "host", "path")


class GuardConfigError(ValueError):
    """A `network_guard` section that cannot be trusted: refused at load, never silently narrowed."""


def parse_allow(config: dict) -> list[dict]:
    """The entries of `network_guard.allow`, validated. Each entry names ONE method, ONE host (host[:port]) and
    ONE path template (the form the run record shows: ids as `{id}`); a wildcard in any of them is refused, so
    an entry can never open more than the one endpoint it names."""
    section = config.get("network_guard")
    if section is None:
        return []
    if not isinstance(section, dict) or set(section) - {"allow"}:
        raise GuardConfigError("network_guard: only an `allow` list is known")
    entries = section.get("allow", [])
    if not isinstance(entries, list):
        raise GuardConfigError("network_guard.allow must be a list")
    out: list[dict] = []
    for n, entry in enumerate(entries, 1):
        where = f"network_guard.allow[{n}]"
        if not isinstance(entry, dict) or set(entry) != set(ALLOW_KEYS):
            raise GuardConfigError(f"{where}: exactly {', '.join(ALLOW_KEYS)} are needed")
        method, host, path = entry["method"], entry["host"], entry["path"]
        if not all(isinstance(v, str) and v.strip() for v in (method, host, path)):
            raise GuardConfigError(f"{where}: method, host and path must be non-empty text")
        if any(ch in method for ch in "*?[]"):
            raise GuardConfigError(f"{where}: no wildcard in method ({method!r}): name the one method")
        if method.upper() in SAFE_METHODS:
            raise GuardConfigError(f"{where}: {method} is never blocked, an entry for it means nothing")
        if method.upper() != method or not method.isalpha():
            raise GuardConfigError(f"{where}: method must be one HTTP method in capitals, not {method!r}")
        for name, value in (("host", host), ("path", path)):
            if any(ch in value for ch in "*?[]") or value != value.strip():
                raise GuardConfigError(f"{where}: no wildcard in {name} ({value!r}): name the endpoint")
        if not path.startswith("/") or "?" in path or "#" in path:
            raise GuardConfigError(f"{where}: path must be a path template starting with /, without a query")
        out.append({"method": method, "host": host.lower(), "path": path})
    seen: set = set()
    for e in out:
        key = (e["method"], e["host"], e["path"])
        if key in seen:
            raise GuardConfigError(f"network_guard.allow names {e['method']} {e['host']}{e['path']} twice")
        seen.add(key)
    return out


# An address many different actions go to (GraphQL, RPC). There the method and path say nothing of what was asked.
_SHARED = re.compile(r"(^|/)(\$?rpc|graphql|gql|jsonrpc|json-rpc|trpc)(/|$)", re.I)
_OPERATION_KEYS = ("operationName", "action", "operation", "op")


def operation_of(request) -> str:
    """The name a request's body gives its operation, or "" (none, or a body that cannot be read)."""
    try:
        body = request.post_data or ""
    except Exception:
        return ""
    try:
        data = json.loads(body) if body.lstrip().startswith(("{", "[")) else dict(parse_qsl(body))
    except (ValueError, RecursionError):
        return ""
    if not isinstance(data, dict):                     # a batch: several operations, no one name
        return ""
    keys = _OPERATION_KEYS + (("method",) if "jsonrpc" in data else ())
    return next((data[k] for k in keys if isinstance(data.get(k), str) and data[k]), "")


def blocking(config: dict) -> bool:
    """True when the run must not send anything that changes data: the config does not say `allow_mutating: true`."""
    return not allows_mutating(config)


class RunGuard:
    """What the guard did over ONE run: shared by every browser context the run opens."""

    def __init__(self, config: dict):
        self.modes: set = set()                           # the `blocking` flag of every context the run opened
        self.allow = parse_allow(config)
        self.config = config                              # read live: the start page's "www." form is added to it
        self.let_through: Counter = Counter()             # allow-list index -> requests let through
        self.blocked: Counter = Counter()                 # (method, host, path template) -> requests aborted
        self.first_step: dict = {}                        # the same key -> the step it was first blocked in
        self.websockets: set = set()                      # (host, path)
        # A request the page sends whether or not anything is pressed (still blocked): never a click's effect.
        self.background: set = set()                      # (method, host, path template, operation)
        self.judged: set = set()                          # the keys a load without a press was already made for
        self.shared_paths: list = list(config.get("graphql_paths") or [])

    def outside(self, url: str) -> str:
        """The host of `url` when it is one nobody named, "" otherwise (and for an address that is not a page's)."""
        try:
            parts = urlsplit(url or "")
        except ValueError:
            return ""
        allowed = self.config.get("allowed_domains") or []
        if parts.scheme not in ("http", "https") or not allowed:
            return ""
        host = parts.netloc.rpartition("@")[2].lower()
        if domain_allowed(host, allowed) or _domain_matches_excursion(host, self.config.get("excursion_domains") or []):
            return ""
        return host

    def nameable(self, key: tuple) -> bool:
        """Whether a key says which action a request is: a shared address needs an operation name for that."""
        method, host, path, operation = key
        return bool(operation) or not (_SHARED.search(path) or any(path.endswith(p) for p in self.shared_paths))

    def seen_without_a_press(self, entries: list) -> None:
        self.background.update(k for k in (key_of(e) for e in entries) if self.nameable(k))

    def is_background(self, method: str, url: str, operation: str = "") -> bool:
        key = (method.upper(), urlsplit(url).netloc.lower(), normalize_api_path(url), operation)
        return key in self.background

    def decide(self, blocking_: bool, method: str, url: str) -> tuple[bool, str, str, str, int | None]:
        """(block, method, host, path template, allow-list index used) for one request."""
        method = (method or "GET").upper()
        parts = urlsplit(url)
        host, path = parts.netloc.lower(), normalize_api_path(url)
        if not blocking_ or method in SAFE_METHODS:
            return False, method, host, path, None
        for i, e in enumerate(self.allow):
            if e["method"] == method and e["host"] == host and e["path"] == path:
                return False, method, host, path, i
        return True, method, host, path, None

    def summary(self) -> dict:
        blocked = sorted(self.blocked.items(), key=lambda kv: (-kv[1], kv[0]))
        return {
            "mode": self.mode(),
            "allow": [{**e, "let_through": self.let_through.get(i, 0)} for i, e in enumerate(self.allow)],
            "blocked_total": sum(self.blocked.values()),
            "blocked": [{"method": m, "host": h, "path": p, "count": n,
                         "first_step": self.first_step.get((m, h, p), ""),
                         **({"without_a_press": True} if any(k[:3] == (m, h, p) for k in self.background) else {})}
                        for (m, h, p), n in blocked[:MAX_BLOCKED_KEPT]],
            "websockets": [{"host": h, "path": p} for h, p in sorted(self.websockets)],
        }

    def mode(self) -> str:
        if self.modes == {True}:
            return "blocking (allow_mutating is false)"
        if self.modes == {True, False}:
            return "mixed (allow_mutating was false for some steps of the run, not for others)"
        return "off (allow_mutating is true)"

    def report_line(self) -> str:
        s = self.summary()
        if True not in self.modes:
            return ""
        used = sum(e["let_through"] for e in s["allow"])
        return (f"network guard: {s['blocked_total']} request(s) that could change data were blocked"
                f" ({len(s['blocked'])} distinct), {used} let through by {len(s['allow'])} allow-list entr"
                f"{'y' if len(s['allow']) == 1 else 'ies'}, {len(s['websockets'])} WebSocket connection(s) opened")


def key_of(entry: dict) -> tuple:
    return entry["method"], entry["host"], entry["path"], entry.get("operation", "")


class ContextGuard:
    """The one route handler of one browser context (see the module docstring)."""

    def __init__(self, run_guard: RunGuard, context, blocking_: bool):
        self.run = run_guard
        self.blocking = blocking_
        self.context = context
        self.step = "(page load)"          # the step the requests belong to, set by the crawler before each action
        self.delegate = None               # a callable(route) for requests the guard lets through, or None
        self.step_blocked: list[dict] = []  # blocked since the last `take_blocked()`
        self.armed = False                 # set by the crawler before a press: from then on the page may not leave
        self.left = ""                     # the outside host a press tried to open
        self._routed = False

    # -- the one handler ---------------------------------------------------
    def handle(self, route) -> None:
        request = route.request
        away = self._leaving(request)
        if away:
            self.left = self.left or away
        block, method, host, path, used = self.run.decide(self.blocking, request.method, request.url)
        if block:
            key = (method, host, path)
            self.run.blocked[key] += 1
            self.run.first_step.setdefault(key, self.step)
            operation = operation_of(request)
            for e in self.step_blocked:
                if key_of(e) == (*key, operation):
                    e["count"] += 1
                    break
            else:
                self.step_blocked.append({"method": method, "host": host, "path": path, "count": 1,
                                          **({"operation": operation} if operation else {})})
            try:
                route.abort("aborted" if away else "blockedbyclient")     # "aborted" keeps the page that was open
            except Exception:              # the page is gone: nothing was sent either way
                pass
            return
        if away:
            try:
                route.abort("aborted")
            except Exception:
                pass
            return
        if used is not None:
            self.run.let_through[used] += 1
        if self.delegate is not None:
            self.delegate(route)
        else:
            route.continue_()

    def _leaving(self, request) -> str:
        """The outside host a top-level navigation after a press goes to; "" for every other request."""
        if not self.armed:
            return ""
        try:
            if not request.is_navigation_request():
                return ""
        except Exception:
            return ""
        try:
            if request.frame.parent_frame is not None:     # a frame inside the page is not the page leaving
                return ""
        except Exception:
            pass                                           # a new window's first request has no frame yet
        return self.run.outside(request.url)

    def take_blocked(self) -> list[dict]:
        """What was blocked since the last call (the step's own `blocked_requests`)."""
        taken, self.step_blocked = self.step_blocked, []
        return taken

    # -- registration ------------------------------------------------------
    def install(self) -> None:
        """Route every request through the guard. Only a blocking run needs it from the start."""
        if not self._routed:
            self.context.route("**/*", self.handle)
            self._routed = True

    def set_delegate(self, handler) -> None:
        """Hand the requests the guard lets through to `handler` (trace injection). Installs the route if it is
        not there yet; `clear_delegate` takes the handler out and, in a run that does not block, the route too."""
        self.delegate = handler
        self.install()

    def clear_delegate(self) -> None:
        self.delegate = None
        if not self.blocking and self._routed:
            try:
                self.context.unroute("**/*", self.handle, behavior="wait")
            except Exception:
                # Older Playwright (no `behavior`) or a failure while waiting for a running handler: ask once more,
                # without waiting, so a route is never left behind just because the patient form failed.
                try:
                    self.context.unroute("**/*", self.handle)
                except Exception:
                    pass
            self._routed = False

    # -- WebSockets --------------------------------------------------------
    def watch_page(self, page) -> None:
        try:
            opened = page._flowscout_sockets = []            # the page's own, for actions.release_step_through
            page.on("websocket", lambda ws: (opened.append(ws), self._on_websocket(ws)))
        except Exception:
            pass

    def _on_websocket(self, ws) -> None:
        try:
            parts = urlsplit(ws.url)
            self.run.websockets.add((parts.netloc.lower(), normalize_api_path(ws.url)))
        except Exception:
            pass


def guard_of(context):
    """The ContextGuard a context was created with (`new_context`), or None for a context made elsewhere."""
    return getattr(context, "_flowscout_guard", None)


def new_context(browser, config: dict, run_guard: RunGuard, storage_state=None):
    """THE way to open a browser context in this project (a test fails when any other call is left). Returns
    the context with its guard attached: a blocking run routes through it from the first request, popups and
    service workers included (service workers are blocked outright: a request they make does not pass a
    route)."""
    blocking_ = blocking(config)
    run_guard.modes.add(blocking_)
    options: dict = {"service_workers": "block"} if blocking_ else {}
    if storage_state:
        options["storage_state"] = storage_state
    context = browser.new_context(**options)
    guard = ContextGuard(run_guard, context, blocking_)
    context._flowscout_guard = guard
    if blocking_:
        guard.install()
    try:
        context.on("page", guard.watch_page)
    except Exception:
        pass
    return context


def run_guard_for(run, config: dict) -> RunGuard:
    """The run's guard, made on first use and kept on the run (`RunResult.guard`); the summary is read from it
    when the run is written."""
    guard = run.guard
    if guard is None:
        guard = RunGuard(config)
        run.guard = guard
    return guard
