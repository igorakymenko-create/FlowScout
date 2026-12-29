"""Flow -> human-readable test-case draft: Markdown for a person to read
and fill in (the pytest file is playwright_codegen's). There is no CSV: a
TCMS export will be built against a real import template. The words of steps
and titles come from draft_text.py.

One draft per identity (its shortest recorded path, the others listed under
it) and one draft for the variants of one `<select>` on one page. Every flow
key stays in the draft that covers it (keys.flow_key, the same text in
drafts.md and the pytest file); nothing is numbered.

Design decision (see ROADMAP.md M4): never invents expected results.
Behavioral checks ("the order total is $X") are genuinely unknowable
from a crawl and are left as an explicit blank for the operator.
Structural/reachability facts (which page a flow observably, repeatably
lands on) ARE recorded -- that's an observation, not a fabrication -- and
are kept in their own clearly-labeled block so the two are never
presented as equally certain. What the record does not hold (the order of
a sorted list, whether a field is required) is said as "not recorded", not
guessed.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from . import draft_text, observed, paths as paths_module
from .defaults import mutating_of
from .fingerprint import human_page_label
from .identity import flow_identity
from .keys import flow_key
from .models import STOPS_AT_DEPTH, Flow, FlowStatus, RunResult
from .shared_steps import FlowSplit

NOT_RECORDED = "not recorded"
# A cart that SAYS it is empty ("Cart, empty", "Your shopping cart is empty!"). "Empty cart" is a button that empties
# one, and is there when the cart is not empty.
_EMPTY_CART = re.compile(r"\b(cart|basket)\b.*\bempty\b", re.I)
_ADDS = re.compile(r"\badd\b", re.I)
_BUYS = re.compile(r"finish|place order|complete|\bpay\b|\bbuy\b|confirm", re.I)
NOT_REPLAYED = "not recorded for this path"
BUY_TITLE = "Buy an item"
_ADDS_TO_CART = re.compile(r"\badd\b.*\b(cart|basket)\b", re.I)


@dataclass
class Variant:
    option: str                # the visible option text
    value: str                 # what `select_option` takes
    key: str                   # the flow key of the flow that chose it
    order: str = ""            # what a replay saw of the list's order


@dataclass
class DraftCase:
    key: str                   # keys.flow_key of the flow the steps are taken from
    title: str
    identity: str
    end_page: str
    steps: list[str]           # remainder steps only -- the shared prologue is in the preconditions
    structural_check: str
    flow_id: int = -1          # the flow the steps are taken from
    production: str = ""       # one line about production traffic; empty when the run has none or the order is crawl
    keys: list[str] = field(default_factory=list)         # every flow key this draft covers, `key` first
    flow_ids: list[int] = field(default_factory=list)     # every flow this draft covers
    preconditions: list[str] = field(default_factory=list)
    test_data: list[tuple[str, str]] = field(default_factory=list)
    other_paths: list[str] = field(default_factory=list)  # compact paths to the same result
    variants: list[Variant] = field(default_factory=list)  # one select, several options
    split: FlowSplit | None = None
    observed: list[str] = field(default_factory=list)     # one line per step; empty when the run has no paths.json
    required: set[str] = field(default_factory=set)       # test-data fields the page marked required
    notes: list[str] = field(default_factory=list)
    # A draft that ends where FlowScout stopped: its last step is in `steps` but not in `split`, so nothing presses it.
    not_performed: str = ""                                # why, "" for a draft whose every step was walked
    choices: list[tuple[str, str]] = field(default_factory=list)   # (what to choose or press, its key), one run each


@dataclass
class _One:
    """A flow's own facts before drafts are merged."""
    split: FlowSplit
    identity: str
    key: str
    title_step: object         # the last state-changing or choice step (else the last step)
    readings: list | None = None   # what a replay saw at each step of the whole path
    note: str = ""


def _title_step(split: FlowSplit):
    changing = [t for t in split.remainder if t.risk.value == "mutating" or t.is_choice]
    return changing[-1] if changing else split.remainder[-1]


def _replayed_steps(run: RunResult, paths: dict | None):
    """(step, what the replay saw at it) for every replayed step of paths.json."""
    for entry in list(((paths or {}).get("flows") or {}).values()) + list((paths or {}).get("stitched") or []):
        path = paths_module.resolve(run, entry.get("path") or [])
        if path and len(entry.get("observed") or []) == len(path):
            yield from zip(path, entry["observed"])


