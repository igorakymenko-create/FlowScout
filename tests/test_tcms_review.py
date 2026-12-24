"""Nothing is covered until a person says so: what a method proposes, review.csv, `confirm` and what is kept."""
import csv
import io
import json
from pathlib import Path

import pytest

from flowscout import change_detection, cli, codegen, gap_analysis, project_state, tcms_review
from flowscout.identity import flow_identity
from flowscout.models import Flow, FlowStatus, GapAnalysis, Risk, RunResult, StateNode, Transition
from flowscout.tcms import TcmsFileError, TcmsItem

SHARED = tcms_review.SHARED
CASES = [TcmsItem("TC-1", "Order is saved"), TcmsItem("TC-2", "Order is removed"), TcmsItem("TC-3", "Unrelated thing")]
# {case title: {word of a unit's text: score}}; the first word found in the unit's text decides
SCORES = {"Order is saved": {"Confirm order": 0.80, "Save order": 0.90, "Delete order": 0.50},
          "Order is removed": {"Delete order": 0.95, "Save order": 0.20},
          "Unrelated thing": {"Delete order": 0.30, "Save order": 0.10}}


def tx(label, risk=Risk.MUTATING):
    return Transition(from_fp="s", to_fp="e", action_label=label, action_norm_signature=label.lower(), risk=risk)


def make_run(config=None):
    """Every flow opens the menu; 1 saves, 2 saves and confirms, 3 only looks, 4 deletes."""
    run = RunResult(project="p", start_url="http://x.test/",
                    config={"embeddings": {"enabled": True}} if config is None else config)
    run.states["e"] = StateNode(fingerprint="e", url_pattern="http://x.test/done", raw_url="http://x.test/done", title="t")
    steps = [["Save order"], ["Save order", "Confirm order"], ["Open about"], ["Delete order"]]
    run.flows = [Flow(id=i, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", end_state_fp="e",
                      transitions=[tx("Open menu", Risk.SAFE)]
                      + [tx(s, Risk.SAFE if s == "Open about" else Risk.MUTATING) for s in names])
                 for i, names in enumerate(steps, 1)]
    return run


def identity(run, flow_id):
    return flow_identity(next(f for f in run.flows if f.id == flow_id), run.states, None)


