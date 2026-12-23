"""`flowscout paths` (step 2e): what may be shortened or stitched, what a replay must show, and the drafts made of it.
The planner and the rules run on hand-built runs with a fake replayer; one test reads real pages in a browser."""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout import codegen, draft_text, observed, paths
from flowscout.models import ElementCandidate, Flow, FlowStatus, Risk, RunResult, StateNode, Transition

URL = "https://app.test/"
PAGES = {"start": "", "list": "list.html", "menu": "list.html", "item": "item.html", "item1": "item.html",
         "list1": "list.html", "cart": "cart.html", "cart1": "cart.html", "one": "one.html", "over": "over.html",
         "done": "done.html", "other": "other.html"}


def tx(frm, to, name, kind="nav", sig=None, fields=()):
    meta = {"tag": "button", "text": name, "textSource": "text"}
    label = f'Fill form and submit "{name}" (code)' if fields else f'Click "{name}"'
    return Transition(from_fp=frm, to_fp=to, action_label=label, action_norm_signature=sig or name,
                      risk=Risk.MUTATING if kind == "change" else Risk.SAFE, outcome="ok",
                      replay_meta=json.dumps(meta), form_fields=list(fields))


LOGIN = tx("start", "list", "Login")
MENU = tx("list", "menu", "Open Menu")
DETOUR = tx("menu", "other", "About us")
BACK = tx("other", "list", "All Items")
OPEN = tx("list", "item", "Lamp page")
ADD = tx("item", "item1", "Add to cart", "change")
ADD_LIST = tx("list", "list1", "Add to cart", "change", sig="add-lamp")
VIEW = tx("list1", "item1", "View details")
CART = tx("item1", "cart1", "Cart")
EMPTY = tx("list", "cart", "Empty cart")
CHECKOUT = tx("cart1", "one", "Checkout", "change")
CHECKOUT_EMPTY = tx("cart", "one", "Checkout", "change")
CONTINUE = tx("one", "over", "Continue", "change")
FINISH = tx("over", "done", "Finish", "change")
CANCEL = tx("one", "cart1", "Cancel", "change")
REMOVE = tx("cart1", "cart", "Remove", "change")


def make_run(*walks, config=None):
    run = RunResult(project="p", start_url=URL, config={"allowed_domains": ["app.test"], **(config or {})})
    for fp, page in PAGES.items():
        run.states[fp] = StateNode(fingerprint=fp, url_pattern=URL + page, raw_url=URL + page, title="", candidates=[])
    run.flows = [Flow(id=i, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=list(walk),
                      end_state_fp=walk[-1].to_fp) for i, walk in enumerate(walks, 1)]
    return run


LONG_ADD = [LOGIN, MENU, DETOUR, BACK, OPEN, ADD]
TO_CHECKOUT = [LOGIN, OPEN, ADD, CART, CHECKOUT]
EMPTY_PURCHASE = [LOGIN, EMPTY, CHECKOUT_EMPTY, CONTINUE, FINISH]
LIST_ADD = [LOGIN, ADD_LIST, VIEW]


def names(path):
    return [t.action_label.split('"')[1] for t in path]


def test_only_the_way_is_shortened_never_a_change_or_the_last_step():
    run = make_run(LONG_ADD, [LOGIN, OPEN, ADD, CART, REMOVE, MENU], [LOGIN, OPEN])
    graph = paths.Graph(run)
    assert names(paths.shorten(graph, run.flows[0].transitions[1:], "item1")) == ["Lamp page", "Add to cart"]
    kept = names(paths.shorten(graph, run.flows[1].transitions[1:], "menu"))
    assert kept[-1] == "Open Menu" and "Add to cart" in kept and "Remove" in kept


def test_a_last_step_is_not_swapped_for_another_link_to_the_same_page():
    again = tx("menu", "list", "All Items")
    run = make_run([LOGIN, MENU, DETOUR, BACK, MENU, again], [LOGIN, tx("menu", "list", "Back to products")])
    graph = paths.Graph(run)
    short = paths.shorten(graph, run.flows[0].transitions[1:], "list")
    assert names(short) == ["Open Menu", "All Items"]


