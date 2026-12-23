"""Step 2f: flows that only stopped at the depth limit are test candidates, a state-changing submit is not cut in favour
of links, never-pressed buttons are named, item order is said only when something reordered, and drafts name pages and
links readably -- as display text only."""
from __future__ import annotations

import json

import pytest

from flowscout import codegen, draft_text, keys, observed, paths, project_state, testcase_draft, unreached
from flowscout.actions import discover_candidates
from flowscout.crawler import _order_for
from flowscout.identity import content_hash, flow_identity
from flowscout.models import (MAX_FLOWS_SKIP, STOPS_AT_DEPTH, ElementCandidate, Flow, FlowStatus, Risk, RunResult,
                              StateNode, Transition)
from flowscout.report import render_html
from flowscout.shared_steps import split_flows

BASE = "https://app.test/"
CUT = "Truncated: max_depth limit reached with 3 further action(s) available from here, never tried"


def tx(name, frm="start", to="home", risk=Risk.SAFE, outcome="ok", meta=None, choice=False, sig=None):
    return Transition(from_fp=frm, to_fp=to, action_label=f'Click "{name}"', action_norm_signature=sig or name,
                      risk=risk, outcome=outcome, is_choice=choice,
                      replay_meta=json.dumps(meta or {"tag": "button", "text": name, "textSource": "text"}))


def flow(number, steps, status=FlowStatus.UNIQUE, reason="", persona="default"):
    return Flow(id=number, status=status, duplicate_of=None, dedup_reason=reason, transitions=list(steps),
                end_state_fp=steps[-1].to_fp, persona=persona)


def stopped(number, steps, **kw):
    return flow(number, steps, FlowStatus.BLOCKED, CUT, **kw)


def make_run(flows, pages=None, config=None):
    run = RunResult(project="p2f", start_url=BASE, config={"allowed_domains": ["app.test"], **(config or {})})
    pages = {"start": "", "home": "home.html", "cart": "cart.html", "done": "done.html", **(pages or {})}
    for fp, page in pages.items():
        run.states[fp] = StateNode(fingerprint=fp, url_pattern=BASE + page, raw_url=BASE + page, title="", candidates=[])
    run.flows = list(flows)
    return run


ADD = tx("Add to cart", "home", "cart", Risk.MUTATING)
OPEN = tx("Lamp", "start", "home")


# ------------------------------------------------------------------------------------------------ 1. depth-stopped

@pytest.mark.parametrize("change,counts", [
    ({}, True),
    ({"status": FlowStatus.UNIQUE}, False),
    ({"status": FlowStatus.DUPLICATE}, False),
    ({"dedup_reason": "Terminated: action 'x' raised an error"}, False),
    ({"dedup_reason": "Truncated: max_states limit reached before this state could be explored"}, False),
    ({"transitions": []}, False),
    ({"transitions": [OPEN, tx("Pay", outcome="rejected")]}, False),
    ({"transitions": [tx("Pay", outcome="error"), ADD]}, False),
    ({"transitions": [OPEN, tx("Back", outcome="revisit")]}, True),
])
def test_only_a_flow_whose_every_step_passed_and_that_the_depth_limit_cut(change, counts):
    f = stopped(1, [OPEN, ADD])
    for name, value in change.items():
        setattr(f, name, value)
    assert f.stopped_at_depth is counts


def test_testable_flows_add_each_stopped_sequence_once_and_never_one_a_unique_flow_has():
    other = tx("Remove", "cart", "home", Risk.MUTATING)
    run = make_run([stopped(1, [OPEN, ADD]), stopped(2, [OPEN, ADD]), stopped(3, [OPEN]), flow(4, [OPEN]),
                    stopped(5, [OPEN, ADD], persona="admin"), stopped(6, [OPEN, ADD, other]),
                    flow(7, [OPEN, tx("x")], FlowStatus.BLOCKED, "Terminated: action raised an error")])
    assert [f.id for f in run.testable_flows()] == [1, 4, 5, 6]


