"""The last changes of the functions table: what is no row, which controls are one, what the page says it does not
cover, cases set by hand, a way to what has no test, and a start page that does not load."""
import json

import pytest

from flowscout import cli, crawler, scenario_model, scenarios, ways
from flowscout.models import Flow, FlowStatus, Risk
from tests.test_scenarios import CASES, SHOP, Model, button, make_run, row, split_run, step, under_heading

SETTINGS = scenario_model.Settings("gemini", "m", "K")


@pytest.mark.parametrize("label, more, listed", [
    ('Toggle "checkbox"', {"is_choice": True}, False),                     # a row's selector
    ('Toggle "Remember me"', {"is_choice": True}, True),
    ('Click "Back"', {"storage_changed": ["local:x"]}, False),
    ('Click "Back"', {"outcome": "blocked", "blocked_requests": [{"method": "POST", "path": "/x"}]}, True),
    ('Click "12 Comments"', {"is_choice": True}, False),
    ('Click "1 Share"', {"is_choice": True}, False),
    ('Click "Add 2 Comments"', {"is_choice": True}, True),
    ('Click "checkbox"', {"is_choice": True}, True),
])
def test_what_does_nothing_of_its_own_is_no_row(tmp_path, label, more, listed):
    run = split_run([step(label, "list", "list", **more)])
    assert bool(scenarios.actions_of(run, tmp_path)) is listed


def place(run, fp, path):
    run.states[fp].url_pattern = run.states[fp].raw_url = f"{SHOP}/app/index.php/{path}"


@pytest.mark.parametrize("one, other, framed, joined", [
    ("claim/assignClaim", "claim/submitClaim", False, False),             # two actions in the address
    ("pim/viewPersonal/empNumber/*", "pim/viewContact/empNumber/*", False, True),
    ("pim/viewPersonal/empNumber/*", "pim/contactDetails/empNumber/*", False, False),     # one names none: in doubt
    ("shop/list", "shop/item?id=*", False, False),                        # a list and one item of it
    ("shop/list", "shop/cart", False, True),
    ("claim/assignClaim", "claim/submitClaim", True, True),               # the same control of the page's frame
    ("shop/list", "shop/item?id=*", True, True),
])
def test_two_places_are_one_control_only_on_pages_of_one_kind(tmp_path, one, other, framed, joined):
    where = {"heading": "Claim", **({"landmark": "header"} if framed else {})}
    steps = [step('Click "Create"', fp, fp, risk=Risk.MUTATING, storage_changed=[f"local:{fp}"], place=where)
             for fp in ("list", "item")]                      # each press changes a thing of its own
    run = split_run([steps[0]], [steps[1]])
    place(run, "list", one)
    place(run, "item", other)
    actions = scenarios.actions_of(run, tmp_path)
    rows, joins, _ = scenarios.split_rows(run, [row("Make", "claim", "A1", "A2")], actions)
    assert len(rows) == (1 if joined else 2) and bool(joins) is joined, rows


@pytest.mark.parametrize("one, other, keys, calls, joined", [
    ("shop/list", "shop/item?id=*", ("cart", "cart"), None, True),                   # both seen to fill the cart
    ("shop/list", "shop/item?id=*", ("cart", "wishlist"), None, False),
    ("shop/list", "shop/item?id=*", (None, None), None, False),                      # nothing seen: in doubt
    ("shop/list", "shop/item?id=*", (None, None), ("POST", "POST"), True),
    ("shop/list", "shop/item?id=*", (None, None), ("GET", "GET"), False),            # reading changes nothing
    ("claim/assignClaim", "claim/submitClaim", ("cart", "cart"), None, False),       # the addresses name two actions
])
def test_a_list_and_one_item_join_when_both_were_seen_to_change_the_same(tmp_path, one, other, keys, calls, joined):
    steps = [step('Click "Add"', fp, fp, risk=Risk.MUTATING,
                  storage_changed=[f"local:{key}"] if key else [], place={"heading": "Claim"},
                  api_calls=[{"method": calls[n], "path": "/add"}] if calls else [])
             for n, (fp, key) in enumerate(zip(("list", "item"), keys))]
    run = split_run([steps[0]], [steps[1]])
    place(run, "list", one)
    place(run, "item", other)
    actions = {f"A{n}": {"label": 'Click "Add"', "pages": [scenarios._page(run, run.states[fp])], "page": fp,
                         "heading": "Claim", "pressed": True, "choice": False}
               for n, fp in enumerate(("list", "item"), 1)}
    rows, _, _ = scenarios.split_rows(run, [row("Make", "claim", "A1", "A2")], actions)
    assert len(rows) == (1 if joined else 2), rows


