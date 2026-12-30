"""Was a baseline flow absent from a run because the run did not get there, or because it is gone? (Dec 2026)

A flow that a limit kept the crawler from walking proves nothing by its absence, whichever limit it was:
`max_breadth_per_state`, `max_depth`, `max_flows`, `max_states` (and the smaller ones: the excursion depth, the sampling
of a long choice group, the repeat cap). The run recorded what it withheld and why (`skipped_candidates`), and what it
did (the transitions of its flows), so this is decided from those and never guessed:

walk the baseline flow's steps along what the run did. The run's flows start from some pages; a step whose (page,
action label) is an edge the run took moves the walk to the page it led to; the first step that is not such an edge is
looked up among what the run withheld on those pages. Withheld because of a limit: the run did not get there. Withheld
for another reason (a mutating action, covered, an excluded pattern), or not offered at all: it is gone, or at least
not for a limit to explain.

Pages are url patterns, so the variants of one page count as one. The steps are the record's own (`FlowRecord.steps`);
a record written before they were kept has only its summary, cut at 200 characters, and is walked as far as that goes."""
from __future__ import annotations

import json
from collections import defaultdict
from urllib.parse import urlsplit

from .actions import describe_action
from .defaults import mutating_of
from .models import MAX_FLOWS_SKIP, MAX_STATES_SKIP, FlowStatus, Risk

SUMMARY_CUT = 200      # project_state.observations() cuts last_seen_summary here


def limit_of_reason(reason: str) -> str:
    """The limit a skipped candidate's reason names, "" when the reason is not a limit."""
    if reason == "breadth limit exceeded":
        return "max_breadth_per_state"
    if reason == "max_depth limit reached":
        return "max_depth"
    if reason == MAX_STATES_SKIP:
        return "max_states"
    if reason == MAX_FLOWS_SKIP:
        return "max_flows"
    if reason.startswith("excursion depth limit reached"):
        return "excursion_max_depth"
    if reason.startswith("choice group sampled"):
        return "choice_group_limit"
    if reason.startswith("action-repeat cap reached"):
        return "max_action_repeat"
    return ""


def never_pressed(run) -> list[dict]:
    """Submit and state-changing controls that were offered, never pressed anywhere in the run, and that a limit
    explains: [{"control", "page", "limits"}], one per normalized action. A control safety withholds (destructive, or
    state-changing with allow_mutating off) is not here: the safety register lists it. A choice is not a button."""
    said: list[tuple[str, str, str]] = [(s.get("state_fp"), s.get("label", ""), limit_of_reason(s.get("reason", "")))
                                        for s in getattr(run, "skipped_candidates", ())]
    said += [(s.get("state_fp"), s.get("label", ""), _second_pass_limit(s.get("reason", "")))
             for s in (getattr(run, "second_pass", None) or {}).get("left", [])]
    if not any(limit for _fp, _label, limit in said):
        return []                           # no limit withheld anything
    pressed = {t.action_norm_signature for f in run.flows for t in f.transitions}
    offered: dict = {}                      # (page, label) -> the candidate
    for fp, state in run.states.items():
        for c in state.candidates:
            meta = json.loads(c.selector)
            offered.setdefault((fp, describe_action(meta, None)), (c, meta))
    clicked = {(a.get("state_fp"), a.get("label")) for a in run.anchor_clicks + run.password_reveals + run.menu_seen}
    found: dict = {}
    for fp, label, limit in said:
        if not limit or (fp, label) not in offered or (fp, label) in clicked:
            continue
        c, meta = offered[(fp, label)]
        if c.is_choice or c.norm_signature in pressed or c.risk == Risk.DESTRUCTIVE:
            continue
        if c.risk == Risk.MUTATING and not mutating_of(run)[0]:
            continue
        if not meta.get("submits") and (c.risk != Risk.MUTATING or _is_navigation(meta)):
            continue
        entry = found.setdefault(c.norm_signature, {"control": label, "page": urlsplit(run.states[fp].url_pattern).path
                                                    or "/", "limits": []})
        if limit not in entry["limits"]:
            entry["limits"].append(limit)
    return list(found.values())


def _is_navigation(meta: dict) -> bool:
    """A link to an address goes somewhere; that its words read as state-changing (an advertisement's "Buy two ...")
    does not make it a control of the application."""
    href = (meta.get("href") or "").strip()
    return meta.get("tag") == "a" and bool(href) and not href.startswith(("#", "javascript:"))


def _second_pass_limit(reason: str) -> str:
    for start, limit in (("depth:", "max_depth"), ("budget: max_flows", "max_flows"), ("budget: max_states", "max_states"),
                         ("repeat cap", "max_action_repeat")):
        if reason.startswith(start):
            return limit
    return ""


def steps_of(rec) -> tuple[list[str], bool]:
    """(the record's steps, whether they are the whole path). A record without `steps` falls back to its summary."""
    if getattr(rec, "steps", None):
        return list(rec.steps), True
    summary = rec.last_seen_summary or ""
    return ([s for s in summary.split(" > ") if s], len(summary) < SUMMARY_CUT)