def test_the_state_marks_a_stopped_flow_and_a_walked_out_flow_stays_the_representative(tmp_path, monkeypatch):
    monkeypatch.setattr(project_state, "PROJECTS_DIR", tmp_path)
    # one identity (same page, same changes): the unique path is the longer one
    long = [tx("About", "start", "home"), OPEN, ADD]
    run = make_run([flow(1, long), stopped(2, [OPEN, ADD]), stopped(3, [OPEN, tx("Save", "home", "done", Risk.MUTATING)])])
    state = project_state.record_run(run, "r1")
    by_steps = {tuple(r.steps): r.stops_at for r in state.flows.values()}
    assert by_steps == {tuple(t.action_label for t in long): "",
                        ('Click "Lamp"', 'Click "Save"'): "max_depth"}
    written = json.loads(project_state.state_path("p2f").read_text(encoding="utf-8"))["flows"]
    assert sorted(r.get("stops_at", "absent") for r in written.values()) == ["absent", "max_depth"]
    assert sorted(r.stops_at for r in project_state.load("p2f").flows.values()) == ["", "max_depth"]
    # the mark is dropped once the flow is walked out
    run.flows[2] = flow(3, run.flows[2].transitions)
    assert {r.stops_at for r in project_state.record_run(run, "r2").flows.values()} == {""}


def test_codegen_drafts_the_stopped_flow_and_says_so(tmp_path):
    run = make_run([stopped(1, [OPEN, ADD]), flow(2, [tx("About")])])
    flows, _note = codegen.select_candidate_flows(run, None, 0.7, approved_only=False)
    assert [f.id for f in flows] == [1, 2]
    codegen.generate(run, flows, tmp_path)
    md = (tmp_path / "drafts.md").read_text(encoding="utf-8")
    assert f"The recorded flow {STOPS_AT_DEPTH}" in md
    assert STOPS_AT_DEPTH in render_html(run, None, None)


def test_paths_replays_a_stopped_flow():
    run = make_run([stopped(1, [OPEN, ADD]), flow(2, [tx("About")])])
    seen = []

    def runner(path, fills):
        seen.append([t.action_label for t in path])
        return {"error": "stub", "steps": []}

    paths.build(run, runner)
    assert [t.action_label for t in (OPEN, ADD)] in seen


def test_a_draft_is_written_from_the_walked_out_flow_when_one_identity_has_both():
    run = make_run([stopped(1, [ADD]), flow(2, [tx("About", "start", "home"), ADD])])
    _, splits = split_flows(run.flows)
    for s in splits:
        s.test_worthy, s.prefix, s.remainder = True, [], list(s.flow.transitions)
    (case,) = testcase_draft.build_drafts(splits, run)
    assert case.flow_id == 2 and not any(STOPS_AT_DEPTH in n for n in case.notes)


# ------------------------------------------------------------------------------------------------ 3. submit priority

def cand(sig, risk=Risk.SAFE, submits=False, data=False, choice=False):
    return ElementCandidate(signature=sig, norm_signature=sig, label=sig,
                            selector=json.dumps({"tag": "button", "text": sig, **({"submits": True} if submits else {})}),
                            risk=risk, risk_reason="", discovered_via="markup", is_choice=choice, in_data_region=data)


def ordered(candidates, breadth=3, allow=True, revisit=(), external=""):
    node = StateNode(fingerprint="x", url_pattern="/", raw_url="", title="", candidates=candidates,
                     external_domain=external)
    run = RunResult(project="t", start_url=BASE, config={"allow_mutating": allow})
    idxs = _order_for(node, breadth, run, set(revisit), excursion_max_breadth=breadth)
    return [candidates[i].signature for i in idxs], run


LINKS = [cand("a"), cand("b"), cand("c")]


def pay(name="pay", **kw):
    return cand(name, Risk.MUTATING, submits=True, **kw)


def test_a_cut_submit_takes_the_place_of_the_last_link():
    kept, run = ordered(LINKS + [pay()])
    assert kept == ["a", "b", "pay"]
    assert [s["label"] for s in run.skipped_candidates] == ['Click "c"']
    assert len(run.cut_controls["x"]) == 1


def test_at_most_two_submits_are_promoted_one_per_action():
    kept, _ = ordered(LINKS + [pay("p1"), pay("p1"), pay("p2"), pay("p3")])
    assert kept == ["a", "p2", "p1"]


