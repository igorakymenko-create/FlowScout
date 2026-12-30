"""Recording which XHR/fetch requests one UI action caused (Stage 1 of the
"Backend footprint and production heat via OpenTelemetry" roadmap entry).

Purely observational and deliberately minimal about what it keeps: per
request only the HTTP method, a NORMALIZED path (never a query string,
never a body, never a header) and the response status. The one narrow
exception is a GraphQL operation NAME (see graphql_operation_names) --
without it every call of a GraphQL app collapses into one "POST /graphql".

This module never logs and never raises out of a listener: a request it
can't make sense of is skipped, and a body it can't parse yields
"(anonymous)". Nothing here imports Playwright, so everything is testable
with fake request objects.
"""
from __future__ import annotations

import json
import re
import time
from fnmatch import fnmatchcase
from urllib.parse import parse_qsl, unquote, urlsplit

from .fingerprint import _NUMERIC, _UUID
from .risk import domain_allowed
from .telemetry_paths import as_pattern_list, is_telemetry_export

RECORDED_RESOURCE_TYPES = ("xhr", "fetch")
# Responses of these content types are assets, not API calls, even when the app fetches them with fetch()/XHR
# (the OpenTelemetry demo fetches every product image that way): left out of what a step is said to have called.
# Config `api_ignore_content_types` replaces the list ([] = record everything the browser calls xhr/fetch).
DEFAULT_IGNORED_CONTENT_TYPES = ("image/", "font/", "audio/", "video/")
# A request the browser CANCELLED (a click navigated away) has no response, so its content type is not known: such a
# request is an asset by its path's extension. Config `api_ignore_extensions` replaces the list ([] = keep them all).
DEFAULT_IGNORED_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".svg", ".ico", ".bmp",
                              ".woff", ".woff2", ".ttf", ".otf", ".mp3", ".mp4", ".webm")
MAX_ENTRIES_PER_STEP = 50
# Trace ids kept per entry of a step's calls (a call repeated more often is still counted, its later ids are not kept).
MAX_TRACE_IDS_PER_CALL = 10
# Raw (pre-dedup) requests kept per step -- a polling page can fire
# thousands; past this they're only counted as dropped.
MAX_RAW_REQUESTS = 2000
PLACEHOLDER = "{id}"
ANONYMOUS_OPERATION = "(anonymous)"
# A choice whose value is this short, or only digits ("2", "10": a quantity), is too common to be told from another parameter's value.
MIN_CHOICE_CHARS = 2

_HEX_TOKEN = re.compile(r"^[0-9a-f]{16,}$", re.I)       # md5/sha/ObjectId-like
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_JWT_LIKE = re.compile(r"^[\w-]{10,}\.[\w-]{10,}\.[\w-]{10,}$")
_OPERATION_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_MAX_BODY_CHARS = 1_000_000
_MAX_OPERATIONS_LISTED = 20
_MAX_PATH_CHARS = 200


def _is_identifier_segment(seg: str) -> bool:
    """A path segment that is a per-instance value (an id, a token, an
    email), not part of the endpoint's own name."""
    if not seg:
        return False
    if _NUMERIC.match(seg) or _UUID.match(seg) or _HEX_TOKEN.match(seg) or _DATE.match(seg):
        return True
    if "@" in seg or _JWT_LIKE.match(seg):
        return True
    digits = sum(ch.isdigit() for ch in seg)
    has_letter = any(ch.isalpha() for ch in seg)
    # "a1b2c3d4"-style opaque ids, but not short version-ish words (v2)
    if len(seg) >= 8 and has_letter and digits >= 3:
        return True
    # long opaque token (base64url-ish) that contains a digit
    if len(seg) >= 20 and digits >= 1 and re.fullmatch(r"[A-Za-z0-9_\-]+", seg):
        return True
    return False


def carries_choice(query: str, choice: str | None) -> bool:
    """Whether a request's query string holds the option the step has just chosen: one parameter VALUE equal to it, whole and
    case-insensitive. Only this boolean is ever kept: neither the query nor the value is stored or returned. A value too short
    or only digits to be told from another parameter's is never matched (a quantity "2" would match "?page=2")."""
    choice = (choice or "").strip().lower()
    if len(choice) < MIN_CHOICE_CHARS or choice.isdigit() or not query:
        return False
    try:
        return any(value.strip().lower() == choice for _, value in parse_qsl(query))
    except Exception:
        return False


