"""`flowscout paths`: shorten and stitch recorded paths, and confirm each one by replaying it on the live site.

Only edges the crawl itself executed are used, so no new kind of click is made. A shortened path keeps every
state-changing step, in order, and the last step exactly as recorded; only the way to them is shortened, and it is
accepted when its replay shows the same change at every one of those steps and ends on the same page. A step the replay
saw change nothing is then left out too, confirmed the same way (`without_idle`). A stitched path
joins a recorded flow with recorded steps that lead to an ending so far reached only without what that flow did; it is
accepted only when the item it added is seen on the way and on the last page before the final step.

Content the site fills by itself (the config's `data_regions`) is read apart: two replays are not compared on it, and
an item seen only there is no proof that a path carried it. A UUID is compared as "a UUID".

The result is written to `paths.json` in the run's folder; `codegen` reads it. The run itself is not changed.
"""
from __future__ import annotations

import collections
import datetime as dt
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

from . import blast as blast_mod
from . import urlscrub
from .actions import SEEN_FN_JS
from .effects import key_name
from .models import Flow, Risk, RunResult, Transition
from .rerun import _credentials, is_handoff_flow
from .network_guard import SAFE_METHODS
from .risk import domain_allowed
from .shared_steps import split_flows
from .step_effect import _SENT_TYPES
from .telemetry_paths import is_telemetry_export

FORMAT = "flowscout-paths-1"
FILE = "paths.json"
MAX_STITCHED_PER_FLOW = 3
# Said wherever a stitched path is shown, until a run on another site confirms or refutes the rule.
STITCH_PROVEN = "the stitching rule is confirmed on saucedemo only"
_MAX_CHANGES, _MAX_LENGTH = 5, 14


def changing(t: Transition) -> bool:
    return t.risk == Risk.MUTATING or t.is_choice


def _moves(t: Transition) -> bool:
    """A state-changing step that was seen to change something."""
    return t.risk == Risk.MUTATING and t.from_fp != t.to_fp


def words(t: Transition) -> str:
    """The words on the control: two `Add to cart` buttons are the same words and different signatures."""
    try:
        meta = json.loads(t.replay_meta or "")
    except ValueError:
        meta = {}
    text = " ".join(str(meta.get("text") or meta.get("ariaLabel") or "").split())
    return (text or t.action_label).lower()


class Graph:
    """The edges the crawl executed, each remembered by where it sits in the run: (flow id, step index)."""

    def __init__(self, run: RunResult):
        self.run = run
        self.refs: dict[tuple, tuple[int, int]] = {}
        self.out: dict[str, list[Transition]] = collections.defaultdict(list)
        self.ref_of: dict[int, tuple[int, int]] = {}
        for f in run.flows:
            if is_handoff_flow(f):
                continue
            for i, t in enumerate(f.transitions):
                if t.outcome not in ("ok", "revisit", ""):
                    continue
                key = (t.from_fp, t.action_norm_signature, t.to_fp)
                if key not in self.refs:
                    self.refs[key] = (f.id, i)
                    self.ref_of[id(t)] = (f.id, i)
                    self.out[t.from_fp].append(t)

    def url(self, fp: str) -> str:
        state = self.run.states.get(fp)
        return state.url_pattern if state else ""

    def ref(self, t: Transition) -> list[int]:
        found = self.ref_of.get(id(t)) or self.refs.get((t.from_fp, t.action_norm_signature, t.to_fp))
        return list(found) if found else []


def resolve(run: RunResult, refs: list) -> list[Transition] | None:
    """The transitions a stored path points at; None when the run does not hold one of them."""
    by_id = {f.id: f for f in run.flows}
    try:
        return [by_id[flow_id].transitions[i] for flow_id, i in refs]
    except (KeyError, IndexError, ValueError, TypeError):
        return None