def test_a_kept_submit_is_not_displaced_and_not_promoted_twice():
    kept, _ = ordered([pay("p1"), cand("a"), cand("b"), pay("p1"), pay("p2")], breadth=2)
    assert kept == ["p1", "p2"]
    kept, _ = ordered([pay("p1"), pay("p2"), pay("p3")], breadth=2)
    assert kept == ["p1", "p2"]


@pytest.mark.parametrize("extra,kw", [
    (cand("x", Risk.MUTATING), {}),                      # changes state, submits no form
    (cand("x", Risk.SAFE, submits=True), {}),            # a search box
    (cand("x", Risk.DESTRUCTIVE, submits=True), {}),
    (pay("x", choice=True), {}),
    (pay("x", data=True), {}),
    (pay("x"), {"revisit": ["x"]}),
    (pay("x"), {"allow": False}),
])
def test_nothing_else_is_promoted(extra, kw):
    kept, _ = ordered(LINKS + [extra], **kw)
    assert kept == ["a", "b", "c"]


def test_a_third_party_page_keeps_its_own_order():
    form = [cand(n, submits=False) for n in "abc"]
    for c in form:
        c.selector = json.dumps({"tag": "button", "text": "continue", "inForm": True})
    kept, _ = ordered(form + [pay()], breadth=3, external="pay.test")
    assert "pay" not in kept


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


def test_the_browser_says_which_controls_submit_their_form(browser):
    page = browser.new_page()
    page.set_content('<!DOCTYPE html><body><form id="f"><input name="q"><button>bare</button>'
                     '<button type="button">plain</button><button type="reset">reset</button>'
                     '<input type="submit" value="input"></form><button form="f">outside</button>'
                     '<button>loose</button><a href="#x">link</a></body>')
    found = discover_candidates(page, "t.test", ["t.test"], [], [])[0]
    page.close()
    submits = {m["text"] for m in (json.loads(c.selector) for c in found) if m.get("submits")}
    assert submits == {"bare", "input", "outside"}


# ------------------------------------------------------------------------------------------------ 3. never pressed

def never_run(**config):
    run = make_run([flow(1, [tx("Pressed", risk=Risk.MUTATING)])], config={"allow_mutating": True, **config})
    cands = [pay("Place Order"), cand("Search", submits=True), cand("Upgrade", Risk.MUTATING), cand("link"),
             pay("Pressed"), pay("Drop"), cand("Delete", Risk.DESTRUCTIVE, submits=True),
             cand("Pick", Risk.MUTATING, choice=True), cand("Offered only", Risk.MUTATING)]
    run.states["cart"].candidates = cands
    reasons = {"Place Order": "breadth limit exceeded", "Search": "max_depth limit reached",
               "Upgrade": MAX_FLOWS_SKIP, "link": "breadth limit exceeded", "Pressed": "breadth limit exceeded",
               "Drop": "destructive wording", "Delete": "breadth limit exceeded", "Pick": "breadth limit exceeded"}
    run.skipped_candidates = [{"state_fp": "cart", "label": f'Click "{k}"', "reason": v, "risk": "safe"}
                              for k, v in reasons.items()]
    run.second_pass = {"taken": 0, "left": [{"state_fp": "cart", "label": 'Click "Place Order"',
                                             "reason": "depth: the page is at max_depth"}]}
    return run


def test_never_pressed_names_the_control_the_page_and_every_limit():
    found = unreached.never_pressed(never_run())
    assert found == [
        {"control": 'Click "Place Order"', "page": "/cart.html", "limits": ["max_breadth_per_state", "max_depth"]},
        {"control": 'Click "Search"', "page": "/cart.html", "limits": ["max_depth"]},
        {"control": 'Click "Upgrade"', "page": "/cart.html", "limits": ["max_flows"]}]


def test_what_safety_withholds_is_not_a_limit():
    names = [e["control"] for e in unreached.never_pressed(never_run(allow_mutating=False))]
    assert names == ['Click "Search"']


def test_a_clicked_anchor_counts_as_pressed():
    run = never_run()
    run.anchor_clicks = [{"state_fp": "cart", "label": 'Click "Search"'}]
    assert 'Click "Search"' not in [e["control"] for e in unreached.never_pressed(run)]