def test_stitched_paths_carry_the_item_to_the_furthest_page_and_nothing_else():
    run = make_run(TO_CHECKOUT, EMPTY_PURCHASE, LIST_ADD, [LOGIN, OPEN, ADD, CART, CHECKOUT, CANCEL],
                   [LOGIN, OPEN, ADD, CART, REMOVE])
    found = paths.stitched(paths.Graph(run), run.flows)
    assert sorted(names(p) for p in found) == sorted([
        ["Login", "Lamp page", "Add to cart", "Cart", "Checkout", "Continue", "Finish"],
        ["Login", "Add to cart", "View details", "Cart", "Checkout", "Continue", "Finish"]])


def test_nothing_is_stitched_when_the_page_was_reached_with_the_item():
    bought = [LOGIN, OPEN, ADD, CART, CHECKOUT, CONTINUE, FINISH]
    run = make_run(bought, TO_CHECKOUT)
    assert paths.stitched(paths.Graph(run), run.flows) == []


def test_the_last_step_must_still_lead_to_the_recorded_page():
    run = make_run([LOGIN, MENU, DETOUR, tx("other", "cart", "Next")], [LOGIN, tx("list", "one", "Next")])
    short = paths.shorten(paths.Graph(run), run.flows[0].transitions[1:], "cart")
    assert names(short) == ["Open Menu", "About us", "Next"]


WRAP = tx("cart1", "done", "Gift wrap", "change")


def test_a_flow_that_went_back_carries_nothing_on():
    run = make_run([LOGIN, OPEN, ADD, CART, CHECKOUT, CANCEL], [LOGIN, tx("list", "cart1", "Cart"), WRAP])
    assert paths.stitched(paths.Graph(run), run.flows[:1]) == []


def test_a_stitched_path_does_not_go_back_on_its_way():
    run = make_run(TO_CHECKOUT, [LOGIN, EMPTY, CHECKOUT_EMPTY, CANCEL], [LOGIN, tx("list", "cart1", "Cart"), WRAP])
    assert paths.stitched(paths.Graph(run), run.flows[:1]) == []


def test_a_rejected_purchase_gets_no_draft(tmp_path):
    run = make_run(TO_CHECKOUT, EMPTY_PURCHASE)
    codegen.generate(run, run.flows, tmp_path, paths=paths.build(run, shop(broken_add=True)))
    assert "Buy an item" not in (tmp_path / "drafts.md").read_text(encoding="utf-8")


def reading(before=(), after=(), url="list.html", to=None, item="", **extra):
    return {"before": [["text", x] for x in before], "after": [["text", x] for x in after],
            "url_before": URL + url, "url_after": URL + (to or url), "item": item, "items_before": [],
            "items_after": [], "required": [], "dialog": "", "new_page": "", **extra}


def shop(broken_add=False, lost=False):
    """A replayer that answers as the shop would: the cart holds the lamp once "Add to cart" was clicked."""
    def runner(path, credentials):
        steps, cart = [], False
        for t in path:
            name = t.action_label.split('"')[1]
            shown = ["Lamp"] if cart and t.from_fp in ("cart1", "cart", "over", "one") else []
            there = ["Lamp"] if cart and t.to_fp in ("cart1", "over") else []
            seen = reading(shown, [f"{t.to_fp} page"] + there, url=PAGES[t.from_fp], to=PAGES[t.to_fp])
            if name == "Add to cart":
                seen["item"] = "Lamp"
                cart = not broken_add
            if name == "Finish" and lost:
                seen["before"] = []
            steps.append(seen)
        return {"error": "", "steps": steps}
    return runner


