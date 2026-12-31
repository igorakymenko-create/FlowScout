"""Item 16: with allow_mutating off, the buttons of a step-through page are pressed although a script sends their form
(a questionnaire that stays in the browser until its end). Every condition that holds them back is tried here."""
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout.actions import discover_candidates
from flowscout.crawler import crawl
from flowscout.models import FlowStatus, Risk
from flowscout.report import render_html

sync_api = pytest.importorskip("playwright.sync_api")


def b(name):
    return f'<button type="button">{name}</button>'


MOVERS = b("Next Question") + b("Previous Section")
NOTES = '<textarea placeholder="Notes"></textarea>'


def block(buttons, fields=NOTES):
    return f"<main><div>{buttons}{fields}</div></main>"


class _Socket:
    def __init__(self, closed):
        self.closed = closed

    def is_closed(self):
        return self.closed


def held(html, sockets=(), watched=True, block_forms=True, setup=None):
    """{button: held back} of a page."""
    with sync_api.sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        if watched:
            page._flowscout_sockets = list(sockets)
        page.set_content(html)
        if setup:
            setup(page)
        found = discover_candidates(page, "t.test", ["t.test"], block_forms=block_forms)[0]
        browser.close()
    return {c.label: c.risk != Risk.SAFE for c in found}


def all_held(said):
    return said and all(said.values())


def test_two_buttons_that_move_between_parts_release_the_page():
    said = held(block(b("Strategy") + b("Team") + MOVERS + b("4")))
    assert said == {"Strategy": False, "Team": False, "Next Question": False, "Previous Section": False, "4": False}


def test_one_button_beside_text_fields_stays_held():
    for one in ("Next", "Submit enquiry", "Continue"):
        assert all_held(held(block(b(one)))), one
    assert all_held(held(block(b("Next") + b("Team"))))                    # one that moves is not two
    assert all_held(held(block(b("Strategy") + b("Team"))))                # nor are two that do not


def test_a_progress_mark_releases_two_buttons_and_not_one():
    for mark in ('<progress value="1" max="4"></progress>', '<div role="progressbar" style="height:5px">.</div>',
                 "<p>Question 3 of 40</p>"):
        assert not any(held(mark + block(b("Yes") + b("No"))).values()), mark
        assert all_held(held(mark + block(b("Yes")))), mark
    assert all_held(held("<p>3 items of 40</p>" + block(b("Yes") + b("No"))))


@pytest.mark.parametrize("fields", [
    '<textarea>a note</textarea>', '<input value="x">', '<input><div contenteditable="true">x</div>',
    '<input type="password">', '<input autocomplete="cc-number">', '<input name="cardNumber">',
    '<input placeholder="CVV">'])
def test_a_field_that_holds_something_or_takes_a_secret_holds_the_buttons(fields):
    assert all_held(held(block(MOVERS, fields)))


def test_a_chosen_file_holds_the_buttons(tmp_path):
    (tmp_path / "a.txt").write_text("x")
    page = block(MOVERS, '<input type="file">')
    assert not any(v for k, v in held(page).items() if k in ("Next Question", "Previous Section"))
    said = held(page, setup=lambda p: p.set_input_files("input[type=file]", str(tmp_path / "a.txt")))
    assert said["Next Question"] and said["Previous Section"]


def test_an_open_web_socket_holds_them_and_a_page_nobody_watched_is_taken_to_have_one():
    page = block(MOVERS)
    assert all_held(held(page, sockets=[_Socket(True), _Socket(False)]))
    assert all_held(held(page, watched=False))
    assert not any(held(page, sockets=[_Socket(True)]).values())


def test_a_real_forms_submit_and_a_held_word_stay_held():
    said = held('<main><form><button>Next</button><button>Back</button><input></form></main>')
    assert all_held(said)
    said = held(block(MOVERS + b("Delete answers")))
    assert said["Delete answers"] and not said["Next Question"]


def test_a_block_too_large_to_look_through_is_not_called_empty():
    large = "<main><form>" + MOVERS + NOTES + "<span>.</span>" * 210 + "</form></main>"
    assert all_held(held(large))
    assert not any(held(large.replace("<span>.</span>", "")).values())        # a small one of the same kind is


def test_the_buttons_of_a_real_form_do_not_make_the_page_a_step_through():
    said = held('<main><form><button>Next</button><button>Back</button></form></main>' + block(b("Yes") + b("No")))
    assert said["Yes"] and said["No"]


PAGE = """<html><body><main><h1>Audit</h1><div><p id="part">one</p><textarea placeholder="Notes"></textarea>
<button type="button" onclick="part.textContent='two'; if (!document.getElementById('hint')) this.insertAdjacentHTML('afterend', '<button type=button id=hint>Hint</button>')">Next Question</button>
<button type="button" onclick="part.textContent='one'">Previous Section</button>
<button type="button" onclick="fetch('/save', {method: 'POST', body: document.querySelector('textarea').value})">
Rate 5</button></div></main></body></html>"""


@contextmanager
def serving(posted):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(PAGE.encode())

        def do_POST(self):
            posted.append(self.path)
            self.send_response(200)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    host = f"127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield host
    finally:
        server.shutdown()
        server.server_close()


def test_a_walk_presses_them_types_nothing_and_leaves_what_tried_to_send():
    posted: list = []
    with serving(posted) as host:
        run = crawl({"project": "steps", "start_url": f"http://{host}/", "allowed_domains": [host],
                     "allow_mutating": False, "limits": {"max_depth": 4}})
    steps = [t for f in run.flows for t in f.transitions]
    names = {t.action_label.split('"')[1] for t in steps}
    assert {"Next Question", "Previous Section", "Rate 5"} <= names
    assert posted == []                                                    # the guard stopped it
    assert not any(t.form_fields for t in steps)
    sent = {id(t) for t in steps if t.blocked_requests}
    assert len(sent) == 1
    assert any("tried to send" in s["reason"] for s in run.skipped_candidates)
    html = render_html(run)
    assert "Step-through pages:" in html and "Tried to send, was stopped and was not pressed again:" in html


ASK = """<html><body><main><div id="q"></div></main><script>let n = 1; function draw() {
q.innerHTML = '<h2>Question ' + n + ' of 9</h2><label><input type="radio" name="r' + n + '" value="y">Yes ' + n + '</label>'
+ '<label><input type="radio" name="r' + n + '" value="n">No ' + n + '</label><input placeholder="Why">'
+ '<button type="button" onclick="n++; draw()">Next</button><button type="button">Back</button>'; } draw();</script></body></html>"""


def test_the_report_says_where_a_questionnaire_was_left(monkeypatch):
    monkeypatch.setitem(globals(), "PAGE", ASK)
    with serving([]) as host:
        run = crawl({"project": "ask", "start_url": f"http://{host}/", "allowed_domains": [host],
                     "allow_mutating": False, "limits": {"max_depth": 8, "max_wizard_steps": 2, "max_flows": 20}})
    said = [f.dedup_reason for f in run.flows if f.status == FlowStatus.BLOCKED]
    assert any("questionnaire was walked for 2 steps" in s for s in said), (said, [c.detail[:300] for c in run.checkpoints])
