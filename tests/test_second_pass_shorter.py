"""The second pass on pages the walk first found at max_depth: each never-tried control is tried once by a shorter
known route, and only if the page at its end is the one the control was seen on (Dec 2026)."""
import json
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout import cli, crawler
from flowscout.crawler import _Elsewhere, _shorter_routes, crawl
from flowscout import testcase_draft
from flowscout.models import SHORTER_ROUTE_NOTE, Checkpoint, FlowStatus, Risk, RunResult
from flowscout.semantic_dedup import _apply_state_convergence
from flowscout.project_state import observations, representatives
from flowscout.shared_steps import split_flows
from flowscout.report import render_html
from flowscout.unreached import never_pressed

from tests.test_second_pass_rules import _candidate, _node, _pass, _reasons, _result, _step, _walked


class _Shop(BaseHTTPRequestHandler):
    """`/add` and `/quick` put an item in the basket (a cookie) and lead to the product page; the basket page offers
    "Place order" only when something is in it."""
    home: str = ""
    hits: Counter = Counter()

    def _page(self, body):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(f"<!doctype html><title>shop</title>{body}".encode())

    def do_GET(self):
        path = self.path.split("?")[0]
        type(self).hits[path] += 1
        if path in ("/add", "/quick"):
            self.send_response(303)
            self.send_header("Set-Cookie", "item=1; Path=/")
            self.send_header("Location", "/product")
            self.end_headers()
            return
        filled = "item=1" in (self.headers.get("Cookie") or "")
        self._page({"/": '<a href="/home">Enter</a>',
                    "/home": type(self).home,
                    "/shop": '<a href="/add">Add item</a>',
                    "/product": '<a href="/basket">View basket</a>',
                    "/basket": ('<form method="post" action="/done"><button>Place order</button></form>' if filled
                                else '<p>empty</p><a href="/">Start again</a>'),
                    }.get(path, "<p>end</p>"))

    def do_POST(self):
        type(self).hits["POST " + self.path] += 1
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self._page("<h1>Thank you</h1>")

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module", autouse=True)
def chromium():
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright
    try:
        with sync_playwright() as pw:
            pw.chromium.launch().close()
    except Exception:
        pytest.skip("Playwright Chromium is not available")


@pytest.fixture
def shop():
    _Shop.hits = Counter()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Shop)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/"
    server.shutdown()


def _config(url, second_pass=True):
    return {"project": "shorter", "start_url": url, "allowed_domains": ["127.0.0.1"], "allow_mutating": True,
            "limits": {"max_depth": 4, "max_breadth_per_state": 6, "max_states": 40, "max_flows": 80,
                       "action_timeout_ms": 2000, "second_pass": second_pass}}


def _names(flow):
    # "Enter" is the start page: what a start page offers is all pressed before any of it is walked further, and these
    # sites are about a walk that goes down one branch before the next.
    return [t.action_label.split('"')[1] for t in flow.transitions if t.action_label != 'Open "Enter"']


def _orders(run):
    return [f for f in run.flows if "Place order" in _names(f)]


HOME_EMPTY_ONLY = '<a href="/shop">Shop</a> <a href="/product">Browse</a>'
HOME_WITH_QUICK = HOME_EMPTY_ONLY + ' <a href="/quick">Quick add</a>'


def test_an_empty_basket_instead_of_a_filled_one_presses_nothing_and_says_why(shop):
    _Shop.home = HOME_EMPTY_ONLY
    run = crawl(_config(shop))
    assert _Shop.hits["POST /done"] == 0 and not _orders(run)
    (left,) = [s for s in run.second_pass["left"] if "Place order" in s["label"]]
    assert left["reason"] == ("depth: the page is at max_depth, and 1 shorter route(s) arrived at a different page "
                              "state: nothing was pressed")
    assert (run.second_pass["shorter"]["tried"], run.second_pass["shorter"]["elsewhere"]) == (0, 1)
    assert [e["limits"] for e in never_pressed(run)] == [["max_depth"]]          # still named at the top
    assert "arrived at a different page state" in render_html(run)