@pytest.fixture
def method(monkeypatch, tmp_path):
    """Scores from the table above instead of a service; the project folder is a temporary one."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(gap_analysis, "_embed_dict", lambda run, texts, provider: dict(texts))

    def score(unit_text, case_text):
        for title, words in SCORES.items():
            if case_text.startswith(title):
                return next((value for word, value in words.items() if word in unit_text), 0.0)
        return 0.0
    monkeypatch.setattr(gap_analysis, "cosine_similarity", score)


def analyse(run=None, state=None, cases=CASES):
    return gap_analysis.analyze_gaps(run or make_run(), cases, tcms_source="t.csv", project_state=state)


def by_flow(gap):
    return {x.flow_id: x for x in gap.flow_coverage}


def by_case(gap):
    return {x.tcms_id: x for x in gap.tcms_coverage}


def empty_state():
    return project_state.load("p")


# ------------------------------------------------------------------------------------------------ what is proposed
def test_a_method_only_proposes_and_a_weak_candidate_changes_nothing(method):
    run = make_run()
    gap = analyse(run)
    flows, cases = by_flow(gap), by_case(gap)
    assert {i: x.status for i, x in flows.items()} == {1: "possible", 2: "possible", 3: "gap", 4: "possible"}
    assert {i: x.status for i, x in cases.items()} == {"TC-1": "possible", "TC-2": "possible", "TC-3": "not_found"}
    s = gap.summary()
    assert (s["flows_covered"], s["tcms_covered"], s["flows_possible"], s["flows_gap"]) == (0, 0, 3, 1)
    weak = cases["TC-3"].candidates
    assert weak and not any(c["possible"] for c in weak) and len(weak) == 3
    assert all(len(c.candidates) <= 3 for c in gap.tcms_coverage)
    assert not any(p["id"] == "TC-3" for x in gap.flow_coverage for p in x.possible)


def test_the_shorter_flow_of_two_above_the_threshold_comes_first_and_the_wider_one_is_marked_part(method):
    run = make_run()
    # the wider flow scores higher, and still comes second
    SCORES["Order is saved"] = {"Confirm order": 0.95, "Save order": 0.90, "Delete order": 0.50}
    try:
        first, second = by_case(analyse(run))["TC-1"].candidates[:2]
    finally:
        SCORES["Order is saved"] = {"Confirm order": 0.80, "Save order": 0.90, "Delete order": 0.50}
    assert (first["identity"], second["identity"]) == (identity(run, 1), identity(run, 2))
    assert (first["suggested"], second["suggested"]) == ("", "part")
    assert first["score"] == 0.90 and second["score"] == 0.95          # the order changes, not the numbers


def unit(name, mutations=(), steps=1):
    return tcms_review.Unit(name, 1, name, ["x"] * steps, frozenset(mutations))


def test_ranking_promotes_only_above_the_threshold_and_keeps_one_per_identity():
    wide, narrow = unit("wide", {"a", "b"}), unit("narrow", {"a"})
    assert [u.identity for _, u in tcms_review.ranked([(0.9, wide), (0.8, narrow)], 0.74)] == ["narrow", "wide"]
    assert [u.identity for _, u in tcms_review.ranked([(0.9, wide), (0.7, narrow)], 0.74)] == ["wide", "narrow"]
    nothing = unit("nav")
    assert [u.identity for _, u in tcms_review.ranked([(0.9, wide), (0.8, nothing)], 0.74)] == ["wide", "nav"]
    long, short = unit("long", {"a"}, 3), unit("short", {"a"}, 1)
    assert [u.identity for _, u in tcms_review.ranked([(0.9, long), (0.8, short)], 0.74)] == ["short", "long"]
    again = unit("wide", {"a", "b"})
    assert [s for s, _ in tcms_review.ranked([(0.5, wide), (0.9, again)], 0.74)] == [0.9]
    assert len(tcms_review.ranked([(0.1 * i, unit(f"u{i}")) for i in range(9)], 0.74)) == 3


def test_the_units_are_the_drafts_the_navigation_and_the_shared_steps():
    run = make_run()
    units = {u.identity: u for u in tcms_review.units(run)}
    assert units[SHARED].flow_id == -1 and any("Open menu" in s for s in units[SHARED].steps)
    assert units[identity(run, 3)].title.startswith("Open the ") and units[identity(run, 3)].title.endswith(" page")
    assert not any("Open menu" in s for s in units[identity(run, 1)].steps)
    assert {identity(run, i) for i in (1, 2, 4)} <= set(units)


# ------------------------------------------------------------------------------------------- what a person said
def test_only_a_confirmation_covers_and_part_covers_in_part(method):
    run, state = make_run(), empty_state()
    state.confirm_tcms_link(identity(run, 1), "TC-1", "whole", CASES[0].case_hash())
    state.confirm_tcms_link(identity(run, 4), "TC-2", "part", CASES[1].case_hash())
    gap = analyse(run, state)
    assert (by_flow(gap)[1].status, by_case(gap)["TC-1"].status) == ("covered", "covered")
    assert (by_flow(gap)[4].status, by_case(gap)["TC-2"].status) == ("partial", "partial")
    assert by_case(gap)["TC-1"].candidates == []                        # covered whole: nothing left to propose
    s = gap.summary()
    assert (s["flows_covered"], s["flows_partial"], s["flows_confirmed"]) == (1, 1, 2)


def test_a_case_that_changed_since_is_not_counted_and_says_review_again(method):
    run, state = make_run(), empty_state()
    state.confirm_tcms_link(identity(run, 1), "TC-1", "whole", "an older text")
    gap = analyse(run, state)
    case = by_case(gap)["TC-1"]
    assert case.status == "possible" and case.links[0]["changed"] and by_flow(gap)[1].status != "covered"
    assert "1 confirmed case(s) changed since: review again" in gap.status
    assert all(c["identity"] != identity(run, 1) for c in case.candidates)     # it is listed as the link already


def test_a_refused_pair_is_not_proposed_again_until_the_case_changes(method):
    run, state = make_run(), empty_state()
    state.refuse_tcms_link(identity(run, 1), "TC-1", CASES[0].case_hash())
    case = by_case(analyse(run, state))["TC-1"]
    assert case.refused == [identity(run, 1)] and identity(run, 1) not in [c["identity"] for c in case.candidates]
    state.refuse_tcms_link(identity(run, 1), "TC-1", "an older text")
    case = by_case(analyse(run, state))["TC-1"]
    assert case.refused == [] and identity(run, 1) in [c["identity"] for c in case.candidates]


def test_with_no_method_a_person_can_still_link_by_hand(method):
    run = make_run({})
    state = empty_state()
    state.confirm_tcms_link(identity(run, 1), "TC-1", "whole", CASES[0].case_hash())
    gap = analyse(run, state)
    assert by_case(gap)["TC-1"].status == "covered" and by_flow(gap)[1].status == "covered"
    assert by_case(gap)["TC-2"].status == "not_compared" and by_flow(gap)[4].status == "not_compared"
    assert gap.method == "" and "not compared (embeddings off)" in gap.status


def test_one_link_of_the_old_format_reads_as_a_whole_link_and_an_empty_record_is_written_as_before(method):
    path = project_state.state_path("p")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"project": "p", "flows": {
        "abc": {"identity": "abc", "tcms_id": "TC-1", "confirmed_at": "2026-12-01T00:00:00Z"},
        "def": {"identity": "def", "tcms_id": None}}}), encoding="utf-8")
    state = project_state.load("p")
    assert state.flows["abc"].tcms_links == [{"id": "TC-1", "covers": "whole", "confirmed_at": "2026-12-01T00:00:00Z",
                                              "case_sha256": ""}]
    assert state.confirmed_identity_for_tcms("TC-1") == "abc"
    project_state.save(state)
    stored = json.loads(path.read_text(encoding="utf-8"))["flows"]
    assert "tcms_links" in stored["abc"] and "tcms_links" not in stored["def"] and "tcms_refused" not in stored["abc"]


def test_one_flow_may_hold_several_cases(method):
    state = empty_state()
    state.confirm_tcms_link("abc", "TC-1")
    state.confirm_tcms_link("abc", "TC-2", "part")
    state.confirm_tcms_link("abc", "TC-1", "part")                       # the newer word on a case replaces the older
    assert [(x["id"], x["covers"]) for x in state.flows["abc"].tcms_links] == [("TC-2", "part"), ("TC-1", "part")]
    assert state.remove_tcms_link("abc", "TC-2") and not state.remove_tcms_link("abc", "TC-2")
    state.refuse_tcms_link("abc", "TC-1", "h")
    assert state.flows["abc"].tcms_links == [] and [x["id"] for x in state.flows["abc"].tcms_refused] == ["TC-1"]
    state.confirm_tcms_link("abc", "TC-1")
    assert state.flows["abc"].tcms_refused == []


# ------------------------------------------------------------------------------------------------------ review.csv
def review(tmp_path, run=None, state=None, cases=CASES, name="out"):
    run = run or make_run()
    out = tmp_path / name
    out.mkdir(exist_ok=True)
    gap = analyse(run, state, cases)
    said = tcms_review.write_review(out, gap, run)
    rows = list(csv.DictReader(io.StringIO((out / "review.csv").read_bytes().decode("utf-8-sig"), newline="")))
    return out, rows, said


def test_review_csv_lists_every_case_with_an_empty_decision(method, tmp_path):
    run, state = make_run(), empty_state()
    state.confirm_tcms_link(identity(run, 1), "TC-1", "part", CASES[0].case_hash())
    state.refuse_tcms_link(identity(run, 4), "TC-2", CASES[1].case_hash())
    out, rows, said = review(tmp_path, run, state)
    raw = (out / "review.csv").read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf") and raw.count(b"\r\n") == len(rows) + 1
    assert list(rows[0]) == tcms_review.COLUMNS and said == []
    assert {r["case_id"] for r in rows} == {"TC-1", "TC-2", "TC-3"} and not any(r["decision"] for r in rows)
    mine = [r for r in rows if r["case_id"] == "TC-1"]
    assert mine[0]["status"] == "confirmed in part" and mine[0]["identity"] == identity(run, 1)
    assert [r["status"] for r in rows if r["case_id"] == "TC-2" and r["status"] == "refused"] == ["refused"]
    assert {r["status"] for r in rows if r["case_id"] == "TC-3"} == {"weak similarity"}
    listed = (out / "review_flows.csv").read_text(encoding="utf-8-sig")
    assert all(identity(run, i) in listed for i in (1, 2, 3, 4)) and SHARED in listed


def test_a_case_with_nothing_proposed_has_a_row_to_type_into(method, tmp_path):
    _, rows, _ = review(tmp_path, make_run({}))
    assert [(r["case_id"], r["identity"], r["status"]) for r in rows] == [
        (c.id, "", "not compared") for c in CASES]
    assert all(r["case_hash"] for r in rows)


def test_a_case_whose_only_row_would_be_a_refusal_still_has_one_to_type_into(method, tmp_path):
    run, state = make_run({}), empty_state()
    state.refuse_tcms_link(identity(run, 1), "TC-1", CASES[0].case_hash())
    _, rows, _ = review(tmp_path, run, state)
    assert [r["status"] for r in rows if r["case_id"] == "TC-1"] == ["refused", "not compared"]


def test_a_cell_that_would_be_a_formula_is_text(method, tmp_path):
    assert [tcms_review.cell(v) for v in ("=1+1", "+a", "-b", "@c", "plain", "0.5")] == [
        "'=1+1", "'+a", "'-b", "'@c", "plain", "0.5"]
    assert tcms_review.uncell("'=1+1") == "=1+1" and tcms_review.uncell("'quoted") == "'quoted"
    _, rows, _ = review(tmp_path, cases=[TcmsItem("=HYPERLINK(1)", "@cmd")])
    assert rows[0]["case_id"] == "'=HYPERLINK(1)" and rows[0]["case_title"] == "'@cmd"


def test_an_answered_review_is_moved_aside_and_an_unanswered_one_is_replaced(method, tmp_path):
    out, _, _ = review(tmp_path)
    _, _, said = review(tmp_path)
    assert said == [] and list(out.glob("review.before-*.csv")) == []
    path = out / "review.csv"
    answered = path.read_bytes().replace(b",possible,,", b",possible,yes,", 1)
    assert answered != path.read_bytes()
    path.write_bytes(answered)
    _, rows, said = review(tmp_path)
    kept = list(out.glob("review.before-*.csv"))
    assert len(kept) == 1 and kept[0].read_bytes() == answered and kept[0].name in said[0]
    assert not any(r["decision"] for r in rows)


# ------------------------------------------------------------------------------------------------------ confirm
def answered(out: Path, answers: list, encoding="utf-8-sig", delimiter=","):
    """answers: [(case id, identity, decision)]; the case hash is left to the file's other rows."""
    rows = list(csv.DictReader(io.StringIO((out / "review.csv").read_bytes().decode("utf-8-sig"), newline="")))
    for case_id, ident, decision in answers:
        row = next((r for r in rows if r["case_id"] == case_id and r["identity"] == ident and not r["decision"]), None)
        if row is None:
            row = dict.fromkeys(tcms_review.COLUMNS, "")
            row.update(case_id=case_id, identity=ident)
            rows.append(row)
        row["decision"] = decision
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, tcms_review.COLUMNS, delimiter=delimiter)
    writer.writeheader()
    writer.writerows(rows)
    (out / "review.csv").write_bytes(buffer.getvalue().encode(encoding))
    return str(out / "review.csv")


