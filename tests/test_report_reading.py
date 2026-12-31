"""What a reader of the report is told: what was saved, the limits used, pages loaded ahead, paths with the same
result, and the report as one file to keep."""
import re

import pytest

from flowscout.api_calls import ApiCallRecorder, is_prefetch
from flowscout.models import ChangeReport, Flow, FlowStatus, Risk, RunResult, StateNode, Transition
from flowscout.report import render_html

BASE = "https://app.test/"


class Request:
    def __init__(self, url, headers=None):
        self.url, self.method, self.resource_type, self.post_data = url, "GET", "fetch", None
        if headers is not None:
            self.headers = headers


@pytest.mark.parametrize("headers", [
    {"next-router-prefetch": "1", "rsc": "1"}, {"next-router-segment-prefetch": "/_tree"},
    {"x-middleware-prefetch": "1"}, {"purpose": "prefetch"}, {"sec-purpose": "prefetch;prerender"},
    {"x-purpose": "Prefetch"}, {"x-moz": "prefetch"},
])
def test_a_request_made_before_anyone_asked_is_recognised_by_its_headers(headers):
    assert is_prefetch(headers)


@pytest.mark.parametrize("headers", [{}, {"rsc": "1"}, {"accept": "text/html"}, {"purpose": "preview"}])
def test_an_ordinary_request_is_not_taken_for_one(headers):
    assert not is_prefetch(headers)


def test_the_recorder_marks_them_and_keeps_them_apart():
    rec = ApiCallRecorder(["app.test"])
    for headers in (None, {"next-router-prefetch": "1"}, {"next-router-prefetch": "1"}):
        rec.on_request(Request(BASE + "about", headers))
    entries, _ = rec.result()
    assert [(e.get("prefetch"), e["count"]) for e in entries] == [(None, 1), (True, 2)]
    assert "prefetch" not in entries[0]


def step(label, frm, to, risk=Risk.SAFE, calls=None):
    return Transition(from_fp=frm, to_fp=to, action_label=label, action_norm_signature=label, risk=risk,
                      api_calls=calls)


def run_of(flows, **config):
    run = RunResult(project="t", start_url=BASE, config=config)
    for fp, page in {"home": "", "about": "about", "how": "how-it-works"}.items():
        run.states[fp] = StateNode(fingerprint=fp, url_pattern=BASE + page, raw_url=BASE + page, title="")
    run.flows = flows
    return run


def flow(number, steps, status=FlowStatus.UNIQUE, reason="New normalized action sequence", of=None):
    return Flow(id=number, status=status, duplicate_of=of, dedup_reason=reason, transitions=steps,
                end_state_fp=steps[-1].to_fp)


CALLS = [{"method": "GET", "path": "/api/cart", "status": 200, "count": 2},
         {"method": "GET", "path": "/pricing", "status": 200, "count": 4, "prefetch": True}]


def test_pages_loaded_ahead_are_listed_apart_from_api_calls():
    html = render_html(run_of([flow(1, [step("About", "home", "about", calls=CALLS)])]))
    assert "API calls (2)" in html and "pages loaded ahead (4)" in html
    endpoints = html[html.index("<th>Endpoint</th>"):]
    table, after = endpoints.split("</table>", 1)
    assert "/api/cart" in table and "/pricing" not in table
    assert "not counted as API calls" in after[:400] and "/pricing" in after[:400]


def test_a_step_with_only_pages_loaded_ahead_has_no_api_calls():
    html = render_html(run_of([flow(1, [step("About", "home", "about", calls=CALLS[1:])])]))
    assert "no same-domain API calls observed" in html and "pages loaded ahead (4)" in html
    assert "API calls (" not in html


def test_what_was_saved_is_said_as_it_happened():
    run = run_of([flow(1, [step("About", "home", "about")])])
    saved = render_html(run, None, ChangeReport(project="t", baseline=True))
    not_saved = render_html(run, None, ChangeReport(project="t", baseline=True, state_recorded=False))
    assert "this crawl is the new baseline" in saved
    assert "new baseline" not in not_saved and "did not save a baseline" in not_saved