def test_the_report_names_them_at_the_top():
    page = render_html(never_run(), None, None)
    assert "Never pressed because of a limit (3)" in page
    assert page.index("Never pressed because of a limit") < page.index("<h2")
    assert "Never pressed because of a limit" not in render_html(make_run([flow(1, [OPEN])]), None, None)


# ------------------------------------------------------------------------------------------------ 4. item order

SIZE = {"tag": "select", "ariaLabel": "Size"}


def pick(value):
    return tx(value, "home", "home", meta=dict(SIZE, text=value, selectValue=value), choice=True, sig=value)


def replayed(run, orders):
    flows = {}
    for f, after in zip(run.flows, orders):
        steps = [{"url_before": BASE + "home.html", "url_after": BASE + "home.html", "before": [], "after": [],
                  "items_before": ["A", "B"], "items_after": after}]
        flows[str(f.id)] = {"status": "recorded", "path": [f.transitions[0]], "observed": steps}
    return flows


def select_drafts(orders, monkeypatch):
    run = make_run([flow(i, [pick(v)]) for i, v in enumerate(("S", "M"), 1)])
    doc = {"flows": replayed(run, orders), "stitched": []}
    monkeypatch.setattr(paths, "resolve", lambda _run, path: list(path))
    _, splits = split_flows(run.flows)
    for s in splits:
        s.test_worthy, s.prefix, s.remainder = True, [], list(s.flow.transitions)
    cases = testcase_draft.build_drafts(splits, run, doc)
    return cases, testcase_draft.render_markdown(cases, run)


def test_a_list_that_never_reorders_says_nothing_about_order(monkeypatch):
    (case,), md = select_drafts([["A", "B"], ["A", "B"]], monkeypatch)
    assert [v.order for v in case.variants] == ["", ""]
    assert "item order" not in md and "Observed order" not in md and "| S | _(fill in)_ |" in md


def test_the_step_line_speaks_of_order_only_for_a_list_that_reorders(monkeypatch):
    for after, said in ((["A", "B"], False), (["B", "A"], True)):
        run = make_run([flow(1, [pick("S")])])
        doc = {"flows": replayed(run, [after]), "stitched": []}
        monkeypatch.setattr(paths, "resolve", lambda _run, path: list(path))
        _, splits = split_flows(run.flows)
        for s in splits:
            s.test_worthy, s.prefix, s.remainder = True, [], list(s.flow.transitions)
        (case,) = testcase_draft.build_drafts(splits, run, doc)
        assert ("item order changed" in case.observed[0]) is said
        assert ("item order" in case.observed[0]) is said


def test_one_option_that_reorders_makes_every_option_say_what_it_did(monkeypatch):
    (case,), md = select_drafts([["A", "B"], ["B", "A"]], monkeypatch)
    assert [v.order for v in case.variants] == ["item order did not change", "item order changed"]
    assert "| S | item order did not change | _(fill in)_ |" in md


# ------------------------------------------------------------------------------------------------ 5. readability

@pytest.mark.parametrize("segment,is_id", [
    ("1YMWWN1N4O", True), ("OLJCESPC7Z", True), ("LS4PSXUNUM", True), ("42", True), ("*", True), ("…", False),
    ("0f8fad5b-d9cb-469f-a165-70867728950e", True), ("9b2c4e1f7a", True), ("inventory.html", False),
    ("viewEmployeeList", False), ("checkout-step-one", False), ("step1", False), ("cart", False),
    ("DASHBOARD1", True), ("SETTINGS", True),
])
def test_what_reads_as_an_id(segment, is_id):
    assert draft_text.id_like(segment) is is_id


@pytest.mark.parametrize("url,heading,title,name", [
    ("https://a.test/product/1YMWWN1N4O", "Lamp", "Shop", "Lamp"),
    ("https://a.test/product/1YMWWN1N4O", "", "Lamp | Shop", "Lamp | Shop"),
    ("https://a.test/product/1YMWWN1N4O", "", "", "Product"),
    ("https://a.test/1YMWWN1N4O", "", "", "Item"),
    ("https://a.test/inventory.html", "Products", "Swag", ""),
    ("https://a.test/", "Big sale", "Shop", ""),
])
def test_a_page_is_renamed_only_when_its_url_names_an_id(url, heading, title, name):
    assert draft_text.page_name(url, heading, title) == name