def _failures(run) -> list[tuple[list[str], str, str]]:
    """(path up to the step that raised, the state it was tried on, what it said) of every failed step of the run. A run
    saved before `failed_steps` has only its flows, where the error sits on the last step."""
    recorded = [(f["path"], f["state_fp"], f.get("detail", "")) for f in getattr(run, "failed_steps", ())]
    if recorded:
        return recorded
    return [([s.action_label for s in flow.transitions[:i + 1]], t.from_fp, t.detail or "")
            for flow in run.flows for i, t in enumerate(flow.transitions) if getattr(t, "outcome", "") == "error"]


def failed_step(rec, run) -> str:
    """"<step>: <error>" when `run` tried the path of the baseline flow `rec` and a step of it raised, "" otherwise.
    Such a flow was not shown to be gone, changed or out of a limit's reach: it was not walked. "" as well when
    another flow of this run walked the whole recorded path without an error."""
    steps, whole = steps_of(rec)
    failures = _failures(run)
    if not steps or not failures:
        return ""
    if whole and any([t.action_label for t in f.transitions[:len(steps)]] == steps
                     and all(t.outcome != "error" for t in f.transitions[:len(steps)]) for f in run.flows):
        return ""

    def said(label, detail):
        return f"{label}: {(detail.splitlines() or [''])[0][:200]}"

    for path, _fp, detail in failures:             # this very path
        if path == steps[:len(path)]:
            return said(path[-1], detail)
    page_of = {fp: st.url_pattern for fp, st in run.states.items()}
    taken: dict = defaultdict(set)
    pages: set = set()
    for flow in run.flows:
        for i, t in enumerate(flow.transitions):
            if t.from_fp in page_of:
                if i == 0:
                    pages.add(page_of[t.from_fp])
                if t.to_fp in page_of:
                    taken[(page_of[t.from_fp], t.action_label)].add(page_of[t.to_fp])
    for label in steps:                            # else: the first step the run never got past, tried there and failed
        led_to = {to for page in pages for to in taken.get((page, label), ())}
        if not led_to:
            for path, fp, detail in failures:
                if path[-1] == label and page_of.get(fp) in pages:
                    return said(label, detail)
            return ""
        pages = led_to
    return ""


def limit_that_withheld(rec, run) -> str:
    """The limit that kept `run` from walking the baseline flow `rec`, "" when no recorded limit explains it."""
    steps, whole = steps_of(rec)
    if not steps:
        return ""
    page_of = {fp: st.url_pattern for fp, st in run.states.items()}
    taken: dict = defaultdict(set)         # (page, label) -> pages it led to
    starts: set = set()
    for flow in run.flows:
        for i, t in enumerate(flow.transitions):
            page = page_of.get(t.from_fp)
            if page is None:
                continue
            if i == 0:
                starts.add(page)
            taken[(page, t.action_label)].add(page_of.get(t.to_fp))
    withheld: dict = defaultdict(set)      # (page, label) -> the reasons
    for s in getattr(run, "skipped_candidates", ()):
        page = page_of.get(s.get("state_fp"))
        if page is not None:
            withheld[(page, s.get("label", ""))].add(s.get("reason", ""))
    pages = starts
    for label in steps:
        led_to = {to for page in pages for to in taken.get((page, label), ()) if to is not None}
        if led_to:
            pages = led_to
            continue
        for page in sorted(pages):
            for reason in sorted(withheld.get((page, label), ())):
                limit = limit_of_reason(reason)
                if limit:
                    return limit
        return ""
    # Every step was taken: the flow itself was walked, but a limit may have ended it there. The run recorded such a
    # flow as BLOCKED with the reason (a flow that reached its end properly would be UNIQUE, and not absent).
    if whole:
        for flow in run.flows:
            if flow.status == FlowStatus.BLOCKED and [t.action_label for t in flow.transitions] == steps:
                limit = limit_of_block(flow.dedup_reason or "")
                if limit:
                    return limit
    return ""


def limit_of_block(reason: str) -> str:
    """The limit a BLOCKED flow's recorded reason names ("" for a block that is not a limit: a challenge page, an
    error, a risk policy)."""
    if reason.startswith("Truncated: max_depth limit reached"):
        return "max_depth"
    if reason.startswith("Truncated: max_states limit reached"):
        return "max_states"
    if reason.startswith("Truncated: excursion depth limit reached"):
        return "excursion_max_depth"
    return ""


LOCALE_LIMIT = "outside the primary locale, checked not crawled:"


def is_locale_limit(limit: str) -> bool:
    return limit.startswith(LOCALE_LIMIT)


def why_not_reached(rec, run) -> str:
    """What to say a baseline flow was not reached because of: the limit its own path stopped at, else the budget
    that cut the whole walk (max_flows / max_states), else "" -- it is missing. A record whose end page is in a locale
    other than the primary one is not missing either: the locale check covers that locale, the crawl does not go there."""
    from .locales import out_of_primary
    other = out_of_primary(getattr(rec, "end_url_pattern", ""), run)
    if other:
        return f"{LOCALE_LIMIT} {other}"
    return limit_that_withheld(rec, run) or " and ".join(run.budget_stops())
