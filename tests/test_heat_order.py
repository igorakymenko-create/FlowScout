"""Step 1 of the integration plan: drafts and the report's gap section ordered by production traffic.

Presentation only: the ORDER changes, never the numbers of the drafts and never what gap analysis decided. The count a
flow carries is the calls of its LAST step: a weak estimate of how often the flow is walked, and every line that shows a
count says so. Without `production_heat` every output is byte for byte what it was (the goldens in tests/golden/step1
were written by the code before this change)."""
import csv
import io
import json
import re
from pathlib import Path

import pytest

from flowscout import codegen, heat, report
from flowscout.cli import main
from flowscout.models import (Flow, FlowCoverage, FlowStatus, GapAnalysis, Risk, RunResult, StateNode, Transition)

GOLDEN = Path(__file__).parent / "golden" / "step1"


def tx(label, sig, risk=Risk.MUTATING):
    return Transition(from_fp="s1", to_fp="s2", action_label=label, action_norm_signature=sig, risk=risk)


def build_run(production_heat=None):
    """Flow 9 first and not worth a test (a safe click); then 1..5, each its own mutating step."""
    run = RunResult(project="p", start_url="https://app.test/", config={"allowed_domains": ["app.test"], "limits": {}})
    for fp, url in (("s1", "https://app.test/"), ("s2", "https://app.test/done")):
        run.states[fp] = StateNode(fingerprint=fp, url_pattern=url, raw_url=url, title=fp, candidates=[])
    run.flows = [Flow(id=9, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="",
                      transitions=[tx("Open the about page", "about", Risk.SAFE)])]
    run.flows += [Flow(id=i, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="",
                       transitions=[tx(f"Do thing {i}", f"sig-{i}")]) for i in range(1, 6)]
    run.production_heat = production_heat
    return run


def row(flow_id, count, confidence="high", rank=None, hot=False, call="POST /api/x", note=""):
    return {"flow_id": flow_id, "label": f"Do thing {flow_id}", "of": call, "call": call, "count": count,
            "confidence": confidence, "route": "/api/x", "shared_by": 0, "note": note, "rank": rank, "hot": hot}


def heat_doc(rows, warnings=()):
    """What `heat.analyze` stores, with the parts the whole report reads left empty."""
    return {"format": heat.FORMAT, "source": "test", "query": "q", "sampled": False, "traffic": "", "gateway_checked": True,
            "rule": heat.RULE, "period": {"from": "2026-12-01T00:00:00Z", "to": "2026-12-02T00:00:00Z"},
            "file": {"name": "traffic.json", "sha256": "0" * 64, "read_options": {}, "written_by": ""},
            "excluded_windows": [], "warnings": list(warnings),
            "settings": {"hot_quantile": 0.9, "hot_threshold": 500, "min_count": 0, "ignore_routes": []},
            "rows": {"total": 5, "used": 5, "ignored": 0, "without_route": 0, "requests_used": 600, "requests_ignored": 0},
            "flows": rows, "steps": [], "steps_total": 0, "shared_calls": [], "unseen": [], "unseen_total": 0, "calls": {}}


# flow 2 is the busiest, 4 next, 1 third; 3 has a shared call, 5 only a page route (low) with the biggest number of all
ROWS = [row(2, 500, rank=1, hot=True), row(4, 70, "medium", rank=2), row(1, 10, rank=3),
        row(3, 900, "shared", note="shared by 3 steps"), row(5, 9999, "low", note="page route only")]


def ids(flows):
    return [f.id for f in flows]


# ------------------------------------------------------------------------------------------------ order_flows
def test_without_heat_the_flows_come_back_as_given_and_no_records():
    run = build_run()
    assert heat.order_flows(run, run.flows) == (run.flows, {})
    assert heat.order_summary(run, {}) is None
    run.production_heat = {"flows": []}
    assert heat.order_flows(run, run.flows) == (run.flows, {})


def test_ranked_flows_come_first_by_count_the_rest_in_crawl_order():
    run = build_run(heat_doc(ROWS))
    ordered, records = heat.order_flows(run, run.flows)
    assert ids(ordered) == [2, 4, 1, 9, 3, 5]                        # 9 has no row at all: it stays where it was
    assert [records[i]["ranked"] for i in (2, 4, 1, 9, 3, 5)] == [True, True, True, False, False, False]


