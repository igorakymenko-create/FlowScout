"""Gap analysis: the test plan (a TCMS export) against the flows of a run, in both directions.

**Nothing is covered without a person's confirmation.** A method only proposes: for each test case the three closest
flows (tcms_review.units: one flow identity as the text of its draft), "possible" above the threshold and "weak
similarity" below it, shown but with no effect on any status. A person answers in review.csv (yes, part, no, remove),
or with `flowscout confirm`; the answer is kept in the project state with a hash of the case's text, and stops
counting when that text changes.

The one method today is Gemini embeddings (`"embeddings": {"enabled": true}`, the user's own key). Without it nothing
is compared and the report says so; review.csv still lists every case, so it can be linked by hand. A local model was
measured and not built: see ROADMAP.md.

**Threshold 0.74.** Calibrated on single saucedemo actions, not on the drafts now compared: a guide to what is worth
reading first, not a verdict.
"""
from __future__ import annotations

from . import embeddings, tcms_review
from .embeddings import EmbeddingsUnavailable, cosine_similarity
from .fingerprint import human_page_label
from .identity import flow_identity, mutating_signature_set
from .shared_steps import split_flows
from .models import FlowCoverage, GapAnalysis, RunResult, TcmsCoverage
from .tcms import TcmsItem

DEFAULT_THRESHOLD = 0.74


def _embed_dict(run: RunResult, items: dict, provider: str | None) -> dict:
    """Batches a {key: text} mapping through embed_texts_batch(),
    preserving keys -- same result {k: embed_text(t) for k, t in
    items.items()} used to build one at a time, in far fewer HTTP
    calls. Gap analysis has several of these (skipped candidates,
    errors, discovered-but-unwalked candidates, TCMS items, action
    text, nav text) -- each one was its own per-item request loop
    before this existed, a direct contributor to hitting Gemini's
    free-tier rate limit on an ordinary run with a TCMS export
    attached (see embeddings.py's own history)."""
    if not items:
        return {}
    keys = list(items.keys())
    embeddings.note_sent(run, len(keys))
    vecs = embeddings.embed_texts_batch([items[k] for k in keys], provider=provider)
    return dict(zip(keys, vecs))


