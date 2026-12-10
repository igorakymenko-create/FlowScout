"""Reading the backend footprint of a step from a trace backend (Stage 3 of
the "Backend footprint and production heat via OpenTelemetry" plan): given
the trace ids Stage 2 stored on a step, ask Jaeger or Tempo what those
traces touched and reduce the answer to a small, safe summary.

This file is the PURE part: parse a backend's OTLP-JSON answer and reduce
it. No network, no Playwright. Everything here was written against real
responses (tests/fixtures/otel/), not against documentation:

- Jaeger v2 answers `{"result": {"resourceSpans": [...]}}`, ids in hex,
  one JSON object per line (a long trace may arrive as several lines).
- Tempo v1 answers `{"batches": [...]}` with ids in base64; a missing
  trace is a 404. Tempo v2 answers `{"trace": {"resourceSpans": [...]}}`;
  a missing trace is a 200 with `{"trace": {}}`.

What a footprint keeps, and what it never touches: service names, database
systems, messaging systems and (normalized) destinations, how many spans
there were and how many had an error status. It never reads or stores a
span's attributes beyond those, a status message, an exception event, a
URL or a statement -- a span's text is exactly where request data ends up.
"""
from __future__ import annotations

import base64
import copy
import binascii
import json
import os
import re
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from urllib.parse import quote, urljoin, urlsplit

from .api_calls import _is_identifier_segment, is_asset_path

# One place for semantic-convention renames. OpenTelemetry renamed db.system
# to db.system.name and messaging.destination to messaging.destination.name;
# both generations are alive at once (the demo's postgres is the new name,
# its redis the old one). The next rename is a one-line change here: the
# newest name first.
ATTRIBUTE_ALIASES = {
    "db_system": ("db.system.name", "db.system"),
    "messaging_system": ("messaging.system",),
    "messaging_destination": ("messaging.destination.name", "messaging.destination"),
    # Where a database (or other peer) lives: the name of an infrastructure
    # host, not user data. Only read on database spans, only as a bare host
    # name or address (see _clean_address) -- never a connection string.
    "server_address": ("server.address", "net.peer.name"),
    "server_port": ("server.port", "net.peer.port"),
}
SERVICE_NAME = "service.name"
# Spans a BROWSER's instrumentation sends are not backend work: they say what the page did, and whether they
# reach the backend before a step ends depends on the browser's timing, not on the state of any server. They
# are kept apart ("client_services"), never in the server set `blast` and `verify` work with. The mark is the
# resource's telemetry SDK language (checked against the OpenTelemetry demo: its frontend-web says "webjs",
# every server says cpp, go, java, nodejs, dotnet or nothing).
SDK_LANGUAGE = "telemetry.sdk.language"
CLIENT_SDK_LANGUAGES = frozenset({"webjs"})
# Every attribute key the reader ever looks at -- and so the only ones a
# test fixture may contain (test_fixtures_contain_only_whitelisted_data in
# tests/test_otel.py).
RECOGNISED_ATTRIBUTES = frozenset({SERVICE_NAME, SDK_LANGUAGE, *(n for names in ATTRIBUTE_ALIASES.values() for n in names)})

_UUID_ANYWHERE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_ERROR_CODES = {2, "2", "STATUS_CODE_ERROR"}
MAX_PAIRS = 300                        # service -> database / queue pairs kept per footprint
MAX_LISTED = 100                       # services / systems / destinations kept per footprint


def normalize_id(value) -> str:
    """A trace/span id as lowercase hex. Backends differ: Jaeger answers
    hex, Tempo answers base64 (protobuf JSON). An id that is neither comes
    back unchanged and lowercased, so a join on it simply won't match."""
    if not isinstance(value, str) or not value:
        return ""
    if re.fullmatch(r"[0-9a-fA-F]+", value) and len(value) in (16, 32):
        return value.lower()
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return value.lower()
    return raw.hex() if len(raw) in (8, 16) else value.lower()