def test_low_shared_and_none_never_outrank_a_real_count():
    run = build_run(heat_doc([row(1, 1, rank=1), row(2, 99999, "low"), row(3, 99999, "shared"), row(4, 99999, "none")]))
    assert ids(heat.order_flows(run, run.flows)[0])[0] == 1
    # a row that says high but has no rank (the file's count was under the minimum) is not ranked either
    run = build_run(heat_doc([row(1, 5, rank=None), row(2, 1, rank=1)]))
    assert ids(heat.order_flows(run, run.flows)[0])[:3] == [2, 9, 1]


def test_equal_counts_keep_crawl_order():
    run = build_run(heat_doc([row(4, 50, rank=1), row(2, 50, rank=1), row(3, 50, rank=1)]))
    assert ids(heat.order_flows(run, run.flows)[0])[:3] == [2, 3, 4]


def test_a_flow_outside_the_selection_is_ignored_and_none_is_dropped():
    run = build_run(heat_doc(ROWS))
    chosen = [f for f in run.flows if f.id in (1, 3, 9)]
    ordered, records = heat.order_flows(run, chosen)
    assert ids(ordered) == [1, 9, 3] and set(records) == {1, 3, 9}
    assert heat.order_flows(run, []) == ([], {})


def test_order_flows_does_not_touch_the_run_or_its_flows():
    run = build_run(heat_doc(ROWS))
    before = json.dumps(run.to_json(), sort_keys=True)
    flows = list(run.flows)
    heat.order_flows(run, flows)
    assert run.flows == flows and json.dumps(run.to_json(), sort_keys=True) == before


def test_a_count_is_always_shown_with_the_weak_wording_and_an_unranked_flow_says_why():
    run = build_run(heat_doc(ROWS))
    _, records = heat.order_flows(run, run.flows)
    for i in (2, 4, 1):
        text = heat.record_text(records[i])
        assert "weak estimate" in text and "last step" in text and f"{records[i]['count']} calls" in text, text
    assert "rank 1 of 3" in heat.record_text(records[2]) and ", hot" in heat.record_text(records[2])
    assert ", hot" not in heat.record_text(records[4])
    for i, why in ((3, "shared by 3 steps"), (5, "page route only"), (9, "not in the traffic matching")):
        text = heat.record_text(records[i])
        assert "no usable count" in text and why in text and "crawl order" in text and "weak" not in text, text
    assert heat.record_text(None) == ""


def test_the_summary_names_file_period_and_how_many_have_a_count_and_carries_the_files_warnings():
    run = build_run(heat_doc(ROWS, warnings=["the counts are sampled"]))
    _, records = heat.order_flows(run, run.flows)
    s = heat.order_summary(run, records)
    assert (s["file"], s["from"], s["to"], s["ranked"], s["of"]) == ("traffic.json", "2026-12-01T00:00:00Z",
                                                                     "2026-12-02T00:00:00Z", 3, 6)
    assert s["warnings"] == ["the counts are sampled"]
    text = heat.summary_text(s)
    assert "traffic.json" in text and "2026-12-01" in text and "3 of 6" in text and "weak estimate" in text


# ----------------------------------------------------------------------------------------------------- codegen
def generate(tmp_path, run, name="out", **kw):
    out = tmp_path / name
    summary = codegen.generate(run, run.flows, out, **kw)
    return summary, {f: (out / f).read_text(encoding="utf-8") for f in ("drafts.md", "drafts.csv", "test_flowscout_drafts.py")}


def md_ids(text):
    return re.findall(r"^## (TC-DRAFT-\d+):", text, re.M)


def test_without_heat_the_three_files_are_what_they_were(tmp_path):
    summary, files = generate(tmp_path, build_run())
    for name, text in files.items():
        assert text == (GOLDEN / f"{name}.golden").read_text(encoding="utf-8"), name
    assert summary["order"] is None and "Order" not in files["drafts.md"] and "prod_count" not in files["drafts.csv"]


