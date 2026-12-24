"""What a test case is compared with, and the file a person answers in.

A **unit** is one flow identity (what a person confirms) as text: its draft's title and steps (with `paths.json`, the
confirmed path's, and a composed path is a unit too); a flow that only
navigates is "Open the <page> page." and its steps, one unit per distinct text; the steps every flow starts with are a
unit of their own (`SHARED`).

**review.csv** lists every test case: the closest flows, what was confirmed or refused before, and a row with no flow
where nothing was proposed, so a person can type an identity in. `decision` is theirs: yes, part, no, remove or empty.
`confirm --file` writes the decisions into the project state, all of them or none.
"""
from __future__ import annotations

import csv
import io
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import draft_text, project_state, testcase_draft
from .fingerprint import human_page_label
from .identity import flow_identity, mutating_signature_set
from .models import RunResult
from .shared_steps import split_flows
from .tcms import TcmsFileError, read_csv_text

SHARED = "shared-steps"                  # the pseudo identity of the steps every flow starts with
REVIEW_FILE = "review.csv"
FLOWS_FILE = "review_flows.csv"
COLUMNS = ["case_id", "case_title", "rank", "identity", "flow_title", "steps", "method", "score", "reason",
           "suggested", "status", "decision", "case_hash"]
DECISIONS = ("yes", "part", "no", "remove")
_FORMULA = ("=", "+", "-", "@", "\t", "\r")


@dataclass
class Unit:
    identity: str
    flow_id: int                                   # -1 for the shared steps and a composed path: no flow of the run
    title: str
    steps: list[str] = field(default_factory=list)
    mutations: frozenset = frozenset()

    @property
    def text(self) -> str:
        return f"{self.title}. " + " ".join(s + "." for s in self.steps)


def units(run: RunResult, flows: list | None = None, paths: dict | None = None) -> list[Unit]:
    """The units of `flows` (by default the run's testable ones)."""
    flows = run.testable_flows() if flows is None else flows
    prefix, splits = split_flows(flows)
    masker = getattr(run, "masker", None)
    out: list[Unit] = []
    if prefix:
        out.append(Unit(SHARED, -1, "Shared steps of every flow", [draft_text.step_text(t) for t in prefix],
                        frozenset(t.action_norm_signature for t in prefix if t.risk.value == "mutating")))
    mutations = {f.id: frozenset(mutating_signature_set(f)) for f in flows}
    for c in testcase_draft.build_drafts(splits, run, paths, merge_variants=False):
        out.append(Unit(c.identity, c.flow_id if c.flow_id in mutations else -1, c.title, list(c.steps),
                        frozenset(mutating_signature_set(c.split.flow))))
    seen: set = set()
    for s in splits:
        if s.test_worthy or not s.remainder:
            continue
        state = run.states.get(s.flow.end_state_fp)
        page = human_page_label(state.url_pattern) if state else "unknown page"
        steps = [draft_text.step_text(t) for t in s.remainder]
        identity = flow_identity(s.flow, run.states, masker)
        if (identity, page, tuple(steps)) not in seen:
            seen.add((identity, page, tuple(steps)))
            out.append(Unit(identity, s.flow.id, f"Open the {page} page", steps, mutations[s.flow.id]))
    return out


def ranked(scored: list[tuple[float, Unit]], threshold: float, limit: int = 3) -> list[tuple[float, Unit]]:
    """The `limit` closest units, one per identity. Among those above the threshold, a flow whose state-changing
    actions are a strict subset of another's ranks above it (a short case is the short flow); with the same actions
    the shorter one first. Scores are not changed."""
    best: dict = {}
    for score, unit in scored:
        if unit.identity not in best or score > best[unit.identity][0]:
            best[unit.identity] = (score, unit)
    top = sorted(best.values(), key=lambda x: (-x[0], x[1].identity))[:limit]
    for _ in range(len(top)):
        for i in range(len(top) - 1):
            (a_score, a), (b_score, b) = top[i], top[i + 1]
            if a_score < threshold or b_score < threshold or not b.mutations:
                continue
            if b.mutations < a.mutations or (b.mutations == a.mutations and len(b.steps) < len(a.steps)):
                top[i], top[i + 1] = top[i + 1], top[i]
    return top


# ------------------------------------------------------------------------------------------------------ writing
def cell(value) -> str:
    """A cell Excel shows as text: one that starts like a formula gets an apostrophe in front."""
    value = str(value)
    return "'" + value if value.startswith(_FORMULA) else value


def uncell(value: str) -> str:
    return value[1:] if value.startswith("'") and value[1:].startswith(_FORMULA) else value


def _write(path: Path, header: list[str], rows: list[list]) -> None:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(header)
    writer.writerows([[cell(v) for v in row] for row in rows])
    path.write_bytes(buffer.getvalue().encode("utf-8-sig"))


def has_decisions(path: Path) -> bool:
    try:
        return any((row.get("decision") or "").strip() for row in _rows(str(path)))
    except (OSError, TcmsFileError, csv.Error):
        return True                                 # cannot tell: keep it


