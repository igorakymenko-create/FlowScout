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
        "home": state("home", "/", link("Sign in to buy", "/login?next=/plans"), link("News", "/news?page=2"),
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
                               'Click "Sign in"', "Delete account", 'Open "Sign in to buy"']
    by = {a["label"]: a for a in actions.values()}
    assert by["Publish"]["blocked"] and by["Publish"]["pressed"]
    assert not by['Click "Sign in"']["pressed"] and by['Open "Sign in to buy"']["needs_sign_in"]


class Model:
    """Stands in for scenario_model.ask: answers the two questions from what was asked."""

    def __init__(self, fail_on: int = 0, error=None):
        self.asked, self.fail_on, self.error = [], fail_on, error

    def __call__(self, settings, text, cache, **kw):
        self.asked.append(text)
        if len(self.asked) == self.fail_on:
            raise self.error
        assert text.startswith(scenario_model.GROUP)
        payload = json.loads(text[len(scenario_model.GROUP) + 1:])
        ids = {a["label"]: k for k, a in payload["actions"].items()}
        rest = [k for label, k in ids.items() if label not in ("Add to basket", "Fill form and submit")]
        tested = [{"id": "T-1", "role": "test"}] if payload["test_cases"] else []
        return {"scenarios": [
            {"name": "Order a lamp", "actions": [ids["Add to basket"], ids["Fill form and submit"]], "cases": tested,
             "last_action": ids["Fill form and submit"]},
            {"name": "Everything else", "actions": rest, "cases": [], "last_action": rest[0]},
            {"name": "Invented", "actions": ["A999"], "cases": []},
        ], "content_only": [{"id": "T-2"}] if payload["test_cases"] else [], "unseen": []}, "answering-model"


def analyzed(tmp_path, monkeypatch, model, cases=CASES, settings=scenario_model.Settings("gemini", "asked-model", "K")):
    monkeypatch.setattr(scenario_model, "ask", model)
    run = make_run()
    doc = scenarios.analyze(run, tmp_path, cases, settings)
    return run, doc, scenarios.section(run, doc)


def test_the_table_says_what_has_no_test_and_who_answered(tmp_path, monkeypatch):
    model = Model()
    run, doc, page = analyzed(tmp_path, monkeypatch, model)
    assert len(model.asked) == 1 and doc["state"] == "grouped" and doc["rejected"] == 1          # one request
    assert [r["name"] for r in doc["rows"]] == [
        "Order a lamp", "Sign in to buy", 'Everything else (delete account)', "Everything else (lamp)",
        "Everything else (login)", "Everything else (news)"]           # one row, one page
    assert doc["rows"][1]["actions"] and len(doc["rows"][1]["actions"]) == 1      # never mixed with another purpose
    assert "No test found for 5 of 6 functions" in page and "<b>no test found</b>" in page
    assert page.index("Everything else") < page.index("Order a lamp")             # no test comes first
    assert "<tr><th>Function</th><th>Page</th><th>Test</th><th></th></tr>" in page
    assert f'<td>Order a lamp</td><td><a href="{SHOP}/lamp?id=*">shop.test/lamp</a></td><td>T-1</td><td></td>' in page
    assert "<tr><th colspan='4'>Lamp</th></tr>" in page and "<tr><th colspan='4'>Start page</th></tr>" in page
    assert f'<a href="{SHOP}/">shop.test/</a></td><td><b>no test found</b></td><td>needs sign-in, seen, not pressed</td>' in page
    assert "asked asked-model, answered by answering-model" in page
    assert "test no function here. T-2: only opens pages.</p>" in page and "cited something not given, left out: 1" in page
    for gone in ("<ol>", "What to check", "does not check", "Could also", "second reading", "flowscout paths", "did not press"):
        assert gone not in page, gone


def test_a_case_that_only_checks_or_leads_there_is_no_test(tmp_path, monkeypatch):
    run, doc, _page = analyzed(tmp_path, monkeypatch, Model())
    doc["rows"][0]["cases"] = [{"id": "T-1", "role": "check"}, {"id": "T-2", "role": "way_in"}]
    page = scenarios.section(run, doc)
    assert "No test found for 6 of 6 functions" in page and "<td>T-1</td>" not in page


