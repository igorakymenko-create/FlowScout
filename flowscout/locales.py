"""Locale variants of a site (Dec 2026): one locale is crawled in full, the others get a short check only.

    "locales": {
      "patterns": {"en": "/en", "ua": "/ua", "ru": "/ru"},          # URL path prefixes, explicit, never guessed
      "primary": "en",                                              # optional: pin it (else the start page decides)
      "switcher_labels": {"ua": "UA", "ru": {"label": "RU", "role": "button"},
                          "en": {"label": "EN", "selector": "header .lang"}}
    }

- A URL belongs to a locale by its path prefix and by nothing else. A URL that matches no prefix is neutral and is
  crawled as usual.
- The primary locale is the one the start page opens in on the first visit (it may depend on the visitor's country),
  or the pinned one. It is written in the run header, and into the baseline: a run whose primary locale differs from the
  baseline's is not compared.
- The crawl stays inside the primary locale. A link whose URL is in another locale, and a control named in
  `switcher_labels` for another locale, are counted and not followed ("leads to locale X").
- `switcher_labels` match an element by its ROLE (button or link, both unless `role` says one) and its accessible text,
  exactly: never by text alone. `selector` (CSS) narrows an ambiguous label: the element must be inside what it matches.
- hreflang links of the primary pages are read as a hint only: a mismatch with the patterns is reported, nothing is
  decided by them.
- The short check (`run_check`): the counterpart of each primary page that opens without signing in must open in every
  other locale with a 2xx and stay in that locale; on the start page and one more page the switcher of each locale must
  lead to that locale. Failures are listed per page and locale in their own report section, with their own exit code."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit, urlunsplit

from . import progress

ROLES = ("button", "link")
CHECK_TIMEOUT_MS = 20000
URL_CHANGE_WINDOW_MS = 700      # = actions.DEFAULT_STABLE_QUIET_MS: how long a press may take to show in the URL before it counts as 'did nothing'


class LocaleConfigError(ValueError):
    pass


@dataclass
class Switcher:
    locale: str
    label: str = ""
    roles: tuple = ROLES
    selector: str = ""


def _prefix(name: str, value) -> str:
    if not isinstance(value, str) or not value.startswith("/") or value.strip() == "/" or value.endswith("/") or "?" in value:
        raise LocaleConfigError(f'locales.patterns["{name}"] must be a URL path prefix like "/{name}" '
                                f"(starts with /, no trailing /), got {value!r}")
    return value


def _switcher(name: str, value) -> Switcher:
    spec = {"label": value} if isinstance(value, str) else value
    if not isinstance(spec, dict) or set(spec) - {"label", "role", "selector"}:
        raise LocaleConfigError(f'locales.switcher_labels["{name}"] must be a label or {{"label", "role", "selector"}}, got {value!r}')
    label, selector = spec.get("label", ""), spec.get("selector", "")
    if not isinstance(label, str) or not isinstance(selector, str) or not (label.strip() or selector.strip()):
        raise LocaleConfigError(f'locales.switcher_labels["{name}"] needs a label (or a selector)')
    role = spec.get("role")
    roles = ROLES if role is None else tuple(role) if isinstance(role, list) else (role,)
    if not roles or any(r not in ROLES for r in roles):
        raise LocaleConfigError(f'locales.switcher_labels["{name}"].role must be "button" and/or "link", got {role!r}')
    return Switcher(name, label.strip(), roles, selector.strip())


@dataclass
class Locales:
    patterns: dict
    pinned: str = ""
    switchers: dict = field(default_factory=dict)
    # Set by the crawler once the start page has been read.
    primary: str = ""
    detected: str = ""
    start_final_url: str = ""
    browser_language: str = ""
    entry_start_url: str = ""          # the configured start_url, when a pin made the crawl start elsewhere
    probe_error: str = ""
    leaked: int = 0                    # clicks that ended in another locale through a control the config does not name
    seen: set = field(default_factory=set)
    not_followed: dict = field(default_factory=dict)       # locale -> controls (per state, once)
    hreflang: list = field(default_factory=list)
    check: dict = field(default_factory=dict)

    @classmethod
    def from_config(cls, config: dict) -> "Locales | None":
        raw = config.get("locales")
        if raw is None:
            return None
        if not isinstance(raw, dict) or set(raw) - {"patterns", "primary", "switcher_labels"}:
            raise LocaleConfigError('"locales" must be {"patterns": {...}, "primary": "...", "switcher_labels": {...}}')
        patterns = raw.get("patterns")
        if not isinstance(patterns, dict) or len(patterns) < 2:
            raise LocaleConfigError('locales.patterns must name at least two locales: {"en": "/en", "ua": "/ua"}')
        patterns = {str(k): _prefix(str(k), v) for k, v in patterns.items()}
        if len(set(patterns.values())) != len(patterns):
            raise LocaleConfigError("locales.patterns: two locales share one prefix")
        pinned = raw.get("primary") or ""
        if pinned and pinned not in patterns:
            raise LocaleConfigError(f'locales.primary "{pinned}" is not one of the patterns {sorted(patterns)}')
        labels = raw.get("switcher_labels") or {}
        if not isinstance(labels, dict) or set(labels) - set(patterns):
            raise LocaleConfigError(f"locales.switcher_labels names a locale that has no pattern: {sorted(set(labels) - set(patterns))}")
        return cls(patterns, pinned, {k: _switcher(k, v) for k, v in labels.items()})

    # -- URLs ---------------------------------------------------------------------------------------------------
    def locale_of(self, url: str) -> str:
        """The locale a URL belongs to by its path prefix, "" for a neutral URL."""
        path = urlsplit(url).path or "/"
        for name, prefix in sorted(self.patterns.items(), key=lambda kv: -len(kv[1])):
            if path == prefix or path.startswith(prefix + "/"):
                return name
        return ""

    def counterpart(self, url: str, locale: str) -> str:
        """The same page in `locale`: the prefix swapped, query and fragment dropped (no values travel into the report)."""
        parts = urlsplit(url)
        here = self.locale_of(url)
        rest = parts.path[len(self.patterns[here]):] if here else parts.path
        return urlunsplit((parts.scheme, parts.netloc, self.patterns[locale] + rest, "", ""))

    def entry_url(self, url: str, locale: str) -> str:
        parts = urlsplit(url)
        return urlunsplit((parts.scheme, parts.netloc, self.patterns[locale], "", ""))

    # -- controls -----------------------------------------------------------------------------------------------
    def js_arg(self) -> dict:
        names = list(self.switchers)
        return {"names": names, "selectors": [self.switchers[n].selector for n in names]}

    def target_of(self, el: dict) -> str:
        """The other locale this control leads to, "" when it does not: a link whose URL is in another locale, or a
        control that is a switcher of another locale by role + text (+ selector). Needs `primary` to be known."""
        if not self.primary:
            return ""
        href = el.get("href") or ""
        if href:
            there = self.locale_of(href)
            if there and there != self.primary:
                return there
        names = list(self.switchers)
        inside = set(el.get("switchSel") or ())
        role = _role_of(el)
        texts = {t.strip() for t in (el.get("text"), el.get("ariaLabel")) if t}
        for i, name in enumerate(names):
            sw = self.switchers[name]
            if name == self.primary or role not in sw.roles:
                continue
            if sw.label and sw.label not in texts:
                continue
            if sw.selector and i not in inside:
                continue
            return name
        return ""

    def note_not_followed(self, state_fp: str, label: str, target: str) -> None:
        key = (state_fp, label)
        if key in self.seen:
            return
        self.seen.add(key)
        self.not_followed[target] = self.not_followed.get(target, 0) + 1

    # -- what is written to the run -------------------------------------------------------------------------------
    def header(self) -> dict:
        return {"patterns": self.patterns, "primary": self.primary, "pinned": bool(self.pinned), "detected": self.detected,
                "start_final_url": self.start_final_url, "browser_language": self.browser_language,
                **({"entry_start_url": self.entry_start_url} if self.entry_start_url else {}),
                **({"probe_error": self.probe_error} if self.probe_error else {}),
                "controls_not_followed": dict(sorted(self.not_followed.items())),
                **({"left_by_unnamed_controls": self.leaked} if self.leaked else {}),
                **({"hreflang_mismatches": self.hreflang} if self.hreflang else {}),
                **({"check": self.check} if self.check else {})}


def _role_of(el: dict) -> str:
    role = (el.get("role") or "").lower()
    if role in ROLES:
        return role
    tag = (el.get("tag") or "").lower()
    if tag == "a":
        return "link"
    if tag in ("button", "input", "summary"):
        return "button"
    return ""


def out_of_primary(url_pattern: str, run) -> str:
    """The configured non-primary locale a baseline record's end page belongs to, "" when it is in the primary one, in
    none, or when the run has no locale feature. Used to tell what the locale check covers from what is missing."""
    info = getattr(run, "locales", None) or {}
    primary, patterns = info.get("primary"), info.get("patterns") or {}
    if not primary:
        return ""
    probe = Locales(patterns)
    there = probe.locale_of(url_pattern)
    return there if there and there != primary else ""


# --------------------------------------------------------------------------------------------- the probe
def probe(browser, config: dict, run, locales: Locales) -> None:
    """Open the start page the way a first-time visitor does, read where it landed, and fix the primary locale.
    A pin wins; the crawl then starts at the pinned locale's own entry when the start page opened elsewhere."""
    from .network_guard import new_context as guarded_context, run_guard_for
    start = config["start_url"]
    context = guarded_context(browser, config, run_guard_for(run, config), None)
    try:
        page = context.new_page()
        page.goto(start, wait_until="domcontentloaded", timeout=CHECK_TIMEOUT_MS)
        locales.start_final_url = _plain(page.url)
        locales.detected = locales.locale_of(page.url)
        try:
            locales.browser_language = page.evaluate("() => navigator.language") or ""
        except Exception:
            pass
    except Exception as exc:
        locales.probe_error = f"the start page could not be read: {str(exc)[:160]}"
    finally:
        try:
            context.close()
        except Exception:
            pass
    locales.primary = locales.pinned or locales.detected
    if locales.pinned and locales.detected != locales.pinned and not locales.probe_error:
        locales.entry_start_url = start
        entry = locales.entry_url(start, locales.pinned)
        config["start_url"] = entry
        run.start_url = entry


