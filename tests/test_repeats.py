"""What a walk does once, however many ways lead to it: a dialog of the page's frame, the tabs of a tab list, and
showing a password, which is no branch at all."""
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout.actions import discover_candidates
from flowscout.crawler import PathResult, _dialog_key, _password_shown, crawl
from flowscout.models import SAME_DIALOG, ElementCandidate, FlowStatus, Risk, RunResult, StateNode, Transition
from flowscout.report import _password_reveals_html, _same_result_reason
from flowscout.unreached import never_pressed

playwright = pytest.importorskip("playwright.sync_api")


@contextmanager
def serving(pages):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            body = pages.get(self.path.split("?")[0])
            self.send_response(404 if body is None else 200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write((body or "not found").encode("utf-8"))

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    host = f"127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield host
    finally:
        server.shutdown()
        server.server_close()


def walked(pages, **more):
    with serving(pages) as host:
        return crawl({"project": "repeats", "start_url": f"http://{host}/", "allowed_domains": [host],
                      "allow_mutating": True, **more})


# The dialog is a full-screen layer with its window in it; "where" says in which part of the page its opener stands.
OPEN = """<script>function openDialog() { const d = document.createElement('div');
d.style.cssText = 'position:fixed;inset:0;background:#fff';
d.innerHTML = '<button type="button">Google</button> <button type="button" onclick="this.parentNode.remove()">Close</button>';
document.body.append(d); }</script>"""
OPENER = '<button type="button" onclick="openDialog()">Sign In</button>'


def two_pages(in_header, extra_first=""):
    head = f"<header>{OPENER}</header>" if in_header else ""
    body = "" if in_header else OPENER
    return {"/": f'<html><body>{head}<main>{extra_first}<a href="/two">Two</a> {body}</main>{OPEN}</body></html>',
            "/two": f'<html><body>{head}<main><h1>Two</h1>{body}<a href="/three">Three</a></main>{OPEN}</body></html>',
            "/three": f'<html><body>{head}<main><h1>Three</h1>{body}</main>{OPEN}</body></html>'}


def in_footer(extra_first=""):
    """The same three pages with the opener after the page's own link, so "Two" is walked before the dialog is."""
    pages = two_pages(in_header=False, extra_first=extra_first)
    return {path: page.replace(OPENER, "").replace("</main>", f"</main><footer>{OPENER}</footer>")
            for path, page in pages.items()}


def openings(run):
    """The paths that end by opening the dialog: (main ones, the ones that only say it is walked elsewhere)."""
    ends = [f for f in run.flows if f.transitions and f.transitions[-1].action_label == 'Click "Sign In"']
    return ([f for f in ends if f.status == FlowStatus.UNIQUE],
            [f for f in ends if f.dedup_reason.startswith(SAME_DIALOG)])


def presses(run, label):
    return [f for f in run.flows if f.transitions and f.transitions[-1].action_label == label]


def test_a_dialog_the_header_opens_is_walked_on_one_page_only():
    run = walked(two_pages(in_header=True))
    main, elsewhere = openings(run)
    assert len(main) == 1 and len(elsewhere) == 2
    assert len(presses(run, 'Click "Google"')) == 1
    by_id = {f.id: f for f in run.flows}
    for flow in elsewhere:
        assert flow.status == FlowStatus.DUPLICATE and flow.duplicate_of in by_id
        assert any(t.action_label == 'Click "Sign In"' for t in by_id[flow.duplicate_of].transitions)
        assert "same dialog" in _same_result_reason(flow, run, by_id)


def test_the_same_button_in_the_page_itself_is_walked_on_every_page():
    run = walked(two_pages(in_header=False))
    assert not openings(run)[1]
    assert len(presses(run, 'Click "Google"')) == 3


def test_a_dialog_cut_by_the_depth_limit_is_walked_again_from_a_shorter_way():
    # "Two" is walked first, so the dialog is first met two steps deep, where the limit cuts it.
    run = walked(in_footer(), limits={"max_depth": 2})
    assert len(presses(run, 'Click "Google"')) == 1


def test_a_dialog_cut_further_inside_is_given_up_too():
    pages = two_pages(in_header=True)
    more = """<button type="button" onclick="this.insertAdjacentHTML('afterend', '<button>Deep</button>')">More</button>"""
    pages = {path: page.replace('<button type="button">Google</button>', more.replace("'", "\\'"))
             for path, page in pages.items()}
    run = walked(pages, limits={"max_depth": 2})
    assert presses(run, 'Click "More"')
    assert not openings(run)[1]          # the walk of the dialog never reached its end: no page relies on it


TABS = """<html><body><div role="tablist" id="kind">
<button role="tab" id="a">Alpha</button><button role="tab" id="b">Beta</button><button role="tab" id="c">Gamma</button></div>
<a role="tab" href="/other">Linked</a><div id="pane"></div>
<script>document.querySelectorAll('button[role=tab]').forEach(t => t.onclick = () => {
  document.getElementById('pane').innerHTML = '<button type="button">Do ' + t.textContent + '</button>';
  document.querySelector('#pane button').onclick = e => e.target.insertAdjacentHTML('afterend',
      '<button type="button">More ' + t.textContent + '</button>'); });</script>
</body></html>"""


def test_every_tab_is_opened_once_and_not_in_every_order():
    run = walked({"/": TABS, "/other": "<html><body><p>Other</p></body></html>"})
    for name in ("Alpha", "Beta", "Gamma"):
        assert len(presses(run, f'Select tab "{name}" in "kind"')) <= 1
        assert not presses(run, f'Click "{name}"')                    # a tab is not read as a button as well
        assert presses(run, f'Click "Do {name}"')                     # what each tab shows is walked
    for flow in run.flows:
        assert sum(t.action_label.startswith("Select tab") for t in flow.transitions) <= 1
    assert presses(run, 'Open "Linked"')                              # a tab that is a link stays a link


def test_a_tab_is_read_once_and_frame_and_dialog_are_told():
    page_html = ('<html><body><header><button>Top</button></header><nav><a href="/x">Menu</a></nav>'
                 '<footer><a href="/y">Foot</a></footer><main><button>Own</button>'
                 '<div role="tablist"><button role="tab">One</button><a role="tab" href="#">Hash</a></div>'
                 '<input type="password"><input type="text"><input type="hidden"></main></body></html>')
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        with serving({"/": page_html, "/x": "", "/y": ""}) as host:
            page.goto(f"http://{host}/")
            facts: dict = {}
            found = discover_candidates(page, host, [host], facts=facts)[0]
            assert facts == {"dialog": 0, "passwords": 1, "inputs": 2, "progress": 0}
            page.evaluate("() => document.body.insertAdjacentHTML('beforeend', '<div role=\"dialog\">x</div>')")
            facts = {}
            discover_candidates(page, host, [host], facts=facts)
            assert facts["dialog"] == 1
        browser.close()
    labels = [c.label for c in found]
    assert labels.count("One") == 1 and labels.count("Hash") == 1
    framed = {c.label: '"frame": true' in c.selector for c in found}
    assert framed["Top"] and framed["Menu"] and framed["Foot"] and not framed["Own"]


REVEAL = """<html><body><input type="password" id="pw"><button type="button" onclick="
const p = document.getElementById('pw'), s = p.type === 'text';
p.type = s ? 'password' : 'text'; this.textContent = s ? 'Show password' : 'Hide password';">Show password</button>
<button type="button">Other</button></body></html>"""


def test_showing_a_password_makes_no_path():
    run = walked({"/": REVEAL})
    assert [c["label"] for c in run.password_reveals] == ['Click "Show password"']
    assert not presses(run, 'Click "Show password"')
    assert not presses(run, 'Click "Hide password"')
    assert "Show password" in _password_reveals_html(run)
    assert RunResult.from_json(run.to_json()).password_reveals == run.password_reveals


def candidate(name):
    return ElementCandidate(signature=name, norm_signature=name, label=name, selector="{}", risk=Risk.SAFE)


def shown(before=None, after=None, url="/a", was=("show", "other"), now=("hide", "other"), **seen):
    result = {name: None for name in PathResult._fields}
    result.update({"url_pattern": url, "facts": after or {"passwords": 0, "inputs": 2},
                   "candidates": [candidate(n) for n in now], **seen})
    node = StateNode(fingerprint="s", url_pattern="/a", raw_url="/a", title="", candidates=[candidate(n) for n in was])
    step = Transition(from_fp="s", to_fp="s", action_norm_signature="x", action_label="x", risk=Risk.SAFE)
    return _password_shown(step, PathResult(**result), before or {"passwords": 1, "inputs": 2}, node)


@pytest.mark.parametrize("change", [
    {"after": {"passwords": 1, "inputs": 2}},                 # nothing about a password changed
    {"after": {"passwords": 0, "inputs": 1}},                 # a field went away: another form
    {"url": "/b"},                                            # another page
    {"now": ("out", "gone")},                                 # two controls changed
    {"now": ("hide", "other", "more")},                       # a control appeared
    {"response_status": 200}, {"api_calls": [{}]}, {"blocked_requests": [{}]},
    {"dialog_message": "Saved"}, {"opened_new_page": "/b"}, {"captcha_detected": "recaptcha"},
])
def test_what_is_more_than_showing_a_password(change):
    assert shown()
    assert not shown(**change)


def test_a_dialog_is_one_only_by_the_same_control_of_the_frame_and_the_same_controls():
    step = Transition(from_fp="s", to_fp="s", action_norm_signature="sign-in", action_label="x", risk=Risk.SAFE)
    closed, open_ = {"dialog": 0}, {"dialog": 1}
    controls = [candidate("google")]
    key = _dialog_key("", step, {"frame": True}, closed, open_, controls)
    assert key is not None
    assert _dialog_key("", step, {}, closed, open_, controls) is None               # the page's own control
    assert _dialog_key("", step, {"frame": True}, open_, open_, controls) is None   # a dialog was there already
    assert _dialog_key("", step, {"frame": True}, closed, closed, controls) is None # nothing opened
    assert _dialog_key("admin", step, {"frame": True}, closed, open_, controls) != key
    assert _dialog_key("", step, {"frame": True}, closed, open_, [candidate("apple")]) != key


@pytest.mark.parametrize("reveals, named", [([], True), ([{"state_fp": "s", "label": 'Click "Send"'}], False)])
def test_a_press_that_only_showed_a_password_is_not_listed_as_never_pressed(reveals, named):
    meta = '{"tag": "button", "text": "Send", "submits": true}'
    send = ElementCandidate(signature="send", norm_signature="send", label="Send", selector=meta, risk=Risk.SAFE)
    run = RunResult(project="p", start_url="/", config={})
    run.states["s"] = StateNode(fingerprint="s", url_pattern="/a", raw_url="/a", title="", candidates=[send])
    run.skipped_candidates.append({"state_fp": "s", "label": 'Click "Send"', "reason": "max_depth limit reached"})
    run.password_reveals = reveals
    assert bool(never_pressed(run)) is named
