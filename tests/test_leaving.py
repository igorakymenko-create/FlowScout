"""A press that leaves for a site nobody named: the page is not loaded, not read, nothing on it is pressed."""
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout.crawler import StartElsewhere, crawl
from flowscout.network_guard import RunGuard
from flowscout.report import render_html


@contextmanager
def _server(pages: dict, asked: list):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            path = self.path.split("?")[0]
            asked.append(path)
            body = pages.get(path, f"<h1>{path}</h1><button>Press on {path}</button>")
            if isinstance(body, tuple):
                self.send_response(302)
                self.send_header("Location", body[0])
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body.encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server.server_port
    finally:
        server.shutdown()


@contextmanager
def _two_sites():
    """The app on 127.0.0.1 and another site on localhost: different hosts."""
    outside_pages: dict = {}
    pages: dict = {}
    outside_asked: list = []
    with _server(outside_pages, outside_asked) as out_port, _server(pages, []) as port:
        out, mine = f"http://localhost:{out_port}", f"http://127.0.0.1:{port}"
        outside_pages["/back"] = (f"{mine}/returned",)
        pages["/"] = (
            f"<h1>Sign in</h1>"
            f"<button onclick=\"location.href='{out}/script'\">Google</button>"
            f"<button onclick=\"window.open('{out}/window')\">Help window</button>"
            f"<button onclick=\"location.href='/redirect'\">Partner</button>"
            f"<button onclick=\"location.href='/round'\">Single sign-on</button>"
            f"<button onclick=\"location.href='/inside'\">Inside</button>")
        pages["/redirect"] = (f"{out}/redirected",)
        pages["/round"] = (f"{out}/back",)
        yield {"start": mine + "/", "mine": f"127.0.0.1:{port}", "out": f"localhost:{out_port}", "asked": outside_asked}


def _crawl(site, **extra):
    return crawl({"project": "leaving", "start_url": site["start"], "allowed_domains": [site["mine"]],
                  "limits": {"max_depth": 3, "max_flows": 40}, **extra})


def _labels(run):
    return {f.transitions[-1].action_label: f for f in run.flows if f.transitions}


def test_a_press_that_leaves_is_recorded_and_stops_there():
    with _two_sites() as site:
        run = _crawl(site)
        assert not any(site["out"] in n.raw_url for n in run.states.values())
        for name in ('Click "Google"', 'Click "Help window"', 'Click "Partner"'):
            flow = _labels(run)[name]
            assert flow.status.value == "blocked" and len(flow.transitions) == 1
            assert flow.dedup_reason.startswith(f"Leads to {site['out']}: not opened (a site the config does not name). ")
            assert flow.dedup_reason.endswith("add it under Outside services to walk through")
        # nothing of the outside site was pressed
        assert not any("/script" in label or "/redirected" in label for label in _labels(run))
        # a script's navigation and a window are stopped before the outside server is asked
        assert "/script" not in site["asked"] and "/window" not in site["asked"]
        # a server's redirect is followed by the browser: the page is loaded and left unread
        assert "/redirected" in site["asked"]
        # a way through another host by redirects comes back and is walked
        returned = _labels(run)['Click "Single sign-on"']
        assert returned.status.value == "unique"
        assert any(n.raw_url.endswith("/returned") for n in run.states.values())
        assert "approved excursion" not in render_html(run)


def test_with_change_data_on_the_outside_page_is_loaded_but_not_read():
    with _two_sites() as site:
        run = _crawl(site, allow_mutating=True)
        assert _labels(run)['Click "Google"'].dedup_reason.startswith(f"Leads to {site['out']}")
        assert "/script" in site["asked"]
        assert not any(site["out"] in n.raw_url for n in run.states.values())


def test_an_approved_excursion_is_walked_and_called_one():
    with _two_sites() as site:
        run = _crawl(site, excursion_domains=["localhost:*"], allow_mutating=True)
        assert any(site["out"] in n.raw_url for n in run.states.values())
        assert "approved excursion" in render_html(run)


