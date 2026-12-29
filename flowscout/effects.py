"""What a step left behind besides requests: keys it changed in cookies and the browser's storage, a file it
downloaded, and, for a choice, whether the value was already picked. Key names and file name patterns only: values are
compared in memory and never leave it, a downloaded file is not kept. Read by no identity."""
from __future__ import annotations

import hashlib
import json
import mimetypes
import re
import time

from playwright.sync_api import Error as PlaywrightError

from .actions import load_and_wait
from .models import RunResult
from .network_guard import new_context as guarded_context, run_guard_for

_STORAGE_JS = """() => {
    const read = s => { try { return Object.fromEntries(Object.keys(s).map(k => [k, s.getItem(k)])); }
                        catch (e) { return {}; } };
    return {origin: location.origin, local: read(window.localStorage), session: read(window.sessionStorage)};
}"""

# The walked tab's sessionStorage, put into the copy before its first load.
_COPY_JS = """(() => { const s = %s;
    if (location.origin === s.origin && window.name !== 'flowscout-copy') {
        for (const [k, v] of Object.entries(s.items)) sessionStorage.setItem(k, v);
        window.name = 'flowscout-copy';
    } })()"""

# Returns the element's choice group as the page shows it now: what is picked and what there is to pick.
_CHOICE_JS = """el => {
    const words = x => (x.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 80);
    const input = el.matches('input[type=radio], input[type=checkbox]') ? el
        : el.control || el.querySelector('input[type=radio], input[type=checkbox]');
    if (input) {
        const group = input.name ? [...(input.form || document).querySelectorAll('input[name=' + JSON.stringify(input.name) + ']')] : [input];
        const chosen = group.filter(i => i.checked && i.labels && i.labels.length).map(i => words(i.labels[0]));
        return {input: true, checked: input.checked, default: chosen[0] || null,
                among: group.map(i => i.labels && i.labels.length ? words(i.labels[0]) : '').filter(x => x)};
    }
    const group = el.parentElement ? [...el.parentElement.children].filter(x => x.tagName === el.tagName) : [el];
    const mark = x => [x.getAttribute('class'), x.getAttribute('aria-checked'), x.getAttribute('aria-pressed'),
                       x.getAttribute('aria-selected'), x.getAttribute('data-state')].join('|');
    return {input: false, connected: el.isConnected, marks: group.map(mark), mine: group.indexOf(el),
            among: group.map(words).filter(x => x)};
}"""
AMONG = 30


def snapshot(page) -> dict:
    """{key: hash of its value}, keys "cookie:…", "local:…", "session:…"; "origin" beside them."""
    found, origin = {}, ""
    try:
        for c in page.context.cookies():
            found[f"cookie:{c['name']}"] = _hash(f"{c.get('value')}")
        store = page.evaluate(_STORAGE_JS)
        origin = store["origin"]
        for kind in ("local", "session"):
            found.update({f"{kind}:{k}": _hash(str(v)) for k, v in store[kind].items()})
    except PlaywrightError:
        pass
    return {"origin": origin, "keys": found}


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


def changed(before: dict, after: dict) -> list[str]:
    """The keys added, removed or rewritten. Across two origins only cookies can be compared."""
    a, b = before["keys"], after["keys"]
    keys = set(a) | set(b)
    if before["origin"] != after["origin"]:
        keys = {k for k in keys if k.startswith("cookie:")}
    return sorted(k for k in keys if a.get(k) != b.get(k))


def key_name(key: str) -> str:
    """The key as written: a long id inside a name is not part of what was changed."""
    return re.sub(r"[0-9a-fA-F]{8}-[0-9a-fA-F-]{27}|[0-9a-fA-F]{12,}|\d{4,}", "{id}", key)[:120]


def file_of(name: str) -> dict:
    """The name pattern and type of a downloaded file."""
    pattern = re.sub(r"[0-9a-fA-F]{8}-[0-9a-fA-F-]{27}|[0-9a-fA-F]{12,}", "{id}", name or "")
    return {"name": re.sub(r"\d+", "{n}", pattern)[:120], "type": mimetypes.guess_type(name or "")[0] or ""}


