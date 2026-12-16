"""Two kinds of failed action found in saved runs (Dec 2026).

A skip link parked off-screen until it gets focus: visible and stable, but no scrolling brings it into the
viewport, so every click timed out. And a <select> with no data-test, id or name: it was found through the text
of an option, so two selects offering the same options always resolved to the first.
Needs a Playwright Chromium; the browser tests are skipped when it can't be launched."""
import json

import pytest

from flowscout.actions import discover_candidates, locate, perform_action
from flowscout.models import Risk, Transition
from flowscout.playwright_codegen import _locator_expr, _step_code

OFF_SCREEN = """<!doctype html><title>start</title><style>
a { display: inline-block }
#left { position: absolute; left: -9999px } #left:focus { left: 0 }
#above { position: absolute; top: -60px } #above:focus { top: 0 }
#fixed { position: fixed; top: 0; transform: translateY(-200%) } #fixed:focus { transform: none }
#under { position: fixed; top: 0; transform: translateY(200vh) } #under:focus { transform: none }
#never { position: absolute; left: -9999px }
#pinned { position: fixed; bottom: 0; right: 0 }
.tall { height: 3000px }
</style><body>
<a id="left" href="#main" onclick="document.title='left'">Jump left</a>
<a id="above" href="#main" onclick="document.title='above'">Jump above</a>
<a id="fixed" href="#main" onclick="document.title='fixed'">Jump fixed</a>
<a id="under" href="#main" onclick="document.title='under'">Jump under</a>
<a id="never" href="#main" onclick="document.title='never'">Never shown</a>
<button id="pinned" onfocus="window.focusedBy='script'" onclick="document.title='pinned'">Pinned</button>
<main id="main">content</main>
<div class="tall"></div>
<button id="below" onclick="document.title='below'">Far below</button>
</body>"""


@pytest.fixture(scope="module")
def browser():
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright
    pw = sync_playwright().start()
    try:
        chromium = pw.chromium.launch()
    except Exception:
        pw.stop()
        pytest.skip("Playwright Chromium is not available")
    yield chromium
    chromium.close()
    pw.stop()


def _open(browser, html):
    page = browser.new_context().new_page()
    page.set_content(html)
    return page


def _meta(element_id, tag="a"):
    return {"tag": tag, "id": element_id, "dataTest": "", "text": element_id}


@pytest.mark.parametrize("element_id", ["left", "above", "fixed", "under"])
def test_an_element_out_of_reach_of_scrolling_is_focused_then_clicked(browser, element_id):
    page = _open(browser, OFF_SCREEN)
    outcome = perform_action(page, _meta(element_id), {}, timeout_ms=3000)
    assert page.title() == element_id and outcome.focused_first


def test_it_is_decided_by_position_not_by_the_words(browser):
    html = OFF_SCREEN.replace(">Jump left<", ">Buy now<")
    page = _open(browser, html)
    assert perform_action(page, _meta("left"), {}, timeout_ms=3000).focused_first


@pytest.mark.parametrize("element_id", ["pinned", "below"])
def test_an_element_within_reach_is_not_focused_by_us(browser, element_id):
    page = _open(browser, OFF_SCREEN)
    page.evaluate("window.scrollTo(0, 1500)")
    outcome = perform_action(page, _meta(element_id, "button"), {}, timeout_ms=3000)
    assert page.title() == element_id and not outcome.focused_first


def test_a_link_still_within_reach_after_a_scroll_down_the_page(browser):
    """Above the viewport only because the page is scrolled: scrolling reaches it, so no focus."""
    page = _open(browser, OFF_SCREEN.replace('<main id="main">', '<main id="main"><a id="top" href="#main">Top</a>'))
    page.evaluate("window.scrollTo(0, 2000)")
    assert not perform_action(page, _meta("top"), {}, timeout_ms=3000).focused_first


def test_an_element_that_stays_out_of_reach_still_fails(browser):
    page = _open(browser, OFF_SCREEN)
    with pytest.raises(Exception, match="outside of the viewport"):
        perform_action(page, _meta("never"), {}, timeout_ms=2500)
    assert page.title() == "start"


