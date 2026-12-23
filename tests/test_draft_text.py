"""Step 2c: the words of a draft's steps and titles come from the element, not from a cut of the stored label.
The descriptors below are the saucedemo ones (read from a real run's `replay_meta`)."""
from __future__ import annotations

import json

import pytest

from flowscout import codegen, draft_text
from flowscout.models import Risk, Transition
from tests.test_heat_order import build_run

CART_EMPTY = {"tag": "a", "text": "Cart, empty", "type": "", "ariaLabel": "Cart, empty", "dataTest": "shopping-cart-link"}
CART_ONE = {"tag": "a", "text": "1", "type": "", "ariaLabel": "Cart, 1 items", "dataTest": "shopping-cart-link"}
CANCEL = {"tag": "button", "text": "Cancel", "type": "", "ariaLabel": "", "dataTest": "cancel", "inForm": True}
CONTINUE = {"tag": "input", "text": "Continue", "type": "submit", "ariaLabel": "", "dataTest": "continue", "inForm": True}
SORT = {"tag": "select", "text": "Name (A to Z)", "type": "select-option", "ariaLabel": "Sort products",
        "dataTest": "product-sort-container"}
FIELDS = ["firstName", "lastName", "postalCode"]
DUMP = " (firstName, lastName, postalCode)"


def tx(label, meta=None, fields=(), risk=Risk.SAFE, choice=False):
    return Transition(from_fp="s1", to_fp="s2", action_label=label, action_norm_signature="sig", risk=risk,
                      replay_meta=json.dumps(meta) if meta is not None else "", form_fields=list(fields), is_choice=choice)


def test_a_select_option_with_a_bracket_is_kept_whole_and_the_list_is_named_by_its_accessible_name():
    t = tx('Select "Name (A to Z)" in "product-sort-container"', SORT, choice=True)
    assert draft_text.step_text(t) == 'In the list labelled "Sort products", choose "Name (A to Z)"'
    assert draft_text.short_name(t) == "Name (A to Z)"


def test_a_cart_badge_is_named_by_what_the_control_is_and_shows_its_number():
    assert draft_text.step_text(tx('Open "1"', CART_ONE)) == 'Click the shopping cart link (shows "1")'
    assert draft_text.short_name(tx('Open "1"', CART_ONE)) == "Cart, 1 items"
    plain = tx('Open "2024"', {"tag": "a", "text": "2024", "ariaLabel": ""})
    assert draft_text.step_text(plain) == 'Click the "2024" link'          # a number with no other name stays
    labelled = tx('Open "3"', {"tag": "a", "text": "3", "ariaLabel": "Messages"})
    assert draft_text.step_text(labelled) == 'Click the link labelled "Messages" (shows "3")'


def test_a_name_from_a_hidden_attribute_is_said_to_be_invisible_and_visible_text_wins():
    hidden = tx('Open "Cart, empty"', dict(CART_EMPTY, textSource="aria-label"))
    assert draft_text.step_text(hidden) == 'Click the link labelled "Cart, empty" (no visible text)'
    seen = tx('Open "Sauce Labs Backpack"', {"tag": "a", "text": "Sauce Labs Backpack", "textSource": "text",
                                             "ariaLabel": "View details for Sauce Labs Backpack"})
    assert draft_text.step_text(seen) == 'Click the "Sauce Labs Backpack" link'


def test_cancel_in_a_filled_form_is_a_click_and_a_submit_control_is_a_submit():
    cancel = tx(f'Fill form and submit "Cancel"{DUMP}', CANCEL, FIELDS)
    cont = tx(f'Fill form and submit "Continue"{DUMP}', CONTINUE, FIELDS)
    assert draft_text.step_text(cancel) == 'Fill in first name, last name, postal code, then click the "Cancel" button'
    assert draft_text.step_text(cont) == \
        'Fill in first name, last name, postal code, then submit with the "Continue" button'
    assert draft_text.short_name(cancel) == "Cancel"


def test_field_names_become_words():
    assert [draft_text.field_words(x) for x in ("firstName", "user-name", "postal_code", "ZIP", "address2")] == \
        ["first name", "user name", "postal code", "zip", "address2"]


def test_the_menu_kind_stays_in_the_step():
    t = tx('Click "Open Menu" (hamburger menu)', {"tag": "button", "text": "Open Menu"})
    assert draft_text.step_text(t) == 'Click the "Open Menu" button (hamburger menu)'
    assert draft_text.short_name(t) == "Open Menu"


