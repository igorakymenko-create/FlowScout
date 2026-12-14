"""Trace-context propagation (Stage 2 of the "Backend footprint and
production heat via OpenTelemetry" plan): tag the requests one UI action
causes with a W3C `traceparent` (sampled) and an opaque `baggage`, so a
trace backend can later be asked "what did this step do" (Stage 3).

Opt-in (`"otel_propagation": true`), never needs an OTel package -- these
are two HTTP headers -- and only ever runs for the FINAL step of a replay,
like api_calls.py, so the backend isn't flooded by replays of already-seen
prefixes.

Every request FlowScout tags gets its OWN trace id (a new one per request,
not one per step), and the injector remembers which request carried which
(`by_request`): that is what lets the footprint of a step be split by the
API call that caused it (a step's footprint is the union of its traces, as
before). An id the app itself sent (a browser OTel SDK) is kept and
remembered the same way.

What it guarantees, and what it cannot:
- Only same-domain (allowed_domains) document / xhr / fetch requests are
  touched. Everything else passes through unchanged.
- A DOCUMENT is fetched with max_redirects=0 and handed back to the
  browser, so a redirect (an SSO/OAuth hop) is followed by the browser
  as a fresh request that carries nothing of ours. Verified live: the
  third party receives no header.
- An XHR/fetch is continued with the headers added. The browser carries
  those headers across a redirect and Playwright never calls the handler
  for that hop (verified live), so it CAN'T be stopped; it is detected
  afterwards (on_request) and reported. The values are therefore opaque
  random identifiers, never anything worth protecting.
- If the app sends its own sampled traceparent it is kept and its trace id
  recorded; an unsampled (flag 00) or malformed one is replaced.

No logging, no exception ever escapes a route handler.
"""
from __future__ import annotations

import hashlib
import re
import secrets
import time
from urllib.parse import urlsplit

from . import redaction
from .risk import domain_allowed
from .telemetry_paths import as_pattern_list, is_telemetry_export

INJECTED_RESOURCE_TYPES = ("document", "xhr", "fetch")
MAX_TRACE_IDS = 50
HOP_DRAIN_MS = 2000     # how long a tagged request still waiting for its first answer is watched for a redirect

_TRACEPARENT = re.compile(r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})(?:-.*)?$")


def new_trace_id() -> str:
    while True:
        value = secrets.token_hex(16)
        if int(value, 16):          # all-zero is invalid in W3C trace context
            return value


def new_span_id() -> str:
    while True:
        value = secrets.token_hex(8)
        if int(value, 16):
            return value


def new_run_id() -> str:
    """Opaque on purpose: it travels in a header, so it must not be a
    project name or anything else derived from the operator's setup."""
    return secrets.token_hex(8)


def step_key(from_fp: str, signature: str, masker=None) -> str:
    """A short, opaque, stable key for one step (state + action), so a
    backend trace can be tied back to a step without naming it."""
    return hashlib.sha256(f"{from_fp}|{redaction.hashed(signature, masker)}".encode("utf-8")).hexdigest()[:12]


def format_traceparent(trace_id: str, span_id: str, sampled: bool = True) -> str:
    return f"00-{trace_id}-{span_id}-{'01' if sampled else '00'}"


def parse_traceparent(value) -> dict | None:
    """{"trace_id", "span_id", "sampled"} for a valid W3C traceparent,
    None for anything else (including the forbidden version ff and an
    all-zero trace or span id)."""
    if not isinstance(value, str):
        return None
    m = _TRACEPARENT.match(value.strip().lower())
    if not m:
        return None
    version, trace_id, span_id, flags = m.groups()
    if version == "ff" or not int(trace_id, 16) or not int(span_id, 16):
        return None
    if version == "00" and len(value.strip()) != 55:     # W3C: version 00 allows no extra fields
        return None
    return {"trace_id": trace_id, "span_id": span_id, "sampled": bool(int(flags, 16) & 1)}


