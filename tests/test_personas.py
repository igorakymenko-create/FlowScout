"""Who may be typed into a sign-in form: a named persona has values or is a declared guest."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout import personas, redaction
from flowscout.crawler import crawl


def _named(*people):
    return {"personas": list(people)}


@pytest.mark.parametrize("config, said", [
    (_named({"name": "admin", "credentials": {"user": "a", "password": ""}}), '"password" is empty'),
    (_named({"name": "admin", "credentials": {"password": None}}), '"password" is empty'),
    (_named({"name": "admin"}), 'persona "admin": no credentials'),
    (_named({"name": "admin", "credentials": {}}), 'persona "admin": no credentials'),
    (_named({"name": "v", "guest": True, "credentials": {"u": "a"}}), "a guest has no credentials"),
    ({"guest": True, "credentials": {"u": "a"}}, "the config: a guest has no credentials"),
    (_named({"name": "v", "guest": "yes"}), '"guest" must be true or false'),
])
def test_a_persona_that_cannot_be_used_as_written(config, said):
    with pytest.raises(redaction.ConfigError, match=said):
        personas.check(config)


@pytest.mark.parametrize("config", [
    {}, {"credentials": {}}, {"credentials": {"password": ""}}, {"guest": True},
    _named({"name": "v", "guest": True}), _named({"name": "a", "credentials": {"u": "a"}}),
])
def test_a_persona_that_can(config):
    personas.check(config)


def test_the_personas_of_a_config_carry_whether_they_are_guests():
    unnamed = personas.of({"guest": True})[0]
    assert unnamed["name"] == "default" and unnamed["credentials"].guest
    admin, visitor = personas.of(_named({"name": "a", "credentials": {"u": "x"}}, {"name": "v", "guest": True}))
    assert admin["credentials"] == {"u": "x"} and not admin["credentials"].guest and visitor["credentials"].guest


PAGE = """<!doctype html><title>Shop</title><h1>Shop</h1>
<form method="get" action="/in"><input name="user-name" placeholder="User"><input type="password" name="password">
<button>Log in</button> <a href="/help">Forgot it?</a></form>
<form method="get" action="/found"><input name="q"><button>Search</button></form>"""


OTHER: dict = {}


@pytest.fixture()
def server():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            other = f"<!doctype html><title>{self.path[:5]}</title><h1>{self.path[:5]}</h1>"
            body = (PAGE if self.path == "/" else OTHER.get(self.path, other)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def _crawl(server, **who):
    config = {"project": "signin", "start_url": server + "/", "allowed_domains": [server.split("//")[1]],
              "limits": {"max_depth": 1, "max_breadth_per_state": 8, "max_states": 6, "max_flows": 6}, "allow_mutating": True, **who}
    return crawl(config)


def _pressed(run, word):
    return [t for f in run.flows for t in f.transitions if word in t.action_label]


def _left(run):
    return [s["label"] for s in run.skipped_candidates if s["reason"] == personas.NO_CREDENTIALS]


def test_a_sign_in_form_without_values_is_not_sent_and_is_listed(server):
    run = _crawl(server)
    assert not _pressed(run, "Log in") and any("Log in" in label for label in _left(run))
    assert _pressed(run, "Forgot it?") and _pressed(run, "Search")   # a link sends nothing; other forms as before
    assert not run.checkpoints or all("Log in" not in c.message for c in run.checkpoints)


def test_one_missing_value_is_enough(server):
    run = _crawl(server, credentials={"user-name": "kim"})
    assert not _pressed(run, "Log in") and _left(run)


def test_an_empty_value_is_not_typed(server):
    run = _crawl(server, credentials={"user-name": "kim", "password": ""})
    assert not _pressed(run, "Log in") and _left(run)


def test_with_values_it_is_sent(server):
    run = _crawl(server, credentials={"user-name": "kim", "password": "open-sesame-1"})
    sent = _pressed(run, "Log in")
    assert sent and not sent[0].made_up_fields and not _left(run)


def test_a_guest_sends_it_and_the_step_says_the_values_were_made_up(server):
    from flowscout.report import render_html
    run = _crawl(server, guest=True)
    sent = _pressed(run, "Log in")
    assert sent and sent[0].made_up_fields == ["user-name", "password"] and not _left(run)
    assert "typed made-up values: user-name, password" in render_html(run)
    assert "made_up_fields" in json.dumps(run.to_json())
    assert not _pressed(run, "Search")[0].made_up_fields


def test_a_persona_with_an_empty_value_stops_before_any_browser(monkeypatch):
    monkeypatch.setattr("playwright.sync_api.sync_playwright", lambda: pytest.fail("a browser was started"))
    with pytest.raises(redaction.ConfigError, match="is empty"):
        crawl({"project": "p", "start_url": "http://127.0.0.1:1/",
               "personas": [{"name": "admin", "credentials": {"password": ""}}]})


def test_an_empty_guest_stays_a_guest_where_credentials_are_looked_up_again():
    from flowscout.rerun import _credentials
    from flowscout.web.assemble import _credentials_for_persona
    config = _named({"name": "a", "credentials": {"u": "x"}}, {"name": "v", "guest": True})
    assert _credentials(config)["v"].guest and not _credentials(config)["a"].guest
    assert _credentials_for_persona(config, "v").guest and not _credentials_for_persona(config, "a").guest
    assert _credentials_for_persona({"guest": True}, "default").guest


def test_the_second_pass_names_why_a_sign_in_button_was_not_pressed(monkeypatch):
    from flowscout import crawler
    from tests.test_second_pass_rules import _candidate, _reasons, _walked
    run = _walked([_candidate("Log in")])

    def replay(browser, config, path, run_, credentials, arrive_at=None, no_credentials=None):
        no_credentials.append("password")

    monkeypatch.setattr(crawler, "_run_path", replay)
    crawler._second_pass(None, {}, run, {}, "default", [2], {("go",): 1}, 5, 50, 50, 2, True, 0, 0)
    assert _reasons(run) == [personas.NO_CREDENTIALS] and len(run.flows) == 1


def test_a_page_with_only_a_sign_in_form_says_why_it_ends_there(server, monkeypatch):
    import tests.test_personas as here
    monkeypatch.setattr(here, "PAGE", '<!doctype html><title>Home</title><a href="/account">Account</a>')
    monkeypatch.setitem(here.OTHER, "/account",
                        '<!doctype html><title>In</title><h1>In</h1><form method="get" action="/in">'
                        '<input type="password" name="password"><button>Log in</button></form>')
    config = {"project": "signin", "start_url": server + "/", "allowed_domains": [server.split("//")[1]],
              "limits": {"max_depth": 3, "max_breadth_per_state": 8, "max_states": 6, "max_flows": 6}}
    run = crawl(config)
    assert any("Dead end" in f.dedup_reason and personas.NO_CREDENTIALS in f.dedup_reason for f in run.flows), \
        [f.dedup_reason for f in run.flows]