def test_a_case_that_stops_before_the_last_step_is_no_test(tmp_path, monkeypatch):
    run, doc, _page = analyzed(tmp_path, monkeypatch, Model())
    doc["rows"][0]["cases"] = [{"id": "T-1", "role": "part"}]
    assert "No test found for 6 of 6 functions" in scenarios.section(run, doc)
    assert '"part" (performs only first steps' in scenario_model.GROUP


def under(tmp_path, monkeypatch, cases, ids, **other):
    """The page for one row "Order a lamp" holding `cases`, with `ids` as the ids of the cases file."""
    run, doc, _page = analyzed(tmp_path, monkeypatch, Model())
    doc.update(rows=[{**doc["rows"][0], "cases": cases}] + doc["rows"][1:], cases=[{"id": i} for i in ids],
               content_only=[], unseen=[])
    doc.update(other)
    return scenarios.section(run, doc)


def test_every_case_outside_the_test_column_is_named_once_with_why(tmp_path, monkeypatch):
    cases = [{"id": "T-1", "role": "test"}, {"id": "T-1", "role": "check"}, {"id": "T-7", "role": "part"},
             {"id": "T-8", "role": "way_in"}, {"id": "T-9", "role": "check"}, {"id": "T-0", "role": "other"}]
    page = under(tmp_path, monkeypatch, cases, ["T-0", "T-1", "T-2", "T-3", "T-4", "T-5", "T-6", "T-7", "T-8", "T-9"],
                 content_only=[{"id": "T-4"}, {"id": "T-2"}, {"id": "T-1"}, {"id": "T-7"}],
                 unseen=[{"id": "T-3", "needs_sign_in": True}, {"id": "T-5", "needs_sign_in": False}, {"id": "T-6"}])
    assert ("<p class='sc-quiet'>Test cases that test no function here. T-0: no test of Order a lamp; T-2, T-4: only "
            "opens pages; T-3: behind sign-in; T-5, T-6: about something not found here; T-7: only part of Order a "
            "lamp; T-8: only leads to Order a lamp; T-9: only checks Order a lamp.</p>") in page
    assert "Missing from this page" not in page and "more than one row" not in page
    assert '"needs_sign_in": true when' in scenario_model.GROUP


@pytest.mark.parametrize("signed, said", [(False, "behind sign-in"), (None, "behind sign-in"),
                                          (True, "about something not found here")])
def test_sign_in_is_not_the_reason_once_the_run_was_signed_in(tmp_path, monkeypatch, signed, said):
    page = under(tmp_path, monkeypatch, [{"id": "T-1", "role": "test"}], ["T-1", "T-3"], signed_in=signed,
                 unseen=[{"id": "T-3", "needs_sign_in": True}])
    assert f"test no function here. T-3: {said}.</p>" in page


def test_a_case_the_page_does_not_show_is_named(tmp_path, monkeypatch):
    page = under(tmp_path, monkeypatch, [{"id": "T-1", "role": "test"}], ["T-1", "T-2", "T-3"],
                 content_only=[{"id": "T-2"}])
    assert "Missing from this page, please check: T-3</p>" in page
    assert "test no function here. T-2: only opens pages.</p>" in page


def test_a_case_in_two_rows_is_named(tmp_path, monkeypatch):
    run, doc, _page = analyzed(tmp_path, monkeypatch, Model())
    for row in doc["rows"][:2]:
        row["cases"] = [{"id": "T-1", "role": "test"}]
    assert "Shown in more than one row: T-1</p>" in scenarios.section(run, doc)


NOT_SIGNED = "Not signed in: functions behind sign-in are not listed."
UNSURE = "Sign-in not confirmed: functions behind sign-in may not be listed."
PASSWORD = [{"type": "email"}, {"type": "password"}]


def login_run(config, sends=("user", "password"), outcome="ok", after=()):
    """A run with one step from the sign-in page; `after` are the fields of the page it led to (None: not recorded)."""
    run = make_run()
    run.config = config
    run.states["login"].fields = PASSWORD
    run.states["lamp"].fields = after if after is None else list(after)
    run.flows = [Flow(id=1, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=[
        step("Sign in", "login", "lamp", form_fields=list(sends), outcome=outcome)])]
    return run


