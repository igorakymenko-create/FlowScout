"""Step 2d: one draft per identity and per select, preconditions, test data and titles a tester can follow."""
from __future__ import annotations

import ast
import json
import re

import pytest

from flowscout import codegen, draft_text, keys, testcase_draft
from flowscout.identity import flow_identity
from flowscout.models import ElementCandidate, Flow, FlowStatus, Risk, RunResult, StateNode, Transition
from flowscout.shared_steps import split_flows

LOGIN = {"tag": "input", "text": "Login", "type": "submit", "textSource": "text", "inForm": True}
BUTTON = {"tag": "button", "textSource": "text"}
SORT = {"tag": "select", "ariaLabel": "Sort products", "dataTest": "product-sort-container"}


def candidate(label):
    return ElementCandidate(signature=label, norm_signature=label, label=label, selector="{}", risk=Risk.SAFE)


def tx(label, sig, meta=None, frm="home", to="home", risk=Risk.MUTATING, fields=(), choice=False):
    return Transition(from_fp=frm, to_fp=to, action_label=label, action_norm_signature=sig, risk=risk,
                      replay_meta=json.dumps(meta) if meta else "", form_fields=list(fields), is_choice=choice)


def button(name, sig=None, **kw):
    return tx(f'Click "{name}"', sig or name, dict(BUTTON, text=name), **kw)


def option(name, value):
    return tx(f'Select "{name}" in "product-sort-container"', f"sort-{value}",
              dict(SORT, text=name, selectValue=value), frm="home", to="home", risk=Risk.SAFE, choice=True)


def make_run(paths, cart="Cart, empty", credentials=("user-name", "password")):
    login = tx('Fill form and submit "Login" (user-name, password)', "login", LOGIN, frm="start", to="home",
               fields=["user-name", "password"], risk=Risk.SAFE)
    run = RunResult(project="p", start_url="https://app.test/",
                    config={"allowed_domains": ["app.test"], "limits": {},
                            "credentials": {k: "${credentials.%s}" % k for k in credentials}})
    run.states["start"] = StateNode(fingerprint="start", url_pattern="https://app.test/", raw_url="", title="",
                                    candidates=[])
    run.states["home"] = StateNode(fingerprint="home", url_pattern="https://app.test/inventory.html", raw_url="",
                                   title="", candidates=[candidate(cart)] if cart else [])
    run.states["cart"] = StateNode(fingerprint="cart", url_pattern="https://app.test/cart.html", raw_url="",
                                   title="", candidates=[])
    for path in paths:
        for t in path:
            run.states.setdefault(t.to_fp, StateNode(fingerprint=t.to_fp, url_pattern=f"https://app.test/{t.to_fp}.html",
                                                     raw_url="", title="", candidates=[]))
    # A navigation-only flow keeps the sign-in the only step all flows share; it is not worth a draft of its own.
    paths = [*paths, [BACK]]
    run.flows = [Flow(id=i, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="",
                      transitions=[login, *path], end_state_fp=path[-1].to_fp) for i, path in enumerate(paths, 1)]
    return run


def drafts(run):
    _, splits = split_flows(run.flows)
    return testcase_draft.build_drafts(splits, run)


def generate(run, tmp_path):
    codegen.generate(run, run.flows, tmp_path)
    return ((tmp_path / "drafts.md").read_text(encoding="utf-8"),
            (tmp_path / "test_flowscout_drafts.py").read_text(encoding="utf-8"))


MENU = tx('Click "Open Menu"', "menu", dict(BUTTON, text="Open Menu"), risk=Risk.SAFE)
BACK = tx('Open "All Items"', "all", {"tag": "a", "text": "All Items"}, risk=Risk.SAFE)