class _Shown:
    """What a draft calls things, from the run and its replay: display only, nothing here reaches identity or state."""

    def __init__(self, run: RunResult, paths: dict | None):
        self.empty_cart = _empty_cart_sentences(run, paths)
        headings: dict[str, str] = {}
        self.reorders: set[tuple[str, str]] = set()          # (page, list) of which an option changed the item order
        for t, seen in _replayed_steps(run, paths):
            end = run.states.get(t.to_fp)
            heading = next((text for kind, text in seen.get("after") or [] if kind == "heading"), "")
            if end and heading and seen.get("url_before") != seen.get("url_after"):
                headings.setdefault(end.url_pattern, heading)
            if draft_text.is_select(t) and observed.order_words(seen) == "item order changed":
                self.reorders.add(self.list_of(run, t))
        titled: dict[str, set] = {}
        for state in run.states.values():
            titled.setdefault(state.title, set()).add(state.url_pattern)
        self.names: dict[str, str] = {}
        for state in run.states.values():
            title = state.title if len(titled[state.title]) == 1 else ""
            name = draft_text.page_name(state.url_pattern, headings.get(state.url_pattern, ""), title)
            if name:
                self.names[state.url_pattern] = name

    @staticmethod
    def list_of(run: RunResult, t) -> tuple[str, str]:
        state = run.states.get(t.from_fp)
        return (state.url_pattern if state else "", draft_text.list_name(t))

    def page(self, run: RunResult, fp: str) -> str:
        state = run.states.get(fp)
        if not state:
            return "unknown page"
        return self.names.get(state.url_pattern) or human_page_label(state.url_pattern)

    def opened(self, run: RunResult, fp: str) -> str:
        """A name for the page a step opens, "" when its URL names it."""
        state = run.states.get(fp)
        return self.names.get(state.url_pattern, "") if state else ""


def _empty_cart_sentences(run: RunResult, paths: dict | None) -> dict[str, str]:
    """persona -> what a replay read about an empty cart in a new session: any replay of the run, but only what it read
    before its first state-changing step. A control is no sentence (a button may say anything)."""
    found: dict[str, str] = {}
    persona_of = {str(f.id): f.persona for f in run.flows}
    entries = list(((paths or {}).get("flows") or {}).items())
    entries += [(None, e) for e in (paths or {}).get("stitched") or []]
    for flow_id, entry in entries:
        path = paths_module.resolve(run, entry.get("path") or [])
        readings = entry.get("observed") or []
        if not path or len(readings) != len(path):
            continue
        first = next((i for i, t in enumerate(path) if paths_module.changing(t)), None)
        lines = [line for seen in readings[:None if first is None else first + 1] for line in seen.get("before") or []]
        if first is None:
            lines += readings[-1].get("after") or []
        persona = persona_of.get(flow_id) if flow_id else entry.get("persona") or "default"
        said = next((text for kind, text in lines if kind != "control" and _EMPTY_CART.search(text)), "")
        if said and persona:
            found.setdefault(persona, said)
    return found


def _empty_cart_control(run: RunResult, fp: str) -> str:
    """The name of a cart control that says it is empty, on the recorded state; "" when the record shows none."""
    state = run.states.get(fp)
    for c in (state.candidates if state else []):
        if _EMPTY_CART.search(c.label or ""):
            return c.label
    return ""


def _reference(run: RunResult, persona: str, name: str) -> str:
    """Where a filled value comes from, by name only: the config's credentials, never the value."""
    for p in (run.config.get("personas") or []):
        if p.get("name") == persona and name in (p.get("credentials") or {}):
            return f"`personas.{persona}.credentials.{name}` from the config"
    if name in (run.config.get("credentials") or {}):
        return f"`credentials.{name}` from the config"
    return ""


def _value_hint(name: str) -> str:
    words = draft_text.field_words(name)
    if "zip" in words or "postal" in words or "postcode" in words:
        return "any valid postal code"
    if "email" in words.replace("e mail", "email"):
        return "any valid email address"
    return "any text"


def _test_data(run: RunResult, persona: str, steps) -> list[tuple[str, str]]:
    seen: dict[str, str] = {}
    for t in steps:
        for name in t.form_fields:
            seen.setdefault(draft_text.field_words(name), _reference(run, persona, name) or _value_hint(name))
    return list(seen.items())