@pytest.mark.parametrize("meta", ["", "not json", "[1]", "null"])
def test_a_missing_or_odd_descriptor_gives_the_stored_label(meta):
    t = tx('Open "1"')
    t.replay_meta = meta
    assert draft_text.step_text(t) == 'Open "1"'


def test_a_shape_that_is_not_recognised_keeps_its_label():
    t = tx('Open URL directly: "https://x.test/a (b)"', {"tag": "direct-nav"})
    assert draft_text.step_text(t) == 'Open URL directly: "https://x.test/a (b)"'
    assert draft_text.title_parts(t, "Home") == ('Open URL directly: "https://x.test/a (b)"', "on")


def test_a_form_with_no_recorded_fields_is_not_reworded_as_a_fill():
    t = tx('Fill form and submit "Go"', {"tag": "button", "text": "Go"})
    assert draft_text.step_text(t) == 'Fill form and submit "Go"'


@pytest.mark.parametrize("label, meta, page, want", [
    ('Click "Add to cart"', {"tag": "button", "text": "Add to cart"}, "Inventory",
     ("Add an item to the cart", "on")),
    ('Click "Remove"', {"tag": "button", "text": "Remove"}, "Cart", ("Remove an item", "from")),
    ('Click "Checkout"', {"tag": "button", "text": "Checkout"}, "Cart", ("Check out", "from")),
    ('Open "Continue Shopping"', {"tag": "a", "text": "Continue Shopping"}, "Cart", ("Return to shopping", "from")),
    ('Click "Finish"', {"tag": "button", "text": "Finish"}, "Checkout step two", ("Finish the checkout", "on")),
    ('Click "Finish"', {"tag": "button", "text": "Finish"}, "Survey", ('Click "Finish"', "on")),
    ('Click "Generate PDF order"', {"tag": "button", "text": "Generate PDF order"}, "Done",
     ('Click "Generate PDF order"', "on")),
    ('Open "Reports"', {"tag": "a", "text": "Reports"}, "Home", ('Open "Reports"', "on")),
])
def test_the_verb_table(label, meta, page, want):
    assert draft_text.title_parts(tx(label, meta), page) == want


def test_a_sort_list_reads_as_a_sort_and_another_list_as_a_choice():
    sort = tx('Select "Price (low to high)" in "product-sort-container"',
              dict(SORT, text="Price (low to high)"), choice=True)
    assert draft_text.title_parts(sort, "Inventory") == ('Sort by "Price (low to high)"', "on")
    other = tx('Select "EUR" in "currency"', {"tag": "select", "text": "EUR", "ariaLabel": "Currency"}, choice=True)
    assert draft_text.title_parts(other, "Home") == ('Choose "EUR" in the "Currency" list', "on")
    assert draft_text.title_text("Check out", "from", "Start page") == "Check out from the Start page"
    assert draft_text.title_text("Check out", "from", "Cart") == "Check out from the Cart page"


def test_a_draft_shows_the_new_words_and_the_url_is_not_in_brackets(tmp_path):
    run = build_run()
    run.flows[3].transitions = [tx(f'Fill form and submit "Cancel"{DUMP}', CANCEL, FIELDS, Risk.MUTATING),
                                tx('Select "Name (A to Z)" in "product-sort-container"', SORT, choice=True)]
    codegen.generate(run, run.flows, tmp_path)
    md = (tmp_path / "drafts.md").read_text(encoding="utf-8")
    py = (tmp_path / "test_flowscout_drafts.py").read_text(encoding="utf-8")
    assert 'then click the "Cancel" button |' in md and "Fill form and submit" not in md
    assert '# Step 1: Fill in first name, last name, postal code, then click the "Cancel" button' in py
    assert "(https://" not in md and "(?)" not in md
    assert not (tmp_path / "drafts.csv").exists()


def test_the_structural_line_has_the_url_after_a_dash_and_never_in_brackets(tmp_path):
    run = build_run()
    run.flows[1].end_state_fp = "s2"
    for t in run.flows[1].transitions:
        t.to_fp = "s2"
    codegen.generate(run, run.flows, tmp_path)
    md = (tmp_path / "drafts.md").read_text(encoding="utf-8")
    assert 'Reaches "Done" — https://app.test/done' in md and "done)" not in md
