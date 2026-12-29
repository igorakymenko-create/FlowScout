"""Values that came from `credentials` are not written into anything a run produces: labels carry field names only,
and every other place (the config in `flows.json`, URLs, messages, text the page shows back, the console) carries a
marker that `run_loading.load_run` can turn back into the value."""
import ast
import io
import json
import re

import pytest

from flowscout import blast, cli, codegen, identity, project_state, redaction, rerun, verify
from flowscout.actions import describe_action
from flowscout.models import Flow, FlowStatus, Risk, RunResult, StateNode, Transition
from flowscout.report import render_html
from flowscout.run_loading import load_run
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
    """Every file the run left, as text."""
    for path in sorted(p for p in tmp_path.rglob("*") if p.is_file()):
        yield path.relative_to(tmp_path).as_posix(), path.read_text(encoding="utf-8", errors="replace")


def _leaks(files):
    return [(name, value) for name, text in files for value in SECRETS if value in text]


@pytest.mark.parametrize("who", ["credentials", "personas"])
def test_no_credential_value_in_anything_a_crawl_writes(login_page, url, tmp_path, monkeypatch, who):
    extra = ({"credentials": CREDENTIALS} if who == "credentials"
             else {"personas": [{"name": "kim", "credentials": CREDENTIALS}]})
    run = _run_outputs(tmp_path, monkeypatch, "crawl", _config(url, start_url=login_page, allow_mutating=True, **extra))
    assert any("(user, card, pin)" in t.action_label for f in run.flows for t in f.transitions)
    files = dict(_written(tmp_path))
    assert any(name.endswith("state.json") for name in files) and "out/report.html" in files
    assert _leaks(files.items()) == []


def test_no_credential_value_in_anything_a_handoff_writes(login_page, url, tmp_path, monkeypatch):
    cfg = _config(url, allow_mutating=True, credentials=CREDENTIALS,
                  handoff={"steps": [{"seed_url": login_page, "action": "Send"}]})
    run = _run_outputs(tmp_path, monkeypatch, "handoff", cfg)
    assert run.config_file == "c.json"                          # where a replay takes the values from
    assert _leaks(_written(tmp_path)) == []


# ------------------------------------------------------------------- a page that shows the values back

# after the submit the page greets the user, puts the values into a link and an element, the URL and an alert
ECHO = ("const v = (n) => f.querySelector(`[name=${n}]`).value; await post('/api/ok');"
        "history.pushState({}, '', '/in?u=' + encodeURIComponent(v('user')) + '&c=' + v('card'));"
        "document.title = 'Hi ' + v('user');"
        "document.querySelector('#out').innerHTML = `<a href=\\'/ok?who=${v('user')}\\'>Profile of ${v('user')}</a>`"
        " + `<button>Card ${v('card')}</button><div role=alert>bad pin ${v('pin')}</div>`; alert('hi ' + v('pin'));")


@pytest.fixture
def echo_page(url):
    from tests import test_step_effect as fx
    fx.PAGES["/echo"] = fx.form(ECHO, FIELDS)
    yield url + "/echo"
    del fx.PAGES["/echo"]


@pytest.mark.parametrize("written_as", ["literal", "environment"])
def test_nothing_written_or_printed_holds_a_value_the_page_shows_back(echo_page, url, tmp_path, monkeypatch, capsys,
                                                                      written_as):
    credentials = dict(CREDENTIALS)
    if written_as == "environment":
        for key in credentials:
            monkeypatch.setenv("FS_TEST_" + key.upper(), credentials[key])
        credentials = {key: "${FS_TEST_%s}" % key.upper() for key in credentials}
    cfg = _config(url, start_url=echo_page, allow_mutating=True, record_api_calls=True, credentials=credentials)
    run = _run_outputs(tmp_path, monkeypatch, "crawl", cfg)
    files = dict(_written(tmp_path))
    assert _leaks(files.items()) == [] and _leaks([("console", "".join(capsys.readouterr()))]) == []
    marker = "${FS_TEST_PIN}" if written_as == "environment" else "${credentials.pin}"
    assert run.config["credentials"]["pin"] == marker
    assert any("Profile of ${" in c.label for s in run.states.values() for c in s.candidates)   # it was on the page