def test_confirm_writes_every_decision_after_a_byte_copy_of_the_state(method, tmp_path, capsys):
    run = make_run()
    state = empty_state()
    state.confirm_tcms_link(identity(run, 4), "TC-2")
    project_state.save(state)
    before = project_state.state_path("p").read_bytes()
    out, _, _ = review(tmp_path, run)
    path = answered(out, [("TC-1", identity(run, 1), "Yes"), ("TC-1", identity(run, 2), "part"),
                          ("TC-3", identity(run, 4), "no"), ("TC-2", identity(run, 4), "remove")])
    cli.main(["confirm", "--project", "p", "--file", path])
    after = project_state.load("p")
    assert [(x["id"], x["covers"], x["case_sha256"]) for x in after.flows[identity(run, 1)].tcms_links] == [
        ("TC-1", "whole", CASES[0].case_hash())]
    assert after.flows[identity(run, 2)].tcms_links[0]["covers"] == "part"
    assert after.flows[identity(run, 4)].tcms_links == []
    assert [x["id"] for x in after.flows[identity(run, 4)].tcms_refused] == ["TC-3"]
    backups = list(project_state.state_path("p").parent.glob("*.before-confirm-*"))
    assert len(backups) == 1 and backups[0].read_bytes() == before
    assert "4 decision(s) written" in capsys.readouterr().err


