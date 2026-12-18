"""Stage 1 wiring, end to end against a local page with real fetch calls.
Needs a Playwright Chromium; skipped when it can't be launched. Guards what
the unit tests can't: that the final step of a replay is the one recorded,
that every path (DFS, handoff) copies the result onto its Transition, and
that turning recording on or off never changes what gets explored."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

SECRET = "SECRET-TOKEN-VALUE"
PAGE = """<!doctype html><title>Shop</title><body><h1>Shop</h1>
<button data-test="add-item">Add item</button><a href="/about">About</a><div id="o"></div>
<script>
document.querySelector('[data-test=add-item]').onclick = async () => {
  await fetch('/api/items/17?token=%s', {method: 'POST', headers: {'Authorization': 'Bearer %s'},
                                          body: JSON.stringify({pw: '%s'})});
  document.getElementById('o').textContent = 'added';
};
</script></body>""" % (SECRET, SECRET, SECRET)


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, body, ctype="text/html"):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        self._send(PAGE if self.path == "/" else "<!doctype html><title>About</title><h1>About</h1>")

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self._send("{}", "application/json")


@pytest.fixture(scope="module")
def app_url():
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright
    try:
        with sync_playwright() as pw:
            pw.chromium.launch().close()
    except Exception:
        pytest.skip("Playwright Chromium is not available")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def _config(app_url, record):
    return {"project": "it", "start_url": app_url + "/", "allow_mutating": True,
            "limits": {"max_depth": 2, "max_breadth_per_state": 6, "max_states": 10, "max_flows": 10},
            "allowed_domains": ["127.0.0.1"], "semantic_dedup": {"enabled": False},
            "record_api_calls": record}


def _shape(run):
    return [(f.status.value, [(t.action_norm_signature, t.outcome) for t in f.transitions]) for f in run.flows]


def test_crawl_records_each_transition_and_recording_does_not_change_exploration(app_url):
    from flowscout.crawler import crawl
    on, off = crawl(_config(app_url, True)), crawl(_config(app_url, False))
    assert _shape(on) == _shape(off) and len(on.states) == len(off.states) and len(on.flows) >= 2
    assert all(t.api_calls is None for f in off.flows for t in f.transitions)     # off: nothing recorded
    transitions = [t for f in on.flows for t in f.transitions]
    assert all(t.api_calls is not None for t in transitions)                        # on: every one recorded
    add = [t for t in transitions if "add" in t.action_label.lower()]
    assert add and all(t.api_calls == [{"method": "POST", "path": "/api/items/{id}", "status": 200, "count": 1}]
                       for t in add)
    about = [t for t in transitions if "about" in t.action_label.lower()]
    assert about and all(t.api_calls == [] for t in about)                          # recorded, none fired
    dumped = json.dumps(on.to_json())
    assert SECRET not in dumped


def test_handoff_steps_carry_their_calls(app_url):
    from flowscout.crawler import run_handoff_scenario
    cfg = _config(app_url, True)
    cfg["handoff"] = {"steps": [{"persona": "default", "seed_url": app_url + "/", "action": "Add item"}]}
    run = run_handoff_scenario(cfg)
    assert not run.checkpoints, [c.message for c in run.checkpoints]
    steps = run.flows[0].transitions
    assert steps[0].api_calls == []                                    # the direct navigation
    assert steps[-1].api_calls == [{"method": "POST", "path": "/api/items/{id}", "status": 200, "count": 1}]
    assert SECRET not in json.dumps(run.to_json())


CHOICE_PAGE = """<!doctype html><title>Cart</title><body><h1>Cart</h1>
<select name="currency_code"><option value="EUR">EUR</option><option value="ZAR">ZAR</option><option value="ISK">ISK</option></select>
<div id="o"></div>
<script>
document.querySelector('select').onchange = async (e) => {
  await fetch('/api/cart?sessionId=SESS-LEAK-77&currencyCode=' + e.target.value);
  await fetch('/api/recommendations?limit=5');
  document.getElementById('o').textContent = 'reloaded';
};
</script></body>"""


class _ChoiceHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        body, ctype = (CHOICE_PAGE, "text/html") if self.path == "/" else ("{}", "application/json")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        self.wfile.write(body.encode())


@pytest.fixture(scope="module")
def choice_url(app_url):                                   # app_url: the same skip when Chromium cannot be launched
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ChoiceHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def test_a_select_step_says_which_of_its_requests_carry_the_chosen_value_and_stores_only_that(choice_url):
    from flowscout.crawler import crawl
    run = crawl(_config(choice_url, True))
    choices = [t for f in run.flows for t in f.transitions if t.replay_meta and '"selectValue"' in t.replay_meta]       # every option picked
    picks = [t for t in choices if '"selectValue": "ZAR"' in t.replay_meta]
    assert picks, [t.action_label for f in run.flows for t in f.transitions]
    for t in picks:
        by_path = {c["path"]: c for c in t.api_calls}
        assert by_path["/api/cart"].get("carries_choice") is True, t.api_calls
        assert "carries_choice" not in by_path["/api/recommendations"], t.api_calls         # same step, a request that does not
    assert len(choices) >= 2 and all(any(c.get("carries_choice") for c in t.api_calls) for t in choices)       # each option carries its own value
    others = [t for f in run.flows for t in f.transitions if t not in choices and t.api_calls]
    assert all("carries_choice" not in c for t in others for c in t.api_calls)
    dumped = json.dumps([t.api_calls for f in run.flows for t in f.transitions])
    assert "currencyCode" not in dumped and "SESS-LEAK-77" not in dumped and "ZAR" not in dumped and "limit" not in dumped