class HopWatcher:
    """Every hop of every redirect chain, read from a CDP Network session.

    Playwright's own `request` events are not enough: with a route installed
    it sometimes does not report a redirect hop at all (measured: 3 to 10 of
    120 in a minimal script, Playwright 1.62 and 1.65, Chromium), although the
    browser sent the headers to the redirect target. The browser's own
    Network events do not depend on that. They are read per hop, not per final
    URL: a chain that goes to a third party and comes back to the app ends on
    an allowed host, but the header has already been there.

    Fed by `Network.*` events (`on_event`), so it can be tested without a
    browser. A chain is identified by CDP's requestId, which stays the same
    over a redirect chain; the chain key also carries which CDP session (page)
    it came from, as ids are only unique within one session."""

    def __init__(self, allowed_domains: list[str]):
        self.allowed_domains = list(allowed_domains or [])
        self.chains: dict[str, dict] = {}

    def on_sent(self, event: dict, source: int = 0) -> None:
        try:
            rid, url = (source, event["requestId"]), event["request"]["url"]
            chain = self.chains.get(rid)
            if chain is None:
                self.chains[rid] = {"urls": [url], "waiting": True, "done": False}
            else:
                chain["urls"].append(url)
                chain["waiting"] = True            # a new hop, its answer is still to come
        except Exception:
            pass

    def on_response(self, event: dict, source: int = 0) -> None:
        try:
            chain = self.chains.get((source, event["requestId"]))
            if chain is not None:
                status = int((event.get("response") or {}).get("status") or 0)
                if not 300 <= status < 400:        # a redirect answer is not the end: its next hop follows
                    chain["waiting"] = False
        except Exception:
            pass

    def on_end(self, event: dict, source: int = 0) -> None:
        try:
            chain = self.chains.get((source, event["requestId"]))
            if chain is not None:
                chain["done"] = True
        except Exception:
            pass

    def pending(self, tagged_urls: set[str]) -> int:
        """Chains of tagged requests that may still redirect: no final answer yet."""
        return sum(1 for c in self.chains.values()
                   if c["urls"][0] in tagged_urls and c["waiting"] and not c["done"])

    def leak_hosts(self, tagged_urls: set[str]) -> list[str]:
        """Hosts outside allowed_domains that a tagged request was sent on to, hop by hop."""
        hosts: list[str] = []
        for chain in self.chains.values():
            if chain["urls"][0] not in tagged_urls:
                continue
            for url in chain["urls"][1:]:
                host = urlsplit(url).netloc
                if host and not domain_allowed(host, self.allowed_domains) and host not in hosts:
                    hosts.append(host)
        return hosts