def _diagnose_not_found(not_found: list[TcmsCoverage], tcms_by_id: dict[str, TcmsItem],
                         run: RunResult, provider: str | None, threshold: float) -> None:
    """Mutates each TcmsCoverage in `not_found` in place, attaching a
    `diagnosis` when one is warranted. Turns a bare "not_found" into a
    specific, grounded reason using data the crawl already collected --
    never new browsing, never a guess about the TCMS item's intent (see
    the module docstring's own reasoning for why matching stays
    read-only). Three honest signals, whichever scores highest wins
    (no artificial priority order beyond that -- each pool represents a
    genuinely different explanation, and the best textual match among
    all available evidence is the most honest choice):

    1. "withheld" -- the crawl found something matching the TCMS text,
       but chose not to follow it (run.skipped_candidates already
       records exactly why: a risk-policy withholding, a specific
       limit). Directly actionable: raise the limit, toggle
       allow_mutating, adjust exclude_patterns.
    2. "errored" -- the crawl DID click something matching, and it
       raised a real exception (run.checkpoints, kind == "error"). The
       strongest signal this project can offer for "this might be a
       real bug in the app", short of a human confirming it.
    3. "discovered_not_walked" -- a control matching the TCMS text was
       discovered (it's in some StateNode's own `candidates`) but never
       became a transition in any flow AND never got an explicit
       skipped_candidates entry either -- genuinely fell through the
       cracks rather than being deliberately withheld. The clearest
       case this happens: `max_flows` cutting a persona's pass short
       records one aggregate Checkpoint for everything still queued
       (see "Depth-truncation was invisible" above), not a per-candidate
       skip reason, so a specific control lost to it has no individual
       trace anywhere except its own discovery record. Tells the
       operator "the app has this, the crawl saw it, but ran out of
       budget before ever trying it" -- a gap on FlowScout's own side,
       not the app's.

    None of the three matching leaves `diagnosis` as None -- deliberately
    not a fourth catch-all status, since that could still mean several
    genuinely different things (a stale test case, or a precondition --
    an already-logged-in admin, an item already in the cart -- this
    crawl's clean-slate-per-path model doesn't produce) and this project
    doesn't guess which.

    Uses the same embeddings dispatch as the rest of gap analysis, but
    this specific comparison (TCMS text vs. a short skipped-candidate/
    checkpoint/discovered-candidate label) has NOT been separately
    calibrated the way the action/nav pools were (see module docstring's
    own threshold section) -- reuses `threshold` as a starting point,
    not a verified one for this comparison shape. Treat a `diagnosis` as
    informational, not as confidently scored as an action-pool match."""
    if not not_found or not embeddings.enabled(run.config):
        return

    # Dedupe by (label, reason) / message -- many skipped_candidates are
    # the same withheld control repeated across several states (e.g.
    # "Open Menu" skipped at 5 different pages for the same reason).
    # Embedding each DISTINCT one once instead of every raw occurrence
    # is the difference between a handful of extra API calls and
    # hundreds on a run with a lot of truncation.
    skipped_unique: dict[tuple[str, str], str] = {}
    for s in run.skipped_candidates:
        key = (s["label"], s["reason"])
        skipped_unique.setdefault(key, f'{s["label"]} ({s["reason"]})')

    error_unique: dict[str, str] = {}
    for cp in run.checkpoints:
        if cp.kind == "error":
            error_unique.setdefault(cp.message, cp.message)

    # Every norm_signature that ever became a real transition, in ANY
    # flow, any status -- same "any status counts" reasoning as the
    # action-pool broadening above, but here used as an EXCLUSION set:
    # a candidate already walked (successfully or not) isn't "never
    # walked". Deliberately not excluding skipped_candidates entries
    # here (would need fuzzy label matching -- skipped_candidates
    # doesn't record norm_signature) -- an already-skipped control
    # competing in both pools is harmless, since whichever pool's text
    # scores higher wins on its own merits.
    walked_sigs = {t.action_norm_signature for f in run.flows for t in f.transitions}
    discovered_unique: dict[str, str] = {}
    for node in run.states.values():
        page = human_page_label(node.url_pattern)
        for c in node.candidates:
            if c.norm_signature in walked_sigs or c.norm_signature in discovered_unique:
                continue
            discovered_unique[c.norm_signature] = f"On {page}: {c.label}"

    if not skipped_unique and not error_unique and not discovered_unique:
        return

    try:
        skipped_vecs = _embed_dict(run, skipped_unique, provider)
        error_vecs = _embed_dict(run, {m: m for m in error_unique}, provider)
        discovered_vecs = _embed_dict(run, discovered_unique, provider)
        tcms_vecs = _embed_dict(run, {tc.tcms_id: tcms_by_id[tc.tcms_id].text() for tc in not_found}, provider)
    except EmbeddingsUnavailable:
        return  # diagnosis is a bonus on top of gap analysis, not worth failing the whole thing over

    for tc in not_found:
        vec = tcms_vecs[tc.tcms_id]
        best_kind, best_key, best_score = None, None, 0.0
        for key, svec in skipped_vecs.items():
            score = cosine_similarity(vec, svec)
            if score > best_score:
                best_kind, best_key, best_score = "withheld", key, score
        for msg, evec in error_vecs.items():
            score = cosine_similarity(vec, evec)
            if score > best_score:
                best_kind, best_key, best_score = "errored", msg, score
        for sig, dvec in discovered_vecs.items():
            score = cosine_similarity(vec, dvec)
            if score > best_score:
                best_kind, best_key, best_score = "discovered_not_walked", discovered_unique[sig], score
        if best_kind is None or best_score < threshold:
            continue
        tc.diagnosis = best_kind
        if best_kind == "withheld":
            label, reason = best_key
            tc.diagnosis_detail = f'Crawl saw a matching control but withheld it: "{label}" -- {reason} ({best_score:.0%} match)'
        elif best_kind == "errored":
            tc.diagnosis_detail = f'Crawl attempted a matching action and it raised an error: "{best_key}" ({best_score:.0%} match)'
        else:
            tc.diagnosis_detail = f'Crawl discovered a matching control but never tried it (likely ran out of budget): "{best_key}" ({best_score:.0%} match)'