def _preconditions(run: RunResult, one: _One, shown: _Shown) -> list[str]:
    split = one.split
    persona = split.flow.persona
    lines = [f"A new browser session at {run.start_url} (nothing added or changed before)."]
    if split.prefix:
        references = [_reference(run, persona, n) for t in split.prefix for n in t.form_fields]
        references = [r for r in dict.fromkeys(references) if r]
        steps = "; ".join(draft_text.step_text(t) for t in split.prefix)
        if references:
            lines.append(f"Signed in with {' and '.join(references)}. Before step 1: {steps}.")
        else:
            lines.append(f"Before step 1: {steps}.")
    empty = _empty_cart_control(run, split.remainder[0].from_fp)
    said = shown.empty_cart.get(persona, "")
    if empty:
        lines.append(f'Cart: empty (the cart control reads "{empty}").')
    elif _uses_cart(split):                                # a draft that needs to know says so either way
        lines.append(f'Cart: empty (a new session\'s cart page reads "{said}").' if said else "Cart state not recorded.")
    return lines


def _uses_cart(split: FlowSplit) -> bool:
    return any(t.risk.value == "mutating" and (_ADDS_TO_CART.search(t.action_label) or _BUYS.search(t.action_label))
               for t in split.prefix + split.remainder)


def _structural(run: RunResult, split: FlowSplit, shown: _Shown) -> tuple[str, str]:
    end_state = run.states.get(split.flow.end_state_fp)
    end_page = shown.page(run, split.flow.end_state_fp)
    check = f'Reaches "{end_page}" — {end_state.url_pattern}' if end_state else f'Reaches "{end_page}".'
    return end_page, check


REJECTED_NOTE = ": rejected by the server"


def _rejected(split: FlowSplit) -> bool:
    """The last state-changing step of the path was refused: whatever the step is called, the thing was not done."""
    changing = [t for t in split.prefix + split.remainder if t.risk.value == "mutating"]
    return bool(changing) and changing[-1].outcome == "rejected"


def _title_of(run: RunResult, one: _One, shown: _Shown) -> str:
    step = one.title_step
    if _rejected(one.split):
        words, preposition = draft_text.title_parts(step, shown.page(run, step.from_fp))
        return draft_text.title_text(words, preposition, shown.page(run, step.from_fp)) + REJECTED_NOTE
    if _BUYS.search(step.action_label) and any(t.risk.value == "mutating" and _ADDS_TO_CART.search(t.action_label)
                                               for t in one.split.prefix + one.split.remainder):
        return BUY_TITLE                                   # the same scenario has the same title, walked or stitched
    page = shown.page(run, step.from_fp)
    words, preposition = draft_text.title_parts(step, page)
    if (words in draft_text.CHECKOUT_PHRASES and _empty_cart_control(run, one.split.remainder[0].from_fp)
            and not any(_ADDS.search(t.action_label) for t in one.split.prefix + one.split.remainder)):
        words += " with an empty cart"
    return draft_text.title_text(words, preposition, page)


def _compact(steps) -> str:
    return " → ".join(draft_text.short_name(t) for t in steps)


def _others_than(written: str, paths: list[str]) -> list[str]:
    """The other paths that do not read the same as the written one, each once. What tells two such flows apart is
    something the words do not show (a dropped step, a prefilled value): their keys stay on the draft."""
    return [p for p in dict.fromkeys(paths) if p != written]


def _sorts(t) -> bool:
    return draft_text.is_select(t) and "sort" in f"{draft_text.list_name(t)} {draft_text.meta(t).get('dataTest', '')}".lower()


def _with_observed(run: RunResult, case: DraftCase, one: _One, replayed: bool, shown: _Shown) -> None:
    if not replayed:
        return
    path = one.split.prefix + one.split.remainder
    if one.readings is None:
        case.observed = [NOT_REPLAYED] * len(one.split.remainder)
    else:
        sorting = [draft_text.is_select(t) and shown.list_of(run, t) in shown.reorders for t in path]
        opened = [shown.opened(run, t.to_fp) for t in path]
        case.observed = observed.path_words(one.readings, sorting, opened)[len(one.split.prefix):]
        case.required = {draft_text.field_words(n) for seen in one.readings for n in seen.get("required") or []}
        case.steps = [draft_text.step_text(t, seen.get("picture"))
                      for t, seen in zip(path, one.readings)][len(one.split.prefix):]
    if one.note:
        case.notes.append(draft_text.replay_note(one.note))


