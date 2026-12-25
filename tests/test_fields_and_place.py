"""The visible fields of a state and the place of a control: descriptions only, read by no identity."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout import actions
from flowscout.crawler import crawl
from flowscout.identity import content_hash, flow_identity
from flowscout.models import RunResult, StateNode
from flowscout.testcase_draft import _form_labels

CART = """
<header><nav aria-label="Top"><a href="/about">About</a></nav></header>
<main>
  <div><h2>Your cart</h2></div>
  <ul><li class="row"><a href="/item">Widget</a></li></ul>
  <div><h3>You May Also Like</h3></div>
  <div data-cy="reco">
    <div class="card"><h4>Random thing</h4><a href="/item">Widget</a><a href="/about">Gadget</a></div>
  </div>
  <div class="grid">
    <div class="card"><h4>First card</h4><button type="button">Keep first</button></div>
    <div class="card"><button type="button">Keep second</button></div>
  </div>
</main>
<footer><a href="/about">Imprint</a></footer>
"""
FORM = """
<main><h1>Sign in</h1>
<form method="post" action="/login">
  <input type="hidden" name="token" value="s3cret">
  <label for="e">Email</label><input id="e" type="email" required value="who@example.test">
  <label>Password <input type="password"></label>
  <input type="text" aria-label="typed-value" value="typed-value" placeholder="Nickname">
  <label>Plan <select><option>Free</option><option selected>Gold</option></select></label>
  <input type="text" style="display:none" aria-label="Invisible">
  <div data-cy="reco"><input type="text" aria-label="Feed filter"></div>
  <input type="submit" value="Save draft">
  <button>Send</button>
</form></main>
"""


class _Site(BaseHTTPRequestHandler):
    def do_GET(self):
        body = {"/": "<a href='/cart'>cart</a> <a href='/form'>form</a>", "/cart": CART, "/form": FORM}.get(self.path, "<p>end</p>")
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(f"<!doctype html><title>t</title>{body}".encode())

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def base():
    pytest.importorskip("playwright.sync_api")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def config(base):
    return {"project": "f", "start_url": base + "/", "allowed_domains": ["127.0.0.1"], "semantic_dedup": {"enabled": False},
            "data_regions": ["[data-cy=reco]"],
            "limits": {"max_depth": 3, "max_breadth_per_state": 12, "max_states": 12, "max_flows": 60, "stable_quiet_ms": 150}}


@pytest.fixture(scope="module")
def run(base):
    return crawl(config(base))


def state(run, path):
    return next(s for s in run.states.values() if s.url_pattern.endswith(path))


def test_places_of_controls(run):
    cart = {c.label: c.places for c in state(run, "/cart").candidates}
    assert cart["About"] == [{"landmark": "nav: Top"}]
    # one signature, two elements: both places, the first element's first; a heading in a data region is not its place
    assert cart["Widget"] == [{"landmark": "main", "heading": "Your cart"},
                              {"region": ["[data-cy=reco]"], "landmark": "main", "heading_region": "[data-cy=reco]"}]
    assert cart["Imprint"] == [{"landmark": "footer"}]
    # a previous card's title is not the next card's heading
    assert cart["Keep first"] == [{"landmark": "main", "heading": "First card"}]
    assert cart["Keep second"][0].get("heading") != "First card"
    assert "Random thing" not in json.dumps([c.places for c in state(run, "/cart").candidates])
    assert all("place" not in json.loads(c.selector) for s in run.states.values() for c in s.candidates)


def test_a_control_that_is_not_clicked_has_its_place(base):
    cfg = {**config(base), "no_click_regions": ["[data-cy=reco]"]}
    skipped = [s for s in crawl(cfg).skipped_candidates if "no_click_region" in s["reason"]]
    assert len(skipped) >= 2                                   # the two links of the block
    assert all(s["places"][0]["region"] == ["[data-cy=reco]"] and s["places"][0]["landmark"] == "main" for s in skipped)


def test_the_pressed_element_has_its_own_place(run):
    pressed = {(t.action_label, json.dumps(t.place, sort_keys=True)) for f in run.flows for t in f.transitions
               if t.action_label.endswith('"Widget"')}
    assert pressed == {('Open "Widget"', json.dumps({"heading": "Your cart", "landmark": "main"}, sort_keys=True))}


def test_fields_without_values(run):
    fields = state(run, "/form").fields
    assert [(f["type"], f["label"], f["labelled_by"]) for f in fields] == [
        ("email", "Email", "label"), ("password", "Password", "label"),
        ("text", "Nickname", "placeholder"), ("select", "Plan", "label")]
    assert fields[0]["required"] and {f["form"] for f in fields} == {1} and fields[0]["form_kind"] == "post"
    written = json.dumps(run.to_json()["states"])
    assert all(v not in json.dumps(fields) for v in ("s3cret", "who@example.test", "typed-value", "Gold", "Free", "token"))
    assert '"fields"' in written
    assert state(run, "/cart").fields == []                        # recorded and none, not "not recorded"
    send = next(c for c in state(run, "/form").candidates if c.label == "Send")
    target = json.loads(send.selector)["formTarget"]
    assert _form_labels(state(run, "/form"), target) == ["Email", "Password", "Nickname", "Plan"]
    assert _form_labels(state(run, "/form"), "POST http://elsewhere.test/") == []
    assert _form_labels(StateNode(fingerprint="x", url_pattern="/", raw_url="/", title=""), target) == []


def test_an_old_run_reads_as_not_recorded(run):
    doc = run.to_json()
    again = RunResult.from_json(doc)
    assert state(again, "/form").fields == state(run, "/form").fields
    for s in doc["states"].values():
        del s["fields"], s["fields_left_out"]
        for c in s["candidates"]:
            del c["places"]
    for f in doc["flows"]:
        for t in f["transitions"]:
            del t["place"]
    old = RunResult.from_json(doc)
    assert all(s.fields is None and all(c.places is None for c in s.candidates) for s in old.states.values())
    assert all(t.place is None for f in old.flows for t in f.transitions)


def test_no_identity_reads_them(run, base, monkeypatch):
    # the same site with a place function that answers something else: every identity stays what it was
    stub = "function placeOf(el) { return {landmark: 'other', heading: String(Math.random())}; }"
    monkeypatch.setattr(actions, "_DISCOVER_JS", actions._DISCOVER_JS.replace(actions._PLACE_FN_JS, stub))
    monkeypatch.setattr(actions, "_PLACE_ONE_JS", "(el, r) => ({heading: String(Math.random())})")
    other = crawl(config(base))
    assert state(other, "/cart").candidates[0].places[0]["landmark"] == "other"

    def identities(r):
        return (sorted(r.states), sorted((flow_identity(f, r.states), content_hash(f), f.status.value) for f in r.flows),
                sorted(t.replay_meta for f in r.flows for t in f.transitions))

    assert identities(other) == identities(run)


def test_more_fields_than_the_cap_are_counted():
    node = StateNode(fingerprint="x", url_pattern="/", raw_url="/", title="")
    r = RunResult(project="p", start_url="http://x.test/", config={}, states={"x": node})
    r.seen_fields["x"] = [{"label": str(i)} for i in range(53)]
    r.attach_fields()
    assert len(node.fields) == 50 and node.fields_left_out == 3