def home_link():
    t = tx("/", meta={"tag": "a", "text": "/", "textSource": "aria-label", "ariaLabel": "/"})
    t.action_label = 'Open "/"'
    return t


def test_no_link_is_called_by_a_bare_path():
    t = home_link()
    assert draft_text.step_text(t) == "Click the link to the start page"
    assert draft_text.step_text(t, "") == "Click the picture link to the start page"
    assert draft_text.short_name(t) == "start page link"
    assert draft_text.title_parts(t, "Cart") == ("Open the start page link", "on")
    deeper = tx("x", meta={"tag": "a", "text": "/cart", "textSource": "href"})
    deeper.action_label = 'Open "/cart"'
    assert draft_text.step_text(deeper) == "Click the link to the Cart page"


ID = "product/1YMWWN1N4O"


def shop_run():
    open_lamp = tx("Lamp", "start", "lamp")
    add = tx("Add to cart", "lamp", "lamp", Risk.MUTATING)
    run = make_run([flow(1, [open_lamp, add])], pages={"lamp": ID})
    run.states["lamp"].title = run.states["start"].title = "Shop"
    return run


def shop_paths(run):
    def seen(url_before, url_after, heading):
        return {"url_before": url_before, "url_after": url_after, "before": [], "after": [["heading", heading]]}

    # a step that stayed on the page comes first: its heading is not what the page is called
    stayed = {"status": "recorded", "path": [run.flows[0].transitions[1]], "observed": [seen(BASE + ID, BASE + ID, "Panel")]}
    return {"flows": {"0": stayed, "1": {"status": "recorded", "path": list(run.flows[0].transitions), "observed": [
        seen(BASE, BASE + ID, "Lamp"), seen(BASE + ID, BASE + ID, "Other")]}}, "stitched": []}


def test_drafts_name_an_id_page_by_its_heading_and_nothing_stored_changes(monkeypatch, tmp_path):
    monkeypatch.setattr(project_state, "PROJECTS_DIR", tmp_path)
    monkeypatch.setattr(paths, "resolve", lambda _run, path: list(path))
    run = shop_run()
    f = run.flows[0]

    def stored():
        return (run.to_json(), flow_identity(f, run.states), content_hash(f), keys.flow_key(f, run.states),
                project_state.observations(run), sorted(run.states))

    before = stored()
    _, splits = split_flows(run.flows)
    for s in splits:
        s.test_worthy, s.prefix, s.remainder = True, [], list(s.flow.transitions)
    (case,) = testcase_draft.build_drafts(splits, run, shop_paths(run))
    assert case.title == "Add an item to the cart on the Lamp page"
    assert case.observed[0].startswith("Opens the Lamp page")
    assert case.end_page == "Lamp" and case.structural_check.endswith(BASE + ID)
    assert stored() == before
    (case,) = testcase_draft.build_drafts(splits, run)                  # not replayed, and the title is shared
    assert case.title == "Add an item to the cart on the Product page"


def test_the_submit_mark_is_no_part_of_what_names_an_action(browser):
    """`submits` is a new key of the stored descriptor: signatures, and so fingerprints and identities, ignore it."""
    html = '<!DOCTYPE html><body><form><button data-test="go">Go</button></form>'
    plain = '<!DOCTYPE html><body><form><button type="button" data-test="go">Go</button></form>'
    found = []
    for body in (html, plain):
        page = browser.new_page()
        page.set_content(body)
        found.append(discover_candidates(page, "t.test", ["t.test"], [], [])[0])
        page.close()
    (a,), (b,) = found
    assert (a.signature, a.norm_signature, a.label) == (b.signature, b.norm_signature, b.label)
    assert json.loads(a.selector).get("submits") and "submits" not in json.loads(b.selector)


# ------------------------------------------------------------------------------------------------ 5. announcements

