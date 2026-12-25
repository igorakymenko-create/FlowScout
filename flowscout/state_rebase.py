"""`flowscout state rebase --from-run DIR`: make a run the operator chose the new baseline, without losing the
operator's work.

Why it exists. The project state is cumulative: a plain re-run never replaces the baseline, and the only way to
get an honest one used to be deleting the file, which also deleted every confirmed TCMS link and approval. After
a crawler fix that is a manual job again and again.

What it does. The identities seen in the chosen run replace the old "seen" bookkeeping. A record carrying an
operator decision (a TCMS link or an approval for codegen) is NEVER dropped silently: when its identity is in the
run it is kept as it is, otherwise it becomes an ORPHAN (state.orphans), with suggestions of the flows of the run
it may now belong to. `resolve` moves it onto one of them or drops it, by the operator's explicit word.

Which run. Chosen by name, so a bad run (a slow demo, an unreachable server) can never become the baseline by
accident: take it with --no-state, read the report, then rebase from it. A run that does not finish, found no
page, or belongs to another project / variant / start_url is refused; a run narrower than the baseline (other
personas) is refused too, and narrower limits are the first line of the plan: "not seen" is not "gone".

Default is a plan: nothing is written without --apply, and --apply first copies the old file byte for byte.
"""
from __future__ import annotations

import difflib
import shutil
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

from . import project_state, unreached
from .identity import flow_identity
from .models import INCOMPLETE_RUN, FlowStatus
from .project_state import FlowRecord, Observation, ProjectState

TEXT_SIMILARITY_MIN = 0.6
MAX_CANDIDATES = 5
EXAMPLES = 8


@dataclass
class OrphanPlan:
    record: FlowRecord
    candidates: list = field(default_factory=list)


@dataclass
class RebasePlan:
    project: str
    variant: str
    run_dir: str
    run_id: str
    built_by: dict
    start_url: str
    scope: dict
    n_states: int
    observations: list
    refusals: list = field(default_factory=list)
    scope_lines: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    kept: list = field(default_factory=list)            # FlowRecord, in the run
    restored: list = field(default_factory=list)        # FlowRecord of an earlier orphan, in the run again
    added: list = field(default_factory=list)           # Observation not in the state yet
    dropped: list = field(default_factory=list)         # FlowRecord with no operator decision, not in the run
    dropped_locale: list = field(default_factory=list)  # (FlowRecord, reason): out of the primary locale, no decision on them
    locale: dict = field(default_factory=dict)          # {"primary": ...} of the run
    unreached: list = field(default_factory=list)       # (FlowRecord, limit): not in the run because a limit kept it from them
    orphaned: list = field(default_factory=list)        # OrphanPlan
    still_orphans: list = field(default_factory=list)   # FlowRecord
    incomplete: str = ""                                # which budget cut the run, "" when none

    @property
    def refused(self) -> bool:
        return bool(self.refusals)

    def render(self) -> str:
        lines = []
        if self.refused:
            lines.append("REFUSED: this run cannot become the baseline:")
            lines += [f"  - {r}" for r in self.refusals]
            return "\n".join(lines)
        lines += self.scope_lines
        n_ids = len({o.identity for o in self.observations})
        lines.append(f"baseline: {len(self.observations)} unique flows = {n_ids} identities (several flows can share "
                     f"one) from {self.run_dir} (built by "
                     f"{_build_text(self.built_by)}, complete, {self.n_states} states)")
        lines += [f"  note: {n}" for n in self.notes]
        decided = lambda recs: sum(1 for r in recs if r.tcms_id or r.approved_for_codegen)  # noqa: E731
        links = sum(1 for r in self.kept if r.tcms_id)
        approved = sum(1 for r in self.kept if r.approved_for_codegen)
        lines.append(f"  kept as is:          {len(self.kept)} identities ({links} with a TCMS link, {approved} approved)")
        if self.restored:
            lines.append(f"  restored:            {len(self.restored)} earlier orphans found again in this run")
        lines.append(f"  new in the baseline: {len(self.added)} identities")
        total = len(self.kept) + len(self.restored) + len(self.added)
        lines.append(f"  = {total} identities in the new baseline (kept + restored + new; every identity of the run)")
        if self.unreached:
            kept_links = sum(1 for r, _ in self.unreached if r.tcms_id)
            lines.append(f"  kept, not reached in this run: {len(self.unreached)} identities ({kept_links} with a TCMS "
                         "link), left as they were: a limit kept the run from them or a step raised an error, so they are "
                         "not dropped")
            for r, limit in self.unreached[:EXAMPLES]:
                lines.append(f"      {r.identity}  [{limit}]  {r.last_seen_summary or '(no summary)'}")
            if len(self.unreached) > EXAMPLES:
                lines.append(f"      ... and {len(self.unreached) - EXAMPLES} more")
        if self.dropped_locale:
            lines.append(f"  dropped, outside the primary locale: {len(self.dropped_locale)} identities, no operator "
                         "decision on them (the locale check covers that locale; the reason is kept in the state's dropped_log)")
            for r, why in self.dropped_locale[:EXAMPLES]:
                lines.append(f"      {r.identity}  [{why}]  {r.last_seen_summary or '(no summary)'}")
            if len(self.dropped_locale) > EXAMPLES:
                lines.append(f"      ... and {len(self.dropped_locale) - EXAMPLES} more")
        lines.append(f"  dropped (seen only): {len(self.dropped)} identities, no operator decision on them")
        for r in self.dropped[:EXAMPLES]:
            lines.append(f"      {r.identity}  {r.last_seen_summary or '(no summary)'}")
        if len(self.dropped) > EXAMPLES:
            lines.append(f"      ... and {len(self.dropped) - EXAMPLES} more")
        lines.append(f"  ORPHANED (a confirmation or approval whose identity this run does not have): {len(self.orphaned)}")
        for o in self.orphaned:
            lines.append("    " + _orphan_line(o.record))
            lines += [f"        candidate {c['identity']}: {c['detail']} [{c['source']}]" for c in o.candidates] \
                or ["        candidates: none"]
        if self.incomplete and not self.refused:
            lines.append(f"  {INCOMPLETE_RUN.upper()}: {self.incomplete}. What it did not reach is kept, not dropped.")
        if self.still_orphans:
            lines.append(f"  still orphans from before: {len(self.still_orphans)} (flowscout state orphans)")
        return "\n".join(lines)