def normalize_destination(name: str) -> str:
    """A messaging destination with per-instance parts replaced, the same
    rule as API paths: a reply queue named after a UUID, a topic per user
    or tenant. "orders" stays "orders"."""
    if not isinstance(name, str):
        return ""
    name = _UUID_ANYWHERE.sub("{id}", name)         # before splitting: a UUID contains the separator "-"
    return re.sub(r"[^.\-_/:]+", lambda m: "{id}" if _is_identifier_segment(m.group(0)) else m.group(0), name)[:120]


def _attr_value(attributes: list, names: tuple) -> str:
    """The string value of the first of `names` present (newest name first)."""
    found = {a.get("key"): a.get("value") or {} for a in attributes or [] if isinstance(a, dict)}
    for name in names:
        value = found.get(name)
        if isinstance(value, dict) and isinstance(value.get("stringValue"), str) and value["stringValue"]:
            return value["stringValue"]
    return ""


_ADDRESS = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,251}[A-Za-z0-9])?$")


def _clean_address(host: str, port: str) -> str:
    """"host:port" for a plain host name or IPv4 address, "" for anything
    else (a connection string, credentials, a path, an IPv6 literal): a
    value that is not clearly just a host is dropped, not trimmed."""
    if not isinstance(host, str) or not _ADDRESS.fullmatch(host):
        return ""
    return f"{host.lower()}:{port}" if re.fullmatch(r"[0-9]{1,5}", port) else host.lower()


def _attr_port(attributes: list, names: tuple) -> str:
    found = {a.get("key"): a.get("value") or {} for a in attributes or [] if isinstance(a, dict)}
    for name in names:
        value = found.get(name)
        if isinstance(value, dict):
            for kind in ("intValue", "stringValue"):
                if isinstance(value.get(kind), (str, int)) and re.fullmatch(r"[0-9]+", str(value[kind])):
                    return str(value[kind])
    return ""


def _resource_spans(doc) -> list:
    if not isinstance(doc, dict):
        return []
    if isinstance(doc.get("result"), dict):                      # Jaeger v3
        return doc["result"].get("resourceSpans") or []
    if isinstance(doc.get("batches"), list):                     # Tempo v1
        return doc["batches"]
    if isinstance(doc.get("trace"), dict):                       # Tempo v2 ({} when nothing was found)
        return doc["trace"].get("resourceSpans") or []
    return doc.get("resourceSpans") or []                        # plain OTLP


def parse_spans(body: str) -> list[dict] | None:
    """The spans of a trace answer, flattened, or None when the answer
    holds no spans (not found, or an empty trace). Every line of the body is
    read: a streamed answer can arrive in several chunks. Raises ValueError
    for a body that is not JSON at all -- the caller decides what that means
    (a backend error page is not 'trace not found')."""
    spans: list[dict] = []
    seen = set()
    if not (body or "").strip():
        return None
    try:
        docs = [json.loads(body)]                    # one document, possibly pretty-printed by a proxy
    except ValueError:
        docs = [json.loads(line) for line in body.splitlines() if line.strip()]     # newline-delimited chunks
    for doc in docs:
        for rs in _resource_spans(doc):
            resource_attrs = ((rs.get("resource") or {}).get("attributes")) if isinstance(rs, dict) else None
            service = _attr_value(resource_attrs, (SERVICE_NAME,)) or "(unknown service)"
            client = _attr_value(resource_attrs, (SDK_LANGUAGE,)).strip().lower() in CLIENT_SDK_LANGUAGES
            for scope in (rs.get("scopeSpans") or rs.get("instrumentationLibrarySpans") or []) if isinstance(rs, dict) else []:
                for s in scope.get("spans") or []:
                    if not isinstance(s, dict):
                        continue
                    key = (normalize_id(s.get("traceId")), normalize_id(s.get("spanId")))
                    if key in seen:                              # the same span in two chunks
                        continue
                    seen.add(key)
                    attrs = s.get("attributes")
                    status = s.get("status") or {}
                    messaging_system = _attr_value(attrs, ATTRIBUTE_ALIASES["messaging_system"])
                    db_system = _attr_value(attrs, ATTRIBUTE_ALIASES["db_system"])
                    spans.append({
                        "trace_id": key[0], "span_id": key[1], "service": service, "client": client,
                        "db_system": db_system,
                        "db_address": (_clean_address(_attr_value(attrs, ATTRIBUTE_ALIASES["server_address"]),
                                                      _attr_port(attrs, ATTRIBUTE_ALIASES["server_port"]))
                                       if db_system else ""),
                        "messaging_system": messaging_system,
                        "messaging_destination": (normalize_destination(_attr_value(attrs, ATTRIBUTE_ALIASES["messaging_destination"]))
                                                  if messaging_system else ""),
                        # only the code: a status MESSAGE can hold request data
                        "error": status.get("code") in _ERROR_CODES if isinstance(status, dict) else False,
                    })
    return spans or None


