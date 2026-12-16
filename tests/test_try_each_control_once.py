"""limits.try_each_control_once (Dec 2026, default off): a control that was clicked nowhere yet in this pass is offered before
one that was already clicked in another state. With the switch off, the order is exactly what it was. Needs Chromium."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout import crawler
from flowscout.crawler import RevisitHistory, crawl, try_each_control_once


NAMES = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot"]      # no digits: those would make one signature of all six


class Site(BaseHTTPRequestHandler):
    """Six pages that all link to all six (a menu everywhere); breadth 2 cuts most of the menu at every page."""
    def do_GET(self):
        name = self.path.strip("/") or "alpha"
        links = "".join(f"<a href='/{n}'>go {n}</a> " for n in NAMES if n != name)
        data = f"<!doctype html><title>{name}</title><h1>{name}</h1>{links}".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


_SERVER = []


def _server():
    """One server for the whole module: a state's fingerprint holds the URL, so runs on other ports are not comparable."""
    if not _SERVER:
        server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        _SERVER.append(server)
    return _SERVER[0]


def run_site(**limits):
    server = _server()
    return crawl({"project": "once", "start_url": f"http://127.0.0.1:{server.server_address[1]}/alpha",
                  "allowed_domains": ["127.0.0.1"], "semantic_dedup": {"enabled": False},
                  "limits": {"max_depth": 3, "max_breadth_per_state": 2, "max_states": 30, "max_flows": 60, **limits}})


def tried(run):
    return {t.action_label for f in run.flows for t in f.transitions}


def shape(run):
    """What a crawl wrote, without the clock and the build."""
    doc = run.to_json()
    for key in ("started_at", "finished_at", "built_by", "config"):
        doc.pop(key, None)
    return json.dumps(doc, sort_keys=True, default=str)


# -- the setting -------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("bad", [1, "yes", None, 0.5])
def test_anything_but_true_or_false_is_refused(bad):
    with pytest.raises(ValueError):
        try_each_control_once({"limits": {"try_each_control_once": bad}})


def test_it_is_off_unless_set():
    assert try_each_control_once({}) is False and try_each_control_once({"limits": {}}) is False
    assert try_each_control_once({"limits": {"try_each_control_once": True}}) is True


# -- off: exactly what it was ------------------------------------------------------------------------------------
def _order_before_this_change(node, max_breadth, run, revisit_history, excursion_max_breadth=None):
    """`_order_for` as it was before the switch existed (the in-scope part of it), copied verbatim."""
    idxs = list(range(len(node.candidates)))
    effective_breadth = max_breadth
    idxs = crawler._sample_choice_groups(node, idxs, run)
    nav_signatures = crawler._ubiquitous_nav_signatures(node, run)
    tail = crawler.cluster_tail(node.candidates, run.config)
    idxs.sort(key=lambda i: (
        node.candidates[i].in_data_region,
        not node.candidates[i].is_choice and node.candidates[i].norm_signature in revisit_history,
        i in tail,
        node.candidates[i].norm_signature in nav_signatures,
    ))
    if len(idxs) > effective_breadth:
        for i in idxs[effective_breadth:]:
            c = node.candidates[i]
            run.skipped_candidates.append({"state_fp": node.fingerprint, "label": crawler.describe_action(json.loads(c.selector), None),
                                           "reason": "breadth limit exceeded", "risk": c.risk.value})
        idxs = idxs[:effective_breadth]
    return idxs


def test_with_the_switch_off_the_crawl_is_what_it_was(monkeypatch):
    now = run_site()
    explicit = run_site(try_each_control_once=False)
    monkeypatch.setattr(crawler, "_order_for", _order_before_this_change)
    before = run_site()
    assert shape(now) == shape(explicit) == shape(before)
    assert now.flows and len(tried(now)) >= 2


# -- on ----------------------------------------------------------------------------------------------------------
def test_with_the_switch_on_more_distinct_controls_are_clicked():
    off, on = run_site(), run_site(try_each_control_once=True)
    assert tried(off) < tried(on) and len(tried(on)) > len(tried(off))
    assert on.config["limits"]["try_each_control_once"] is True


def test_a_control_clicked_in_another_state_is_offered_after_the_untried_ones():
    history = RevisitHistory()
    history.tried.add("a")
    node = type("N", (), {})()
    node.fingerprint, node.external_domain = "fp", ""
    cand = lambda sig: type("C", (), {"norm_signature": sig, "in_data_region": False, "is_choice": False,
                                        "selector": json.dumps({"tag": "a", "text": sig}), "risk": crawler.Risk.SAFE if hasattr(crawler.Risk, "SAFE") else list(crawler.Risk)[0]})()
    node.candidates = [cand("a"), cand("b"), cand("c")]
    run = type("R", (), {"config": {"limits": {"try_each_control_once": True}}, "skipped_candidates": [], "states": {}})()
    assert crawler._order_for(node, 8, run, history) == [1, 2, 0]
    run.config = {"limits": {}}
    assert crawler._order_for(node, 8, run, history) == [0, 1, 2]


def test_the_scope_of_a_run_names_the_switch_only_when_it_is_on():
    from flowscout.project_state import scope_of
    assert "try_each_control_once" not in scope_of({"limits": {"try_each_control_once": False}})["limits"]
    assert scope_of({"limits": {"try_each_control_once": True}})["limits"]["try_each_control_once"] is True


def test_a_rebase_says_when_the_switch_differs_from_the_baselines():
    from types import SimpleNamespace
    from flowscout import state_rebase
    from flowscout.project_state import ProjectState, scope_of
    state = ProjectState(project="p", scope=scope_of({}))
    plan = SimpleNamespace(scope=scope_of({"limits": {"try_each_control_once": True}}), scope_lines=[], refusals=[], dropped=[],
                           orphaned=[])
    state_rebase._compare_scope(plan, state, False)
    assert any("try_each_control_once False -> True" in line for line in plan.scope_lines)
    plan = SimpleNamespace(scope=scope_of({}), scope_lines=[], refusals=[], dropped=[], orphaned=[])
    state_rebase._compare_scope(plan, state, False)
    assert plan.scope_lines == []
