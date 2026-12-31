"""Item 14: a control of the page's frame is pressed once for the site, and once more after a step that changed data.
The start page is pressed whole before any of what it leads to is walked, so what the menu reaches is one press away."""
import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from flowscout import crawler
from flowscout.actions import describe_action
from flowscout.crawler import _frame_control, _order_for, _settle_same, _since, crawl
from flowscout.models import (MAX_FLOWS_SKIP, MAX_FLOWS_STOP, SAME_OPENING, ElementCandidate, Flow, FlowStatus, Risk, RunResult,
                              StateNode, Transition)
from flowscout.report import render_html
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

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(303)
            self.send_header("Location", "/saved")
            self.end_headers()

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
        return crawl({"project": "frame", "start_url": f"http://{host}/", "allowed_domains": [host],
                      "allow_mutating": True, **more})


def page(title, main="", menu="", extra=""):
    head = f"<header>{menu}</header>" if menu else ""
    return f"<html><body>{head}<main><h1>{title}</h1>{main}</main>{extra}</body></html>"


def link(to, text):
    return f'<a href="{to}">{text}</a>'


MENU = link("/a", "Audit") + " " + link("/b", "Academy") + " " + link("/c", "Tools")


def site(menu=MENU, **mains):
    names = {"/": "Start", "/a": "Audit", "/b": "Academy", "/c": "Tools"}
    return {path: page(name, mains.get(path.strip("/") or "start", ""), menu) for path, name in names.items()}


def presses(run, label):
    """The steps that press `label`, as (length of the path up to and with it)."""
    found = {}
    for f in run.flows:
        for i, t in enumerate(f.transitions):
            if t.action_label.startswith((f'Open "{label}"', f'Click "{label}"')):
                found[id(t)] = i + 1
    return sorted(found.values())


def test_a_menu_link_is_pressed_once_and_is_one_press_away():
    run = walked(site())
    for label in ("Audit", "Academy", "Tools"):
        assert presses(run, label) == [1], label
    assert all(len(f.transitions) == 1 for f in run.flows)
    left = {e["label"] for e in run.menu_seen}
    assert {w.split('"')[1] for w in left} == {"Audit", "Academy", "Tools"}   # among them the link to its own page
    assert "Menu, header and footer:" in render_html(run)
    assert RunResult.from_json(run.to_json()).menu_seen == run.menu_seen


def test_a_page_reached_by_an_earlier_link_is_still_one_press_away():
    run = walked({"/": page("Start", link("/a", "First") + link("/b", "Second")),
                  "/a": page("A", link("/b", "On to B")), "/b": page("B", link("/c", "Deeper")), "/c": page("C")})
    deeper = [f for f in run.flows if f.transitions[-1].action_label .startswith('Open "Deeper"')]
    assert [len(f.transitions) for f in deeper] == [2]


def test_frame_controls_take_none_of_the_pages_places():
    pages = site(start=link("/d", "Own one") + link("/e", "Own two"))
    pages["/d"], pages["/e"] = page("D"), page("E")
    run = walked(pages, limits={"max_breadth_per_state": 1})
    assert [presses(run, label) for label in ("Audit", "Academy", "Tools")] == [[1], [1], [1]]
    assert presses(run, "Own one") == [1] and presses(run, "Own two") == []


def test_the_order_of_a_page_with_a_menu_still_leaves_known_repeats_to_the_end():
    def c(n, frame=False):
        return ElementCandidate(signature=n, norm_signature=n, label=n, risk=Risk.SAFE,
                                selector=json.dumps({"frame": True} if frame else {}))
    node = StateNode(fingerprint="f", url_pattern="u", raw_url="u", title="",
                     candidates=[c("menu", frame=True), c("seen"), c("one"), c("two")])
    run = RunResult(project="t", start_url="u", config={})
    assert _order_for(node, 8, run, {"seen"}) == [0, 2, 3, 1]
    assert _order_for(node, 8, run, {"menu"}) == [1, 2, 3, 0]
    assert _order_for(node, 2, run, {"seen"}) == [0, 2, 3]                 # the menu takes none of the two places


def test_after_a_step_that_changed_data_the_menu_is_pressed_once_more():
    form = '<form method="post" action="/save"><button>Save</button></form>'
    pages = site(start=form)
    pages["/saved"] = page("Saved", link("/two", "Next page"), MENU)
    pages["/two"] = page("Two", "", MENU)
    run = walked(pages)
    for label in ("Audit", "Academy", "Tools"):
        # From the start; and since the save: first from the page the walk reached it on, and once more from the
        # nearer page it came back to (a shorter way is pressed again, for the routes).
        assert presses(run, label) == [1, 2, 3], label


class _T:
    def __init__(self, risk=Risk.SAFE, sent=False, choice=False, stored=None):
        self.risk, self.sent_data, self.is_choice, self.storage_changed = risk, sent, choice, stored


