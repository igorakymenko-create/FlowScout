"""Elements the crawler found must be found again on replay (Dec 2026).
Both cases below were found on the OpenTelemetry demo shop and failed
deterministically, on every load: an icon-only control whose "text" is the
alt of the image inside it, and a <select> with neither data-test nor id.
Needs a Playwright Chromium; skipped when it can't be launched."""
import json

import pytest

from flowscout.actions import build_locator, discover_candidates, locate, perform_action

PAGE = """<!doctype html><title>Shop</title><body>
<header>
  <a data-cy="cart-icon" id="gen-8f3a9c1e2b" onclick="document.title='cart'"><img alt="Cart icon" width="24" height="24"></a>
  <button aria-label="Open menu" onclick="document.title='menu'"><svg width="10" height="10"></svg></button>
  <button title="Wishlist" onclick="document.title='wish'"><svg width="10" height="10"></svg></button>
  <select name="currency_code"><option value="USD">USD</option><option value="EUR">EUR</option><option value="JPY">JPY</option></select>
</header>
<main><p>content</p>%s</main>
<footer><select name="currency_code"><option value="USD">USD</option><option value="EUR">EUR</option><option value="JPY">JPY</option></select></footer>
<script>
for (const s of document.querySelectorAll('select')) s.onchange = () => { document.title = 'chose ' + s.value + ' in ' + (s.parentElement.tagName); };
</script></body>"""


@pytest.fixture(scope="module")
def page():
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright
    pw = sync_playwright().start()
    try:
        browser = pw.chromium.launch()
    except Exception:
        pw.stop()                       # a started driver leaves an event loop running for every later test
        pytest.skip("Playwright Chromium is not available")
    yield browser
    browser.close()
    pw.stop()


def _open(browser, extra=""):
    pg = browser.new_context().new_page()
    pg.set_content(PAGE % extra)
    return pg


def _discover(pg):
    return [json.loads(c.selector) for c in discover_candidates(pg, "localhost", ["localhost"])[0]]


def _find(metas, **match):
    return next(m for m in metas if all(m.get(k) == v for k, v in match.items()))


def test_an_icon_only_control_is_found_again_by_the_alt_of_its_image(page):
    pg = _open(page)
    meta = _find(_discover(pg), text="Cart icon")
    assert meta["textSource"] == "alt"
    assert pg.get_by_text("Cart icon", exact=True).count() == 0        # why the old lookup could never work
    pg2 = _open(page)                                                  # a fresh load, as a replay is
    perform_action(pg2, meta, {})
    assert pg2.title() == "cart"


def test_aria_label_and_title_controls_are_found_again(page):
    metas = _discover(_open(page))
    for text, source, expect in (("Open menu", "aria-label", "menu"), ("Wishlist", "title", "wish")):
        meta = _find(metas, text=text)
        assert meta["textSource"] == source
        pg = _open(page)
        assert build_locator(pg, meta).count() == 1
        perform_action(pg, meta, {})
        assert pg.title() == expect


def test_text_a_page_shows_is_still_found_by_text(page):
    pg = _open(page, extra='<button onclick="document.title=\'hi\'">Say hi</button>')
    meta = _find(_discover(pg), text="Say hi")
    assert meta["textSource"] == "text"
    pg2 = _open(page, extra='<button onclick="document.title=\'hi\'">Say hi</button>')
    perform_action(pg2, meta, {})
    assert pg2.title() == "hi"


def test_a_select_without_data_test_or_id_is_found_again_and_the_right_one_is_used(page):
    options = [m for m in _discover(_open(page)) if m.get("tag") == "select"]
    # the footer's identical options are the same actions (same signatures): only the header's are found
    assert {(m["selectNameIndex"], m["selectNameCount"]) for m in options} == {(0, 2)}
    header_eur = _find(options, selectValue="EUR")
    pg = _open(page)
    perform_action(pg, header_eur, {})
    assert pg.title() == "chose EUR in HEADER"

    # with the header's select not shown, the footer's is the one found -- second of two on the page
    hidden = PAGE.replace('<select name="currency_code">', '<select name="currency_code" style="display:none">', 1)
    pg = page.new_context().new_page()
    pg.set_content(hidden % "")
    footer = [m for m in _discover(pg) if m.get("tag") == "select"]
    assert {(m["selectNameIndex"], m["selectNameCount"]) for m in footer} == {(1, 2)}
    pg2 = page.new_context().new_page()
    pg2.set_content(hidden % "")
    perform_action(pg2, _find(footer, selectValue="JPY"), {})
    assert pg2.title() == "chose JPY in FOOTER"


