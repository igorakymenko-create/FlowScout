"""The rules of the second pass that a small site does not show by itself: a third-party page, the repeat cap, a
page with no recorded way to it, another locale, a CAPTCHA, a duplicate, link clusters, two personas. No
browser: the replay is replaced."""
import json

import pytest

from flowscout import crawler
from flowscout.crawler import PathResult, _order_for, _second_pass, crawl
from flowscout.models import (Checkpoint, ElementCandidate, Flow, FlowStatus, Risk, RunResult, StateNode,
                              Transition)


def _candidate(name, signature=None, risk=Risk.SAFE):
    return ElementCandidate(signature=name, selector=json.dumps({"tag": "a", "text": name, "href": f"/{name}"}), label=name,
                            norm_signature=signature or name, risk=risk, risk_reason="")


def _node(fp, candidates, **more):
    return StateNode(fingerprint=fp, url_pattern=f"http://h/{fp}", raw_url=f"http://h/{fp}", title=fp,
                     candidates=candidates, **more)


def _result(fp, **more):
    values = dict(fp=fp, url_pattern=f"http://h/{fp}", raw_url=f"http://h/{fp}", title=fp, candidates=[],
                  fill_summary=None, unclassified=[], disabled=[], choice_state={}, response_status=None,
                  dialog_message="", opened_new_page=None, validation_errors="", captcha_detected="",
                  external_domain="")
    return PathResult(**{**values, **more})


def _step(signature, from_fp, to_fp):
    return Transition(from_fp=from_fp, to_fp=to_fp, action_label=f'Open "{signature}"',
                      action_norm_signature=signature, risk=Risk.SAFE,
                      replay_meta=json.dumps({"tag": "a", "text": signature, "href": f"/{signature}"}))


class _Locales:
    primary, leaked = "en", 0

    def locale_of(self, url):
        return "ru" if url.endswith("/ru") else "en"


def _walked(candidates, **node):
    """A run whose walk went home -> page by "go", with `candidates` cut on the page."""
    run = RunResult(project="p", start_url="http://h/", config={})
    run.states = {"home": _node("home", []), "page": _node("page", candidates, discovered_by_flow=1, **node)}
    run.flows = [Flow(id=1, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="",
                      transitions=[_step("go", "home", "page")], end_state_fp="page")]
    run.cut_controls = {"page": list(range(len(candidates)))}
    return run


def _pass(run, monkeypatch, answer, **limits):
    calls = []

    def replay(browser, config, path, run_, credentials, **kw):
        calls.append([t.action_norm_signature for t in path])
        return answer(path, run_)

    monkeypatch.setattr(crawler, "_run_path", replay)
    budget = dict(max_depth=5, max_states=50, max_flows=50, max_action_repeat=2, allow_mutating=True)
    budget.update(limits)
    _second_pass(None, {}, run, {}, "default", [2], {("go",): 1}, states_before=0, flows_before=0, **budget)
    return calls


def _reasons(run):
    return [s["reason"] for s in run.second_pass["left"]]


def test_a_third_party_page_is_left_alone(monkeypatch):
    run = _walked([_candidate("pay")], external_domain="pay.example")
    assert _pass(run, monkeypatch, lambda *a: _result("x")) == []
    assert _reasons(run) == ["third-party page: left to the excursion rules"]


def test_the_repeat_cap_holds(monkeypatch):
    run = _walked([_candidate("go")])
    assert _pass(run, monkeypatch, lambda *a: _result("x"), max_action_repeat=1) == []
    assert _reasons(run) == ["repeat cap (max_action_repeat=1)"]


def test_a_page_with_no_recorded_way_to_it_is_listed(monkeypatch):
    run = _walked([_candidate("more")])
    run.states["page"].discovered_by_flow = 99
    assert _pass(run, monkeypatch, lambda *a: _result("x")) == []
    assert _reasons(run) == ["no way to the page is recorded"]


