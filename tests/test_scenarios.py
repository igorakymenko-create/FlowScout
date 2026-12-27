"""`flowscout scenarios`: code decides what a user can do, the model groups it, and nothing half-read looks complete.
The runs, cases and model answers here are invented."""
import io
import json
import urllib.error

import pytest

from flowscout import blast, paths, scenario_model, scenarios
from flowscout.models import ElementCandidate, Flow, FlowStatus, Risk, RunResult, StateNode, Transition

SHOP = "http://shop.test"
CASES = [{"id": "T-1", "title": "Order a lamp", "steps": "Add the lamp to the basket. Send the order."},
         {"id": "T-2", "title": "Read the news", "steps": "Open the news page."}]


def button(label, **meta):
    return ElementCandidate(signature=label, norm_signature=label, label=label, risk=Risk.MUTATING,
                            selector=json.dumps({"tag": "button", "text": label, **meta}))


def step(label, frm, to, risk=Risk.SAFE, meta=None, **more):
    return Transition(from_fp=frm, to_fp=to, action_label=label, action_norm_signature=label, risk=risk,
                      replay_meta=json.dumps(meta or {"tag": "button", "text": label}), **more)


def make_run():
    state = lambda fp, path, *cands: StateNode(fingerprint=fp, url_pattern=SHOP + path, raw_url=SHOP + path,
                                               title=path, candidates=list(cands))
    link = lambda label, href: ElementCandidate(signature=label, norm_signature=label, label=label, risk=Risk.SAFE,
                                                selector=json.dumps({"tag": "a", "text": label, "href": href}))
    states = {
        "home": state("home", "/", link("Log in to buy", "/login?next=/plans"), link("News", "/news?page=2"),
                      link("Old news", "/news?from=/archive")),
        "login": state("login", "/login", button("Sign in", inForm=True, formKind="post")),
        "lamp": state("lamp", "/lamp?id=*"),
        "news": state("news", "/news"),
    }
    order = [
        step("Open news", "home", "news", meta={"tag": "a", "text": "News", "href": "/news"}),
        step("Open menu", "home", "home"),
        step("Add to basket", "lamp", "lamp", risk=Risk.MUTATING),
        step("Sale", "lamp", "lamp", risk=Risk.MUTATING, meta={"tag": "a", "text": "Sale", "href": "#"}),
        step("Continue shopping", "lamp", "home", risk=Risk.MUTATING),
        step("Fill form and submit", "lamp", "home", form_fields=["name"]),
        step("Pick blue", "lamp", "lamp", is_choice=True),
        step("Ask for a quote", "lamp", "lamp", api_calls=[{"method": "POST", "path": "/quote"}]),
        step("Publish", "news", "news", blocked_requests=[{"method": "POST", "path": "/p"}]),
    ]
    run = RunResult(project="p", start_url=SHOP + "/", config={"allow_mutating": False}, states=states,
                    flows=[Flow(id=1, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=order)])
    run.skipped_candidates = [{"state_fp": "home", "label": "Delete account", "reason": "matches destructive keyword",
                               "risk": "destructive"},
                              {"state_fp": "home", "label": "Older news", "reason": "max_breadth", "risk": "safe"}]
    return run


def labels(actions):
    return [a["label"] for a in actions.values()]


def test_only_what_changes_something_is_listed(tmp_path):
    actions = scenarios.actions_of(make_run(), tmp_path)
    assert labels(actions) == ["Add to basket", "Fill form and submit", "Pick blue", "Ask for a quote", "Publish",
                               'Click "Sign in"', "Delete account", 'Open "Log in to buy"']
    by = {a["label"]: a for a in actions.values()}
    assert by["Publish"]["blocked"] and by["Publish"]["pressed"]
    assert not by['Click "Sign in"']["pressed"] and by['Open "Log in to buy"']["needs_sign_in"]


