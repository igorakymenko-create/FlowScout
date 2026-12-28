"""Build step 5, first part: a step that asks only to choose is pressed with the guard on; what a form requires is
chosen before the press; typed fields get values of their type."""
import functools
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import pytest

pytest.importorskip("playwright.sync_api")

from flowscout import actions  # noqa: E402
from flowscout.crawler import crawl  # noqa: E402

FIXTURE = (Path(__file__).parent / "fixtures" / "the_internet_form_validation.html").read_bytes()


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


def kind_of(page, html, text="Next"):
    page.set_content(html)
    payload = page.evaluate(actions._DISCOVER_JS)
    return [e for e in payload["candidates"] if e.get("text") == text][0]["formKind"]


RADIO = '<label><input type="radio" name="q">Yes</label>'


@pytest.mark.parametrize("html,kind", [
    (f'<main>{RADIO}<button>Next</button></main>', "choices"),
    ('<main><input type="checkbox"><select><option>a</option></select><input type="hidden"><button>Next</button></main>', "choices"),
    (f'<main>{RADIO}<input name="who"><button>Next</button></main>', "loose"),
    (f'<main>{RADIO}<textarea></textarea><button>Next</button></main>', "loose"),
    (f'<main>{RADIO}<input type="file"><button>Next</button></main>', "loose"),
    (f'<main>{RADIO}<div contenteditable="true">x</div><button>Next</button></main>', "loose"),
    # the button's nearest block holds only a choice, the writing is beside it: still a form that writes
    (f'<main><textarea></textarea><div>{RADIO}<button>Next</button></div></main>', "loose"),
    # the site's search box in the header is not part of the step
    (f'<header><input name="q"></header><main>{RADIO}<button>Next</button></main>', "choices"),
    (f'<div><header><input name="q"></header><div>{RADIO}<button>Next</button></div></div>', "choices"),
    (f'<form method="post">{RADIO}<button>Next</button></form>', "post"),
])
def test_what_a_formless_block_asks_for_decides(page, html, kind):
    assert kind_of(page, html) == kind


def test_only_a_block_that_takes_writing_is_withheld():
    base = {"tag": "button", "inForm": True, "type": "", "role": ""}
    assert actions.structural_form_risk({**base, "formKind": "loose"})
    assert actions.structural_form_risk({**base, "formKind": "choices"}) == ""


@pytest.mark.parametrize("args,value", [
    (("number", "18", "120"), "120"), (("number", "20000", None), "20000"), (("number", None, None), "12345"),
    (("number", "0.5", "2.5"), "2.5"), (("number", "x", None), "12345"), (("date", "2027-03-01", None), "2027-03-01"),
    (("date", None, "2020-12-31"), "2020-12-31"), (("date", None, None), "2026-01-15"), (("time", "13:00", None), "13:00"),
    (("month", None, None), "2026-01"), (("week", None, None), "2026-W03"), (("url", "a", "b"), "https://example.com"),
    (("datetime-local", None, None), "2026-01-15T12:00"), (("text", "1", "2"), None), (("password", None, None), None),
])
def test_a_typed_value_is_inside_min_and_max(args, value):
    assert actions.typed_value(*args) == value


FORM = """<form><input type="checkbox" id="terms" required><label for="terms">I accept the terms</label>
<input type="checkbox" name="news"> <input type="checkbox" name="done" required checked>
<label><input type="radio" name="level" value="easy" required>Easy</label>
<label><input type="radio" name="level" value="hard" required>Hard</label>
<label><input type="radio" name="kept" value="a" required>A</label>
<label><input type="radio" name="kept" value="b" required checked>B</label>
<input type="checkbox" name="hid" required style="display:none"><input type="checkbox" name="off" required disabled>
<input type="checkbox" name="aria" aria-required="true">
<input type="date" name="when"><input type="tel" name="phone" pattern="[0-9]{3}-[0-9]{7}">
<input type="text" name="code" pattern="[A-Z]{2}[0-9]{5}"><input type="text" name="short" maxlength="4" pattern="[a-z]+">
<input type="text" name="long" minlength="30"><input type="file" name="cv" required accept="image/*">
<input type="file" name="extra"><input type="file" name="doc" aria-required="true">
<button type="submit">Send</button></form>"""


def test_what_is_required_is_chosen_named_and_nothing_else(page):
    page.set_content(FORM)
    meta = {"inForm": True, "tag": "button", "type": "submit", "role": "", "id": "", "dataTest": "", "href": "",
            "text": "Send", "textSource": "text", "textIndex": 0}
    ticked: list = []
    summary = actions.fill_enclosing_form(page, meta, {}, ticked=ticked)
    assert [(b["name"], b["label"]) for b in ticked] == [("terms", "I accept the terms"), ("level", "Easy"), ("aria", "on")]
    state = page.evaluate("""() => Object.fromEntries([...document.querySelectorAll('input')].filter(i => i.type !== 'file')
        .map(i => [i.name || i.id, ['checkbox','radio'].includes(i.type) ? i.checked : i.value]).reverse())""")
    assert state["terms"] and state["level"] and state["aria"] and not state["news"] and not state["hid"] and not state["off"]
    assert page.is_checked("input[value=b]") and not page.is_checked("input[value=a]")
    assert state["when"] == "2026-01-15" and state["phone"] == "555-1234567" and state["code"] == "AB12345"
    assert state["short"] == "flow" and len(state["long"]) == 30
    files = page.evaluate("() => Object.fromEntries([...document.querySelectorAll('input[type=file]')].map(i => [i.name, [...i.files].map(f => f.name)]))")
    assert files == {"cv": ["flowscout.png"], "extra": [], "doc": ["flowscout.txt"]}
    assert summary["cv"] == "(file)" and "extra" not in summary


class _Forms(BaseHTTPRequestHandler):
    got: list = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(FIXTURE)))
        self.end_headers()
        self.wfile.write(FIXTURE)

    def do_POST(self):
        self.got.append(parse_qs(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()))
        body = b"<!doctype html><title>Created</title><h1>Account created</h1>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_the_copy_of_the_internets_form_is_submitted_and_the_consent_is_named():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Forms)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    del _Forms.got[:]
    try:
        run = crawl({"project": "f", "start_url": f"http://127.0.0.1:{server.server_address[1]}/form_validation",
                     "allow_mutating": True, "allowed_domains": ["127.0.0.1"], "semantic_dedup": {"enabled": False},
                     "guest": True,
                     "limits": {"max_depth": 1, "max_breadth_per_state": 8, "max_states": 4, "max_flows": 10}})
    finally:
        server.shutdown()
    assert _Forms.got, [(t.action_label, t.outcome, t.detail) for f in run.flows for t in f.transitions]
    sent = _Forms.got[0]
    assert sent["terms"] == ["on"] and sent["username"] == ["flowscout1"] and sent["age"] == ["120"]
    labels = [t.action_label for f in run.flows for t in f.transitions]
    assert any("terms ticked by FlowScout" in label for label in labels), labels
    assert all("terms" not in t.form_fields for f in run.flows for t in f.transitions)   # codegen types into these