@pytest.mark.parametrize("config, how, expected", [
    ({}, {}, True),                                                    # sent, and the form is gone
    ({}, {"sends": ("user", "userPwd")}, True),
    ({}, {"after": PASSWORD}, None),                                   # the form stayed: refused, or something else
    ({}, {"after": None}, None),                                       # the fields were not recorded
    ({}, {"sends": ("name",)}, False),                                 # no password form was sent
    ({}, {"outcome": "blocked"}, False),
    ({"storage_state": "session.json"}, {"sends": ()}, None),          # a given session is not proof
    ({"personas": [{"name": "a", "storage_state": "session.json"}]}, {"sends": ()}, None),
])
def test_signed_in_is_decided_by_what_the_crawl_did(config, how, expected):
    assert scenarios.signed_in(login_run(config, **how)) is expected


@pytest.mark.parametrize("settings", [None, scenario_model.Settings("gemini", "asked-model", "K")])
def test_a_run_that_was_not_signed_in_says_what_that_hides(tmp_path, monkeypatch, settings):
    run, doc, page = analyzed(tmp_path, monkeypatch, Model(), settings=settings)
    assert doc["signed_in"] is False and page.count(NOT_SIGNED) == 1 and UNSURE not in page
    unsure = scenarios.section(run, {**doc, "signed_in": None})
    assert unsure.count(UNSURE) == 1 and NOT_SIGNED not in unsure
    for silent in ({**doc, "signed_in": True}, {k: v for k, v in doc.items() if k != "signed_in"}):
        page = scenarios.section(run, silent)
        assert NOT_SIGNED not in page and UNSURE not in page


def test_without_cases_the_table_has_no_test_column_and_asks_once(tmp_path, monkeypatch):
    model = Model()
    _run, doc, page = analyzed(tmp_path, monkeypatch, model, cases=[])
    assert len(model.asked) == 1 and "Functions of the site: 6" in page
    assert "<th>Test</th>" not in page and "no test found" not in page and "sc-none'" not in page


def test_without_a_model_the_plain_list_is_shown_and_said(tmp_path):
    run = make_run()
    doc = scenarios.analyze(run, tmp_path, CASES, None)
    page = scenarios.section(run, doc)
    assert doc["state"] == "no model" and "No AI model is set up" in page
    assert "Add to basket" in page and "Delete account" in page and "no test found" not in page
    assert ">shop.test/lamp<" in page and f'<a href="{SHOP}/login">shop.test/login</a>' in page


def test_a_missing_key_is_said_by_name(tmp_path, monkeypatch):
    monkeypatch.delenv("NO_SUCH_KEY", raising=False)
    run = make_run()
    doc = scenarios.analyze(run, tmp_path, CASES, scenario_model.Settings("gemini", "m", "NO_SUCH_KEY"))
    assert doc["state"] == "not grouped" and "NO_SUCH_KEY is not set" in scenarios.section(run, doc)


def test_a_spent_daily_limit_shows_no_table_that_looks_complete(tmp_path, monkeypatch):
    _run, doc, page = analyzed(tmp_path, monkeypatch, Model(1, scenario_model.DailyLimit("spent")))
    assert doc["state"] == "not grouped" and "rows" not in doc
    assert "daily limit is reached" in page and "no test found" not in page and "<th>Test</th>" not in page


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
    assert page.index("No test found for") < page.index("states discovered")
    assert "No test found for" not in render_html(run)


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
    assert "No test found for" in (tmp_path / "report.html").read_text(encoding="utf-8")
    assert json.loads((tmp_path / "scenarios.json").read_text(encoding="utf-8"))["state"] == "grouped"