def test_a_select_name_that_became_ambiguous_is_refused_not_guessed(page):
    options = [m for m in _discover(_open(page)) if m.get("tag") == "select"]
    header_eur = _find(options, selectValue="EUR", selectNameIndex=0)
    changed = page.new_context().new_page()
    changed.set_content(PAGE.replace("<footer>", "<footer hidden-select-removed=1>").replace(
        '<footer hidden-select-removed=1><select name="currency_code"><option value="USD">USD</option><option value="EUR">EUR</option><option value="JPY">JPY</option></select></footer>',
        "<footer></footer>") % "")
    with pytest.raises(RuntimeError, match="1 found on replay, 2 at discovery"):
        build_locator(changed, header_eur)


LONG = "Open the shopping cart and review all of the items you have added so far today"


def test_a_label_longer_than_the_stored_text_is_still_found_again(page):
    extra = f'<button aria-label="{LONG}" onclick="document.title=\'long\'"><svg width="10" height="10"></svg></button>'
    meta = _find(_discover(_open(page, extra)), textSource="aria-label", textSourceValue=LONG)
    assert len(meta["text"]) <= 60 < len(LONG)
    pg = _open(page, extra)
    perform_action(pg, meta, {})
    assert pg.title() == "long"


def test_an_aria_label_shared_with_a_wrapper_still_reaches_the_recorded_element(page):
    extra = ('<nav aria-label="Menu"><span>nav</span></nav>'
             '<button aria-label="Menu" onclick="document.title=\'button\'"><svg width="10" height="10"></svg></button>')
    meta = _find(_discover(_open(page, extra)), tag="button", textSource="aria-label", text="Menu")
    pg = _open(page, extra)
    perform_action(pg, meta, {})
    assert pg.title() == "button"


def test_generated_tests_use_the_same_lookups(page):
    from flowscout.playwright_codegen import _locator_expr
    metas = _discover(_open(page, '<a onclick="document.title=1"><img alt="Basket icon" width="24" height="24"></a>'))
    basket = _find(metas, text="Basket icon")
    assert _locator_expr(basket) == ('page.get_by_alt_text("Basket icon", exact=True).first', False)
    expr, fragile = _locator_expr(_find(metas, tag="select", selectValue="EUR"))
    assert expr == 'page.locator("select[name=\\"currency_code\\"]").nth(0)' and fragile      # two on the page
    expr, fragile = _locator_expr(_find(metas, text="Open menu"))
    assert expr == 'page.locator("button[aria-label=\\"Open menu\\"]").first' and not fragile


# ------------------------------------------------------------- long labels (found on an FAQ accordion, Dec 2026)
LONG_QUESTIONS = {
    61: "How does the timer handle single-leg or single-arm exercises?",
    70: "What does the Premium subscription (FLEX, POWER, TOTAL plans) include?",
    103: 'What are the "Support AM.FIT" and "Thank the author" buttons on the completion screen and pricing page?',
}


def _accordion(items):
    return "".join(f'<button type="button" class="w-full" onclick="document.title=this.innerText.slice(0,12)">{t}</button>'
                   for t in items)


def test_a_label_longer_than_sixty_characters_is_found_again_on_replay(page):
    assert [len(t) for t in LONG_QUESTIONS.values()] == [61, 70, 103]
    extra = _accordion(LONG_QUESTIONS.values())
    for n, text in LONG_QUESTIONS.items():
        meta = _find(_discover(_open(page, extra)), tag="button", textSourceValue=text)
        assert len(meta["text"]) == 60 and text.startswith(meta["text"])      # the label is still cut for reports
        pg = _open(page, extra)                                               # a fresh load, as a replay is
        assert pg.get_by_text(meta["text"], exact=True).count() == 0          # why the old lookup could never work
        assert build_locator(pg, meta).count() == 1
        perform_action(pg, meta, {})
        assert pg.title() == text[:12]


def test_a_short_label_keeps_the_label_alone_and_the_value_is_empty(page):
    metas = _discover(_open(page, _accordion(["Short question?"])))
    meta = _find(metas, text="Short question?")
    assert meta["textSourceValue"] == ""
    pg = _open(page, _accordion(["Short question?"]))
    assert build_locator(pg, meta).count() == 1