def test_flows_of_one_identity_are_one_draft_with_the_shortest_path_and_every_key():
    long = [MENU, button("Add to cart", "add")]
    short = [button("Add to cart", "add")]
    other = [button("Remove", "remove")]
    run = make_run([long, short, other])
    identities = [flow_identity(f, run.states, None) for f in run.flows]
    assert identities[0] == identities[1] != identities[2]
    cases = drafts(run)
    assert len(cases) == 2
    case = cases[0]
    assert case.steps == ['Click the "Add to cart" button']
    assert case.keys == [keys.flow_key(run.flows[1], run.states, None), keys.flow_key(run.flows[0], run.states, None)]
    assert case.flow_ids == [2, 1] and case.other_paths == ["Open Menu → Add to cart"]
    assert case.key == case.keys[0]


def test_the_other_paths_leave_out_the_start_they_all_share():
    a = [MENU, button("Add to cart", "add")]
    b = [MENU, BACK, button("Add to cart", "add")]
    (case,) = drafts(make_run([a, b]))
    assert case.other_paths == ["All Items → Add to cart"]


def test_variants_of_one_select_are_one_draft_with_a_table_and_all_keys(tmp_path):
    run = make_run([[option("Name (A to Z)", "az")], [option("Price (low to high)", "lohi")], [button("Remove")]])
    cases = drafts(run)
    assert [c.title for c in cases] == ["Sort the Inventory page", "Remove an item from the Inventory page"]
    sort = cases[0]
    assert [(v.option, v.value) for v in sort.variants] == [("Name (A to Z)", "az"), ("Price (low to high)", "lohi")]
    assert [v.key for v in sort.variants] == sort.keys == [keys.flow_key(f, run.states, None) for f in run.flows[:2]]
    md, py = generate(run, tmp_path)
    assert "| Name (A to Z) | _(fill in)_ |" in md and "Observed order" not in md     # nothing was replayed
    assert "| Price (low to high) | _(fill in)_ |" in md
    assert f"**Flow keys:** `{sort.keys[0]}`, `{sort.keys[1]}`" in md
    assert 'In the list labelled "Sort products", choose each option of the table below' in md
    assert f'@pytest.mark.parametrize("option", ["az", "lohi"], ids={json.dumps(sort.keys)})' in py
    assert "select_option(value=option)" in py and "import pytest" in py
    ast.parse(py)


def test_selects_after_different_steps_stay_apart():
    run = make_run([[option("Name (A to Z)", "az")], [MENU, option("Price (low to high)", "lohi")]])
    assert len(drafts(run)) == 2 and all(not c.variants for c in drafts(run))


def test_no_pytest_import_without_variants(tmp_path):
    _, py = generate(make_run([[button("Remove")]]), tmp_path)
    assert "import pytest" not in py and "parametrize" not in py


def test_preconditions_name_the_session_the_sign_in_by_reference_and_the_empty_cart(tmp_path):
    md, py = generate(make_run([[button("Remove")]]), tmp_path)
    assert "- A new browser session at https://app.test/ (nothing added or changed before)." in md
    assert ("- Signed in with `credentials.user-name` from the config and `credentials.password` from the config. "
            'Before step 1: Fill in user name, password, then submit with the "Login" button.') in md
    assert '- Cart: empty (the cart control reads "Cart, empty").' in md
    assert "Precondition: Signed in with `credentials.user-name`" in py and "Shared precondition" not in md


def test_a_persona_is_referenced_by_its_own_credentials():
    run = make_run([[button("Remove")]])
    run.config["personas"] = [{"name": "admin", "credentials": {"user-name": "${personas.admin.user-name}"}}]
    run.flows[0].persona = "admin"
    (case,) = drafts(run)
    assert "`personas.admin.credentials.user-name` from the config" in case.preconditions[1]


@pytest.mark.parametrize("cart", ["Cart, 1 items", "", "Open Menu"])
def test_the_cart_is_only_called_empty_when_a_recorded_control_says_so(cart):
    (case,) = drafts(make_run([[button("Remove")]], cart=cart))
    assert not any(p.startswith("Cart:") for p in case.preconditions)