def _span_unit(span: dict, instances: list[str]) -> str:
    """The unit a span's database / queue is in a blast radius: `db:SYSTEM@ADDRESS` (the address as the footprint
    lists it, port-joined), the coarse `db:SYSTEM` when the span has no address, `queue:SYSTEM:DESTINATION`."""
    if span["db_system"]:
        system, address = span["db_system"], span["db_address"]
        if not address:
            return f"db:{system}"
        unit = f"{system}@{address}"
        joined = next((i for i in instances if i.startswith(unit + ":")), None)    # "redis@h" joins the single "redis@h:PORT"
        return f"db:{unit if unit in instances or joined is None else joined}"
    return f'queue:{span["messaging_system"]}:{span["messaging_destination"] or "?"}'


def reduce_footprint(spans: list[dict]) -> dict:
    """The footprint of one step from the spans of ALL its traces (the step's
    own id and the app's: a browser-instrumented app puts its own sampled
    context on most of its requests). Deterministic and sorted, so two
    readings of the same traces compare equal."""
    client_spans = [s for s in spans if s.get("client")]
    spans = [s for s in spans if not s.get("client")]            # the SERVER footprint: what the rest is computed from
    services = sorted({s["service"] for s in spans})
    databases = sorted({s["db_system"] for s in spans if s["db_system"]})
    # A database is a unit that can be stopped by its address, not by its
    # kind: "redis" alone cannot name the thing an operator would switch off.
    instances = sorted({f'{s["db_system"]}@{s["db_address"]}' for s in spans if s["db_system"] and s["db_address"]})
    # Instrumentation that sets the port on only some spans of one server must
    # not make two units of it: "redis@h" joins the single "redis@h:PORT".
    instances = [i for i in instances
                 if ":" in i.split("@", 1)[1] or len([j for j in instances if j.startswith(i + ":")]) != 1]
    unaddressed = sorted({s["db_system"] for s in spans if s["db_system"] and not s["db_address"]})
    messaging = sorted({(s["messaging_system"], s["messaging_destination"]) for s in spans if s["messaging_system"]})
    # Which service's span touched which database / queue. A span with `db.system` or `messaging.*` belongs to ITS
    # OWN service, so no parent span is needed. The unit names are the ones `blast.footprint_components` uses.
    pairs = sorted({(s["service"], _span_unit(s, instances)) for s in spans if s["db_system"] or s["messaging_system"]})
    return {
        "services": services[:MAX_LISTED],
        "db_systems": databases[:MAX_LISTED],
        "db_instances": instances[:MAX_LISTED],
        "db_unaddressed": unaddressed[:MAX_LISTED],
        "messaging": [{"system": system, "destination": destination} for system, destination in messaging][:MAX_LISTED],
        "service_calls": [list(p) for p in pairs][:MAX_PAIRS],
        "span_count": len(spans),
        "error_spans": sum(1 for s in spans if s["error"]),
        "client_services": sorted({s["service"] for s in client_spans})[:MAX_LISTED],
        "client_span_count": len(client_spans),
    }