class Model:
    """Stands in for scenario_model.ask: answers the two questions from what was asked."""

    def __init__(self, fail_on: int = 0, error=None, second=None):
        self.asked, self.fail_on, self.error, self.second = [], fail_on, error, second

    def __call__(self, settings, text, cache, **kw):
        self.asked.append(text)
        if len(self.asked) == self.fail_on:
            raise self.error
        if text.startswith(scenario_model.GROUP):
            payload = json.loads(text[len(scenario_model.GROUP) + 1:])
            ids = {a["label"]: k for k, a in payload["actions"].items()}
            rest = [k for label, k in ids.items() if label not in ("Add to basket", "Fill form and submit")]
            tested = [{"id": "T-1", "role": "test", "up_to": ""}] if payload["test_cases"] else []
            return {"scenarios": [
                {"name": "Order a lamp", "actions": [ids["Add to basket"], ids["Fill form and submit"]], "cases": tested,
                 "last_action": ids["Fill form and submit"], "suggested_check": "an order number is shown",
                 "no_expected_result": ["T-1"] if tested else []},
                {"name": "Everything else", "actions": rest, "cases": [], "last_action": rest[0]},
                {"name": "Invented", "actions": ["A999"], "cases": []},
            ], "content_only": [{"id": "T-2"}] if payload["test_cases"] else [], "unseen": []}, "answering-model"
        return self.second or {"rows": [{"row": "R1", "cases": []}]}, "answering-model"


def analyzed(tmp_path, monkeypatch, model, cases=CASES, settings=scenario_model.Settings("gemini", "asked-model", "K")):
    monkeypatch.setattr(scenario_model, "ask", model)
    run = make_run()
    doc = scenarios.analyze(run, tmp_path, cases, settings)
    return run, doc, scenarios.section(run, doc)


def test_the_table_says_what_has_no_test_and_who_answered(tmp_path, monkeypatch):
    model = Model()
    run, doc, page = analyzed(tmp_path, monkeypatch, model)
    assert len(model.asked) == 2 and doc["state"] == "grouped" and doc["rejected"] == 1
    assert [r["name"] for r in doc["rows"]] == ["Order a lamp", "Log in to buy", "Everything else"]
    assert doc["rows"][1]["actions"] and len(doc["rows"][1]["actions"]) == 1      # never mixed with another purpose
    assert "What has no test: 2 of 3" in page and "<b>NO TEST</b>" in page
    assert page.index("Everything else") < page.index("Order a lamp")             # no test comes first
    assert "asked asked-model, answered by answering-model" in page
    assert "T-1: the case does not say what should happen at the end." in page
    assert "Needs sign-in. FlowScout did not look further." in page
    assert "did not let the site create anything" in page and "did not press" in page
    assert "A suggestion, FlowScout did not see this:</i><br>an order number is shown" in page
    assert "Read the news" in page and "Rows of the model that cited something not given, left out: 1" in page


def test_without_cases_the_table_has_no_test_column_and_asks_once(tmp_path, monkeypatch):
    model = Model()
    _run, doc, page = analyzed(tmp_path, monkeypatch, model, cases=[])
    assert len(model.asked) == 1 and "What a user can do: 3" in page
    assert "Your test" not in page and "NO TEST" not in page and "sc-none'" not in page


def test_without_a_model_the_plain_list_is_shown_and_said(tmp_path):
    run = make_run()
    doc = scenarios.analyze(run, tmp_path, CASES, None)
    page = scenarios.section(run, doc)
    assert doc["state"] == "no model" and "No AI model is set up" in page
    assert "Add to basket" in page and "Delete account" in page and "NO TEST" not in page
    assert "/lamp<" in page and "id=" not in page


def test_a_missing_key_is_said_by_name(tmp_path, monkeypatch):
    monkeypatch.delenv("NO_SUCH_KEY", raising=False)
    run = make_run()
    doc = scenarios.analyze(run, tmp_path, CASES, scenario_model.Settings("gemini", "m", "NO_SUCH_KEY"))
    assert doc["state"] == "not grouped" and "NO_SUCH_KEY is not set" in scenarios.section(run, doc)


@pytest.mark.parametrize("fail_on", [1, 2])
def test_a_spent_daily_limit_shows_no_table_that_looks_complete(tmp_path, monkeypatch, fail_on):
    _run, doc, page = analyzed(tmp_path, monkeypatch, Model(fail_on, scenario_model.DailyLimit("spent")))
    assert doc["state"] == "not grouped" and "rows" not in doc
    assert "daily limit is reached" in page and "NO TEST" not in page and "Your test" not in page