def test_order_crawl_is_the_same_as_no_heat_whatever_the_run_holds(tmp_path):
    _, plain = generate(tmp_path, build_run(), "a")
    summary, crawl = generate(tmp_path, build_run(heat_doc(ROWS)), "b", order="crawl")
    assert crawl == plain and summary["order"] is None


def test_with_heat_the_drafts_are_listed_by_traffic_and_keep_their_crawl_order_numbers(tmp_path):
    _, plain = generate(tmp_path, build_run(), "a")
    summary, hot = generate(tmp_path, build_run(heat_doc(ROWS, ["the counts are sampled"])), "b")
    assert md_ids(plain["drafts.md"]) == ["TC-DRAFT-2", "TC-DRAFT-3", "TC-DRAFT-4", "TC-DRAFT-5", "TC-DRAFT-6"]
    # flows 2, 4, 1 first (TC-DRAFT-3, -5, -2), then 3 and 5 in crawl order (-4, -6); flow 9 is not worth a test
    assert md_ids(hot["drafts.md"]) == ["TC-DRAFT-3", "TC-DRAFT-5", "TC-DRAFT-2", "TC-DRAFT-4", "TC-DRAFT-6"]
    for title in ("Do thing 1", "Do thing 2", "Do thing 3", "Do thing 4", "Do thing 5"):    # each id still names its own flow
        assert re.search(rf"## (TC-DRAFT-\d+): {title}\n", plain["drafts.md"]).group(1) == \
            re.search(rf"## (TC-DRAFT-\d+): {title}\n", hot["drafts.md"]).group(1)
    assert summary["order"]["ranked"] == 3 and summary["order"]["of"] == 6


def test_the_markdown_says_the_order_the_source_the_warning_and_the_weak_wording_next_to_each_count(tmp_path):
    _, hot = generate(tmp_path, build_run(heat_doc(ROWS, ["the counts are sampled"])))
    md = hot["drafts.md"]
    assert "**Order:** ordered by production traffic from traffic.json (2026-12-01T00:00:00Z to 2026-12-02T00:00:00Z)" in md
    assert "not in numeric order" in md and "Traffic file warning: the counts are sampled" in md
    sections = md.split("\n## ")[1:]
    assert len(sections) == 5
    for sec in sections[:3]:
        assert re.search(r"production: \d+ calls of POST /api/x, rank \d of 3", sec) and "weak estimate" in sec, sec
    for sec in sections[3:]:
        assert "production: no usable count" in sec and "weak estimate" not in sec, sec


def test_the_csv_gets_two_columns_filled_only_where_there_is_a_count(tmp_path):
    _, hot = generate(tmp_path, build_run(heat_doc(ROWS)))
    rows = [r for r in csv.reader(io.StringIO(hot["drafts.csv"])) if r]      # (a blank row between lines: Windows writes CR CR LF)
    assert rows[0] == ["id", "title", "steps", "prod_count", "prod_rank"]
    assert [(r[0], r[3], r[4]) for r in rows[1:]] == [("TC-DRAFT-3", "500", "1"), ("TC-DRAFT-5", "70", "2"),
                                                       ("TC-DRAFT-2", "10", "3"), ("TC-DRAFT-4", "", ""), ("TC-DRAFT-6", "", "")]


def test_the_pytest_file_follows_the_same_order_and_comments_each_count(tmp_path):
    _, plain = generate(tmp_path, build_run(), "a")
    _, hot = generate(tmp_path, build_run(heat_doc(ROWS)), "b")
    names = lambda t: re.findall(r"^def (test_\w+)\(", t, re.M)
    assert names(plain["test_flowscout_drafts.py"]) == [f"test_tc_draft_{i}" for i in (1, 2, 3, 4, 5)]
    assert names(hot["test_flowscout_drafts.py"]) == [f"test_tc_draft_{i}" for i in (2, 4, 1, 3, 5)]
    py = hot["test_flowscout_drafts.py"]
    assert "# Order: ordered by production traffic from traffic.json" in py
    assert py.count("# production: ") == 5 and py.count("weak estimate") == 3 + 1       # three counts, plus the order line
    compile(py, "drafts", "exec")                                                      # still a Python file


