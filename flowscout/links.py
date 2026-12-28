"""`flowscout links`: open each recorded link of the site by GET and say which do not open.

A separate stage over a finished crawl: it clicks nothing and changes no baseline. It asks for an address only when
the crawl would have been free to follow the link, sends GET only, slowly, and stops at a limit.

"Broken" and "fails when opened directly" are kept apart: the second is an address the crawl did reach by clicking
(an app that routes in the browser often answers 404 to its own deep links), so it works from inside the site and not
from a bookmark or a shared link.
"""
from __future__ import annotations

import json
import time
from fnmatch import fnmatch
from pathlib import Path
from urllib.parse import parse_qsl, urldefrag, urljoin, urlsplit

from . import redaction, urlscrub
from .models import Risk, RunResult
from .network_guard import new_context, run_guard_for
from .risk import domain_allowed

FILE = "links.json"
PER_SECOND = 2.0
AT_MOST = 200
TIMEOUT_MS = 15000
FOLDED = 5                 # so many links of one folder with the same verdict are told as one line
# A GET of such an address may end the session or act, whatever its link is called.
_ACTING_PATHS = ("logout", "log-out", "signout", "sign-out", "log_out", "sign_out", "delete", "remove", "unsubscribe")


def _bare(url: str) -> str:
    return urldefrag(url)[0].rstrip("/")


def collect(run: RunResult) -> tuple[list[dict], list[dict], int]:
    """(links to ask for, links not asked for with the reason, how many lead off the site)."""
    config = run.config
    allowed = list(config.get("allowed_domains") or [urlsplit(run.start_url).netloc])
    excluded = list(config.get("exclude_patterns") or [])
    found: dict[str, dict] = {}
    external: set = set()
    for state in run.states.values():
        for c in state.candidates:
            try:
                meta = json.loads(c.selector)
            except ValueError:
                continue
            href = (meta.get("href") or "").strip()
            if meta.get("tag") != "a" or not href or href.startswith("#"):
                continue
            url = urldefrag(urljoin(state.raw_url, href))[0]
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https"):
                continue
            if not domain_allowed(parts.netloc, allowed):
                external.add(url)
                continue
            link = found.setdefault(url, {"url": url, "names": [], "on": [], "why": ""})
            if c.label not in link["names"]:
                link["names"].append(c.label)
            if state.url_pattern not in link["on"]:
                link["on"].append(state.url_pattern)
            path = parts.path or "/"
            if any(fnmatch(path, p) for p in excluded):
                link["why"] = "an exclude pattern of the config"
            elif c.risk != Risk.SAFE:
                link["why"] = f"the link is not one the crawl may follow ({c.risk_reason})"
            elif any(word in path.lower() for word in _ACTING_PATHS):
                link["why"] = "the address looks like one that acts or signs out"
            elif any(v == "*" or "/*" in v for _k, v in parse_qsl(parts.query, keep_blank_values=True)):
                link["why"] = "the address holds a value the run did not record"
    ask = [v for v in found.values() if not v["why"]]
    return ask, [v for v in found.values() if v["why"]], len(external)


def reached(run: RunResult) -> set:
    """The addresses the crawl got to and saw a page at."""
    got = {_bare(run.start_url)}
    for flow in run.flows:
        for t in flow.transitions:
            if t.outcome in ("ok", "revisit") and (t.response_status or 0) < 400 and t.to_fp in run.states:
                got.add(_bare(run.states[t.to_fp].raw_url))
    return got


def login_path(run: RunResult, credentials: dict) -> list:
    """The shortest recorded path whose last step submits a form with one of the configured fields."""
    best: list = []
    for flow in run.flows:
        for i, t in enumerate(flow.transitions):
            if t.outcome not in ("ok", "revisit"):
                break
            if set(t.form_fields) & set(credentials):
                if not best or i + 1 < len(best):
                    best = flow.transitions[: i + 1]
                break
    return best


def session(run: RunResult, browser) -> tuple[object, str]:
    """(storage state to ask with, how the session was got, in words). Signing in is the crawl's own recorded step,
    replayed under the crawl's own guard."""
    config = run.config
    if config.get("storage_state"):
        return config["storage_state"], "the storage_state of the config"
    personas = config.get("personas") or [{"name": "default", "credentials": config.get("credentials", {})}]
    credentials = personas[0].get("credentials") or {}
    path = login_path(run, credentials)
    if not path:
        return None, "not signed in: the run has no sign-in step"
    from .crawler import _run_path
    got: dict = {}

    def watch(phase, page, i, t, outcome=None):
        if phase == "after" and i == len(path) - 1:
            got["state"] = page.context.storage_state()

    scratch = RunResult(project=run.project, start_url=run.start_url,
                        config={**config, "record_api_calls": False, "otel_propagation": False})
    _run_path(browser, scratch.config, path, scratch, credentials, watch_step=watch)
    if "state" not in got:
        return None, "not signed in: the recorded sign-in step could not be repeated"
    who = personas[0].get("name", "default")
    return got["state"], "signed in by repeating the run's sign-in step" + ("" if who == "default" else f" ({who})")