def meta(html, name):
    return re.search(rf"<b>{name}</b> ([^<]*)</span>", html).group(1)


def test_the_limits_shown_are_the_ones_used():
    html = render_html(run_of([flow(1, [step("About", "home", "about")])], limits={}))
    assert (meta(html, "max breadth/state"), meta(html, "max states"), meta(html, "max flows")) == ("8", "30", "50")
    html = render_html(run_of([flow(1, [step("About", "home", "about")])], limits={"max_states": 7, "max_flows": 9}))
    assert (meta(html, "max states"), meta(html, "max flows")) == ("7", "9")


CONVERGED = "State convergence: reaches the exact same application state as flow #2"


def card(html, number):
    return re.split(rf'<span class="flow-id"[^>]*>#{number}</span>', html)[1].split("</article>")[0]


def reason(html, number):
    return re.search(r'<p class="flow-reason">(.*?)</p>', card(html, number), re.S).group(1)


def test_a_path_with_the_same_result_says_why_and_names_the_pages_it_showed_first():
    a, b = step("About", "home", "about"), step("Back", "about", "home")
    how = step("How", "home", "how")
    flows = [flow(1, [a, b, a], FlowStatus.DUPLICATE, CONVERGED, of=2), flow(2, [a]),
             flow(3, [how, step("About2", "how", "about")], FlowStatus.DUPLICATE, CONVERGED, of=2)]
    run = run_of(flows)
    html = render_html(run)
    # In the report the main path (2 in the run's data) is 1, and the two other ways are 2 and 3 under it.
    assert reason(html, 2).startswith("Ends on the same page as path #1 and changes nothing on the way. "
                                      "Path #1 is shorter.")
    assert reason(html, 3).endswith("First seen on this path: How it works.")
    assert "First seen" in reason(html, 2) and "First seen" not in reason(html, 1)
    assert "Same result</span>" in card(html, 2) and "Main path</span>" in card(html, 1)
    assert "Duplicate" not in html and "duplicate flow" not in html
    assert [f.dedup_reason for f in run.flows][0] == CONVERGED and run.flows[0].status == FlowStatus.DUPLICATE
    assert [(f.id, f.duplicate_of) for f in run.flows] == [(1, 2), (2, None), (3, 2)]      # the data keeps its numbers


def test_a_path_that_changes_data_or_is_no_longer_is_not_said_to():
    add = step("Add", "home", "about", Risk.MUTATING)
    html = render_html(run_of([flow(2, [add]), flow(3, [add], FlowStatus.DUPLICATE, CONVERGED, of=2)]))
    assert reason(html, 2) == "Ends on the same page as path #1 and makes the same data-changing steps on the way."


def test_the_same_steps_with_other_data_and_an_unknown_reason():
    a = step("About", "home", "about")
    flows = [flow(1, [a]),
             flow(2, [a], FlowStatus.DUPLICATE, "Same normalized action sequence as flow #1 (structural dedup)", of=1),
             flow(3, [a], FlowStatus.DUPLICATE, "something a continuation said", of=1)]
    html = render_html(run_of(flows))
    assert reason(html, 2) == "Takes the same steps as path #1, with other data."
    assert reason(html, 3) == "something a continuation said"


def test_a_report_with_no_server_behind_it_has_no_buttons():
    run = run_of([flow(1, [step("About", "home", "about")])])
    html = render_html(run)
    assert "<button" not in html and "<script" not in html and "<input" not in html
    assert "Test a parameter combination" not in html
    assert "Test a parameter combination" in render_html(run, run_id="x")


def test_a_page_already_shown_is_not_named_again_when_it_comes_back_in_another_state():
    a = step("About", "home", "about")
    run = run_of([flow(1, [a]), flow(2, [step("Open menu", "home", "menu")], FlowStatus.DUPLICATE, CONVERGED, of=1)])
    run.states["menu"] = StateNode(fingerprint="menu", url_pattern=BASE + "about", raw_url=BASE + "about", title="")
    assert "First seen" not in reason(render_html(run), 2)


def numbers(html):
    return [int(n) for n in re.findall(r'<span class="flow-id"[^>]*>#(\d+)</span>', html)]