def test_a_saved_run_is_restored_exactly_from_its_config(echo_page, url, tmp_path, monkeypatch):
    from flowscout.crawler import crawl
    cfg = _config(url, start_url=echo_page, allow_mutating=True, credentials=CREDENTIALS)
    live = crawl(cfg)
    (tmp_path / "c.json").write_text(json.dumps(cfg), encoding="utf-8")
    live.config_file = str(tmp_path / "c.json")
    (tmp_path / "flows.json").write_text(json.dumps(live.to_json()), encoding="utf-8")
    back = load_run(tmp_path, require="rerun")
    assert back.config["credentials"] == CREDENTIALS
    from flowscout import urlscrub
    # credential values come back from the config; a query value never does: it was never written (urlscrub.py)
    assert [[(t.replay_meta, t.action_norm_signature) for t in f.transitions] for f in back.flows] == [
        [(urlscrub.scrub_text(t.replay_meta), t.action_norm_signature) for t in f.transitions] for f in live.flows]
    assert [identity.flow_identity(f, back.states) for f in back.flows] == [
        identity.flow_identity(f, live.states) for f in live.flows]
    assert {s.url_pattern for s in back.states.values()} == {s.url_pattern for s in live.states.values()}
    assert any("/in?" in s.url_pattern and LOGIN not in s.url_pattern for s in live.states.values())   # a query value is not in a pattern now
    masked = load_run(tmp_path, config_path=str(tmp_path / "gone.json"))
    assert blast.structure_hash(masked) == blast.structure_hash(back) == blast.structure_hash(live)