def test_the_next_route_is_tried_and_the_flow_keeps_the_path_walked(shop):
    _Shop.home = HOME_WITH_QUICK
    run = crawl(_config(shop))
    (flow,) = _orders(run)
    assert _names(flow) == ["Quick add", "View basket", "Place order"] and _Shop.hits["POST /done"] == 1
    assert flow.status == FlowStatus.UNIQUE
    assert flow.origin_note == crawler.SHORTER_ROUTE_NOTE == flow.dedup_reason
    assert flow.transitions[-1].outcome == "ok" and flow.end_state_fp in run.states
    figures = run.second_pass["shorter"]
    assert (figures["tried"], figures["elsewhere"], figures["new_states"]) == (1, 0, 1) and figures["ms"] > 0
    assert not [s for s in run.skipped_candidates if "Place order" in s["label"]]
    assert never_pressed(run) == []
    html = render_html(run)
    assert "reached by a shorter path" in html and "by a shorter path and did not press 0" in html


def test_the_walk_is_the_same_and_the_new_flows_are_only_added(shop):
    _Shop.home = HOME_WITH_QUICK
    off, on = crawl(_config(shop, second_pass=False)), crawl(_config(shop))
    seen = lambda run: [(f.id, f.status, f.action_sequence()) for f in run.flows]
    assert seen(on)[:len(off.flows)] == seen(off) and len(on.flows) > len(off.flows)
    assert not _orders(off) and "shorter" not in (off.second_pass or {})
    before = {o.identity: o.steps for o in observations(off)}
    after = {o.identity: o.steps for o in observations(on)}
    assert all(after[identity] == steps for identity, steps in before.items()) and len(after) > len(before)


def test_the_console_says_what_it_did(shop, tmp_path, capsys):
    _Shop.home = HOME_WITH_QUICK
    path = tmp_path / "c.json"
    path.write_text(json.dumps(_config(shop)), encoding="utf-8")
    cli.main(["crawl", "--config", str(path), "--out", str(tmp_path / "out"), "--no-state"])
    err = capsys.readouterr().err
    assert ("second pass, pages at max_depth: 1 control(s) clicked by a shorter path, 0 not pressed because the path "
            "led to another page state, 1 new state(s)") in err
    saved = json.loads((tmp_path / "out" / "flows.json").read_text(encoding="utf-8"))
    assert RunResult.from_json(saved).second_pass == saved["second_pass"] and "depth_controls" not in saved


# ------------------------------------------------------------------------------------------- rules, without a browser

def _flow(number, steps, persona="default"):
    from flowscout.models import Flow
    return Flow(id=number, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=steps,
                end_state_fp=steps[-1].to_fp, persona=persona)


def _routes(flows, max_depth=4, **kw):
    run = RunResult(project="p", start_url="http://h/", config={})
    run.flows = flows
    return [[t.action_norm_signature for t in r] for r in _shorter_routes(run, "default", "T", max_depth, **kw)]


def test_routes_are_shorter_than_max_depth_shortest_first_and_at_most_three():
    long = [_step("a", "R", "A"), _step("b", "A", "B"), _step("c", "B", "T")]
    flows = [_flow(1, long), _flow(2, [_step("d", "R", "T")]),
             _flow(3, [_step("e", "R", "E"), _step("f", "E", "T")]),
             _flow(4, [_step("g", "R", "G"), _step("h", "G", "T")])]
    assert _routes(flows) == [["d"], ["e", "f"], ["g", "h"]]
    assert _routes(flows, limit=4)[3] == ["a", "b", "c"]
    assert _routes([flows[0]], max_depth=3) == []


def test_a_route_joins_steps_of_different_flows_and_starts_only_where_a_flow_starts():
    flows = [_flow(1, [_step("a", "R", "A"), _step("x", "A", "X"), _step("t", "X", "T")]),
             _flow(2, [_step("short", "R", "X")])]
    assert _routes(flows) == [["short", "t"], ["a", "x", "t"]]
    assert _routes([flows[0]], max_depth=3) == []          # "x"->"t" alone is no route: no flow starts at X


def test_a_step_that_failed_and_another_persona_make_no_route():
    failed = _step("a", "R", "A")
    failed.outcome = "error"
    assert _routes([_flow(1, [failed, _step("t", "A", "T")])]) == []
    assert _routes([_flow(1, [_step("t", "R", "T")], persona="other")]) == []


def _deep(candidates, **more):
    """A walk that found "page" two steps in (a, b) with max_depth 2, and also reaches it by one step, "c"."""
    run = _walked(candidates)
    run.states = {"home": _node("home", []), "mid": _node("mid", [], discovered_by_flow=1),
                  "page": _node("page", candidates, discovered_by_flow=1, **more)}
    run.flows = [_flow(1, [_step("a", "home", "mid"), _step("b", "mid", "page")]),
                 _flow(2, [_step("c", "home", "page")])]
    run.cut_controls, run.depth_controls = {}, {"page": list(range(len(candidates)))}
    return run