def shorten(graph: Graph, remainder: list[Transition], end_fp: str) -> list[Transition]:
    """The shortest path over recorded edges from the remainder's start that takes every state-changing step in order,
    then the last step as recorded, and ends on the recorded page. The remainder itself when nothing is shorter."""
    fixed = [t.action_norm_signature for t in remainder[:-1] if changing(t)]
    last, end = remainder[-1].action_norm_signature, graph.url(end_fp)
    queue = collections.deque([(remainder[0].from_fp, 0, [])])
    seen = {(remainder[0].from_fp, 0)}
    while queue:
        fp, done, path = queue.popleft()
        if len(path) + 1 >= len(remainder):
            break
        for t in graph.out.get(fp, []):
            if done == len(fixed) and t.action_norm_signature == last and graph.url(t.to_fp) == end:
                return path + [t]
            if changing(t):
                if done >= len(fixed) or t.action_norm_signature != fixed[done]:
                    continue
                after = done + 1
            else:
                after = done
            if (t.to_fp, after) not in seen:
                seen.add((t.to_fp, after))
                queue.append((t.to_fp, after, path + [t]))
    return list(remainder)


def _is_subsequence(short: list, long: list) -> bool:
    rest = iter(long)
    return all(x in rest for x in short)


def _goes_back(graph: Graph, path: list[Transition]) -> bool:
    """Whether a state-changing step of `path` returned to a page already left (Cancel, Continue shopping)."""
    visited: list[str] = []
    for t in path:
        here, there = graph.url(t.from_fp), graph.url(t.to_fp)
        visited.append(here)
        if changing(t) and there != here and there in visited:
            return True
    return False


def _deeds(path: list[Transition]) -> tuple:
    return tuple(words(t) for t in path[1:] if _moves(t))


def stitched(graph: Graph, flows: list[Flow]) -> list[list[Transition]]:
    """Whole paths (from the start) that carry what a flow did to a page further on, which no recorded flow reaches
    having done it. A flow that went back with a state-changing step (cancelled something) carries nothing on. Of the
    candidates only the furthest are kept (a page another one passes through is its prefix, not a test of its own) and
    only the plainest (an extra change on the way to the same page says nothing more)."""
    ended: dict[str, list[set]] = collections.defaultdict(list)
    for f in graph.run.flows:
        if f.transitions and not is_handoff_flow(f):
            ended[graph.url(f.end_state_fp)].append({words(t) for t in f.transitions[1:] if _moves(t)})
    found: dict[tuple, tuple] = {}              # (changes made, page) -> (source flow, shortest whole path, pages)
    for flow in flows:
        if is_handoff_flow(flow) or not flow.transitions or _goes_back(graph, flow.transitions):
            continue
        carried = set(_deeds(flow.transitions))
        if not carried:
            continue
        visited = frozenset(graph.url(t.to_fp) for t in flow.transitions)
        queue = collections.deque([(flow.end_state_fp, visited, [])])
        seen = {(flow.end_state_fp, visited)}
        while queue:
            fp, visited_now, path = queue.popleft()
            if len(flow.transitions) + len(path) >= _MAX_LENGTH:
                continue
            for t in graph.out.get(fp, []):
                here, url = graph.url(fp), graph.url(t.to_fp)
                if changing(t) and url != here and url in visited_now:
                    continue
                joined, pages = path + [t], visited_now | {url}
                if _moves(t) and url not in visited_now and url in ended \
                        and not any(carried <= other for other in ended[url]):
                    whole = list(flow.transitions) + joined
                    key = (tuple(x.action_norm_signature for x in whole[1:] if _moves(x)), url)
                    if key not in found or len(whole) < len(found[key][1]):
                        found[key] = (flow.id, whole, pages)
                if (t.to_fp, pages) not in seen:
                    seen.add((t.to_fp, pages))
                    queue.append((t.to_fp, pages, joined))

    candidates = [(flow_id, path, url, pages, _deeds(path)) for (_sigs, url), (flow_id, path, pages) in found.items()]
    furthest = [c for c in candidates if not any(o[2] != c[2] and c[2] in o[3] and o[4][:len(c[4])] == c[4]
                                                 and len(o[4]) > len(c[4]) for o in candidates)]
    plainest = [c for c in furthest if not any(o[2] == c[2] and len(o[4]) < len(c[4]) and _is_subsequence(o[4], c[4])
                                               for o in furthest)]
    best: dict[tuple, tuple] = {}
    for flow_id, path, url, _pages, _d in plainest:
        key = (tuple(t.action_norm_signature for t in path[1:] if _moves(t)), url)
        whole = path[:1] + shorten(graph, path[1:], path[-1].to_fp)
        if key not in best or len(whole) < len(best[key][1]):
            best[key] = (flow_id, whole)
    per_flow: collections.Counter = collections.Counter()
    out = []
    for flow_id, path in best.values():
        if per_flow[flow_id] < MAX_STITCHED_PER_FLOW:
            per_flow[flow_id] += 1
            out.append(path)
    return out


