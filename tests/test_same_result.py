"""Two paths to one page are "same result" only when they did the same on the way: the steps that change data or choose,
and those that sent data or tried to, in order and with repeats. The identity stays on the set of them."""
import pytest

from flowscout import change_detection, project_state
from flowscout.crawler import crawl
from flowscout.identity import doing_sequence, flow_identity
from flowscout.models import Flow, FlowStatus, Risk, RunResult, StateNode, Transition
from flowscout.report import _same_result_reason
from flowscout.semantic_dedup import apply_semantic_dedup
from flowscout.step_effect import SubmitWatch

from tests.test_repeats import serving


@pytest.fixture(autouse=True)
def own_folder(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def step(name, risk=Risk.SAFE, **more):
    return Transition(from_fp="start", to_fp="end", action_label=name, action_norm_signature=name, risk=risk, **more)


def add(name="add"):
    return step(name, Risk.MUTATING)


def run_of(*paths):
    """One run whose paths all end on the same page."""
    run = RunResult(project="p", start_url="http://a/", config={"semantic_dedup": {"enabled": True}})
    for fp in ("start", "end"):
        run.states[fp] = StateNode(fingerprint=fp, url_pattern=f"http://a/{fp}", raw_url=f"http://a/{fp}", title=fp,
                                   candidates=[])
    for n, steps in enumerate(paths, 1):
        run.flows.append(Flow(id=n, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="",
                              transitions=list(steps), end_state_fp="end"))
    return run


def statuses(*paths):
    run = run_of(*paths)
    apply_semantic_dedup(run)
    return [f.status.value for f in run.flows]


MERGED, BOTH = ["unique", "duplicate"], ["unique", "unique"]


def test_a_step_repeated_is_not_the_same_result():
    assert statuses([add()], [step("menu"), add(), add()]) == BOTH


def test_another_order_is_not_the_same_result():
    assert statuses([add("a"), add("b")], [add("b"), add("a")]) == BOTH


def test_the_same_steps_by_another_way_stay_the_same_result():
    assert statuses([add()], [step("menu"), add()]) == MERGED
    assert statuses([step("home")], [step("menu"), step("home")]) == MERGED          # nothing changed on either


def test_a_choice_counts_and_so_does_a_step_that_sent_data():
    assert statuses([step("x")], [step("pick", is_choice=True)]) == BOTH
    assert statuses([step("x")], [step("details", sent_data=True)]) == BOTH
    assert statuses([step("details", sent_data=True)], [step("menu"), step("details", sent_data=True)]) == MERGED
    assert doing_sequence(run_of([step("x"), add(), step("y", sent_data=True), add()]).flows[0]) == ("add", "y", "add")


def test_the_report_says_what_the_two_did():
    run = run_of([step("details", sent_data=True)], [step("menu"), step("details", sent_data=True)])
    apply_semantic_dedup(run)
    by_id = {f.id: f for f in run.flows}
    assert "same data-changing steps" in _same_result_reason(by_id[2], run, by_id)


def test_two_main_paths_of_one_identity_are_one_record_and_equal_runs_show_nothing():
    def once():
        run = run_of([add()], [add(), add()])
        apply_semantic_dedup(run)
        return run

    first = once()
    assert [f.status for f in first.flows] == [FlowStatus.UNIQUE] * 2
    assert len({flow_identity(f, first.states) for f in first.flows}) == 1
    project_state.record_run(first, "r1")
    assert len(project_state.load("p").flows) == 1          # one record per identity, as before: the shorter path's
    again = change_detection.detect_changes(once()).summary()
    assert (again["new"], again["changed"], again["missing"]) == (0, 0, 0)


def test_the_mark_is_written_only_where_something_was_sent():
    run = run_of([step("menu"), step("details", sent_data=True)])
    written = run.to_json()["flows"][0]["transitions"]
    assert "sent_data" not in written[0] and written[1]["sent_data"] is True
    again = RunResult.from_json(run.to_json()).flows[0].transitions
    assert [t.sent_data for t in again] == [False, True]


class Sent:
    def __init__(self, method="POST", url="http://a/api/items", kind="fetch"):
        self.method, self.url, self.resource_type, self.post_data = method, url, kind, None
        self.headers = {}


@pytest.mark.parametrize("request_, background, counts", [
    (Sent(), None, True),
    (Sent(), lambda *a: True, False),                      # sent by the page without a press too
    (Sent("GET"), None, False),
    (Sent(url="http://other.example/collect"), None, False),
])
def test_what_is_counted_as_data_sent(request_, background, counts):
    watch = SubmitWatch({"allowed_domains": ["a"]}, background)
    watch.on_request(request_)
    assert bool(watch.effect.data) is counts


QUIET_SENDER = """<html><body><a href="#" onclick="fetch('/log', {method: 'POST'}); return false">Details</a>
<a href="#" onclick="return false">Nothing</a></body></html>"""


@pytest.mark.parametrize("allow", [True, False])
def test_a_crawl_marks_the_step_that_sent_or_tried_to_send(allow):
    with serving({"/": QUIET_SENDER}) as host:
        run = crawl({"project": "sender", "start_url": f"http://{host}/", "allowed_domains": [host],
                     "allow_mutating": allow})
    marked = {t.action_label: t.sent_data for f in run.flows for t in f.transitions}
    assert marked == {'Open "Details"': True, 'Open "Nothing"': False}
    ends = {f.transitions[-1].action_label: f.status for f in run.flows}
    assert ends['Open "Details"'] == FlowStatus.UNIQUE