def _case(run: RunResult, members: list[_One], shown: _Shown) -> DraftCase:
    """One draft for flows of one identity: the shortest recorded path (crawl order breaks a tie) is the one written."""
    primary = min(members, key=lambda m: (_rejected(m.split), m.split.flow.by_shorter_path, m.split.flow.stopped_at_depth,
                                          len(m.split.remainder), m.readings is None))
    others = [m for m in members if m is not primary]
    shared = 0
    paths = [[draft_text.short_name(t) for t in m.split.remainder] for m in members]
    while all(len(p) > shared + 1 and p[shared] == paths[0][shared] for p in paths):
        shared += 1
    end_page, check = _structural(run, primary.split, shown)
    case = DraftCase(
        key=primary.key,
        title=_title_of(run, primary, shown),
        identity=primary.identity,
        end_page=end_page,
        steps=[draft_text.step_text(t) for t in primary.split.remainder],
        structural_check=check,
        flow_id=primary.split.flow.id,
        keys=[primary.key] + [m.key for m in others],
        flow_ids=[primary.split.flow.id] + [m.split.flow.id for m in others],
        preconditions=_preconditions(run, primary, shown),
        test_data=_test_data(run, primary.split.flow.persona, primary.split.remainder),
        other_paths=_others_than(_compact(primary.split.remainder[shared:]),
                                 [_compact(m.split.remainder[shared:]) for m in others]),
        split=primary.split,
    )
    if primary.split.flow.stopped_at_depth:
        case.notes.append(f"The recorded flow {STOPS_AT_DEPTH}: nothing after the last step was explored.")
    return case


def _select_group(one: _One):
    """What makes two drafts variants of one select: same page, same list, same steps before it, same persona."""
    step = one.title_step
    if not draft_text.is_select(step) or not draft_text.option_text(step) or step is not one.split.remainder[-1]:
        return None
    return (one.split.flow.persona, step.from_fp, draft_text.list_name(step),
            tuple(t.action_norm_signature for t in one.split.remainder[:-1]))


def _merge_variants(run: RunResult, cases: list[tuple[DraftCase, _One]], shown: _Shown) -> list[DraftCase]:
    groups: dict = {}
    for case, one in cases:
        group = _select_group(one)
        groups.setdefault(group if group is not None else ("single", id(case)), []).append((case, one))
    merged = []
    for members in groups.values():
        case, one = members[0]
        if len(members) == 1:
            merged.append(case)
            continue
        step = one.title_step
        page = shown.page(run, step.from_fp)
        sorts = _sorts(step)
        reorders = shown.list_of(run, step) in shown.reorders
        case.title = (f"Sort the {draft_text.page_words(page)}" if sorts else
                      f'Choose an option in the "{draft_text.list_name(step)}" list on the {draft_text.page_words(page)}')
        case.steps = case.steps[:-1] + [f'In the list labelled "{draft_text.list_name(step)}", choose each option of '
                                        "the table below, one run per option"]
        case.variants = [Variant(option=draft_text.option_text(o.title_step),
                                 value=draft_text.meta(o.title_step).get("selectValue", ""), key=c.key,
                                 order=observed.order_words(o.readings[-1]) if reorders and o.readings else "")
                         for c, o in members]
        for other, _ in members[1:]:
            case.keys += other.keys
            case.flow_ids += other.flow_ids
            case.other_paths += other.other_paths
        merged.append(case)
    return merged


def _make_titles_unique(cases: list[DraftCase]) -> None:
    """A second draft with a title says what sets it apart: what is done after the titled step, else what was done
    before it, then a variant number. No two titles are equal."""
    used: set[str] = set()
    for c in cases:
        title = c.title
        if title in used and c.split is not None and c.split.remainder and not c.not_performed:
            remainder = c.split.remainder
            titled = _title_step(c.split)
            tried = []
            if remainder[-1] is not titled:
                tried.append(f'{c.title}, then "{draft_text.short_name(remainder[-1])}"')
            tried += [f'{c.title}, after "{draft_text.short_name(t)}"'
                      for t in reversed(remainder[:-1]) if t is not titled and (t.risk.value == "mutating" or t.is_choice)]
            title = next((x for x in tried if x not in used), tried[0] if tried else c.title)
        n, base = 1, title
        while title in used:
            n += 1
            title = f"{base} (variant {n})"
        used.add(title)
        c.title = title


