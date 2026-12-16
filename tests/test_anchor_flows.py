"""A click on a same-page anchor that changes nothing makes no flow of its own (Dec 2026): a "Skip to content"
flow says nothing the page's flow does not. An anchor that opens something, a link to a target that is not there
and a script's `href="#"` keep theirs. The crawl tests need a Playwright Chromium and are skipped without one."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout.crawler import PathResult, _anchor_changed_nothing, _is_same_page_anchor, crawl
from flowscout.models import Risk, RunResult, Transition
from flowscout.report import render_html

PAGE_URL = "http://h/docs/page?tab=a"


@pytest.mark.parametrize("href", ["#content", "page?tab=a#content", "/docs/page?tab=a#x", PAGE_URL + "#x"])
def test_a_fragment_on_the_same_page_is_an_anchor(href):
    assert _is_same_page_anchor(href, PAGE_URL)


@pytest.mark.parametrize("href", ["", "#", "/docs/page?tab=a", "/docs/other#x", "http://other/docs/page?tab=a#x",
                                  "#/settings", "#!/inbox"])
def test_everything_else_is_not(href):
    assert not _is_same_page_anchor(href, PAGE_URL)


def _case(href="#content", target_missing=False, **seen):
    step = Transition(from_fp="here", to_fp=None, action_label="Open", action_norm_signature="s", risk=Risk.SAFE,
                      replay_meta=json.dumps({"tag": "a", "href": href}), anchor_target_missing=target_missing)
    empty = dict(fp="here", url_pattern="", raw_url="", title="", candidates=[], fill_summary=None, unclassified=[],
                 disabled=[], choice_state={}, response_status=None, dialog_message="", opened_new_page=None,
                 validation_errors="", captcha_detected="", external_domain="")
    return _anchor_changed_nothing(step, PathResult(**{**empty, **seen}), PAGE_URL)


def test_nothing_changed():
    assert _case()
    assert _case(api_calls=[], blocked_requests=[])


@pytest.mark.parametrize("seen", [
    {"fp": "elsewhere"}, {"response_status": 200}, {"api_calls": [{"path": "/a"}]},
    {"blocked_requests": [{"path": "/a"}]}, {"dialog_message": "alert: hi"}, {"opened_new_page": "http://h/x"},
    {"captcha_detected": "recaptcha"}])
def test_anything_the_click_did_keeps_the_flow(seen):
    assert not _case(**seen)


def test_a_broken_anchor_and_a_script_button_keep_their_flows():
    assert not _case(target_missing=True)
    assert not _case(href="#")


HOME = """<!doctype html><title>Home</title><body>
<a href="#content">Skip to content</a> <a href="#nowhere">Broken</a> <a href="#">Script</a>
<a href="#more" onclick="document.getElementById('more').hidden=false">Show panel</a>
<a href="/leaf">Leaf</a>
<div id="content">text</div><div id="more" hidden><button>Inside panel</button></div></body>"""
LEAF = """<!doctype html><title>Leaf</title><body><a href="#content">Skip leaf</a><div id="content">leaf</div></body>"""


class _Site(BaseHTTPRequestHandler):
    def do_GET(self):
        body = LEAF if self.path.startswith("/leaf") else HOME
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *a):
        pass


def _chromium_or_skip():
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright
    try:
        with sync_playwright() as pw:
            pw.chromium.launch().close()
    except Exception:
        pytest.skip("Playwright Chromium is not available")


def test_a_crawl_makes_no_flow_of_them_and_says_so():
    _chromium_or_skip()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/"
        run = crawl({"project": "anchors", "start_url": url, "allowed_domains": ["127.0.0.1"],
                     "limits": {"max_depth": 4, "max_breadth_per_state": 10, "max_states": 10, "max_flows": 60}})
    finally:
        server.shutdown()
    paths = [[t.action_label.split('"')[1] for t in f.transitions] for f in run.flows]
    assert not [p for p in paths if p[-1] in ("Skip to content", "Skip leaf")]
    assert [p for p in paths if p[-1] == "Leaf"]     # the page's own flow stays when its only control is such a link
    assert ["Broken"] in paths and ["Script"] in paths
    assert any(p[0] == "Show panel" for p in paths)
    left_out = {c["label"].split('"')[1] for c in run.anchor_clicks}
    assert left_out >= {"Skip to content", "Skip leaf"} and not left_out & {"Broken", "Script", "Leaf"}
    again = RunResult.from_json(json.loads(json.dumps(run.to_json())))
    assert again.anchor_clicks == run.anchor_clicks
    html = render_html(run)
    assert "Same-page anchors that changed nothing" in html and "Skip leaf" in html
    run.anchor_clicks = []
    assert "Same-page anchors" not in render_html(run)