def test_a_flow_key_and_a_file_saved_by_excel_in_another_form_are_read(method, tmp_path):
    run = make_run()
    out, _, _ = review(tmp_path, run)
    path = answered(out, [("TC-1", identity(run, 1) + ".2", "yes")], encoding="cp1251", delimiter=";")
    cli.main(["confirm", "--project", "p", "--file", path, "--run", str(write_run(tmp_path, run)),
              "--tcms-encoding", "cp1251"])
    assert project_state.load("p").flows[identity(run, 1)].tcms_links[0]["id"] == "TC-1"


def write_run(tmp_path, run, name="run"):
    d = tmp_path / name
    d.mkdir(exist_ok=True)
    (d / "flows.json").write_text(json.dumps(run.to_json()), encoding="utf-8")
    return d


@pytest.mark.parametrize("bad, said", [
    (("TC-1", "0000000000000000", "yes"), "unknown flow identity"),
    (("TC-1", "", "yes"), "no flow identity"),
    (("TC-9", SHARED, "yes"), "unknown case id"),
    (("TC-1", SHARED, "maybe"), "is not one of"),
])
def test_one_bad_row_and_nothing_is_written(method, tmp_path, capsys, bad, said):
    run = make_run()
    out, _, _ = review(tmp_path, run)
    path = answered(out, [("TC-1", identity(run, 1), "yes"), bad])
    with pytest.raises(SystemExit) as stop:
        cli.main(["confirm", "--project", "p", "--file", path])
    err = capsys.readouterr().err
    assert stop.value.code == 2 and said in err and "nothing was written" in err and "Traceback" not in err
    assert not project_state.state_path("p").exists()


