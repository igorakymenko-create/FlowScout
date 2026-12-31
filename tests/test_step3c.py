"""Step 3c: `paths` and content the site fills by itself. The config's `data_regions` are left out of what two replays
are compared on and are no proof that an item is there; a UUID is compared as "a UUID". One small shop in a real
browser, with random recommendations that always show the item, and one broken variant per way a path can be wrong."""
from __future__ import annotations

import itertools
import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout import observed, paths
from flowscout.models import Risk, RunResult, Transition

ADD_LAMP = "localStorage.item='Lamp'"
PAGES = {
    "/": '<a data-test="shop" href="/shop">Open shop</a>',
    "/shop": '<div><div class="item_name">Lamp</div><button data-test="add" onclick="ADD">Add to cart</button></div>'
             '<a data-test="cart" href="/cart" onclick="OPEN">Cart</a>',
    "/cart": '<h1>Cart</h1><div id="rows"></div>ROWS<div class="recs">RECS</div>'
             '<a data-test="checkout" href="/over" onclick="CHECKOUT">Checkout</a>',
    "/over": '<h1>Overview</h1><div id="rows"></div>ROWS<div class="recs">RECS</div>'
             '<a data-test="finish" href="/done">Finish</a>',
    "/done": '<h2 class="complete-header">Thank you</h2><div>Order ID:</div><div>ORDER</div>',
}
ROWS = ("<script>if(localStorage.item)document.getElementById('rows').innerHTML="
        "'<div class=item_name>'+localStorage.item+'</div>'</script>")


class _Shop(BaseHTTPRequestHandler):
    add, open_cart, checkout = ADD_LAMP, "", ""
    loads = itertools.count()

    def do_GET(self):
        n = next(self.loads)
        recs = "".join(f'<div class="item_name">{name}</div>' for name in ("Lamp", f"Offer {n}", f"Deal {n}"))
        page = PAGES.get(self.path, "").replace("ADD", self.add).replace("CHECKOUT", self.checkout) \
            .replace("OPEN", self.open_cart) \
            .replace("ROWS", ROWS).replace("RECS", recs).replace("ORDER", str(uuid.uuid4()))
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(f"<!doctype html><body>{page}</body>".encode())

    def log_message(self, *args):
        pass


def _step(name, mark, frm, to, kind=Risk.SAFE):
    meta = {"tag": "button" if mark == "add" else "a", "text": name, "textSource": "text", "dataTest": mark}
    return Transition(from_fp=frm, to_fp=to, action_label=f'Click "{name}"', action_norm_signature=mark, risk=kind,
                      replay_meta=json.dumps(meta))


BUY = [_step("Open shop", "shop", "a", "b"), _step("Add to cart", "add", "b", "c", Risk.MUTATING),
       _step("Cart", "cart", "c", "d"), _step("Checkout", "checkout", "d", "e", Risk.MUTATING),
       _step("Finish", "finish", "e", "f", Risk.MUTATING)]


def _replay(shop, regions=(".recs",), **broken):
    """One replay of BUY. The server is the module's: two replays differ only in what the shop itself does."""
    browser, base = shop
    for name in ("add", "open_cart", "checkout"):
        setattr(_Shop, name, broken.get(name, ADD_LAMP if name == "add" else ""))
    config = {"start_url": base + "/", "allowed_domains": ["127.0.0.1"], "data_regions": list(regions)}
    return paths.real_runner(RunResult(project="p", start_url=base + "/", config=config), browser)(BUY, {})


@pytest.fixture(scope="module")
def shop():
    sync_api = pytest.importorskip("playwright.sync_api")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Shop)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with sync_api.sync_playwright() as pw:
            try:
                browser = pw.chromium.launch()
            except Exception:
                pytest.skip("Playwright Chromium is not available")
            where = browser, f"http://127.0.0.1:{server.server_address[1]}"
            yield where, _replay(where)
            browser.close()
    finally:
        server.shutdown()


def _differs(one, other):
    return paths.differing_step(BUY, one["steps"], BUY, other["steps"])