def closing_controls(graph: Graph) -> set[str]:
    """The controls that only close a panel on the same page, by what they do, not by their names: clicking one is a
    safe step that keeps the URL and takes the control away, and no page holds it when it is first reached (from the
    start or from another URL). The opening control differs in the second: it is there when the page is."""
    names = lambda fp: {c.label.lower() for c in graph.run.states[fp].candidates} if fp in graph.run.states else set()
    arrived = set()
    for f in graph.run.flows:
        if f.transitions:
            arrived |= names(f.transitions[0].from_fp)
    found = set()
    for edges in graph.out.values():
        for t in edges:
            if graph.url(t.from_fp) != graph.url(t.to_fp):
                arrived |= names(t.to_fp)
            elif not changing(t) and words(t) in names(t.from_fp) - names(t.to_fp):
                found.add(words(t))
    return found - arrived


def without_panel(seen: dict, closers: set[str]) -> dict:
    """A reading without the closing controls' own lines; `panel` says that one came ("opens") or went ("closes"),
    so a panel left open on the way is no part of what a later step did."""
    def split(lines):
        kept = [x for x in lines if not (x[0] == "control" and x[1].lower() in closers)]
        return kept, len(lines) - len(kept)
    (before, had), (after, has) = split(seen["before"]), split(seen["after"])
    return {**seen, "before": before, "after": after, "panel": "opens" if has > had else "closes" if had > has else ""}


# --------------------------------------------------------------------------------------------------- what a replay saw
def difference(before: list, after: list) -> tuple[list, list]:
    """(what went, what appeared) between two readings of a page, each a list of [kind, text]."""
    had, has = collections.Counter(map(tuple, before)), collections.Counter(map(tuple, after))
    return ([list(x) for x in (had - has).elements()], [list(x) for x in (has - had).elements()])


# An id a site makes anew on every load (an order id). Only this form: a numeric order number still differs.
_UUID = re.compile(r"(?<![0-9a-f])[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?![0-9a-f])", re.I)


def change_of(seen: dict) -> tuple:
    """What one step did, as two replays are compared: the page it led to, what went and appeared, and a dialog."""
    went, appeared = difference(seen["before"], seen["after"])
    same = lambda text: _UUID.sub("<uuid>", text)
    lines = lambda found: sorted((kind, same(text)) for kind, text in found)
    return (seen["url_after"], lines(went), lines(appeared), same(seen.get("dialog", "")))


def order_change(before: list[str], after: list[str]) -> str:
    """"changed" / "unchanged" for the same items read twice; "" when there is no list, or not the same items."""
    if len(before) < 2 or sorted(before) != sorted(after):
        return ""
    return "unchanged" if before == after else "changed"