def test_two_decisions_for_one_pair_and_a_file_that_is_no_review_are_refused(method, tmp_path):
    run = make_run()
    out, _, _ = review(tmp_path, run)
    path = answered(out, [("TC-1", identity(run, 1), "yes"), ("TC-1", identity(run, 1), "no")])
    known = {identity(run, 1)}
    with pytest.raises(TcmsFileError, match="two decisions for case TC-1"):
        tcms_review.read_decisions(path, known)
    (tmp_path / "other.csv").write_text("id,title\n1,x\n", encoding="utf-8")
    with pytest.raises(TcmsFileError, match="not a review.csv"):
        tcms_review.read_decisions(str(tmp_path / "other.csv"), known)


def test_a_review_with_no_decision_writes_nothing(method, tmp_path, capsys):
    out, _, _ = review(tmp_path)
    cli.main(["confirm", "--project", "p", "--file", str(out / "review.csv")])
    assert "nothing written" in capsys.readouterr().err and not project_state.state_path("p").exists()


def test_confirm_one_link_in_part_and_take_it_away(method, tmp_path, capsys):
    Path("t.csv").write_text("ID,Title\nTC-1,Order is saved\n", encoding="utf-8")
    cli.main(["confirm", "--project", "p", "--identity", "abc.2", "--tcms-id", "TC-1", "--part", "--tcms", "t.csv"])
    link = project_state.load("p").flows["abc"].tcms_links[0]
    assert (link["covers"], link["case_sha256"]) == ("part", CASES[0].case_hash())
    cli.main(["confirm", "--project", "p", "--identity", "abc", "--tcms-id", "TC-1", "--remove"])
    assert project_state.load("p").flows["abc"].tcms_links == []
    with pytest.raises(SystemExit, match="has no case TC-9"):
        cli.main(["confirm", "--project", "p", "--identity", "abc", "--tcms-id", "TC-9", "--tcms", "t.csv"])


@pytest.mark.parametrize("argv", [
    [], ["--file", "r.csv", "--identity", "abc"], ["--file", "r.csv", "--remove"],
    ["--identity", "abc", "--part"], ["--identity", "abc", "--tcms-id", "T", "--part", "--remove"]])
