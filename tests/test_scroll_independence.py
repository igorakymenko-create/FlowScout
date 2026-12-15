"""A state is what is on the page, not what can be clicked from where the page
happens to be scrolled. Covered controls count in the fingerprint; being
covered only decides whether a control is clicked, and that is judged with the
control scrolled to the middle when it is covered where it stands."""
import pytest
from playwright.sync_api import sync_playwright

from flowscout.actions import _wait_until_unoccluded, discover_candidates
from flowscout.fingerprint import state_fingerprint
from flowscout.link_clusters import fingerprint_signatures


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


@pytest.fixture
def page(browser):
    pg = browser.new_page(viewport={"width": 800, "height": 600})
    yield pg
    pg.close()


SPACER = '<div style="height:900px"></div>'
HEADER = '<header style="position:sticky;top:0;height:65px;background:#ccc">Header</header>'


def read(page):
    """(labels that would be clicked, fingerprint)."""
    found = discover_candidates(page, "t.test", ["t.test"], [], [])
    candidates, occluded = found[0], found[1]
    fp = state_fingerprint("/p", fingerprint_signatures(candidates, {}, occluded))
    return sorted(c.label for c in candidates), fp


def offset(page, selector):
    """Scroll so that `selector` has only its bottom 17 px below a 65 px header."""
    page.evaluate("""(s) => { const e = document.querySelector(s);
        window.scrollTo(0, e.getBoundingClientRect().top + window.scrollY - (65 - e.offsetHeight + 17)); }""", selector)


def test_a_button_under_a_sticky_header_is_the_same_state_at_any_scroll(page):
    page.set_content(HEADER + SPACER + '<button id="q" style="height:65px">Question</button>' + SPACER)
    at_top = read(page)
    offset(page, "#q")
    assert page.evaluate("() => document.elementFromPoint(20, 70).tagName") != "HEADER"
    before = page.evaluate("() => window.scrollY")
    under_header = read(page)
    assert at_top == under_header
    assert under_header[0] == ["Question"]
    assert page.evaluate("() => window.scrollY") == before          # the page is left where it was


PANEL = ('<div style="position:relative"><button id="c">Covered</button>'
         '<div style="position:absolute;left:0;top:0;width:300px;height:60px;background:#eee">panel</div></div>')


def test_a_permanently_covered_control_is_never_clicked_and_always_counted(page):
    page.set_content('<button id="a">Open</button>' + SPACER + PANEL + SPACER)
    out_of_view = read(page)
    page.evaluate("() => document.querySelector('#c').scrollIntoView({block: 'center'})")
    in_view = read(page)
    assert out_of_view == in_view
    assert in_view[0] == ["Open"]                                   # not clicked
    page.set_content('<button id="a">Open</button>' + SPACER + SPACER)
    assert read(page)[1] != in_view[1]                              # but part of the state


def test_a_control_out_of_view_in_its_own_scrolling_box_is_clicked(page):
    page.set_content('<div id="box" style="height:100px;overflow:auto"><div style="height:300px"></div>'
                     '<button id="deep">Deep</button></div><div style="height:600px">text under the box</div>'
                     '<button>Outside</button>')
    labels, _fp = read(page)
    assert labels == ["Deep", "Outside"]
    assert page.evaluate("() => document.querySelector('#box').scrollTop") == 0


def test_behind_a_full_page_overlay_is_neither_clicked_nor_counted(page):
    def modal(under):
        page.set_content(f'<button>{under}</button>' + SPACER + f'<button>{under} below the fold</button>'
                         '<div style="position:fixed;inset:0;background:#0008"><button>Close</button></div>')
        return read(page)
    first, second = modal("One"), modal("Two")
    assert first[0] == ["Close"]
    assert first == second


def test_a_covered_control_nothing_can_relocate_is_not_counted(page):
    cover = '<div style="position:absolute;left:0;top:0;width:300px;height:60px;background:#eee">x</div>'
    page.set_content('<div style="position:relative"><button style="width:30px;height:30px"></button>' + cover + '</div>')
    covered = read(page)[1]
    page.set_content('<div style="position:relative">' + cover + '</div>')
    assert read(page)[1] == covered


def test_the_check_before_a_click_looks_in_the_middle_too(page):
    page.set_content(HEADER + SPACER + '<button id="q" style="height:65px">Question</button>' + SPACER)
    offset(page, "#q")
    assert _wait_until_unoccluded(page, page.locator("#q"), max_wait_ms=300) == ""
    page.set_content(PANEL)
    assert _wait_until_unoccluded(page, page.locator("#c"), max_wait_ms=300) != ""


def test_a_control_in_a_frame_leaves_the_page_around_it_where_it_was(page):
    inner = ("<div style='height:900px'></div><div style='position:relative'><button>In frame</button>"
             "<div style='position:absolute;left:0;top:0;width:200px;height:60px;background:#eee'></div></div>")
    page.set_content(SPACER + f'<iframe style="height:200px" srcdoc="{inner}"></iframe>' + SPACER)
    page.frames[1].wait_for_selector("button")
    read(page)
    assert page.evaluate("() => window.scrollY") == 0