def test_a_control_of_a_deep_page_is_tried_by_the_shorter_route(monkeypatch):
    run = _deep([_candidate("more")])
    run.skipped_candidates = [{"state_fp": "page", "label": 'Open "more"', "reason": reason}
                              for reason in ("max_depth limit reached", "breadth limit exceeded", "other")]
    assert _pass(run, monkeypatch, lambda *a: _result("new"), max_depth=2) == [["c", "more"]]
    assert [s["reason"] for s in run.skipped_candidates] == ["other"]
    assert run.second_pass["shorter"]["tried"] == 1 and run.second_pass["taken"] == 0


def test_the_replay_is_asked_to_arrive_at_the_page(monkeypatch):
    run, asked = _deep([_candidate("more")]), []

    def replay(browser, config, path, run_, credentials, arrive_at=None, no_credentials=None):
        asked.append(arrive_at)
        return _result("new")

    monkeypatch.setattr(crawler, "_run_path", replay)
    crawler._second_pass(None, {}, run, {}, "default", [3], {}, 2, 50, 50, 2, True, 0, 0)
    assert asked == ["page"]


def test_without_a_shorter_route_the_page_stays_at_max_depth(monkeypatch):
    run = _deep([_candidate("more")])
    run.flows.pop()
    assert _pass(run, monkeypatch, lambda *a: _result("x"), max_depth=2) == []
    assert _reasons(run) == ["depth: the page is at max_depth"]


def test_a_breadth_cut_control_of_a_deep_page_goes_the_shorter_way_too(monkeypatch):
    run = _deep([_candidate("more")])
    run.cut_controls, run.depth_controls = run.depth_controls, {}
    assert _pass(run, monkeypatch, lambda *a: _result("new"), max_depth=2) == [["c", "more"]]
    assert run.second_pass["left"] == []


def test_a_page_above_max_depth_that_offers_it_too_comes_first(monkeypatch):
    run = _deep([_candidate("more")])
    run.cut_controls = {"page": [0], "home": [0]}
    run.states["home"] = _node("home", [_candidate("more")])
    assert _pass(run, monkeypatch, lambda *a: _result("new"), max_depth=2) == [["more"]]
    assert "shorter" in run.second_pass and run.second_pass["shorter"]["tried"] == 0


def test_the_repeat_cap_and_the_budgets_hold_on_the_shorter_route(monkeypatch):
    run = _deep([_candidate("c")])
    assert _pass(run, monkeypatch, lambda *a: _result("x"), max_depth=2, max_action_repeat=1) == []
    assert _reasons(run) == ["repeat cap (max_action_repeat=1)"]
    for limit in ("max_flows", "max_states"):
        run = _deep([_candidate("more")])
        assert _pass(run, monkeypatch, lambda *a: _result("x"), max_depth=2, **{limit: 0}) == []
        assert _reasons(run) == [f"budget: {limit}"]


def _two_routes():
    run = _deep([_candidate("more")])
    run.flows.append(_flow(3, [_step("d", "home", "page")]))
    return run


def _failing(run_, where):
    run_.checkpoints.append(Checkpoint(kind="error", flow_id=None, state_fp=None,
                                       message=f"Action 'x' raised an error ({where})", detail="boom"))


def test_a_route_that_no_longer_works_gives_way_to_the_next(monkeypatch):
    def answer(path, run_):
        if path[0].action_norm_signature == "c":
            return _failing(run_, "replay step 1/2")
        return _result("new")

    run = _two_routes()
    assert _pass(run, monkeypatch, answer, max_depth=2) == [["c", "more"], ["d", "more"]]
    assert run.flows[-1].action_sequence() == ["d", "more"] and run.second_pass["left"] == []


def test_routes_that_all_fail_say_so_and_one_that_went_elsewhere_is_named(monkeypatch):
    run = _two_routes()
    _pass(run, monkeypatch, lambda path, run_: _failing(run_, "replay step 1/2"), max_depth=2)
    assert _reasons(run) == ["depth: the page is at max_depth, and no shorter route could be walked again"]
    run = _two_routes()
    _pass(run, monkeypatch, lambda path, run_: _Elsewhere("x") if path[0].action_norm_signature == "c"
          else _failing(run_, "replay step 1/2"), max_depth=2)
    assert _reasons(run) == ["depth: the page is at max_depth, and 1 shorter route(s) arrived at a different page "
                             "state: nothing was pressed"]