def _confirmed(run: RunResult, split: FlowSplit, entry: dict | None) -> tuple[FlowSplit, list | None, str]:
    """The split written by its confirmed path (the recorded one stays when there is none), the readings, a note."""
    if not entry:
        return split, None, ""
    path = paths_module.resolve(run, entry.get("path") or [])
    n = len(split.prefix)
    if (not path or len(path) <= n or len(entry.get("observed") or []) != len(path)
            or [t.action_norm_signature for t in path[:n]] != [t.action_norm_signature for t in split.prefix]):
        return split, None, entry.get("note", "") or ""
    note = entry.get("note", "")
    if entry.get("status") == "shortened":
        note = f"shortest confirmed path ({len(split.remainder)} steps recorded)"
    return (FlowSplit(flow=split.flow, prefix=split.prefix, remainder=path[n:], test_worthy=True),
            entry["observed"], note)


def _stitched_cases(run: RunResult, prefix: list, doc: dict, shown: _Shown) -> list[DraftCase]:
    """Drafts of the confirmed stitched paths: the same actions in the same order to the same page with the same item
    are one draft, written with the shortest path."""
    masker = getattr(run, "masker", None)
    groups: dict = {}
    n = len(prefix)
    for number, entry in enumerate(doc.get("stitched") or [], 1):
        path = paths_module.resolve(run, entry.get("path") or [])
        if (entry.get("status") != "confirmed" or not path or len(path) <= n
                or [t.action_norm_signature for t in path[:n]] != [t.action_norm_signature for t in prefix]):
            continue
        flow = Flow(id=-number, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=path,
                    end_state_fp=path[-1].to_fp, persona=entry.get("persona") or "default")
        split = FlowSplit(flow=flow, prefix=prefix, remainder=path[n:], test_worthy=True)
        one = _One(split=split, identity=flow_identity(flow, run.states, masker),
                   key=flow_key(flow, run.states, masker), title_step=_title_step(split), readings=entry.get("observed"))
        end = run.states.get(flow.end_state_fp)
        deeds = tuple(paths_module.words(t) for t in split.remainder if t.risk.value == "mutating")
        groups.setdefault((flow.persona, deeds, end.url_pattern if end else "", entry.get("item", "")), []).append(one)
    cases = []
    for (_persona, deeds, _end, item), members in groups.items():
        primary = min(members, key=lambda m: len(m.split.remainder))
        case = _case(run, [primary], shown)
        others = [m for m in members if m is not primary]
        case.keys += [m.key for m in others]
        case.flow_ids += [m.split.flow.id for m in others]
        case.other_paths = _others_than(_compact(primary.split.remainder),
                                        [_compact(m.split.remainder) for m in others])
        if not _rejected(primary.split):                    # a refused purchase keeps the title that says so
            case.title = BUY_TITLE if _BUYS.search(deeds[-1]) else f"{case.title} with an item in the cart"
        case.notes.append(f'Composed from recorded steps and confirmed by replay on {str(doc.get("at", ""))[:10]}: '
                          f'"{item}" was seen on the way. Not compared with a TCMS export.')
        case.notes.append(f"Note: {paths_module.STITCH_PROVEN}.")
        _with_observed(run, case, primary, True, shown)
        cases.append(case)
    return cases


def build_drafts(splits: list[FlowSplit], run: RunResult, paths: dict | None = None) -> list[DraftCase]:
    """Drafts in the order of the first flow each one covers, stitched ones after them. `paths`: the run's
    `paths.json` (paths.load), None when nothing was replayed."""
    groups: dict = {}
    shown = _Shown(run, paths)
    for s in splits:
        if not s.test_worthy:
            continue
        masker = getattr(run, "masker", None)
        identity = flow_identity(s.flow, run.states, masker)
        key = flow_key(s.flow, run.states, masker)          # the recorded flow's, whatever path is written
        split, readings, note = _confirmed(run, s, ((paths or {}).get("flows") or {}).get(str(s.flow.id)))
        groups.setdefault(identity, []).append(
            _One(split=split, identity=identity, key=key, title_step=_title_step(split), readings=readings, note=note))
    cases = []
    for members in groups.values():
        case = _case(run, members, shown)
        primary = next(m for m in members if m.split is case.split)
        _with_observed(run, case, primary, paths is not None, shown)
        cases.append((case, primary))
    drafts = _merge_variants(run, cases, shown)
    if paths is not None and splits:
        drafts += _stitched_cases(run, splits[0].prefix, paths, shown)
    _make_titles_unique(drafts)
    return drafts


# -------------------------------------------------------------------- drafts that end at a control FlowScout did not use
HAND = "**Not performed by FlowScout: do it by hand on a test environment.**"
WITHHELD = "a control withheld for safety"
BLOCKED = "FlowScout pressed it, the request was blocked: finish by hand on a test environment"
MONEY_NOTE = "This may charge real money."
_MONEY = re.compile(r"[$€£₴]\s?\d|\d\s?(?:[$€£₴]|(?:usd|eur|грн)\b)", re.I)