@pytest.mark.parametrize("label, listed", [
    ('Fill form and submit "Cancel" (name)', False),        # the way out of a form
    ('Fill form and submit "Continue" (name)', True),
    ('Click "Cancel"', True),                               # a button that cancels something is a function
])
def test_a_form_left_by_cancel_is_no_function(tmp_path, label, listed):
    run = split_run([step(label, "list", "list", risk=Risk.MUTATING, storage_changed=["local:x"],
                          form_fields=["name"])])
    assert bool(scenarios.actions_of(run, tmp_path)) is listed


def test_the_page_says_what_it_does_not_cover(tmp_path):
    run = split_run([under_heading('Click "Keep"', "Plan", "list", "list")])
    skip = lambda fp, label, reason: {"state_fp": fp, "label": label, "reason": reason, "risk": "safe"}
    run.skipped_candidates = [
        skip("item", "A", "breadth limit exceeded"), skip("item", "A", "breadth limit exceeded"),     # one control
        skip("item", "B", "breadth limit exceeded"), skip("users", "C", "max_depth limit reached"),
        skip("users", "D", "no reliable locator for this element"),
        skip("users", 'Click "Purge all"', "matches destructive keyword"),
        skip("list", 'Click "Keep"', "breadth limit exceeded"),                                       # pressed
        skip("list", "Docs", "external navigation to other.test")]
    left = scenarios.not_opened(run)
    assert left["cut"] == {"the breadth limit": 2, "the depth limit": 1} and left["other"] == 1
    assert left["sections"] == {"shop": 2, "admin": 1}
    said = scenarios._based_on(run, {})
    assert "Not opened: 3 controls, cut by the breadth limit (2), the depth limit (1); most in Shop (2), Admin (1)." in said
    assert "A further 1 could not be pressed." in said and "in no row above: Purge all." in said
    in_a_row = {"A1": {"label": 'Click "Purge all"', "pages": [scenarios._page(run, run.states["users"])]}}
    assert "Purge all" not in scenarios._based_on(run, in_a_row)
    in_a_row["A1"]["pages"] = ["elsewhere", *in_a_row["A1"]["pages"]]       # its row names another page first
    assert "Purge all" not in scenarios._based_on(run, in_a_row)
    back = {"A1": {"label": 'Click "Purge all"', "pages": [scenarios._page(run, run.states["users"])]}}
    run.states["users"].url_pattern += "?next=%2Fcart"                        # the same form, reached with a way back
    assert "Purge all" not in scenarios._based_on(run, back)
    run.skipped_candidates = []
    assert "No control was cut by a limit." in scenarios._based_on(run, {})


def test_every_table_ends_with_what_it_does_not_cover(tmp_path, monkeypatch):
    monkeypatch.setattr(scenario_model, "ask", Model())
    for settings in (SETTINGS, None):
        run = make_run()
        doc = scenarios.analyze(run, tmp_path, CASES, settings)
        assert "Based on what the crawl opened." in scenarios.section(run, doc)


def test_the_question_and_its_kept_answer_do_not_depend_on_the_order_of_the_walk(tmp_path):
    run = make_run()
    again = make_run()
    again.flows[0].transitions.reverse()
    a, b = scenarios.actions_of(run, tmp_path), scenarios.actions_of(again, tmp_path)
    assert [x["label"] for x in a.values()] != [x["label"] for x in b.values()]
    assert scenarios.group_request(run, a, CASES) == scenarios.group_request(again, b, list(reversed(CASES)))
    key = scenarios.question_key(run, a, CASES)
    assert key == scenarios.question_key(again, b, list(reversed(CASES)))
    other = dict(a)
    other.pop("A1")
    assert scenarios.question_key(run, other, CASES) != key != scenarios.question_key(run, a, CASES[:1])
    # what was seen after a step is no part of what the answer is about
    a["A1"]["seen"] = ["Shows: added"]
    assert scenarios.question_key(run, a, CASES) == key
    kept = scenario_model.kept_at(SETTINGS, tmp_path, key)
    kept.parent.mkdir(parents=True, exist_ok=True)
    kept.write_text(json.dumps({"answered": "m", "answer": {"scenarios": []}}), encoding="utf-8")
    assert scenario_model.ask(SETTINGS, "any text", tmp_path, kept_for=key) == ({"scenarios": []}, "m")


def test_the_answer_is_read_in_this_runs_ids():
    reply = {"scenarios": [{"name": "n", "actions": ["A1", "A2", "A9"], "last_action": "A2",
                            "cases": [{"id": "T-1", "role": "test", "action": "A2"}]}], "unseen": []}
    got = scenarios.renumbered(reply, {"A1": "A5", "A2": "A3"})["scenarios"][0]
    assert got["actions"] == ["A5", "A3", "?A9"] and got["last_action"] == "A3" and got["cases"][0]["action"] == "A3"


