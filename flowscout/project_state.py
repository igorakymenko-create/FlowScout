"""Project-level persistent state: operator decisions that must survive
a re-crawl.

Everything else FlowScout writes is per-run (`runs/<run_id>/flows.json`)
-- a snapshot, disposable, safe to delete. This is the durable layer on
top of it, keyed by `identity.flow_identity` rather than a run's
sequential flow id (which restarts at 1 every crawl and carries no
meaning across runs). Lives in `projects/<project-slug>/state.json`,
deliberately separate from `runs/` so "run history" (ephemeral) and
"project state" (durable) aren't tangled in one directory.

M3.5 scope: record what was seen and let an operator confirm a flow's
TCMS link or approve it for codegen. It does NOT yet diff/alert on
change -- that's M5. What it does store (`last_seen_content_hash`) is
exactly what M5 needs to compute that diff later without a rewrite: the
old value is sitting right there in the record *before* record_seen()
overwrites it.
"""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

from . import build_info, urlscrub
from .identity import content_hash, flow_identity, mutating_signature_set
from .models import RunResult

PROJECTS_DIR = Path("projects")


def _slugify(name: str) -> str:
    safe = "".join(c if c.isalnum() or c in "-_" else "-" for c in name.strip().lower())
    return safe.strip("-") or "project"


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


@dataclass
class FlowRecord:
    identity: str
    confirmed_at: Optional[str] = None                       # of the latest confirmation
    approved_for_codegen: bool = False
    last_seen_run: Optional[str] = None
    last_seen_content_hash: Optional[str] = None
    last_seen_at: Optional[str] = None
    # Human-readable breadcrumb (e.g. the flow's step text) so state.json
    # is inspectable on its own, without cross-referencing a run's
    # flows.json just to remember what this identity even is.
    last_seen_summary: str = ""
    # What the identity is made of (identity.flow_identity hashes these, so the hash alone cannot be read back):
    # kept so `state rebase` can suggest which flow of a new run an orphaned confirmation now belongs to. Empty in
    # a record written before they were kept.
    persona: str = ""
    end_url_pattern: str = ""
    mutations: list = field(default_factory=list)
    # The flow's steps, every action label in order and in full (last_seen_summary is cut): what lets a later run
    # tell "not reached because of a limit" from "gone" (unreached.py). Empty in a record written before they were kept.
    steps: list = field(default_factory=list)
    # "max_depth" when the flow the record was last seen as only stopped at the depth limit (Flow.stopped_at_depth),
    # "" for a flow that was walked out. Not written when empty.
    stops_at: str = ""
    # Set only on an orphan (see ProjectState.orphans): which run made it one, and when.
    orphaned_by: Optional[str] = None
    orphaned_at: Optional[str] = None
    # Only on an orphan: the flows of the run it was rebased onto that it may now belong to, as
    # {"identity", "source", "detail"}; suggestions made at rebase time, never applied by themselves.
    candidates: list = field(default_factory=list)
    # The test cases a person said cover this flow: {"id", "covers": "whole"|"part", "confirmed_at", "case_sha256"}
    # ("case_sha256" empty: the case's text was not recorded). And the pairs a person refused, not proposed again
    # until the case's text changes: {"id", "case_sha256", "at"}. Neither is written when empty.
    tcms_links: list = field(default_factory=list)
    tcms_refused: list = field(default_factory=list)

    @property
    def tcms_id(self) -> Optional[str]:
        """The linked case ids in one string, None without a link: what lines of text name."""
        return ", ".join(x["id"] for x in self.tcms_links) or None

    @tcms_id.setter
    def tcms_id(self, value: Optional[str]) -> None:
        self.tcms_links = [{"id": value, "covers": "whole", "confirmed_at": self.confirmed_at,
                            "case_sha256": ""}] if value else []


def record_from(data: dict) -> "FlowRecord":
    """A record as a state file holds it; a file of an older FlowScout has one `tcms_id` instead of a list."""
    data = dict(data)
    old = data.pop("tcms_id", None)
    rec = FlowRecord(**data)
    if old and not rec.tcms_links:
        rec.tcms_id = old
    return rec


