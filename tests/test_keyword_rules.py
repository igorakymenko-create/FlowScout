"""Two rules of what is pressed and how: a word for getting something does not withhold a plain link of the site, and
a card or a tile beside a form's own send button is a choice, not the thing that sends."""
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout import actions
from flowscout.models import Risk
from flowscout.risk import classify

HERE = ["shop.test"]


def risk_of(label, href="/page", plain_link=True):
    return classify(label, href, "shop.test", HERE, plain_link=plain_link)[0]


@pytest.mark.parametrize("label", ["Sign in to buy", "Pay online", "Purchase options", "Subscribe", "Donate",
                                   "Upgrade", "Checkout"])
def test_a_word_for_getting_something_does_not_withhold_a_plain_link(label):
    assert risk_of(label) == Risk.SAFE
    assert risk_of(label, plain_link=False) == Risk.MUTATING


@pytest.mark.parametrize("label", ["Delete", "Remove", "Add to cart", "Confirm", "Reset", "Save", "Update", "Submit",
                                   "Continue", "Finish", "Place order", "Buy and delete"])
def test_a_word_of_acting_on_data_withholds_a_link_whose_address_carries_the_act(label):
    assert risk_of(label, href="/items/5/delete") == Risk.MUTATING
    assert risk_of(label, href="/page?item=5") == Risk.MUTATING
    assert risk_of(label, plain_link=False) == Risk.MUTATING


@pytest.mark.parametrize("label,href", [
    ("Continue Learning", "/academy/track"), ("Add/Remove Elements", "/add_remove_elements/"),
    ("Live Updates", "/updates"), ("Continue Shopping", "/"), ("Delete", "/guides/deleted-files"),
    ("Save", "/savers.html"),
])
def test_a_word_alone_does_not_withhold_a_plain_link(label, href):
    assert risk_of(label, href=href) == Risk.SAFE


@pytest.mark.parametrize("href", ["/items/5/delete", "/cart/Remove.php", "/order/place-order", "/add_to_cart/7",
                                  "#/items/delete"])
def test_the_act_in_the_address_is_read_by_segment(href):
    assert risk_of("Remove item", href=href) == Risk.MUTATING


@pytest.mark.parametrize("href", ["/logout", "/users/sign_out", "/session/log-out?next=/", "/account/deactivate.php",
                                  "#/logout"])
@pytest.mark.parametrize("plain", [True, False])
def test_a_destructive_address_holds_whatever_the_link_says(href, plain):
    assert risk_of("Leave", href=href, plain_link=plain) == Risk.DESTRUCTIVE


def test_word_alone_takes_off_the_word_and_nothing_else():
    said = lambda label: classify(label, None, "shop.test", HERE, word_alone=True)[0]
    assert said("Strategy is living, regularly updated") == Risk.SAFE
    assert said("Log out of everything") == Risk.DESTRUCTIVE


@pytest.mark.parametrize("el,label,released", [
    ({"opensText": True}, "Can I change my answers after finishing?", True),
    ({"opensText": True}, "Save", False),
    ({}, "Can I change my answers after finishing?", False),
    ({"optionOf": 3}, "Strategy is living, regularly updated", True),
    ({"optionOf": 3}, "Save changes to cloud", False),
    ({"optionOf": 3}, "Save", False),
    ({"optionOf": 3, "picks": True}, "Updated", True),
    ({}, "Strategy is living, regularly updated", False),
    ({"optionOf": 3, "submits": True}, "Strategy is living, regularly updated", False),
    ({"opensText": True, "submits": True}, "Submit?", False),
])
def test_when_the_shape_of_a_control_says_its_words_name_a_thing(el, label, released):
    assert actions._word_is_not_enough(el, label) is released


def test_the_other_limits_still_hold_for_a_plain_link():
    assert risk_of("Buy", href="https://elsewhere.test/buy") == Risk.DESTRUCTIVE
    assert risk_of("Unsubscribe") == Risk.DESTRUCTIVE
    assert classify("Buy", "/buy", "shop.test", HERE, ["*/buy*"], plain_link=True)[0] == Risk.DESTRUCTIVE
    assert classify("Pay", "https://pay.test/x", "shop.test", HERE, excursion_domains=["pay.test"],
                    plain_link=True)[0] == Risk.MUTATING