@pytest.mark.parametrize("url, host", [
    ("https://app.example/x", ""),
    ("https://accounts.google.com/signin", "accounts.google.com"),
    ("https://user:secret@other.example/x", "other.example"),
    ("https://pay.stripe.com/x", ""),
    ("about:blank", ""),
    ("mailto:a@other.example", ""),
    ("wss://other.example/feed", ""),
])
def test_which_addresses_are_outside(url, host):
    guard = RunGuard({"allowed_domains": ["app.example"], "excursion_domains": ["*.stripe.com"]})
    assert guard.outside(url) == host


def test_a_guard_with_no_allowed_domains_calls_nothing_outside():
    assert RunGuard({}).outside("https://anything.example/") == ""


def test_a_control_that_leaves_is_pressed_once():
    with _server({}, []) as out_port:
        button = f"<button onclick=\"location.href='http://localhost:{out_port}/x'\">Google</button>"
        pages = {"/": f"<h1>One</h1>{button}<a href='/two'>Two</a>", "/two": f"<h1>Two</h1>{button}<input type=checkbox>"}
        with _server(pages, []) as port:
            run = crawl({"project": "once", "start_url": f"http://127.0.0.1:{port}/",
                         "allowed_domains": [f"127.0.0.1:{port}"], "limits": {"max_depth": 3}})
    pressed = [f for f in run.flows if f.transitions and f.transitions[-1].action_label == 'Click "Google"']
    assert len(pressed) == 1
    assert any(e["label"] == 'Click "Google"' and e["reason"].endswith("pressed once, not again")
               for e in run.skipped_candidates)


def test_the_second_pass_stops_outside_too():
    with _server({}, []) as out_port:
        pages = {"/": f"<h1>One</h1><a href='/two'>Two</a>"
                      f"<button onclick=\"location.href='http://localhost:{out_port}/x'\">Google</button>"}
        with _server(pages, []) as port:
            run = crawl({"project": "second", "start_url": f"http://127.0.0.1:{port}/",
                         "allowed_domains": [f"127.0.0.1:{port}"],
                         "limits": {"max_depth": 3, "max_breadth_per_state": 1, "second_pass": True}})
    flow = next(f for f in run.flows if f.transitions and f.transitions[-1].action_label == 'Click "Google"')
    assert run.second_pass["taken"] == 1
    assert flow.status.value == "blocked" and flow.dedup_reason.startswith(f"Leads to localhost:{out_port}")
    assert not any(f"localhost:{out_port}" in n.raw_url for n in run.states.values())


def test_only_a_page_leaving_after_a_press_is_stopped():
    """A picture, a frame inside the page and what the page does while it loads are not the page leaving."""
    asked: list = []
    with _server({}, asked) as out_port:
        out = f"http://localhost:{out_port}"
        press = ("var i=new Image();i.src='%s/picture';document.body.append(i);"
                 "var f=document.createElement('iframe');f.src='%s/inner';document.body.append(f);"
                 "document.getElementById('said').textContent='Done'") % (out, out)
        with _server({"/": f"<h1>One</h1><p id=said></p><button onclick=\"{press}\">Show</button>"}, []) as port:
            run = crawl({"project": "frame", "start_url": f"http://127.0.0.1:{port}/",
                         "allowed_domains": [f"127.0.0.1:{port}"], "limits": {"max_depth": 2}})
    assert "/picture" in asked and "/inner" in asked
    assert not any(f.dedup_reason.startswith("Leads to") for f in run.flows)


def test_a_start_page_that_sends_elsewhere_by_script_is_still_refused():
    with _server({}, []) as out_port:
        start = f"<script>location.href='http://localhost:{out_port}/x'</script>"
        with _server({"/": start}, []) as port:
            with pytest.raises(StartElsewhere):
                crawl({"project": "gone", "start_url": f"http://127.0.0.1:{port}/",
                       "allowed_domains": [f"127.0.0.1:{port}"]})


def test_an_outside_page_of_an_older_run_is_not_called_approved():
    with _server({"/": "<h1>One</h1><button onclick=\"document.body.append('x')\">Show</button>"}, []) as port:
        run = crawl({"project": "old", "start_url": f"http://127.0.0.1:{port}/",
                     "allowed_domains": [f"127.0.0.1:{port}"], "limits": {"max_depth": 2}})
    for state in run.states.values():
        state.external_domain = "accounts.example"
    page = render_html(run)
    assert "left the app for accounts.example" in page and "approved excursion" not in page