def differing_step(path: list[Transition], seen: list[dict], other_path: list[Transition], other_seen: list[dict],
                   first: int = 1) -> str:
    """"" when two replays agree on every state-changing step, the last step and the end page; else what differs.
    `first`: 0 compares the first step too, needed when one path lost its own first step."""
    def compared(p, s):
        chosen = [(t, o) for i, (t, o) in enumerate(zip(p, s)) if i >= first and (changing(t) or i == len(p) - 1)]
        return chosen

    mine, theirs = compared(path, seen), compared(other_path, other_seen)
    if [t.action_norm_signature for t, _ in mine] != [t.action_norm_signature for t, _ in theirs]:
        return "the steps compared are not the same"
    for (t, a), (_t, b) in zip(mine, theirs):
        if change_of(a) != change_of(b):
            return f"the change at {t.action_label!r} differs"
    if seen[-1]["url_after"] != other_seen[-1]["url_after"]:
        return "it ends on another page"
    return ""


def item_missing(path: list[Transition], seen: list[dict]) -> tuple[str, str]:
    """(the item a path added, why it is not confirmed). The item must be read where it was added, shown on the page
    the next change is made from (the cart) and on the page the last change is made from (the overview)."""
    changes = [i for i, t in enumerate(path) if i and changing(t)]
    added = next((i for i in changes if seen[i].get("item")), None)
    if added is None:
        return "", "no step names the item it acts on"
    item = seen[added]["item"]
    later = [i for i in changes if i > added]
    if not later:
        return item, f'nothing is done after "{item}" was added'
    for i, where in ((later[0], "in the cart"), (later[-1], "on the last page before the final step")):
        if not any(item == text for _kind, text in seen[i]["before"]):
            return item, f'"{item}" is not shown {where}'
    return item, ""


def idle(t: Transition, seen: dict) -> bool:
    """A step the replay saw change nothing: same page, the same things on it in the same order, no panel, dialog or new
    tab, and no request that changes data. A step that changes state, chooses or fills is never one."""
    if changing(t) or t.form_fields or seen["url_before"] != seen["url_after"]:
        return False
    went, appeared = difference(seen["before"], seen["after"])
    return not (went or appeared or seen.get("panel") or seen.get("dialog") or seen.get("new_page") or seen.get("sent")
                or seen.get("items_before") != seen.get("items_after"))


def without_idle(path: list[Transition], seen: list[dict], start: int, replay, still_good=lambda p, s: True):
    """(path, readings) without the idle steps from `start` on that the path does not need: one is removed at a time,
    and stays removed only when the shorter path replays to the same changes. The last step is never removed."""
    i = start
    while i < len(path) - 1:
        if idle(path[i], seen[i]):
            shorter = path[:i] + path[i + 1:]
            attempt = replay(shorter)
            if (not attempt["error"]
                    and not differing_step(shorter, attempt["steps"], path, seen, first=0 if i == 0 else 1)
                    and still_good(shorter, attempt["steps"])):
                path, seen = shorter, attempt["steps"]
                continue
        i += 1
    return path, seen