def test_test_data_lists_each_field_once_with_a_hint_or_a_reference(tmp_path):
    form = tx('Fill form and submit "Continue" (firstName, postalCode, email, user-name)', "cont",
              dict(LOGIN, text="Continue"), fields=["firstName", "postalCode", "email", "user-name"])
    run = make_run([[form, form]])
    (case,) = drafts(run)
    assert case.test_data == [("first name", "any text"), ("postal code", "any valid postal code"),
                              ("email", "any valid email address"),
                              ("user name", "`credentials.user-name` from the config")]
    md, _ = generate(run, tmp_path)
    assert "| postal code | any valid postal code |" in md and "| Field | Value |" in md


def test_the_expected_column_stays_empty_in_every_row(tmp_path):
    md, _ = generate(make_run([[button("Remove")], [option("A", "a")], [option("B", "b")]]), tmp_path)
    rows = [r for r in md.splitlines() if re.match(r"^\| (\d+|A|B) \|", r)]
    assert rows and all(r.endswith("| _(fill in)_ |") for r in rows)


def test_titles_are_never_equal_and_say_what_sets_a_draft_apart():
    add = button("Add to cart", "add")
    menu = lambda name: tx(f'Open "{name}"', name, {"tag": "a", "text": name}, risk=Risk.SAFE, to=name.split()[0])
    run = make_run([[add], [add, menu("Lazy Load")], [add, menu("Spinner")], [button("Reset", "reset"), add],
                    [button("Other", "other"), add]])
    titles = [c.title for c in drafts(run)]
    assert titles[0] == "Add an item to the cart on the Inventory page"
    assert titles[1] == 'Add an item to the cart on the Inventory page, then "Lazy Load"'
    assert titles[2] == 'Add an item to the cart on the Inventory page, then "Spinner"'
    assert titles[3] == 'Add an item to the cart on the Inventory page, after "Reset"'
    assert titles[4] == 'Add an item to the cart on the Inventory page, after "Other"'
    assert len(set(titles)) == len(titles)


def test_two_drafts_with_nothing_to_tell_them_apart_are_numbered():
    cases = [testcase_draft.DraftCase(key=str(i), title="Same", identity=str(i), end_page="", steps=[],
                                      structural_check="") for i in range(3)]
    testcase_draft._make_titles_unique(cases)
    assert [c.title for c in cases] == ["Same", "Same (variant 2)", "Same (variant 3)"]


def test_an_empty_cart_is_named_in_a_checkout_title_only_when_nothing_is_added():
    check = button("Checkout", "checkout", frm="cart", to="cart")
    first = tx('Open "Cart, empty"', "open", {"tag": "a", "text": "Cart, empty"}, risk=Risk.SAFE, to="cart")
    run = make_run([[first, check]])
    assert drafts(run)[0].title == "Check out with an empty cart from the Cart page"
    added = make_run([[button("Add to cart", "add"), first, check]])
    assert drafts(added)[0].title == "Check out from the Cart page"
    unknown = make_run([[first, check]], cart="")
    assert drafts(unknown)[0].title == "Check out from the Cart page"


def test_the_busiest_flow_of_a_merged_draft_places_it_and_its_count_is_shown(tmp_path):
    run = make_run([[button("Remove")], [MENU, button("Add to cart", "add")], [button("Add to cart", "add")]])
    row = lambda fid, count, rank: {"flow_id": fid, "label": "", "of": "c", "call": "c", "count": count,
                                    "confidence": "high", "route": "/", "shared_by": 0, "note": "", "rank": rank,
                                    "hot": False}
    from tests.test_heat_order import heat_doc
    run.production_heat = heat_doc([row(1, 5, 2), row(2, 100, 1)])
    md, _ = generate(run, tmp_path)
    assert md.index("## Add an item") < md.index("## Remove an item")
    assert "100 calls" in md.split("## Add an item")[1].split("## ")[0]


def test_the_title_is_taken_from_the_last_step_that_changes_something():
    run = make_run([[button("Add to cart", "add"), MENU]])
    assert drafts(run)[0].title == "Add an item to the cart on the Inventory page"
    assert draft_text.page_words("Start page") == "Start page"