class StepEffects:
    """Watches ONE step: `before` right before the press, `after` once the step has waited, `stop` in any case."""

    def __init__(self, choice: bool = False):
        self.choice = choice
        self.storage: list | None = None
        self.download: dict | None = None
        self.selection: dict | None = None
        self._downloads: list = []
        self._page = self._before = self._group = self._element = None
        self._picked = None

    def _on_download(self, download) -> None:
        self._downloads.append(download)

    def before(self, page, locator, el_meta: dict) -> None:
        self._page = page
        page.on("download", self._on_download)
        self._before = snapshot(page)
        if not self.choice:
            return
        try:
            if el_meta.get("tag") == "select":
                self._picked = locator.evaluate(
                    "(e, v) => ({preselected: e.value === v, among: [...e.options].map(o => o.textContent.trim()),"
                    " default: e.selectedOptions.length ? e.selectedOptions[0].textContent.trim() : null})",
                    el_meta.get("selectValue"), timeout=2000)
            else:
                self._element = locator.element_handle(timeout=2000)
                self._group = self._element.evaluate(_CHOICE_JS)
        except PlaywrightError:
            self._group = self._picked = None

    def after(self) -> None:
        self.storage = changed(self._before, snapshot(self._page))
        for download in self._downloads:
            try:
                self.download = self.download or file_of(download.suggested_filename)
                download.cancel()                       # the file is not kept
            except PlaywrightError:
                pass
        if self._picked is not None:
            self.selection = {**self._picked, "among": self._picked["among"][:AMONG]}
        elif self._group is not None:
            self.selection = self._read_choice()

    def _read_choice(self) -> dict:
        first = self._group
        among = first["among"][:AMONG]
        if first["input"]:
            return {"preselected": bool(first["checked"]), "among": among, "default": first["default"]}
        try:
            now = self._element.evaluate(_CHOICE_JS)
        except PlaywrightError:
            now = None
        if not now or not now.get("connected"):
            return {"preselected": None, "among": among}
        if now["marks"] != first["marks"]:
            return {"preselected": False, "among": among}
        mine, marks = now["mine"], now["marks"]
        # nothing changed: it was the picked one only if the group marks it apart from the others
        apart = len(marks) > 1 and 0 <= mine < len(marks) and marks.count(marks[mine]) == 1
        return {"preselected": True if apart else None, "among": among}

    def stop(self) -> None:
        if self._page is not None:
            try:
                self._page.remove_listener("download", self._on_download)
            except Exception:
                pass


def evidence(browser, context, page, config: dict, run, keys: list) -> tuple[list, bool]:
    """(the names of `keys` that are evidence of the step, whether a page was loaded to tell). A key that changes on a
    plain load is no evidence anywhere: when every one was already seen so in this run, nothing is loaded."""
    names = {key_name(k) for k in keys}
    looked = False
    if names - run.noise_keys:
        noise, looked = noisy_keys(browser, context, page, config, run)
        run.noise_keys |= {key_name(k) for k in noise}
    return sorted(names - run.noise_keys), looked


def noisy_keys(browser, context, page, config: dict, run) -> tuple[set, bool]:
    """(keys a plain load of the page's address changes, whether it was loaded now). The loads happen in a SECOND
    context holding a copy of the session, never in the walked one, send GET requests only, and count in nothing of the
    run's. One look per address in a run (`run.noisy_keys`)."""
    url = page.url
    if url in run.noisy_keys:
        return run.noisy_keys[url], False
    began = time.monotonic()
    apart, found, loads = None, set(), 0
    try:
        state = context.storage_state()                         # cookies and localStorage, copied
        session = page.evaluate(_STORAGE_JS)
        scratch = RunResult(project=run.project, start_url=run.start_url, config=run.config)
        scratch.unwaited = list(run.unwaited)                   # the same wait rule; nothing learnt here goes back
        apart = guarded_context(browser, config, run_guard_for(scratch, config), state)
        tab = apart.new_page()
        tab.add_init_script(_COPY_JS % json.dumps({"origin": session["origin"], "items": session["session"]}))
        tab.route("**/*", _reading_only)
        load_and_wait(tab, url, config, run=scratch)
        loads += 1
        first = snapshot(tab)
        tab.goto("about:blank")                 # or an address with a fragment is not loaded again
        load_and_wait(tab, url, config, run=scratch)
        loads += 1
        found = set(changed(first, snapshot(tab)))
    except PlaywrightError:
        pass                                    # nothing is dropped then: the step's own keys stay as read
    finally:
        if apart is not None:
            apart.close()
    run.noisy_keys[url] = found
    for key, more in (("addresses", 1), ("loads", loads), ("ms", int((time.monotonic() - began) * 1000))):
        run.plain_loads[key] = run.plain_loads.get(key, 0) + more
    return found, True


def _reading_only(route) -> None:
    if route.request.method in ("GET", "HEAD", "OPTIONS"):
        route.fallback()                        # on to the context's guard
    else:
        route.abort()
