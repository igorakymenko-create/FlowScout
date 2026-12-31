"""What a form submission actually did: the evidence collected around the click, and the verdict on it.

A click that did not throw says nothing about whether the form was sent. The browser can refuse it (a format
check), the server can answer with an error, the network guard can abort the request, or nothing can happen at
all; each of these was once recorded as `ok`. The verdict is one of:

  blocked    the network guard aborted the step's own request: nothing was changed, and not by the application
  rejected   the server answered the step's non-GET requests with 4xx/5xx only; or nothing was sent and the
             browser (`invalid` events) or the page (a validation signal that was not there before) refused it
  no-effect  nothing observable within the window: no request, navigation, change of the page's text or field
             values, dialog, new tab or download
  ""         anything else (the step keeps its usual outcome); the detail then says if a request is unanswered

Field values and page text are compared in memory and never kept: the evidence holds names, methods, normalized
paths and statuses only. The verdicts apply to form submissions. Any other click (and a choice in a list) is only
listened to, and can be "blocked": the guard stopped its own request to the app's domains. Nothing else is judged for
it, and nothing more is waited for.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .api_calls import normalize_api_path
from .network_guard import SAFE_METHODS, operation_of
from .risk import domain_allowed
from .telemetry_paths import is_telemetry_export

BLOCKED, REJECTED, NO_EFFECT = "blocked", "rejected", "no-effect"
VERDICTS = (BLOCKED, REJECTED, NO_EFFECT)

_SENT_TYPES = ("document", "xhr", "fetch")          # a `ping` (beacon, <a ping>) is not a submission
_BLOCKED_BY_GUARD = "ERR_BLOCKED_BY_CLIENT"         # the guard aborts with "blockedbyclient"

# `invalid` does not bubble: a capture listener on the button's own root (the document, or a shadow root).
_ARM_JS = """(el) => {
    const root = el.getRootNode();
    root.__flowscoutInvalid = [];
    if (!root.__flowscoutArmed) {
        root.__flowscoutArmed = true;
        root.addEventListener('invalid', (e) => {
            const t = e.target;
            const name = t.getAttribute('id') || t.getAttribute('name') || t.tagName.toLowerCase();
            if (!root.__flowscoutInvalid.includes(name)) root.__flowscoutInvalid.push(name);
        }, true);
    }
    return root;
}"""
_INVALID_JS = "(root) => root.__flowscoutInvalid || []"
# What a user could see change: the text and what the fields hold. Compared, never stored.
_SNAPSHOT_JS = """(root) => {
    const values = (scope) => Array.from(scope.querySelectorAll('input,select,textarea'))
        .map(e => (e.type === 'checkbox' || e.type === 'radio') ? String(e.checked) : e.value);
    const doc = root.ownerDocument || root;
    const inShadow = root !== doc;
    return JSON.stringify([doc.body ? doc.body.innerText : '', values(doc),
                           inShadow ? root.textContent : '', inShadow ? values(root) : []]);
}"""


@dataclass
class Effect:
    """The evidence of one submission."""
    requests: int = 0                                       # the step's own requests, of any method
    sent: list = field(default_factory=list)                # own non-GET: {method, path, status, failed}
    blocked: list = field(default_factory=list)             # aborted by the guard: {method, path, own}
    # Own requests that carried data, or tried to (the guard aborted them), background ones left out: their keys.
    data: list = field(default_factory=list)
    invalid: list = field(default_factory=list)             # names of fields the browser refused
    navigated: bool = False
    changed: bool = False                                   # the page's text or field values
    dialog: bool = False
    new_page: bool = False
    download: bool = False
    window_ms: int = 0
    click_only: bool = False                                # not a submission: only "blocked" can be said of it

    def quiet(self) -> bool:
        """Nothing observable so far."""
        return not (self.requests or self.blocked or self.invalid or self.navigated or self.changed
                    or self.dialog or self.new_page or self.download)


class SubmitWatch:
    """Listens to one page around one click. `start` before the click, `pending` in the wait after it,
    `finish` once the wait is over, `stop` always."""

    def __init__(self, config: dict, background=None):
        self.background = background                         # (method, url, operation) -> sent without a press too
        self.allowed = list(config.get("allowed_domains") or [])
        self.telemetry = config.get("telemetry_paths")
        self.effect = Effect()
        self._page = None
        self._root = None
        self._before = None
        self._url = ""
        self._open: dict = {}                               # request -> its entry in effect.sent
        self._events: tuple = ()

    # -- listeners ----------------------------------------------------------
    def _own(self, method: str, url: str) -> bool:
        return domain_allowed(urlsplit(url).netloc, self.allowed) and not is_telemetry_export(method, url, self.telemetry)

    def on_request(self, request) -> None:
        try:
            method, url = request.method, request.url
            if not self._own(method, url):
                return
            self.effect.requests += 1
            if request.resource_type == "document":
                self.effect.navigated = True
            if method not in SAFE_METHODS and request.resource_type in _SENT_TYPES:
                if not (self.background and self.background(method, url, operation_of(request))):
                    self.effect.data.append((method, urlsplit(url).netloc.lower(), normalize_api_path(url),
                                             operation_of(request)))
                entry = {"method": method, "path": normalize_api_path(url), "status": None, "failed": False}
                self.effect.sent.append(entry)
                self._open[request] = entry
        except Exception:
            pass                                            # a side channel never changes what the step does

    def on_response(self, response) -> None:
        try:
            entry = self._open.pop(response.request, None)
            if entry is not None:
                entry["status"] = response.status
        except Exception:
            pass

    def on_failed(self, request) -> None:
        try:
            method, url = request.method, request.url
            entry = self._open.pop(request, None)
            if _BLOCKED_BY_GUARD in str(request.failure or ""):
                if method not in SAFE_METHODS and request.resource_type in _SENT_TYPES \
                        and not is_telemetry_export(method, url, self.telemetry) \
                        and not (self.background and self.background(method, url, operation_of(request))):
                    path = normalize_api_path(url)
                    self.effect.blocked.append({"method": method, "path": path, "own": self._own(method, url),
                                                "key": (method, urlsplit(url).netloc.lower(), path,
                                                        operation_of(request))})
                if entry is not None:
                    self.effect.sent.remove(entry)          # it was not sent
            elif entry is not None:
                entry["failed"] = True
        except Exception:
            pass

    def _on_download(self, _download) -> None:
        self.effect.download = True

    # -- around the click ----------------------------------------------------
    def listen(self, page) -> None:
        """A click that is not a submission: its requests are listened to, the page is not read."""
        self.effect.click_only = True
        self._page = page
        self._listen(page)

    def start(self, page, locator) -> None:
        self._page, self._url = page, page.url
        try:
            self._root = locator.element_handle(timeout=2000).evaluate_handle(_ARM_JS)
            self._before = self._root.evaluate(_SNAPSHOT_JS)
        except Exception:
            self._root = None                               # no snapshot: a change is assumed (finish)
        self._listen(page)

    def _listen(self, page) -> None:
        self._events = (("request", self.on_request), ("response", self.on_response),
                        ("requestfailed", self.on_failed), ("download", self._on_download))
        for event, handler in self._events:
            page.on(event, handler)

    def pending(self) -> int:
        """Submissions not answered yet: part of the step's one wait."""
        return sum(1 for e in self._open.values() if not e["failed"])

    def _look(self) -> None:
        """Read what the page shows now into the evidence."""
        e = self.effect
        if self._page.url != self._url:
            e.navigated = True
        try:
            e.invalid = list(self._root.evaluate(_INVALID_JS))
            e.changed = self._root.evaluate(_SNAPSHOT_JS) != self._before
        except Exception:                                   # the document was replaced, or there never was one
            e.changed = True

    def finish(self, window_ms: int, dialog: bool, new_page: bool) -> Effect:
        """Read the evidence. A page that has shown nothing yet gets the whole `window_ms` before it is called
        quiet: what starts late inside the window counts."""
        e = self.effect
        e.dialog, e.new_page, e.window_ms = dialog, new_page, window_ms
        deadline = time.monotonic() + window_ms / 1000
        self._look()
        while e.quiet() and time.monotonic() < deadline:
            self._page.wait_for_timeout(50)
            self._look()
        return e

    def stop(self) -> None:
        for event, handler in self._events:
            try:
                self._page.remove_listener(event, handler)
            except Exception:
                pass
        self._events = ()