# -------------------------------------------------------------------------------------------------------- the command
def build(run: RunResult, runner, progress=lambda text: None) -> dict:
    """The `paths.json` document. `runner(path, credentials)` replays a whole path and returns
    {"error": "" or why it stopped, "steps": one reading per step}; the real one is `real_runner`."""
    unique = [f for f in run.testable_flows() if not is_handoff_flow(f)]
    prefix, splits = split_flows(unique)
    graph, credentials = Graph(run), _credentials(run.config)
    closers = closing_controls(graph)
    doc = {"format": FORMAT, "run_structure_sha256": blast_mod.structure_hash(run),
           "at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),     # local time, with its offset
           "flows": {}, "stitched": []}
    cache: dict[tuple, dict] = {}

    def replay(path, persona):
        key = (persona, tuple(tuple(graph.ref(t)) for t in path))
        if key not in cache:
            answer = runner(path, credentials.get(persona, {}))
            cache[key] = {**answer, "steps": [without_panel(seen, closers) for seen in answer["steps"]]}
        return cache[key]

    worthy = [s for s in splits if s.test_worthy]
    for n, split in enumerate(worthy, 1):
        flow = split.flow
        progress(f"flow {flow.id} ({n}/{len(worthy)})")
        recorded = list(flow.transitions)
        original = replay(recorded, flow.persona)
        if original["error"]:
            doc["flows"][str(flow.id)] = {"status": "failed", "note": original["error"]}
            continue
        short = prefix + shorten(graph, split.remainder, flow.end_state_fp)
        entry = {"status": "recorded", "note": "", "path": [graph.ref(t) for t in recorded],
                 "observed": original["steps"]}
        # the flow's own steps are stored by their own place in it, not by the first flow that walked the same edge
        entry["path"] = [[flow.id, i] for i in range(len(recorded))]
        best, readings = recorded, original["steps"]
        if len(short) < len(recorded):
            attempt = replay(short, flow.persona)
            why = attempt["error"] or differing_step(short, attempt["steps"], recorded, original["steps"])
            if why:
                entry["note"] = f"a shorter path was not confirmed: {why}"
            else:
                best, readings = short, attempt["steps"]
        best, readings = without_idle(best, readings, len(prefix), lambda p: replay(p, flow.persona))
        if len(best) < len(recorded):
            entry.update(status="shortened", path=[graph.ref(t) for t in best], observed=readings)
        doc["flows"][str(flow.id)] = entry

    candidates = stitched(graph, unique)
    for n, path in enumerate(candidates, 1):
        progress(f"stitched path {n}/{len(candidates)}")
        persona = next(f.persona for f in run.flows if f.id == graph.ref(path[-1])[0])
        seen = replay(path, persona)
        item, why = ("", seen["error"]) if seen["error"] else item_missing(path, seen["steps"])
        readings = seen["steps"]
        if not why:
            path, readings = without_idle(path, readings, len(prefix), lambda p: replay(p, persona),
                                          lambda p, s: item_missing(p, s) == (item, ""))
        entry = {"status": "rejected" if why else "confirmed", "note": why, "item": item, "persona": persona,
                 "path": [graph.ref(t) for t in path]}
        if not why:
            entry["observed"] = readings
        doc["stitched"].append(entry)
    return doc


def summary_lines(doc: dict) -> list[str]:
    flows = list(doc["flows"].items())
    count = lambda status: sum(1 for _i, e in flows if e["status"] == status)
    lines = [f"{len(flows)} flow(s) replayed: {count('shortened')} shortened, {count('recorded')} as recorded, "
             f"{count('failed')} failed"]
    lines += [f"flow {i}: {e['note']}" for i, e in flows if e.get("note")]
    confirmed = sum(1 for e in doc["stitched"] if e["status"] == "confirmed")
    lines.append(f"{len(doc['stitched'])} stitched path(s): {confirmed} confirmed, {len(doc['stitched']) - confirmed} rejected ({STITCH_PROVEN})")
    lines += [f"stitched path {n} rejected: {e['note']}" for n, e in enumerate(doc["stitched"], 1) if e["status"] != "confirmed"]
    return lines


def write(run: RunResult, run_dir, doc: dict) -> Path:
    """What the pages showed goes out masked, like everything a run writes."""
    if run.masker is not None:
        doc = run.masker.mask(doc)
    path = Path(run_dir) / FILE
    path.write_text(json.dumps(urlscrub.scrub_doc(doc), indent=1, ensure_ascii=False), encoding="utf-8")
    return path


def load(run: RunResult, run_dir) -> tuple[dict | None, str]:
    """(the run's paths, why they are not used)."""
    path = Path(run_dir) / FILE
    if not path.is_file():
        return None, "no paths.json in the run (see `flowscout paths`)"
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        if doc.get("format") != FORMAT:
            return None, f"{FILE} is not a {FORMAT} file"
    except (OSError, ValueError) as exc:
        return None, f"cannot read {FILE}: {exc}"
    if doc.get("run_structure_sha256") != blast_mod.structure_hash(run):
        return None, f"{FILE} was made from another crawl of this folder; run `flowscout paths` again"
    return (run.masker.unmask(doc) if run.masker is not None else doc), ""


