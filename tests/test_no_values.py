"""Values that came from `credentials` are not written into what a run produces: labels and summaries carry field
names only. `flows.json` still embeds the config verbatim -- an open finding, pinned below so it cannot be
forgotten."""
import json

import pytest

from flowscout import cli, codegen, rerun, verify
from flowscout.actions import describe_action
from flowscout.models import Flow, FlowStatus, Risk, RunResult, StateNode, Transition
from flowscout.report import render_html
from tests.test_step_effect import _config, _scenario, url  # noqa: F401  (url is a fixture)

PASSWORD, CARD, LOGIN = "pw-Zq81-never", "4929-7777-1234-0009", "kim.private.login"
FIELDS = '<input name="user"><input name="card"><input type="password" name="pin">'
CREDENTIALS = {"user": LOGIN, "card": CARD, "pin": PASSWORD}
SECRETS = (PASSWORD, CARD, LOGIN)


@pytest.fixture
def login_page(url):
    from tests import test_step_effect as fx
    fx.PAGES["/login"] = fx.form("await post('/api/ok'); document.querySelector('#out').textContent = 'Saved';", FIELDS)
    yield url + "/login"
    del fx.PAGES["/login"]


def test_a_label_names_the_fields_and_never_their_values():
    label = describe_action({"tag": "button", "text": "Send"}, {"user": LOGIN, "pin": "••••"}, 1)
    assert label == 'Fill form and submit "Send" (user, pin; 1 field kept as the page had them)'


def _run_outputs(tmp_path, monkeypatch, command, cfg):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "c.json").write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["flowscout", command, "--config", "c.json", "--out", "out"])
    cli.main()
    (tmp_path / "c.json").unlink()
    run = RunResult.from_json(json.loads((tmp_path / "out" / "flows.json").read_text(encoding="utf-8")))
    codegen.generate(run, [f for f in run.flows if f.transitions], tmp_path / "drafts", "TC")
    return run


def _written(tmp_path):
    """Every file the run left, as text; flows.json without its `config` block (see the module docstring)."""
    for path in sorted(p for p in tmp_path.rglob("*") if p.is_file()):
        text = path.read_text(encoding="utf-8", errors="replace")
        if path.name == "flows.json":
            doc = json.loads(text)
            doc.pop("config")
            text = json.dumps(doc, ensure_ascii=False)
        yield path.relative_to(tmp_path).as_posix(), text


@pytest.mark.parametrize("who", ["credentials", "personas"])
def test_no_credential_value_in_anything_a_crawl_writes(login_page, url, tmp_path, monkeypatch, who):
    extra = ({"credentials": CREDENTIALS} if who == "credentials"
             else {"personas": [{"name": "kim", "credentials": CREDENTIALS}]})
    run = _run_outputs(tmp_path, monkeypatch, "crawl", _config(url, start_url=login_page, allow_mutating=True, **extra))
    assert any("(user, card, pin)" in t.action_label for f in run.flows for t in f.transitions)
    files = dict(_written(tmp_path))
    assert any(name.endswith("state.json") for name in files) and "out/report.html" in files
    assert [(name, s) for name, text in files.items() for s in SECRETS if s in text] == []


def test_no_credential_value_in_anything_a_handoff_writes(login_page, url, tmp_path, monkeypatch):
    cfg = _config(url, allow_mutating=True, credentials=CREDENTIALS,
                  handoff={"steps": [{"seed_url": login_page, "action": "Send"}]})
    _run_outputs(tmp_path, monkeypatch, "handoff", cfg)
    assert [(name, s) for name, text in _written(tmp_path) for s in SECRETS if s in text] == []


@pytest.mark.xfail(strict=True, reason="flows.json embeds the run's config, credentials included: design pending")
def test_flows_json_holds_no_credential_value(login_page, url, tmp_path, monkeypatch):
    cfg = _config(url, start_url=login_page, allow_mutating=True, credentials=CREDENTIALS)
    _run_outputs(tmp_path, monkeypatch, "crawl", cfg)
    text = (tmp_path / "out" / "flows.json").read_text(encoding="utf-8")
    assert not [s for s in SECRETS if s in text]


# ------------------------------------------------------------------------- a handoff's exit codes

def test_each_way_a_handoff_stops_has_its_own_code():
    assert cli.HANDOFF_EXIT == {"rejected": 1, "blocked": 4, "no-effect": 5, "error": 6}


@pytest.mark.parametrize("path,code", [("/other-host", 4), ("/422", 1)])
def test_the_exit_code_of_a_stopped_handoff(url, tmp_path, monkeypatch, path, code):
    monkeypatch.chdir(tmp_path)
    cfg = _scenario(url, path)
    cfg["allow_mutating"] = code != 4                 # exit 4 is the network guard's: it works with mutating off
    (tmp_path / "c.json").write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["flowscout", "handoff", "--config", "c.json", "--out", "out", "--no-state"])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code == code


# ------------------------------------------------------------------- flows a replay cannot follow