class TraceInjector:
    """One per recorded step. `handle` is the context-level route handler;
    `on_request` watches for redirects of requests we tagged."""

    def __init__(self, allowed_domains: list[str], run_id: str, step: str,
                 fetch_timeout_ms: int | None = None, telemetry_paths: list[str] | None = None):
        self.allowed_domains = list(allowed_domains or [])
        self.telemetry_paths = as_pattern_list(telemetry_paths)
        self.own_ids: list[str] = []         # the ids FlowScout generated, in order (one per request it tagged)
        self._own_sent: list[str] = []       # those a request really carried to the server
        self.by_request: dict = {}           # request object -> the trace id that request carries
        # route.fetch defaults to 30 s; the browser's own navigation would be
        # held to the action timeout, so the crawler passes that here.
        self.fetch_timeout_ms = fetch_timeout_ms
        self.run_id = run_id
        self.step = step
        self.trace_ids: list[str] = []
        self.sources: set[str] = set()
        self.redirect_leak_hosts: list[str] = []
        self.errors: list[str] = []
        self._injected: set = set()

    # -- the route handler ------------------------------------------------
    def handle(self, route) -> None:
        sent = [False]       # set once FlowScout itself has sent a document request
        try:
            request = route.request
            if not self._eligible(request):
                route.continue_()
                return
            headers = self._tagged_headers(dict(request.headers), request)
            if request.resource_type == "document":
                self._handle_document(route, request, headers, sent)
            else:
                self._injected.add(request)
                route.continue_(headers=headers)
                self._note_sent(headers)
        except Exception:
            # Never fall back to a plain continue once the document request
            # has already been sent by us: that would send a POST twice.
            if not sent[0]:
                self._fallback(route)
            else:
                self._resolve_after_send(route, getattr(route, "request", None))

    def _eligible(self, request) -> bool:
        return (request.resource_type in INJECTED_RESOURCE_TYPES
                and domain_allowed(urlsplit(request.url).netloc, self.allowed_domains)
                # an app exporting its own telemetry is not traffic to decorate
                and not is_telemetry_export(request.method, request.url, self.telemetry_paths))

    def _tagged_headers(self, headers: dict, request=None) -> dict:
        existing = parse_traceparent(headers.get("traceparent"))
        own = False
        if existing and existing["sampled"]:
            trace_id, source = existing["trace_id"], "app-sampled"     # keep the app's own
        else:
            trace_id, own = new_trace_id(), True                       # one trace per REQUEST, so a call can be told apart
            self.own_ids.append(trace_id)
            headers["traceparent"] = format_traceparent(trace_id, new_span_id(), sampled=True)
            headers.pop("tracestate", None)       # it belongs to the traceparent it came with, which is gone
            source = "app-unsampled-replaced" if existing else "injected"
        self.sources.add(source)
        if request is not None:
            self.by_request[request] = trace_id
        # The cap never pushes out the FIRST id FlowScout generated: the app's ids can fill the list first, and
        # ours is the one a reader looks for. Past the cap the later ids are not read from the backend.
        first_own = own and not any(i in self.own_ids[:-1] for i in self.trace_ids)
        if trace_id not in self.trace_ids and (len(self.trace_ids) < MAX_TRACE_IDS or first_own):
            self.trace_ids.append(trace_id)
        ours = f"flowscout.run_id={self.run_id},flowscout.step={self.step}"
        existing_baggage = (headers.get("baggage") or "").strip()
        headers["baggage"] = f"{existing_baggage},{ours}" if existing_baggage else ours
        return headers

    def _handle_document(self, route, request, headers: dict, sent: list) -> None:
        # Fetched here, with redirects NOT followed, and handed back: the
        # browser then follows a redirect itself as a new request, which
        # carries none of our headers (see the module docstring).
        options = {"headers": headers, "max_redirects": 0}
        if self.fetch_timeout_ms:
            options["timeout"] = self.fetch_timeout_ms
        try:
            response = route.fetch(**options)
            sent[0] = True
        except Exception as exc:
            sent[0] = (request.method or "GET").upper() not in ("GET", "HEAD")   # a non-GET may have reached the server
            self.sources.add("document-fetch-failed")
            self.errors.append(f"{request.method} {urlsplit(request.url).netloc}: {type(exc).__name__}")
            # A GET/HEAD can safely be retried by the browser; anything else
            # (a form POST) might already have reached the server, so it is
            # failed rather than sent a second time.
            if (request.method or "GET").upper() in ("GET", "HEAD"):
                route.continue_(headers=headers)
                self._note_sent(headers)
            else:
                self._resolve_after_send(route, request)
            return
        self._note_sent(headers)
        try:
            route.fulfill(response=response)
        except Exception as exc:
            # The page may be closing, or the response too large to hand back.
            # A route nobody resolves holds the page's request until the action
            # timeout, which a run with a backend down would hit again and again
            # and then read as an effect of the fault: always end it explicitly.
            self.sources.add("document-fulfill-failed")
            self.errors.append(f"{request.method} {urlsplit(request.url).netloc}: fulfill {type(exc).__name__}")
            self._resolve_after_send(route, request, headers)

    @staticmethod
    def _resolve_after_send(route, request=None, headers=None) -> None:
        """End a route whose document request FlowScout has already sent: a
        GET/HEAD is handed back to the browser (a repeat is harmless), anything
        else is failed, never sent a second time. Never raises."""
        method = ((getattr(request, "method", None) or "GET") if request is not None else "POST").upper()
        try:
            if method in ("GET", "HEAD"):
                route.continue_(headers=headers) if headers is not None else route.continue_()
            else:
                route.abort()
        except Exception:
            pass                                    # already handled, or the page is gone

    def _note_sent(self, headers: dict) -> None:
        """A request carrying an id FlowScout generated really went to the server."""
        parsed = parse_traceparent(headers.get("traceparent"))
        if parsed and parsed["trace_id"] in self.own_ids and parsed["trace_id"] not in self._own_sent:
            self._own_sent.append(parsed["trace_id"])

    @staticmethod
    def _fallback(route) -> None:
        try:
            route.continue_()
        except Exception:
            pass

    # -- redirect-leak detection -----------------------------------------
    def on_request(self, request) -> None:
        """A request that is the redirect-follow-up of an XHR/fetch we
        tagged, now headed somewhere outside allowed_domains, has carried
        our headers there. Can't be undone; recorded so it can be told."""
        try:
            origin = getattr(request, "redirected_from", None)
            hops = 0
            while origin is not None and hops < 10:
                if origin in self._injected:
                    host = urlsplit(request.url).netloc
                    if not domain_allowed(host, self.allowed_domains) and host not in self.redirect_leak_hosts:
                        self.redirect_leak_hosts.append(host)
                    return
                origin = getattr(origin, "redirected_from", None)
                hops += 1
        except Exception:
            pass

    def tagged_urls(self) -> set[str]:
        out = set()
        for request in list(self._injected):
            try:
                out.add(request.url)
            except Exception:
                pass
        return out

    def finish_hops(self, watcher: "HopWatcher", page, flush=None, max_ms: int = HOP_DRAIN_MS, poll_ms: int = 25) -> None:
        """Read the redirect hops of what we tagged into `redirect_leak_hosts`. Waits (at most
        max_ms) only while a tagged request has not had its first final answer yet: a redirect
        can still come. `flush` is a round trip on the CDP session: its answer arrives after
        every Network event the browser had already sent."""
        deadline = time.monotonic() + max_ms / 1000
        tagged = self.tagged_urls()
        while time.monotonic() < deadline and watcher.pending(tagged):
            try:
                page.wait_for_timeout(poll_ms)
            except Exception:
                break
            tagged = self.tagged_urls()
        if flush is not None:
            try:
                flush()
            except Exception:
                pass
        for host in watcher.leak_hosts(self.tagged_urls()):
            if host not in self.redirect_leak_hosts:
                self.redirect_leak_hosts.append(host)

    # -- result ----------------------------------------------------------
    @property
    def own_trace_id(self) -> str:
        """The FIRST trace id FlowScout generated that a request actually carried ("" when every tagged request
        already had the app's own sampled context): lets a report tell our trace from the app's. A step with
        several tagged requests has several ids of its own; the others are in `trace_ids` and, per call, in
        `api_calls[].trace_ids`."""
        return next((i for i in self._own_sent if i in self.trace_ids), "")

    def note(self) -> str:
        """How the trace context was supplied for this step, comma-joined:
        injected / app-sampled (kept) / app-unsampled-replaced."""
        return ", ".join(sorted(self.sources))