def _build_text(built_by: dict) -> str:
    from . import build_info
    return build_info.label(built_by)


def _orphan_line(rec: FlowRecord) -> str:
    what = []
    if rec.tcms_id:
        what.append(f"TCMS {rec.tcms_id}" + (f" (confirmed {rec.confirmed_at[:10]})" if rec.confirmed_at else ""))
    if rec.approved_for_codegen:
        what.append("approved for codegen")
    return f"{rec.identity}  \"{rec.last_seen_summary or '(no summary)'}\"  " + ", ".join(what)


def _decided(rec: FlowRecord) -> bool:
    return bool(rec.tcms_id or rec.approved_for_codegen)


# ----------------------------------------------------------------------------------------------------- the plan
def make_plan(state: ProjectState, run, run_dir: str, *, state_exists: bool = True, tcms_matches=None,
              tcms_note: str = "", allow_other_start_url: bool = False, allow_other_personas: bool = False,
              allow_unknown_build: bool = False, allow_other_locale: bool = False) -> RebasePlan:
    observations = project_state.observations(run)
    variant = project_state.variant_of(run.config)
    plan = RebasePlan(incomplete=" and ".join(run.budget_stops()), project=run.project, variant=variant, run_dir=str(run_dir), run_id=Path(run_dir).name,
                      built_by=getattr(run, "built_by", None) or {}, start_url=run.start_url,
                      scope=project_state.scope_of(run.config), n_states=len(run.states), observations=observations,
                      locale=project_state.locale_of_run(run))
    _check_run(plan, state, run, state_exists, allow_other_start_url, allow_unknown_build)
    old_locale, new_locale = state.locale.get("primary"), plan.locale.get("primary")
    if old_locale and new_locale and old_locale != new_locale and not allow_other_locale:
        plan.refusals.append(f'the run crawled the "{new_locale}" locale in full, the baseline was taken in "{old_locale}" '
                             "(--allow-other-locale overrides)")
    if plan.refused:
        return plan

    new_by_id = {o.identity: o for o in observations}
    stand_ins = sum(1 for i, rec in state.flows.items() if i in new_by_id
                    and rec.last_seen_content_hash != new_by_id[i].content_hash and unreached.failed_step(rec, run))
    if stand_ins:
        plan.notes.append(f"{stand_ins} flow(s): the recorded path raised an error in this run and another path stands "
                          "in for it; applying records that other path")
    for identity, rec in state.flows.items():
        if identity in new_by_id:
            plan.kept.append(rec)
        elif unreached.is_locale_limit(unreached.why_not_reached(rec, run)):
            why = unreached.why_not_reached(rec, run)
            if _decided(rec):
                plan.orphaned.append(OrphanPlan(rec, candidates_for(rec, observations, tcms_matches or {})))
            else:
                plan.dropped_locale.append((rec, why))
        elif unreached.failed_step(rec, run):
            plan.unreached.append((rec, "a step failed"))
        elif unreached.why_not_reached(rec, run):
            plan.unreached.append((rec, unreached.why_not_reached(rec, run)))
        elif _decided(rec):
            plan.orphaned.append(OrphanPlan(rec, candidates_for(rec, observations, tcms_matches or {})))
        else:
            plan.dropped.append(rec)
    for identity, rec in state.orphans.items():
        (plan.restored if identity in new_by_id else plan.still_orphans).append(rec)
    plan.added = list({o.identity: o for o in observations
                       if o.identity not in state.flows and o.identity not in state.orphans}.values())
    if tcms_note:
        plan.notes.append(tcms_note)
    _compare_scope(plan, state, allow_other_personas)
    return plan