# ---------------------------------------------------------------------------
# The backend client and the post-crawl pass
# ---------------------------------------------------------------------------
# Only urllib, like embeddings.py: reading a trace by id is a plain GET and
# a JSON body. A secret is never part of the config (only the NAME of the
# environment variable that holds it) and never part of an error message.

STATUS_RANK = {"not_found": 1, "partial": 2, "complete": 3}
DEFAULT_MAX_WAIT_S = 60.0
DEFAULT_POLL_S = 3.0
# Spans arrive in batches (an SDK flushes every few seconds, a backend then
# indexes them): a count that did not change for two quick polls proves
# nothing. Longer than the batch interval of a typical SDK.
DEFAULT_QUIET_S = 10.0
_KINDS = ("jaeger", "tempo")


class OtelBackendError(Exception):
    """The backend can't be read right now (not configured properly, not
    reachable, refused the credentials, answered something that is not a
    trace). Never carries a secret. The crawl is not failed by it."""


@dataclass
class BackendConfig:
    kind: str
    url: str
    auth: str = "none"
    tenant: str = ""
    max_wait_s: float = DEFAULT_MAX_WAIT_S
    poll_s: float = DEFAULT_POLL_S
    quiet_s: float = DEFAULT_QUIET_S
    timeout_s: float = 20.0
    secret: str = field(default="", repr=False)           # never printed, never serialized


def _number(cfg: dict, key: str, default: float, minimum: float = 0.0) -> float:
    value = cfg.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < minimum:
        raise OtelBackendError(f'otel_backend "{key}" must be a number >= {minimum:g}')
    return float(value)


def backend_from_config(cfg, environ=None) -> BackendConfig:
    """Validate the `otel_backend` block. The secret (bearer token, or
    "user:password" for basic) is read from the environment variable NAMED
    by `secret_env`; the config itself never holds it."""
    environ = os.environ if environ is None else environ
    if not isinstance(cfg, dict):
        raise OtelBackendError('"otel_backend" must be an object')
    kind = cfg.get("kind")
    if kind not in _KINDS:
        raise OtelBackendError(f'otel_backend "kind" must be one of {", ".join(_KINDS)}')
    url = cfg.get("url")
    if not isinstance(url, str) or not url.strip():
        raise OtelBackendError('otel_backend "url" is required')
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise OtelBackendError('otel_backend "url" must be an http(s) URL')
    if parts.username or parts.password:
        raise OtelBackendError('otel_backend "url" must not contain credentials; use "secret_env"')
    if parts.query or parts.fragment:
        raise OtelBackendError('otel_backend "url" must not contain a query string or fragment')
    auth = cfg.get("auth", "none")
    if auth not in ("none", "bearer", "basic"):
        raise OtelBackendError('otel_backend "auth" must be none, bearer or basic')
    secret = ""
    if auth != "none":
        env_name = cfg.get("secret_env")
        if not isinstance(env_name, str) or not env_name:
            raise OtelBackendError(f'otel_backend "secret_env" (the NAME of an environment variable) is required for auth "{auth}"')
        secret = environ.get(env_name, "")
        if not secret:
            raise OtelBackendError(f"environment variable {env_name} is not set (put it in .env.local)")
        if auth == "basic" and ":" not in secret:
            raise OtelBackendError(f'{env_name} must hold "user:password" for basic auth')
    max_wait_s = _number(cfg, "max_wait_s", DEFAULT_MAX_WAIT_S)
    quiet_s = _number(cfg, "quiet_s", DEFAULT_QUIET_S)
    if quiet_s > max_wait_s:
        # A trace settles only after its span count held still for quiet_s;
        # with a shorter ceiling no step could ever be "complete".
        raise OtelBackendError(f'otel_backend "max_wait_s" ({max_wait_s:g}) is shorter than "quiet_s" ({quiet_s:g}): '
                               f"no trace could ever count as complete; raise max_wait_s or lower quiet_s")
    return BackendConfig(
        kind=kind, url=url.strip().rstrip("/"), auth=auth, secret=secret,
        tenant=str(cfg.get("tenant") or ""),
        max_wait_s=max_wait_s, poll_s=_number(cfg, "poll_s", DEFAULT_POLL_S, 0.1), quiet_s=quiet_s,
    )


