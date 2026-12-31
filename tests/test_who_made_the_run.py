"""The report says who walked, by the name the user gave: "signed in" only where a sign-in form was sent and got
through, and never a login or a password."""
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout.crawler import crawl
from flowscout.models import Flow, FlowStatus, Risk, RunResult, StateNode, Transition
from flowscout.personas import who
from flowscout.report import render_html

LOGIN = {"username": "${credentials.username}", "password": "${credentials.password}"}


def step(frm, to, fields=(), made_up=()):
    return Transition(from_fp=frm, to_fp=to, action_label="Go", action_norm_signature=f"go-{frm}-{to}",
                      risk=Risk.SAFE, form_fields=list(fields), made_up_fields=list(made_up))


def run_of(steps_of_paths, pages=("login",), **config):
    run = RunResult(project="t", start_url="http://app.test/", config=config)
    for fp in ("login", "in", "about"):
        run.states[fp] = StateNode(fingerprint=fp, url_pattern=fp, raw_url=fp, title="")
    run.sign_in_pages = None if pages is None else list(pages)
    for number, (persona, steps) in enumerate(steps_of_paths, 1):
        run.flows.append(Flow(id=number, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", persona=persona,
                              transitions=steps, end_state_fp=steps[-1].to_fp))
    return run


def sign_in(to="in"):
    return step("login", to, ["username", "password"])


def said(run):
    return who(run)


def test_no_credentials_is_a_guest():
    assert said(run_of([("default", [step("login", "about")])])) == {"default": "Guest (not signed in)"}


def test_a_saved_session_is_said():
    assert said(run_of([], storage_state="auth.json")) == {"default": "Signed in with a saved session"}
    assert said(run_of([], storage_state="auth.json", guest=True)) == {"default": "Guest (not signed in)"}


def test_a_card_number_signs_nobody_in():
    run = run_of([("default", [step("login", "about")])], credentials={"creditCardNumber": "x"})
    assert said(run) == {"default": "Guest (not signed in)"}


def test_signed_in_by_the_name_the_user_gave():
    run = run_of([("admin", [sign_in()])], personas=[{"name": "admin", "credentials": LOGIN}])
    assert said(run) == {"admin": "Signed in as: admin"}


def test_a_user_with_no_name_is_not_called_default():
    run = run_of([("default", [sign_in()])], credentials=LOGIN)
    assert said(run) == {"default": "Signed in (the user was given no name)"}


def test_a_name_that_is_one_of_the_values_is_left_out():
    name = "${credentials.username}"
    run = run_of([(name, [sign_in()])], personas=[{"name": name, "credentials": LOGIN}])
    assert said(run) == {name: "Signed in (the user was given no name)"}


@pytest.mark.parametrize("key", ["password", "Passwd", "user_pwd"])
def test_no_sign_in_form_sent_is_not_signed_in(key):
    run = run_of([("admin", [step("login", "about")])], personas=[{"name": "admin", "credentials": {key: "x"}}])
    assert said(run) == {"admin": "Guest (not signed in): no sign-in form was sent as admin"}


def test_a_refused_sign_in_is_said_unless_another_worked():
    people = [{"name": "admin", "credentials": LOGIN}]
    assert said(run_of([("admin", [sign_in("login")])], personas=people)) == {
        "admin": "Guest (not signed in): signing in as admin failed"}
    assert said(run_of([("admin", [sign_in("login")]), ("admin", [sign_in()])], personas=people)) == {
        "admin": "Signed in as: admin"}


def test_made_up_values_and_a_form_on_a_page_without_a_password_are_no_sign_in():
    people = [{"name": "admin", "credentials": LOGIN}]
    for attempt in (step("login", "in", ["password"], made_up=["password"]), step("about", "in", ["q"]),
                    step("login", "in"), step("login", None, ["password"])):
        assert "no sign-in form" in said(run_of([("admin", [attempt])], personas=people))["admin"]


def test_the_form_coming_back_is_said_with_the_path():
    people = [{"name": "admin", "credentials": LOGIN}]
    run = run_of([("admin", [sign_in()]), ("admin", [sign_in(), step("in", "login")]),
                  ("admin", [sign_in(), step("in", "login")])], personas=people)
    assert said(run) == {"admin": "Signed in as: admin. The sign-in form came back on path #2: signed out, or the "
                                  "session was lost"}


def test_a_run_that_did_not_record_it_does_not_claim_it():
    run = run_of([("admin", [sign_in()])], pages=None, personas=[{"name": "admin", "credentials": LOGIN}])
    assert said(run) == {"admin": "Credentials given as admin; signing in was not recorded"}


def test_one_users_sign_in_is_not_anothers():
    run = run_of([("admin", [sign_in()]), ("guest", [step("login", "about")])],
                 personas=[{"name": "admin", "credentials": LOGIN}, {"name": "guest", "guest": True}])
    assert said(run) == {"admin": "Signed in as: admin", "guest": "Guest (not signed in)"}
    html = render_html(run)
    assert "<b>run by</b> Signed in as: admin · Guest (not signed in)" in html
    assert '<span class="risk-chip risk-neutral">Signed in as: admin</span>' in html
    assert '<span class="risk-chip risk-neutral">Guest (not signed in)</span>' in html


def test_another_users_sign_in_does_not_count_for_one_who_sent_none():
    run = run_of([("admin", [sign_in()]), ("editor", [step("login", "about")])],
                 personas=[{"name": "admin", "credentials": LOGIN}, {"name": "editor", "credentials": LOGIN}])
    assert said(run)["editor"] == "Guest (not signed in): no sign-in form was sent as editor"


def test_one_user_is_said_once_in_the_header():
    html = render_html(run_of([("default", [sign_in()])], credentials=LOGIN))
    assert "<b>run by</b> Signed in (the user was given no name)" in html
    assert '<span class="risk-chip risk-neutral">' not in html
    assert "credentials supplied" not in html


def test_the_pages_that_ask_for_a_password_are_saved_and_read_back():
    run = run_of([("default", [sign_in()])])
    assert RunResult.from_json(run.to_json()).sign_in_pages == ["login"]
    run.sign_in_pages = []                  # recorded, and no page asks: not the same as not recorded
    assert RunResult.from_json(run.to_json()).sign_in_pages == []
    run.sign_in_pages = None
    assert "sign_in_pages" not in run.to_json()
    assert RunResult.from_json(run.to_json()).sign_in_pages is None


FORM = """<html><body><h1>Sign in</h1><form method="get" action="{action}">
<input name="username" placeholder="Name"> <input name="password" type="password"> <button>Sign in</button>
</form></body></html>"""


@contextmanager
def serving(accepts):
    pages = {"/": FORM.format(action="/in" if accepts else "/"),
             "/in": '<html><body><h1>In</h1><a href="/about">About</a></body></html>',
             "/about": '<html><body><h1>About</h1><a href="/">Start</a></body></html>'}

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


@pytest.mark.parametrize("accepts, expected", [(True, "Signed in as: admin"),
                                               (False, "Guest (not signed in): signing in as admin failed")])
def test_a_walk_tells_a_sign_in_from_a_refused_one(accepts, expected):
    with serving(accepts) as host:
        run = crawl({"project": "who", "start_url": f"http://{host}/", "allowed_domains": [host],
                     "allow_mutating": True,
                     "personas": [{"name": "admin", "credentials": {"username": "zq-login-name",
                                                                    "password": "zq-secret-word"}}]})
    assert who(run)["admin"].startswith(expected)
    html = render_html(run)
    assert f"<b>run by</b> {expected}" in html
    assert "zq-login-name" not in html and "zq-secret-word" not in html