def test_what_starts_the_count_again():
    """Only a step that sent data. A risky word, or an answer kept in the browser, resets nothing."""
    saved, sent, stored = _T(Risk.MUTATING), _T(sent=True), _T(choice=True, stored=["k"])
    assert _since([]) is None
    assert _since([_T(), saved, stored, _T(choice=True), _T(stored=["k"])]) is None
    assert _since([_T(), sent, _T()]) == id(sent)
    assert _since([sent, saved, stored]) == id(sent)


def test_what_is_a_frame_control():
    def c(frame=True, risk=Risk.SAFE, choice=False):
        return ElementCandidate(signature="x", selector=json.dumps({"frame": frame} if frame else {}), label="x", norm_signature="x",
                                risk=risk, is_choice=choice)
    assert _frame_control(c())
    assert _frame_control(c(frame=False)) is None
    assert _frame_control(c(risk=Risk.MUTATING)) is None
    assert _frame_control(c(choice=True)) is None


PANEL = """<script>function panel() { const d = document.createElement('p');
d.innerHTML = '<a href="/c">Help page</a>'; document.querySelector('main').append(d); }</script>"""


def test_a_frame_button_that_opens_the_same_is_walked_once():
    menu = '<button type="button" onclick="panel()">Help</button>'
    pages = {"/": page("Start", link("/a", "First") + link("/b", "Second"), menu, PANEL),
             "/a": page("A", "", menu, PANEL), "/b": page("B", "", menu, PANEL), "/c": page("C", "", menu, PANEL)}
    run = walked(pages)
    said = [f for f in run.flows if f.dedup_reason.startswith(SAME_OPENING)]
    assert said and all(f.status == FlowStatus.DUPLICATE and f.duplicate_of for f in said)
    by_id = {f.id: f for f in run.flows}
    assert all(f"flow #{f.duplicate_of}:" in f.dedup_reason and by_id[f.duplicate_of] is not f for f in said)
    assert "Opens the same as path #" in render_html(run)


JUMP = """<header><a href="#" onclick="location.href='/home'; return false">Home</a></header>"""


def test_a_link_whose_address_names_no_page_is_pressed_on_every_page():
    def with_jump(title, main=""):
        return f"<html><body>{JUMP}<main><h1>{title}</h1>{main}</main></body></html>"
    pages = {"/": with_jump("Start", link("/a", "First")), "/a": with_jump("A", link("/b", "Second")),
             "/b": with_jump("B", link("/c", "Third")), "/c": with_jump("C"),
             "/home": "<html><body><main><h1>Home</h1></main></body></html>"}
    run = walked(pages)
    assert len(presses(run, "Home")) == 4
    assert run.menu_seen == []


def test_the_limit_on_paths_names_what_waited():
    pages = site(start=link("/a", "A1") + link("/b", "B1"), a=link("/c", "A2"), b=link("/c", "B2"))
    run = walked(pages, limits={"max_flows": 2, "max_depth": 5})
    assert any(c.message.startswith(MAX_FLOWS_STOP) for c in run.checkpoints)
    assert len(run.flows) == 2 and all(f.status == FlowStatus.BLOCKED and f.resumable for f in run.flows)
    assert all("before this page was walked" in f.dedup_reason for f in run.flows)
    waited = next(n for n in run.states.values() if n.url_pattern.endswith("/b"))
    assert waited.discovered_by_flow == 2
    assert any(e["reason"] == MAX_FLOWS_SKIP and "B2" in e["label"] for e in run.skipped_candidates)


def step(n):
    return Transition(from_fp="a", to_fp="b", action_label=n, action_norm_signature=n, risk=Risk.SAFE)


def test_a_path_is_numbered_after_the_one_that_walked_it_or_stands_alone():
    opening, lone = step("open"), step("lone")
    def f(n, steps, status=FlowStatus.UNIQUE):
        return Flow(id=n, status=status, duplicate_of=None, dedup_reason="x", transitions=steps, end_state_fp="b")
    run = RunResult(project="t", start_url="u", config={})
    later, second = f(1, [step("other")], FlowStatus.DUPLICATE), f(2, [step("p")], FlowStatus.DUPLICATE)
    run.flows = [later, second, f(3, [opening], FlowStatus.DUPLICATE), f(4, [opening, step("in")])]
    run.pending_same = [(later, opening, SAME_OPENING), (second, lone, SAME_OPENING)]
    _settle_same(run)
    assert (later.duplicate_of, later.dedup_reason) == (4, f"{SAME_OPENING} as flow #4: walked there")
    assert (second.status, second.duplicate_of) == (FlowStatus.UNIQUE, None)
    assert run.pending_same == []


CART = """<header><button type="button" onclick="cart()">Cart</button></header><script>function cart() {
if (document.getElementById('panel')) return; const d = document.createElement('p'); d.id = 'panel';
d.innerHTML = '<a href="/help">Cart help</a>'; document.querySelector('main').append(d); }</script>"""