def test_two_replays_agree_though_recommendations_and_the_order_id_change(shop):
    where, good = shop
    again = _replay(where)
    assert good["error"] == again["error"] == ""
    assert good["steps"][-1]["aside_after"] == [] and "Lamp" in good["steps"][3]["aside_before"]
    assert good["steps"][3]["aside_before"] != again["steps"][3]["aside_before"]
    assert good["steps"][-1]["after"] != again["steps"][-1]["after"]          # the order ids
    assert _differs(good, again) == ""
    assert all(s["items_before"] == s["listed_before"] == [] for s in good["steps"])   # no list is taken from a region
    assert paths.item_missing(BUY, good["steps"]) == ("Lamp", "")


def test_without_data_regions_the_recommendations_reject_the_same_path(shop):
    where, _good = shop
    one, other = _replay(where, regions=()), _replay(where, regions=())
    assert "differs" in _differs(one, other)


@pytest.mark.parametrize("broken,why", [
    ({"add": "void 0"}, '"Lamp" is not shown in the cart'),                                      # nothing happened
    ({"add": "localStorage.item='Vase'"}, '"Lamp" is not shown in the cart'),   # another product
    ({"checkout": "localStorage.clear()"}, '"Lamp" is not shown on the last page before the final step'),
    ({"open_cart": "localStorage.clear()"}, '"Lamp" is not shown in the cart'),   # empty cart, the item in recommendations
], ids=["add-did-nothing", "another-product", "cart-empty-at-checkout", "empty-cart-item-recommended"])
def test_a_path_that_did_not_carry_the_item_is_rejected(shop, broken, why):
    where, good = shop
    seen = _replay(where, **broken)
    assert seen["error"] == "", [(s.get("label"), s.get("after")) for s in seen["steps"]]
    assert paths.item_missing(BUY, seen["steps"]) == ("Lamp", why)
    assert "differs" in _differs(seen, good)


def test_an_item_only_in_the_recommendations_would_pass_if_they_were_read(shop):
    """The control of the case above: without the setting the recommended "Lamp" is taken for the bought one."""
    where, _good = shop
    seen = _replay(where, regions=(), add="void 0")
    assert paths.item_missing(BUY, seen["steps"]) == ("Lamp", "")


def test_a_selector_that_is_not_valid_is_passed_over(shop):
    where, _good = shop
    seen = _replay(where, regions=("div[", ".recs"))
    assert seen["error"] == "" and "Lamp" in seen["steps"][3]["aside_before"]


def _seen(before=(), after=(), aside=(), dialog="", url="x"):
    return {"before": [["text", t] for t in before], "after": [["text", t] for t in after],
            "aside_after": list(aside), "url_before": url, "url_after": url, "dialog": dialog}


def test_only_a_uuid_is_read_as_the_same_on_every_load():
    ids = "895eea01-ff32-11f1-a4fe-a66d21692456", "F79626C1-FF32-11F1-A4FE-A66D21692456"
    one, other = (_seen(after=[f"Order {i} placed"], dialog=f"Saved {i}") for i in ids)
    assert paths.change_of(one) == paths.change_of(other)
    assert paths.change_of(_seen(after=["Order 1041"])) != paths.change_of(_seen(after=["Order 1042"]))  # limitation
    assert paths.change_of(_seen(after=["a" + ids[0]])) != paths.change_of(_seen(after=["a" + ids[1]]))
    assert paths.change_of(_seen(after=[ids[0] + "a"])) != paths.change_of(_seen(after=[ids[1] + "a"]))


@pytest.mark.parametrize("last", [True, False])
def test_a_draft_says_nothing_false_about_an_item_a_data_region_still_shows(last):
    there = _seen(before=["Lamp"], aside=["Lamp"])
    words = observed.step_words(there, "Lamp", last=last)
    assert "Lamp" not in words
    nowhere = observed.step_words(_seen(before=["Lamp"]), "Lamp", last=last)
    assert '"Lamp" is gone' in nowhere
    if last:
        assert '"Lamp" is not shown' in observed.step_words(_seen(), "Lamp", last=True)
