"""The embeddings service is external, so it is off unless the run's config says so."""
import json
import subprocess
from pathlib import Path

import pytest

from flowscout import cli, embeddings, gap_analysis, redaction, semantic_dedup
from flowscout.models import Flow, FlowStatus, Risk, RunResult, StateNode, Transition
from flowscout.report import render_html
from flowscout.tcms import TcmsItem

ON = {"embeddings": {"enabled": True}}


@pytest.fixture
def sent(monkeypatch):
    """A key in the environment, and every text that would have left the machine."""
    texts = []

    def post(url, body, headers):
        requests = json.loads(body)["requests"]
        texts.extend(r["content"]["parts"][0]["text"] for r in requests)
        return {"embeddings": [{"values": [1.0, 0.0]} for _ in requests]}

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(embeddings, "_post_json_with_retry", post)
    return texts


@pytest.fixture
def no_browser(monkeypatch):
    import playwright.sync_api

    import flowscout.web.app  # noqa: F401  importing it reads .env.local: the key is removed after that

    def started():
        raise AssertionError("a browser was started")

    monkeypatch.setattr(playwright.sync_api, "sync_playwright", started)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)


def make_run(config):
    states = {fp: StateNode(fingerprint=fp, url_pattern=f"http://x.test/{fp}", raw_url=f"http://x.test/{fp}", title=fp, candidates=[])
              for fp in ("a", "b", "c")}

    def step(to):
        return Transition(from_fp="a", to_fp=to, action_label=f'Click "Save {to}"', action_norm_signature="Save",
                          risk=Risk.MUTATING, risk_reason="", replay_meta="{}")

    flows = [Flow(id=i, transitions=[step(to)], status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", end_state_fp=to)
             for i, to in enumerate(("b", "c"), start=1)]
    # a withheld control: what the diagnosis of a test not found would send to be compared
    skipped = [{"state_fp": "a", "label": "Delete account", "reason": "withheld", "risk": "destructive"}]
    return RunResult(project="p", start_url="http://x.test/", config=config, states=states, flows=flows,
                     skipped_candidates=skipped, embeddings=embeddings.record(config))


def analyse(run):
    return gap_analysis.analyze_gaps(run, [TcmsItem("T1", "Save the form")], tcms_source="t.csv")


def test_only_a_json_true_turns_it_on():
    assert not embeddings.enabled({}) and not embeddings.enabled({"embeddings": {}})
    assert not embeddings.enabled({"embeddings": {"enabled": False}}) and embeddings.enabled(ON)
    for wrong in ({"enabled": "false"}, {"enabled": 1}, True, "off"):
        with pytest.raises(redaction.ConfigError):
            embeddings.enabled({"embeddings": wrong})


@pytest.mark.parametrize("config", [{}, {"embeddings": {"enabled": False}}, {"semantic_dedup": {"enabled": True}}])
def test_a_key_alone_sends_nothing(sent, config):
    run = make_run(config)
    semantic_dedup.apply_semantic_dedup(run)
    gap = analyse(run)
    assert sent == []
    assert "off in this config" in run.semantic_dedup_status and "not compared (embeddings off)" in gap.status
    assert run.embeddings == {"enabled": False}


def test_off_leaves_the_exact_state_tier_working(sent):
    run = make_run({})
    run.flows[1].end_state_fp = "b"
    semantic_dedup.apply_semantic_dedup(run)
    assert [f.status for f in run.flows] == [FlowStatus.UNIQUE, FlowStatus.DUPLICATE] and sent == []


def test_on_the_run_says_what_was_sent_and_to_whom(sent, capsys):
    run = make_run(dict(ON))
    semantic_dedup.apply_semantic_dedup(run)
    assert len(sent) == 2 and run.embeddings["texts_sent"] == 2
    analyse(run)
    assert run.embeddings == {"enabled": True, "service": "gemini", "host": "generativelanguage.googleapis.com",
                              "texts_sent": len(sent)}
    assert "sending page texts to gemini" in capsys.readouterr().err
    saved = run.to_json()
    assert saved["embeddings"] == run.embeddings and RunResult.from_json(saved).embeddings == run.embeddings
    assert f"gemini (generativelanguage.googleapis.com), {len(sent)} text(s) sent" in render_html(run)


def test_the_free_tier_note_is_said_once_per_command_also_for_a_saved_run_that_had_sent(sent, capsys):
    run = make_run(dict(ON))
    analyse(run)
    analyse(run)
    assert capsys.readouterr().err.count(embeddings.FREE_TIER_NOTE) == 1
    analyse(RunResult.from_json(run.to_json()))             # `gap` on the folder, a later command
    assert capsys.readouterr().err.count(embeddings.FREE_TIER_NOTE) == 1
    analyse(make_run({}))
    assert embeddings.FREE_TIER_NOTE not in capsys.readouterr().err


def test_the_header_says_off_and_says_when_it_was_not_recorded():
    assert "off, no text was sent" in render_html(make_run({}))
    old = make_run({}).to_json()
    del old["embeddings"]
    assert "not recorded" in render_html(RunResult.from_json(old))


def _config(**extra):
    return {"project": "p", "start_url": "http://x.test/", "allowed_domains": ["x.test"],
            "limits": {"max_depth": 2, "max_breadth_per_state": 2, "max_states": 2, "max_flows": 2},
            "handoff": {"steps": [{"seed_url": "http://x.test/", "action": "Send"}]}, **ON, **extra}


@pytest.mark.parametrize("command", ["crawl", "handoff"])
def test_on_without_a_key_warns_and_goes_on_to_the_browser(no_browser, tmp_path, monkeypatch, capsys, command):
    monkeypatch.chdir(tmp_path)
    Path("c.json").write_text(json.dumps(_config()), encoding="utf-8")
    with pytest.raises((AssertionError, SystemExit)) as stopped:
        cli.main([command, "--config", "c.json", "--out", "out", "--no-state"])
    err = capsys.readouterr().err
    assert "a browser was started" in str(stopped.value) or "a browser was started" in err
    assert "GEMINI_API_KEY is not set" in err and "warning" in err


def test_a_crawl_that_must_match_test_cases_still_stops_without_a_key(no_browser, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    Path("c.json").write_text(json.dumps(_config()), encoding="utf-8")
    Path("t.csv").write_text("ID,Title\nT1,Save\n", encoding="utf-8")
    with pytest.raises(SystemExit) as stopped:
        cli.main(["crawl", "--config", "c.json", "--out", "out", "--no-state", "--tcms", "t.csv"])
    err = capsys.readouterr().err
    assert stopped.value.code == cli.COULD_NOT_RUN and "GEMINI_API_KEY is not set" in err and not Path("out").exists()


def test_without_a_key_nothing_is_marked_or_counted_as_sent(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    run = make_run(dict(ON))
    semantic_dedup.apply_semantic_dedup(run)
    assert "skipped, GEMINI_API_KEY is not set" in run.semantic_dedup_status
    assert run.embeddings["texts_sent"] == 0 and [f.similar_to for f in run.flows] == [None, None]
    with pytest.raises(redaction.ConfigError, match="GEMINI_API_KEY"):
        analyse(run)


def test_alike_flows_are_marked_and_both_stay_in_the_record(sent):
    run = make_run(dict(ON))
    for f in run.flows:                                       # the same thing done, ending in two states
        f.transitions[0].action_label = 'Click "Save"'
    semantic_dedup.apply_semantic_dedup(run)
    assert [f.status for f in run.flows] == [FlowStatus.UNIQUE] * 2 and len(run.testable_flows()) == 2
    assert [f.similar_to for f in run.flows] == [None, 1] and "100% similar to flow #1" in run.flows[1].similar_note
    again = RunResult.from_json(run.to_json())
    assert [f.similar_to for f in again.flows] == [None, 1] and again.summary()["similar_flows"] == 1
    assert "similar to flow #1" in render_html(again) and "1 marked as similar" in again.semantic_dedup_status


def test_the_web_ui_starts_without_a_key_unless_test_cases_must_be_matched(no_browser, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from flowscout.web import app, assemble
    started = []
    monkeypatch.setattr(assemble, "start_run", lambda *a, **k: started.append(a) or "r1")
    monkeypatch.chdir(tmp_path)             # the server reads .env.local again at each request: not the developer's one
    client = TestClient(app.app)
    assert client.post("/api/runs", json=_config()).status_code == 200 and len(started) == 1
    answer = client.post("/api/runs", data={"config": json.dumps(_config())},
                         files={"tcms": ("t.csv", b"ID,Title\nT1,Save\n", "text/csv")})
    assert answer.status_code == 400 and "GEMINI_API_KEY" in answer.json()["detail"] and len(started) == 1


def test_of_the_shipped_configs_only_these_turn_it_on():
    root = Path(__file__).parent.parent
    tracked = subprocess.run(["git", "-C", str(root), "ls-files", "configs"], capture_output=True, text=True, check=True).stdout
    shipped = [root / name for name in tracked.split() if name.endswith(".json")]      # a local config is its owner's
    on = {p.stem for p in shipped if embeddings.enabled(json.loads(p.read_text(encoding="utf-8")))}
    assert shipped and on == {"saucedemo_wide"}


def test_a_tcms_upload_in_the_web_ui_is_part_of_the_record_of_the_run(sent, tmp_path, monkeypatch):
    from flowscout.web import assemble
    monkeypatch.setattr(assemble, "RUNS_DIR", tmp_path)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "r1").mkdir()
    (tmp_path / "r1" / "flows.json").write_text(json.dumps(make_run(dict(ON)).to_json()), encoding="utf-8")
    (tmp_path / "t.csv").write_text("ID,Title\nT1,Save the form\n", encoding="utf-8")
    assemble.run_gap_analysis("r1", str(tmp_path / "t.csv"))
    saved = json.loads((tmp_path / "r1" / "flows.json").read_text(encoding="utf-8"))
    assert sent and saved["embeddings"]["texts_sent"] == len(sent)


def test_what_was_not_compared_is_never_shown_as_absent(sent, tmp_path, monkeypatch):
    run = make_run({})
    gap = analyse(run)
    assert [x.status for x in gap.tcms_coverage] == ["not_compared"]
    assert [x.status for x in gap.flow_coverage] == ["not_compared", "not_compared"]
    assert not any(m["covered"] or m["compared"] for x in gap.flow_coverage for m in x.action_matches)
    s = gap.summary()
    assert (s["flows_not_compared"], s["tcms_not_compared"], s["tcms_covered"]) == (2, 1, 0)
    assert s["flows_gap"] is None and s["flows_similar"] is None and s["tcms_not_found"] is None
    assert "undocumented" not in gap.status and "not found" not in gap.status
    html = render_html(run, gap)
    section = html[html.index("<h2>Gap analysis</h2>"):html.index("<h2>Flows</h2>") if html.index("<h2>Flows</h2>") >
                   html.index("<h2>Gap analysis</h2>") else None]
    assert "not compared (embeddings off)" in section and "T1" in section
    for claim in ("no matching test", "no test found", "not found in the", "Every discovered flow", "Every test case"):
        assert claim not in section


def test_a_compared_run_still_counts_gaps_and_tests_not_found(sent):
    gap = analyse(make_run(dict(ON)))
    s = gap.summary()
    assert s["flows_not_compared"] == 0 and s["tcms_not_compared"] == 0
    assert isinstance(s["flows_gap"], int) and isinstance(s["tcms_not_found"], int) and "not compared" not in gap.status


def test_codegen_and_rebase_say_that_nothing_was_compared(sent, tmp_path, monkeypatch):
    from flowscout import codegen, state_rebase
    monkeypatch.chdir(tmp_path)
    (tmp_path / "t.csv").write_text("ID,Title\nT1,Save the form\n", encoding="utf-8")
    flows, note = codegen.select_candidate_flows(make_run({}), "t.csv", 0.74, approved_only=False)
    assert len(flows) == 2 and "could not be compared" in note and "uncovered" not in note
    matches, warning = state_rebase.tcms_matches_for(make_run({}), [TcmsItem("T1", "Save the form")], 0.74)
    assert matches == {} and "not compared" in warning and sent == []


def test_a_score_alone_is_never_shown_as_covered(sent, tmp_path, monkeypatch):
    """Every text here scores 1.0: as close as a score can be, and still nothing is covered."""
    from flowscout import codegen, state_rebase
    monkeypatch.chdir(tmp_path)
    run = make_run(dict(ON))
    gap = analyse(run)
    assert [x.status for x in gap.tcms_coverage] == ["similar"]
    assert [x.status for x in gap.flow_coverage] == ["similar", "similar"]
    assert not any(m["covered"] for x in gap.flow_coverage for m in x.action_matches)
    s = gap.summary()
    assert (s["flows_covered"], s["tcms_covered"], s["flows_similar"], s["tcms_similar"]) == (0, 0, 2, 1)
    assert "with similar text (not coverage)" in gap.status
    html = render_html(run, gap)
    assert "Similar text, not checked: this is not coverage" in html and "covered test case" not in html
    (tmp_path / "t.csv").write_text("ID,Title\nT1,Save the form\n", encoding="utf-8")
    flows, note = codegen.select_candidate_flows(run, "t.csv", 0.74, approved_only=False)
    assert len(flows) == 2 and "no confirmed test case" in note             # a similar text is not a test
    matches, _ = state_rebase.tcms_matches_for(run, [TcmsItem("T1", "Save the form")], 0.74)
    assert "T1" in matches                                                  # still offered where a link may belong