def mixed_run():
    a, b, c = step("About", "home", "about"), step("How", "home", "how"), step("Back", "about", "home")
    same = "State convergence: reaches the exact same application state as flow #"
    return run_of([
        flow(1, [a, c, a], FlowStatus.DUPLICATE, same + "5", of=5),       # walked before the path it repeats
        flow(2, [b], FlowStatus.BLOCKED, "Terminated: the action raised an error"),
        flow(3, [b, c, b], FlowStatus.DUPLICATE, same + "4", of=4),
        flow(4, [b]),
        flow(5, [a]),
        flow(6, [b, c], FlowStatus.DUPLICATE, same + "3", of=3),          # a chain: it ends at path 4
        flow(7, [a], FlowStatus.DUPLICATE, "something a continuation said"),            # names no path
    ])


def test_main_paths_come_first_numbered_from_one_with_the_other_ways_folded_under_each():
    html = render_html(mixed_run())
    body = html[html.index("<h2>Flows</h2>"):html.index("<h2>Safety register</h2>")]
    assert numbers(body) == [1, 4, 5, 2, 6, 3, 7], numbers(body)
    first = body[:body.index("#2</span>")]
    assert "Other ways to the same page (2)" in first and first.count("Main path</span>") == 1
    second = body[body.index("#2</span>"):body.index("#3</span>")]
    assert "Other ways to the same page (1)" in second
    assert "Other paths with the same result (1)" in body and body.index("Blocked</span>") > body.index("#6</span>")
    assert 'title="Path 4 in the run data">#1<' in body and 'title="Path 5 in the run data">#2<' in body
    assert reason(html, 4).startswith("Ends on the same page as path #1")
    assert "path #4" in reason(html, 5)                      # the chain's next link, by its new number
    assert not re.search(r"<details[^>]*open", body)


def test_every_part_of_the_report_names_a_path_by_the_same_number():
    from flowscout.models import ChangeEvent, Checkpoint, FlowCoverage, GapAnalysis, TcmsCoverage
    from flowscout.report import _numbered
    run = mixed_run()
    run.flows[1].origin_note, run.flows[1].similar_note = "Resumed from flow #5", "90% similar to flow #4"
    run.flows[1].resumable = True
    run.checkpoints = [Checkpoint(kind="error", flow_id=5, state_fp=None, message="flow #5 failed", detail="")]
    run.production_heat = {"flows": [{"flow_id": 5, "rank": None}, {"flow_id": 4, "rank": None}],
                           "steps": [{"flows": [5, 4]}]}
    gap = GapAnalysis(tcms_source="t", threshold=0.7, status="ok",
                      flow_coverage=[FlowCoverage(flow_id=5, status="gap", matched_tcms_id=None,
                                                  matched_tcms_title=None, score=0.0)],
                      tcms_coverage=[TcmsCoverage(tcms_id="T", tcms_title="t", status="covered", matched_flow_id=4,
                                                  score=1.0)])
    changes = ChangeReport(project="t", baseline=False, events=[ChangeEvent(identity="i", kind="new", flow_id=5)])
    shown, gap2, changes2 = _numbered(run, gap, changes)
    assert (shown.flows[1].origin_note, shown.flows[1].similar_note) == ("Resumed from flow #2", "90% similar to flow #1")
    assert (shown.checkpoints[0].flow_id, shown.checkpoints[0].message) == (2, "flow #2 failed")
    assert shown.production_heat == {"flows": [{"flow_id": 1, "rank": None}, {"flow_id": 2, "rank": None}],
                                     "steps": [{"flows": [1, 2]}]}
    assert (gap2.flow_coverage[0].flow_id, gap2.tcms_coverage[0].matched_flow_id) == (2, 1)
    assert changes2.events[0].flow_id == 2
    assert (run.flows[1].id, gap.flow_coverage[0].flow_id, changes.events[0].flow_id,
            run.production_heat["steps"][0]["flows"]) == (2, 5, 5, [5, 4])
    run.production_heat = None
    html = render_html(run, run_id="r1")
    assert "flowscoutResume('r1', 2, this, " in html                  # the server knows the path by its data number
