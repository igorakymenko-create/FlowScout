"""A word does not withhold what behaves as a choice: one of a group, choosing it deselects another, nothing is sent.
Behaviour or role decides, never the look."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout import actions, choice_proof
from flowscout.models import ElementCandidate, Risk, RunResult

PICK_ONE = "t => { [...t.parentElement.children].forEach(o => o.classList.remove('on')); t.classList.add('on'); }"
TOGGLE = "t => t.classList.toggle('on')"


def tiles(names, on_click=PICK_ONE, marked=0, extra=""):
    inner = "".join(f'<div class="tile{" on" if i == marked else ""}">{n}</div>' for i, n in enumerate(names))
    return (f'<!doctype html><style>.tile{{cursor:pointer;display:inline-block;padding:9px}}</style><div>{inner}</div>{extra}'
            f"<script>document.querySelectorAll('.tile').forEach(t => t.addEventListener('click', () => ({on_click})(t)));</script>")


NAMES = ["General", "Website", "Payment Problem", "Ideas"]


@pytest.fixture()
def page():
    sync_api = pytest.importorskip("playwright.sync_api")
    pw = sync_api.sync_playwright().start()
    try:
        browser = pw.chromium.launch()
    except Exception as exc:
        pw.stop()
        pytest.skip(f"Chromium unavailable: {exc}")
    yield browser.new_page()
    browser.close()
    pw.stop()


def proof(page, html, text="Payment Problem", **config):
    page.route("http://app.test/**", lambda r: r.fulfill(body=html if r.request.method == "GET" else "",
                                                          content_type="text/html"))
    page.goto("http://app.test/")
    run = RunResult(project="p", start_url="http://app.test/", config={"allowed_domains": ["app.test"], **config})
    meta = {"tag": "div", "role": "", "textIndex": 0, "dataTest": "", "id": "", "href": "", "text": text, "type": ""}
    return choice_proof.shown_by_pressing(page, meta, run)


@pytest.mark.parametrize("marked", [0, 3, -1], ids=["first marked", "last marked", "none marked"])
def test_one_of_a_group_is_shown_by_pressing_two_others(page, marked):
    assert proof(page, tiles(NAMES, marked=marked)) is True
    assert "on" not in page.locator(".tile", has_text="Payment Problem").get_attribute("class")    # itself not pressed


def test_aria_marks_count_as_the_look_does_not(page):
    aria = "t => { [...t.parentElement.children].forEach(o => o.setAttribute('aria-selected', o === t)); }"
    assert proof(page, tiles(NAMES, aria, marked=-1)) is True


@pytest.mark.parametrize("html,why", [
    (tiles(NAMES, TOGGLE), "several can be chosen at once"),
    (tiles(NAMES, "t => {}"), "it only looks like a choice: nothing changes"),
    (tiles(NAMES, "t => t.classList.add('on')"), "a mark is added and never taken back"),
    (tiles(NAMES, f"t => {{ ({PICK_ONE})(t); fetch('/save', {{method: 'POST'}}).catch(() => 0); }}"), "it sends"),
    (tiles(NAMES, f"t => {{ ({PICK_ONE})(t); history.pushState({{}}, '', '/next'); }}"), "it leaves the page"),
    (tiles(NAMES, f"t => {{ ({PICK_ONE})(t); t.parentElement.children[2].classList.toggle('x'); }}"), "it changes the rest"),
    (tiles(NAMES, f"t => t.textContent === 'Website' ? t.parentElement.querySelectorAll('.on').forEach(o => "
                  f"o.classList.remove('on')) : ({PICK_ONE})(t)"), "the second only clears"),
    (tiles(["General", "Payment Problem"]), "a group of two cannot be shown"),
    (tiles(["General", "Pay", "Payment Problem", "Delete"]), "no two members without such words"),
], ids=lambda v: v if " " in str(v) and "<" not in str(v) else "page")
def test_what_is_not_shown_stays_withheld(page, html, why):
    assert proof(page, html) is False, why


def test_members_that_are_buttons_or_hold_a_link_are_not_pressed(page):
    html = tiles(NAMES).replace('<div class="tile">Website</div>', '<div class="tile" role="button">Website</div>')
    html = html.replace('<div class="tile">Ideas</div>', '<div class="tile"><a href="/x">Ideas</a></div>')
    assert proof(page, html) is False


def test_a_telemetry_export_is_not_a_submit(page):
    send = f"t => {{ ({PICK_ONE})(t); fetch('/v1/traces', {{method: 'POST'}}).catch(() => 0); }}"
    assert proof(page, tiles(NAMES, send)) is True


def cand(**over):
    meta = {"tag": "div", "role": "", **over.pop("meta", {})}
    return ElementCandidate(**{"signature": "s", "norm_signature": "s", "label": "Payment Problem",
                               "selector": json.dumps(meta), "risk": Risk.MUTATING, "is_choice": True,
                               "discovered_via": "handler", "risk_reason": "matches mutating keyword 'pay'", **over})


def test_only_a_plain_handler_tile_withheld_for_a_word_is_probed():
    assert choice_proof.may_be_tile(cand())
    for no in (cand(risk=Risk.SAFE), cand(is_choice=False), cand(discovered_via="markup"), cand(meta={"tag": "button"}),
               cand(meta={"tag": "a"}), cand(meta={"role": "button"}), cand(meta={"submits": True}),
               cand(risk_reason="a button of a form that may send data")):
        assert not choice_proof.may_be_tile(no)


def built(el):
    base = {"dataTest": "", "id": "", "text": "", "href": "", "role": "", "type": "", "textIndex": 0}
    return actions._build_candidate({**base, **el}, "markup", "app.test", ["app.test"], None, set())[0]


def test_a_radio_and_a_tab_are_choices_by_role_and_a_checkbox_is_not():
    for el in ({"tag": "radio", "radioGroup": "m", "radioValue": "c", "text": "Pay by card"},
               {"tag": "role-radio", "roleGroup": "m", "roleAccessibleName": "Pay by card"},
               {"tag": "role-tab", "roleGroup": "t", "roleAccessibleName": "Purchase history"}):
        assert built(el).risk == Risk.SAFE, el
    assert built({"tag": "checkbox", "checkboxName": "n", "checkboxValue": "1", "text": "Save my card"}).risk == Risk.MUTATING
    assert built({"tag": "select", "selectValue": "d", "text": "Delete", "id": "act"}).risk == Risk.MUTATING
    assert built({"tag": "radio", "radioGroup": "m", "radioValue": "c", "text": "Log out"}).risk == Risk.DESTRUCTIVE


CONTACT = """<!doctype html><title>Contact</title><form method="post" action="/contact"><input name="n">
<div><div class="tile on">General</div><div class="tile">Website</div><div class="tile">Payment Problem</div></div>
<div><div class="act">Refresh</div><div class="act">Export</div><div class="act">Pay now</div></div>
<button type="submit">Send</button></form><style>.tile,.act{cursor:pointer;display:inline-block;padding:9px}</style>
<script>document.querySelectorAll('.tile').forEach(t => t.onclick = () => {
  t.parentElement.querySelectorAll('.tile').forEach(o => o.classList.remove('on')); t.classList.add('on'); });
document.querySelectorAll('.act').forEach(t => t.onclick = () => {});</script>"""


def test_the_crawl_presses_the_tile_and_not_the_action_that_only_stands_in_a_row():
    pytest.importorskip("playwright.sync_api")
    from flowscout.crawler import crawl
    seen: list = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            data = CONTACT.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            seen.append(self.path)

    server = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        run = crawl({"project": "t", "start_url": f"http://127.0.0.1:{server.server_address[1]}/", "allow_mutating": False,
                     "allowed_domains": ["127.0.0.1"], "semantic_dedup": {"enabled": False},
                     "limits": {"max_depth": 1, "max_breadth_per_state": 12, "max_states": 4, "max_flows": 20}})
    finally:
        server.shutdown()
    pressed = {t.action_label for f in run.flows for t in f.transitions}
    assert 'Click "Payment Problem"' in pressed, pressed
    assert 'Click "Pay now"' not in pressed and any("Pay now" in s["label"] for s in run.skipped_candidates)
    assert seen == [] and "choice_proofs" not in run.to_json()
