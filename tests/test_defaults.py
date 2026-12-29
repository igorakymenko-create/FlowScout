"""A config that does not say `allow_mutating: true` changes nothing, everywhere; the run keeps which value it used."""
import json
import re
from pathlib import Path

import pytest

from flowscout import actions, defaults, gap_analysis, project_state, semantic_dedup
from flowscout.actions import describe_action
from flowscout.crawler import crawl
from flowscout.models import RunResult
from flowscout.report import render_html
from flowscout.unreached import never_pressed

from tests.test_second_pass import _Site, _config, _links, chromium, site  # noqa: F401  (fixtures)

FORM = '<form method="post" action="/sent"><input placeholder="Email"><button type="submit">Send Message</button></form>'


def test_only_a_true_allows_and_a_missing_key_is_said_to_be_the_default():
    assert defaults.ALLOW_MUTATING is False and defaults.MAX_DEPTH == 6
    assert defaults.record_mutating({}) == {"allowed": False, "by_default": True}
    assert defaults.record_mutating({"allow_mutating": True}) == {"allowed": True, "by_default": False}
    assert defaults.record_mutating({"allow_mutating": "true"}) == {"allowed": False, "by_default": False}


def _saved(config, **kw):
    return RunResult(project="p", start_url="u", config=config, started_at="", **kw)


def test_a_run_saved_before_the_record_shows_what_was_true_for_it():
    assert defaults.mutating_of(_saved({})) == (True, True)
    assert defaults.mutating_of(_saved({"allow_mutating": False})) == (False, False)
    assert defaults.mutating_of(_saved({"allow_mutating": True})) == (True, False)
    old = _saved({})
    assert "allowed (default: the config has no allow_mutating)" in render_html(old, None, None)
    assert old.to_json()["config"] == {} and "mutating" not in old.to_json()      # reading it rewrites nothing


def test_the_record_is_kept_with_the_run():
    run = _saved({}, mutating={"allowed": False, "by_default": True})
    again = RunResult.from_json(json.loads(json.dumps(run.to_json())))
    assert defaults.mutating_of(again) == (False, True)
    assert "withheld (default: the config has no allow_mutating)" in render_html(again, None, None)


def _with_a_button(config):
    """A run whose one page has a form's sending button that no flow pressed, and one resumable flow."""
    from flowscout.models import ElementCandidate, Flow, FlowStatus, Risk, StateNode
    button = ElementCandidate(signature="s", label="Save", norm_signature="s", risk=Risk.MUTATING, risk_reason="",
                              discovered_via="markup", selector=json.dumps({"tag": "button", "text": "Save", "inForm": True,
                                                                            "formKind": "post", "submits": True}))
    run = _saved(config, run_id="r1", mutating=defaults.record_mutating(config))
    run.states["f"] = StateNode(fingerprint="f", url_pattern="https://a.test/x", raw_url="https://a.test/x",
                                title="t", candidates=[button])
    run.flows.append(Flow(id=1, status=FlowStatus.BLOCKED, duplicate_of=None, dedup_reason="", transitions=[],
                          end_state_fp="f", resumable=True))
    return run


@pytest.mark.parametrize("config, ticked", [({}, False), ({"allow_mutating": True}, True),
                                            ({"allow_mutating": False}, False)])
def test_the_reports_resume_box_is_ticked_only_when_the_run_said_true(config, ticked):
    html = render_html(_with_a_button(config), None, None, run_id="r1")
    boxes = re.findall(r'<input type="checkbox"[^>]*resume[^>]*>', html)
    assert boxes and all(("checked" in box) is ticked for box in boxes)


def test_a_button_withheld_by_default_is_not_called_cut_by_a_limit():
    from flowscout.testcase_draft import _withheld_submits
    for config, allowed in (({}, False), ({"allow_mutating": True}, True)):
        run = _with_a_button(config)
        run.skipped_candidates = [{"state_fp": "f", "label": describe_action(json.loads(
            run.states["f"].candidates[0].selector), None), "reason": "breadth limit exceeded"}]
        assert bool(never_pressed(run)) is allowed
        assert bool(_withheld_submits(run)) is not allowed


def test_the_depth_a_project_was_looked_at_with_is_the_same_default():
    assert project_state.scope_of({})["limits"]["max_depth"] == defaults.MAX_DEPTH


def test_a_crawl_with_no_key_sends_nothing_and_says_so(site, capsys):
    _Site.pages = {"/": FORM + _links("Alpha")}
    config = _config(site, second_pass=False, max_breadth_per_state=20)
    config.pop("allow_mutating", None)
    del config["limits"]["max_depth"]                      # and no depth: the default, not an error
    run = crawl(config)
    assert run.mutating == {"allowed": False, "by_default": True}
    assert "steps that change data: withheld (default: the config has no allow_mutating)" in capsys.readouterr().err
    assert run.guard.modes == {True}
    assert [s for s in run.skipped_candidates if "Send Message" in s["label"]]
    assert not never_pressed(run)                          # withheld by safety, not by a limit


# The values as they stood where they were written, before they moved to defaults.py (2026-12-29): a move, not a change.
BEFORE_THE_MOVE = {"MAX_DEPTH": 6, "MAX_BREADTH_PER_STATE": 8, "MAX_STATES": 30, "MAX_FLOWS": 50, "MAX_ACTION_REPEAT": 2,
                   "ACTION_TIMEOUT_MS": 8000, "API_WAIT_MS": 1500, "STABLE_QUIET_MS": 700, "EXCURSION_MAX_DEPTH": 4,
                   "EXCURSION_MAX_BREADTH": 1, "MAX_SEED_URLS": 50, "SEMANTIC_THRESHOLD": 0.95, "GAP_THRESHOLD": 0.74}


def test_the_moved_defaults_have_the_values_they_had():
    assert {name: getattr(defaults, name) for name in BEFORE_THE_MOVE} == BEFORE_THE_MOVE
    assert actions.DEFAULT_API_WAIT_MS == 1500 and actions.DEFAULT_STABLE_QUIET_MS == 700
    assert semantic_dedup.DEFAULT_THRESHOLD == 0.95 and gap_analysis.DEFAULT_THRESHOLD == 0.74
    assert project_state.scope_of({})["limits"] == {"max_depth": 6, "max_breadth_per_state": 8, "max_states": 30,
                                                    "max_flows": 50}


NAMED = ("max_depth|max_breadth_per_state|max_states|max_flows|max_action_repeat|action_timeout_ms|"
         "excursion_max_depth|excursion_max_breadth|max_seed_urls")


def test_no_module_writes_one_of_these_defaults_as_a_number():
    """A number beside the key's name is a second place for the default, which then drifts."""
    package = Path(defaults.__file__).parent
    again = [f"{p.name}: {m.group(0)}" for p in package.rglob("*.py")
             for m in re.finditer(rf"""\.get\(\s*["'](?:{NAMED})["']\s*,\s*\d""", p.read_text(encoding="utf-8"))]
    assert again == []


def test_a_config_without_the_three_limits_that_were_required_gets_the_defaults(site):
    """The crawler failed with a KeyError for such a config."""
    _Site.pages = {"/": _links("A", "B")}
    run = crawl({"project": "p", "start_url": site, "allowed_domains": ["127.0.0.1"], "limits": {}})
    assert len(run.states) == 3 and run.run_status == "complete"