def _trace_url(cfg: BackendConfig, trace_id: str) -> str:
    safe = quote(trace_id, safe="")
    # Jaeger v2's query API (v3). Jaeger v1's /api/traces answers another
    # shape and is NOT supported. Tempo's v1 route answers 404 for a missing
    # trace; its v2 route answers 200 with an empty trace, harder to tell
    # from a lookup that worked.
    return f"{cfg.url}/api/v3/traces/{safe}" if cfg.kind == "jaeger" else f"{cfg.url}/api/traces/{safe}"


def _headers(cfg: BackendConfig) -> dict:
    headers = {"Accept": "application/json"}
    if cfg.auth == "bearer":
        headers["Authorization"] = f"Bearer {cfg.secret}"
    elif cfg.auth == "basic":
        headers["Authorization"] = "Basic " + base64.b64encode(cfg.secret.encode("utf-8")).decode("ascii")
    if cfg.tenant:
        headers["X-Scope-OrgID"] = cfg.tenant
    return headers


def _is_trace_not_found(cfg: BackendConfig, body: str) -> bool:
    """A 404 can mean "no such trace" or "no such route" (a wrong base path,
    a Jaeger that doesn't have this API). Only the first is a result: the
    second would otherwise turn every step into "not found"."""
    if cfg.kind == "tempo":
        return not body.strip()                       # Tempo: an empty 404 body for a missing trace
    try:
        doc = json.loads(body)
    except ValueError:
        return False
    return isinstance(doc, dict) and isinstance(doc.get("error"), dict)