def _check_run(plan: RebasePlan, state: ProjectState, run, state_exists: bool, allow_start: bool,
               allow_build: bool) -> None:
    if getattr(run, "run_status", "complete") != "complete":
        plan.refusals.append(f"the run did not finish ({run.run_status})")
    if not run.states:
        plan.refusals.append("the run found no page: the start page never loaded, so it is not a baseline")
    if state_exists:
        if state.project != run.project and project_state._slugify(state.project) != project_state._slugify(run.project):
            plan.refusals.append(f"the run belongs to project {run.project!r}, the state to {state.project!r}")
        if state.start_url and run.start_url != state.start_url and not allow_start:
            plan.refusals.append(f"the run started at {run.start_url}, the baseline at {state.start_url} "
                                 "(another environment? --allow-other-start-url overrides)")
    if not plan.built_by and not allow_build:
        plan.refusals.append("the run does not say which FlowScout build took it (taken before that was kept); "
                             "--allow-unknown-build records it as an unknown, older build")


def _compare_scope(plan: RebasePlan, state: ProjectState, allow_personas: bool) -> None:
    old, new = state.scope, plan.scope
    if not old:
        if state.flows or state.orphans:
            plan.scope_lines.append("SCOPE UNKNOWN: the baseline was written before its personas and limits were "
                                    "kept, so they cannot be compared with this run's: check by hand that this "
                                    "run is not narrower")
        return
    if old.get("personas") != new.get("personas"):
        msg = f"the baseline has personas {old.get('personas')}, this run {new.get('personas')}"
        if allow_personas:
            plan.scope_lines.append("SCOPE DIFFERS (allowed): " + msg)
        else:
            plan.refusals.append(msg + " (--allow-other-personas overrides)")
    diffs = []
    for key, was in old.get("limits", {}).items():
        now = new.get("limits", {}).get(key)
        if now != was:
            diffs.append(f"{key} {was} -> {now}")
    if old.get("seeds") != new.get("seeds"):
        diffs.append(f"seed URLs {old.get('seeds')} -> {new.get('seeds')}")
    if diffs:
        lost = len(plan.dropped) + len(plan.orphaned)
        plan.scope_lines.append(f"SCOPE DIFFERS: the baseline was taken with {', '.join(diffs)} (baseline -> this run); "
                                f"{lost} identities will be dropped or orphaned, some of them only because this "
                                "run did not get to see them")


# ----------------------------------------------------------------------------------------------- candidates
def candidates_for(rec: FlowRecord, observations: list, tcms_matches: dict) -> list:
    """Which flows of the new run an orphaned confirmation may belong to, best source first: the flow gap
    analysis pairs with its TCMS case (the way the link came about), the same persona + end page + mutating
    actions (what identity is made of), and last a similar step text. Suggestions only."""
    out, seen = [], set()
    by_id = {o.identity: o for o in observations}

    def add(identity, source, detail):
        if identity in by_id and identity not in seen and len(out) < MAX_CANDIDATES:
            seen.add(identity)
            out.append({"identity": identity, "source": source, "detail": f'"{by_id[identity].summary}"' + detail})

    if rec.tcms_id and rec.tcms_id in tcms_matches:
        add(tcms_matches[rec.tcms_id], "gap analysis", f" is what gap analysis pairs with {rec.tcms_id}")
    if rec.end_url_pattern:
        for o in observations:
            if o.persona == rec.persona and o.end_url_pattern == rec.end_url_pattern and \
                    sorted(o.mutations) == sorted(rec.mutations):
                add(o.identity, "same end page and actions", f" ends on {o.end_url_pattern}")
    if rec.last_seen_summary:
        scored = sorted(((difflib.SequenceMatcher(None, rec.last_seen_summary, o.summary).ratio(), o)
                         for o in observations), key=lambda t: -t[0])
        for ratio, o in scored:
            if ratio >= TEXT_SIMILARITY_MIN:
                add(o.identity, "similar text", f" (similarity {ratio:.2f})")
    return out