def _page_path(run: RunResult, fp: str) -> str:
    """The page of a state without its query: `/login?next=...` is the same form as `/login`."""
    state = run.states.get(fp)
    return urlsplit(state.url_pattern).path.rstrip("/") if state else ""


def _control_of(meta: dict) -> tuple:
    return (meta.get("tag", ""), meta.get("type", ""), meta.get("formKind", ""))


def _withheld_submits(run: RunResult) -> dict:
    """{(page path, norm_signature): (candidate, [state fps])} for every button that would send a form and was never
    pressed because `allow_mutating` is false: a form that does not say method=get, or a form-like block a script
    sends. Not a choice in a form, and not a control outside any form that only a keyword names."""
    if mutating_of(run)[0]:
        return {}
    pressed = {(_page_path(run, t.from_fp), t.action_norm_signature, _control_of(draft_text.meta(t)))
               for f in run.flows for t in f.transitions}
    found: dict = {}
    for fp, state in run.states.items():
        for c in state.candidates:
            m = json.loads(c.selector) if c.selector else {}
            if (c.risk.value != "mutating" or c.is_choice or m.get("tag") not in ("button", "input")
                    or not m.get("inForm") or m.get("formKind") not in ("post", "loose")):
                continue
            page = _page_path(run, fp)
            if (page, c.norm_signature, _control_of(m)) in pressed:
                continue
            found.setdefault((page, c.norm_signature), (c, []))[1].append(fp)
    return found


def _shortest_path(run: RunResult, states: list) -> tuple[list, Flow | None]:
    """(steps, the flow they are from) of the shortest recorded way to one of `states`; ([], None) when none is."""
    best: tuple | None = None
    for f in run.flows:
        if f.transitions and f.transitions[0].from_fp in states:
            return [], f
        for i, t in enumerate(f.transitions):
            if t.to_fp in states and (best is None or i + 1 < len(best[0])):
                best = (f.transitions[:i + 1], f)
                break
    return best if best else ([], None)


def _end_case(run: RunResult, shown: _Shown, prefix: list, path: list, flow: Flow, control: str, *,
              title: str, last_step: str, why: str) -> DraftCase:
    """The draft of `path`, then a step nothing performs. `control` is what tells two such drafts of one path apart."""
    masker = getattr(run, "masker", None)
    end = path[-1].to_fp if path else flow.transitions[0].from_fp
    walked = Flow(id=flow.id, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=list(path),
                  end_state_fp=end, persona=flow.persona)
    n = len(prefix)
    shares = [t.action_norm_signature for t in path[:n]] == [t.action_norm_signature for t in prefix]
    split = FlowSplit(flow=walked, prefix=prefix if shares else [], remainder=path[n:] if shares else list(path),
                      test_worthy=True)
    identity = flow_identity(walked, run.states, masker) if path else "start"
    key = f"{identity}~{hashlib.sha256(control.encode('utf-8')).hexdigest()[:6]}"
    state = run.states.get(end)
    page = shown.page(run, end)
    one = _One(split=split, identity=identity, key=key, title_step=None)
    preconditions = (_preconditions(run, one, shown) if split.remainder
                     else [f"A new browser session at {run.start_url} (nothing added or changed before)."])
    return DraftCase(
        key=key, title=f"{title} (not performed)", identity=identity, end_page=page,
        steps=[draft_text.step_text(t) for t in split.remainder] + [f"{last_step} {HAND}"],
        structural_check=f'Reaches "{page}" — {state.url_pattern}' if state else f'Reaches "{page}".',
        flow_id=flow.id, keys=[key], flow_ids=[flow.id], preconditions=preconditions,
        test_data=_test_data(run, flow.persona, split.remainder), split=split, not_performed=why)


def _filled_on(run: RunResult, states: list, target: str) -> list:
    """(steps up to and including it, flow) of every recorded press that filled the form on one of `states`."""
    found = []
    for f in run.flows:
        for i, t in enumerate(f.transitions):
            theirs = draft_text.meta(t).get("formTarget", "")
            if t.form_fields and t.from_fp in states and (not target or not theirs or theirs == target):
                found.append((f.transitions[:i + 1], f))
                break
    return found