def test_confirm_refuses_arguments_that_do_not_say_one_thing(method, argv):
    with pytest.raises(SystemExit) as stop:
        cli.main(["confirm", "--project", "p", *argv])
    assert stop.value.code not in (0, None) and not project_state.state_path("p").exists()


# ----------------------------------------------------------------------------------- where the rest of it shows
def test_gap_writes_review_csv_and_a_later_redraw_leaves_it_alone(method, tmp_path):
    d = write_run(tmp_path, make_run())
    Path("t.csv").write_bytes("ID,Title\nTC-1,Order is saved\n".encode("cp1251"))
    cli.main(["gap", "--run", str(d), "--tcms", "t.csv", "--tcms-encoding", "cp1251"])
    written = (d / "review.csv").read_bytes()
    html = (d / "report.html").read_text(encoding="utf-8")
    assert "confirm --project p --file review.csv" in html and "Flows without a confirmed test case" in html
    (d / "review.csv").write_bytes(written + b"mine")
    run = make_run()
    cli._write_outputs(run, d, GapAnalysis.from_json(json.loads((d / "gap_analysis.json").read_text("utf-8"))))
    assert (d / "review.csv").read_bytes() == written + b"mine"


def test_codegen_drafts_what_is_only_possible_and_says_which_case(method, tmp_path):
    run = make_run()
    Path("t.csv").write_text("ID,Title\nTC-1,Order is saved\nTC-2,Order is removed\n", encoding="utf-8")
    state = empty_state()
    state.confirm_tcms_link(identity(run, 4), "TC-2", "whole", CASES[1].case_hash())
    project_state.save(state)
    possibly: dict = {}
    flows, note = codegen.select_candidate_flows(run, "t.csv", 0.74, approved_only=False, possibly=possibly)
    assert sorted(f.id for f in flows) == [1, 2, 3]      # 4 is confirmed; 3 (a gap: it goes past the shared steps) stays
    assert "TC-1" in possibly[1]
    codegen.generate(run, flows, tmp_path / "d", possibly=possibly)
    assert "Possibly covered by TC-1 Order is saved: proposed, not confirmed." in (
        tmp_path / "d" / "drafts.md").read_text(encoding="utf-8")


def test_a_new_flow_with_a_possible_case_is_tagged_with_it(method):
    run = make_run()
    project_state.record_run(make_run_without(run, 1), "old")
    report = change_detection.detect_changes(run, analyse(run))
    new = [e for e in report.events if e.kind == "new"]
    assert [e.tcms_id for e in new] == ["TC-1"]


def make_run_without(run, flow_id):
    other = make_run()
    other.flows = [f for f in other.flows if f.id != flow_id]
    return other


def test_a_saved_analysis_that_covered_without_a_confirmation_reads_as_possible():
    doc = {"tcms_source": "t", "threshold": 0.74, "status": "ran",
           "flow_coverage": [{"flow_id": 1, "status": "covered", "matched_tcms_id": "T", "matched_tcms_title": "t",
                              "score": 0.9, "action_matches": []},
                             {"flow_id": 2, "status": "covered", "matched_tcms_id": "T", "matched_tcms_title": "t",
                              "score": 1.0, "confirmed": True}],
           "tcms_coverage": [{"tcms_id": "T", "tcms_title": "t", "status": "partial", "matched_flow_id": 1,
                              "score": 0.9, "match_group": "x"}]}
    gap = GapAnalysis.from_json(doc)
    assert [x.status for x in gap.flow_coverage] == ["possible", "covered"] and gap.tcms_coverage[0].status == "possible"


def test_the_web_api_confirms_in_part_and_removes(method):
    from fastapi.testclient import TestClient
    from flowscout.web import app
    client = TestClient(app.app)
    url = "/api/projects/p/confirm"
    assert client.post(url, json={"identity": "abc.2", "tcms_id": "TC-1", "covers": "part"}).status_code == 200
    assert project_state.load("p").flows["abc"].tcms_links[0]["covers"] == "part"
    assert client.post(url, json={"identity": "abc", "tcms_id": "TC-1", "covers": "half"}).status_code == 400
    assert client.post(url, json={"identity": "abc", "tcms_id": "TC-1", "remove": True}).status_code == 200
    assert project_state.load("p").flows["abc"].tcms_links == []