class _SameOriginRedirects(urllib.request.HTTPRedirectHandler):
    """urllib copies every header it was given, Authorization and the tenant
    id included, onto a redirected request, to whatever host that points at.
    A backend (or a proxy in front of it) that answers 3xx to another origin
    must not receive the credential: such a redirect is refused, one that
    stays on the same scheme, host and port is followed."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old, new = urlsplit(req.full_url), urlsplit(urljoin(req.full_url, newurl))
        if _origin(old) != _origin(new):
            if fp is not None:
                fp.close()
            raise OtelBackendError(f"{_host_port(old)} redirected to a different scheme, host or port; not followed, "
                                   "so the credentials and the tenant id stay where they were configured "
                                   "(put the final address in otel_backend.url if it is the right one)")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin(parts) -> tuple:
    return (parts.scheme, (parts.hostname or ""), parts.port or _DEFAULT_PORTS.get(parts.scheme))


def _host_port(parts) -> str:
    """Host and port only: a url may carry user:password@ in its netloc."""
    return f"{parts.hostname}:{parts.port}" if parts.port else str(parts.hostname)


_OPENER = urllib.request.build_opener(_SameOriginRedirects)


def _open(request, timeout):
    return _OPENER.open(request, timeout=timeout)


def fetch_trace(cfg: BackendConfig, trace_id: str, opener=None, sleep=time.sleep) -> list[dict] | None:
    """The spans of one trace, None if the backend has no such trace (yet).
    Retries a 429 and a 502/503/504 twice. Everything else that goes wrong
    raises OtelBackendError with a message that names no secret and no URL."""
    opener = opener or _open
    where = _host_port(urlsplit(cfg.url))
    request = urllib.request.Request(_trace_url(cfg, trace_id), headers=_headers(cfg), method="GET")
    for attempt in range(3):
        try:
            with opener(request, timeout=cfg.timeout_s) as resp:
                body = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace") if exc.fp is not None else ""
            if exc.code == 404:
                if _is_trace_not_found(cfg, detail):
                    return None
                raise OtelBackendError(f"{where} answered 404 that is not 'trace not found' -- check the url "
                                       f"(including any base path) and that this is a {cfg.kind} with the supported API") from None
            if exc.code in (400, 422):
                return None                  # the backend rejected THIS id (not W3C, e.g. an app's own format): no such trace
            if exc.code in (401, 403):
                raise OtelBackendError(f"{where} refused the credentials (HTTP {exc.code})") from None
            if exc.code in (429, 502, 503, 504) and attempt < 2:
                sleep(1.0 + attempt)
                continue
            raise OtelBackendError(f"{where} answered HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise OtelBackendError(f"{where} is unreachable ({type(reason).__name__})") from None
        try:
            return parse_spans(body)
        except ValueError:
            raise OtelBackendError(f"{where} answered something that is not JSON") from None
    raise OtelBackendError(f"{where} kept answering with an error")


@dataclass
class _TraceState:
    spans: list | None = None
    count: int = -1
    changed_at: float = 0.0
    settled: bool = False
    answered: bool = False       # the backend ANSWERED (a trace, or 'no such trace') -- an error is not an answer


def _step_groups(run) -> list[list]:
    """The traced steps of a run, grouped so that one real step is one group.
    In memory a step shared by several flows is a single Transition object;
    after flows.json is reloaded it is a separate, identical copy per flow,
    so object identity cannot be the key. A step is the same step when it
    has the same persona, start state, action AND the same trace ids (two
    separate executions of one action have different ids and stay apart)."""
    groups: dict[tuple, list] = {}
    seen = set()
    for flow in run.flows:
        for t in flow.transitions:
            if t.trace_ids and id(t) not in seen:
                seen.add(id(t))
                key = (flow.persona, t.from_fp, t.action_norm_signature, tuple(t.trace_ids))
                groups.setdefault(key, []).append(t)
    return list(groups.values())


def _representative(group: list):
    return max(group, key=lambda t: _quality(t.backend_footprint) if t.backend_footprint else (-1, 0, 0))


def _share_footprints(groups: list[list]) -> None:
    """Every copy of a step carries the footprint read for it."""
    for group in groups:
        rep = _representative(group)
        for t in group:
            if t is not rep and rep.backend_footprint is not None:
                t.backend_footprint = copy.deepcopy(rep.backend_footprint)


def read_footprints(run, cfg: BackendConfig, fetch=None, clock=time.monotonic, sleep=time.sleep,
                    workers: int = 8) -> str:
    """Fill `backend_footprint` on every step that has trace ids, and return
    the run's `otel_status`. Polls until each step's traces were found and
    their span count held still for `quiet_s`, or `max_wait_s` is up --
    whichever comes first. Safe to repeat: a step already `complete` is not
    read again, and a worse result never replaces a better one, so a late
    run against a backend that is down destroys nothing."""
    groups = _step_groups(run)
    try:
        return _read_steps([_representative(g) for g in groups], cfg, fetch, clock, sleep, workers)
    finally:
        _share_footprints(groups)


def _read_steps(all_steps: list, cfg: BackendConfig, fetch, clock, sleep, workers: int) -> str:
    fetch = fetch or (lambda trace_id: fetch_trace(cfg, trace_id))
    if not all_steps:
        return "skipped: no step has trace ids (is otel_propagation on?)"
    # A complete footprint is left alone -- except one read before database
    # addresses were captured ("db_instances" missing): it is read again, and
    # "never replace better with worse" keeps the old one if the trace is gone.
    steps = [t for t in all_steps
             if (t.backend_footprint or {}).get("status") != "complete" or is_legacy_footprint(t.backend_footprint)]
    if not steps:
        return f"ok: all {len(all_steps)} traced steps were already complete"

    states: dict[str, _TraceState] = {tid: _TraceState() for t in steps for tid in t.trace_ids}
    start = clock()
    # Traces take a moment to appear in a backend, so "nothing found yet" is
    # not given up on at once, but it does not hold the run for the whole
    # ceiling either: half the ceiling (30 s of the default 60), at least two
    # quiet periods, never more than max_wait_s. Scaling with the ceiling keeps
    # `flowscout footprint --wait 300` for a slow ingest path meaningful.
    nothing_found_grace = min(cfg.max_wait_s, max(2 * cfg.quiet_s, cfg.max_wait_s / 2))
    error = ""
    all_found_settled_since = None
    with ThreadPoolExecutor(max_workers=workers) as pool:
        while True:
            pending = [tid for tid, st in states.items() if not st.settled]
            if not pending:
                break
            results = list(pool.map(lambda tid: _safe_fetch(fetch, tid), pending))
            now = clock()
            for tid, (spans, err) in zip(pending, results):
                if err:
                    error = err
                    continue
                st = states[tid]
                st.answered = True
                count = len(spans) if spans else -1
                # A trace only grows. An answer with FEWER spans than one already
                # read (a querier that has not caught up, a flapping backend, a
                # plain "not found") is not new information: the earlier reading
                # stays and the quiet period keeps running.
                if count > st.count:
                    st.count, st.spans, st.changed_at = count, spans, now
                st.settled = st.spans is not None and (now - st.changed_at) >= cfg.quiet_s
            if error or now - start >= cfg.max_wait_s:
                break
            # A step's ids can include the app's own, which the backend may
            # never hold (sampled out, not instrumented). Once every trace
            # that WAS found has settled, wait one more quiet period for the
            # rest and then stop: they stay "not found" instead of holding
            # every run, and every repeat, open for the whole ceiling.
            found = [st for st in states.values() if st.spans is not None]
            if not found and now - start >= nothing_found_grace:
                break           # no id answered with a trace for a while (an error would have ended the loop above): an uninstrumented app, not a slow one
            if found and all(st.settled for st in found):
                all_found_settled_since = all_found_settled_since if all_found_settled_since is not None else now
                if now - all_found_settled_since >= cfg.quiet_s:
                    break
            else:
                all_found_settled_since = None
            sleep(cfg.poll_s)

    counts = {"complete": 0, "partial": 0, "not_found": 0, "unchanged": 0, "unread": 0}
    for t in steps:
        found = [states[tid] for tid in t.trace_ids if states[tid].spans is not None]
        if not found and not all(states[tid].answered for tid in t.trace_ids):
            counts["unread"] += 1                         # could not ASK: that says nothing about the trace
            continue
        if not found:
            status = "not_found"
        elif len(found) == len(t.trace_ids) and all(st.settled for st in found):
            status = "complete"
        else:
            status = "partial"
        footprint = reduce_footprint([s for st in found for s in st.spans]) if found else {}
        footprint.update({"status": status, "traces_found": len(found), "traces_total": len(t.trace_ids)})
        by_call = split_by_call(t, {tid: states[tid].spans for tid in t.trace_ids}) if found else None
        if by_call is not None:
            footprint["by_call"] = by_call
        if unfinished_calls(t):
            footprint["unfinished_calls"] = unfinished_calls(t)
        if t.backend_footprint and _quality(footprint) < _quality(t.backend_footprint):
            counts["unchanged"] += 1                      # never trade a better answer for a worse one
            continue
        t.backend_footprint = footprint
        counts[status] += 1

    summary = (f"{counts['complete']} complete, {counts['partial']} partial, {counts['not_found']} not found"
               + (f", {counts['unchanged']} kept from an earlier reading" if counts["unchanged"] else "")
               + (f", {counts['unread']} not read" if counts["unread"] else "")
               + f" (of {len(steps)} steps read)")
    if error:
        return f"unavailable: {error}; {summary}"
    return (f"ok: {summary}" if not counts["partial"] and not counts["not_found"]
            else f"incomplete: {summary}")


def call_key(call: dict) -> str:
    """The name of an API call in a footprint split: "METHOD /normalised/path" and, for GraphQL, the operation name."""
    return " ".join(x for x in (call.get("method", ""), call.get("path", ""), call.get("operation") or "") if x)


_PIECE_KEYS = ("services", "db_systems", "db_instances", "db_unaddressed", "messaging", "service_calls", "span_count", "error_spans")


def _piece(spans: list[dict], ids: list[str], found: int) -> dict:
    """What the server-side spans of some traces touched: the footprint's own sets (no browser telemetry), plus how
    many traces that is and how many of them the backend had."""
    fp = reduce_footprint(spans) if spans else {}
    out = {k: fp[k] for k in _PIECE_KEYS if k in fp}
    out.update({"traces": len(ids), "traces_found": found})
    return out


def split_by_call(step, trace_spans: dict) -> dict | None:
    """A step's footprint split by the API call whose request carried each trace (`api_calls[].trace_ids`, written
    by the injector). {"calls": {call: piece}, "unattributed": piece} or None when the step has no call that names
    a trace (an older record, propagation off, no call): unknown, not "nothing".

    A trace goes to a call only when that call is the only one that carries it. A trace the app reuses on several
    calls, one that no call names (the page's own document load, a request that was not recorded) or that was cut
    off by the per-step cap is `unattributed`: it is the page's work, not a call's. The step's own footprint is
    still the union of all of them. A call made several times, or with several statuses, is one group."""
    entries = [c for c in (getattr(step, "api_calls", None) or []) if isinstance(c, dict) and c.get("trace_ids")]
    if not entries:
        return None
    readable = set(step.trace_ids or [])
    owners: dict[str, set] = {}
    for c in entries:
        for tid in c["trace_ids"]:
            owners.setdefault(tid, set()).add(call_key(c))
    by_call: dict[str, list] = {}
    for tid in sorted(owners):
        if len(owners[tid]) == 1 and tid in readable:
            by_call.setdefault(next(iter(owners[tid])), []).append(tid)
    taken = {tid for ids in by_call.values() for tid in ids}
    calls = {}
    for key in sorted(by_call):
        ids = by_call[key]
        calls[key] = _piece([sp for tid in ids for sp in (trace_spans.get(tid) or [])], ids, sum(1 for t in ids if trace_spans.get(t)))
    rest = [tid for tid in (step.trace_ids or []) if tid not in taken]
    return {"calls": calls,
            "unattributed": _piece([sp for tid in rest for sp in (trace_spans.get(tid) or [])], rest,
                                   sum(1 for t in rest if trace_spans.get(t)))}


def is_legacy_footprint(fp: dict) -> bool:
    """A footprint read before database addresses (`db_instances`) or the browser/server split
    (`client_services`) existed: it is read again, and "never replace better with worse" keeps the old one if
    the trace is gone."""
    return "db_instances" not in fp or "client_services" not in fp


def unfinished_calls(step) -> list[str]:
    """The step's API calls that had NOT finished when the step was recorded:
    no response within the step window ("pending") or a request that failed
    outright. A request the browser cancelled (navigating away) counts too:
    the server may still have been working on it, so its trace can be short
    and quiet; the unfinished list says "cancelled by the browser" for it. "complete" in a footprint says the TRACE stopped growing, not
    that the request ended: a checkout still running when the step window
    closed leaves a short, quiet, "complete" trace of its first few spans.
    A cancelled request for a static asset (by the path's extension) is not one of them -- also in a run saved
    before the recorder dropped it. Empty when calls were not recorded (nothing is known) or all finished."""
    return sorted({f'{c.get("method", "")} {c.get("path", "")}' + (" (cancelled by the browser)" if c.get("aborted") else "")
                   for c in getattr(step, "api_calls", None) or []
                   if isinstance(c, dict) and (c.get("pending") or c.get("failed"))
                   and not (c.get("aborted") and is_asset_path(c.get("path", "")))})


def _quality(footprint: dict) -> tuple:
    """How good a reading is, for "never replace better with worse": its
    status first, then how many traces and spans it found."""
    return (STATUS_RANK.get(footprint.get("status"), 0), footprint.get("traces_found", 0),
            footprint.get("span_count", 0) + footprint.get("client_span_count", 0))


def _safe_fetch(fetch, trace_id):
    try:
        return fetch(trace_id), ""
    except OtelBackendError as exc:
        return None, str(exc)
    except Exception as exc:                              # a bug in a fake or the client must not end a crawl
        return None, f"unexpected {type(exc).__name__}"
