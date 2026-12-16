"""Flows that share an identity (every "X > home" ends on the same page with the same mutations) keep ONE flow in the
baseline: the shortest, then the first by its normalized actions. The same whatever the order or the length of the
crawl, so a longer or shorter walk never reads as "changed" with no change of the site (Dec 2026). Needs Chromium."""
import copy
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from flowscout import change_detection, project_state, state_rebase
from flowscout.crawler import crawl
from flowscout.project_state import Observation, representatives


def obs(identity, steps, signatures=None, flow_id=0):
    return Observation(identity, "h" + "".join(steps), " > ".join(steps), "default", "/", [], steps,
                       signatures if signatures is not None else steps, flow_id)


def test_the_shortest_flow_of_an_identity_is_kept_then_the_first_by_its_actions():
    out = representatives([obs("i", ["b", "home"]), obs("i", ["c", "d", "home"]), obs("i", ["a", "home"]), obs("i", ["home"]),
                           obs("j", ["x", "y"]), obs("j", ["x", "a"])])
    assert [(o.identity, o.steps) for o in out] == [("i", ["home"]), ("j", ["x", "a"])]
    assert [o.steps for o in representatives([obs("i", ["b", "z"]), obs("i", ["a", "z"])])] == [["a", "z"]]


def test_the_choice_does_not_depend_on_the_order_the_flows_came_in():
    flows = [obs("i", ["b", "home"]), obs("i", ["a", "home"]), obs("i", ["c", "home"]), obs("i", ["d", "e", "home"])]
    assert representatives(flows)[0].steps == representatives(list(reversed(flows)))[0].steps == ["a", "home"]


def test_it_is_ordered_by_the_normalized_action_not_by_the_label():
    one = obs("i", ["Open Z"], signatures=["a-sig"])
    two = obs("i", ["Open A"], signatures=["z-sig"])
    assert representatives([two, one])[0].steps == ["Open Z"]


class _Site(BaseHTTPRequestHandler):
    def do_GET(self):
        name = self.path.strip("/")
        links = {"": ["a", "b"], "a": ["end"], "b": ["end"]}.get(name, [])
        body = f"<h1>{name}</h1>" + "".join(f"<a href='/{n}'>{n}</a> " for n in links)
        data = f"<!doctype html><title>{name}</title>{body}".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def run():
    pytest.importorskip("playwright.sync_api")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        result = crawl({"project": "rep", "start_url": base + "/", "allowed_domains": ["127.0.0.1"], "semantic_dedup": {"enabled": False},
                        "limits": {"max_depth": 3, "max_breadth_per_state": 8, "max_states": 20, "max_flows": 20}})
    finally:
        server.shutdown()
    return result


def _shared(run):
    seen = {}
    for o in project_state.observations(run):
        seen.setdefault(o.identity, []).append(o)
    return {k: v for k, v in seen.items() if len(v) > 1}


def test_the_fixture_really_has_flows_that_share_an_identity(run):
    shared = _shared(run)
    assert shared and any(len(v) == 2 for v in shared.values())


def test_the_recorded_flow_does_not_change_with_the_order_of_the_crawl(run, tmp_path, monkeypatch):
    monkeypatch.setattr(project_state, "PROJECTS_DIR", tmp_path / "projects")
    project_state.record_run(run, "first")
    other = copy.copy(run)
    other.flows = list(reversed(run.flows))                 # the other flow of each identity comes last now
    report = change_detection.detect_changes(other)
    assert report.summary()["changed"] == 0 and report.summary()["new"] == 0 and report.summary()["missing"] == 0


def test_a_shorter_crawl_that_ends_with_another_flow_of_the_identity_is_no_change(run, tmp_path, monkeypatch):
    monkeypatch.setattr(project_state, "PROJECTS_DIR", tmp_path / "projects")
    project_state.record_run(run, "first")
    shared = _shared(run)
    drop = {o.flow_id for v in shared.values() for o in v if o is not min(v, key=lambda x: (len(x.steps), tuple(x.signatures)))}
    cut = copy.copy(run)
    cut.flows = [f for f in run.flows if f.id not in drop]            # only the representative of each identity is left
    assert change_detection.detect_changes(cut).summary()["changed"] == 0


def test_a_rebase_records_the_same_flow(run, tmp_path, monkeypatch):
    monkeypatch.setattr(project_state, "PROJECTS_DIR", tmp_path / "projects")
    state = project_state.record_run(run, "first")
    reversed_run = copy.copy(run)
    reversed_run.flows = list(reversed(run.flows))
    plan = state_rebase.make_plan(state, reversed_run, "runs/x", allow_unknown_build=True)
    state_rebase.apply_plan(plan, state)
    again = project_state.load("rep")
    assert {k: v.last_seen_content_hash for k, v in again.flows.items()} == {k: v.last_seen_content_hash for k, v in state.flows.items()}
