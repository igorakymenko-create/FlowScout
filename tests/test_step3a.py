"""Step 3a, four fixes of the drafts: a step that changed nothing is dropped, what the flow acted on comes first, the
same scenario has the same title, and kept form fields are said."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from tests.test_paths import (ADD, ADD_LIST, CART, CHECKOUT, CONTINUE, EMPTY_PURCHASE, FINISH, LOGIN, OPEN, make_run,
                              names, reading, shop, tx)

from flowscout import draft_text, observed, paths, testcase_draft
from flowscout.models import Risk, RunResult, Transition
from flowscout.shared_steps import split_flows

IDLE = {"url_before": "u", "url_after": "u", "before": [["text", "x"]], "after": [["text", "x"]],
        "items_before": ["a"], "items_after": ["a"]}


def test_a_step_that_changed_nothing_is_idle():
    assert paths.idle(OPEN, IDLE)


@pytest.mark.parametrize("change", [
    {"url_after": "v"}, {"after": [["text", "x"], ["text", "y"]]}, {"after": []}, {"items_after": ["b"]},
    {"panel": "opens"}, {"dialog": "Sure?"}, {"new_page": "w"}, {"sent": ["POST /cart"]}])
def test_anything_seen_or_sent_keeps_a_step(change):
    assert not paths.idle(OPEN, {**IDLE, **change})


def test_a_step_that_changes_chooses_or_fills_is_never_idle():
    assert not paths.idle(ADD, IDLE)
    assert not paths.idle(tx("list", "list", "Go", fields=("q",)), IDLE)
    choice = tx("list", "list", "Six")
    choice.is_choice = True
    assert not paths.idle(choice, IDLE)


def replayer(idle_names, needed=(), breaks=()):
    """Answers a replay: `idle_names` change nothing; a path without a `needed` step fails, one without a `breaks`
    step shows another change at its last step."""
    asked = []

    def replay(path):
        asked.append(names(path))
        if any(n not in names(path) for n in needed):
            return {"error": "not found", "steps": []}
        steps = [dict(IDLE) if names([t])[0] in idle_names else
                 {**IDLE, "after": [["text", names([t])[0]]]} for t in path]
        if any(n not in names(path) for n in breaks):
            steps[-1] = {**steps[-1], "after": [["text", "other"]]}
        return {"error": "", "steps": steps}
    return replay, asked


def drop(path, start=0, still_good=None, **kw):
    replay, asked = replayer(**kw)
    seen = replay(path)["steps"]
    extra = {"still_good": still_good} if still_good else {}
    return names(paths.without_idle(path, seen, start, replay, **extra)[0]), asked


def test_idle_steps_go_one_at_a_time_and_stay_gone_only_when_the_replay_agrees():
    path = [OPEN, CART, ADD]
    assert drop(path, idle_names={"Lamp page"})[0] == ["Cart", "Add to cart"]
    both = {"Lamp page", "Cart"}
    assert drop(path, idle_names=both)[0] == ["Add to cart"]
    assert drop(path, idle_names=both, needed=["Cart"])[0] == ["Cart", "Add to cart"]          # one stays, one goes
    assert drop(path, idle_names=both, breaks=["Cart"])[0] == ["Cart", "Add to cart"]
    assert drop(path, idle_names=both, still_good=lambda p, s: False)[0] == names(path)


def test_no_replay_is_asked_for_without_the_last_step():
    path = [OPEN, CART]
    asked = drop(path, idle_names={"Cart"})[1]
    assert asked == [["Lamp page", "Cart"]]                                          # only the first replay


def test_a_confirmed_stitched_path_loses_its_idle_step_too():
    start = tx("list", "menu", "Start")
    opened = tx("menu", "item", "Lamp page")
    run = make_run([LOGIN, start, opened, ADD, CART, CHECKOUT], EMPTY_PURCHASE)
    answered = shop()

    def runner(path, credentials):
        out = answered(path, credentials)
        for t, seen in zip(path, out["steps"]):
            if t.action_norm_signature == "Start":
                seen["after"], seen["url_after"] = list(seen["before"]), seen["url_before"]
        return out
    (entry,) = paths.build(run, runner)["stitched"]
    assert entry["status"] == "confirmed"
    assert names(paths.resolve(run, entry["path"])) == ["Login", "Lamp page", "Add to cart", "Cart", "Checkout",
                                                        "Continue", "Finish"]
    assert len(entry["observed"]) == 7


def test_the_last_step_and_the_shared_start_are_never_dropped():
    path = [OPEN, CART, LOGIN]
    everything = {"Lamp page", "Cart", "Login"}
    assert drop(path, idle_names=everything)[0] == ["Login"]
    assert drop(path, start=1, idle_names=everything)[0] == ["Lamp page", "Login"]


def test_a_first_step_that_changes_state_is_compared_when_the_one_before_it_goes():
    # without `first=0` the lost first step shifts "Add to cart" out of the comparison of one path only
    assert drop([OPEN, ADD, CART], idle_names={"Lamp page"})[0] == ["Add to cart", "Cart"]


def test_two_steps_that_differ_at_the_first_are_told_apart():
    one, two = {**IDLE, "after": [["text", "1"]]}, {**IDLE, "after": [["text", "2"]]}
    assert paths.differing_step([ADD, CART], [one, IDLE], [ADD, CART], [two, IDLE]) == ""
    assert "differs" in paths.differing_step([ADD, CART], [one, IDLE], [ADD, CART], [two, IDLE], first=0)


def test_paths_leaves_the_idle_step_out_of_a_recorded_flow():
    run = make_run([LOGIN, OPEN, ADD], [LOGIN, ADD_LIST])          # "Login" alone is shared

    def runner(path, credentials):
        steps = [dict(IDLE) if t.action_norm_signature == "Lamp page" else
                 {**IDLE, "after": [["text", t.action_norm_signature]]} for t in path]
        return {"error": "", "steps": steps}
    prefix, _ = split_flows(run.testable_flows())
    entry = paths.build(run, runner)["flows"]["1"]
    assert entry["status"] == "shortened"
    assert names(paths.resolve(run, entry["path"])) == [n for n in ("Login", "Add to cart")]
    assert len(entry["observed"]) == 2 and len(prefix) == 1


# -------------------------------------------------------------------------------------------- what the flow acted on
def page(to="done.html", before=(), after=(), **more):
    return {**reading([], [], to=to), "before": [list(x) for x in before], "after": [list(x) for x in after], **more}


def test_the_last_step_says_whether_the_item_is_there():
    there = page(after=[["heading", "Lamp"], ["heading", "Done"]])
    assert observed.step_words(there, "Lamp", last=True) == 'Opens the Done page; "Lamp" is shown; heading "Done"'
    gone = page(after=[["heading", "Done"]])
    assert observed.step_words(gone, "Lamp", last=True) == 'Opens the Done page; "Lamp" is not shown; heading "Done"'
    assert "not shown" not in observed.step_words(gone, "Lamp")
    same = page(to="", before=[["text", "Lamp"]], after=[["text", "Lamp"]])
    same["url_after"] = same["url_before"]
    assert observed.step_words(same, "Lamp", last=True) == 'Stays on the page; "Lamp" is shown'
    assert observed.step_words(same, "Lamp") == "Stays on the page"


def test_recommendations_are_left_out_and_the_item_comes_first():
    seen = page(after=[["control", "Back"], ["control", "Lens"], ["control", "$ 5"], ["control", "Lamp"]],
                listed_after=["Lens", "$ 5", "Tube", "Roof"])
    assert observed.step_words(seen, acted={"Lamp"}) == 'Opens the Done page; appeared: "Lamp", "Back"'
    assert '"Lens"' in observed.step_words(seen)                             # no item known: nothing is left out
    assert '"Lens"' in observed.step_words(seen, acted={"Tube"})             # the list holds what was acted on
    went = page(to="", before=[["control", "Lens"], ["control", "Close"]], listed_before=["Lens"])
    went["url_after"] = went["url_before"]
    assert observed.step_words(went, acted={"Lamp"}).endswith('went: "Close"')


def test_a_path_passes_the_item_of_a_later_step_to_the_earlier_ones_and_marks_the_last():
    opened = page(to="p.html", after=[["control", "Lens"], ["control", "Add"]], listed_after=["Lens"])
    added = page(to="c.html", after=[["control", "Lamp"]], item="Lamp")
    done = page(after=[["heading", "Done"]])
    lines = observed.path_words([opened, added, done], [False] * 3)
    assert '"Lens"' not in lines[0]
    assert '"Lamp" is not shown' in lines[2] and "not shown" not in lines[1]


# ----------------------------------------------------------------------------------------------- titles and fields
def title(path, step):
    run = make_run(path, [LOGIN, OPEN])                      # the second walk leaves only "Login" shared
    _, splits = split_flows(run.testable_flows())
    one = testcase_draft._One(split=splits[0], identity="", key="", title_step=step)
    return testcase_draft._title_of(run, one, testcase_draft._Shown(run, None))


def test_adding_an_item_and_completing_the_order_is_buy_an_item():
    assert title([LOGIN, ADD, CART, CHECKOUT, CONTINUE, FINISH], FINISH) == testcase_draft.BUY_TITLE
    assert title([LOGIN, ADD_LIST, FINISH], FINISH) == testcase_draft.BUY_TITLE
    assert title([LOGIN, CHECKOUT, CONTINUE, FINISH], FINISH) != testcase_draft.BUY_TITLE       # nothing was added
    assert title([LOGIN, ADD, CART, CHECKOUT], CHECKOUT) != testcase_draft.BUY_TITLE            # not completed
    other = tx("list", "list1", "Add workout", "change")
    assert title([LOGIN, other, FINISH], FINISH) != testcase_draft.BUY_TITLE


def test_kept_fields_are_said_beside_the_filled_ones():
    t = tx("cart", "done", "Place Order", "change", fields=("cvv",))
    t.action_label = 'Fill form and submit "Place Order" (cvv=***, 2 fields kept as the page had them)'
    assert draft_text.step_text(t).endswith('button, leaving the other fields as the page filled them')
    t.action_label = 'Fill form and submit "Place Order" (cvv=***)'
    assert "leaving" not in draft_text.step_text(t)


# ---------------------------------------------------------------------------------------------------- real browser
PRODUCT = """<div><div class="info"><h5>Lamp</h5><button data-test="add" onclick="
fetch('/v1/traces',{method:'POST'}); fetch('/api/cart',{method:'POST'})">Add to cart</button></div>
<h4>You May Also Like</h4><div>""" + "".join(f'<a class="card" href="#"><p>{n}</p><p>$ {i}</p></a>'
                                              for i, n in enumerate(("Lens", "Tube", "Roof"))) + """</div></div>
