"""Long <select> lists are sampled, and a global choice control is demoted
(Dec 2026). Found on the OpenTelemetry demo shop: a 33-option currency
switcher on every page filled the breadth budget ahead of "Add To Cart"."""
import json

import pytest

from flowscout.crawler import _choice_sampling_options, _order_for
from flowscout.models import ElementCandidate, Risk, RunResult, StateNode
from flowscout.report import _choice_sampling_conditions_note


def _option(i, group="currency", selected_index=0, **extra):
    meta = {"tag": "select", "dataTest": group, "id": "", "text": f"opt{i}", "selectValue": f"v{i}",
            "selectedOption": i == selected_index, **extra}
    return ElementCandidate(signature=f"select-choice:{group}:v{i}", norm_signature=f"choice-{group}-v{i}",
                            label=f"opt{i}", selector=json.dumps(meta), risk=Risk.SAFE, risk_reason="",
                            discovered_via="markup", is_choice=True, choice_group=group)


def _plain(name):
    return ElementCandidate(signature=name, norm_signature=name, label=name, selector=json.dumps({"tag": "a"}),
                            risk=Risk.SAFE, risk_reason="", discovered_via="markup")


def _node(cands):
    return StateNode(fingerprint="fp", url_pattern="/", raw_url="", title="", candidates=cands)


def _run(**config):
    return RunResult(project="t", start_url="https://example.com/", config=config)


def _kept(node, idxs):
    return [node.candidates[i].label for i in idxs]


def test_a_long_select_is_cut_to_first_middle_last_of_the_options_not_already_selected():
    node = _node([_option(i) for i in range(33)])
    idxs = _order_for(node, max_breadth=99, run=_run(), revisit_history=set())
    # opt0 is the shown value: left out, so the pool is opt1..opt32 (32 options)
    assert _kept(node, idxs) == ["opt1", "opt17", "opt32"]


def test_everything_left_out_is_recorded_and_says_it_was_sampled():
    node = _node([_option(i) for i in range(33)])
    run = _run()
    _order_for(node, max_breadth=99, run=run, revisit_history=set())
    assert len(run.skipped_candidates) == 30
    assert all("choice group sampled: 33 options, 3 tried" in s["reason"] and s["sampled_group"] == "currency"
               for s in run.skipped_candidates)
    shown = [s for s in run.skipped_candidates if "already shown" in s["reason"]]
    assert len(shown) == 1


def test_a_short_select_is_untouched_even_at_the_limit():
    node = _node([_option(i) for i in range(6)])
    run = _run()
    idxs = _order_for(node, max_breadth=99, run=run, revisit_history=set())
    assert len(idxs) == 6 and run.skipped_candidates == []
    node = _node([_option(i) for i in range(7)])
    assert len(_order_for(node, max_breadth=99, run=_run(), revisit_history=set())) == 3


def test_limit_and_samples_come_from_the_config_and_zero_turns_sampling_off():
    node = _node([_option(i) for i in range(10)])
    assert len(_order_for(node, 99, _run(choice_group_limit=20), set())) == 10
    assert len(_order_for(node, 99, _run(choice_group_limit=0), set())) == 10
    five = _order_for(node, 99, _run(choice_group_samples=5), set())
    assert len(five) == 5
    assert len(_order_for(node, 99, _run(choice_group_samples=1), set())) == 1


@pytest.mark.parametrize("bad", [{"choice_group_limit": -1}, {"choice_group_limit": "6"},
                                 {"choice_group_limit": True}, {"choice_group_samples": 0},
                                 {"choice_group_samples": 2.5}])
def test_an_invalid_setting_is_refused_not_guessed(bad):
    with pytest.raises(ValueError):
        _choice_sampling_options(bad)


def test_two_selects_are_sampled_separately_and_other_candidates_are_kept():
    node = _node([_plain("logo")] + [_option(i, "a") for i in range(8)] + [_option(i, "b") for i in range(8)]
                 + [_plain("buy")])
    idxs = _order_for(node, 99, _run(), set())
    kept = [node.candidates[i] for i in idxs]
    assert [c.label for c in kept if not c.is_choice] == ["logo", "buy"]
    assert sum(1 for c in kept if c.choice_group == "a") == 3 and sum(1 for c in kept if c.choice_group == "b") == 3


def test_a_select_without_data_test_or_id_is_grouped_by_its_name_not_by_each_options_text():
    """choice_group of such an option is its own text, so a group key taken
    from it would make every option a group of one and nothing would be cut."""
    def anon(i):
        c = _option(i, group=f"opt{i}", dataTest="", selectName="currency_code", selectNameIndex=0)
        meta = json.loads(c.selector)
        meta["dataTest"] = ""
        c.selector = json.dumps(meta)
        return c
    node = _node([anon(i) for i in range(20)])
    assert len(_order_for(node, 99, _run(), set())) == 3
    # with neither a name nor a recorded position there is no honest key: left alone
    bare = [_option(i, group=f"opt{i}") for i in range(20)]
    for c in bare:
        meta = json.loads(c.selector); meta["dataTest"] = ""; c.selector = json.dumps(meta)
    assert len(_order_for(_node(bare), 99, _run(), set())) == 20