@pytest.mark.parametrize("el,plain", [
    ({"tag": "a", "href": "/login?next=/pricing", "role": "link"}, True),
    ({"tag": "a", "href": "https://shop.test/plans"}, True),
    ({"tag": "a", "href": "plans.html"}, True),
    ({"tag": "a", "href": "#"}, False),
    ({"tag": "a", "href": "#buy"}, False),
    ({"tag": "a", "href": ""}, False),
    ({"tag": "a", "href": "javascript:pay()"}, False),
    ({"tag": "a", "href": "/buy", "role": "button"}, False),
    ({"tag": "button", "href": "/buy"}, False),
])
def test_what_a_plain_link_is(el, plain):
    assert actions._is_plain_link(el) is plain


@pytest.fixture()
def page():
    sync_api = pytest.importorskip("playwright.sync_api")
    pw = sync_api.sync_playwright().start()
    try:
        browser = pw.chromium.launch()
    except Exception as exc:
        pw.stop()
        pytest.skip(f"Chromium unavailable: {exc}")
    yield browser.new_page()
    browser.close()
    pw.stop()


def filled(page, html, control="#t", tag="div", **meta):
    """What fill_enclosing_form does before the click on `control`: None for "not a submission"."""
    page.set_content(html)
    return actions.fill_enclosing_form(page, {"inForm": True, "tag": tag, "role": "", "type": "", "id": control[1:],
                                              "dataTest": "", "href": "", "text": "Tile", **meta}, {})


def form(inside):
    return f'<form id="f"><input name="who"><div id="t">Tile</div>{inside}</form>'


@pytest.mark.parametrize("send", ['<button>Send</button>', '<button type="SUBMIT">Send</button>',
                                  '<input type="submit" value="Send">', '<input type="image" alt="Send" width="9" height="9">'])
def test_a_plain_element_beside_a_send_button_is_not_the_sender(page, send):
    assert filled(page, form(send)) is None
    assert page.input_value("input[name=who]") == ""


@pytest.mark.parametrize("send", ["", '<button type="button">Cancel</button>', '<button style="display:none">Send</button>',
                                  '<button style="visibility:hidden">Send</button>'])
def test_without_a_visible_send_button_the_plain_element_may_be_what_sends(page, send):
    assert filled(page, form(send))
    assert page.input_value("input[name=who]")


@pytest.mark.parametrize("html,meta", [
    ('<button id="t">Tile</button>', {"tag": "button"}),
    ('<div id="t" role="button">Tile</div>', {"role": "button"}),
    ('<my-button id="t">Tile</my-button>', {"tag": "my-button"}),
])
def test_a_control_is_still_filled_for_beside_another_send_button(page, html, meta):
    assert filled(page, f'<form><input name="who">{html}<button>Other</button></form>', **meta)


CONTACT = """<!doctype html><title>Contact</title><h1>Contact</h1>
<form method="post" action="/contact"><input name="name" placeholder="Name"><textarea name="msg"></textarea>
<div class="grid"><div class="tile on">General</div><div class="tile">Website</div><div class="tile">Ideas</div></div>
<button type="submit">Send</button></form>
<a href="/login?next=/pricing">Sign in to buy</a>
<a href="#">Buy now</a>
<a href="/items/1/delete">Delete item</a>
<button id="b">Upgrade</button>
<style>.tile{cursor:pointer;display:inline-block;padding:8px}.on{color:green}</style>
<script>document.querySelectorAll('.tile').forEach(t => t.onclick = () => {
  document.querySelectorAll('.tile').forEach(o => o.classList.remove('on')); t.classList.add('on'); });</script>"""
SEEN: list = []


class _H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        SEEN.append(("GET", self.path))
        body = CONTACT if self.path == "/" else "<!doctype html><title>Log in</title><h1>Log in</h1>"
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        SEEN.append(("POST", self.path))
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()