def is_asset_path(path: str, extensions=DEFAULT_IGNORED_EXTENSIONS) -> bool:
    """Whether a URL path names a static asset by its extension (a query string is not part of a path)."""
    return path.lower().endswith(tuple(str(e).lower() for e in extensions))        # no extensions: nothing matches


def normalize_api_path(url: str) -> str:
    """The path of `url` with every per-instance segment replaced by
    "{id}": numeric ids, UUIDs, long hex tokens, dates, emails, JWT-like
    and other opaque tokens. Query string, fragment and ";params" are
    dropped entirely -- never kept, not even normalized, since a query
    VALUE or a path-parameter is exactly where session ids and tokens
    live (see Transition.form_fields for the same principle)."""
    try:
        path = urlsplit(url).path
    except Exception:
        return "/"
    segments = []
    for raw in path.split("/"):
        raw = raw.split(";", 1)[0]
        # Decoded only to CLASSIFY (an email arrives as %40); the output
        # keeps the original encoding so an encoded "/" inside a segment
        # can't turn into a fake extra path level.
        segments.append(PLACEHOLDER if _is_identifier_segment(unquote(raw)) else raw)
    out = "/".join(segments) or "/"
    if not out.startswith("/"):
        out = "/" + out
    return out[:_MAX_PATH_CHARS]


def is_graphql_path(path: str, graphql_paths: list[str] | None = None) -> bool:
    """Whether `path` (a raw URL path) is a GraphQL endpoint: the
    operator's explicit `graphql_paths` (fnmatch patterns, matched against
    the whole path) if given, plus the default heuristic of "graphql"
    appearing in the path. Never decided by looking at a request body --
    that would mean reading every POST."""
    if "graphql" in path.lower():
        return True
    # fnmatchcase: plain fnmatch folds case/separators per OS, so the same
    # config would match different URLs on Windows and Linux.
    return any(fnmatchcase(path, pattern) for pattern in (graphql_paths or []))


def _clean_operation(value) -> str:
    return value if isinstance(value, str) and _OPERATION_NAME.match(value) else ANONYMOUS_OPERATION


def graphql_operation_names(method: str, url: str, post_data) -> str:
    """The operation NAME(S) of a GraphQL request, comma-joined for a
    batch, "(anonymous)" for a nameless operation or anything that can't
    be read. The only thing ever taken from a request body or query
    string, and only the operationName field, only when it matches a plain
    identifier pattern: never the query text, never `variables`. A parse
    failure silently yields "(anonymous)" -- the body is never echoed into
    an error message or a log."""
    try:
        if method.upper() == "GET":
            for key, value in parse_qsl(urlsplit(url).query, keep_blank_values=True):
                if key == "operationName":
                    return _clean_operation(value)
            return ANONYMOUS_OPERATION
        if not isinstance(post_data, str) or len(post_data) > _MAX_BODY_CHARS:
            return ANONYMOUS_OPERATION
        body = json.loads(post_data)
        operations = body if isinstance(body, list) else [body]
        names = [_clean_operation(op.get("operationName")) if isinstance(op, dict) else ANONYMOUS_OPERATION
                 for op in operations]
        if not names:
            return ANONYMOUS_OPERATION
        listed = ", ".join(names[:_MAX_OPERATIONS_LISTED])
        if len(names) > _MAX_OPERATIONS_LISTED:
            listed += f", +{len(names) - _MAX_OPERATIONS_LISTED} more"
        return listed
    except Exception:
        return ANONYMOUS_OPERATION


# What a browser or a framework puts on a request it makes before anyone asked for the page (Next.js, the Speculation
# Rules API, `<link rel=prefetch>`). Recognised by the request, never by a list of addresses.
_PREFETCH_HEADERS = ("next-router-prefetch", "next-router-segment-prefetch", "x-middleware-prefetch")
_PURPOSE_HEADERS = ("purpose", "sec-purpose", "x-purpose", "x-moz")