def test_a_shortened_path_is_kept_only_when_every_change_looks_the_same():
    run = make_run(LONG_ADD, [LOGIN, OPEN])
    doc = paths.build(run, shop())
    assert doc["flows"]["1"]["status"] == "shortened" and len(doc["flows"]["1"]["path"]) == 3

    def different(path, credentials):
        out = shop()(path, credentials)
        if len(path) < 6:
            out["steps"][-1]["after"] = [["message", "Out of stock"]]
        return out
    entry = paths.build(run, different)["flows"]["1"]
    assert entry["status"] == "recorded" and "differs" in entry["note"] and len(entry["path"]) == 6


def test_a_change_before_the_last_step_is_compared_too():
    run = make_run([LOGIN, MENU, DETOUR, BACK, OPEN, ADD, CART, CHECKOUT], [LOGIN, OPEN])

    def different(path, credentials):
        out = shop()(path, credentials)
        if len(path) < 8:
            out["steps"][2]["after"] = [["badge", "2"]]           # the add, not the last step
        return out
    entry = paths.build(run, different)["flows"]["1"]
    assert entry["status"] == "recorded" and "Add to cart" in entry["note"]


def test_a_path_that_stops_is_reported_not_written():
    run = make_run(LONG_ADD, [LOGIN, OPEN])
    doc = paths.build(run, lambda path, credentials: {"error": "element not found", "steps": []})
    assert doc["flows"]["1"] == {"status": "failed", "note": "element not found"}
    assert any("element not found" in line for line in paths.summary_lines(doc))
    assert any(line.endswith("(the stitching rule is confirmed on saucedemo only)") for line in paths.summary_lines(doc))


@pytest.mark.parametrize("kw,why", [({"broken_add": True}, "not shown in the cart"),
                                    ({"lost": True}, "last page before the final step")])
def test_a_purchase_without_the_item_on_the_way_is_rejected(kw, why):
    run = make_run(TO_CHECKOUT, EMPTY_PURCHASE)
    (entry,) = paths.build(run, shop(**kw))["stitched"]
    assert entry["status"] == "rejected" and why in entry["note"] and "observed" not in entry


def test_the_drafts_of_a_replayed_run(tmp_path):
    run = make_run(TO_CHECKOUT, EMPTY_PURCHASE, LIST_ADD, LONG_ADD)
    doc = paths.build(run, shop())
    assert [e["status"] for e in doc["stitched"]] == ["confirmed", "confirmed"]
    paths.write(run, tmp_path, doc)
    loaded, why = paths.load(run, tmp_path)
    assert why == ""
    codegen.generate(run, run.flows, tmp_path / "out", paths=loaded)
    md = (tmp_path / "out" / "drafts.md").read_text(encoding="utf-8")
    py = (tmp_path / "out" / "test_flowscout_drafts.py").read_text(encoding="utf-8")
    assert md.count("## Buy an item\n") == 1
    bought = md.split("## Buy an item\n")[1].split("\n## ")[0]
    assert "the stitching rule is confirmed on saucedemo only" in bought
    assert "Other paths to the same result (1):** Add to cart → View details" in bought
    assert bought.count("`, `") == 1 and "Observed (replay; not a check)" in bought and '"Lamp" is shown' in bought
    assert "Shortest confirmed path (5 steps recorded)." in md
    assert "# observed: " in py and "def test_" in py
    compile(py, "drafts", "exec")
    codegen.generate(run, run.flows, tmp_path / "plain")
    plain = (tmp_path / "plain" / "drafts.md").read_text(encoding="utf-8")
    assert "Observed (" not in plain and "Buy an item" not in plain


def test_a_shortened_path_does_not_change_the_flow_key(tmp_path):
    run = make_run(LONG_ADD, [LOGIN, OPEN])
    keys = []
    for doc in (None, paths.build(run, shop())):
        codegen.generate(run, run.flows, tmp_path, paths=doc)
        keys.append((tmp_path / "drafts.md").read_text(encoding="utf-8").split("**Flow key:** `")[1].split("`")[0])
    assert keys[0] == keys[1]