def check(run: RunResult, browser, per_second: float = PER_SECOND, at_most: int = AT_MOST,
          progress=lambda text: None) -> dict:
    links, skipped, external = collect(run)
    seen = reached(run)
    state, how = session(run, browser)
    context = new_context(browser, run.config, run_guard_for(run, run.config), state)
    broken, direct, refused, silent, ok, asked = [], [], [], [], 0, 0
    over = links[at_most:]
    stopped = ""
    try:
        for n, link in enumerate(links[:at_most]):
            if n:
                time.sleep(1.0 / per_second)
            entry = {"url": link["url"], "names": link["names"], "on": link["on"]}
            try:
                answer = context.request.get(link["url"], timeout=TIMEOUT_MS)
                status = answer.status
                answer.dispose()
            except Exception as exc:
                asked += 1
                silent.append({**entry, "why": str(exc).splitlines()[0][:200]})
                continue
            asked += 1
            progress(f"{asked}/{min(len(links), at_most)} {status}")
            if status == 429:
                stopped = "the site answered 429 (too many requests)"
                over = links[n:]
                asked -= 1
                break
            if status < 400:
                ok += 1
            elif status in (401, 403):
                refused.append({**entry, "status": status})
            else:
                (direct if _bare(link["url"]) in seen else broken).append({**entry, "status": status})
    finally:
        context.close()
    not_asked = [{"url": v["url"], "why": v["why"]} for v in skipped]
    not_asked += [{"url": v["url"], "why": stopped or f"over the limit of {at_most} links"} for v in over]
    return {"session": how, "limits": {"per_second": per_second, "at_most": at_most}, "asked": asked, "ok": ok,
            "broken": broken, "fails_when_opened_directly": direct, "refused": refused, "no_answer": silent,
            "not_asked": not_asked, "off_site": external}


def write(run: RunResult, run_dir, doc: dict) -> Path:
    if run.masker is not None:
        doc = run.masker.mask(doc)
    path = Path(run_dir) / FILE
    path.write_text(json.dumps(urlscrub.scrub_doc(doc), indent=1, ensure_ascii=False), encoding="utf-8")
    return path


def by_folder(entries: list[dict]) -> tuple[list[tuple[str, list]], list[dict]]:
    """(folders of FOLDED entries or more as ("/download/*", entries), the other entries): one folder of dead files
    must not bury the few broken pages. The site's root is no folder."""
    folders: dict = {}
    for e in entries:
        parts = urlsplit(e["url"])
        folder = parts.path.rstrip("/").rsplit("/", 1)[0]
        folders.setdefault((parts.netloc, folder), []).append(e)
    many = {k: v for k, v in folders.items() if k[1] and len(v) >= FOLDED}
    folded = [e for v in many.values() for e in v]
    return [(f"{folder}/*", v) for (_host, folder), v in many.items()], [e for e in entries if e not in folded]


def summary_lines(doc: dict) -> list[str]:
    lines = [f"session: {doc['session']}",
             f"{doc['asked']} link(s) asked for by GET, {doc['ok']} open; {len(doc['not_asked'])} not asked; "
             f"{doc['off_site']} lead off the site and are not checked"]
    for key, head in (("broken", "broken"), ("fails_when_opened_directly", "works by click, fails when opened directly"),
                      ("refused", "refused (sign-in or rights)"), ("no_answer", "no answer")):
        folders, rest = by_folder(doc[key])
        for folder, entries in folders:
            statuses = ", ".join(sorted({str(e.get("status") or "no answer") for e in entries}))
            first = urlscrub.scrub_text(redaction.shown(entries[0]["url"]))
            lines.append(f"{head}: {statuses} {folder}: {len(entries)} links, for example {first} "
                         f"(on {entries[0]['on'][0]}); all are in {FILE}")
        for e in rest:
            what = e.get("status") or e.get("why")
            url = urlscrub.scrub_text(redaction.shown(e["url"]))
            lines.append(f"{head}: {what} {url} (\"{e['names'][0]}\" on {e['on'][0]})")
    return lines
