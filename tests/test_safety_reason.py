"""A control that safety withholds is named as withheld by safety, whichever limit also kept it from being pressed:
a "depth" or "breadth" reason invites raising a limit that would change nothing."""
import json

from flowscout.crawler import _order_for, crawl
from flowscout.models import MAX_FLOWS_SKIP, ElementCandidate, Risk, RunResult, StateNode
from flowscout.unreached import never_pressed

from tests.test_second_pass import _Site, _config, _links, chromium, site  # noqa: F401  (fixtures)

FORM = ('<form action="/sent"><input name="q" placeholder="Name"></form>'
        '<form><input placeholder="Email"><button type="submit">Send Message</button></form>'
        '<button>Delete account</button>')


def _reasons(run, label):
    return {s["reason"].split(":")[0] for s in run.skipped_candidates if label in s["label"]}


def _run(site, **limits):
    return crawl({**_config(site, **{"second_pass": False, **limits}), "allow_mutating": False})


def test_at_max_depth_safety_is_named_and_the_limit_only_where_it_alone_applies(site):
    _Site.pages = {"/": _links("Contact"), "/contact": FORM + _links("Onward")}
    run = _run(site, max_depth=1, max_breadth_per_state=20)
    assert _reasons(run, "Send Message") == {"mutating action withheld (allow_mutating=false)"}
    assert _reasons(run, "Onward") == {"max_depth limit reached"}
    assert not any("Delete account" in s["label"] and s["risk"] != "destructive" for s in run.skipped_candidates)
    assert "max_depth limit reached" not in _reasons(run, "Delete account")
    assert not [c for c in never_pressed(run) if "Send Message" in c["control"]]


def test_past_the_breadth_limit_safety_is_named(site):
    _Site.pages = {"/": _links("Alpha") + FORM}
    run = _run(site, max_breadth_per_state=1)
    assert _reasons(run, "Send Message") == {"mutating action withheld (allow_mutating=false)"}
    assert "breadth limit exceeded" not in _reasons(run, "Delete account")


def test_a_spent_flow_budget_does_not_hide_it(site):
    _Site.pages = {"/": _links("Alpha", "Beta") + FORM}
    run = _run(site, max_flows=1, max_breadth_per_state=20)
    assert _reasons(run, "Send Message") == {"mutating action withheld (allow_mutating=false)"}
    assert _reasons(run, "Beta") == {MAX_FLOWS_SKIP.split(":")[0]}
    assert _reasons(run, "Delete account") and MAX_FLOWS_SKIP.split(":")[0] not in _reasons(run, "Delete account")


def test_with_mutating_allowed_the_limit_is_the_reason(site):
    _Site.pages = {"/": _links("Contact"), "/contact": FORM}
    run = crawl({**_config(site, second_pass=False, max_depth=1, max_breadth_per_state=20), "allow_mutating": True})
    assert _reasons(run, "Send Message") == {"max_depth limit reached"}


def test_an_excursion_scope_skip_names_safety_first():
    def candidate(name, risk, why=""):
        return ElementCandidate(signature=name, label=name, selector=json.dumps({"tag": "a", "text": name, "href": "/x"}), norm_signature=name,
                                risk=risk, risk_reason=why, discovered_via="markup")
    node = StateNode(fingerprint="f", url_pattern="p", raw_url="u", title="t", external_domain="pay.example",
                     candidates=[candidate("Drop", Risk.DESTRUCTIVE, "destructive wording"), candidate("Docs", Risk.SAFE)])
    run = RunResult(project="p", start_url="u", config={}, started_at="")
    _order_for(node, 5, run, set(), excursion_max_breadth=5)
    said = {s["label"]: s["reason"] for s in run.skipped_candidates}
    assert said[next(k for k in said if "Drop" in k)] == "destructive wording"
    assert said[next(k for k in said if "Docs" in k)].startswith("outside excursion scope")


def test_an_override_decides_what_the_reason_is():
    node = StateNode(fingerprint="f", url_pattern="p", raw_url="u", title="t", candidates=[
        ElementCandidate(signature=n, label=n, selector=json.dumps({"tag": "button", "text": n}), norm_signature=n,
                         risk=Risk.MUTATING, risk_reason="", discovered_via="markup") for n in ("One", "Two")])
    for override, said in ((True, {"breadth limit exceeded"}), (False, {"mutating action withheld (allow_mutating=false)"})):
        run = RunResult(project="p", start_url="u", config={"allow_mutating": not override}, started_at="")
        _order_for(node, 1, run, set(), allow_mutating=override)
        assert {s["reason"] for s in run.skipped_candidates} == said


def test_at_the_excursion_depth_limit_safety_is_named(site):
    # An excursion is itself a mutating step, so it is only reachable with mutating allowed: what safety still
    # withholds there is a destructive control.
    other = site.replace("127.0.0.1", "localhost")
    _Site.pages = {"/": f'<a href="{other}partner">Partner</a>',
                   "/partner": '<form><input placeholder="Email"><button type="submit">Delete account</button></form>'
                               '<form><input placeholder="Name"><button type="submit">Continue</button></form>'}
    run = crawl({**_config(site, second_pass=False, max_breadth_per_state=20), "excursion_domains": ["localhost*"],
                 "allow_mutating": True,
                 "excursion_max_depth": 1, "excursion_max_breadth": 5})
    said = {s["label"]: s["reason"] for s in run.skipped_candidates}
    assert [r for label, r in said.items() if "Continue" in label][0].startswith("excursion depth limit reached")
    assert not [r for label, r in said.items() if "Delete account" in label][0].startswith("excursion depth")