def test_paths_of_another_crawl_are_not_used(tmp_path):
    run = make_run(LONG_ADD, [LOGIN, OPEN])
    paths.write(run, tmp_path, paths.build(run, shop()))
    other = make_run(TO_CHECKOUT)
    assert paths.load(other, tmp_path)[0] is None and "another crawl" in paths.load(other, tmp_path)[1]
    assert paths.load(run, tmp_path / "nowhere")[0] is None


def test_no_credential_value_is_written_to_paths_json(tmp_path):
    config = {"credentials": {"user": "kim.private.login"}}
    run = make_run(LONG_ADD, [LOGIN, OPEN], config=config)

    def greeting(path, credentials):
        out = shop()(path, credentials)
        out["steps"][-1]["after"].append(["heading", "Hello kim.private.login"])
        return out
    paths.write(run, tmp_path, paths.build(run, greeting))
    text = (tmp_path / paths.FILE).read_text(encoding="utf-8")
    assert "kim.private.login" not in text and "${credentials.user}" in text


def menu_run():
    """A page with a menu: "Shut" closes it, "Open Menu" opens it and is there when the page is first reached."""
    opens, shuts = tx("list", "menu", "Open Menu"), tx("menu", "list", "Shut")
    run = make_run([LOGIN, opens, shuts], [LOGIN, OPEN], [LOGIN, tx("item", "list", "Back")])
    held = lambda *labels: [ElementCandidate(signature=x, norm_signature=x, label=x, selector="{}", risk=Risk.SAFE)
                            for x in labels]
    run.states["list"].candidates, run.states["menu"].candidates = held("Open Menu"), held("Shut", "About")
    return run


def test_a_closing_control_is_found_by_what_it_does_and_the_opening_one_is_not():
    assert paths.closing_controls(paths.Graph(menu_run())) == {"shut"}


def test_a_control_that_is_there_when_a_page_is_reached_is_no_closing_control():
    run = menu_run()
    run.states["item"].candidates = run.states["menu"].candidates           # reached from the list: there on arrival
    assert paths.closing_controls(paths.Graph(run)) == set()


def labelled(*names):
    return [ElementCandidate(signature=x, norm_signature=x, label=x, selector="{}", risk=Risk.SAFE) for x in names]


def test_a_control_that_changes_something_is_no_closing_control():
    run = make_run([LOGIN, OPEN, ADD], [LOGIN, OPEN])
    run.states["item"].candidates = labelled("Add to cart")          # gone after the click, and never there on arrival
    run.states["item"].url_pattern, run.states["list"].candidates = run.states["item1"].url_pattern, []
    run.flows[0].transitions[1:2] = [tx("list", "item", "Lamp page")]
    run.states["list"].url_pattern = run.states["item"].url_pattern
    assert paths.closing_controls(paths.Graph(run)) == set()


def test_a_control_on_the_first_page_is_no_closing_control():
    run = make_run([tx("start", "other", "Accept cookies"), LOGIN], [LOGIN, OPEN])
    run.states["other"].url_pattern = run.states["start"].url_pattern        # the same page, the banner gone
    run.states["start"].candidates = labelled("Accept cookies")
    assert paths.closing_controls(paths.Graph(run)) == set()


def test_a_menu_left_open_on_the_recorded_way_does_not_reject_the_shorter_one():
    run = menu_run()
    open_menu = run.flows[0].transitions[1]
    run.flows[0].transitions[1:] = [open_menu, tx("menu", "menu", "About"), ADD_LIST]
    run.flows[0].end_state_fp = "list1"
    run.flows.append(Flow(id=9, status=FlowStatus.DUPLICATE, duplicate_of=None, dedup_reason="",
                          transitions=[LOGIN, open_menu, tx("menu", "list", "Shut")], end_state_fp="list"))

    def runner(path, credentials):
        out = shop()(path, credentials)
        if any(t is open_menu for t in path):
            out["steps"][-1]["before"] = out["steps"][-1]["before"] + [["control", "Shut"]]
        return out
    entry = paths.build(run, runner)["flows"]["1"]
    assert entry["status"] == "shortened", entry["note"]