@pytest.mark.parametrize("answer, said", [
    ({"rows": [{"row": "R1", "cases": [{"id": "T-1", "role": "way_in", "quote": "Send the order"}]}]},
     "a second reading says T-1 only leads to it"),
    ({"rows": [{"row": "R1", "cases": []}, {"row": "R2", "cases": [{"id": "T-2", "role": "test", "quote": "news page"}]}]},
     "a second reading says T-2 tests it"),
    ({"rows": []}, "the second reading skipped this row"),
])
def test_a_second_reading_marks_a_row_and_changes_nothing(tmp_path, monkeypatch, answer, said):
    _run, doc, page = analyzed(tmp_path, monkeypatch, Model(second=answer))
    assert said in page and doc["rows"][0]["cases"][0]["role"] == "test"


def test_a_second_reading_that_agrees_marks_nothing(tmp_path, monkeypatch):
    answer = {"rows": [{"row": "R1", "cases": [{"id": "T-1", "role": "test", "quote": "Send the order"}]},
                       {"row": "R2", "cases": []}, {"row": "R3", "cases": []}]}
    _run, _doc, page = analyzed(tmp_path, monkeypatch, Model(second=answer))
    assert "Check this one" not in page


def test_a_second_reading_without_words_of_the_case_marks_nothing(tmp_path, monkeypatch):
    answer = {"rows": [{"row": f"R{i}", "cases": [{"id": "T-1", "role": "way_in", "quote": "not in the case"}]}
                       for i in (1, 2, 3)]}
    _run, _doc, page = analyzed(tmp_path, monkeypatch, Model(second=answer))
    assert "Check this one" not in page


def test_stored_scenarios_are_shown_only_for_the_run_they_were_made_from(tmp_path, monkeypatch):
    run, doc, _page = analyzed(tmp_path, monkeypatch, Model())
    scenarios.save(run, tmp_path, doc)
    assert scenarios.stored(run, tmp_path)["state"] == "grouped"
    run.flows[0].transitions.pop()
    assert scenarios.stored(run, tmp_path) is None
    assert scenarios.section(run, None) == ""


def test_the_report_puts_the_table_before_the_rest(tmp_path, monkeypatch):
    from flowscout.report import render_html
    run, doc, _page = analyzed(tmp_path, monkeypatch, Model())
    page = render_html(run, scenarios=doc)
    assert page.index("What has no test") < page.index("states discovered")
    assert "What has no test" not in render_html(run)


# ---- the provider -----------------------------------------------------------------------------------------------------

def reply(answer, model="answering-model"):
    return io.BytesIO(json.dumps({"modelVersion": model, "candidates": [{"content": {"parts": [
        {"text": "thinking", "thought": True}, {"text": json.dumps(answer)}]}}]}).encode())


def failure(code, body="busy"):
    return urllib.error.HTTPError("u", code, "no", {}, io.BytesIO(body.encode()))


def asked(tmp_path, monkeypatch, *outcomes, text="q"):
    monkeypatch.setenv("K", "secret")
    calls, waits = [], []

    def opener(request, timeout):
        calls.append(request)
        outcome = outcomes[len(calls) - 1]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    s = scenario_model.Settings("gemini", "m", "K")
    try:
        got = scenario_model.ask(s, text, tmp_path, opener=opener, sleep=waits.append)
    except scenario_model.Unavailable as exc:
        got = exc
    return got, calls, waits


def test_an_answer_is_kept_with_the_model_that_gave_it(tmp_path, monkeypatch):
    got, calls, _ = asked(tmp_path, monkeypatch, reply({"a": 1}))
    assert got == ({"a": 1}, "answering-model") and len(calls) == 1
    assert "secret" not in calls[0].full_url and "secret" not in calls[0].data.decode()
    again, calls, _ = asked(tmp_path, monkeypatch)
    assert again == ({"a": 1}, "answering-model") and not calls


def test_the_daily_limit_is_not_retried(tmp_path, monkeypatch):
    got, calls, waits = asked(tmp_path, monkeypatch, failure(429, "GenerateRequestsPerDayPerModel"))
    assert isinstance(got, scenario_model.DailyLimit) and len(calls) == 1 and not waits


