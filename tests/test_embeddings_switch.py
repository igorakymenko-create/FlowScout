"""The embeddings service is external, so it is off unless the run's config says so."""
import json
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
    assert "off in this config" in run.semantic_dedup_status and "embeddings are off" in gap.status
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
def test_on_without_a_key_stops_before_a_browser(no_browser, tmp_path, monkeypatch, capsys, command):
    monkeypatch.chdir(tmp_path)
    Path("c.json").write_text(json.dumps(_config()), encoding="utf-8")
    with pytest.raises(SystemExit) as stopped:
        cli.main([command, "--config", "c.json", "--out", "out", "--no-state"])
    err = capsys.readouterr().err
    assert stopped.value.code == cli.COULD_NOT_RUN and "GEMINI_API_KEY is not set" in err
    assert "Traceback" not in err and not Path("out").exists()


def test_on_without_a_key_stops_every_way_of_exploring_further(no_browser):
    from flowscout.crawler import explore_combination, explore_combinations_pairwise, resume_flow
    run = make_run(dict(ON))
    for go in (lambda: resume_flow(run, run.flows[0], {}, {}),
               lambda: explore_combination(run, "a", [0], {}, {}),
               lambda: explore_combinations_pairwise(run, "a", {}, {}),
               lambda: analyse(run)):
        with pytest.raises(redaction.ConfigError, match="GEMINI_API_KEY"):
            go()


def test_the_web_ui_refuses_to_start_a_run_it_could_not_finish(no_browser, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from flowscout.web import app, runs
    started = []
    monkeypatch.setattr(runs, "start_run", lambda *a, **k: started.append(a) or "r1")
    answer = TestClient(app.app).post("/api/runs", json=_config())
    assert answer.status_code == 400 and "GEMINI_API_KEY" in answer.json()["detail"] and started == []


def test_of_the_shipped_configs_only_the_practice_shop_turns_it_on():
    on = {p.stem for p in (Path(__file__).parent.parent / "configs").glob("*.json")
          if embeddings.enabled(json.loads(p.read_text(encoding="utf-8")))}
    assert {"saucedemo", "saucedemo_wide"} <= on and not on & {"amfit", "the-internet", "orangehrm-demo",
                                                               "otel-demo-shop"}


def test_a_tcms_upload_in_the_web_ui_is_part_of_the_record_of_the_run(sent, tmp_path, monkeypatch):
    from flowscout.web import runs
    monkeypatch.setattr(runs, "RUNS_DIR", tmp_path)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "r1").mkdir()
    (tmp_path / "r1" / "flows.json").write_text(json.dumps(make_run(dict(ON)).to_json()), encoding="utf-8")
    (tmp_path / "t.csv").write_text("ID,Title\nT1,Save the form\n", encoding="utf-8")
    runs.run_gap_analysis("r1", str(tmp_path / "t.csv"))
    saved = json.loads((tmp_path / "r1" / "flows.json").read_text(encoding="utf-8"))
    assert sent and saved["embeddings"]["texts_sent"] == len(sent)