def test_a_click_that_fails_after_arrival_is_a_blocked_flow_and_no_other_route_clicks_it_again(monkeypatch):
    run = _two_routes()
    calls = _pass(run, monkeypatch, lambda path, run_: _failing(run_, "final step"), max_depth=2)
    assert calls == [["c", "more"]]
    flow = run.flows[-1]
    assert (flow.status, flow.origin_note) == (FlowStatus.BLOCKED, crawler.SHORTER_ROUTE_NOTE)


def test_a_page_that_cannot_be_read_before_the_click_is_not_clicked(shop, monkeypatch):
    _Shop.home = HOME_WITH_QUICK
    real = crawler._discover_state

    def unreadable(page, *a, **kw):
        if page.url.endswith("/basket") and reading_before["on"]:
            raise RuntimeError("gone")
        return real(page, *a, **kw)

    reading_before = {"on": False}
    real_pass = crawler._second_pass

    def watched(*a, **kw):
        reading_before["on"] = True
        return real_pass(*a, **kw)

    monkeypatch.setattr(crawler, "_discover_state", unreadable)
    monkeypatch.setattr(crawler, "_second_pass", watched)
    run = crawl(_config(shop))
    assert _Shop.hits["POST /done"] == 0
    assert "shorter" in run.second_pass, [(c.message, c.detail[:300]) for c in run.checkpoints]      # why it had none
    assert run.second_pass["shorter"]["elsewhere"] == 1


def test_another_page_offering_the_control_gets_its_turn_and_only_a_control_no_page_got_is_listed(monkeypatch):
    def two_pages():
        run = _deep([_candidate("more")])
        run.states["twin"] = _node("twin", [_candidate("more")], discovered_by_flow=1)
        run.flows[0].transitions.append(_step("x", "page", "twin"))
        run.flows.append(_flow(3, [_step("d", "home", "twin")]))
        run.depth_controls["twin"] = [0]
        return run

    run = two_pages()
    answer = lambda path, run_: _Elsewhere("z") if path[0].action_norm_signature == "c" else _result("new")
    assert _pass(run, monkeypatch, answer, max_depth=2) == [["c", "more"], ["d", "more"]]
    assert run.second_pass["left"] == [] and run.second_pass["shorter"]["elsewhere"] == 0
    run = two_pages()
    _pass(run, monkeypatch, lambda *a: _Elsewhere("z"), max_depth=2)
    assert [(s["state_fp"], "arrived at a different" in s["reason"]) for s in run.second_pass["left"]] == [("page", True)]
    assert run.second_pass["shorter"]["elsewhere"] == 1
    run = two_pages()
    run.flows = run.flows[:1] + run.flows[2:]                  # no route to "page" any more
    assert _pass(run, monkeypatch, lambda *a: _result("new"), max_depth=2) == [["d", "more"]]
    assert run.second_pass["left"] == []


def _twins():
    """Two pages at max_depth 2 offer "more": "page" first, then "twin", each also one step from home."""
    run = _deep([_candidate("more")])
    run.states["twin"] = _node("twin", [_candidate("more")], discovered_by_flow=1)
    run.flows[0].transitions.append(_step("x", "page", "twin"))
    run.flows.append(_flow(3, [_step("d", "home", "twin")]))
    run.depth_controls["twin"] = [0]
    return run


def test_the_reason_listed_is_the_route_that_went_elsewhere_over_a_page_with_no_route(monkeypatch):
    run = _twins()
    del run.flows[1]                                           # no route to "page", one to "twin"
    _pass(run, monkeypatch, lambda *a: _Elsewhere("z"), max_depth=2)
    assert [(s["state_fp"], "arrived at a different" in s["reason"]) for s in run.second_pass["left"]] == [("twin", True)]
    assert run.second_pass["shorter"]["elsewhere"] == 1


def test_a_control_with_no_route_is_not_counted_as_gone_elsewhere(monkeypatch):
    run = _deep([_candidate("more")])
    run.flows.pop()
    _pass(run, monkeypatch, lambda *a: _result("x"), max_depth=2)
    assert run.second_pass["shorter"]["elsewhere"] == 0 and len(run.second_pass["left"]) == 1


def test_a_final_reason_from_a_later_page_replaces_the_earlier_miss(monkeypatch):
    run = _twins()
    del run.flows[1]
    run.states["twin"].external_domain = "pay.example"
    _pass(run, monkeypatch, lambda *a: _result("x"), max_depth=2)
    assert _reasons(run) == ["third-party page: left to the excursion rules"]