def test_numbering_quirk_that_is_older_than_this_step_is_untouched(tmp_path):
    """drafts.md and drafts.csv number by position among ALL selected flows (a flow not worth a test still takes a
    number), the pytest file by position among the test-worthy ones, so the two disagree whenever a not-worthy flow
    comes first. Found while writing step 1; not changed here (it would change every existing output); in ROADMAP."""
    _, files = generate(tmp_path, build_run())
    assert md_ids(files["drafts.md"])[0] == "TC-DRAFT-2" and "def test_tc_draft_1(" in files["test_flowscout_drafts.py"]


def test_only_the_flows_handed_in_are_drafted_however_hot_the_rest_are(tmp_path):
    run = build_run(heat_doc(ROWS))
    out = tmp_path / "o"
    codegen.generate(run, [f for f in run.flows if f.id in (1, 3)], out)
    md = (out / "drafts.md").read_text(encoding="utf-8")
    assert "Do thing 1" in md and "Do thing 3" in md and "Do thing 2" not in md and "Do thing 4" not in md
    assert md_ids(md) == ["TC-DRAFT-1", "TC-DRAFT-2"]            # 1 is counted, 3 is not; ids are positions in what was handed in


def test_a_traffic_file_that_names_flows_the_run_does_not_have_does_not_break_codegen(tmp_path):
    run = build_run(heat_doc([row(77, 5, rank=1), row(2, 1, rank=2)]))
    _, files = generate(tmp_path, run)
    assert md_ids(files["drafts.md"])[0] == "TC-DRAFT-3"


def test_the_cli_prints_the_order_line_or_says_crawl_order(tmp_path, capsys):
    run = build_run(heat_doc(ROWS, ["the counts are sampled"]))
    d = tmp_path / "run"
    d.mkdir()
    (d / "flows.json").write_text(json.dumps(run.to_json()), encoding="utf-8")
    main(["codegen", "--run", str(d), "--out", str(tmp_path / "o1")])
    err = capsys.readouterr().err
    assert "codegen: ordered by production traffic from traffic.json" in err and "traffic file warning: the counts are sampled" in err
    assert md_ids((tmp_path / "o1" / "drafts.md").read_text(encoding="utf-8"))[0] == "TC-DRAFT-3"
    main(["codegen", "--run", str(d), "--out", str(tmp_path / "o2"), "--order", "crawl"])
    err = capsys.readouterr().err
    assert "crawl order (--order crawl)" in err and "ordered by production" not in err
    assert md_ids((tmp_path / "o2" / "drafts.md").read_text(encoding="utf-8"))[0] == "TC-DRAFT-2"
    (d / "flows.json").write_text(json.dumps(build_run().to_json()), encoding="utf-8")
    main(["codegen", "--run", str(d), "--out", str(tmp_path / "o3")])
    err = capsys.readouterr().err
    assert "production" not in err and "crawl order" not in err


# ------------------------------------------------------------------------------------------------ report gap
def build_gap():
    cov = [FlowCoverage(flow_id=i, status="gap", matched_tcms_id=None, matched_tcms_title=None, score=0.0,
                        identity=f"id-{i}") for i in (1, 2, 3)]
    cov.append(FlowCoverage(flow_id=4, status="partial", matched_tcms_id=None, matched_tcms_title=None, score=0.0,
                            identity="id-4", mutating_actions=["a", "b"],
                            action_matches=[{"action": "a", "matched_tcms_id": "T-1", "matched_tcms_title": "t", "score": 0.9,
                                             "covered": True}, {"action": "b", "matched_tcms_id": None,
                                                                "matched_tcms_title": None, "score": 0.1, "covered": False}]))
    cov.append(FlowCoverage(flow_id=5, status="partial", matched_tcms_id=None, matched_tcms_title=None, score=0.0,
                            identity="id-5", mutating_actions=["a", "b"], action_matches=[
                                {"action": "a", "matched_tcms_id": "T-2", "matched_tcms_title": "t", "score": 0.9, "covered": True},
                                {"action": "b", "matched_tcms_id": None, "matched_tcms_title": None, "score": 0.1, "covered": False}]))
    cov.append(FlowCoverage(flow_id=9, status="navigation", matched_tcms_id=None, matched_tcms_title=None, score=0.0))
    return GapAnalysis(tcms_source="tcms.csv", threshold=0.74, status="ok", flow_coverage=cov, tcms_coverage=[])


