"""Flow -> human-readable test-case draft: Markdown for a person to read
and fill in, plus a TCMS-importable CSV (title and steps, the shape
tcms.py reads). A draft is named by its flow key (keys.flow_key), the same
text in drafts.md, in the CSV's "FlowScout flow" column and in the pytest
test name; nothing is numbered, a TCMS assigns its own ids on import.

Design decision (see ROADMAP.md M4): never invents expected results.
Behavioral checks ("the order total is $X") are genuinely unknowable
from a crawl and are left as an explicit blank for the operator.
Structural/reachability facts (which page a flow observably, repeatably
lands on) ARE recorded -- that's an observation, not a fabrication -- and
are kept in their own clearly-labeled block so the two are never
presented as equally certain.
"""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass

from .fingerprint import human_page_label
from .identity import flow_identity
from .keys import flow_key
from .models import RunResult
from .shared_steps import FlowSplit


def _short_label(label: str) -> str:
    """Trim a verbose action_label (which may carry a parenthetical
    field dump, e.g. 'Fill form and submit "Continue" (firstName=...)')
    down to something fit for a title."""
    return label.split(" (")[0].strip()


CSV_KEY_COLUMN = "FlowScout flow"


@dataclass
class DraftCase:
    key: str                   # keys.flow_key: `<identity>.<path hash>`, the same in all three files
    title: str
    identity: str
    end_page: str
    steps: list[str]           # remainder steps only -- precondition is separate
    structural_check: str
    flow_id: int = -1          # the flow it was drafted from (to order the file by production traffic)
    production: str = ""       # one line about production traffic; empty when the run has none or the order is crawl


def build_drafts(splits: list[FlowSplit], run: RunResult) -> list[DraftCase]:
    cases = []
    for s in splits:
        if not s.test_worthy:
            continue
        end_state = run.states.get(s.flow.end_state_fp)
        end_page = human_page_label(end_state.url_pattern) if end_state else "unknown page"
        # Same criterion as identity.py's mutating_signature_set -- a
        # choice step (wizard option, sort order) belongs in the title
        # just as much as a state-changing one.
        title_bits = [_short_label(t.action_label) for t in s.remainder if t.risk.value == "mutating" or t.is_choice]
        title = " -> ".join(title_bits) or _short_label(s.remainder[-1].action_label)
        cases.append(DraftCase(
            key=flow_key(s.flow, run.states, getattr(run, "masker", None)),
            title=title,
            identity=flow_identity(s.flow, run.states, getattr(run, "masker", None)),
            end_page=end_page,
            steps=[t.action_label for t in s.remainder],
            structural_check=f'Reaches "{end_page}" ({end_state.url_pattern if end_state else "?"}).',
            flow_id=s.flow.id,
        ))
    return cases


def render_markdown(cases: list[DraftCase], prefix_steps: list, run: RunResult, order_note: str = "",
                    order_warnings: list[str] | None = None) -> str:
    lines = [f"# Test case drafts — {run.project}", "", f"Source: FlowScout run, `{run.start_url}`.", ""]
    if order_note:
        lines += [f"**Order:** {order_note}.", ""]
        lines += [f"_Traffic file warning: {w}_" for w in order_warnings or []] + ([""] if order_warnings else [])

    if prefix_steps:
        lines += ["## Shared precondition", "", "Every draft below assumes this already happened:", ""]
        for i, t in enumerate(prefix_steps, start=1):
            lines.append(f"{i}. {t.action_label}")
        lines.append("")

    if not cases:
        lines.append("_No flows in this batch reach a state-changing action worth its own test case._")
        return "\n".join(lines)

    for c in cases:
        lines += [
            f"## {c.title}",
            "",
            f"**Flow key:** `{c.key}` — the part before the dot is the identity: "
            f"`flowscout confirm --identity {c.identity} --tcms-id ...`",
            "",
            *([c.production, ""] if c.production else []),
            "| # | Step | Expected result |",
            "|---|------|------------------|",
        ]
        for i, step in enumerate(c.steps, start=1):
            lines.append(f"| {i} | {step} | _(fill in)_ |")
        lines += [
            "",
            f"**Structural check (observed, not a behavioral assertion):** {c.structural_check}",
            "",
        ]
    return "\n".join(lines)


def render_csv(cases: list[DraftCase], records: dict | None = None) -> str:
    """Columns: title, steps, "FlowScout flow" (the flow key: informational, nothing reads it back; tcms.py does not
    know the column). `records` (heat.order_flows) adds prod_count and prod_rank, empty where a flow has no count."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["title", "steps", CSV_KEY_COLUMN] + (["prod_count", "prod_rank"] if records else []))
    for c in cases:
        steps_text = "\n".join(f"{i}. {s}\n   Expected result: " for i, s in enumerate(c.steps, start=1))
        rec = (records or {}).get(c.flow_id) or {}
        writer.writerow([c.title, steps_text, c.key] + (
            [rec.get("count"), rec.get("rank")] if records else []))      # None (no count) is written as empty
    return buf.getvalue()