def test_an_announcement_nobody_sees_is_not_a_message(browser):
    page = browser.new_page()
    hidden = ('position:absolute;height:1px;width:1px;margin:-1px;clip:rect(0 0 0 0);overflow:hidden;white-space:nowrap')
    page.set_content(f'<!DOCTYPE html><body><h1>Lamp</h1><p aria-live="assertive" style="{hidden}">Shop - Product</p>'
                     f'<div role="alert" style="{hidden}">Route changed</div><p role="status">Saved</p>'
                     '<div aria-live="polite"><p>Added to cart</p></div>')
    lines = page.evaluate(paths._READ)["lines"]
    page.close()
    assert [t for k, t in lines if k == "message"] == ["Saved", "Added to cart"]
    assert not [t for _k, t in lines if t in ("Shop - Product", "Route changed")]


# ------------------------------------------------------------------------------------- what a reader sees

def kept_form(name="Add To Cart", submits=True):
    meta = {"tag": "button", "text": name, "textSource": "text", "inForm": True, **({"submits": True} if submits else {})}
    t = tx("x", meta=meta, risk=Risk.MUTATING)
    t.action_label = f'Fill form and submit "{name}" (1 field kept as the page had them)'
    return t


def test_a_form_kept_as_the_page_had_it_is_worded_for_a_tester():
    t = kept_form()
    assert draft_text.step_text(t) == 'Submit with the "Add To Cart" button, leaving the form as the page filled it'
    assert draft_text.step_text(kept_form(submits=False)).startswith('Click the "Add To Cart" button, leaving')
    assert draft_text.short_name(t) == "Add To Cart"
    assert draft_text.title_parts(t, "Lamp") == ("Add an item to the cart", "on")
    assert draft_text.title_parts(kept_form("Go"), "Lamp") == ('Submit the form with "Go"', "on")


def test_a_step_to_the_start_page_says_page_once():
    seen = {"url_before": BASE + "a.html", "url_after": BASE, "before": [], "after": []}
    assert observed.step_words(seen) == "Opens the Start page"
    seen["url_after"] = BASE + "cart.html"
    assert observed.step_words(seen) == "Opens the Cart page"


@pytest.mark.parametrize("note,said", [
    ("[the element recorded when this page was first seen was not found again on replay; x]\nLocator.click: Timeout",
     "The replay did not find an element of this path again (a page may show different content on each load)."),
    ("a shorter path was not confirmed: Locator.click: Timeout 6500ms exceeded.\nCall log:\n  - waiting",
     "A shorter path was not confirmed: the replay timed out waiting for an element."),
    ("playwright._impl._errors.Error: boom", "The replay failed."),
    ("a shorter path was not confirmed: the change at 'Fill form and submit \"Pay\" (2 fields kept as the page had "
     "them)' differs", "A shorter path was not confirmed: the change at 'submit with \"Pay\"' differs."),
    ("shortest confirmed path (3 steps recorded)", "Shortest confirmed path (3 steps recorded)."),
    ("", ""),
])
def test_a_replay_note_is_a_sentence(note, said):
    assert draft_text.replay_note(note) == said


def test_a_link_to_an_address_is_no_control_however_it_is_worded():
    run = make_run([flow(1, [OPEN])], config={"allow_mutating": True})
    links = {"Buy one": "/product/1", "Remove": "#", "Pay": "javascript:void(0)", "Save": ""}
    run.states["cart"].candidates = [
        ElementCandidate(signature=n, norm_signature=n, label=n, risk=Risk.MUTATING, risk_reason="",
                         discovered_via="markup", selector=json.dumps({"tag": "a", "text": n, "href": h}))
        for n, h in links.items()]
    run.skipped_candidates = [{"state_fp": "cart", "label": f'Open "{n}"', "reason": "breadth limit exceeded"}
                              for n in links]
    assert [e["control"] for e in unreached.never_pressed(run)] == ['Open "Remove"', 'Open "Pay"', 'Open "Save"']


def test_a_draft_note_is_worded_too():
    run = make_run([flow(1, [ADD])])
    _, splits = split_flows(run.flows)
    for s in splits:
        s.test_worthy, s.prefix, s.remainder = True, [], list(s.flow.transitions)
    doc = {"flows": {"1": {"status": "failed", "note": "Locator.click: Timeout 6500ms exceeded.\nCall log:\n  - x"}},
           "stitched": []}
    (case,) = testcase_draft.build_drafts(splits, run, doc)
    assert case.notes == ["The replay timed out waiting for an element."]