def by_hand(tmp_path, monkeypatch, given, settings=SETTINGS):
    monkeypatch.setattr(scenario_model, "ask", Model())
    run = make_run()
    doc = scenarios.analyze(run, tmp_path, CASES, settings)
    scenarios.assign_by_hand(doc, given)
    return run, doc, scenarios.section(run, doc)


def test_a_case_set_by_hand_stands_over_the_models_reading(tmp_path, monkeypatch):
    run, doc, page = by_hand(tmp_path, monkeypatch, [{"case": "T-1", "control": "publish"},
                                                     {"case": "T-2", "control": "Nothing of this name"}])
    tested = {r["name"]: [c["id"] for c in r["cases"]] for r in doc["rows"]}
    assert tested["Order a lamp"] == [] and [n for n, ids in tested.items() if ids] == ["Everything else (news)"]
    assert "T-1 (by hand)" in page and "Set by hand and matching nothing here: T-2 on Nothing of this name" in page


def test_without_a_model_only_what_was_set_by_hand_is_in_the_test_column(tmp_path, monkeypatch):
    run, doc, page = by_hand(tmp_path, monkeypatch, [], settings=None)
    assert "<th>Test</th>" not in page and "no test found" not in page and "What changes something: " in page
    run, doc, page = by_hand(tmp_path, monkeypatch, [{"case": "T-1", "control": "Publish"}], settings=None)
    assert "<th>Test</th>" in page and "<td>T-1</td>" in page and "set by hand" in page


def test_a_heading_narrows_what_is_set_by_hand(tmp_path):
    run = split_run([under_heading('Click "Add"', "Education", "list", "list")],
                    [under_heading('Click "Add"', "Skills", "item", "item")])
    doc = {"state": "no model", "actions": scenarios.actions_of(run, tmp_path), "cases": [{"id": "T-1"}]}
    scenarios.assign_by_hand(doc, [{"case": "T-1", "control": "add", "heading": "skills"}])
    assert doc["by_hand"] == {"A2": ["T-1"]} and not doc["unmatched_by_hand"]
    scenarios.assign_by_hand(doc, [{"case": "T-1", "control": "add", "page": "shop/list"}])
    assert doc["by_hand"] == {"A1": ["T-1"]}
    scenarios.assign_by_hand(doc, [{"case": "T-9", "control": "add"}])
    assert doc["unmatched_by_hand"] == ["T-9 on add"]


@pytest.mark.parametrize("wrong", ["T-1", [{"case": "T-1"}], [{"control": "Save"}], ["x"]])
def test_an_assignment_that_is_no_list_of_case_and_control_is_said(wrong):
    with pytest.raises(ValueError, match="scenarios.assign"):
        scenarios.assignments({"scenarios": {"assign": wrong}})
    assert scenarios.assignments({}) == []


# ---- a way there --------------------------------------------------------------------------------------------------------

def walked_run(tmp_path):
    """list -> item (by two presses or by one), then a form on item whose button was not pressed."""
    send = button("Send", inForm=True, formKind="post", type="submit")
    run = split_run([step('Open "Lists"', "list", "users"), step('Open "Item"', "users", "item")],
                    [step('Open "Shortcut to Item"', "list", "item")])
    run.states["item"].candidates = [send]
    run.states["item"].fields = [{"label": "Email", "type": "email"}]
    action = {"label": 'Click "Send"', "pages": [scenarios._page(run, run.states["item"])], "page": "shop/item",
              "heading": "", "pressed": False, "needs_sign_in": False, "blocked": False}
    return run, action


def lands_on(run, fine):
    def replay(route):
        labels = [t.action_label for t in route]
        if labels not in fine:
            return None
        state = run.states["item"]
        return state.fingerprint, state.url_pattern, {'Click "Send"'}
    return replay


def test_the_way_is_the_shortest_that_replays(tmp_path):
    run, action = walked_run(tmp_path)
    walked = ways.Walked(run, {})
    line = ways.way_to(walked, action, lands_on(run, [['Open "Shortcut to Item"']]))
    assert line == {"steps": ["Shortcut to Item", "fill in: Email"], "last": "Send", "cut": False}
    longer = ['Open "Lists"', 'Open "Item"']
    assert ways.way_to(walked, action, lands_on(run, [longer]))["steps"][:2] == ["Lists", "Item"]
    assert ways.way_to(walked, action, lands_on(run, [])) is None
    run.skipped_candidates = [{"state_fp": "list", "reason": "breadth limit exceeded", "label": "x"}]
    assert ways.way_to(walked, action, lands_on(run, [longer]))["cut"] is True