def scope_of(config: dict) -> dict:
    """How wide a run looked, in the terms that decide which flows it CAN find: the personas, the budgets and the
    seed URLs. Two runs of one project that differ here differ in what they could see, not in what exists
    ("not seen" is not "gone"): `state rebase` compares them before it lets one replace the other."""
    limits = config.get("limits") or {}
    return {
        "personas": sorted({str(p.get("name", "")) for p in config.get("personas") or []} or {"default"}),
        "limits": {k: limits.get(k, d) for k, d in (("max_depth", 6), ("max_breadth_per_state", 8),
                                                     ("max_states", 30), ("max_flows", 50))},
        "seeds": len(config.get("seed_urls") or []) + (1 if config.get("sitemap_url") else 0),
    }


@dataclass
class Observation:
    """One unique flow of a run, in the terms the project state keeps."""
    identity: str
    content_hash: str
    summary: str
    persona: str
    end_url_pattern: str
    mutations: list
    steps: list = field(default_factory=list)
    signatures: list = field(default_factory=list)      # the normalized action of each step: the order between flows
    flow_id: int = 0
    stops_at: str = ""
    by_shorter_path: bool = False


def locale_of_run(run) -> dict:
    """{"primary": "en"} for a run that had `locales` configured and found its primary locale, else {}."""
    primary = (getattr(run, "locales", None) or {}).get("primary")
    return {"primary": primary} if primary else {}


def representatives(observations: list) -> list:
    """One flow per identity, the same one whatever the order of the crawl or its length: the shortest, then the
    first by the normalized actions of its steps. Many flows share an identity (every "X > home" ends on the same page
    with the same mutations); the record keeps one of them, and "the last one the crawl happened to end with" made a
    longer or shorter crawl read as "changed" with no change of the site. Identities keep the order they first appear in.
    A flow found by a shorter path stands for an identity only when no other flow has it.
    """
    best: dict = {}
    for o in observations:
        key = (o.by_shorter_path, bool(o.stops_at), len(o.steps), tuple(o.signatures))
        if o.identity not in best or key < best[o.identity][0]:
            best[o.identity] = (key, o)
    return [o for _key, o in best.values()]


def observations(run) -> list[Observation]:
    """Every flow of a run that can be a test (RunResult.testable_flows): unique ones and those that only stopped at
    the depth limit. Duplicates and failed flows are not recorded: nobody would link or approve them."""
    out = []
    for flow in run.testable_flows():
        end = run.states.get(flow.end_state_fp)
        out.append(Observation(
            identity=flow_identity(flow, run.states, getattr(run, "masker", None)), content_hash=content_hash(flow, getattr(run, "masker", None)),
            summary=" > ".join(t.action_label for t in flow.transitions)[:200], persona=flow.persona,
            end_url_pattern=end.url_pattern if end else "unknown", mutations=sorted(mutating_signature_set(flow)),
            steps=[t.action_label for t in flow.transitions],
            signatures=[getattr(t, "action_norm_signature", "") for t in flow.transitions], flow_id=flow.id,
            stops_at="max_depth" if flow.stopped_at_depth else "", by_shorter_path=flow.by_shorter_path))
    return out


