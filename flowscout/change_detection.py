"""Longitudinal change detection: did this crawl look different from the
last one FlowScout ran against this project?

Built directly on M3.5's persistent identity + project state. Compares
this run's flows against the *previous* state.json contents (must be
called before project_state.record_run() overwrites it) and classifies
every identity as new / changed / missing / unchanged relative to last
time.

Deliberately does not treat "missing" as "broken". FlowScout doesn't
guess whether an absent flow means the feature was removed, a real
regression, or just crawl variance -- and that last one is a measured,
real risk, not a hypothetical: on this project's own Site B crawls,
three back-to-back re-crawls of an *unchanged* target produced different
state/flow counts each time (network timing affecting occlusion
detection, and breadth-budget competition from a repeated header nav --
see ROADMAP.md). A saucedemo re-crawl, by contrast, was verified
bit-for-bit identical (same 6 identities, same content hashes) across
two consecutive runs -- so how much to trust a "missing" signal
genuinely depends on the target, and the report says so rather than
presenting every target with the same confidence.

The report never says "broken" -- same principle as TCMS not_found and
as never inventing expected results: state the fact, let the operator
decide.

**"new" events linked to gap analysis (Aug 2026).** Raised directly:
a brand-new flow could be genuinely new app functionality, or a path
that was always reachable but got newly unblocked by a bug fix (in the
app, or in FlowScout's own crawler) -- this project can't tell those
apart and doesn't pretend to. But there's a real, checkable follow-up
question a "new" event alone couldn't answer before this: does this
new flow already match something in the test plan? If gap analysis
(run.flow_coverage) already marked it "covered" or "similar" this same
run, that's the honest, actionable difference between "genuinely
undocumented behavior, worth a human's attention" and "a new capability
that already has a test case waiting for it" -- the second case isn't
concerning the way an unexplained new flow is. Optional and best-effort:
`gap` is None whenever no TCMS was attached to this run at all, in
which case "new" events carry no tcms_id, same as before this existed.
"""
from __future__ import annotations

from urllib.parse import urlsplit

from . import build_info
from . import project_state as project_state_module
from .unreached import failed_step, why_not_reached
from .models import INCOMPLETE_RUN, ChangeEvent, ChangeReport, GapAnalysis, RunResult


def _domain(url: str) -> str:
    try:
        return urlsplit(url).netloc
    except Exception:
        return url