def test_a_crawl_with_the_guard_on_follows_the_link_and_presses_the_tiles_as_choices():
    pytest.importorskip("playwright.sync_api")
    from flowscout.crawler import crawl
    server = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    del SEEN[:]
    try:
        run = crawl({"project": "tiles", "start_url": f"http://127.0.0.1:{server.server_address[1]}/",
                     "allow_mutating": False, "allowed_domains": ["127.0.0.1"], "semantic_dedup": {"enabled": False},
                     "limits": {"max_depth": 2, "max_breadth_per_state": 12, "max_states": 8, "max_flows": 20}})
    finally:
        server.shutdown()
    pressed = {t.action_label for f in run.flows for t in f.transitions}
    assert {'Click "Website"', 'Click "Ideas"', 'Open "Sign in to buy"'} <= pressed, pressed
    assert not any(label.startswith("Fill form") for label in pressed), pressed
    withheld = {s["label"] for s in run.skipped_candidates}
    for label in ("Buy now", "Delete item", "Upgrade", "Send"):
        assert any(label in w for w in withheld), (label, withheld)
    assert not [e for e in SEEN if e[0] != "GET"] and ("GET", "/items/1/delete") not in SEEN


SHAPES = """<!doctype html><h3><button id="faq">Can I update this later?</button></h3>
<button aria-expanded="false">Do you save my data?</button>
<ul><li><button>Our plan is reviewed and updated monthly</button></li><li><button>Our plan is never looked at again</button>
</li><li><button>There is no plan written down anywhere</button></li></ul>
<div><button>Save</button><button>Cancel</button><button>Close</button></div>
<div><button aria-pressed="false">Buy</button><button aria-pressed="true">Reset</button><button aria-pressed="false">Keep</button></div>
<div><button>Reset All Progress</button><button>Save Changes to Cloud</button></div>
<button>Upgrade to Pro</button>
<div><button>Please remove every item from this list</button><button>Keep them</button></div>
<a href="/academy/track">Continue Learning</a> <a href="/items/5/delete">Remove item</a> <a href="/logout">Leave</a>"""


def test_the_shapes_are_read_from_the_page(page):
    page.set_content(SHAPES)
    found = actions.discover_candidates(page, "shop.test", HERE)[0]
    risk = {c.label: c.risk for c in found}
    safe = {label for label, r in risk.items() if r == Risk.SAFE}
    assert {"Can I update this later?", "Do you save my data?", "Our plan is reviewed and updated monthly",
            "Reset"} <= safe, risk
    for held in ("Save", "Reset All Progress", "Save Changes to Cloud", "Upgrade to Pro",
                 "Please remove every item from this list"):               # two buttons are no group
        assert risk[held] == Risk.MUTATING, (held, risk)


def test_a_single_submit_link_follows_the_rule_of_the_others():
    assert risk_of("Submit Claim", href="/new") == Risk.SAFE
    assert risk_of("Submit Claim", href="/submit-claim") == Risk.MUTATING
    assert risk_of("Submit Claim", href="#", plain_link=False) == Risk.MUTATING


@pytest.mark.parametrize("label", ["X", "", "a", "Open"])
@pytest.mark.parametrize("href,risk", [
    ("/delete_item", Risk.MUTATING), ("/deleteItem", Risk.MUTATING), ("/remove-user", Risk.MUTATING),
    ("/items/DeleteAll.php", Risk.MUTATING), ("/logout", Risk.DESTRUCTIVE), ("/logOut", Risk.DESTRUCTIVE),
    ("/user/sign-out", Risk.DESTRUCTIVE), ("/deleteAccount", Risk.DESTRUCTIVE),
    ("/blog/how-to-delete-an-account", Risk.SAFE), ("/add_remove_elements/", Risk.SAFE), ("/live_updates", Risk.SAFE),
    ("/guides/deleted-files", Risk.SAFE), ("/checkout", Risk.SAFE), ("/buy-now", Risk.SAFE), ("/", Risk.SAFE),
])
def test_an_address_holds_by_itself_when_a_segment_begins_with_a_held_word(label, href, risk):
    assert risk_of(label, href=href) == risk