def shop():
    """The header's panel is pressed before the page's own link, so the walk first reaches /cart through it."""
    return {"/": page("Start", link("/item", "Item")),
            "/item": f'<html><body>{CART}<main><h1>Item</h1>{link("/basket", "Add")}</main></body></html>',
            "/basket": page("Basket", link("/pay", "Checkout")), "/pay": page("Pay"), "/help": page("Help")}


def names(flow):
    return [t.action_label.split('"')[1] for t in flow.transitions]


def test_the_kept_path_takes_the_shorter_recorded_way():
    run = walked(shop())
    (pay,) = [f for f in run.flows if names(f)[-1] == "Checkout" and f.status == FlowStatus.UNIQUE]
    assert names(pay) == ["Item", "Add", "Checkout"]
    assert any(names(f) == ["Item", "Cart", "Cart help"] for f in run.flows)        # the panel is still walked
    assert run.failed_steps == []


def test_a_way_that_ends_somewhere_else_leaves_the_path_as_it_was(monkeypatch):
    real = crawler._run_path

    def elsewhere(browser, config, path, *a, **kw):
        result = real(browser, config, path, *a, **kw)
        if [t.action_label.split('"')[1] for t in path] == ["Item", "Add", "Checkout"]:
            result = result._replace(fp="another page")
        return result

    monkeypatch.setattr(crawler, "_run_path", elsewhere)
    run = walked(shop())
    (pay,) = [f for f in run.flows if names(f)[-1] == "Checkout" and f.status == FlowStatus.UNIQUE]
    assert names(pay) == ["Item", "Cart", "Add", "Checkout"]


def test_a_link_to_the_page_it_stands_on_is_not_pressed():
    menu = link("/", "Home") + " " + link("/a", "Audit")
    run = walked({"/": page("Start", "", menu), "/a": page("Audit", "", menu)})
    assert presses(run, "Home") == [2]                  # from the other page; never from the start page itself
    assert any(e["label"].startswith('Open "Home"') for e in run.menu_seen)


def test_a_press_seen_in_the_menu_is_not_reported_as_never_made():
    meta = {"tag": "button", "text": "Send", "submits": True}
    control = ElementCandidate(signature="send", norm_signature="send", label="Send", risk=Risk.SAFE,
                               selector=json.dumps(meta))
    run = RunResult(project="t", start_url="u", config={})
    run.states["f"] = StateNode(fingerprint="f", url_pattern="u", raw_url="u", title="", candidates=[control])
    label = describe_action(meta, None)
    run.skipped_candidates = [{"state_fp": "f", "label": label, "reason": MAX_FLOWS_SKIP, "risk": "safe"}]
    assert [e["control"] for e in never_pressed(run)] == [label]
    run.menu_seen = [{"state_fp": "f", "label": label}]
    assert never_pressed(run) == []


def shortened(monkeypatch, paths):
    """_shorten over hand-made paths, each a list of (from, name, to[, changes data]); every replay arrives."""
    run = RunResult(project="t", start_url="u", config={})
    for fp in ("start", "panel", "item", "other", "cart", "end"):
        run.states[fp] = StateNode(fingerprint=fp, url_pattern=fp, raw_url=fp, title="")
    for number, steps in enumerate(paths, 1):
        taken = [Transition(from_fp=a, to_fp=b, action_label=n, action_norm_signature=n,
                            risk=Risk.MUTATING if more else Risk.SAFE) for a, n, b, *more in steps]
        run.flows.append(Flow(id=number, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="x",
                              transitions=taken, end_state_fp=taken[-1].to_fp))
    monkeypatch.setattr(crawler, "_run_path", lambda browser, config, way, *a, **k:
                        SimpleNamespace(fp=way[-1].to_fp))
    crawler._shorten(None, {}, run, {}, "default")
    return [t.action_label for t in run.flows[0].transitions]


LONG = [("start", "item", "item"), ("item", "panel", "panel"), ("panel", "add", "cart"), ("cart", "pay", "end")]
DIRECT = [("start", "item", "item"), ("item", "add direct", "cart")]


def test_a_shorter_way_never_leaves_out_a_step_that_changes_data(monkeypatch):
    long = [LONG[0], ("item", "save", "panel", True), *LONG[2:]]
    paths = [long, DIRECT, [*long[:3], ("cart", "y", "other")]]     # both left-out presses are made here too
    assert shortened(monkeypatch, paths) == ["item", "save", "add", "pay"]


def test_a_shorter_way_never_leaves_a_control_that_no_path_presses(monkeypatch):
    assert shortened(monkeypatch, [LONG, DIRECT]) == ["item", "panel", "add", "pay"]
    elsewhere = [("start", "item", "item"), ("item", "panel", "panel"), ("panel", "add", "cart"), ("cart", "y", "other")]
    assert shortened(monkeypatch, [LONG, DIRECT, elsewhere]) == ["item", "add direct", "pay"]