def detect_changes(run: RunResult, gap: GapAnalysis | None = None) -> ChangeReport:
    """Call BEFORE project_state.record_run(run, ...) -- needs to read
    the state as it existed prior to this run overwriting it. `gap`:
    this same run's gap analysis, if a TCMS was attached -- see the
    module docstring's "new events linked to gap analysis" note. Pass
    it in even though it means calling this *after* analyze_gaps() now,
    not before; recording project state still has to happen after both."""
    prior = project_state_module.load(run.project, project_state_module.variant_of(run.config), getattr(run, "masker", None))
    baseline = len(prior.flows) == 0
    now_build = getattr(run, "built_by", None) or build_info.describe(browser_version=getattr(run, "browser_version", ""))
    if not run.states:
        # The run never reached the application (the start page did not load): comparing it would report every flow
        # of the baseline as "missing", which says something about the run, not about the application.
        return ChangeReport(project=run.project, baseline=baseline, not_compared=(
            "this run never reached the application (no page was discovered; the start page could not be loaded, "
            "see the checkpoints), so it was not compared with the baseline and the project state was not changed"))

    locale_note = None
    run_locale, base_locale = project_state_module.locale_of_run(run).get("primary"), prior.locale.get("primary")
    if run_locale and base_locale and run_locale != base_locale:
        return ChangeReport(project=run.project, baseline=baseline, locale_mismatch=True, not_compared=(
            f'this run crawled the "{run_locale}" locale in full and the baseline was taken in "{base_locale}": '
            "its flows are another set, so the run was not compared with the baseline and the project state was not "
            "changed (set locales.primary back, or take a baseline for this locale)"))
    if prior.flows and run_locale and not base_locale:
        locale_note = (f'the baseline does not record a locale; this run crawled "{run_locale}" in full: compared as '
                       "usual, and a rebase would record the locale")
    elif prior.flows and base_locale and not run_locale:
        locale_note = (f'the baseline was taken in the "{base_locale}" locale and this run has no `locales` '
                       "configured: compared as usual, but pages of other locales may now be crawled")

    env_mismatch = None
    if prior.start_url and _domain(prior.start_url) != _domain(run.start_url):
        env_mismatch = (
            f'project state was built against "{prior.start_url}"; this run started at '
            f'"{run.start_url}" -- different environment, the comparison below may not be meaningful'
        )

    # flow_id -> tcms_id for whichever of this run's flows gap analysis
    # already found a real match for -- "gap" and "navigation" verdicts
    # correctly contribute nothing here, a "new" flow with no match is
    # exactly as unexplained as one with no gap analysis run at all.
    covered_by_flow_id: dict[int, str] = {
        fc.flow_id: fc.matched_tcms_id
        for fc in (gap.flow_coverage if gap is not None else [])
        if fc.status in ("covered", "similar") and fc.matched_tcms_id
    }

    # One flow per identity, the same one whatever the length of the crawl (project_state.representatives).
    current: dict[str, tuple[str, int, str]] = {}
    for o in project_state_module.representatives(project_state_module.observations(run)):
        current[o.identity] = (o.content_hash, o.flow_id, o.summary)

    # An identity that was an orphan and is found again is the same flow, not a new one: record_run() gives it back
    # its confirmation, and the report says so instead of listing it as "new".
    restored = [i for i in current if i in prior.orphans and i not in prior.flows]
    events: list[ChangeEvent] = []
    for ident, (chash, flow_id, summary) in current.items():
        prior_rec = prior.flows.get(ident)
        if ident in restored:
            continue
        if prior_rec is None:
            events.append(ChangeEvent(
                identity=ident, kind="new", flow_id=flow_id, summary=summary,
                tcms_id=covered_by_flow_id.get(flow_id),
            ))
        elif prior_rec.last_seen_content_hash != chash and failed_step(prior_rec, run):
            # Another path stands in only because the recorded one raised: nothing says the application changed.
            events.append(ChangeEvent(
                identity=ident, kind="failed", tcms_id=prior_rec.tcms_id, flow_id=flow_id,
                summary=prior_rec.last_seen_summary, error=failed_step(prior_rec, run),
            ))
        elif prior_rec.last_seen_content_hash != chash:
            events.append(ChangeEvent(
                identity=ident, kind="changed", tcms_id=prior_rec.tcms_id, flow_id=flow_id,
                summary=summary, previous_summary=prior_rec.last_seen_summary,
            ))
        # else: unchanged -- not reported, nothing for the operator to act on.

    stops = run.budget_stops()
    for ident, prior_rec in prior.flows.items():
        if ident not in current:
            # A walk a limit cut proves nothing by absence, as a run with embeddings off proves nothing about test
            # cases: what it did not get to is not "missing". Whichever limit it was; unreached.py decides it from
            # what the run itself recorded as withheld.
            error = failed_step(prior_rec, run)          # before any limit: a step that was tried and failed
            limit = "" if error else why_not_reached(prior_rec, run)
            events.append(ChangeEvent(
                identity=ident, kind="failed" if error else "not_reached" if limit else "missing",
                tcms_id=prior_rec.tcms_id, summary=prior_rec.last_seen_summary, limit=limit, error=error,
            ))

    events.sort(key=lambda e: (e.kind != "failed", not e.tcms_id if e.kind == "failed" else False))     # failures first
    return ChangeReport(project=run.project, baseline=baseline, environment_mismatch=env_mismatch, events=events,
                        builder_note=None if baseline else _builder_note(prior, project_state_module, now_build),
                        baseline_build_note=None if baseline else _baseline_build_note(prior, now_build),
                        awaiting_resolution=len(prior.orphans) - len(restored),
                        restored_from_orphans=len(restored), locale_note=locale_note,
                        incomplete=f"{INCOMPLETE_RUN} (the run stopped at {' and '.join(stops)})" if stops else None)


def _builder_note(prior, project_state_module, now: dict) -> str | None:
    """Said when the PREVIOUS recorded run was taken by another FlowScout than this run: the crawler's own behaviour
    changes between versions (what counts as a form, a captcha, a flow), so "changed" and "missing" can be its doing.
    "Another" is decided by the hash of the code (a commit that touches only the docs is not another), and the
    browser stack is a difference of its own. A record from before the hash is compared by commit, and says so."""
    last = prior.last_built_by
    cmp = build_info.compare(last, now)
    if not cmp.any:
        return None
    path = project_state_module.state_path(prior.project, prior.variant)
    parts = []
    if cmp.code:
        how = _how(last, now, cmp)
        parts.append(f"the previous recorded run was made by FlowScout {build_info.label(last)} and this run by "
                     f"{build_info.label(now)}{how}: the crawler itself may have changed between them, so some of "
                     f"the differences below can come from FlowScout, not from the application. To compare like "
                     f"with like, take the baseline again: remove {path} (this also removes any confirmed TCMS "
                     f"links and approvals kept in it) and crawl once.")
    if cmp.browser:
        parts.append(f"the browser differs ({build_info.browser_label(last)} before, {build_info.browser_label(now)} "
                     f"now): some of the differences below can come from the browser, not from the application or "
                     f"the crawler.")
    return " ".join(parts)


def _how(a: dict, b: dict, cmp) -> str:
    if cmp.by_commit:
        return " (an older record, compared by commit)"
    if build_info.older_record(a, b):
        return " (an older record, compared by the whole code)"
    return ""


def _baseline_build_note(prior, now: dict) -> str | None:
    """Information, not a warning: the baseline itself was taken by a FlowScout whose code is not the one running."""
    base = prior.baseline_built_by
    cmp = build_info.compare(base, now)
    if not cmp.code:
        return None
    how = _how(base, now, cmp)
    return f"the baseline was taken by FlowScout {build_info.label(base)}; this run by {build_info.label(now)}{how}."