<button data-test="quiet" onclick="fetch('/v1/traces',{method:'POST'}); fetch('/api/read')">Quiet</button>"""


class _Product(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(f"<!doctype html><body>{PRODUCT if self.path == '/' else ''}</body>".encode())

    def do_POST(self):
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args):
        pass


def test_real_page_the_item_the_data_request_and_the_recommendations_are_read():
    sync_api = pytest.importorskip("playwright.sync_api")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Product)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}/"

    def step(name, mark, kind):
        meta = {"tag": "button", "text": name, "textSource": "text", "dataTest": mark}
        return Transition(from_fp="a", to_fp="a", action_label=f'Click "{name}"', action_norm_signature=mark, risk=kind,
                          replay_meta=json.dumps(meta))
    run = RunResult(project="p", start_url=base, config={"start_url": base, "allowed_domains": ["127.0.0.1"]})
    try:
        with sync_api.sync_playwright() as pw:
            try:
                browser = pw.chromium.launch()
            except Exception:
                pytest.skip("Playwright Chromium is not available")
            out = paths.real_runner(run, browser)([step("Quiet", "quiet", Risk.SAFE),
                                                    step("Add to cart", "add", Risk.MUTATING)], {})
            browser.close()
    finally:
        server.shutdown()
    quiet, add = out["steps"]
    assert quiet["sent"] == [] and paths.idle(step("Quiet", "quiet", Risk.SAFE), quiet)
    assert [s.split()[0] for s in add["sent"]] == ["POST"] and "cart" in add["sent"][0]
    assert add["item"] == "Lamp"
    assert {"Lens", "Tube", "Roof", "$ 1"} <= set(add["listed_after"])


def refused(t):
    return Transition(**{**vars(t), "outcome": "rejected"})


def test_a_refused_last_change_is_said_in_the_title_and_is_never_a_purchase():
    finish = refused(FINISH)
    said = title([LOGIN, ADD, CART, CHECKOUT, CONTINUE, finish], finish)
    assert said != testcase_draft.BUY_TITLE and said.endswith(": rejected by the server")
    # an earlier refusal that a later change got past does not rename the scenario
    assert title([LOGIN, refused(ADD), ADD, CART, CHECKOUT, CONTINUE, FINISH], FINISH) == testcase_draft.BUY_TITLE
    # the step that names the draft may be a later choice: the refusal is of the change before it
    choice = Transition(**{**vars(OPEN), "is_choice": True})
    assert title([LOGIN, ADD, finish, choice], choice).endswith(": rejected by the server")
