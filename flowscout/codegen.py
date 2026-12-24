"""Orchestrates M4's three outputs from a completed run -- ties
together shared_steps.py (prologue subtraction + test-worthiness),
testcase_draft.py (Markdown + CSV), and playwright_codegen.py (pytest
specs) into one `flowscout codegen` call.
"""
from __future__ import annotations

import re
from pathlib import Path

from . import heat
from . import project_state as project_state_module
from . import urlscrub
from .gap_analysis import DEFAULT_THRESHOLD, analyze_gaps
from .identity import flow_identity
from .models import Flow, RunResult
from .playwright_codegen import PYTEST_IMPORTS, render_pytest, pytest_name
from .shared_steps import split_flows
from .tcms import load_tcms_csv
from .testcase_draft import build_drafts, render_markdown


def select_candidate_flows(run: RunResult, tcms_path: str | None, threshold: float,
                            approved_only: bool, encoding: str | None = None,
                            possibly: dict | None = None) -> tuple[list[Flow], str]:
    """Returns (flows, note). Default, if a TCMS was given: every flow no confirmed case covers whole ("gap",
    "partial", "possible"): a proposal nobody said yes to is no coverage, and a partly covered flow still has untested
    behavior. `possibly` is filled with {flow id: the proposed case}, to be written on its draft. Without a TCMS there
    is nothing to diff against, so every unique flow is a candidate. --approved-only additionally requires `flowscout
    confirm --approve` on the flow's identity."""
    unique = run.testable_flows()
    state = project_state_module.load(run.project)

    if tcms_path:
        tcms_items = load_tcms_csv(tcms_path, encoding)
        gap = analyze_gaps(run, tcms_items, tcms_source=tcms_path, threshold=threshold, project_state=state)
        gap_ids = {x.flow_id for x in gap.flow_coverage if x.status in ("gap", "partial", "possible", "not_compared")}
        if possibly is not None:
            possibly.update({x.flow_id: ", ".join(f'{p["id"]} {p["title"]}' for p in x.possible)
                             for x in gap.flow_coverage if x.status == "possible"})
        flows = [f for f in unique if f.id in gap_ids]
        if any(x.status == "not_compared" for x in gap.flow_coverage):
            note = (f"embeddings off: {len(flows)} of {len(unique)} unique flows could not be compared with {tcms_path} "
                    "and are drafted anyway -- a test case may already cover any of them")
        else:
            note = (f"{len(flows)} of {len(unique)} unique flows are gap/partial/possible (no confirmed test case of "
                    f"{tcms_path} covers them whole)")
    else:
        flows = unique
        note = f"no --tcms given: considering all {len(flows)} unique flows (no gap filter applied)"

    if approved_only:
        before = len(flows)
        flows = [f for f in flows
                 if (rec := state.flows.get(flow_identity(f, run.states, getattr(run, "masker", None)))) and rec.approved_for_codegen]
        note += f"; --approved-only: {len(flows)} of {before} approved (see 'flowscout confirm --approve')"

    return flows, note


# Where a respelled value may begin and end: `_` bounds a word here, as it does in a slug, and so does a camelCase hump.
_HUMP = r"(?-i:(?<=[a-z0-9])(?=[A-Z]))"
_STARTS = rf"(?:(?<![A-Za-z0-9])|{_HUMP})"
_ENDS = rf"(?:(?![A-Za-z0-9])|{_HUMP})"


def _words_of(value: str) -> list[tuple[str, int]]:
    """The letter-and-digit words of a value, split where draft_text.field_words splits (punctuation, camelCase), each
    with the length of what stands before it."""
    words, gap = [], 0
    for i, part in enumerate(re.split(r"([^A-Za-z0-9]+)", value)):
        if i % 2:
            gap = len(part)
            continue
        for word in re.split(r"(?<=[a-z0-9])(?=[A-Z])", part):
            if word:
                words.append((word, gap))
                gap = 0
    return words