def write_review(out_dir: Path, gap, run: RunResult, paths: dict | None = None) -> list[str]:
    """review.csv and, beside it, review_flows.csv (every identity one can type in). A review.csv that already holds
    decisions is moved aside, never overwritten. Returns lines to tell the operator."""
    said = []
    path = out_dir / REVIEW_FILE
    if path.exists() and has_decisions(path):
        kept = out_dir / f"review.before-{time.strftime('%Y%m%dT%H%M%S')}.csv"
        path.replace(kept)
        said.append(f"the review.csv with decisions in it is kept as {kept.name}")
    listing = {u.identity: u for u in units(run, paths=paths)}
    rows = []
    for case in gap.tcms_coverage:
        def row(rank, identity, method, score, reason, status, suggested=""):
            unit = listing.get(identity)
            return [case.tcms_id, case.tcms_title, rank, identity, unit.title if unit else "",
                    " > ".join(unit.steps) if unit else "", method, score, reason, suggested, status, "",
                    case.case_hash]

        mine = []
        for link in case.links:
            status = "confirmed, the case changed since" if link["changed"] else (
                "confirmed in part" if link["covers"] == "part" else "confirmed")
            mine.append(row("", link["identity"], "operator", "", "review again" if link["changed"] else "", status))
        for identity in case.refused:
            mine.append(row("", identity, "operator", "", "", "refused"))
        for rank, c in enumerate(case.candidates, 1):
            mine.append(row(rank, c["identity"], gap.method, f"{c['score']:.4f}",
                            f"{gap.model} similarity {c['score']:.2f}",
                            "possible" if c["possible"] else "weak similarity", c.get("suggested", "")))
        if not any(r[10] != "refused" for r in mine):
            mine.append(row("", "", gap.method or "none", "", "", "no candidate" if gap.method else "not compared"))
        rows += mine
    _write(path, COLUMNS, run.masked(rows))        # as every other output: no credential value, no query value
    _write(out_dir / FLOWS_FILE, ["identity", "flow_title", "steps"],
           run.masked([[u.identity, u.title, " > ".join(u.steps)] for u in listing.values()]))
    return said


# ------------------------------------------------------------------------------------------------------ reading
def _rows(path: str, encoding: str | None = None) -> list[dict]:
    text, delimiter = read_csv_text(path, encoding)
    reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=delimiter)
    return [{(k or "").strip().lower(): uncell(v or "") for k, v in row.items()} for row in reader]


@dataclass
class Decision:
    line: int
    case_id: str
    identity: str
    decision: str
    case_hash: str

    def __str__(self) -> str:
        return f"{self.decision:6} {self.case_id}  {self.identity}"


def known_identities(state, review_path: str | None = None, run: RunResult | None = None) -> set:
    """Every identity a decision may name: the state's, the run's when given, and the ones listed beside the file."""
    known = set(state.flows) | {SHARED}
    if run is not None:
        known |= {u.identity for u in units(run)}
    if review_path:
        beside = Path(review_path).with_name(FLOWS_FILE)
        if beside.is_file():
            known |= {r.get("identity", "") for r in _rows(str(beside))}
    return known - {""}


def read_decisions(path: str, known: set, cases: dict | None = None, encoding: str | None = None) -> list[Decision]:
    """The rows with a decision. Raises TcmsFileError naming every bad row: then none is applied. `cases`:
    {id: hash} of the TCMS export, when given."""
    out, bad = [], []
    rows = _rows(path, encoding)
    if rows and not {"case_id", "identity", "decision", "case_hash"} <= set(rows[0]):
        raise TcmsFileError(f"{path} has no case_id, identity, decision and case_hash columns: not a review.csv")
    ids_with_hash = {r["case_id"].strip(): r["case_hash"].strip() for r in rows if r.get("case_hash", "").strip()}
    for line, row in enumerate(rows, 2):
        decision = row["decision"].strip().lower()
        if not decision:
            continue
        case_id, identity = row["case_id"].strip(), row["identity"].strip().split(".")[0]
        case_hash = row["case_hash"].strip() or ids_with_hash.get(case_id, "")
        if decision not in DECISIONS:
            bad.append(f"line {line}: decision {decision!r} is not one of {', '.join(DECISIONS)}")
        elif not case_hash or (cases is not None and case_id not in cases):
            bad.append(f"line {line}: unknown case id {case_id!r}")
        elif identity not in known:
            bad.append(f"line {line}: unknown flow identity {identity!r}" if identity else f"line {line}: no flow identity")
        else:
            out.append(Decision(line, case_id, identity, decision, case_hash))
    pairs = [(d.case_id, d.identity) for d in out]
    bad += [f"two decisions for case {c} and flow {i}" for c, i in sorted({p for p in pairs if pairs.count(p) > 1})]
    if bad:
        raise TcmsFileError(f"nothing was written, {path} has {len(bad)} problem(s):\n  " + "\n  ".join(bad))
    return out


def apply_decisions(state, decisions: list[Decision]) -> Path | None:
    """Writes them into the state, once, after a byte copy of the old file (its path is returned)."""
    path = project_state.state_path(state.project, state.variant)
    backup = None
    if path.exists():
        stem = f"{path.name}.before-confirm-{time.strftime('%Y%m%dT%H%M%S')}"
        backup, n = path.with_name(stem), 1
        while backup.exists():
            n += 1
            backup = path.with_name(f"{stem}-{n}")
        shutil.copyfile(path, backup)
    for d in decisions:
        if d.decision == "no":
            state.refuse_tcms_link(d.identity, d.case_id, d.case_hash)
        elif d.decision == "remove":
            state.remove_tcms_link(d.identity, d.case_id)
        else:
            state.confirm_tcms_link(d.identity, d.case_id, "part" if d.decision == "part" else "whole", d.case_hash)
    project_state.save(state)
    return backup