def test_a_label_of_exactly_sixty_characters_is_not_treated_as_cut(page):
    sixty = "x" * 59 + "?"
    assert len(sixty) == 60
    meta = _find(_discover(_open(page, _accordion([sixty]))), text=sixty)
    assert meta["textSourceValue"] == ""


def test_a_div_that_acts_as_a_button_with_a_long_label_is_found_again(page):
    text = "Show me everything about how the premium subscription plans differ from the free one"
    extra = f'<div onclick="document.title=\'opened\'" style="cursor:pointer">{text}</div>'
    meta = _find(_discover(_open(page, extra)), textSourceValue=text)
    pg = _open(page, extra)
    perform_action(pg, meta, {})
    assert pg.title() == "opened"


def test_a_step_recorded_before_the_full_text_was_kept_is_replayed_as_before(page):
    meta = {"tag": "button", "dataTest": "", "id": "", "href": "", "text": "Open menu item", "textSource": "text",
            "textSourceValue": ""}
    pg = _open(page, _accordion(["Open menu item"]))
    assert build_locator(pg, meta).count() == 1


def test_generated_test_code_looks_for_the_full_text_too():
    from flowscout.playwright_codegen import _locator_expr
    long = LONG_QUESTIONS[70]
    expr, fragile = _locator_expr({"tag": "button", "text": long[:60], "textSource": "text", "textSourceValue": long})
    assert json.dumps(long) in expr and fragile
    old, _ = _locator_expr({"tag": "button", "text": "Short", "textSource": "text", "textSourceValue": ""})
    assert '"Short"' in old


SAME_ADDRESS = """
<nav><a href="/go">Start now</a><a href="/about">About the Trainer</a><a href="/"><img alt="Logo" src="x.png"></a></nav>
<main>
  <a href="/go" hidden>Open Generator</a>
  <a href="/go" id="x1:2"><span style="display:block">Open Generator</span><span style="display:block">&rarr;</span></a>
  <a href="/about">Read the full story</a>
  <a href="/">Continue Shopping</a>
  <a href="/about"><img alt="Team" src="x.png"></a>
</main>
"""


def test_of_several_links_with_one_address_the_one_showing_the_recorded_text_is_pressed(page):
    pg = page.new_context().new_page()
    pg.set_content(SAME_ADDRESS)

    def pressed(href, text, **more):
        loc, _ = locate(pg, {"tag": "a", "href": href, "text": text, **more})
        return " ".join(loc.evaluate("e => e.innerText || e.querySelector('img').alt").split())

    assert pressed("/go", "Open Generator") == "Open Generator \u2192"      # the visible one, not the hidden one
    assert pressed("/go", "Start now") == "Start now"
    assert pressed("/about", "Read the full story") == "Read the full story"
    assert pressed("/", "Continue Shopping") == "Continue Shopping"
    assert pressed("/", "Logo") == "Logo"
    assert pressed("/about", "Team") == "Team"             # named by its picture, and not the first
    assert pressed("/about", "words no link shows") == "About the Trainer"   # as before: the first


@pytest.mark.parametrize("meta, shows", [
    ({"href": "/go", "text": "Open Generator", "textSource": "text"}, "Open Generator \u2192"),
    ({"href": "/about", "text": "Read the full story"}, "Read the full story"),
    ({"href": "/", "text": "Continue Shopping"}, "Continue Shopping"),
    ({"href": "/", "text": "Logo", "textSource": "alt"}, "Logo"),
    ({"href": "/about", "text": "Team", "textSource": "alt"}, "Team"),
    ({"href": "/go", "text": "Begin here", "textSource": "aria-label"}, "Labelled"),
    ({"href": "/about", "text": ""}, "About the Trainer"),
])
def test_the_generated_test_takes_the_link_that_showed_the_text(page, meta, shows):
    pg = page.new_context().new_page()
    pg.set_content(SAME_ADDRESS + '<a href="/go" aria-label="Begin here">Labelled</a>')
    from flowscout.playwright_codegen import _locator_expr

    expr, _ = _locator_expr({"tag": "a", **meta})
    found = eval(expr, {"page": pg})                                  # the line as the generated file has it
    assert " ".join(found.evaluate("e => e.innerText || e.querySelector('img').alt").split()) == shows



def test_a_link_with_no_recorded_text_is_looked_for_as_before():
    from flowscout.playwright_codegen import _locator_expr
    assert _locator_expr({"tag": "a", "href": "/go", "text": ""})[0] == 'page.locator("a[href=\\"/go\\"]").first'
