"""Step 3d: `paths` waits for a step's own requests before it reads the page; "other paths" never repeat the written
one; a draft that uses a cart says whether a new session's cart was seen empty, and on what evidence."""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout import paths, testcase_draft
from flowscout.models import Risk, RunResult, Transition
from tests.test_draft_cases import button, drafts, make_run, tx

# ------------------------------------------------------------------------------------------------ the late answer
# The click changes nothing until the answer comes, so a page that only "stands still" is read too early.
LATE_S = 2.5
PAGE = ('<button data-test="quote" onclick="fetch(\'/quote\').then(r=>r.text()).then(t=>'
        'document.getElementById(\'out\').textContent=t)">Quote</button>'
        '<button data-test="next" onclick="document.getElementById(\'end\').textContent=\'Done\'">Next</button>'
        '<div id="out"></div><div id="end"></div>')


class _Late(BaseHTTPRequestHandler):
    def do_GET(self):
        late = self.path == "/quote"
        if late:
            time.sleep(LATE_S)
        body = "Shipping $ 8.99" if late else f"<!doctype html><body>{PAGE}</body>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *args):
        pass


def test_every_replayed_step_waits_for_its_own_requests():
    sync_api = pytest.importorskip("playwright.sync_api")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Late)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    def step(name, mark):
        meta = {"tag": "button", "text": name, "textSource": "text", "dataTest": mark}
        return Transition(from_fp="a", to_fp="a", action_label=f'Click "{name}"', action_norm_signature=mark,
                          risk=Risk.SAFE, replay_meta=json.dumps(meta))
    config = {"start_url": base + "/", "allowed_domains": ["127.0.0.1"], "limits": {"api_wait_ms": 10000}}
    run = RunResult(project="p", start_url=base + "/", config=config)
    try:
        with sync_api.sync_playwright() as pw:
            try:
                browser = pw.chromium.launch()
            except Exception:
                pytest.skip("Playwright Chromium is not available")
            # the late step is not the last one: only the final step of a crawl's replay waited for requests
            seen = paths.real_runner(run, browser)([step("Quote", "quote"), step("Next", "next")], {})
            browser.close()
    finally:
        server.shutdown()
    assert seen["error"] == ""
    assert ["text", "Shipping $ 8.99"] in seen["steps"][0]["after"]


# ------------------------------------------------------------------------------------------- the other paths
def test_a_path_that_reads_like_the_written_one_is_not_listed_and_its_key_stays():
    again = [button("Add to cart", "add")]
    hidden = [button("Add to cart", "add-2")]          # other control, same words
    run = make_run([again, hidden])
    hidden[0].action_norm_signature, hidden[0].action_label = "add", again[0].action_label   # one identity
    (case,) = drafts(run)
    assert case.other_paths == [] and len(case.keys) == 2


def test_others_than_keeps_each_different_path_once():
    assert testcase_draft._others_than("a → b", ["a → b", "c → b", "c → b"]) == ["c → b"]


# ------------------------------------------------------------------------------------------------- the cart
CHECKOUT = [button("Add to cart", "add")]
OPEN_CART = button("Go to cart", "open", risk=Risk.SAFE)
EMPTYING = button("Empty Cart", "empty")


def _reading(before=(), after=()):
    return {"before": [list(x) for x in before], "after": [list(x) for x in after], "url_before": "a",
            "url_after": "a", "item": "", "required": [], "dialog": "", "new_page": "", "items_before": [],
            "items_after": []}


SAYS = ("heading", "Your shopping cart is empty!")


def _replayed(run, readings, flow=1):
    path = run.flows[flow - 1].transitions
    return {"flows": {str(flow): {"status": "recorded", "path": [[flow, i] for i in range(len(path))],
                                  "observed": readings}}, "stitched": []}


def _preconditions(cart, readings=None, config_cart=""):
    run = make_run([CHECKOUT, [OPEN_CART, EMPTYING]], cart=config_cart, credentials=())
    for flow in run.flows:
        flow.transitions = flow.transitions[1:]                 # no sign-in: it is a step that changes data
    doc = _replayed(run, readings, flow=2) if readings else None
    shown = testcase_draft._Shown(run, doc)
    assert shown.empty_cart.get("default", "") == cart
    split = testcase_draft.FlowSplit(flow=run.flows[0], prefix=[], remainder=run.flows[0].transitions,
                                     test_worthy=True)
    one = testcase_draft._One(split=split, identity="i", key="k", title_step=split.remainder[-1], readings=None)
    return testcase_draft._preconditions(run, one, shown)[1:]