def test_the_web_uis_re_written_report_keeps_the_table(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from flowscout import project_state
    from flowscout.web import assemble as web_runs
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
    assert "No test found for" in (out / "report.html").read_text(encoding="utf-8")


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


def test_files_reach_the_model_and_no_generated_text_is_asked_for(tmp_path):
    text = scenarios.group_request(sizes_run(), scenarios.actions_of(sizes_run(), tmp_path), [])
    payload = json.loads(text[len(scenario_model.GROUP) + 1:])
    assert sorted(payload) == ["actions", "test_cases"]
    assert [a["label"] for a in payload["actions"].values() if a.get("produces_a_file")] == ["Receipt"]
    for asked_for in ("suggested_check", "missing_step", "no_expected_result", "up_to", "reason"):
        assert asked_for not in scenario_model.GROUP


def test_a_run_that_did_not_record_them_says_so(tmp_path):
    run = make_run()
    page = scenarios.section(run, scenarios.analyze(run, tmp_path, [], None))
    assert scenarios.NOT_YET in page
    run = sizes_run()
    assert scenarios.NOT_YET not in scenarios.section(run, scenarios.analyze(run, tmp_path, [], None))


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
    assert finish["pressed"] and finish["after_adding"] == "Add to basket"
    assert scenarios.empty_handed(run, actions) == [
        'An order can be placed with an empty cart: "Finish" also goes through when "Add to basket" was not pressed '
        "first. Check that this is intended."]
    doc = scenarios.analyze(run, tmp_path, [], None)
    page = scenarios.section(run, doc)
    assert "empty cart" in page


def test_no_finding_when_the_empty_one_does_not_go_through_or_the_path_was_not_confirmed(tmp_path):
    run = bought_run(empty_goes_through=False)
    confirmed(run, tmp_path)
    assert scenarios.empty_handed(run, scenarios.actions_of(run, tmp_path)) == []
    run = bought_run()
    confirmed(run, tmp_path, status="rejected")
    assert labels(scenarios.actions_of(run, tmp_path)) == ["Add to basket"]


def test_a_key_later_found_noisy_is_no_evidence_of_an_earlier_step(tmp_path):
    run = recorded_run(step("Finish", "lamp", "news", storage_changed=["local:seen-at"]))
    assert labels(scenarios.actions_of(run, tmp_path)) == ["Finish"]
    run.noise_keys = {"local:seen-at"}
    assert labels(scenarios.actions_of(run, tmp_path)) == []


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


# ---- one row, one object ------------------------------------------------------------------------------------------------

def under_heading(label, heading, frm, to, **more):
    return step(label, frm, to, risk=Risk.MUTATING, storage_changed=["local:x"], place={"heading": heading}, **more)


def split_run(*flows):
    """Pages under a common prefix; `flows` are lists of steps."""
    state = lambda fp, path, *cands: StateNode(fingerprint=fp, url_pattern=f"{SHOP}/app/index.php/{path}",
                                               raw_url=f"{SHOP}/app/index.php/{path}", title=path, candidates=list(cands))
    run = RunResult(project="p", start_url=SHOP + "/", config={"allow_mutating": False}, states={
        "list": state("list", "shop/list"), "item": state("item", "shop/item"), "users": state("users", "admin/users")},
        flows=[Flow(id=n, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=list(f))
               for n, f in enumerate(flows, 1)])
    return run


def row(name, obj, *ids, cases=(), last=None):
    return {"name": name, "object": obj, "actions": list(ids), "cases": list(cases), "last_action": last or ids[-1]}


def cut(run, tmp_path, *rows):
    actions = scenarios.actions_of(run, tmp_path)
    out, joins, folded = scenarios.split_rows(run, list(rows), actions)
    return actions, out, joins, folded


def test_the_common_part_of_the_paths_is_no_section(tmp_path):
    run = split_run([under_heading('Click "Remove"', "Products", "list", "list"),
                     under_heading('Click "Delete"', "Users", "users", "users")])
    actions = scenarios.actions_of(run, tmp_path)
    assert [(a["section"], a["page"], a["heading"]) for a in actions.values()] == [
        ("shop", "shop/list", "Products"), ("admin", "admin/users", "Users")]
    for s in run.states.values():                                        # one address: the heading tells them apart
        s.url_pattern = SHOP + "/graph"
    assert [a["section"] for a in scenarios.actions_of(run, tmp_path).values()] == ["Products", "Users"]


@pytest.mark.parametrize("name_b, object_b, heading_b, joined", [
    ("Remove", "product", "", True),                    # same name, same object, no second heading
    ("Remove", "product", "products", True),
    ("Remove", "product", "Saved items", False),        # the headings contradict
    ("Remove", "user", "", False),                      # another object
    ("Remove", "", "", False),                          # no object named: in doubt, two rows
    ("Drop", "product", "", False),                     # another name
])
def test_when_two_places_are_one_row(tmp_path, name_b, object_b, heading_b, joined):
    run = split_run([under_heading('Click "Remove"', "Products", "list", "list")],
                    [under_heading(f'Click "{name_b}"', heading_b, "item", "item")])
    object_a = "" if object_b == "" else "product"
    actions, rows, joins, _ = cut(run, tmp_path, row("Remove it", object_a, "A1"), row("Take out", object_b, "A2"))
    assert (len(rows) == 1) is joined and bool(joins) is joined, rows
    if joined:
        assert rows[0]["actions"] == ["A1", "A2"] and joins[0]["control"] == "remove"
        page = scenarios.section(run, {"state": "grouped", "message": "", "actions": actions, "rows": rows,
                                       "cases": [], "model": {"asked": "m", "answered": ["m"]}})
        assert "also on: " in page and "shop.test/app/index.php/shop/item" in page


def test_a_model_row_over_two_objects_is_cut_and_a_case_goes_with_its_action(tmp_path):
    run = split_run([under_heading('Click "Add"', "Education", "list", "list")],
                    [under_heading('Click "Add"', "Skills", "item", "item")])
    cases = [{"id": "T-1", "role": "test", "action": "A2"}, {"id": "T-2", "role": "test"}]
    _, rows, joins, _ = cut(run, tmp_path, row("Add a record", "record", "A1", "A2", cases=cases))
    assert [(r["name"], [c["id"] for c in r["cases"]]) for r in rows] == [
        ("Add a record (Education)", []), ("Add a record (Skills)", ["T-1"])] and not joins    # T-2 names no action


def test_a_step_on_the_way_to_the_end_is_no_row(tmp_path):
    fill = lambda: step('Click "Continue"', "list", "item", form_fields=["name"], place={"heading": "Your details"})
    end = lambda: under_heading('Click "Finish"', "Overview", "item", "users")
    add = lambda: under_heading('Click "Add to cart"', "Products", "list", "list")
    run = split_run([add(), fill(), end()], [fill(), end()])              # one way to the end skips the adding
    cases = [{"id": "T-1", "role": "part", "action": "A2"}]
    actions, rows, _, folded = cut(run, tmp_path, row("Order", "order", "A1", "A2", "A3", cases=cases, last="A3"))
    assert [f["step"] for f in folded] == ['Click "Continue"']
    assert [[actions[i]["label"] for i in r["actions"]] for r in rows] == [['Click "Add to cart"'], ['Click "Finish"']]
    assert [c["id"] for r in rows for c in r["cases"]] == ["T-1"] and rows[1]["cases"]   # the step's case stays with it


def test_a_value_chosen_on_the_way_is_a_step_and_a_withheld_control_never(tmp_path):
    pick = lambda label: step(f'Click "{label}"', "list", "list", is_choice=True, place={"heading": "Level"})
    end = lambda: under_heading('Click "Create"', "Plan", "list", "users")
    run = split_run([pick("Easy"), end()], [pick("Hard"), end()])
    _, rows, _, folded = cut(run, tmp_path, row("Plan", "plan", "A1", "A2", "A3", last="A2"))
    assert sorted(f["step"] for f in folded) == ['Click "Easy"', 'Click "Hard"'] and len(rows) == 1
    run.flows = run.flows[:1]                                             # "Create" never pressed: its page is reached
    run.flows[0].transitions = [pick("Easy"), step("Open users", "list", "users")]
    run.states["users"].candidates = [button("Create", inForm=True, formKind="loose")]
    actions = scenarios.actions_of(run, tmp_path)
    assert [a["pressed"] for a in actions.values()] == [True, False]
    _, rows, _, folded = cut(run, tmp_path, row("Plan", "plan", "A1", "A2", last="A2"))
    assert [f["step"] for f in folded] == ['Click "Easy"'] and len(rows) == 1
    _, rows, _, folded = cut(run, tmp_path, row("Plan", "plan", "A2", "A1", last="A1"))
    assert not folded and len(rows) == 2


def test_a_control_under_several_headings_is_a_row_for_each(tmp_path):
    add = button("Add", inForm=True, formKind="loose")
    add.places = [{"heading": "Education"}, {"heading": "Skills"}, {"heading": "Skills"}]
    run = split_run([step("Open list", "users", "list")])
    run.states["list"].candidates = [add]
    actions = scenarios.actions_of(run, tmp_path)
    assert [(a["label"], a["heading"], a["pressed"]) for a in actions.values()] == [
        ('Click "Add"', "Education", False), ('Click "Add"', "Skills", False)]


def test_what_the_site_sends_unasked_makes_no_step_a_change(tmp_path):
    sent = step("Open menu", "list", "list", api_calls=[{"method": "POST", "path": "/events/push"}])
    run = split_run([sent])
    assert len(scenarios.actions_of(run, tmp_path)) == 1
    run.network_guard = {"blocked": [{"method": "POST", "path": "/events/push", "without_a_press": True}]}
    assert not scenarios.actions_of(run, tmp_path)
    assert '"object"' in scenario_model.GROUP and '"action":"A1"' in scenario_model.GROUP


def test_a_control_not_pressed_here_is_no_step_though_one_of_its_name_was(tmp_path):
    add = under_heading('Click "Add"', "Education", "list", "users")
    end = under_heading('Click "Finish"', "Overview", "users", "users")
    run = split_run([add, end])
    withheld = button("Add", inForm=True, formKind="loose")
    withheld.places = [{"heading": "Skills"}]
    run.states["item"].candidates = [withheld]
    run.states["item"].url_pattern = run.states["list"].url_pattern
    actions = scenarios.actions_of(run, tmp_path)
    ids = {(a["label"], a["heading"]): k for k, a in actions.items()}
    skills, finish = ids['Click "Add"', "Skills"], ids['Click "Finish"', "Overview"]
    assert skills not in scenarios.steps_of(run, actions, [skills, finish], finish)


def test_sections_are_in_order_each_named_once_and_a_step_is_not_reported_missing(tmp_path, monkeypatch):
    fill = step('Click "Continue"', "list", "item", form_fields=["name"], place={"heading": "Your details"})
    run = split_run([fill, under_heading('Click "Finish"', "Overview", "item", "users")],
                    [under_heading('Click "Delete"', "Users", "users", "users")],
                    [under_heading('Click "Invite"', "Users", "users", "users")])
    asked = {here: there for there, here in scenarios.in_order(scenarios.actions_of(run, tmp_path)).items()}
    reply = {"scenarios": [row("Order", "order", asked["A1"], asked["A2"]), row("Zap a user", "user", asked["A3"]),
                           row("Invite", "invite", asked["A4"])]}
    monkeypatch.setattr(scenario_model, "ask", lambda *a, **k: (reply, "m"))
    doc = scenarios.analyze(run, tmp_path, [], scenario_model.Settings("gemini", "m", "K"))
    page = scenarios.section(run, doc)
    assert page.index(">Admin</th>") < page.index("Zap a user") < page.index(">Shop</th>") < page.index(">Order<")
    assert page.count(">Admin</th>") == 1 and doc["folded"] and not doc["unused"]


def test_a_value_chosen_on_the_page_of_the_action_is_its_step_though_no_way_takes_it(tmp_path):
    pick = step('Click "Easy"', "list", "list", is_choice=True, place={"heading": "Level"})
    away = step('Click "Big"', "item", "item", is_choice=True, place={"heading": "Size"})
    end = under_heading('Click "Create"', "Plan", "list", "users")
    run = split_run([pick], [away], [end])
    _, rows, _, folded = cut(run, tmp_path, row("Plan", "plan", "A1", "A2", "A3"))
    assert [f["step"] for f in folded] == ['Click "Easy"'] and len(rows) == 2       # another page: its own row
    _, rows, _, folded = cut(run, tmp_path, row("Level", "plan", "A1", "A3", last="A1"))
    assert not folded                                          # nothing is a step towards a value


def test_a_menu_of_the_frame_is_no_change_and_its_heading_names_nothing(tmp_path):
    menu = step('Click "Users"', "list", "list", is_choice=True, meta={"tag": "li"},
                place={"landmark": "nav: Topbar Menu"})
    tile = step('Click "Gold"', "list", "list", is_choice=True, meta={"tag": "li"}, place={"landmark": "main"})
    out = under_heading('Click "Save"', "Products", "list", "list")
    out.place = {"landmark": "header", "heading": "Performance"}
    actions = scenarios.actions_of(split_run([menu, tile, out]), tmp_path)
    assert [(a["label"], a["heading"]) for a in actions.values()] == [('Click "Gold"', ""), ('Click "Save"', "")]


@pytest.mark.parametrize("held, outcome, listed", [
    ([{"method": "POST", "host": "shop.test", "path": "/save"}], "blocked", True),
    ([{"method": "POST", "host": "stats.example", "path": "/hc"}], "ok", False),     # another site's statistics
    ([{"method": "POST", "host": "shop.test", "path": "/events/push"}], "blocked", False),     # sent unasked
    ([], "blocked", True),
])
def test_only_what_the_guard_held_of_the_steps_own_counts(tmp_path, held, outcome, listed):
    run = split_run([step('Open "Help"', "list", "item", blocked_requests=held, outcome=outcome,
                          storage_changed=["cookie:__cf_bm"])])
    run.config["allowed_domains"] = ["shop.test"]
    run.network_guard = {"blocked": [{"method": "POST", "path": "/events/push", "without_a_press": True}]}
    assert bool(scenarios.actions_of(run, tmp_path)) is listed



def test_values_are_no_steps_of_a_value_and_nothing_is_folded_where_no_way_is_recorded(tmp_path):
    pick = lambda label: step(f'Click "{label}"', "list", "list", is_choice=True, place={"heading": label})
    run = split_run([pick("Red")], [pick("Blue")])
    _, rows, _, folded = cut(run, tmp_path, row("Colour", "colour", "A1", "A2"))
    assert not folded and len(rows) == 2
    run = split_run([under_heading('Click "Save"', "Products", "list", "list")])
    run.states["item"].candidates = [button("Send", inForm=True, formKind="loose")]        # no way there is recorded
    _, rows, _, folded = cut(run, tmp_path, row("Send", "order", "A1", "A2", last="A2"))
    assert not folded and len(rows) == 2


@pytest.mark.parametrize("path, config, controls, listed", [
    ("/events/push", {}, ["Menu", "Tab", "Help"], 0), ("/events/push", {}, ["Menu", "Menu", "Menu", "Tab"], 3),
    ("/graphql", {}, ["Menu", "Tab", "Help"], 4), ("/api/call", {"graphql_paths": ["/api/call"]},
                                                  ["Menu", "Tab", "Help"], 4)])
def test_what_was_held_on_many_controls_judged_ok_is_no_steps_doing(tmp_path, path, config, controls, listed):
    held = [{"method": "POST", "path": path}]
    walked = [[step(f'Open "{c}"', "list", "list", outcome="ok", blocked_requests=held, api_calls=held)]
              for c in controls]
    run = split_run(*walked, [step('Click "Send"', "list", "item", outcome="blocked", blocked_requests=held)])
    run.config.update(config)
    names = [a["label"] for a in scenarios.actions_of(run, tmp_path).values()]
    # when the address is the site's own statistics, "Send" sent nothing else either: it is left out with the menus
    assert len(names) == listed, names


def test_a_row_joined_over_three_pages_is_listed_as_one_join(tmp_path):
    run = split_run([under_heading('Click "Remove"', "Cart", "list", "list")],
                    [under_heading('Click "Remove"', "Cart", "item", "item")],
                    [under_heading('Click "Remove"', "Cart", "users", "users")])
    _, rows, joins, _ = cut(run, tmp_path, row("Remove it", "line", "A1", "A2", "A3"))
    assert len(rows) == 1 and len(joins) == 1 and len(joins[0]["pages"]) == 3, (rows, joins)
