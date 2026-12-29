"""For a function of the table with no test, one short way to it: the fewest steps along what the crawl walked, kept
only after a replay that still shows the control. The control itself is never pressed. The network guard is on as in a
crawl. Kept in ways.json beside the run; nothing is written into a state or baseline.

A view: nothing in the crawler reads it."""
from __future__ import annotations

import heapq
import json
import re
from itertools import count
from pathlib import Path
from urllib.parse import urldefrag, urlsplit

from . import blast
from .actions import describe_action
from .crawler import _run_path
from .models import RunResult

FILE = "ways.json"
CAP = 30                                    # replays for one function
PER_NODE = 4                                # ways kept to one page state, so that a failed replay has a next one
LONGEST = 12
LIMITS = ("breadth limit", "max_depth", "max_flows", "max_states", "repeat cap")


def key(action: dict) -> str:
    return "\n".join((action["label"], action.get("page", ""), action.get("heading", "")))


def name_of(label: str, opens=None) -> str:
    """A control without a name of its own (a count, say) is shown by the page it opens: "Cart (icon)"."""
    name = label.split('"')[1] if label.count('"') >= 2 else label
    if not name.isdigit() or opens is None:
        return name
    page = urlsplit(opens.raw_url).path.rstrip("/").rsplit("/", 1)[-1].split(".")[0]
    return f"{page.replace('-', ' ').replace('_', ' ').capitalize()} (icon)" if page else name


def _alnum(text: str) -> str:
    return re.sub(r"[^0-9a-zа-яіїєґ]", "", text.lower())


def _bare(url: str) -> str:
    return urldefrag(url)[0].rstrip("/")


def _controls(candidates) -> dict:
    return {describe_action(json.loads(c.selector), None): c for c in candidates if c.selector}


def _fields(state) -> list[str]:
    return [f["label"] for f in (state.fields if state else None) or [] if f.get("type") != "hidden" and f.get("label")]


class Walked:
    """What the crawl walked, as a graph of page states."""

    def __init__(self, run: RunResult, actions: dict):
        self.run = run
        # an action with `after_adding` was also reached without the adding: the recorded finding. No route goes so.
        self.needs = {a["label"]: a["after_adding"] for a in actions.values() if a.get("after_adding")}
        self.starts, self.edges = set(), {}
        for flow in run.flows:
            for i, t in enumerate(flow.transitions):
                if t.outcome not in ("ok", "revisit") or not t.to_fp:
                    break
                if i == 0:
                    self.starts.add(t.from_fp)
                self.edges.setdefault(t.from_fp, {}).setdefault((t.action_label, t.to_fp), t)

    def holders(self, action: dict) -> set:
        """The page states that show the control: on its page, under its heading when one was read."""
        label, pages = action["label"], action["pages"]
        on = lambda fp: fp in self.run.states and self.run.states[fp].url_pattern.split("//")[-1] in pages
        found = {fp for fp, s in self.run.states.items() if on(fp) and label in _controls(s.candidates)}
        return found | {t.from_fp for f in self.run.flows for t in f.transitions
                        if t.action_label == label and on(t.from_fp)}

    def words(self, t) -> list[str]:
        """One step as a tester reads it: a sign-in is one step, the fields of one form are one step."""
        if any(re.search("pass|pwd", f, re.I) for f in t.form_fields or []):
            return ["Sign in"]
        out = []
        before, after = self.run.states.get(t.from_fp), self.run.states.get(t.to_fp)
        if t.form_fields:
            out.append("fill in: " + ", ".join(_fields(before) or t.form_fields))
        moved = before is not None and after is not None and \
            urlsplit(before.raw_url).path != urlsplit(after.raw_url).path
        return out + [name_of(t.action_label, after if moved else None)]

    def _redirected(self, t) -> int:
        href = json.loads(t.replay_meta or "{}").get("href") or ""
        if not href or href.startswith("#") or t.to_fp not in self.run.states:
            return 0
        return int(urlsplit(href).path.rstrip("/") != urlsplit(self.run.states[t.to_fp].raw_url).path.rstrip("/"))

    def _misfit(self, t) -> int:
        """1 when the press opened another address and its name is found neither there nor in the page's title."""
        before, after = self.run.states.get(t.from_fp), self.run.states.get(t.to_fp)
        if before is None or after is None or _bare(before.raw_url) == _bare(after.raw_url):
            return 0
        where = _alnum(urlsplit(after.raw_url).path + after.title)
        name = _alnum(name_of(t.action_label))
        return int(not name or name not in where)

    def allowed(self, route: list) -> bool:
        done = set()
        for t in route:
            adder = self.needs.get(t.action_label)
            if adder and adder not in done:
                return False
            done.add(t.action_label)
        return True

    def ways(self, holders: set):
        """(route, state) from a start to a holder: fewest steps, then redirects, misfits and the names (stable)."""
        order, queue, popped = count(), [], {}
        for fp in sorted(self.starts):
            heapq.heappush(queue, ((0, 0, 0, ()), next(order), fp, []))
        while queue:
            (steps, redirects, misfits, names), _, fp, route = heapq.heappop(queue)
            done = frozenset(t.action_label for t in route if t.action_label in self.needs.values())
            if popped.get((fp, done), 0) >= PER_NODE:
                continue
            popped[(fp, done)] = popped.get((fp, done), 0) + 1
            if fp in holders:
                yield route, fp
            if len(route) >= LONGEST:
                continue
            for edge in sorted(self.edges.get(fp, {})):
                t = self.edges[fp][edge]
                if any(s.to_fp == t.to_fp for s in route) or not self.allowed(route + [t]):
                    continue
                said = self.words(t)
                heapq.heappush(queue, ((steps + len(said), redirects + self._redirected(t), misfits + self._misfit(t),
                                        names + tuple(said)), next(order), t.to_fp, route + [t]))