def test_a_sentence_read_in_a_new_session_before_any_change_proves_the_empty_cart():
    # flow 2 opens the cart and reads the sentence before it presses anything that changes data
    lines = _preconditions("Your shopping cart is empty!", [_reading(after=[SAYS]), _reading(before=[SAYS])])
    assert lines == ['Cart: empty (a new session\'s cart page reads "Your shopping cart is empty!").']


@pytest.mark.parametrize("readings", [
    None,                                                                                     # no replay at all
    [_reading(), _reading(before=[("control", "Cart is empty")])],                            # a control is no sentence
    [_reading(), _reading(before=[("heading", "Empty Cart")])],                               # a command, not a state
    [_reading(), _reading(after=[SAYS])],                                                     # read after the change
], ids=["no-replay", "control", "empty-cart-words", "after-the-change"])
def test_without_evidence_the_cart_state_is_not_recorded(readings):
    assert _preconditions("", readings) == ["Cart state not recorded."]


def test_a_button_that_empties_the_cart_is_no_sign_of_an_empty_cart():
    assert _preconditions("", config_cart="Empty Cart") == ["Cart state not recorded."]
    assert _preconditions("", config_cart="Cart, empty") == ['Cart: empty (the cart control reads "Cart, empty").']


def test_a_draft_that_uses_no_cart_says_nothing_about_one():
    run = make_run([[tx('Click "Remove"', "remove")]], cart="")
    (case,) = drafts(run)
    assert not any("art" in line.split(" ")[0] for line in case.preconditions)


def test_a_replay_that_changes_nothing_is_read_to_its_end_and_a_stitched_path_counts_too():
    run = make_run([CHECKOUT, [OPEN_CART, EMPTYING]], cart="", credentials=())
    for flow in run.flows:
        flow.transitions = flow.transitions[1:]
    safe = _replayed(run, [_reading(after=[SAYS])], flow=3)          # the navigation-only flow
    assert testcase_draft._empty_cart_sentences(run, safe) == {"default": SAYS[1]}
    entry = _replayed(run, [_reading(before=[SAYS]), _reading()], flow=2)["flows"]["2"]
    stitched = {"flows": {}, "stitched": [dict(entry, persona="buyer")]}
    assert testcase_draft._empty_cart_sentences(run, stitched) == {"buyer": SAYS[1]}


def test_what_one_persona_read_says_nothing_about_another():
    run = make_run([CHECKOUT, [OPEN_CART, EMPTYING]], cart="", credentials=())
    for flow in run.flows:
        flow.transitions = flow.transitions[1:]
    run.flows[1].persona = "other"
    shown = testcase_draft._Shown(run, _replayed(run, [_reading(before=[SAYS]), _reading()], flow=2))
    assert shown.empty_cart == {"other": SAYS[1]}
    split = testcase_draft.FlowSplit(flow=run.flows[0], prefix=[], remainder=run.flows[0].transitions, test_worthy=True)
    one = testcase_draft._One(split=split, identity="i", key="k", title_step=split.remainder[-1], readings=None)
    assert testcase_draft._preconditions(run, one, shown)[1:] == ["Cart state not recorded."]


def test_what_is_read_after_the_first_change_is_no_evidence():
    run = make_run([[OPEN_CART, EMPTYING, OPEN_CART]], cart="", credentials=())
    run.flows[0].transitions = run.flows[0].transitions[1:]
    doc = _replayed(run, [_reading(), _reading(), _reading(before=[SAYS], after=[SAYS])])
    assert testcase_draft._empty_cart_sentences(run, doc) == {}


def test_a_stitched_path_that_reads_like_the_written_one_is_not_listed():
    one = [button("Open", "open-1", risk=Risk.SAFE), button("Add to cart", "add")]
    two = [button("Open", "open-2", risk=Risk.SAFE), button("Add to cart", "add")]
    run = make_run([one, two], credentials=())
    for flow in run.flows:
        flow.transitions = flow.transitions[1:]
    entry = {"status": "confirmed", "item": "Lamp", "persona": "default", "observed": [_reading(), _reading()]}
    doc = {"flows": {}, "stitched": [dict(entry, path=[[n, 0], [n, 1]]) for n in (1, 2)]}
    (case,) = testcase_draft._stitched_cases(run, [], doc, testcase_draft._Shown(run, doc))
    assert case.other_paths == [] and len(case.keys) == 2
