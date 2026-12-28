"""Which container is an element's "form": decides `inForm` at discovery and which fields get filled before a
click. Real Chromium, small fixture pages. The bug these pin: a control with no real <form> around it took the
closest ancestor holding a <select> as its form and silently changed the select before every click (saucedemo's
sort order in 175 of 439 recorded steps; the OpenTelemetry demo's currency on every header/body click)."""
import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import sync_playwright  # noqa: E402

from flowscout import actions  # noqa: E402

# The filler leaves a select as the page had it unless `credentials` names it, so the probe names it (PICK): a
# container wrongly taken for a form shows as the select moving from "a" to "b".
PICK = {"pick": "b"}
SEL = '<select id="s" data-test="pick"><option value="a">A</option><option value="b">B</option><option value="c">C</option></select>'


@pytest.fixture(scope="module")
def page():
    try:
        pw = sync_playwright().start()
        browser = pw.chromium.launch()
    except Exception:
        pytest.skip("Playwright Chromium is not available")
    pg = browser.new_page()
    yield pg
    browser.close()
    pw.stop()


def meta_of(page, html, text):
    page.set_content(html)
    payload = page.evaluate(actions._DISCOVER_JS)
    found = [e for k in ("candidates", "selects", "roleControls") for e in payload.get(k, []) if e.get("text") == text]
    assert len(found) == 1, (text, found)
    return found[0]


def container_id(page, meta):
    handle = actions._closest_form_like_handle(page, meta)
    return (handle.get_attribute("id") or handle.evaluate("e => e.tagName.toLowerCase()")) if handle else None


def probe(page, html, text, values=PICK):
    """(inForm at discovery, container at action time, select value after the form fill)."""
    meta = meta_of(page, html, text)
    cid = container_id(page, meta)
    summary = actions.fill_enclosing_form(page, meta, values)
    sel = page.query_selector("#s")
    return meta["inForm"], cid, (sel.evaluate("e => e.value") if sel else None), summary


def test_a_link_next_to_a_select_in_the_header_changes_nothing(page):
    html = f'<header><div id="bar"><a id="cart" href>Cart icon</a>{SEL}</div></header><main><button>Go Shopping</button></main>'
    assert probe(page, html, "Cart icon")[:3] == (False, None, "a")


def test_a_page_wide_container_holding_the_header_is_not_a_form(page):
    html = f'<div id="root"><header>{SEL}</header><div id="content"><button>Add to cart</button></div></div>'
    assert probe(page, html, "Add to cart")[:3] == (False, None, "a")


def test_a_menu_button_inside_the_header_that_holds_the_select_changes_nothing(page):
    html = f'<header id="h"><button>Open Menu</button>{SEL}</header>'
    assert probe(page, html, "Open Menu")[:3] == (False, None, "a")


def test_a_real_form_is_untouched(page):
    html = f'<form id="f"><input id="u" name="user">{SEL}<button>Login</button></form>'
    in_form, cid, value, summary = probe(page, html, "Login")
    assert (in_form, cid) == (True, "f") and value == "b" and "s" in summary


def test_a_formless_login_card_still_counts_and_is_filled(page):
    html = ('<div id="root"><header>logo</header><div id="card"><input id="u" name="user"><input id="p" type="password" name="pw">'
            '<button type="button">Sign in</button></div></div>')
    in_form, cid, _, summary = probe(page, html, "Sign in", {**PICK, "user": "kim", "pw": "open-sesame-1"})
    assert (in_form, cid) == (True, "card") and set(summary) == {"user", "pw"}


def test_a_search_box_in_the_header_without_a_form_element_still_counts(page):
    html = '<header><div id="search"><input id="q" name="q"><button type="button">Search</button></div><a href="#">Docs</a></header>'
    assert probe(page, html, "Search")[:2] == (True, "search")
    assert probe(page, html, "Docs")[:2] == (False, None)


def test_a_quantity_select_beside_its_button_is_still_a_form(page):
    html = f'<main><div id="buy">{SEL}<button>Add To Cart</button></div></main>'
    in_form, cid, value, _ = probe(page, html, "Add To Cart")
    assert (in_form, cid, value) == (True, "buy", "b")


def test_a_link_is_not_a_submit_control_of_a_formless_container(page):
    html = f'<div id="card"><input id="u" name="user">{SEL}<a href="#">Submit it</a></div>'
    assert probe(page, html, "Submit it")[:3] == (False, None, "a")