def test_the_state_file_is_masked_and_read_back_with_the_values(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    masker = redaction.Masker({"credentials": CREDENTIALS})
    state = project_state.load("p", "", masker)
    state.record_seen("id1", "r1", "h", f"Open {LOGIN}", "default", f"http://t/u/{LOGIN}", ["x"])
    project_state.save(state)
    text = project_state.state_path("p", "").read_text(encoding="utf-8")
    assert LOGIN not in text and "${credentials.user}" in text
    assert project_state.load("p", "", masker).flows["id1"].end_url_pattern == f"http://t/u/{LOGIN}"
    project_state.save(project_state.load("p"))                       # a command with no config keeps the markers
    assert project_state.state_path("p", "").read_text(encoding="utf-8") == text


def _saved(tmp_path, config_file="", config=None):
    run = _reference([_step()])
    run.config = config or {"allowed_domains": ["t"], "credentials": CREDENTIALS}
    run.masker = redaction.Masker(run.config)
    run.config_file = config_file
    (tmp_path / "flows.json").write_text(json.dumps(run.to_json()), encoding="utf-8")
    return run


def test_a_replay_without_the_values_says_what_is_missing(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    _saved(tmp_path, config_file="gone.json")
    with pytest.raises(redaction.MissingValues, match="credentials.user, credentials.card, credentials.pin.*--config"):
        load_run(tmp_path, require="rerun")
    assert load_run(tmp_path).config["credentials"]["pin"] == "${credentials.pin}"      # reports need no values
    (tmp_path / "c.json").write_text(json.dumps({"credentials": CREDENTIALS}), encoding="utf-8")
    assert load_run(tmp_path, config_path="c.json", require="rerun").config["credentials"] == CREDENTIALS
    monkeypatch.setattr("sys.argv", ["flowscout", "rerun", "--run", ".", "--blast", "b", "--out", "o", "--label", "control"])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code == 2 and "does not hold the values" in capsys.readouterr().err


def test_an_unset_variable_stops_the_run_before_a_browser(tmp_path, monkeypatch):
    monkeypatch.delenv("FS_NOT_SET", raising=False)
    with pytest.raises(redaction.ConfigError, match=r"credentials.pin refers to \$\{FS_NOT_SET\}"):
        redaction.resolve_env({"credentials": {"pin": "${FS_NOT_SET}"}})


def test_an_old_run_saved_with_values_loses_them_when_rewritten():
    old = _reference([_step()]).to_json()
    old["config"] = {"personas": [{"name": "kim", "credentials": CREDENTIALS}]}
    again = RunResult.from_json(old).to_json()
    assert _leaks([("flows.json", json.dumps(again))]) == []


@pytest.mark.parametrize("value,key,in_title,in_url", [
    ("Admin", "username", False, True), ("672", "cvv", False, True), ("1", "month", False, False),
    ("tomsmith", "username", True, True), ("secret", "password", True, True), ("secret", "name", False, True),
    ("standard_user", "user-name", True, True), ("s3cret", "name", True, True),
])
def test_which_values_are_replaced_where(value, key, in_title, in_url):
    masker = redaction.Masker({"credentials": {key: value}})
    doc = masker.mask({"title": f"Open {value} now", "raw_url": f"http://t/x?v={value}", "note": f"x{value} {value}y",
                       "config": {"credentials": {key: value}}})
    assert (value not in doc["title"], value not in doc["raw_url"]) == (in_title, in_url)
    assert doc["note"] == f"x{value} {value}y" and doc["config"]["credentials"][key] == "${credentials.%s}" % key
    assert masker.unmask(doc)["raw_url"] == f"http://t/x?v={value}"


def test_a_value_is_replaced_in_the_spellings_a_url_and_replay_meta_give_it():
    value = 'pa ss"w@rd/1'
    masker = redaction.Masker({"credentials": {"password": value}})
    from urllib.parse import quote, quote_plus
    doc = {"a": value, "b": quote(value, safe=""), "c": quote_plus(value), "replay_meta": json.dumps({"text": value})}
    masked = masker.mask(doc)
    assert not any(v in json.dumps(masked) for v in (quote(value, safe=""), quote_plus(value), "w@rd"))
    assert masker.unmask(masked) == doc and masker.mask(masked) == masked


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


def test_no_value_is_sent_to_the_embeddings_provider(monkeypatch):
    from flowscout import embeddings, fingerprint
    redaction.ACTIVE.clear()
    redaction.Masker({"credentials": {"user-name": "standard_user", "role": "Admin"}})
    sent = []
    monkeypatch.setattr(embeddings, "_resolve", lambda p: {"embed": lambda t, k: sent.append(t) or [1.0],
                                                           "embed_batch": lambda ts, k: sent.extend(ts) or [[1.0]] * len(ts)})
    embeddings.embed_text("standard_user on Admin")
    embeddings.embed_texts_batch(["standard_user on Admin"])
    assert sent == ["${credentials.user-name} on Admin"] * 2            # a menu word stays: dedup reads the page
    assert "tandard" not in fingerprint.human_page_label("http://t/users/standard_user")
    redaction.ACTIVE.clear()


def test_the_web_ui_reads_a_run_back_with_the_values_it_still_has(tmp_path, monkeypatch):
    from flowscout.web import assemble as runs
    monkeypatch.setattr(runs, "RUNS_DIR", tmp_path)
    (tmp_path / "r1").mkdir()
    _saved(tmp_path / "r1")
    with pytest.raises(redaction.MissingValues) as refused:             # the server was restarted
        runs._load_run("r1", require="resume")
    assert "start a new run" in str(refused.value) and "--config" not in str(refused.value)
    monkeypatch.setitem(runs._runs, "r1", runs.RunHandle(run_id="r1", config={"credentials": CREDENTIALS}))
    assert runs._load_run("r1", require="resume").config["credentials"] == CREDENTIALS


def test_a_non_ascii_value_inside_replay_meta_is_replaced_and_restored():
    value = "пароль-X9"
    masker = redaction.Masker({"credentials": {"password": value}})
    doc = {"replay_meta": json.dumps({"text": value})}                  # escaped as \\u.... inside the string
    masked = masker.mask(doc)
    assert "${credentials.password|json}" in masked["replay_meta"] and masker.unmask(masked) == doc


def test_a_value_that_is_a_word_of_a_marker_is_not_replaced_inside_it():
    masker = redaction.Masker({"credentials": {"password": "credentials"}})
    once = masker.mask({"a": "credentials"})
    assert once == {"a": "${credentials.password}"} and masker.mask(once) == once


def test_a_loaded_run_keeps_the_variable_name_when_written_again(tmp_path, monkeypatch):
    monkeypatch.setenv("FS_PIN", PASSWORD)
    written = {"credentials": {"pin": "${FS_PIN}"}}
    values, refs = redaction.resolve_env(written)
    run = _reference([_step()])
    run.config, run.masker = values, redaction.from_config(values, refs)
    (tmp_path / "flows.json").write_text(json.dumps(run.to_json()), encoding="utf-8")
    (tmp_path / "c.json").write_text(json.dumps(written), encoding="utf-8")
    again = load_run(tmp_path, config_path=str(tmp_path / "c.json"), require="rerun").to_json()
    assert again["config"] == {"credentials": {"pin": "${FS_PIN}"}}


def test_test_drafts_hold_no_value(tmp_path):
    """A label that shows a credential value: in a precondition, a step, a title and a test function's name."""
    def step(label, sig, risk=Risk.MUTATING):
        t = _step()
        t.action_label, t.action_norm_signature, t.risk = label, sig, risk
        return t
    shared = step(f"Open {LOGIN}", "s")
    run = _reference([shared, step(f'Click "{LOGIN}"', "c")], [shared, step("Open help", "n", Risk.SAFE)])
    run.config, run.masker = {"credentials": CREDENTIALS}, redaction.Masker({"credentials": CREDENTIALS})
    codegen.generate(run, run.flows, tmp_path / "drafts", "TC")
    files = dict(_written(tmp_path))
    assert "Before step 1: Open ${credentials.user}" in files["drafts/drafts.md"] and _leaks(files.items()) == []
    py = files["drafts/test_flowscout_drafts.py"]
    assert "def test_" in py and "kim_private_login" not in py


# Every place an element's name can come from: the descriptor, and what the crawler's label shows of it.
NAMED_BY = {
    "text": ({"tag": "button", "text": LOGIN, "textSource": "text"}, LOGIN),
    "aria-label": ({"tag": "button", "text": LOGIN, "textSource": "aria-label", "ariaLabel": LOGIN}, LOGIN),
    "title": ({"tag": "button", "text": LOGIN, "textSource": "title"}, LOGIN),
    "alt": ({"tag": "button", "text": LOGIN, "textSource": "alt"}, LOGIN),
    "data-test": ({"tag": "a", "text": "1", "textSource": "text", "dataTest": f"user-{LOGIN}"}, "1"),
    "data-test in camelCase": ({"tag": "a", "text": "1", "textSource": "text", "dataTest": "userKimPrivateLogin"}, "1"),
    "data-test of a list": ({"tag": "select", "text": "A", "selectValue": "a", "dataTest": LOGIN}, "A"),
    "id": ({"tag": "button", "text": "Go", "textSource": "text", "id": LOGIN}, "Go"),
    "href": ({"tag": "a", "text": "Go", "textSource": "text", "href": f"/u/{LOGIN}.html"}, "Go"),
}


@pytest.mark.parametrize("place", NAMED_BY)
def test_no_credential_value_in_a_draft_however_it_is_respelled(tmp_path, place):
    meta, shown = NAMED_BY[place]

    def step(label, sig, descriptor, risk=Risk.MUTATING):
        t = _step()
        t.action_label, t.action_norm_signature, t.risk, t.replay_meta = label, sig, risk, json.dumps(descriptor)
        return t
    named = step(f'Click "{shown}"', "c", meta)
    named.to_fp = "u"
    shared = step('Open "Home"', "s", {"tag": "a", "text": "Home"}, Risk.SAFE)
    run = _reference([shared, named], [shared, step('Open "Help"', "n", {"tag": "a", "text": "Help"}, Risk.SAFE)])
    run.flows[0].end_state_fp = "u"
    url = f"http://t/u/{LOGIN}.html" if place == "href" else "http://t/u.html"
    run.states["u"] = StateNode(fingerprint="u", url_pattern=url, raw_url=url, title="t", candidates=[])
    run.config, run.masker = {"credentials": CREDENTIALS}, redaction.Masker({"credentials": CREDENTIALS})
    codegen.generate(run, run.flows, tmp_path / "drafts")
    files = dict(_written(tmp_path))
    assert "| 1 |" in files["drafts/drafts.md"]                                    # there is a draft to look at
    ast.parse(files["drafts/test_flowscout_drafts.py"])
    for name, text in files.items():
        assert "kimprivatelogin" not in re.sub(r"[^a-z0-9]", "", text.lower()), name


@pytest.mark.parametrize("respelled", ["kim private login", "test_click_kim_private_login_on", r"kim\\.private\\.login",
                                       "Kim-Private-Login", "userKimPrivateLoginField"])
def test_a_value_written_in_camel_case_is_masked_in_every_spelling(respelled):
    config = {"credentials": {"user": "kimPrivateLogin"}}
    run = _reference([_step()])
    run.config, run.masker = config, redaction.Masker(config)
    written = codegen._written_form(run)(f"a {respelled} b")
    assert "${credentials.user}" in written and "private" not in written.lower()
    assert codegen._written_form(run)("a private login b") == "a private login b"        # a part of it is not it


def test_gap_and_change_files_hold_no_value(tmp_path, monkeypatch):
    class Doc:
        def to_json(self):
            return {"message": f"seen {PASSWORD}"}
    monkeypatch.setattr(cli, "render_html", lambda *a, **kw: "")
    run = _reference([_step()])
    run.config, run.masker = {"credentials": CREDENTIALS}, redaction.Masker({"credentials": CREDENTIALS})
    cli._write_outputs(run, tmp_path / "out", Doc(), Doc())
    files = dict(_written(tmp_path))
    assert {"out/gap_analysis.json", "out/change_report.json"} <= set(files) and _leaks(files.items()) == []


def test_the_console_is_masked():
    redaction.ACTIVE.clear()
    redaction.Masker({"credentials": {"user": LOGIN, "role": "Admin"}})
    out = io.StringIO()
    cli.MaskedStream(out).write(f"could not reach http://t/{LOGIN}?as=Admin")
    assert out.getvalue() == "could not reach http://t/${credentials.user}?as=${credentials.role}"
    redaction.ACTIVE.clear()


def test_a_value_elsewhere_in_the_config_is_replaced_too():
    masker = redaction.Masker({"credentials": {"password": PASSWORD}})
    written = masker.mask({"config": {"credentials": {"password": PASSWORD}, "start_url": f"http://t/?k={PASSWORD}"}})
    assert _leaks([("config", json.dumps(written))]) == []


# ------------------------------------------------------------------------ nothing made from a value

_QUOTES_CVV = ("await post('/api/ok'); document.querySelector('#out').innerHTML = "
               "'<div role=alert>CVV ' + f.cvv.value + ' declined</div>';")
_PIN_IN_URL = "await post('/api/ok'); history.pushState({}, '', '/c?pin=' + f.pin.value);"


def _written_crawl(url, script, fields, creds):
    from flowscout.crawler import crawl
    from tests import test_step_effect as fx
    fx.PAGES["/c"] = fx.form(script, fields)
    try:
        run = crawl(_config(url, start_url=url + "/c", allow_mutating=True, credentials=creds, otel_propagation=True))
    finally:
        del fx.PAGES["/c"]
    return run


@pytest.mark.parametrize("script,fields,key,values", [
    (_QUOTES_CVV, '<input id="cvv" name="cvv">', "cvv", ("672", "109")),
    (_PIN_IN_URL, '<input type="password" name="pin">', "pin", ("hunter2pass", "letmein99")),
    # a button the page makes from the value: it is part of the element signatures the fingerprint is made of
    ("await post('/api/ok'); document.querySelector('#out').innerHTML = `<button data-test='${f.user.value}'>Hi</button>`;",
     '<input name="user">', "user", (LOGIN, "another.private.login")),
])
def test_what_is_written_does_not_depend_on_the_value_hashes_included(url, script, fields, key, values):
    """Two runs that differ only in a value must write the same states, identities and content: a hash that differs
    is a hash of the value, and a short value is found by trying."""
    seen = []
    for value in values:
        run = _written_crawl(url, script, fields, {key: value})
        doc = run.to_json()
        text = json.dumps(doc["states"]) + json.dumps(doc["flows"])
        if script is _PIN_IN_URL:                                       # a query value is never written, not even as a marker
            assert "/c?pin=%2A" in text and not re.findall(r"\$\{[^{}]*\}", text)
        else:
            assert "${credentials.%s}" % key in text                    # the page did show it back
        assert set(re.findall(r"\$\{[^{}]*\}", text)) <= {"${credentials.%s}" % key, "${credentials.%s|url}" % key}
        loaded = RunResult.from_json(doc)                               # the written run alone, no values
        ids = sorted(identity.flow_identity(f, run.states, run.masker) for f in run.flows)
        assert ids == sorted(identity.flow_identity(f, loaded.states) for f in loaded.flows)
        assert sorted(identity.content_hash(f, run.masker) for f in run.flows) == sorted(
            identity.content_hash(f) for f in loaded.flows)
        seen.append((sorted(run.states), ids, sorted(identity.content_hash(f, run.masker) for f in run.flows)))
    assert seen[0] == seen[1]


def test_the_trace_step_key_is_not_made_from_a_value():
    from flowscout.trace_propagation import step_key
    keys = {step_key("fp", f"link-{value}", redaction.Masker({"credentials": {"user": value}}))
            for value in (LOGIN, "another.private.login")}
    assert len(keys) == 1


def test_a_config_variable_is_named_in_the_config_block_and_the_place_in_the_text():
    masker = redaction.Masker({"credentials": {"pin": PASSWORD}}, {"credentials.pin": "${SITE_PIN}"})
    doc = masker.mask({"config": {"credentials": {"pin": PASSWORD}}, "detail": PASSWORD})
    assert doc == {"config": {"credentials": {"pin": "${SITE_PIN}"}}, "detail": "${credentials.pin}"}
    assert masker.unmask(doc)["detail"] == PASSWORD


def test_the_list_of_maskers_does_not_grow_for_the_same_values():
    redaction.ACTIVE.clear()
    for _ in range(5):
        redaction.Masker({"credentials": CREDENTIALS})
    assert len(redaction.ACTIVE) == 1
    redaction.ACTIVE.clear()


def test_the_key_a_value_is_filed_under_does_not_move_a_hash():
    from flowscout.fingerprint import state_fingerprint
    a, b = (redaction.Masker({"credentials": {key: LOGIN}}) for key in ("user-name", "username"))
    assert state_fingerprint(f"http://t/{LOGIN}", ["x"], a) == state_fingerprint(f"http://t/{LOGIN}", ["x"], b)