def test_a_busy_service_is_tried_three_times(tmp_path, monkeypatch):
    got, calls, waits = asked(tmp_path, monkeypatch, failure(503), failure(429), reply({"a": 2}))
    assert got[0] == {"a": 2} and waits == [60, 120]
    got, calls, _ = asked(tmp_path, monkeypatch, failure(503), failure(503), failure(503), text="another")
    assert isinstance(got, scenario_model.Unavailable) and not isinstance(got, scenario_model.DailyLimit) and len(calls) == 3


def test_a_retired_model_and_a_broken_answer_are_said(tmp_path, monkeypatch):
    got, calls, _ = asked(tmp_path, monkeypatch, failure(404))
    assert "retired" in str(got) and len(calls) == 1
    got, _calls, _ = asked(tmp_path, monkeypatch, io.BytesIO(b'{"candidates": []}'), text="another")
    assert "not the asked JSON" in str(got)


@pytest.mark.parametrize("config, expected", [
    ({}, None), ({"scenarios": {"provider": "gemini"}}, None),
    ({"scenarios": {"enabled": True, "provider": "gemini"}}, ("gemini-4-hydrogen", "GEMINI_API_KEY")),
    ({"scenarios": {"enabled": True, "provider": "gemini", "model": "other", "api_key_env": "K"}}, ("other", "K")),
])
def test_the_model_is_off_unless_the_config_says_so(config, expected):
    s = scenario_model.settings(config)
    assert (s and (s.model, s.key_env)) == expected


@pytest.mark.parametrize("given", ["gemini", {"enabled": True, "provider": "other"}])
def test_a_setting_that_cannot_be_used_is_refused(given):
    with pytest.raises(ValueError):
        scenario_model.settings({"scenarios": given})


def test_the_command_writes_the_table_into_the_report_and_sends_nothing_when_asked_to_show(tmp_path, monkeypatch):
    from flowscout import cli
    run = make_run()
    (tmp_path / "flows.json").write_text(json.dumps(run.to_json()), encoding="utf-8")
    cases = tmp_path / "cases.csv"
    cases.write_text("id,title,steps\nT-1,Order a lamp,Send the order\n", encoding="utf-8")
    config = tmp_path / "c.json"
    config.write_text(json.dumps({"scenarios": {"enabled": True, "provider": "gemini"}}), encoding="utf-8")
    monkeypatch.setattr(scenario_model, "ask", Model())
    args = cli.build_parser().parse_args(["scenarios", "--run", str(tmp_path), "--cases", str(cases),
                                          "--config", str(config), "--show-request"])
    args.func(args)
    sent = (tmp_path / "scenarios_request.txt").read_text(encoding="utf-8")
    assert "Add to basket" in sent and "Send the order" in sent and not (tmp_path / "scenarios.json").exists()
    args = cli.build_parser().parse_args(["scenarios", "--run", str(tmp_path), "--cases", str(cases),
                                          "--config", str(config)])
    args.func(args)
    assert "What has no test" in (tmp_path / "report.html").read_text(encoding="utf-8")
    assert json.loads((tmp_path / "scenarios.json").read_text(encoding="utf-8"))["state"] == "grouped"