def analyze_gaps(run: RunResult, tcms_items: list[TcmsItem], tcms_source: str,
                 threshold: float = DEFAULT_THRESHOLD, project_state=None, paths: dict | None = None) -> GapAnalysis:
    provider = run.config.get("embeddings_provider")
    embeddings.require(run.config)
    flows = run.testable_flows()

    external = [f for f in flows if (st := run.states.get(f.end_state_fp)) is not None and st.external_domain]
    flows = [f for f in flows if f not in external]
    external_coverage = [FlowCoverage(flow_id=f.id, status="external", matched_tcms_id=None, matched_tcms_title=None,
                                      score=0.0) for f in external]
    external_note = f", {len(external)} on an approved excursion domain (excluded)" if external else ""
    if not flows or not tcms_items:
        why = "no unique in-app flows to compare" if not flows else "TCMS file had no usable rows"
        return GapAnalysis(tcms_source=tcms_source, threshold=threshold, status=f"skipped: {why}{external_note}",
                           flow_coverage=external_coverage)

    masker = getattr(run, "masker", None)
    identities = {f.id: flow_identity(f, run.states, masker) for f in flows}
    flow_of: dict = {}                                     # identity -> the first flow that has it
    for f in flows:
        flow_of.setdefault(identities[f.id], f.id)
    titles = {t.id: t.title for t in tcms_items}

    # What a person said, from the project state: it holds whatever the method says, and needs none.
    records = project_state.flows if project_state is not None else {}
    cases: dict[str, TcmsCoverage] = {}
    for t in tcms_items:
        cover = cases[t.id] = TcmsCoverage(t.id, t.title, "", None, 0.0, case_hash=t.case_hash())
        for identity, rec in records.items():
            for link in rec.tcms_links:
                if link["id"] == t.id:
                    changed = bool(link.get("case_sha256")) and link["case_sha256"] != cover.case_hash
                    cover.links.append({"identity": identity, "flow_id": flow_of.get(identity),
                                        "covers": link.get("covers", "whole"), "changed": changed})
            cover.refused += [identity for r in rec.tcms_refused
                              if r["id"] == t.id and r["case_sha256"] == cover.case_hash]

    def counted(cover) -> list:
        return [x for x in cover.links if not x["changed"]]

    compared = embeddings.enabled(run.config)
    wanted = [t for t in tcms_items if not any(x["covers"] == "whole" for x in counted(cases[t.id]))]
    units = tcms_review.units(run, flows, paths) if compared and wanted else []
    if units:
        try:
            unit_vecs = _embed_dict(run, {n: u.text for n, u in enumerate(units)}, provider)
            case_vecs = _embed_dict(run, {t.id: t.text() for t in wanted}, provider)
        except EmbeddingsUnavailable as exc:
            return GapAnalysis(tcms_source=tcms_source, threshold=threshold, status=f"error: {exc}")
        for t in wanted:
            cover = cases[t.id]
            taken = {x["identity"] for x in cover.links} | set(cover.refused)
            scored = [(round(cosine_similarity(unit_vecs[n], case_vecs[t.id]), 4), u)
                      for n, u in enumerate(units) if u.identity not in taken]
            top = tcms_review.ranked(scored, threshold)
            for score, u in top:
                wider = any(o.mutations and o.mutations < u.mutations for s, o in top if s >= threshold)
                cover.candidates.append({
                    "identity": u.identity, "flow_id": None if u.flow_id < 0 else u.flow_id, "flow_title": u.title,
                    "score": score, "possible": score >= threshold, "suggested": "part" if wider else ""})

    for cover in cases.values():
        links = counted(cover)
        proposed = [c for c in cover.candidates if c["possible"]]
        if links:
            cover.status = "covered" if any(x["covers"] == "whole" for x in links) else "partial"
            cover.confirmed, cover.score = True, 1.0
            cover.matched_flow_id = next((x["flow_id"] for x in links if x["flow_id"] is not None), None)
        else:
            cover.status = "possible" if proposed else ("not_found" if compared else "not_compared")
            if cover.candidates:
                cover.matched_flow_id = cover.candidates[0]["flow_id"]
                cover.score = cover.candidates[0]["score"]

    coverage: list[FlowCoverage] = []
    for f in flows:
        identity = identities[f.id]
        links = [{"id": c.tcms_id, "title": c.tcms_title, "covers": x["covers"]}
                 for c in cases.values() for x in counted(c) if x["identity"] == identity]
        possible = sorted(({"id": c.tcms_id, "title": c.tcms_title, "score": x["score"]}
                           for c in cases.values() for x in c.candidates if x["possible"] and x["identity"] == identity),
                          key=lambda x: -x["score"])
        mutations = sorted(mutating_signature_set(f))
        if links:
            status = "covered" if any(x["covers"] == "whole" for x in links) else "partial"
            best = next((x for x in links if x["covers"] == "whole"), links[0])
        else:
            best = possible[0] if possible else None
            shared_only = not mutations and not _past_shared(f, flows)
            status = "possible" if possible else ("navigation" if shared_only else
                                                  "gap" if compared else "not_compared")
        coverage.append(FlowCoverage(
            flow_id=f.id, status=status, matched_tcms_id=best["id"] if best else None,
            matched_tcms_title=titles[best["id"]] if best else None,
            score=1.0 if links else (best["score"] if best else 0.0), identity=identity, confirmed=bool(links),
            mutating_actions=mutations, links=links, possible=possible))

    ordered = [cases[t.id] for t in tcms_items]
    _diagnose_not_found([c for c in ordered if c.status == "not_found"], {t.id: t for t in tcms_items}, run,
                        provider, threshold)

    gap = GapAnalysis(tcms_source=tcms_source, threshold=threshold, status="", tcms_coverage=ordered,
                      flow_coverage=coverage + external_coverage,
                      method=(provider or embeddings.DEFAULT_PROVIDER) if compared else "",
                      model=embeddings.model_name(provider) if compared else "")
    s = gap.summary()
    status = f"ran: {len(flows)} flows vs {len(tcms_items)} test cases{external_note}; "
    confirmed = s["tcms_covered"] + s["tcms_partial"]
    if compared:
        status += (f"{confirmed} confirmed, {s['tcms_possible']} possible, {s['tcms_not_found']} without a candidate"
                   f" (threshold {threshold:.0%})")
    else:
        status += (f"{confirmed} confirmed, {s['tcms_not_compared']} not compared (embeddings off). Test cases were not compared: "
                   'turn "embeddings" on in the config. A case can still be linked by hand (review.csv).')
    changed = sum(1 for c in ordered if any(x["changed"] for x in c.links) and not counted(c))
    if changed:
        status += f"; {changed} confirmed case(s) changed since: review again"
    gap.status = status
    return gap


def _past_shared(flow, flows: list) -> bool:
    """Whether the flow goes past the steps every flow starts with."""
    prefix, _ = split_flows(flows)
    return len(flow.transitions) > len(prefix)
