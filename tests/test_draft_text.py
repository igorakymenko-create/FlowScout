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


def test_a_select_option_with_a_bracket_is_not_cut_in_a_title_or_a_step():
    t = tx('Select "Name (A to Z)" in "product-sort-container"', SORT, choice=True)
    assert draft_text.title_bit(t) == 'Select "Name (A to Z)" in "product-sort-container"'
    assert draft_text.step_text(t) == 'Select "Name (A to Z)" in "product-sort-container"'


def test_a_cart_badge_is_named_by_its_accessible_name_and_a_named_cart_link_is_left_alone():
    assert draft_text.step_text(tx('Open "1"', CART_ONE)) == 'Open "Cart, 1 items"'
    assert draft_text.title_bit(tx('Open "1"', CART_ONE)) == 'Open "Cart, 1 items"'
    assert draft_text.step_text(tx('Open "Cart, empty"', CART_EMPTY)) == 'Open "Cart, empty"'
    plain = tx('Open "2024"', {"tag": "a", "text": "2024", "ariaLabel": ""})
    assert draft_text.step_text(plain) == 'Open "2024"'                       # a number with no other name stays


def test_a_text_that_is_not_a_number_is_never_replaced_by_the_aria_label():
    t = tx('Click "Open Menu"', {"tag": "button", "text": "Open Menu", "ariaLabel": "Menu button"})
    assert draft_text.step_text(t) == 'Click "Open Menu"'


def test_cancel_in_a_filled_form_is_a_click_and_a_submit_control_is_a_submit():
    cancel = tx(f'Fill form and submit "Cancel"{DUMP}', CANCEL, FIELDS)
    cont = tx(f'Fill form and submit "Continue"{DUMP}', CONTINUE, FIELDS)
    assert draft_text.step_text(cancel) == 'Fill in first name, last name, postal code, then click "Cancel"'
    assert draft_text.step_text(cont) == 'Fill in first name, last name, postal code, then submit with "Continue"'
    assert draft_text.title_bit(cancel) == 'Fill form and click "Cancel"'
    assert draft_text.title_bit(cont) == 'Fill form and submit "Continue"'


def test_field_names_become_words():
    assert [draft_text.field_words(x) for x in ("firstName", "user-name", "postal_code", "ZIP", "address2")] == \
        ["first name", "user name", "postal code", "zip", "address2"]


def test_the_menu_kind_stays_in_the_step_and_goes_from_the_title():
    t = tx('Click "Open Menu" (hamburger menu)', {"tag": "button", "text": "Open Menu"})
    assert draft_text.step_text(t) == 'Click "Open Menu" (hamburger menu)'
    assert draft_text.title_bit(t) == 'Click "Open Menu"'


@pytest.mark.parametrize("meta", ["", "not json", "[1]", "null"])
def test_a_missing_or_odd_descriptor_gives_the_stored_label(meta):
    t = tx('Open "1"')
    t.replay_meta = meta
    assert draft_text.step_text(t) == 'Open "1"' and draft_text.title_bit(t) == 'Open "1"'


def test_a_shape_that_is_not_recognised_keeps_its_label_and_only_a_trailing_bracket_leaves_the_title():
    t = tx('Open URL directly: "https://x.test/a (b)"', {"tag": "direct-nav"})
    assert draft_text.step_text(t) == 'Open URL directly: "https://x.test/a (b)"'
    assert draft_text.title_bit(t) == 'Open URL directly: "https://x.test/a (b)"'
    assert draft_text.title_bit(tx("Toggle \"a\" (x)")) == 'Toggle "a"'


def test_a_form_with_no_recorded_fields_is_not_reworded():
    t = tx('Fill form and submit "Go"', {"tag": "button", "text": "Go"})
    assert draft_text.step_text(t) == 'Fill form and submit "Go"'


def test_a_draft_shows_the_new_words_and_the_url_is_not_in_brackets(tmp_path):
    run = build_run()
    run.flows[3].transitions = [tx(f'Fill form and submit "Cancel"{DUMP}', CANCEL, FIELDS, Risk.MUTATING),
                                tx('Select "Name (A to Z)" in "product-sort-container"', SORT, choice=True)]
    codegen.generate(run, run.flows, tmp_path)
    md = (tmp_path / "drafts.md").read_text(encoding="utf-8")
    py = (tmp_path / "test_flowscout_drafts.py").read_text(encoding="utf-8")
    assert '## Fill form and click "Cancel" -> Select "Name (A to Z)" in "product-sort-container"' in md
    assert 'then click "Cancel" |' in md and "Fill form and submit" not in md
    assert '# Step 1: Fill in first name, last name, postal code, then click "Cancel"' in py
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