def test_radios_and_checkboxes_are_never_sampled():
    def radio(i):
        return ElementCandidate(signature=f"r{i}", norm_signature=f"choice-r-{i}", label=f"r{i}",
                                selector=json.dumps({"tag": "radio", "radioGroup": "g"}), risk=Risk.SAFE,
                                risk_reason="", discovered_via="markup", is_choice=True, choice_group="g")
    node = _node([radio(i) for i in range(12)])
    assert len(_order_for(node, 99, _run(), set())) == 12


def _site_with_global_choice(n_other_states=4):
    """A choice option present on every page, plus one page-unique action."""
    run = _run()
    for k in range(n_other_states):
        run.states[f"s{k}"] = _node([_option(0, "lang"), _plain(f"own{k}")])
        run.states[f"s{k}"].fingerprint = f"s{k}"
    node = _node([_option(0, "lang", selected_index=9), _plain("unique")])
    return run, node


def test_an_option_repeated_on_every_page_is_tried_after_the_pages_own_actions():
    run, node = _site_with_global_choice()
    idxs = _order_for(node, max_breadth=1, run=run, revisit_history=set())
    assert _kept(node, idxs) == ["unique"]


def test_a_choice_is_still_exempt_from_revisit_history():
    run = _run()
    node = _node([_option(0, "sort", selected_index=9), _plain("x")])
    idxs = _order_for(node, max_breadth=1, run=run, revisit_history={"choice-sort-v0", "x"})
    assert _kept(node, idxs) == ["opt0"]       # a confirmed-revisit plain action sorts behind it


def test_the_report_says_when_groups_were_sampled_and_only_then():
    node = _node([_option(i) for i in range(10)])
    run = _run()
    assert _choice_sampling_conditions_note(run) == ""
    _order_for(node, 99, run, set())
    note = _choice_sampling_conditions_note(run)
    assert "sampled" in note and "choice_group_limit" in note and "missing" in note


def test_a_replay_that_cannot_find_its_element_says_what_the_log_shows_and_no_more():
    from flowscout.crawler import _not_found_on_replay_note

    class TimeoutError(Exception):
        pass
    lookup = TimeoutError('Locator.click: Timeout 6500ms exceeded.\nCall log:\n  - waiting for locator("a[href=\\"/p/1\\"]").first')
    assert "not found again on replay" in _not_found_on_replay_note(lookup)
    by_text = TimeoutError('Call log:\n  - waiting for get_by_text("Cart icon", exact=True).first')
    assert "not found again on replay" in _not_found_on_replay_note(by_text)
    # a timeout that is not a lookup, and other kinds of failure, get no such claim
    assert _not_found_on_replay_note(TimeoutError("Page.goto: Timeout 30000ms exceeded.")) == ""
    assert _not_found_on_replay_note(RuntimeError('waiting for locator("x")')) == ""


def test_a_timeout_after_the_element_was_found_is_not_called_not_found():
    from flowscout.crawler import _not_found_on_replay_note

    class TimeoutError(Exception):
        pass
    covered = TimeoutError('Locator.click: Timeout 6500ms exceeded.\nCall log:\n  - waiting for locator("#buy").first\n'
                           '  - locator resolved to <button id="buy">Buy</button>\n  - element intercepts pointer events')
    assert _not_found_on_replay_note(covered) == ""


def test_a_second_ordering_of_the_same_state_does_not_list_the_same_options_twice():
    node = _node([_option(i) for i in range(33)])
    run = _run()
    _order_for(node, 99, run, set())
    _order_for(node, 99, run, set())
    assert len(run.skipped_candidates) == 30


def test_a_bad_sampling_setting_stops_a_crawl_before_any_browser_starts():
    from flowscout.crawler import crawl, run_handoff_scenario
    with pytest.raises(ValueError, match="choice_group_limit"):
        crawl({"choice_group_limit": -1})
    with pytest.raises(ValueError, match="choice_group_samples"):
        run_handoff_scenario({"choice_group_samples": 0})


def test_two_selects_sharing_an_id_are_two_groups_when_their_positions_are_known():
    """A header and a footer switcher often share an id; sampled together, one
    of them could lose all its options."""
    def option(i, ordinal):
        c = _option(i, "currency", selected_index=-1)
        meta = json.loads(c.selector); meta["selectOrdinal"] = ordinal
        c.selector = json.dumps(meta); c.signature = f"select-choice:currency:{ordinal}:{i}"
        return c
    node = _node([option(i, 0) for i in range(8)] + [option(i, 1) for i in range(8)])
    kept = [json.loads(node.candidates[i].selector)["selectOrdinal"] for i in _order_for(node, 99, _run(), set())]
    assert sorted(kept) == [0, 0, 0, 1, 1, 1]