def _form_labels(state, target: str) -> list[str]:
    """The labels of the fields to type or choose in the form that sends to `target`, from the state's recorded fields.
    [] when the run recorded none, or the page does not tell which form is meant."""
    found = [f for f in (state.fields or []) if f.get("form")]
    if target:
        found = [f for f in found if f.get("form_target") == target]
    if len({f["form"] for f in found}) != 1:
        return []
    return list(dict.fromkeys(f["label"] for f in found if f.get("label") and f.get("type") not in ("checkbox", "radio")))


def add_end_drafts(run: RunResult, cases: list[DraftCase], prefix: list, paths: dict | None = None) -> list[DraftCase]:
    """`cases` and the drafts that end where FlowScout stopped. A recorded flow that filled the form gets the extra
    step, and the choices of one form are one draft; a form nobody filled is written by the shortest way to its page,
    with no field names invented. Controls of one page whose labels carry an amount are one draft."""
    shown = _Shown(run, paths)
    masker = getattr(run, "masker", None)
    added: list[DraftCase] = []
    absorbed: set[int] = set()
    money: dict[str, list] = {}
    for (page_path, signature), (c, states) in _withheld_submits(run).items():
        if _MONEY.search(c.label):
            money.setdefault(page_path, []).append((signature, c, states))
            continue
        target = json.loads(c.selector).get("formTarget", "")
        filled = _filled_on(run, states, target)
        path, flow = min(filled, key=lambda x: len(x[0])) if filled else _shortest_path(run, states)
        if flow is None:
            continue
        page = shown.page(run, states[0])
        click = f'Click "{c.label}".' if filled else f'Fill in the form and click "{c.label}".'
        labels = [] if filled else _form_labels(run.states[states[0]], target)
        if labels:
            click = f'Fill in {", ".join(chr(34) + x + chr(34) for x in labels)} and click "{c.label}".'
        case = _end_case(run, shown, prefix, path, flow, f"{page_path}|{signature}",
                         title=f"{c.label} on the {draft_text.page_words(page)}", last_step=click, why=WITHHELD)
        if not filled and not labels:
            case.notes.append("The run records no field names for a form that was never sent: fill in what it asks for.")
        same = [(p, f) for p, f in filled
                if [t.action_norm_signature for t in p[:-1]] == [t.action_norm_signature for t in path[:-1]]]
        if len({p[-1].action_norm_signature for p, _ in same}) > 1:
            case.choices = [(draft_text.short_name(p[-1]), flow_key(f, run.states, masker)) for p, f in same]
            fields = ", ".join(draft_text.field_words(n) for n in path[-1].form_fields)
            case.steps[-2] = f"Fill in {fields}, then make one choice of the table below, one run per choice"
        left = [o.label for o in run.states[states[0]].candidates if o.is_choice and o.risk.value == "mutating"
                and json.loads(o.selector or "{}").get("formTarget", "") == target]
        if filled and left:
            case.notes.append(f"Also in this form and never chosen (withheld for safety): {', '.join(left)}.")
        for p, f in same:
            absorbed.add(f.id)
            key = flow_key(f, run.states, masker)
            if key not in case.keys:
                case.keys.append(key)
        added.append(case)
    for page_path, group in money.items():
        states = [fp for _, _, s in group for fp in s]
        path, flow = _shortest_path(run, states)
        if flow is None:
            continue
        page = shown.page(run, states[0])
        case = _end_case(run, shown, prefix, path, flow, f"{page_path}|money",
                         title=f"Pay on the {draft_text.page_words(page)}",
                         last_step="Click one of the buttons in the table below, one run per button.", why=WITHHELD)
        case.choices = [(c.label, f"{case.identity}~{hashlib.sha256(f'{page_path}|{s}'.encode()).hexdigest()[:6]}")
                        for s, c, _ in group]
        case.keys += [key for _, key in case.choices]
        case.notes.append(MONEY_NOTE)
        added.append(case)
    # pressed, and the network guard stopped what the press tried to send
    stopped: dict = {}
    for f in run.flows:
        for i, t in enumerate(f.transitions):
            if t.outcome == "blocked":
                key = (_page_path(run, t.from_fp), t.action_norm_signature)
                if key not in stopped or i < len(stopped[key][0]) - 1:
                    stopped[key] = (f.transitions[:i + 1], f)
                break
    for (page_path, signature), (path, flow) in stopped.items():
        press = path[-1]
        case = _end_case(run, shown, prefix, path[:-1], flow, f"{page_path}|{signature}",
                         title=f"{draft_text.short_name(press)} on the "
                               f"{draft_text.page_words(shown.page(run, press.from_fp))}",
                         last_step=f"{draft_text.step_text(press)}.", why=BLOCKED)
        case.notes.append(BLOCKED + ".")
        for c in cases:                       # a draft that walks the same press would read as if it had worked
            if c.split and any(t.action_norm_signature == signature and _page_path(run, t.from_fp) == page_path
                               and t.outcome == "blocked" for t in c.split.remainder):
                absorbed.update(c.flow_ids)
                case.keys += [k for k in c.keys if k not in case.keys]
        added.append(case)
    kept = [c for c in cases if not (c.flow_ids and set(c.flow_ids) <= absorbed)]
    out = kept + added
    _make_titles_unique(out)
    return out