# ------------------------------------------------------------------------------------------------------- real browser
_READ = """regions => {
  const data = (regions || []).filter(s => { try { document.querySelector(s); return true; } catch { return false; } });
  const inData = e => data.some(s => e.closest(s));    // content the site fills by itself (config data_regions)
  const skip = 'nav,[role=menu],[role=navigation],script,style,noscript,select,template';
  const visible = e => e.checkVisibility ? e.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})
                                         : !!e.getClientRects().length;
  const clean = s => (s || '').replace(/\\s+/g, ' ').trim();
  /*__SEEN__*/
  const kind = e => {
    if (e.closest('[class*=badge]')) return 'badge';
    if (e.closest('[role=alert],[role=status],[aria-live],[class*=error],[class*=success],[class*=complete-text]'))
      return 'message';
    if (e.closest('h1,h2,h3,h4,h5,h6,[role=heading],[class*=title],[class$=-header]')) return 'heading';
    if (e.closest('button,a,[role=button],input')) return 'control';
    return 'text';
  };
  const lines = [], aside = [];                        // aside: what the data regions say
  for (const e of document.body.querySelectorAll('*')) {
    if (e.closest(skip) || !visible(e)) continue;
    const said = e.closest('[role=alert],[role=status],[aria-live]');
    if (said && !seen(said)) continue;                   // a framework's announcement is not a message
    let text = '';
    if (e.tagName === 'INPUT') {
      if (['submit', 'button'].includes(e.type)) text = clean(e.value);
    } else if ([...e.childNodes].some(n => n.nodeType === 3 && n.nodeValue.trim())) {
      text = clean(e.innerText);
    }
    if (text && text.length <= 200) inData(e) ? aside.push(text) : lines.push([kind(e), text]);
  }
  const groups = new Map();
  for (const e of document.body.querySelectorAll('*')) {
    if (e.closest(skip) || inData(e) || !visible(e) || !e.parentElement || typeof e.className !== 'string' || !e.className) continue;
    if (!groups.has(e.parentElement)) groups.set(e.parentElement, new Map());
    const by = groups.get(e.parentElement), key = e.tagName + ' ' + e.className;
    if (!by.has(key)) by.set(key, []);
    by.get(key).push(e);
  }
  let items = [], listed = [];
  for (const by of groups.values())
    for (const members of by.values()) {
      const names = members.map(m => clean((m.innerText || '').split('\\n').find(l => l.trim()) || ''));
      if (names.length >= 3 && names.length > items.length && new Set(names).size === names.length) {
        items = names;
        listed = members.flatMap(m => (m.innerText || '').split('\\n').map(clean).filter(Boolean));
      }
    }
  return {lines, aside, items, listed};
}""".replace("/*__SEEN__*/", SEEN_FN_JS)

# The name of the thing a control acts on: the nearest surrounding block that names something.
_ITEM = """el => {
  const named = 'h1,h2,h3,h4,h5,h6,[role=heading],[itemprop=name],[class*=name],[data-test*=name]';
  for (let box = el.parentElement, up = 0; box && box !== document.body && up < 6; box = box.parentElement, up++) {
    const found = [...box.querySelectorAll(named)].filter(n => n !== el && !n.contains(el) && n.innerText.trim());
    if (found.length === 1) return found[0].innerText.replace(/\\s+/g, ' ').trim();
    if (found.length > 1) return '';
  }
  return '';
}"""

# The name of the picture a control is, when it shows one and no text: "" for a picture nothing names, null for none.
_PICTURE = """el => {
  const picture = el.matches('img,svg,[role=img]') ? el : el.querySelector('img,svg,[role=img]');
  if (!picture || el.innerText.trim()) return null;
  return (picture.getAttribute('alt') || '').replace(/\\s+/g, ' ').trim();
}"""

_REQUIRED = """names => names.filter(n => [...document.querySelectorAll('input,select,textarea')].some(
  e => (e.name === n || e.id === n || e.placeholder === n) && (e.required || e.getAttribute('aria-required') === 'true')))"""


