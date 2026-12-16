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

from collections import defaultdict

from .models import MAX_STATES_SKIP, FlowStatus

SUMMARY_CUT = 200      # project_state.observations() cuts last_seen_summary here


def limit_of_reason(reason: str) -> str:
    """The limit a skipped candidate's reason names, "" when the reason is not a limit."""
    if reason == "breadth limit exceeded":
        return "max_breadth_per_state"
    if reason == "max_depth limit reached":
        return "max_depth"
    if reason == MAX_STATES_SKIP:
        return "max_states"
    if reason.startswith("excursion depth limit reached"):
        return "excursion_max_depth"
    if reason.startswith("choice group sampled"):
        return "choice_group_limit"
    if reason.startswith("action-repeat cap reached"):
        return "max_action_repeat"
    return ""


def steps_of(rec) -> tuple[list[str], bool]:
    """(the record's steps, whether they are the whole path). A record without `steps` falls back to its summary."""
    if getattr(rec, "steps", None):
        return list(rec.steps), True
    summary = rec.last_seen_summary or ""
    return ([s for s in summary.split(" > ") if s], len(summary) < SUMMARY_CUT)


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
