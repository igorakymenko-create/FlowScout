"""Conditions a reference run was taken under: a reference taken with a fault flag on is a reference of a
broken world, and nothing else in the data would show it."""
import json

import pytest

from flowscout import run_notes
from flowscout.cli import main

FLAGS = {"flags": {
    "paymentFailure": {"state": "ENABLED", "defaultVariant": "off", "variants": {"off": 0, "100%": 1}},
    "adFailure": {"state": "ENABLED", "defaultVariant": "off", "variants": {"off": False, "on": True}},
    "slow": {"state": "ENABLED", "defaultVariant": "5sec", "variants": {"off": 0, "5sec": 5000}},
    "retired": {"state": "DISABLED", "defaultVariant": "on", "variants": {"on": True}},
}}


def test_nothing_on_is_all_off():
    ok = {"flags": {k: v for k, v in FLAGS["flags"].items() if k in ("paymentFailure", "adFailure", "retired")}}
    state = run_notes.flagd_state(ok)
    assert state["all_off"] and state["active"] == [] and state["flags_checked"] == 3


def test_a_flag_whose_default_variant_has_a_truthy_value_is_on():
    state = run_notes.flagd_state(FLAGS)
    assert [a["flag"] for a in state["active"]] == ["slow"] and not state["all_off"]
    assert state["active"][0] == {"flag": "slow", "variant": "5sec", "value": 5000, "by": "default"}


@pytest.mark.parametrize("variant, value, on", [("off", 1, True), ("on", True, True), ("100%", 1, True), ("off", False, False), ("x", 0, False),
                                                  ("x", "", False), ("x", None, False), ("x", 0.0, False)])
def test_what_counts_as_on(variant, value, on):
    state = run_notes.flagd_state({"flags": {"f": {"state": "ENABLED", "defaultVariant": variant, "variants": {variant: value}}}})
    assert bool(state["active"]) is on


def _targeted(rule, default="off"):
    return {"flags": {"t": {"state": "ENABLED", "defaultVariant": default, "variants": {"off": False, "on": True}, "targeting": rule}}}


def test_a_simple_targeting_rule_that_can_only_return_off_is_off():
    """The shape flagd's own UI writes: if product is X then off else off."""
    state = run_notes.flagd_state(_targeted({"if": [{"==": [{"var": "product_id"}, "X"]}, "off", "off"]}))
    assert state["all_off"] and state["active"] == [] and state["unevaluated"] == []


@pytest.mark.parametrize("rule", [
    {"if": [{"==": [{"var": "p"}, "X"]}, "on", "off"]},                       # on for X
    {"if": [{"==": [{"var": "p"}, "X"]}, "off", "on"]},                       # on for everything else
    {"if": [{"var": "a"}, "off", {"var": "b"}, "on", "off"]},                 # a later branch
])
def test_a_targeting_rule_that_can_return_on_makes_the_flag_active_and_says_by_what(rule):
    state = run_notes.flagd_state(_targeted(rule))
    assert state["active"][0]["by"] == "targeting rule" and state["active"][0]["variant"] == "on" and not state["all_off"]


@pytest.mark.parametrize("rule", [
    {"fractional": [["on", 50], ["off", 50]]},
    {"if": [{"var": "a"}, {"var": "b"}, "off"]},
    {"if": []},
    {"if": 5},
    {"if": "off"},
    {"if": ["off"], "else": 1},
    {"or": [1, 2]},
])
def test_a_targeting_rule_of_another_shape_is_not_pretended_to_be_off(rule):
    state = run_notes.flagd_state(_targeted(rule))
    assert state["unevaluated"][0]["flag"] == "t" and not state["all_off"]


def test_a_default_that_is_on_is_reported_as_the_default():
    state = run_notes.flagd_state(_targeted({"if": [{"var": "a"}, "off", "off"]}, default="on"))
    assert state["active"] == [{"flag": "t", "variant": "on", "value": True, "by": "default"}]


def test_a_file_that_is_not_a_flag_file_is_refused():
    with pytest.raises(run_notes.NotesError):
        run_notes.flagd_state({"nothing": 1})


def test_the_state_is_written_next_to_the_run_and_other_notes_survive(tmp_path):
    flagd = tmp_path / "demo.flagd.json"
    flagd.write_text(json.dumps(FLAGS), encoding="utf-8")
    run = tmp_path / "ref"
    run.mkdir()
    (run / run_notes.FILE).write_text(json.dumps({"operator": "me"}), encoding="utf-8")
    notes = run_notes.record_flags(run, flagd)
    saved = run_notes.read(run)
    assert saved == notes and saved["operator"] == "me"
    assert saved["flags"]["sha256"] and saved["flags"]["checked_at"] and saved["flags"]["source"] == str(flagd)


def test_the_run_directory_is_created_when_it_does_not_exist_yet(tmp_path):
    flagd = tmp_path / "f.json"
    flagd.write_text(json.dumps({"flags": {}}), encoding="utf-8")
    run_notes.record_flags(tmp_path / "new" / "ref", flagd)
    assert run_notes.read(tmp_path / "new" / "ref")["flags"]["all_off"] is True


def test_no_notes_and_a_flag_on_are_both_things_a_reader_is_told():
    assert "no recorded flag state" in run_notes.concerns(None)[0]
    assert "no recorded flag state" in run_notes.concerns({"operator": "me"})[0]
    assert run_notes.concerns({"flags": {"active": [], "unevaluated": []}}) == []
    told = run_notes.concerns({"flags": {"active": [{"flag": "paymentFailure", "variant": "100%"}], "unevaluated": [{"flag": "t"}]}})
    assert "fault flags ON: paymentFailure=100%" in told[0] and "targeting" in told[1]


def test_read_ignores_a_missing_or_broken_file(tmp_path):
    assert run_notes.read(tmp_path) is None
    (tmp_path / run_notes.FILE).write_text("{ nope", encoding="utf-8")
    assert run_notes.read(tmp_path) is None
    (tmp_path / run_notes.FILE).write_text("[1]", encoding="utf-8")
    assert run_notes.read(tmp_path) is None


def test_the_command_exits_non_zero_when_a_flag_is_on_and_says_which(tmp_path, capsys):
    flagd = tmp_path / "f.json"
    flagd.write_text(json.dumps(FLAGS), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        main(["flags", "--flagd-file", str(flagd), "--run", str(tmp_path / "ref")])
    assert exc.value.code == 1 and "ON  slow = 5sec" in capsys.readouterr().err
    assert run_notes.read(tmp_path / "ref")["flags"]["active"][0]["flag"] == "slow", "the notes are written even then"


def test_the_command_is_quiet_and_zero_when_everything_is_off(tmp_path, capsys):
    flagd = tmp_path / "f.json"
    flagd.write_text(json.dumps({"flags": FLAGS["flags"] and {"a": FLAGS["flags"]["adFailure"]}}), encoding="utf-8")
    main(["flags", "--flagd-file", str(flagd), "--run", str(tmp_path / "ref")])
    assert "all off" in capsys.readouterr().err


def test_the_command_refuses_a_missing_or_wrong_file(tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        main(["flags", "--flagd-file", str(tmp_path / "nope.json"), "--run", str(tmp_path)])
    assert exc.value.code == 2
    bad = tmp_path / "bad.json"
    bad.write_text("[]", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        main(["flags", "--flagd-file", str(bad), "--run", str(tmp_path)])
    assert exc.value.code == 2