def test_a_graph_full_of_loops_does_not_blow_up_the_route_search():
    loops = [_flow(1, [_step("a", "R", "R"), _step("b", "R", "R")]), _flow(2, [_step("b", "R", "R")])]
    began = time.monotonic()
    assert _routes(loops, max_depth=22) == []
    assert time.monotonic() - began < 2                        # without the bound per state: 2**21 routes


def test_a_second_persona_is_not_handed_the_pages_the_first_stopped_at(shop):
    _Shop.home = '<a href="/shop">Shop</a>'
    config = {**_config(shop), "personas": [{"name": "one", "guest": True}, {"name": "two", "guest": True}]}
    config["limits"] = {**config["limits"], "max_depth": 2}
    run = crawl(config)
    assert [s["label"] for s in run.second_pass["left"]] == ['Open "Add item"']


def test_the_step_before_the_last_waits_for_its_requests_as_a_final_step_does(shop, monkeypatch):
    _Shop.home = HOME_WITH_QUICK
    real, recorded, asked = crawler.perform_action, [], {"on": False}
    real_run = crawler._run_path

    def act(page, meta, *a, **kw):
        if asked["on"]:
            recorded.append((meta.get("text"), kw.get("api_recorder") is not None))
        return real(page, meta, *a, **kw)

    def replay(*a, **kw):
        asked["on"] = kw.get("arrive_at") is not None
        try:
            return real_run(*a, **kw)
        finally:
            asked["on"] = False

    monkeypatch.setattr(crawler, "perform_action", act)
    monkeypatch.setattr(crawler, "_run_path", replay)
    run = crawl(_config(shop))
    assert recorded[-3:] == [("Quick add", False), ("View basket", True), ("Place order", True)], (
        run.run_status, run.second_pass, [(c.message, c.detail) for c in run.checkpoints], run.failed_steps,
        [(f.status.value, _names(f)) for f in run.flows])


# ------------------------------------------------------------------- a flow found by a shorter path stands for nothing
#                                                                     that another flow can stand for

def _late(number, steps, **kw):
    flow = _flow(number, steps, **kw)
    flow.origin_note = SHORTER_ROUTE_NOTE
    return flow


def _end_run(flows):
    run = RunResult(project="p", start_url="http://h/", config={})
    run.states = {"home": _node("home", []), "end": _node("end", [])}
    run.flows = flows
    return run


LONG = [("a", "home", "m"), ("b", "m", "n"), ("c", "n", "end")]
SHORT = [("d", "home", "end")]


def _steps(spec):
    return [_step(*s) for s in spec]


@pytest.mark.parametrize("late_first", [False, True])
def test_state_convergence_never_demotes_a_flow_of_the_walk_for_a_shorter_path_one(late_first):
    flows = [_late(2, _steps(SHORT)), _flow(1, _steps(LONG))]
    run = _end_run(flows if late_first else flows[::-1])
    assert _apply_state_convergence(run) == 1
    status = {f.id: f.status for f in run.flows}
    assert status == {1: FlowStatus.UNIQUE, 2: FlowStatus.DUPLICATE}


def test_among_flows_of_the_walk_the_shortest_still_wins():
    run = _end_run([_flow(1, _steps(LONG)), _flow(2, _steps(SHORT))])
    _apply_state_convergence(run)
    assert [f.status for f in run.flows] == [FlowStatus.DUPLICATE, FlowStatus.UNIQUE]


def test_the_baseline_record_stays_with_the_flow_of_the_walk():
    walk, late = _flow(1, _steps(LONG)), _late(2, _steps(SHORT))
    both = representatives(observations(_end_run([walk, late])))
    assert [o.flow_id for o in both] == [1]
    assert [o.flow_id for o in representatives(observations(_end_run([late])))] == [2]


def test_a_draft_stays_the_one_of_the_walk():
    walk, late = _flow(1, _steps(LONG)), _late(2, _steps(SHORT))
    run = _end_run([walk, late])
    _, splits = split_flows(run.flows)
    for s in splits:
        s.test_worthy, s.prefix, s.remainder = True, [], list(s.flow.transitions)
    (case,) = testcase_draft.build_drafts(splits, run, {"flows": {}, "stitched": []})
    assert case.flow_id == 1 and case.flow_ids == [1, 2]


def test_of_two_equally_short_flows_the_earlier_one_stays_as_before():
    run = _end_run([_flow(1, _steps(SHORT)), _flow(2, _steps([("e", "home", "end")]))])
    _apply_state_convergence(run)
    assert [f.status for f in run.flows] == [FlowStatus.UNIQUE, FlowStatus.DUPLICATE]