@dataclass
class ProjectState:
    project: str
    # Crawl entry point, recorded so a state file built against one
    # environment (e.g. staging) can be flagged, not silently applied,
    # against a crawl of a different one (e.g. prod). Enforced in M5's
    # change_detection.py (environment_mismatch), not here -- this field
    # just carries the value that check compares against.
    start_url: str = ""
    # Which CONFIGURATION of the project this state belongs to (Sep
    # 2026) -- a per-customer tenant, a feature-flag set, an
    # environment. Empty for every config written before this existed,
    # which keeps their state file exactly where it already is. See
    # state_path()/variant_of() for why this has to be part of the key
    # rather than folded into the project name by hand.
    variant: str = ""
    # Which FlowScout (build_info.describe(): version, commit, hash of the code, browser stack) took the run that
    # LAST wrote this state: what change detection says when the next run was taken by another one (the crawler
    # may have changed, not the application). Empty in a file written before this was recorded.
    last_built_by: dict = field(default_factory=dict)
    # Which FlowScout took the BASELINE: set by `state rebase`, or by the first run of a new project, and never
    # changed by an ordinary run. What the operator chose with `state rebase`; change detection names it when it
    # differs from the running code. A file with only the old `built_by` reads it as both (an older record).
    baseline_built_by: dict = field(default_factory=dict)
    # scope_of() of the run that LAST wrote this state. {} in a file written before it was kept.
    scope: dict = field(default_factory=dict)
    # {"primary": "en"}: the locale this baseline was crawled in (a run with `locales` configured). {} when none.
    locale: dict = field(default_factory=dict)
    flows: dict[str, FlowRecord] = field(default_factory=dict)
    # Identities a `state rebase` dropped on purpose, with the reason (e.g. "outside the primary locale"): so a
    # record that is gone from `flows` is not a mystery. Newest last; never read back by the crawler.
    dropped_log: list = field(default_factory=list)
    # Confirmations / approvals whose flow identity a `state rebase` did not find again. Marked, never deleted
    # silently: the operator resolves each (state resolve). They are NOT "missing" for change detection and never
    # match a TCMS case on their own.
    orphans: dict[str, FlowRecord] = field(default_factory=dict)
    # Keeps credential values out of state.json (redaction.Masker); runtime only.
    masker: object = field(default=None, repr=False, compare=False)

    def record_seen(self, identity: str, run_id: str, content_hash: str, summary: str,
                    persona: str = "", end_url_pattern: str = "", mutations=(), steps=(), stops_at: str = "") -> FlowRecord:
        rec = self.flows.get(identity)
        if rec is None:
            rec = FlowRecord(identity=identity)
            self.flows[identity] = rec
        rec.last_seen_run = run_id
        rec.last_seen_content_hash = content_hash
        rec.last_seen_summary = summary
        rec.last_seen_at = _now()
        rec.stops_at = stops_at
        if persona or end_url_pattern or mutations:
            rec.persona, rec.end_url_pattern, rec.mutations = persona, end_url_pattern, list(mutations)
        if steps:
            rec.steps = list(steps)
        return rec

    def _record(self, identity: str) -> FlowRecord:
        rec = self.flows.get(identity)
        if rec is None:
            rec = FlowRecord(identity=identity)
            self.flows[identity] = rec
        return rec

    def confirm_tcms_link(self, identity: str, tcms_id: str, covers: str = "whole", case_sha256: str = "") -> FlowRecord:
        rec = self._record(identity)
        rec.confirmed_at = _now()
        rec.tcms_links = [x for x in rec.tcms_links if x["id"] != tcms_id] + [
            {"id": tcms_id, "covers": covers, "confirmed_at": rec.confirmed_at, "case_sha256": case_sha256}]
        rec.tcms_refused = [x for x in rec.tcms_refused if x["id"] != tcms_id]
        return rec

    def remove_tcms_link(self, identity: str, tcms_id: str) -> bool:
        rec = self.flows.get(identity)
        if rec is None or not any(x["id"] == tcms_id for x in rec.tcms_links):
            return False
        rec.tcms_links = [x for x in rec.tcms_links if x["id"] != tcms_id]
        return True

    def refuse_tcms_link(self, identity: str, tcms_id: str, case_sha256: str) -> FlowRecord:
        self.remove_tcms_link(identity, tcms_id)
        rec = self._record(identity)
        rec.tcms_refused = [x for x in rec.tcms_refused if x["id"] != tcms_id] + [
            {"id": tcms_id, "case_sha256": case_sha256, "at": _now()}]
        return rec

    def set_approved(self, identity: str, approved: bool) -> FlowRecord:
        rec = self.flows.get(identity)
        if rec is None:
            rec = FlowRecord(identity=identity)
            self.flows[identity] = rec
        rec.approved_for_codegen = approved
        return rec

    def confirmed_identity_for_tcms(self, tcms_id: str) -> Optional[str]:
        """Reverse lookup: which flow identity, if any, has already been
        confirmed as the match for this TCMS item. Used by gap_analysis
        to skip re-guessing a pairing a human already settled."""
        for identity, rec in self.flows.items():
            if any(x["id"] == tcms_id for x in rec.tcms_links):
                return identity
        return None


def variant_of(config: dict) -> str:
    """The configuration label a run was crawled under, from
    `config["variant"]` -- a per-customer tenant, a feature-flag set, an
    environment name. Free-form and operator-chosen on purpose: FlowScout
    has no way to detect from outside which customer's customization or
    which flag set it is looking at, and guessing one (hashing the
    config, say) would silently split or merge baselines whenever an
    unrelated setting changed. Empty when unset, which is every config
    written before this existed."""
    return str(config.get("variant") or "").strip()