def is_prefetch(headers) -> bool:
    return (any(headers.get(name) for name in _PREFETCH_HEADERS)
            or any("prefetch" in str(headers.get(name, "")).lower() for name in _PURPOSE_HEADERS))


class ApiCallRecorder:
    """Collects the XHR/fetch requests one action causes. Attribution is
    by request OBJECT, not by time: a request is only ever tracked if its
    `request` event fired while this recorder was attached, so a late
    response belonging to an earlier step is ignored rather than
    mis-attributed to this one."""

    def __init__(self, allowed_domains: list[str], graphql_paths: list[str] | None = None,
                 max_entries: int = MAX_ENTRIES_PER_STEP, clock=time.monotonic,
                 telemetry_paths: list[str] | None = None, ignored_content_types=None, ignored_extensions=None,
                 unwaited: list | None = None):
        # The run's requests that once reached the ceiling of a wait, [{"method", "path"}]: never waited for again.
        self.unwaited = unwaited
        self.allowed_domains = list(allowed_domains or [])
        self.ignored_content_types = tuple(
            str(t).lower() for t in (DEFAULT_IGNORED_CONTENT_TYPES if ignored_content_types is None else ignored_content_types))
        self.ignored_extensions = tuple(
            str(e).lower() for e in (DEFAULT_IGNORED_EXTENSIONS if ignored_extensions is None else ignored_extensions))
        self.telemetry_paths = as_pattern_list(telemetry_paths)
        self.graphql_paths = as_pattern_list(graphql_paths)
        self.max_entries = max_entries
        self._records: list[dict] = []
        self._by_request: dict = {}
        self._dropped_raw = 0
        self._clock = clock
        self._last_activity: float | None = None
        self._seen_keys: set = set()
        # The option a <select> action is choosing (set by the action before it runs; None for any other action). It is compared with
        # each request's query values in memory and is not kept in a record.
        self.choice: str | None = None

    # -- event handlers (each swallows everything: a side channel only) --
    def on_request(self, request) -> None:
        try:
            if request.resource_type not in RECORDED_RESOURCE_TYPES:
                return
            url = request.url
            parts = urlsplit(url)
            if not domain_allowed(parts.netloc, self.allowed_domains):
                return
            if is_telemetry_export(request.method, url, self.telemetry_paths):
                return          # the app's own telemetry export, not an API call
            if len(self._records) >= MAX_RAW_REQUESTS:
                self._dropped_raw += 1
                return
            method = (request.method or "GET").upper()
            record = {"method": method, "path": normalize_api_path(url), "request": request,
                      "status": None, "failed": False, "operation": None, "repeat": False,
                      "carries_choice": carries_choice(parts.query, self.choice),
                      "prefetch": is_prefetch(getattr(request, "headers", None) or {})}
            if is_graphql_path(parts.path, self.graphql_paths):
                post_data = None
                if method != "GET":
                    try:
                        post_data = request.post_data
                    except Exception:
                        post_data = None
                record["operation"] = graphql_operation_names(method, url, post_data)
            # A repeat of a (method, path, operation) already seen in this
            # step -- a poller, a retry loop -- is still recorded and
            # counted, but never holds up settling: otherwise a 500 ms
            # poll would keep every step at the full wait ceiling.
            key = (record["method"], record["path"], record["operation"])
            record["repeat"] = key in self._seen_keys
            record["given_up"] = {"method": method, "path": record["path"]} in (self.unwaited or [])
            record["started"] = self._clock()
            self._seen_keys.add(key)
            self._records.append(record)
            self._by_request[request] = record
            if not record["repeat"] and not record["given_up"]:
                self._last_activity = self._clock()
        except Exception:
            pass

    def on_response(self, response) -> None:
        try:
            record = self._by_request.get(response.request)
            if record is not None and self._is_asset(response):
                self._records.remove(record)           # an asset fetched by script: not an API call
                del self._by_request[response.request]
                return
            if record is not None:
                record["status"] = response.status
                if not record["repeat"] and not record["given_up"]:
                    self._last_activity = self._clock()
        except Exception:
            pass

    def _is_asset(self, response) -> bool:
        if not self.ignored_content_types:
            return False
        try:
            ctype = (response.headers.get("content-type") or "").strip().lower()
        except Exception:
            return False
        return bool(ctype) and ctype.startswith(self.ignored_content_types)

    def on_failed(self, request) -> None:
        try:
            record = self._by_request.get(request)
            if record is not None:
                record["failed"] = True
                # "net::ERR_ABORTED": the browser cancelled it (a click navigated away, a
                # beacon was dropped). Only that fact is kept, never the error text.
                failure = getattr(request, "failure", None)
                record["aborted"] = isinstance(failure, str) and "ERR_ABORTED" in failure
                if record["aborted"] and is_asset_path(urlsplit(request.url).path, self.ignored_extensions):
                    self._records.remove(record)           # a cancelled asset fetch: not an API call, and it has no type to tell
                    return
                if not record["repeat"] and not record["given_up"]:
                    self._last_activity = self._clock()
        except Exception:
            pass

    # -- state --
    def pending_count(self) -> int:
        """Tracked requests with neither a response nor a failure yet."""
        return sum(1 for r in self._records if r["status"] is None and not r["failed"])

    def settled(self, quiet_s: float) -> bool:
        """True when it's reasonable to stop waiting: nothing tracked is
        still unanswered AND the last tracked request/response was at
        least `quiet_s` ago. The quiet period matters because real apps
        fire requests in WAVES (OrangeHRM: a translations call, then the
        page's data calls the same millisecond it answers) -- "nothing
        pending right now" alone would stop between the waves. A step that
        never fired a tracked request is settled at once (no extra wait)."""
        if self._last_activity is None:
            return True
        blocking = sum(1 for r in self._records
                       if r["status"] is None and not r["failed"] and not r["repeat"] and not r.get("given_up"))
        return blocking == 0 and (self._clock() - self._last_activity) >= quiet_s

    def give_up(self, age_s: float) -> None:
        """Called when a wait reached its ceiling: every request still unanswered that is at least `age_s` old is added
        to `unwaited`. A younger one only happened to start late, and is not blamed."""
        if self.unwaited is None:
            return
        for r in self._records:
            if r["status"] is None and not r["failed"] and not r["repeat"] and self._clock() - r["started"] >= age_s:
                named = {"method": r["method"], "path": r["path"]}
                if named not in self.unwaited:
                    self.unwaited.append(named)

    def result(self, trace_of=None) -> tuple[list[dict], bool]:
        """(entries, truncated). Entries are deduplicated on
        (method, path, operation, status, failed, pending, prefetch), in order of
        first appearance, each with a `count`. `truncated` is True if the
        entry cap or the raw-request cap dropped anything. `trace_of` (request -> trace id or None): when given,
        each entry lists the trace ids of the requests it stands for (`trace_ids`, at most
        MAX_TRACE_IDS_PER_CALL, in order), so a step's backend footprint can be split by the call behind it."""
        entries: dict[tuple, dict] = {}
        truncated = self._dropped_raw > 0
        for r in self._records:
            pending = r["status"] is None and not r["failed"]
            aborted = bool(r.get("aborted"))
            key = (r["method"], r["path"], r["operation"], r["status"], r["failed"], pending, aborted, r["prefetch"])
            entry = entries.get(key)
            tid = trace_of(r.get("request")) if trace_of is not None else None
            if entry is not None:
                entry["count"] += 1
                if r.get("carries_choice"):
                    entry["carries_choice"] = True
                if tid and tid not in entry.setdefault("trace_ids", []) and len(entry["trace_ids"]) < MAX_TRACE_IDS_PER_CALL:
                    entry["trace_ids"].append(tid)
                continue
            if len(entries) >= self.max_entries:
                truncated = True
                continue
            entry = {"method": r["method"], "path": r["path"], "status": r["status"], "count": 1}
            if r["operation"] is not None:
                entry["operation"] = r["operation"]
            if r["failed"]:
                entry["failed"] = True
                if aborted:
                    entry["aborted"] = True
            if pending:
                entry["pending"] = True
            if tid:
                entry["trace_ids"] = [tid]
            if r["prefetch"]:
                entry["prefetch"] = True                   # a page loaded ahead; only when true, as below
            if r.get("carries_choice"):
                entry["carries_choice"] = True             # only when true: an entry of any other action stays as it was
            entries[key] = entry
        return list(entries.values()), truncated