def _settled(page, regions: list | None = None, wait_ms: int = 300, limit: int = 20) -> dict:
    """The page read once two readings in a row agree (a lazily loaded list is still arriving otherwise)."""
    last = None
    for _ in range(limit):
        page.wait_for_timeout(wait_ms)
        try:
            read = page.evaluate(_READ, regions or [])
        except Exception:                  # a navigation in progress
            continue
        if read == last:
            return read
        last = read
    return last or {"lines": [], "aside": [], "items": [], "listed": []}


def real_runner(run: RunResult, browser):
    """Replays a path with the crawl's own `_run_path` (same start, same guard, same locators) and reads the page
    before and after every step."""
    from .actions import build_locator, step_meta
    from .crawler import _run_path

    def runner(path: list[Transition], credentials: dict) -> dict:
        config = {**run.config, "record_api_calls": False, "otel_propagation": False}
        scratch = RunResult(project=run.project, start_url=run.start_url, config=config)
        # what the crawl learnt about keys a plain load changes holds for its replays too
        scratch.noise_keys, scratch.noisy_keys = set(run.noise_keys), run.noisy_keys
        steps: list[dict] = []
        sent: list[str] = []

        def note_sent(request) -> None:
            if _changes_data(config, request.method, request.url, request.resource_type):
                sent.append(f"{request.method} {_pattern(request.url)}")

        def watch(phase: str, page, i: int, t: Transition, outcome=None) -> None:
            if phase == "before":
                read = _settled(page, config.get("data_regions"))
                seen = {"before": read["lines"], "aside_before": read["aside"], "items_before": read["items"], "listed_before": read["listed"],
                        "url_before": _pattern(page.url), "item": "", "required": [], "picture": None}
                meta = step_meta(t.replay_meta, t.place, config)
                try:
                    if t.form_fields:
                        seen["required"] = page.evaluate(_REQUIRED, list(t.form_fields))
                    elif changing(t):
                        seen["item"] = build_locator(page, meta).evaluate(_ITEM, timeout=3000)
                    if not t.form_fields and (meta.get("textSource") in ("aria-label", "title", "alt") or not meta.get("text")):
                        control = build_locator(page, meta)
                        picture = control.evaluate(_PICTURE, timeout=3000)
                        seen["picture"] = picture if picture is None else picture or control.evaluate(_ITEM, timeout=3000)
                except Exception:
                    pass                   # not found yet: the step itself says so if it really is not there
                steps.append(seen)
                sent.clear()
                page.on("request", note_sent)
            else:
                read = _settled(page, config.get("data_regions"))
                page.remove_listener("request", note_sent)
                left = outcome.left
                if left is not None and left.storage is not None:      # the names only; no extra load in a replay
                    steps[i].update(storage=sorted({key_name(k) for k in left.storage} - run.noise_keys),
                                    download=left.download or {})
                steps[i].update(after=read["lines"], aside_after=read["aside"], items_after=read["items"], listed_after=read["listed"],
                                sent=list(sent), url_after=_pattern(page.url),
                                dialog=outcome.dialog_message or "", new_page=outcome.opened_new_page or "")

        _run_path(browser, config, path, scratch, credentials, watch_step=watch)
        if len(steps) < len(path) or "after" not in steps[-1]:
            why = next((c.detail or c.message for c in reversed(scratch.checkpoints) if c.kind == "error"), "")
            return {"error": why[:300] or "the replay stopped", "steps": []}
        return {"error": "", "steps": steps}
    return runner


def _changes_data(config: dict, method: str, url: str, resource_type: str) -> bool:
    """A non-GET of the app's own that is not a telemetry export (the same rule as step_effect's "sent")."""
    return (method not in SAFE_METHODS and resource_type in _SENT_TYPES
            and domain_allowed(urlsplit(url).netloc, list(config.get("allowed_domains") or []))
            and not is_telemetry_export(method, url, config.get("telemetry_paths")))


def _pattern(url: str) -> str:
    from .fingerprint import normalize_url
    return normalize_url(url)