def state_path(project: str, variant: str = "") -> Path:
    """`projects/<project>/state.json`, or
    `projects/<project>/variants/<variant>/state.json` when a variant is
    set.

    Why the variant has to be part of the path (Sep 2026, raised
    directly by a skeptical user): project state is what change
    detection compares a new crawl against, and it was keyed by project
    NAME alone. Crawl customer A, then crawl customer B under the same
    project name, and B is diffed against A's baseline -- every flow
    unique to A reads as "missing since last run" and every flow unique
    to B as "new", when in reality nothing changed in either system.
    The same applies to one tenant crawled with a feature flag on and
    then off. Folding the variant into the project name by hand would
    work too, but it would also fragment the RUN history and the
    reports, which genuinely do belong to one project."""
    base = PROJECTS_DIR / _slugify(project)
    return base / "variants" / _slugify(variant) / "state.json" if variant else base / "state.json"


def load(project: str, variant: str = "", masker=None) -> ProjectState:
    """`masker`: the run's, to read the text of a run's own values back and to keep them out when saving."""
    path = state_path(project, variant)
    if not path.exists():
        return ProjectState(project=project, variant=variant, masker=masker)
    data = json.loads(path.read_text(encoding="utf-8"))
    if masker is not None:
        data = masker.unmask(data)
    flows = {k: record_from(v) for k, v in data.get("flows", {}).items()}
    orphans = {k: record_from(v) for k, v in data.get("orphans", {}).items()}
    return ProjectState(project=data.get("project", project), start_url=data.get("start_url", ""),
                         variant=data.get("variant", variant),
                         last_built_by=data.get("last_built_by") or data.get("built_by") or {},
                         baseline_built_by=data.get("baseline_built_by") or data.get("built_by") or {},
                         scope=data.get("scope") or {}, locale=data.get("locale") or {}, flows=flows, orphans=orphans,
                         dropped_log=data.get("dropped_log") or [], masker=masker)


def record_run(run: RunResult, run_id: str) -> ProjectState:
    """Update (and persist) project state with every unique flow from a
    completed run. Called automatically after every crawl -- pure
    bookkeeping, no operator action required for this part. Duplicate
    and blocked flows aren't recorded: they don't represent something an
    operator would link to a test case or approve for codegen."""
    state = load(run.project, variant_of(run.config), getattr(run, "masker", None))
    if not state.start_url:
        state.start_url = run.start_url
    now = getattr(run, "built_by", None) or build_info.describe(browser_version=getattr(run, "browser_version", ""))
    if not state.baseline_built_by and not state.flows and not state.orphans:
        state.baseline_built_by = now          # the first run of a new project is its baseline; never touched again
    state.last_built_by = now
    state.scope = scope_of(run.config)
    state.locale = locale_of_run(run)
    for o in representatives(observations(run)):
        orphan = state.orphans.pop(o.identity, None)
        if orphan is not None and o.identity not in state.flows:
            # The same identity is back: an exact match, not a guess. It returns with its confirmation.
            orphan.orphaned_by = orphan.orphaned_at = None
            orphan.candidates = []
            state.flows[o.identity] = orphan
        state.record_seen(o.identity, run_id, o.content_hash, o.summary, o.persona, o.end_url_pattern, o.mutations, o.steps,
                          o.stops_at)
    save(state)
    return state


def save(state: ProjectState) -> None:
    path = state_path(state.project, state.variant)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "project": state.project,
        "start_url": state.start_url,
        "variant": state.variant,
        "baseline_built_by": state.baseline_built_by,
        "last_built_by": state.last_built_by,
        "scope": state.scope,
        **({"locale": state.locale} if state.locale else {}),
        **({"dropped_log": state.dropped_log} if state.dropped_log else {}),
        "flows": {k: asdict(v) for k, v in state.flows.items()},
        **({"orphans": {k: asdict(v) for k, v in state.orphans.items()}} if state.orphans else {}),
    }
    for records in (data["flows"], data.get("orphans", {})):
        for record in records.values():
            for key in ("stops_at", "tcms_links", "tcms_refused"):
                if not record[key]:
                    del record[key]                # a record without the mark reads and writes as it always did
    data = urlscrub.scrub_doc(data)              # query values never reach a file (urlscrub.py)
    if state.masker is not None:
        data = state.masker.mask(data)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