# ------------------------------------------------------------------- selects with nothing to find them by
# the same words in both lists, different values behind them
SELECTS = ('<!doctype html><title>start</title><body>'
           '<select onchange="document.title=\'first \'+this.value"><option value="a1">1</option>'
           '<option value="a2">2</option></select>'
           '<select onchange="document.title=\'second \'+this.value"><option value="1">1</option>'
           '<option value="2">2</option></select>'
           '%s</body>')
OPTIONS = '<option value="1">1</option>'


def _selects(browser):
    page = _open(browser, SELECTS % "")
    return [json.loads(c.selector) for c in discover_candidates(page, "localhost", ["localhost"])[0]]


def _choice(metas, ordinal, value):
    return next(m for m in metas if m["selectOrdinal"] == ordinal and m["selectValue"] == value)


def test_the_select_that_was_recorded_is_the_one_used(browser):
    meta = _choice(_selects(browser), 1, "2")
    page = _open(browser, SELECTS % "")
    outcome = perform_action(page, meta, {}, timeout_ms=3000)
    assert page.title() == "second 2" and outcome.located is None


def test_a_select_with_a_generated_id_is_found_by_position_too(browser):
    html = SELECTS.replace('<select onchange="document.title=\'second', '<select id="gen-8f3a9c1e2b" onchange="document.title=\'second') % ""
    page = _open(browser, html)
    metas = [json.loads(c.selector) for c in discover_candidates(page, "localhost", ["localhost"])[0]]
    perform_action(page, _choice(metas, 1, "2"), {}, timeout_ms=3000)
    assert page.title() == "second 2"


def test_a_changed_number_of_selects_is_refused(browser):
    meta = _choice(_selects(browser), 1, "2")
    page = _open(browser, SELECTS % ("<select>" + OPTIONS + "</select>"))
    with pytest.raises(RuntimeError, match="not found: select #2 .* 3 selects on replay, 2 at discovery"):
        locate(page, meta)


def test_a_select_that_no_longer_offers_the_value_is_refused(browser):
    meta = _choice(_selects(browser), 1, "2")
    page = _open(browser, SELECTS % "")
    page.evaluate("document.querySelectorAll('select')[1].options[1].remove()")
    with pytest.raises(RuntimeError, match="not found: select #2 of the page does not offer '2'"):
        locate(page, meta)


def test_a_run_saved_without_the_count_is_still_replayed(browser):
    meta = _choice(_selects(browser), 1, "2")
    del meta["selectCount"]
    page = _open(browser, SELECTS % "")
    perform_action(page, meta, {}, timeout_ms=3000)
    assert page.title() == "second 2"
    meta["selectOrdinal"] = 5
    with pytest.raises(RuntimeError, match="not found: select #6"):
        locate(page, meta)


# ---------------------------------------------------------------------- what the operator and codegen see
def test_the_generated_test_finds_the_select_by_position_and_focuses_first():
    meta = {"tag": "select", "selectOrdinal": 1, "selectValue": "2", "text": "2", "type": "select-option"}
    assert _locator_expr(meta) == ('page.locator("select").nth(1)', True)
    step = Transition(from_fp="a", to_fp="b", action_label="Select 2", action_norm_signature="s", risk=Risk.SAFE,
                      replay_meta=json.dumps(meta))
    lines = "\n".join(_step_code(step, 1)[0])
    assert 'page.locator("select").nth(1).select_option(value="2")' in lines and "positional locator" in lines
    link = Transition(from_fp="a", to_fp="b", action_label="Open", action_norm_signature="o", risk=Risk.SAFE,
                      replay_meta=json.dumps(_meta("left")), focused_first=True)
    code = _step_code(link, 1)[0]
    at = next(i for i, line in enumerate(code) if line.endswith(".click()"))
    assert ".focus()" in code[at - 1]
    link.focused_first = False
    assert ".focus()" not in "\n".join(_step_code(link, 1)[0])