def _calls(entries: list) -> str:
    return ", ".join(sorted({f"{e['method']} {e['path']}" for e in entries}))


def redact(signals: list, values: list) -> list:
    """Validation messages can quote what a field holds ("'abc' is missing an '@'"): a value the page had filled
    in by itself is never written down."""
    out = []
    for signal in signals:
        for value in sorted((v for v in values if len(v.strip()) >= 2), key=len, reverse=True):
            signal = signal.replace(value, "…")
        out.append(signal)
    return out


def classify(effect: Effect, new_signals: list, state_changed: bool) -> tuple[str, str]:
    """(verdict, detail) from the evidence, the validation signals the step brought up (already redacted) and
    whether the state's fingerprint moved."""
    answered = [s for s in effect.sent if s["status"] is not None]
    accepted = [s for s in answered if s["status"] < 400]
    own_blocked = [b for b in effect.blocked if b["own"]]
    if effect.click_only:
        if own_blocked and not accepted:
            return BLOCKED, f"stopped by the network guard: {_calls(own_blocked)} was not sent"
        return "", ""
    # a form that posts to another host: the block is the step's only when nothing else came of the click
    elsewhere = effect.blocked and not (effect.requests or effect.changed or effect.dialog or effect.new_page
                                        or effect.download or state_changed)
    if not accepted and (own_blocked or elsewhere):
        return BLOCKED, f"stopped by the network guard: {_calls(own_blocked or effect.blocked)} was not sent"
    if answered and not accepted:
        said = ", ".join(sorted({f"{s['method']} {s['path']} answered {s['status']}" for s in answered}))
        return REJECTED, f"rejected by the server: {said}"
    if not effect.sent and not effect.navigated:
        if effect.invalid:
            return REJECTED, f"rejected by the browser: {', '.join(effect.invalid)}; no request was sent"
        if new_signals:
            return REJECTED, f"rejected by the page's validation: {'; '.join(new_signals)}; no request was sent"
    if effect.quiet() and not state_changed:
        return NO_EFFECT, f"nothing observable within {effect.window_ms} ms of the click"
    unanswered = [s for s in effect.sent if s["status"] is None and not s["failed"]]
    if unanswered:
        return "", f"no answer yet: {_calls(unanswered)}"
    failed = [s for s in effect.sent if s["failed"]]
    if failed and not accepted:
        return "", f"the request failed without an answer: {_calls(failed)}"
    return "", ""