def test_it_replays_the_way_to_the_page_and_keeps_the_page_it_reaches(monkeypatch):
    run = _walked([_candidate("more")])
    calls = _pass(run, monkeypatch, lambda *a: _result("new"))
    assert calls == [["go", "more"]]
    flow = run.flows[-1]
    assert (flow.id, flow.status, flow.end_state_fp) == (2, FlowStatus.UNIQUE, "new")
    assert run.states["new"].discovered_by_flow == 2 and flow.transitions[-1].outcome == "ok"


def test_the_same_steps_again_are_a_duplicate(monkeypatch):
    run = _walked([_candidate("more", "twin"), _candidate("other", "twin2")])
    run.flows.append(Flow(id=7, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=[],
                          end_state_fp="home"))
    seen = {("go",): 1, ("go", "twin"): 7}
    monkeypatch.setattr(crawler, "_run_path", lambda *a, **k: _result("new"))
    _second_pass(None, {}, run, {}, "default", [8], seen, 5, 50, 50, 2, True, 0, 0)
    assert [(f.status, f.duplicate_of) for f in run.flows[-2:]] == [(FlowStatus.DUPLICATE, 7), (FlowStatus.UNIQUE, None)]


def test_another_locale_is_not_followed(monkeypatch):
    run = _walked([_candidate("more")])
    run.locale_watch = _Locales()
    _pass(run, monkeypatch, lambda *a: _result("ru"))
    assert run.flows[-1].status == FlowStatus.BLOCKED and run.locale_watch.leaked == 1
    assert _reasons(run) == ["out of locale: it led to ru"] and "ru" not in run.states


def test_a_captcha_blocks_the_flow(monkeypatch):
    run = _walked([_candidate("more")])
    _pass(run, monkeypatch, lambda *a: _result("new", captcha_detected="recaptcha"))
    assert run.flows[-1].status == FlowStatus.BLOCKED and run.flows[-1].transitions[-1].outcome == "blocked"


@pytest.mark.parametrize("message, detail, reason", [
    ("Action 'x' raised an error (replay step 1/2)", "boom", "the page could not be reached again"),
    ("Action 'x' raised an error (final step)", "[the element recorded when ...]\nTimeout", "no longer on the page"),
    ("Action 'x' raised an error (final step)", "not found: no a showing 'more'\n...", "no longer on the page"),
])
def test_why_a_replay_did_not_click(monkeypatch, message, detail, reason):
    run = _walked([_candidate("more")])

    def failing(path, run_):
        run_.checkpoints.append(Checkpoint(kind="error", flow_id=None, state_fp="page", message=message, detail=detail))

    _pass(run, monkeypatch, failing)
    assert _reasons(run) == [reason] and len(run.flows) == 1 and run.second_pass["taken"] == 0


def test_a_collapsed_link_cluster_is_not_what_the_breadth_limit_cut(monkeypatch):
    run = RunResult(project="p", start_url="http://h/", config={})
    node = _node("s", [_candidate(n) for n in ("a", "b", "c", "d")])
    run.states = {"s": node}
    monkeypatch.setattr(crawler, "cluster_tail", lambda candidates, config: {3})
    assert _order_for(node, 2, run, set()) == [0, 1]
    assert run.cut_controls == {"s": [2]}


PAGES = {"/": '<a href="/a">Alpha</a>', "/a": '<a href="/one">One</a> <a href="/two">Two</a>'}


def test_a_persona_does_not_take_over_what_was_cut_for_another():
    """The second persona meets /a as a page already known and does not expand it: nothing was cut for it there."""
    pytest.importorskip("playwright.sync_api")
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Site(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(f"<!doctype html><title>{self.path}</title>{PAGES.get(self.path, 'end')}".encode())

        def log_message(self, *a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/"
        run = crawl({"project": "two", "start_url": url, "allowed_domains": ["127.0.0.1"],
                     "personas": [{"name": "one", "guest": True}, {"name": "two", "guest": True}],
                     "limits": {"max_depth": 3, "max_breadth_per_state": 1, "max_states": 20, "max_flows": 20,
                                "second_pass": True}})
    finally:
        server.shutdown()
    second = [(f.persona, f.transitions[-1].action_label) for f in run.flows if f.origin_note.startswith("second")]
    assert second == [("one", 'Open "Two"')]