def _written_form(run: RunResult):
    """What every output file and every generated name goes through just before it is written: no credential value,
    also not respelled (a slug, data-test words, camelCase, an escaped selector or regex), and no query value of a URL.
    A respelling is looked for only for values distinct enough to be masked everywhere (redaction._scope): a short,
    common value stays a known limitation. A view module, so nothing here moves what the crawl records."""
    masker = run.masker
    if masker is None:
        return urlscrub.scrub_text
    loose = []
    for value, (marker, scope) in sorted(masker.spelled.items(), key=lambda item: len(item[0]), reverse=True):
        words = _words_of(value)
        if scope != "all" or not words:
            continue
        pattern = words[0][0] + "".join(f"[^A-Za-z0-9]{{0,{max(3, 2 * gap + 1)}}}{word}" for word, gap in words[1:])
        # a marker already there is matched first and left alone
        loose.append((re.compile(rf"(\$\{{[^{{}}]*\}})|{_STARTS}{pattern}{_ENDS}", re.I), marker))

    def written(text: str) -> str:
        text = masker.text(text)
        for found, marker in loose:
            text = found.sub(lambda m: m.group(1) or marker, text)
        return urlscrub.scrub_text(text)
    return written


def generate(run: RunResult, flows: list[Flow], out_dir: Path, order: str = "heat", paths: dict | None = None,
             possibly: dict | None = None) -> dict:
    """Writes drafts.md and test_flowscout_drafts.py into
    out_dir. Returns a summary dict for CLI/log output.

    `flows` come in crawl order; a draft is named by its flow key (keys.flow_key), the same in both files. When the run has
    `production_heat` and `order` is "heat" (the default; "crawl" opts out) only the ORDER the drafts are written in
    changes: the ones whose flow has a ranked count first (heat.order_flows). Without heat the three files are exactly
    what they always were."""
    prefix, splits = split_flows(flows)
    worthy = [s for s in splits if s.test_worthy]

    out_dir.mkdir(parents=True, exist_ok=True)

    cases = build_drafts(splits, run, paths)
    for case in cases:
        proposed = [possibly[i] for i in case.flow_ids if i in (possibly or {})]
        if proposed:
            case.notes.append(f"Possibly covered by {'; '.join(dict.fromkeys(proposed))}: proposed, not confirmed.")
    ordered, records = heat.order_flows(run, flows) if order == "heat" else (list(flows), {})
    summary = heat.order_summary(run, records)
    if summary:
        position = {f.id: i for i, f in enumerate(ordered)}
        best = {c.key: min(c.flow_ids, key=lambda i: position.get(i, len(position))) for c in cases}   # its busiest flow
        cases.sort(key=lambda c: position.get(best[c.key], len(position)))     # a stitched path is in no count: last
        for c in cases:
            c.production = heat.record_text(records.get(best[c.key]))
    written = _written_form(run)
    note = heat.summary_text(summary) if summary else ""
    (out_dir / "drafts.md").write_text(written(render_markdown(
        cases, run, order_note=note, order_warnings=summary["warnings"] if summary else None)), encoding="utf-8")

    fragile_count = 0
    func_bodies = []
    used: set[str] = set()
    for c in cases:
        name = base = pytest_name(c.key, written(c.title))   # masked before the slug hides the value
        n = 1
        while name in used:                           # the key is unique, so this is a safety net, not a routine
            n += 1
            name = f"{base}_{n}"
        used.add(name)
        src, fragile = render_pytest(c, prefix, run, func_name=name)
        fragile_count += int(fragile)
        if summary:
            src = f"# {c.production}\n" + src
        func_bodies.append(src)

    if func_bodies:
        imports = PYTEST_IMPORTS
        if any(c.variants for c in cases):
            imports = imports.replace("from playwright", "import pytest\nfrom playwright")
        py_source = imports + "\n\n" + (f"# Order: {note}.\n\n" if summary else "") + "\n\n".join(func_bodies)
    else:
        py_source = PYTEST_IMPORTS + "\n\n# No test-worthy flows in this batch -- nothing to generate.\n"
    (out_dir / "test_flowscout_drafts.py").write_text(written(py_source), encoding="utf-8")

    return {
        "candidates": len(flows),
        "shared_prefix_steps": len(prefix),
        "test_worthy": len(worthy),
        "not_worthy": len(splits) - len(worthy),
        "fragile_tests": fragile_count,
        "order": summary,
    }