def _step(outcome="ok", detail=""):
    return Transition(from_fp="a", to_fp="a", action_label=f"step {outcome}", action_norm_signature="s",
                      risk=Risk.SAFE, outcome=outcome, detail=detail, replay_meta="{}")


def _reference(*flows, handoff=(), scenario=0):
    config = {"handoff": {"steps": [{}] * scenario}} if scenario else {}
    run = RunResult(project="p", start_url="http://t/", run_id="r", config=config)
    run.states["a"] = StateNode(fingerprint="a", url_pattern="http://t/", raw_url="http://t/", title="t", candidates=[])
    for i, steps in enumerate(flows, 1):
        run.flows.append(Flow(id=i, status=FlowStatus.UNIQUE, duplicate_of=None, transitions=list(steps),
                              dedup_reason=f"handoff step {i}/{scenario}: x" if i in handoff else "",
                              origin_note="Multi-actor handoff scenario" if i in handoff else "", end_state_fp="a"))
    return run


def test_every_reference_flow_cut_short_is_listed_with_its_reason():
    run = _reference([_step()], [_step(), _step("rejected", "rejected by the server: POST /x answered 422"), _step()],
                     [_step("no-effect")], [_step("blocked")], [_step("error")])
    entries = rerun.cut_short(run, {2: "touched"})
    assert [(e["flow_id"], e["group"], e["step"], e["outcome"], e["steps_not_replayed"]) for e in entries] == [
        (2, "touched", 2, "rejected", 2), (3, "not in the replay set", 1, "no-effect", 1),
        (4, "not in the replay set", 1, "blocked", 1)]
    assert rerun.cut_short_lines(entries)[0] == (
        "flow 2 (touched): cut short at step 2, rejected in the reference run - rejected by the server: "
        "POST /x answered 422; 2 step(s) not replayed")


def test_a_cut_short_scenario_step_names_the_steps_after_it():
    run = _reference([_step("rejected")], handoff={1}, scenario=3)
    entry, = rerun.cut_short(run, {1: "touched"})
    assert entry["scenario_steps_never_run"] == [2, 3]
    assert rerun.cut_short_lines([entry])[0].endswith("; scenario step(s) 2, 3 never ran there")


def test_the_experiment_report_carries_the_list():
    entry = {"flow_id": 7, "group": "touched", "step": 1, "label": "l", "outcome": "rejected", "reason": "why",
             "steps_not_replayed": 2, "scenario_steps_never_run": []}
    doc = {"component": "c", "control_runs": 1, "warnings": [], "flows": [], "cut_short": [entry], "summary": {
        "by_prediction": {p: dict.fromkeys(verify.VERDICTS, 0) for p in ("touched", "unknown", "negative")},
        "impacts": {p: dict.fromkeys(verify.IMPACTS, 0) for p in ("touched", "unknown", "negative")}}}
    assert verify.render(doc)[-1] == "  " + rerun.cut_short_lines([entry])[0]


def test_report_prints_no_persona_credentials():
    run = _reference([_step()])
    run.config = {"personas": [{"name": "kim", "credentials": CREDENTIALS}], "credentials": CREDENTIALS}
    html = render_html(run)
    assert not [s for s in SECRETS if s in html] and "kim" in html


def _two_reruns(tmp_path):
    """A reference with one flow cut short, replayed as a control and as a fault run."""
    from tests.test_rerun import Fake, go
    run = _reference([_step()], [_step(), _step("rejected", "why")])
    run.config["allowed_domains"] = ["t"]
    docs = [go(run, tmp_path, Fake(), dict(touched=[1, 2]), label=label) for label in ("control", "fault")]
    return run, docs


def test_a_rerun_and_its_verification_carry_the_flows_cut_short(tmp_path):
    _, (control, fault) = _two_reruns(tmp_path)
    assert [e["flow_id"] for e in fault["cut_short"]] == [2]
    for name, doc in (("c.json", control), ("f.json", fault)):
        (tmp_path / name).write_text(json.dumps(doc), encoding="utf-8")
    report = verify.verify([verify.load(tmp_path / "c.json")], verify.load(tmp_path / "f.json"))
    assert report["cut_short"] == fault["cut_short"]


def test_the_rerun_command_prints_the_flows_cut_short(tmp_path, monkeypatch, capsys, url):
    run, (control, _) = _two_reruns(tmp_path)
    (tmp_path / "ref").mkdir()
    (tmp_path / "ref" / "flows.json").write_text(json.dumps(run.to_json()), encoding="utf-8")
    monkeypatch.setattr(rerun, "rerun", lambda *a, **kw: control)
    monkeypatch.setattr("sys.argv", ["flowscout", "rerun", "--run", str(tmp_path / "ref"), "--blast",
                                     str(tmp_path / "blast.json"), "--label", "control", "--no-footprint",
                                     "--out", str(tmp_path / "out")])
    cli.main()
    assert "flow 2 (touched): cut short at step 2, rejected in the reference run - why" in capsys.readouterr().err