def test_a_panel_left_open_on_the_way_is_no_change_of_a_later_step():
    open_menu = reading(["Cart"], ["Cart page"], to="cart.html")
    open_menu["before"].append(["control", "Shut"])
    closed_menu = reading(["Cart"], ["Cart page"], to="cart.html")
    a, b = paths.without_panel(open_menu, {"shut"}), paths.without_panel(closed_menu, {"shut"})
    assert paths.change_of(a) == paths.change_of(b) and a["panel"] == "closes" and b["panel"] == ""
    opened = reading([], [])
    opened["after"] = [["control", "Shut"]]
    assert observed.step_words(paths.without_panel(opened, {"shut"})) == "Stays on the page; a panel opens"


def test_a_step_to_another_page_lists_nothing_of_the_one_it_left():
    seen = reading([], [], to="done.html")
    seen["before"] = [["text", "Lamp"], ["badge", "1"], ["control", "Finish"]]
    assert observed.step_words(seen, item="Lamp") == "Opens the Done page"
    seen["url_after"] = seen["url_before"]
    assert observed.step_words(seen, item="Lamp") == ('Stays on the page; "Lamp" is gone; the badge is gone; '
                                                      'went: "Finish"')


@pytest.mark.parametrize("picture,words", [
    ("Lamp", 'Click the picture link for "Lamp"'),
    ("", 'Click the picture link labelled "View Lamp" (hidden label)'),
    (None, 'Click the link labelled "View Lamp" (no visible text)')])
def test_a_control_without_text_is_named_by_what_is_seen(picture, words):
    t = tx("list", "item", "View Lamp")
    t.action_label = 'Open "View Lamp"'
    t.replay_meta = json.dumps({"tag": "a", "text": "View Lamp", "textSource": "aria-label", "ariaLabel": "View Lamp"})
    assert draft_text.step_text(t, picture) == words


def test_the_picture_a_replay_saw_names_the_step_in_both_drafts(tmp_path):
    run = make_run(LONG_ADD, [LOGIN, OPEN])
    OPEN_META = json.dumps({"tag": "button", "text": "Lamp page", "textSource": "aria-label"})
    for flow in run.flows:
        for i, t in enumerate(flow.transitions):
            if t is OPEN:
                flow.transitions[i] = dataclasses.replace(t, replay_meta=OPEN_META)

    def pictured(path, credentials):
        out = shop()(path, credentials)
        for t, seen in zip(path, out["steps"]):
            seen["picture"] = "Lamp" if t.action_norm_signature == "Lamp page" else None
        return out
    codegen.generate(run, run.flows, tmp_path, paths=paths.build(run, pictured))
    for name in ("drafts.md", "test_flowscout_drafts.py"):
        assert 'the picture button for "Lamp"' in (tmp_path / name).read_text(encoding="utf-8"), name


def test_the_replay_time_is_the_local_one():
    at = paths.build(make_run(LONG_ADD, [LOGIN, OPEN]), shop())["at"]
    assert at[:10] == dt.datetime.now().strftime("%Y-%m-%d") and at[-6] in "+-"
    assert dt.datetime.fromisoformat(at).utcoffset() == dt.datetime.now().astimezone().utcoffset()


def test_what_a_step_showed_is_told_with_what_to_check_first():
    seen = reading(["Cart is empty", "0"], [], to="done.html")
    seen["after"] = [["heading", "Done"], ["message", "Thank you"], ["text", "Lamp"], ["badge", "1"],
                     ["control", "Back"], ["control", "Print"], ["control", "Share"], ["control", "Help"]]
    seen["before"] = [["control", "Finish"]]
    line = observed.step_words(seen, item="Lamp")
    assert line == ('Opens the Done page; heading "Done"; message "Thank you"; "Lamp" is shown; the badge shows "1"; '
                    'appeared: "Back", "Print", "Share" and 1 more')