def card_order(html):
    return [int(n) for n in re.findall(r'<span class="flow-id">#(\d+)</span>', html)]


def partial_order(html):
    return [int(n) for n in re.findall(r"<td>flow #(\d+)", html)]


def test_without_heat_the_gap_section_is_what_it_was():
    assert report._gap_section_html(build_gap(), build_run()) == (GOLDEN / "gap_section.html.golden").read_text(encoding="utf-8")


def test_order_crawl_gives_the_same_section_even_when_the_run_has_heat():
    plain = report._gap_section_html(build_gap(), build_run())
    assert report._gap_section_html(build_gap(), build_run(heat_doc(ROWS)), "crawl") == plain


def test_with_heat_the_gap_cards_and_the_partial_table_are_in_traffic_order_with_a_legend_and_a_line_each():
    html = report._gap_section_html(build_gap(), build_run(heat_doc(ROWS, ["the counts are sampled"])))
    assert card_order(html) == [2, 1, 3]                    # 2 (500), 1 (10), then 3 (shared: no count) in crawl order
    assert partial_order(html) == [4, 5]                    # 4 (70) counted, 5 (low) not
    assert html.count("Shown ordered by production traffic from traffic.json") == 1
    assert "Traffic file warning: the counts are sampled" in html
    assert html.count('class="flow-reason heat-line"') == 5
    assert html.count("weak estimate") == 3 + 1 + 0         # flows 2, 1 and 4 have a count; the legend says it once; none for 3, 5
    assert "no usable count" in html


def test_the_partial_table_has_its_own_order_by_traffic():
    run = build_run(heat_doc([row(5, 80, rank=1), row(4, 70, "medium", rank=2)]))
    assert partial_order(report._gap_section_html(build_gap(), build_run())) == [4, 5]
    assert partial_order(report._gap_section_html(build_gap(), run)) == [5, 4]
    assert card_order(report._gap_section_html(build_gap(), run)) == [1, 2, 3]       # no gap flow has a count: crawl order


def test_the_gap_section_decides_nothing_with_heat():
    """The same flows, the same cards and rows, whatever the traffic says: only their order and the heat lines differ."""
    plain = report._gap_section_html(build_gap(), build_run())
    hot = report._gap_section_html(build_gap(), build_run(heat_doc(ROWS)))
    assert sorted(card_order(plain)) == sorted(card_order(hot)) and sorted(partial_order(plain)) == sorted(partial_order(hot))
    stripped = re.sub(r'<p class="flow-reason heat-line">.*?</p>|<p class="subhead heat-order">.*?</p>', "", hot, flags=re.S)
    assert sorted(re.findall(r"<tr>", stripped)) == sorted(re.findall(r"<tr>", plain))


def test_a_section_with_no_gap_flows_shows_no_legend():
    gap = GapAnalysis(tcms_source="t", threshold=0.74, status="ok",
                      flow_coverage=[FlowCoverage(flow_id=1, status="covered", matched_tcms_id="T", matched_tcms_title="t", score=1.0)])
    html = report._gap_section_html(gap, build_run(heat_doc(ROWS)))
    assert "heat-order" not in html and "heat-line" not in html


def test_the_whole_report_takes_the_order_and_the_cli_flag_reaches_it(tmp_path):
    run = build_run(heat_doc(ROWS))
    assert "Shown ordered by production traffic" in report.render_html(run, build_gap())
    assert "Shown ordered by production traffic" not in report.render_html(run, build_gap(), order="crawl")
    d = tmp_path / "r"
    d.mkdir()
    (d / "flows.json").write_text(json.dumps(run.to_json()), encoding="utf-8")
    (d / "gap_analysis.json").write_text(json.dumps(build_gap().to_json()), encoding="utf-8")
    from flowscout.cli import _write_outputs
    _write_outputs(run, d, build_gap(), None, order="crawl")
    assert "Shown ordered by production traffic" not in (d / "report.html").read_text(encoding="utf-8")
    _write_outputs(run, d, build_gap(), None)
    assert "Shown ordered by production traffic" in (d / "report.html").read_text(encoding="utf-8")