def _keys_line(c: DraftCase) -> str:
    if c.not_performed:
        return (f"**Key{'s' if len(c.keys) > 1 else ''}:** {', '.join(f'`{k}`' for k in c.keys)} — ends at "
                f"{'a control withheld for safety' if c.not_performed == WITHHELD else 'a blocked request'}; a key "
                "with `~` cannot be linked to a test case yet.")
    keys = ", ".join(f"`{k}`" for k in c.keys or [c.key])
    identity = (f"`flowscout confirm --identity {c.identity} --tcms-id ...`" if len(c.keys) <= 1 or not c.variants
                else "`flowscout confirm --identity <the part of a key before the dot> --tcms-id ...`")
    return (f"**Flow key{'s' if len(c.keys) > 1 else ''}:** {keys} — the part before the dot is the identity: "
            f"{identity}")


def render_markdown(cases: list[DraftCase], run: RunResult, order_note: str = "",
                    order_warnings: list[str] | None = None) -> str:
    lines = [f"# Test case drafts — {run.project}", "", f"Source: FlowScout run, `{run.start_url}`.", ""]
    if order_note:
        lines += [f"**Order:** {order_note}.", ""]
        lines += [f"_Traffic file warning: {w}_" for w in order_warnings or []] + ([""] if order_warnings else [])

    if not cases:
        lines.append("_No flows in this batch reach a state-changing action worth its own test case._")
        return "\n".join(lines)

    for c in cases:
        lines += [f"## {c.title}", "", _keys_line(c), "", *([c.production, ""] if c.production else []),
                  "**Preconditions**", "", *[f"- {p}" for p in c.preconditions], ""]
        if c.test_data:
            if c.observed:
                lines += ["**Test data**", "", "| Field | Value | Required |", "|-------|-------|----------|",
                          *[f"| {name} | {value} | {'yes' if name in c.required else NOT_RECORDED} |"
                            for name, value in c.test_data], ""]
            else:
                lines += ["**Test data**", "", "| Field | Value |", "|-------|-------|",
                          *[f"| {name} | {value} |" for name, value in c.test_data], ""]
        if c.observed:
            lines += ["| # | Step | Observed (replay; not a check) | Expected result |",
                      "|---|------|--------------------------------|------------------|"]
            seen = c.observed[:len(c.steps)]
            for i, (step, saw) in enumerate(zip(c.steps, seen), start=1):
                lines.append(f"| {i} | {step} | {'see the table below' if c.variants and i == len(c.steps) else saw} "
                             "| _(fill in)_ |")
        else:
            lines += ["| # | Step | Expected result |", "|---|------|------------------|"]
            for i, step in enumerate(c.steps, start=1):
                lines.append(f"| {i} | {step} | _(fill in)_ |")
        lines.append("")
        if c.choices:
            lines += ["| Choice | Expected result |", "|--------|------------------|",
                      *[f"| {what} | _(fill in)_ |" for what, _ in c.choices], ""]
        if c.variants:
            if any(v.order for v in c.variants):            # an option changed the order: say it for each
                lines += ["| Option | Observed order of the items | Expected result |",
                          "|--------|------------------------------|------------------|",
                          *[f"| {v.option} | {v.order or NOT_RECORDED} | _(fill in)_ |" for v in c.variants], ""]
            else:
                lines += ["| Option | Expected result |", "|--------|------------------|",
                          *[f"| {v.option} | _(fill in)_ |" for v in c.variants], ""]
        if c.notes:
            lines += [f"_{note}_" for note in c.notes] + [""]
        if c.other_paths:
            lines += [f"**Other paths to the same result ({len(c.other_paths)}):** " + " | ".join(c.other_paths), ""]
        lines += [f"**Structural check (observed, not a behavioral assertion):** {c.structural_check}", ""]
    return "\n".join(lines)