def way_to(walked: Walked, action: dict, replay) -> dict | None:
    """{"steps", "last", "cut"} for one action; None when no way was verified. `replay(route)` gives
    (fingerprint, url pattern, labels of the controls) of where the route ends, or None."""
    run, label = walked.run, action["label"]
    used = [0]

    def lands(route, fp):
        used[0] += 1
        got = replay(route)
        state = run.states.get(fp)
        # The same page with other data on it (a shared demo renames its user) is still the way to the control.
        return bool(got) and label in got[2] and (got[0] == fp or bool(state) and got[1] == state.url_pattern)

    chosen = None
    for route, fp in walked.ways(walked.holders(action)):
        if not route or lands(route, fp):
            chosen = (route, fp)
            break
        if used[0] >= CAP:
            break
    if chosen is None:
        return None
    route, fp = chosen
    i = 0
    while i < len(route) and used[0] < CAP:                       # a press the action does not need
        shorter = route[:i] + route[i + 1:]
        if shorter and walked.allowed(shorter) and lands(shorter, fp):
            route, i = shorter, 0
        else:
            i += 1
    state = run.states[fp]
    target = _controls(state.candidates).get(label)
    meta = json.loads(target.selector) if target else {}
    steps = [w for t in route for w in walked.words(t)]
    sends_form = not action["pressed"] and meta.get("type") == "submit" and _fields(state)
    password = any(f.get("type") == "password" for f in state.fields or [])
    if sends_form and password and _alnum(name_of(label)) == "signin":
        last = "Sign in"
    else:
        if sends_form:
            steps.append("fill in: " + ", ".join(_fields(state)))
        last = name_of(label)
    on_route = {t.from_fp for t in route} | {fp}
    cut = any(s.get("state_fp") in on_route and any(x in s.get("reason", "") for x in LIMITS)
              for s in run.skipped_candidates)
    return {"steps": steps, "last": last, "cut": cut}


def build(run: RunResult, run_dir, actions: dict, wanted: list[dict], say=lambda line: None) -> dict:
    """Replay a way to each wanted action in a browser and write ways.json."""
    from playwright.sync_api import sync_playwright

    walked, found = Walked(run, actions), {}
    credentials = run.config.get("credentials") or {}
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)

        def replay(route):
            scratch = RunResult(project=run.project, start_url=run.start_url, config=run.config)
            scratch.masker = run.masker
            got = _run_path(browser, run.config, route, scratch, credentials)
            return None if got is None else (got.fp, got.url_pattern, set(_controls(got.candidates)))

        for action in wanted:
            line = way_to(walked, action, replay)
            found[key(action)] = line
            say(f"{action['label']}: " + (" > ".join(line["steps"] + [line["last"]]) if line else "route not verified"))
        browser.close()
    doc = {"run_structure_sha256": blast.structure_hash(run), "routes": found}
    Path(run_dir, FILE).write_text(json.dumps(run.masked(doc), ensure_ascii=False, indent=1), encoding="utf-8")
    return found


def stored(run: RunResult, run_dir) -> dict:
    """{key: line or None} saved for exactly this run."""
    try:
        doc = json.loads(Path(run_dir, FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc.get("routes", {}) if doc.get("run_structure_sha256") == blast.structure_hash(run) else {}