@pytest.mark.parametrize("after,words", [(["B", "A"], "item order changed"), (["A", "B"], "item order did not change"),
                                         (["A", "C"], "item order not recorded")])
def test_a_sort_is_judged_by_the_order_of_the_items(after, words):
    seen = reading(items_before=["A", "B"], items_after=after)
    assert observed.step_words(seen, sorting=True).endswith(words)


# ------------------------------------------------------------------------------------------------------- real browser
SHOP = {
    "/": '<a data-test="shop" href="/shop">Open shop</a>',
    "/shop": '<nav><a href="/">Menu link</a></nav><div class="box"><div class="item_name">Lamp</div>'
             '<button data-test="add" onclick="ADD">Add to cart</button></div><a data-test="cart" href="/cart">Cart</a>'
             '<a data-test="pic" href="/shop" aria-label="See it"><img alt="Lamp" src="x.png" width=9 height=9></a>',
    "/cart": '<h1>Cart</h1><div id="rows"></div><a data-test="checkout" href="/over">Checkout</a>SHOW',
    "/over": '<h1>Overview</h1><div id="rows"></div><a data-test="finish" href="/done">Finish</a>SHOW',
    "/done": '<h2 class="complete-header">Thank you</h2>',
}
SHOW = ("<script>if(localStorage.lamp)document.getElementById('rows').innerHTML="
        "'<div class=item_name>Lamp</div>'</script>")


class _Shop(BaseHTTPRequestHandler):
    add = "localStorage.lamp=1"

    def do_GET(self):
        page = SHOP.get(self.path, "").replace("ADD", self.add).replace("SHOW", SHOW)
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(f"<!doctype html><body>{page}</body>".encode())

    def log_message(self, *args):
        pass


@pytest.mark.parametrize("add,why", [("localStorage.lamp=1", ""), ("void 0", '"Lamp" is not shown in the cart')])
def test_real_pages_a_silent_add_is_rejected_though_the_end_is_reached(add, why):
    sync_api = pytest.importorskip("playwright.sync_api")
    handler = type("H", (_Shop,), {"add": add})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    def step(name, mark, frm, to, kind=Risk.SAFE):
        meta = {"tag": "button" if mark == "add" else "a", "text": name, "textSource": "text", "dataTest": mark}
        return Transition(from_fp=frm, to_fp=to, action_label=f'Click "{name}"', action_norm_signature=mark, risk=kind,
                          replay_meta=json.dumps(meta))
    path = [step("Open shop", "shop", "a", "b"), step("Add to cart", "add", "b", "c", Risk.MUTATING),
            step("Cart", "cart", "c", "d"), step("Checkout", "checkout", "d", "e", Risk.MUTATING),
            step("Finish", "finish", "e", "f", Risk.MUTATING)]
    run = RunResult(project="p", start_url=base + "/", config={"start_url": base + "/", "allowed_domains": ["127.0.0.1"]})
    try:
        with sync_api.sync_playwright() as pw:
            try:
                browser = pw.chromium.launch()
            except Exception:
                pytest.skip("Playwright Chromium is not available")
            seen = paths.real_runner(run, browser)(path, {})
            look = step("See it", "pic", "b", "b")
            look.replay_meta = json.dumps({"tag": "a", "text": "See it", "textSource": "aria-label", "dataTest": "pic"})
            assert paths.real_runner(run, browser)([path[0], look], {})["steps"][1]["picture"] == "Lamp"
            browser.close()
    finally:
        server.shutdown()
    assert seen["error"] == "" and seen["steps"][-1]["url_after"].endswith("/done")
    assert paths.item_missing(path, seen["steps"]) == ("Lamp", why)
    last = observed.path_words(seen["steps"], [False] * 5)[-1]
    assert 'heading "Thank you"' in last and "Menu link" not in str(seen["steps"])
