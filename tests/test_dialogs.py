"""Which controls are reachable when a dialog is open: the usual component-library layout puts the backdrop BESIDE the
dialog, so the dialog's own buttons are outside the backdrop and above it."""
import pytest

from flowscout.actions import discover_candidates

from tests.modern_site import serve

playwright = pytest.importorskip("playwright.sync_api")

DIALOG = ["Close", "Forgot your password?", "Google", "Login", "Register", "Reset", "Show password"]
BEHIND = ["Audit", "Sign In", "Academy"]


@pytest.fixture(scope="module")
def browser():
    with playwright.sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


def read(browser, site, *clicks):
    page = browser.new_page(viewport={"width": 1280, "height": 720})
    page.goto(site["start"])
    for name in clicks:
        page.get_by_role("button", name=name, exact=True).click()
    found = discover_candidates(page, site["host"], [site["host"]])
    candidates, occluded = found[0], found[1]
    page.close()
    return [c.label for c in candidates], occluded


@pytest.mark.parametrize("dialog_role", [True, False])
def test_the_buttons_of_a_dialog_beside_its_backdrop_are_reachable_and_the_page_is_not(browser, dialog_role):
    with serve(dialog_role=dialog_role) as site:
        labels, occluded = read(browser, site, "Sign In")
    assert sorted(set(labels)) == DIALOG
    assert not [x for x in BEHIND if x in labels]
    assert any("Audit" in o["label"] for o in occluded)
    assert not [o for o in occluded if "SVGAnimatedString" in o["reason"]]


@pytest.mark.parametrize("dialog_role", [True, False])
def test_with_one_dialog_over_another_only_the_upper_one_is_reachable(browser, dialog_role):
    with serve(dialog_role=dialog_role) as site:
        labels, _ = read(browser, site, "Sign In", "Forgot your password?")
    assert labels == ["Back to sign in"]


def test_a_part_of_the_dialog_scrolled_out_of_sight_is_still_in_it(browser):
    with serve(dialog_role=False) as site:
        page = browser.new_page(viewport={"width": 1280, "height": 720})
        page.goto(site["start"])
        page.get_by_role("button", name="Sign In").click()
        page.evaluate("""() => { const d = document.querySelector('.dialog'); d.style.height = '90px';
                                 d.style.overflow = 'auto'; }""")
        labels = [c.label for c in discover_candidates(page, site["host"], [site["host"]])[0]]
        page.close()
    assert "Close" in labels and "Google" in labels and "Audit" not in labels


def on_the_open_dialog(browser, script):
    with serve(dialog_role=False) as site:
        page = browser.new_page(viewport={"width": 1280, "height": 720})
        page.goto(site["start"])
        page.get_by_role("button", name="Sign In").click()
        page.evaluate(script)
        found = discover_candidates(page, site["host"], [site["host"]])
        page.close()
    return [c.label for c in found[0]], [o["label"] for o in found[1]]


def test_what_is_off_the_screen_and_not_in_the_dialog_stays_behind_it(browser):
    labels, hidden = on_the_open_dialog(browser, """() => { const m = document.querySelector('main');
        m.style.height = '3000px';
        const b = document.createElement('button'); b.textContent = 'Far below'; m.append(b); }""")
    assert "Far below" not in labels and any("Far below" in x for x in hidden)


def test_a_styled_checkbox_drawn_by_its_label_is_in_the_dialog(browser):
    labels, _ = on_the_open_dialog(browser, """() => { const d = document.querySelector('.dialog');
        d.insertAdjacentHTML('beforeend', '<span style="position:relative;display:inline-block">'
          + '<input type="checkbox" id="keep" style="position:absolute;width:12px;height:12px;margin:0">'
          + '<label for="keep" style="position:relative;display:inline-block;width:80px;background:#fff">Keep me</label></span>'); }""")
    assert any("Keep me" in x for x in labels), labels


def test_a_choice_of_a_lower_dialog_is_listed_as_hidden_not_offered(browser):
    with serve() as site:
        _, occluded = read(browser, site, "Sign In", "Forgot your password?")
    assert any("Register" in o["label"] and "overlay" in o["reason"] for o in occluded)


def test_off_the_screen_it_stays_behind_whatever_its_layer_and_so_does_a_choice_there(browser):
    labels, hidden = on_the_open_dialog(browser, """() => { const m = document.querySelector('main');
        m.style.height = '3000px';
        m.insertAdjacentHTML('beforeend', '<div style="height:1500px"></div>'
          + '<button style="position:relative;z-index:20">High layer</button>'
          + '<label><input type="checkbox" id="news"> Newsletter</label>'); }""")
    assert not [x for x in labels if "High layer" in x or "Newsletter" in x], labels
    assert any("High layer" in x for x in hidden) and any("Newsletter" in x for x in hidden), hidden