def test_the_web_gap_upload_reads_the_named_encoding_and_writes_review_csv(method, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from flowscout.web import app, runs
    monkeypatch.setattr(runs, "RUNS_DIR", tmp_path / "runs")
    d = tmp_path / "runs" / "r1"
    d.mkdir(parents=True)
    (d / "flows.json").write_text(json.dumps(make_run().to_json()), encoding="utf-8")
    export = "ID,Title\nTC-1,Заказ сохранён\n".encode("cp1251")
    client = TestClient(app.app)
    bad = client.post("/api/runs/r1/gap", files={"tcms": ("t.csv", export)})
    assert bad.status_code == 400 and "cp1251" in bad.text
    ok = client.post("/api/runs/r1/gap", files={"tcms": ("t.csv", export)}, data={"tcms_encoding": "cp1251"})
    assert ok.status_code == 200, ok.text
    assert "Заказ сохранён" in (d / "review.csv").read_text(encoding="utf-8-sig")


def test_a_composed_path_is_a_unit_that_can_be_linked(method, tmp_path):
    from tests import test_paths as walked
    from flowscout import paths as paths_module
    run = walked.make_run(walked.TO_CHECKOUT, walked.EMPTY_PURCHASE, walked.LIST_ADD, walked.LONG_ADD,
                          config={"embeddings": {"enabled": True}})
    paths_module.write(run, tmp_path, paths_module.build(run, walked.shop()))
    loaded, why = paths_module.load(run, tmp_path)
    assert why == ""
    own = {flow_identity(f, run.states, None) for f in run.flows}
    composed = [u for u in tcms_review.units(run, paths=loaded) if u.identity not in own and u.identity != SHARED]
    assert composed and all(u.flow_id == -1 and u.mutations for u in composed)
    assert {u.identity for u in composed} & {u.identity for u in tcms_review.units(run)} == set()
    SCORES["Buy it"] = {"Buy an item": 0.9}
    try:
        gap = analyse_with_paths(run, loaded)
    finally:
        del SCORES["Buy it"]
    candidate = gap.tcms_coverage[0].candidates[0]
    assert candidate["identity"] in {u.identity for u in composed} and candidate["flow_id"] is None
    tcms_review.write_review(tmp_path, gap, run, loaded)
    rows = list(csv.DictReader(io.StringIO((tmp_path / "review.csv").read_bytes().decode("utf-8-sig"), newline="")))
    assert rows[0]["flow_title"].startswith("Buy an item") and rows[0]["steps"]


def analyse_with_paths(run, loaded):
    return gap_analysis.analyze_gaps(run, [TcmsItem("B", "Buy it")], tcms_source="t.csv", paths=loaded)


def test_what_only_a_person_named_is_never_missing_nor_orphaned(method):
    from flowscout import state_rebase
    run = make_run()
    project_state.record_run(run, "first")
    state = empty_state()
    state.confirm_tcms_link("composed0000", "TC-1", "whole", "h")
    state.confirm_tcms_link(SHARED, "TC-2", "part", "h")
    project_state.save(state)
    report = change_detection.detect_changes(make_run())
    assert report.summary()["missing"] == 0 and not [e for e in report.events if e.kind != "new"]
    plan = state_rebase.make_plan(empty_state(), make_run(), "run", allow_unknown_build=True)
    assert plan.orphaned == [] and plan.dropped == []
    state_rebase.apply_plan(plan, empty_state())
    after = project_state.load("p")
    assert after.flows["composed0000"].tcms_links[0]["id"] == "TC-1" and after.flows[SHARED].tcms_id == "TC-2"


def test_a_flow_named_before_a_run_recorded_it_is_new_with_its_case(method):
    run = make_run()
    project_state.record_run(make_run_without(run, 1), "old")
    state = empty_state()
    state.confirm_tcms_link(identity(run, 1), "TC-3")
    project_state.save(state)
    events = change_detection.detect_changes(run).events
    assert [(e.kind, e.tcms_id) for e in events] == [("new", "TC-3")]