def test_the_web_uis_re_written_report_keeps_the_table(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from flowscout import project_state
    from flowscout.web import runs as web_runs
    monkeypatch.setattr(project_state, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(web_runs, "RUNS_DIR", tmp_path)
    out = tmp_path / "r1"
    out.mkdir()
    run = make_run()
    (out / "flows.json").write_text(json.dumps(run.to_json()), encoding="utf-8")
    cases = tmp_path / "cases.csv"
    cases.write_text("id,title,steps\nT-1,Order a lamp,Send the order\n", encoding="utf-8")
    monkeypatch.setattr(scenario_model, "ask", Model())
    loaded = web_runs._load_run("r1")
    scenarios.save(loaded, out, scenarios.analyze(loaded, out, CASES,
                                                  scenario_model.Settings("gemini", "m", "K")))
    web_runs.run_gap_analysis("r1", str(cases))
    assert "What has no test" in (out / "report.html").read_text(encoding="utf-8")


# ---- what the step records (effects.py) ------------------------------------------------------------------------------

def recorded_run(*steps):
    run = make_run()
    run.flows = [Flow(id=1, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=list(steps))]
    run.skipped_candidates, run.states["home"].candidates, run.states["login"].candidates = [], [], []
    return run


def test_a_change_in_the_browser_or_a_file_counts_and_a_link_that_moves_does_not(tmp_path):
    link = {"tag": "a", "text": "x", "href": "#"}
    run = recorded_run(
        step("Finish", "lamp", "news", storage_changed=["local:basket"]),
        step("Reset", "lamp", "lamp", meta=link, storage_changed=["local:basket"]),
        step("Read on", "home", "news", meta=link, storage_changed=["local:last-page"]),
        step("Receipt", "lamp", "lamp", storage_changed=[], download={"name": "r-{n}.pdf", "type": "application/pdf"}),
        step("Show more", "lamp", "lamp", risk=Risk.MUTATING, storage_changed=[], download={}),
        step("Not recorded", "lamp", "lamp", risk=Risk.MUTATING))
    actions = scenarios.actions_of(run, tmp_path)
    assert labels(actions) == ["Finish", "Reset", "Receipt", "Not recorded"]
    assert [a.get("file") for a in actions.values()][2] == {"name": "r-{n}.pdf", "type": "application/pdf"}


def choice(label, preselected, among, **more):
    return step(label, "lamp", "lamp", is_choice=True, storage_changed=[],
                selection={"preselected": preselected, "among": among, **more})


def sizes_run():
    among = ["Small", "Large", "Huge"]
    return recorded_run(choice('Click "Small"', True, among), choice('Click "Large"', False, among),
                        choice('Click "Huge"', False, among),
                        choice('Select "Red"', False, ["Grey", "Red"], default="Grey"),
                        step("Receipt", "lamp", "lamp", download={"name": "r-{n}.pdf", "type": "application/pdf"}))


def test_preselected_values_and_files_reach_the_model(tmp_path):
    text = scenarios.group_request(sizes_run(), scenarios.actions_of(sizes_run(), tmp_path), [])
    payload = json.loads(text[len(scenario_model.GROUP) + 1:])
    assert payload["preselected_on_the_page"] == ["Grey", "Small"]
    assert [k for k, a in payload["actions"].items() if a.get("produces_a_file")] == ["A5"]


def test_what_could_also_be_tested_is_what_no_case_names_and_the_page_does_not_preselect(tmp_path):
    actions = scenarios.actions_of(sizes_run(), tmp_path)
    ids = list(actions)
    row = {"name": "Choose", "actions": ids[:4], "named": [ids[1]]}
    assert scenarios.could_also(row, actions) == "Huge; Red"
    assert scenarios.could_also({"actions": ids[4:]}, actions) == ""
    box = scenarios.actions_of(recorded_run(choice('Click "Agree"', False, ["Agree"])), tmp_path)
    assert scenarios.could_also({"actions": list(box)}, box) == ""                # one box is no group of values


def test_the_table_names_the_file_and_what_could_also_be_tested(tmp_path):
    run = sizes_run()
    actions = scenarios.actions_of(run, tmp_path)
    ids = list(actions)
    row = {"name": "Choose", "actions": ids, "named": [ids[1]], "doubt": [],
           "cases": [{"id": "T-1", "role": "test"}]}
    doc = {"state": "grouped", "actions": actions, "cases": [{"id": "T-1", "title": "x"}], "rows": [row],
           "model": {"asked": "m", "answered": ["m"]}, "recorded": True}
    page = scenarios.section(run, doc)
    assert "Could also be tested: Huge; Red" in page
    assert "a file is downloaded: r-{n}.pdf (application/pdf)" in page
    assert scenarios.NOT_SEEN in page and scenarios.NOT_YET not in page
    row["cases"] = []
    assert "Could also be tested" not in scenarios.section(run, doc)


def test_a_run_that_did_not_record_them_says_so(tmp_path):
    run = make_run()
    page = scenarios.section(run, scenarios.analyze(run, tmp_path, [], None))
    assert scenarios.NOT_YET in page and scenarios.NOT_SEEN not in page
    run = sizes_run()
    assert scenarios.NOT_SEEN in scenarios.section(run, scenarios.analyze(run, tmp_path, [], None))


# ---- what a confirmed path saw (paths.json) ---------------------------------------------------------------------------

def bought_run(empty_goes_through=True):
    run = make_run()
    run.states["cart"] = StateNode(fingerprint="cart", url_pattern=SHOP + "/cart", raw_url=SHOP + "/cart", title="cart")
    run.states["done"] = StateNode(fingerprint="done", url_pattern=SHOP + "/done", raw_url=SHOP + "/done", title="done")
    add = step("Add to basket", "lamp", "lamp", risk=Risk.MUTATING, storage_changed=["local:basket"])
    empty = [step("Open cart", "home", "cart", meta={"tag": "a", "text": "Open cart"}, storage_changed=[]),
             step('Click "Finish"', "cart", "done", risk=Risk.MUTATING,
                  storage_changed=[] if empty_goes_through else ["local:seen-at"])]
    full = [add, step('Click "Finish"', "cart", "done", risk=Risk.MUTATING, storage_changed=[])]
    run.flows = [Flow(id=1, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=empty),
                 Flow(id=2, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=[add]),
                 Flow(id=3, status=FlowStatus.DUPLICATE, duplicate_of=1, dedup_reason="", transitions=full)]
    run.skipped_candidates, run.states["home"].candidates, run.states["login"].candidates = [], [], []
    run.noise_keys = {"local:seen-at"}
    return run


def confirmed(run, run_dir, status="confirmed"):
    reading = lambda frm, to, **more: {"url_before": frm, "url_after": to, "item": "", **more}
    paths.write(run, run_dir, {"format": paths.FORMAT, "run_structure_sha256": blast.structure_hash(run), "flows": {},
                               "stitched": [{"status": status, "item": "Lamp", "path": [[2, 0], [3, 0], [3, 1]][1:],
                                             "observed": [reading("/lamp", "/lamp", item="Lamp",
                                                                  storage=["local:basket", "local:seen-at"]),
                                                          reading("/cart", "/done", storage=["local:basket"])]}]})


def test_a_confirmed_path_adds_what_only_it_saw_change(tmp_path):
    run = bought_run()
    run.flows[2].transitions.insert(0, step("Open news", "home", "news", meta={"tag": "a", "text": "News"}))
    reading = lambda frm, to, **more: {"url_before": frm, "url_after": to, "item": "", **more}
    paths.write(run, tmp_path, {"format": paths.FORMAT, "run_structure_sha256": blast.structure_hash(run), "flows": {},
                                "stitched": [{"status": "confirmed", "item": "Lamp", "path": [[3, 0], [3, 1], [3, 2]],
                                              "observed": [reading("/", "/news"),
                                                           reading("/lamp", "/lamp", item="Lamp", storage=["local:basket"]),
                                                           reading("/cart", "/done", storage=["local:basket"])]}]})
    actions = scenarios.actions_of(run, tmp_path)
    assert labels(actions) == ["Add to basket", 'Click "Finish"']
    finish = actions["A2"]
    assert finish["confirmed"] == "stitched" and finish["after_adding"] == "Add to basket" and len(finish["way"]) == 3
    assert scenarios.way_to(run, {"actions": ["A2"], "last_action": "A2"}, actions) == finish["way"]
    assert scenarios._how_far([finish]) == ['"Finish": confirmed by a repeat run.']
    assert scenarios.empty_handed(run, actions) == [
        'An order can be placed with an empty cart: "Finish" also goes through when "Add to basket" was not pressed '
        "first. Check that this is intended."]
    doc = scenarios.analyze(run, tmp_path, [], None)
    page = scenarios.section(run, doc)
    assert "empty cart" in page and "Longer scenarios may be missing" not in page


def test_no_finding_when_the_empty_one_does_not_go_through_or_the_path_was_not_confirmed(tmp_path):
    run = bought_run(empty_goes_through=False)
    confirmed(run, tmp_path)
    assert scenarios.empty_handed(run, scenarios.actions_of(run, tmp_path)) == []
    run = bought_run()
    confirmed(run, tmp_path, status="rejected")
    assert labels(scenarios.actions_of(run, tmp_path)) == ["Add to basket"]


def test_without_paths_the_report_names_the_command(tmp_path):
    run = bought_run()
    page = scenarios.section(run, scenarios.analyze(run, tmp_path, [], None))
    assert "Longer scenarios may be missing" in page and "flowscout paths --run" in page


def test_a_key_later_found_noisy_is_no_evidence_of_an_earlier_step(tmp_path):
    run = recorded_run(step("Finish", "lamp", "news", storage_changed=["local:seen-at"]))
    assert labels(scenarios.actions_of(run, tmp_path)) == ["Finish"]
    run.noise_keys = {"local:seen-at"}
    assert labels(scenarios.actions_of(run, tmp_path)) == []


def test_preselected_is_taken_from_the_first_reading_also_of_what_was_never_pressed(tmp_path):
    run = make_run()
    five = lambda picked: ElementCandidate(signature="5$", norm_signature="5$", label="5$", risk=Risk.MUTATING,
                                           selector=json.dumps({"tag": "button", "text": "5$"}), preselected=picked,
                                           is_choice=True)
    run.states["home"].candidates.append(five(True))
    run.states["lamp"].candidates.append(five(False))
    run.skipped_candidates.append({"state_fp": "home", "label": 'Click "5$"', "reason": "mutating", "risk": "mutating"})
    actions = scenarios.actions_of(run, tmp_path)
    (a,) = [a for a in actions.values() if a["label"] == 'Click "5$"']
    assert a["preselected"] is True and not a["pressed"]
    assert 'Click "5$"' in scenarios.preselected_values(list(actions.values()))


def stitched_entry(run, run_dir, path, readings, status="confirmed"):
    reading = lambda url_before="/a", url_after="/a", **more: {"url_before": url_before, "url_after": url_after,
                                                                "item": "", **more}
    paths.write(run, run_dir, {"format": paths.FORMAT, "run_structure_sha256": blast.structure_hash(run), "flows": {},
                               "stitched": [{"status": status, "item": "Lamp", "path": path,
                                             "observed": [reading(**r) for r in readings]}]})


def test_what_a_path_saw_counts_by_the_same_rule_as_a_step_of_the_crawl(tmp_path):
    run = bought_run()
    run.flows[0].transitions[0].replay_meta = json.dumps({"tag": "a", "text": "Open cart"})
    add, finish, open_cart = [3, 0], [3, 1], [1, 0]
    stitched_entry(run, tmp_path, [open_cart, finish], [
        {"url_after": "/cart", "storage": ["local:last-page"]},          # a link that moves
        {"url_after": "/done", "storage": ["local:seen-at"]}])           # only a key known as noise
    assert labels(scenarios.actions_of(run, tmp_path)) == ["Add to basket"]
    stitched_entry(run, tmp_path, [finish, add], [
        {"url_after": "/done", "download": {"name": "r-{n}.pdf", "type": "application/pdf"}},
        {"item": "Lamp", "storage": ["local:basket"]}])
    (finished,) = [a for a in scenarios.actions_of(run, tmp_path).values() if a["label"] == 'Click "Finish"']
    assert finished["file"]["name"] == "r-{n}.pdf" and "after_adding" not in finished      # the item came after it


def test_the_finding_needs_a_step_that_goes_through_with_nothing_added(tmp_path):
    bought = [[3, 0], [3, 1]], [{"item": "Lamp", "storage": ["local:basket"]},
                                {"url_before": "/cart", "url_after": "/done", "storage": ["local:basket"]}]

    def found(change):
        run = bought_run()
        change(run)
        stitched_entry(run, tmp_path, *bought)
        actions = scenarios.actions_of(run, tmp_path)
        assert actions["A2"]["after_adding"] == "Add to basket"
        return scenarios.empty_handed(run, actions)

    empty = lambda run: run.flows[0].transitions
    assert len(found(lambda run: None)) == 1
    assert found(lambda run: setattr(empty(run)[1], "to_fp", "cart")) == []               # it stays: not through
    assert found(lambda run: setattr(empty(run)[1], "outcome", "rejected")) == []
    assert found(lambda run: setattr(empty(run)[1], "storage_changed", None)) == []        # not recorded: unknown
    assert found(lambda run: empty(run).__setitem__(0, run.flows[1].transitions[0])) == []  # something was added first