def _plain(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


# ------------------------------------------------------------------------------------------ the short check
def pages_to_check(run, locales: Locales) -> list[str]:
    """The pages of the primary locale the crawl saw: one URL per path (no query, no fragment), in a stable order."""
    exclude = [p.strip("*") for p in run.config.get("exclude_patterns") or [] if p.strip("*")]
    seen: dict = {}
    for state in run.states.values():
        if getattr(state, "external_domain", ""):
            continue
        plain = _plain(state.raw_url)
        if locales.locale_of(plain) == locales.primary and not any(x in plain for x in exclude):
            seen.setdefault(plain, None)
    return sorted(seen)


def run_check(browser, config: dict, run, locales: Locales) -> None:
    """The short check, written to `locales.check`. GET navigations in an anonymous context under the run's guard, and
    one click per switcher control; nothing else."""
    from .network_guard import new_context as guarded_context, run_guard_for
    others = [name for name in locales.patterns if name != locales.primary]
    result = {"pages": [], "skipped": [], "switcher": [], "failures": 0}
    locales.check = result
    context = guarded_context(browser, config, run_guard_for(run, config), None)
    try:
        page = context.new_page()
        pages = pages_to_check(run, locales)
        for url in pages:
            progress.look(run)
            first = _visit(page, url)
            if not first["ok"] or locales.locale_of(first["final"]) != locales.primary:
                result["skipped"].append({"url": url, "why": "not reachable without signing in "
                                          f"({first['detail']})"})
                continue
            locales.hreflang.extend(read_hreflang(page, locales, url))
            row = {"url": url, "locales": {}}
            for name in others:
                target = locales.counterpart(url, name)
                seen = _visit(page, target)
                there = locales.locale_of(seen["final"])
                if not seen["ok"]:
                    verdict = "fail"
                    detail = seen["detail"]
                elif there != name:
                    verdict, detail = "fail", f"redirected to {'locale ' + there if there else 'a page outside every locale'}"
                elif _plain(seen["final"]) != target:
                    verdict, detail = "warn", f"landed on {urlsplit(seen['final']).path}"
                else:
                    verdict, detail = "ok", seen["detail"]
                row["locales"][name] = {"url": target, "verdict": verdict, "detail": detail}
                result["failures"] += verdict == "fail"
            result["pages"].append(row)
        start = _plain(run.start_url)
        chosen = [start] + [u for u in pages if u != start][:1]
        for url in chosen:
            for name in others:
                progress.look(run)
                outcome = _switch(page, locales, url, name)
                result["switcher"].append({"page": url, "locale": name, **outcome})
                result["failures"] += outcome["verdict"] == "fail"
                result["second_clicks"] = result.get("second_clicks", 0) + bool(outcome.get("second_click"))
    finally:
        try:
            context.close()
        except Exception:
            pass


def _visit(page, url: str) -> dict:
    try:
        response = page.goto(url, wait_until="domcontentloaded", timeout=CHECK_TIMEOUT_MS)
    except Exception as exc:
        return {"ok": False, "final": page.url if page.url != "about:blank" else url, "detail": f"did not open: {str(exc).splitlines()[0][:100]}"}
    status = response.status if response is not None else 0
    return {"ok": 200 <= status < 300, "final": page.url, "detail": f"status {status}"}


def _switch(page, locales: Locales, url: str, name: str) -> dict:
    sw = locales.switchers.get(name)
    if sw is None:
        return {"verdict": "skip", "detail": f"no switcher_labels entry for {name}"}
    seen = _visit(page, url)
    if not seen["ok"]:
        return {"verdict": "skip", "detail": f"the page itself did not open ({seen['detail']})"}
    found = []
    for role in sw.roles:
        loc = page.get_by_role(role, name=sw.label, exact=True) if sw.label else page.get_by_role(role)
        if sw.selector:
            loc = page.locator(sw.selector).get_by_role(role, name=sw.label, exact=True) if sw.label \
                else page.locator(sw.selector).get_by_role(role)
        try:
            count = loc.count()
        except Exception:
            count = 0
        found += [(role, loc, count)] if count else []
    total = sum(c for _r, _l, c in found)
    if total == 0:
        return {"verdict": "fail", "detail": f"no {'/'.join(sw.roles)} named {sw.label!r} on the page"}
    if total > 1:
        return {"verdict": "fail", "detail": f"{total} elements match {sw.label!r}: add a selector for {name}"}
    _role, loc, _count = found[0]
    # A page that has not finished starting ignores an early click (an app that attaches its handlers after the document
    # loads; seen on a real site: 3 of 4 switches "led nowhere" in a run, and worked at once when tried by hand). A press
    # that shows in the URL late is not a lost one: after a press the check waits URL_CHANGE_WINDOW_MS for the URL to
    # change, and only then presses once more and SAYS so (a visitor who clicks early sees the same nothing). It never
    # presses on top of a navigation that has started: it waits for that one.
    before = page.url
    click_ms = []                       # per press: ms since the page started loading, read just before the press
    url_change_ms = None                # ms from the last press until the URL was seen to change
    started: list = []                  # main-frame navigation requests seen while the presses were made

    def on_request(request):
        try:
            if request.is_navigation_request() and request.frame == page.main_frame:
                started.append(request.url)
        except Exception:
            pass

    page.on("request", on_request)
    try:
        for attempt in (1, 2):
            click_ms.append(_ms_since_load(page))
            seen_before = len(started)
            pressed = time.monotonic()
            try:
                loc.first.click(timeout=CHECK_TIMEOUT_MS)
            except Exception:
                pass                    # a press that raised (the page was already going away) is judged by the URL below
            arrived = _url_changed(page, locales, name, before, URL_CHANGE_WINDOW_MS)
            if not arrived and len(started) > seen_before:     # a navigation is on its way: wait for it, never press again on top of it
                arrived = _url_changed(page, locales, name, before, CHECK_TIMEOUT_MS)
            if arrived:
                url_change_ms = int((time.monotonic() - pressed) * 1000)
                break
            try:
                loc = page.get_by_role(_role, name=sw.label, exact=True) if not sw.selector else \
                    page.locator(sw.selector).get_by_role(_role, name=sw.label, exact=True)
            except Exception:
                break
    finally:
        page.remove_listener("request", on_request)
    try:
        page.wait_for_load_state("domcontentloaded", timeout=3000)
    except Exception:
        pass
    there = locales.locale_of(page.url)
    second = attempt == 2
    timing = {"click_ms": click_ms, "url_change_ms": url_change_ms}
    if there != name:
        return {"verdict": "fail", "detail": f"led to {'locale ' + there if there else 'a page outside every locale'} ({urlsplit(page.url).path})"
                + (" (after a second click)" if second else ""), **timing, **({"second_click": True} if second else {})}
    return {"verdict": "ok", "detail": f"led to {urlsplit(page.url).path}" + (" (needed a second click)" if second else ""),
            **timing, **({"second_click": True} if second else {})}


def _url_changed(page, locales: Locales, name: str, before: str, window_ms: int) -> bool:
    """True once the page URL is no longer `before` (or is in the locale asked for), within window_ms; polled every 25 ms."""
    deadline = time.monotonic() + window_ms / 1000
    while True:
        if page.url != before or locales.locale_of(page.url) == name:
            return True
        if time.monotonic() >= deadline:
            return False
        page.wait_for_timeout(25)


def _fmt_ms(ms) -> str:
    return "at an unknown time" if ms is None else f"at {ms} ms"


def _ms_since_load(page) -> int | None:
    """Milliseconds since the page started loading (what a visitor would call 'how soon after the page came up'); None if unreadable."""
    try:
        return int(page.evaluate("() => performance.now()"))
    except Exception:
        return None


def read_hreflang(page, locales: Locales, url: str) -> list[dict]:
    """The hreflang alternates of a loaded page that do not agree with the patterns (a hint, never a decision)."""
    try:
        links = page.evaluate("() => Array.from(document.querySelectorAll('link[rel=alternate][hreflang]')).map(l => [l.hreflang, l.href])")
    except Exception:
        return []
    out = []
    for lang, href in links:
        if lang == "x-default":
            continue
        there = locales.locale_of(href)
        short = lang.split("-")[0].lower()
        if not there:
            out.append({"page": _plain(url), "hreflang": lang, "url": _plain(href), "why": "outside every configured pattern"})
        elif short not in (there.lower(), locales.patterns[there].strip("/").lower()):
            out.append({"page": _plain(url), "hreflang": lang, "url": _plain(href), "why": f"the URL is in locale {there}"})
    return out


# ------------------------------------------------------------------------------------------------ what is said
def summary_lines(info: dict) -> list[str]:
    """The console lines for a run's `locales` header (empty when the feature is off)."""
    if not info:
        return []
    out = []
    primary = info.get("primary")
    if not primary:
        out.append(f"[flowscout] WARNING: locales: the primary locale could not be determined ({info.get('probe_error') or 'the start page is in no configured locale'}); nothing was checked")
        return out
    how = "pinned" if info.get("pinned") else "detected"
    out.append(f"[flowscout] locales: primary {primary} ({how}; the start page ended at {info.get('start_final_url') or '?'}; "
               f"browser language {info.get('browser_language') or '?'})")
    if info.get("pinned") and info.get("detected") and info["detected"] != primary:
        out.append(f"[flowscout] locales: the start page opens in {info['detected']} for this visitor; the crawl was pinned to {primary}")
    if info.get("controls_not_followed"):
        out.append("[flowscout] locales: switcher controls not followed: "
                   + ", ".join(f"{n} to {t}" for t, n in info["controls_not_followed"].items()))
    if info.get("left_by_unnamed_controls"):
        out.append(f"[flowscout] WARNING: locales: {info['left_by_unnamed_controls']} control(s) left the primary locale and were not "
                   "followed: name them in locales.switcher_labels")
    check = info.get("check") or {}
    if check.get("error"):
        out.append(f"[flowscout] WARNING: locale check could not run: {check['error']}")
    elif check:
        bad = check.get("failures", 0)
        warn = sum(1 for r in check.get("pages", []) for v in r["locales"].values() if v["verdict"] == "warn")
        if check.get("second_clicks"):
            out.append(f"[flowscout] WARNING: locale check: {check['second_clicks']} switcher click(s) needed a second click "
                       "(the first did nothing: the page was not ready, and a visitor who clicks early sees the same)")
        for s in check.get("switcher", []):
            if s.get("second_click"):
                out.append(f"[flowscout] locale check: second press on {s['page']} to {s['locale']}: first press "
                           f"{_fmt_ms(s['click_ms'][0])} after the page started loading, second {_fmt_ms(s['click_ms'][-1])}; "
                           + ("the URL changed " + str(s['url_change_ms']) + " ms after the second press" if s.get("url_change_ms") is not None
                              else "the URL did not change"))
        out.append(f"[flowscout] locale check: {len(check.get('pages', []))} pages x other locales, "
                   f"{len(check.get('switcher', []))} switcher clicks, {len(check.get('skipped', []))} pages skipped, "
                   f"{bad} failed, {warn} warnings" + (" -- exit code 7" if bad else ""))
        for r in check.get("pages", []):
            for name, v in r["locales"].items():
                if v["verdict"] != "ok":
                    out.append(f"[flowscout]   {v['verdict'].upper()} {v['url']}: {v['detail']}")
        for sw in check.get("switcher", []):
            if sw["verdict"] == "fail":
                out.append(f"[flowscout]   FAIL switcher {sw['locale']} on {sw['page']}: {sw['detail']}")
    if info.get("hreflang_mismatches"):
        out.append(f"[flowscout] locales: {len(info['hreflang_mismatches'])} hreflang alternates disagree with the patterns (see the report)")
    return out


def failures(info: dict) -> int:
    """How many checks of the short locale check failed, a check that could not run counting as one."""
    return int(((info or {}).get("check") or {}).get("failures") or 0)