def test_the_same_page_with_other_data_is_still_the_way_and_another_page_is_not(tmp_path):
    run, action = walked_run(tmp_path)
    walked = ways.Walked(run, {})
    url = run.states["item"].url_pattern
    assert ways.way_to(walked, action, lambda route: ("other", url, {'Click "Send"'}))
    assert ways.way_to(walked, action, lambda route: ("other", url + "x", {'Click "Send"'})) is None
    assert ways.way_to(walked, action, lambda route: ("item", url, set())) is None


def test_no_way_goes_through_what_was_reached_without_adding(tmp_path):
    run, action = walked_run(tmp_path)
    walked = ways.Walked(run, {"A1": {"label": 'Open "Shortcut to Item"', "after_adding": 'Open "Lists"'}})
    line = ways.way_to(walked, action, lands_on(run, [['Open "Shortcut to Item"'], ['Open "Lists"', 'Open "Item"']]))
    assert line["steps"][:2] == ["Lists", "Item"]


def test_the_way_stands_in_the_row_with_no_test(tmp_path, monkeypatch):
    monkeypatch.setattr(scenario_model, "ask", Model())
    run = make_run()
    doc = scenarios.analyze(run, tmp_path, CASES, SETTINGS)
    wanted = scenarios.wanted_ways(doc)
    tested = [r for r in doc["rows"] if r["cases"]]
    assert len(wanted) == len(doc["rows"]) - len(tested)
    doc["routes"] = {ways.key(wanted[0]): {"steps": ["Sign in", "News"], "last": "Publish", "cut": True},
                     ways.key(wanted[1]): None}
    row_tested = tested[0]["actions"][-1]                          # a way kept for a row that has a test is not shown
    doc["routes"][ways.key(doc["actions"][row_tested])] = {"steps": ["Nowhere"], "last": "Lamp", "cut": False}
    page = scenarios.section(run, doc)
    assert "<th>Way there</th>" in page and "Sign in &gt; News &gt; <b>Publish</b>" in page
    assert "route not verified" not in page and "a shorter way may exist" in page
    assert "A way there was verified for 1 of 2 functions with no test" in page and "in bold" in page
    doc["routes"] = {ways.key(wanted[0]): None}
    none = scenarios.section(run, doc)
    assert "verified for 0 of 1 " in none and "in bold" not in none and "shorter way" not in none
    doc["routes"] = {}
    assert "A way there was" not in scenarios.section(run, doc)
    assert "Nowhere" not in page
    plain = scenarios.analyze(run, tmp_path, [], None)
    assert len(scenarios.wanted_ways(plain)) == len(plain["actions"])
    assert "<th>Way there</th>" not in scenarios.section(run, plain)


def test_a_sign_in_is_one_step_and_a_press_the_action_does_not_need_is_left_out(tmp_path):
    run, action = walked_run(tmp_path)
    run.flows = run.flows[:1]                                          # only the long way was walked
    run.flows[0].transitions[0].form_fields = ["password"]
    walked = ways.Walked(run, {})
    long = ['Open "Lists"', 'Open "Item"']
    assert ways.way_to(walked, action, lands_on(run, [long]))["steps"] == ["Sign in", "Item", "fill in: Email"]
    line = ways.way_to(walked, action, lands_on(run, [long, ['Open "Item"']]))          # the replay says: not needed
    assert line["steps"] == ["Item", "fill in: Email"]
    run.skipped_candidates = [{"state_fp": "list", "reason": "no reliable locator", "label": "x"}]
    assert ways.way_to(walked, action, lands_on(run, [long]))["cut"] is False


def test_an_unknown_embeddings_service_still_stops_a_crawl():
    from flowscout import embeddings, redaction
    with pytest.raises(redaction.ConfigError, match="unknown embeddings_provider"):
        embeddings.warn_without_key({"embeddings": {"enabled": True}, "embeddings_provider": "nobody"})


# ---- a start page that does not load ------------------------------------------------------------------------------------

def config(url):
    return {"project": "p", "start_url": url, "allowed_domains": ["127.0.0.1"], "limits": {
        "max_depth": 2, "max_breadth_per_state": 2, "max_states": 2, "max_flows": 2, "action_timeout_ms": 3000}}


def test_a_start_page_that_does_not_load_is_an_error(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "c.json").write_text(json.dumps(config("http://127.0.0.1:1/")), encoding="utf-8")
    with pytest.raises(SystemExit) as stopped:
        cli.main(["crawl", "--config", "c.json", "--out", "out", "--no-state"])
    err = capsys.readouterr().err
    assert stopped.value.code == cli.COULD_NOT_RUN and "error: the start page did not load" in err
    assert "done:" not in err and "Traceback" not in err and not (tmp_path / "out").exists()
    with pytest.raises(crawler.StartPageNotLoaded):
        crawler.crawl(config("http://127.0.0.1:1/"))