@pytest.mark.parametrize("control", ['<input type="submit" value="Send it">', '<input type="button" value="Send it">',
                                      '<div role="button" tabindex="0">Send it</div>'])
def test_every_button_like_control_can_submit_a_formless_container(page, control):
    html = f'<div id="card"><input id="u" name="user">{control}</div>'
    assert probe(page, html, "Send it")[:2] == (True, "card")


def test_a_whole_page_wrapped_in_one_form_is_not_one_form(page):
    """ASP.NET WebForms: one <form runat=server> around the page. Page controls must not fill the page's selects."""
    html = (f'<form id="aspnet"><header><a href="#">Home</a></header><div id="side">{SEL}<button type="button">Apply</button></div>'
            '<main><button type="button">Other</button></main></form>')
    assert probe(page, html, "Other")[:3] == (False, None, "a")
    assert probe(page, html, "Home")[:3] == (False, None, "a")
    in_form, cid, value, _ = probe(page, html, "Apply")
    assert (in_form, cid, value) == (True, "side", "b"), "the local group inside the wrapper is still a form"


def test_a_wrapper_form_with_a_nav_role_is_a_wrapper_too(page):
    html = f'<form id="w"><div role="navigation"><a href="#">Go</a></div>{SEL}<button type="button">Press</button></form>'
    assert probe(page, html, "Press")[:3] == (False, None, "a")
    assert probe(page, html, "Go")[:3] == (False, None, "a")


def test_discovery_and_action_time_agree_on_every_control(page):
    html = (f'<form id="aspnet"><header><a href="#">Home</a><button>Menu</button></header><div id="side">{SEL}'
            '<button type="button">Apply</button><a href="#">Reset</a></div><main><button>Other</button>'
            '<div id="card"><input name="u"><button type="button">Sign in</button></div></main></form>')
    page.set_content(html)
    payload = page.evaluate(actions._DISCOVER_JS)
    seen = 0
    for key in ("candidates", "selects", "roleControls"):
        for meta in payload.get(key, []):
            if meta.get("tag") in ("select", "input"):
                continue
            seen += 1
            assert bool(meta["inForm"]) == (container_id(page, meta) is not None), meta.get("text")
    assert seen >= 5


def test_there_is_one_source_for_both_copies():
    assert "__CLOSEST_FORM_LIKE__" not in actions._DISCOVER_JS
    assert actions._CLOSEST_FORM_LIKE_FN_JS in actions._DISCOVER_JS
    assert actions._CLOSEST_FORM_LIKE_FN_JS in actions._CLOSEST_FORM_LIKE_JS


@pytest.mark.parametrize("chrome", ["<header>h</header>", "<nav>n</nav>", "<footer>f</footer>", '<div role="banner">b</div>',
                                    '<div role="navigation">n</div>', '<div role="contentinfo">c</div>'])
def test_every_kind_of_page_chrome_ends_the_climb(page, chrome):
    html = f'<div id="root">{chrome}{SEL}<div id="content"><button>Act</button></div></div>'
    assert probe(page, html, "Act")[:3] == (False, None, "a")
    inside = f'<div id="root"><div id="c">{SEL}<button>Act</button>{chrome}</div></div>'
    assert probe(page, inside, "Act")[:3] == (False, None, "a")


def test_a_button_beside_a_currency_switch_in_the_menu_is_not_a_form(page):
    """The OpenTelemetry demo's cart dropdown: a button in the nav, in the same group as the currency select."""
    html = f'<header><nav><div id="grp">{SEL}<button type="button">Go to cart</button></div></nav></header>'
    assert probe(page, html, "Go to cart")[:3] == (False, None, "a")


def test_a_search_with_a_select_filter_in_the_header_is_still_a_form(page):
    html = f'<header><div id="grp"><input name="q">{SEL}<button type="button">Search</button></div></header>'
    in_form, cid, value, _ = probe(page, html, "Search")
    assert (in_form, cid) == (True, "grp")


@pytest.mark.parametrize("field", ['<input type="checkbox" name="c">', '<input type="hidden" name="h">', '<input type="radio" name="r">'])
def test_only_a_text_like_field_makes_a_header_group_a_form(page, field):
    html = f'<header><div id="grp">{SEL}{field}<button type="button">Go</button></div></header>'
    assert probe(page, html, "Go")[:2] == (False, None)


def test_outside_the_page_chrome_a_select_alone_is_still_a_form(page):
    html = f'<main><div id="grp">{SEL}<button type="button">Go</button></div></main>'
    assert probe(page, html, "Go")[:3] == (True, "grp", "b")