def tcms_matches_for(run, items: list, threshold: float) -> tuple[dict, str]:
    """{tcms_id: identity of the flow gap analysis pairs with it}, from a fresh analysis that ignores earlier
    confirmations (they are what is being re-attached). Never raises: without it the other sources remain."""
    from .gap_analysis import analyze_gaps
    try:
        gap = analyze_gaps(run, items, tcms_source="rebase", threshold=threshold, project_state=None)
    except Exception as exc:
        return {}, f"gap analysis was not available ({type(exc).__name__}: {exc}): candidates come from structure and text only"
    by_flow = {f.id: flow_identity(f, run.states, getattr(run, "masker", None)) for f in run.flows if f.status == FlowStatus.UNIQUE}
    out = {c.tcms_id: by_flow[c.matched_flow_id] for c in gap.tcms_coverage
           if c.status in ("covered", "similar") and c.matched_flow_id in by_flow}
    off = any(c.status == "not_compared" for c in gap.tcms_coverage)
    return out, ("embeddings off: test cases were not compared by meaning, candidates come from structure and text only"
                 if off else "")


# ---------------------------------------------------------------------------------------------------- apply
def apply_plan(plan: RebasePlan, state: ProjectState) -> Optional[Path]:
    """Write the new baseline. Returns the path of the byte-for-byte copy of the old file (None when there was
    no file). Refuses a refused plan."""
    if plan.refused:
        raise ValueError("a refused plan is not applied")
    path = project_state.state_path(state.project, state.variant)
    backup = None
    if path.exists():
        backup = path.with_name(f"{path.name}.before-rebase-{time.strftime('%Y%m%dT%H%M%S')}")
        n = 1
        while backup.exists():
            n += 1
            backup = path.with_name(f"{path.name}.before-rebase-{time.strftime('%Y%m%dT%H%M%S')}-{n}")
        shutil.copyfile(path, backup)

    now = project_state._now()
    fresh = ProjectState(masker=state.masker, project=state.project or plan.project, variant=state.variant,
                         start_url=state.start_url or plan.start_url, baseline_built_by=plan.built_by,
                         last_built_by=plan.built_by, scope=plan.scope, locale=plan.locale,
                         dropped_log=list(state.dropped_log))
    for rec, why in plan.dropped_locale:
        fresh.dropped_log.append({"identity": rec.identity, "summary": rec.last_seen_summary, "reason": why,
                                  "run": plan.run_id, "at": now})
    carried = {**state.orphans, **state.flows}
    for o in project_state.representatives(plan.observations):
        rec = fresh.record_seen(o.identity, plan.run_id, o.content_hash, o.summary, o.persona, o.end_url_pattern,
                                o.mutations, o.steps, stops_at=o.stops_at)
        old = carried.get(o.identity)
        if old is not None:
            rec.tcms_id, rec.confirmed_at, rec.approved_for_codegen = old.tcms_id, old.confirmed_at, old.approved_for_codegen
    for rec, _limit in plan.unreached:
        fresh.flows[rec.identity] = FlowRecord(**asdict(rec))
    for o in plan.orphaned:
        rec = FlowRecord(**asdict(o.record))
        rec.orphaned_by, rec.orphaned_at, rec.candidates = plan.run_id, now, o.candidates
        fresh.orphans[rec.identity] = rec
    for rec in plan.still_orphans:
        fresh.orphans[rec.identity] = rec
    project_state.save(fresh)
    return backup


# --------------------------------------------------------------------------------------------------- resolve
def resolve(state: ProjectState, identity: str, to: Optional[str] = None, drop: bool = False) -> str:
    """Settle one orphan: move its TCMS link / approval onto a flow of the baseline, or drop it. Returns what
    was done; raises ValueError (nothing changed) when it cannot be done."""
    if bool(to) == bool(drop):
        raise ValueError("give exactly one of --to IDENTITY or --drop")
    orphan = state.orphans.get(identity)
    if orphan is None:
        raise ValueError(f"{identity} is not an orphan of this project (flowscout state orphans lists them)")
    if drop:
        lost = _orphan_line(orphan)
        del state.orphans[identity]
        return f"dropped: {lost}"
    target = state.flows.get(to)
    if target is None:
        raise ValueError(f"{to} is not a flow of the baseline")
    if orphan.tcms_id:
        if target.tcms_id and target.tcms_id != orphan.tcms_id:
            raise ValueError(f"{to} is already linked to TCMS {target.tcms_id}, not {orphan.tcms_id}")
        holder = state.confirmed_identity_for_tcms(orphan.tcms_id)
        if holder and holder != to:
            raise ValueError(f"TCMS {orphan.tcms_id} is already linked to {holder}")
        target.tcms_id, target.confirmed_at = orphan.tcms_id, orphan.confirmed_at or project_state._now()
    if orphan.approved_for_codegen:
        target.approved_for_codegen = True
    del state.orphans[identity]
    return f"moved: {_orphan_line(orphan)} -> {to} \"{target.last_seen_summary}\""
