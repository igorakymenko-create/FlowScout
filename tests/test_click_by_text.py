"""An element known only by the text it shows is clicked, not the first thing showing that text (Dec 2026).
On OrangeHRM the "Login" heading took the click meant for the button, so the crawl never signed in.
Needs a Playwright Chromium; skipped when it can't be launched."""
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout.actions import build_locator, discover_candidates, locate, perform_action
from flowscout.models import Risk, Transition
from flowscout.playwright_codegen import _step_code

HIT = "onclick=\"document.title='hit'; return false\""


@pytest.fixture(scope="module")
def browser():
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright
    pw = sync_playwright().start()
    try:
        b = pw.chromium.launch()
    except Exception:
        pw.stop()
        pytest.skip("Playwright Chromium is not available")
    yield b
    b.close()
    pw.stop()


@pytest.fixture
def pg(browser):
    context = browser.new_context()
    yield context.new_page()
    context.close()


def _meta(pg, html, tag):
    pg.set_content("<!doctype html><title>t</title>" + html)
    metas = [json.loads(c.selector) for c in discover_candidates(pg, "x", ["x"])[0]]
    return next(m for m in metas if m["tag"] == tag)


# name, page, the recorded tag, how it is found, the kind, how many of that kind show the text
CASES = [
    ("heading", f"<h1>Login</h1><button {HIT}>Login</button>", "button", "role", "button", 1),
    ("span inside", f"<h2>Login</h2><button {HIT}><span>Login</span></button>", "button", "role", "button", 1),
    ("submit input", f"<h2>Login</h2><input type=submit value=Login {HIT}>", "input", "role", "button", 1),
    ("link", f"<h2>Login</h2><a href='' {HIT}>Login</a>", "a", None, None, None),
    # the accessible name includes the image's alt, so the role lookup finds nothing and the tag decides
    ("icon and text", f"<h2>Login</h2><button {HIT}><img alt=key src=x> Login</button>", "button", "tag", "button", 1),
    ("role div", f"<div>Login</div><div role=button tabindex=0 {HIT}>Login</div>", "div", "role", "button", 1),
    ("plain div under a title div",
     f"<div>Login</div><div><div style='cursor:pointer' {HIT}>Login</div></div>", "div", "tag", "div", 2),
    ("shadow root",
     "<h2>Login</h2><div id=host></div><script>host.attachShadow({mode:'open'}).innerHTML="
     "'<button onclick=\"document.title=\\'hit\\'\"><span>Login</span></button>'</script>",
     "button", "role", "button", 1),
]


@pytest.mark.parametrize("name,html,tag,by,kind,matches", CASES, ids=[c[0] for c in CASES])
def test_the_recorded_element_is_clicked_not_whatever_shows_the_same_words(pg, name, html, tag, by, kind, matches):
    meta = _meta(pg, html, tag)
    outcome = perform_action(pg, meta, {}, timeout_ms=3000)
    assert pg.title() == "hit"
    if by is None:                                  # found by an attribute (href): nothing to say about text
        assert outcome.located is None or outcome.located["matches"] == 1
    else:
        assert (outcome.located["by"], outcome.located["kind"], outcome.located["matches"]) == (by, kind, matches)


def test_nothing_of_the_recorded_kind_is_not_found_and_the_heading_is_left_alone(pg):
    meta = _meta(pg, f"<h1>Login</h1><button {HIT}>Login</button>", "button")
    pg.set_content(f"<title>t</title><h1 {HIT}>Login</h1><p {HIT}>Login</p>")
    with pytest.raises(RuntimeError, match="not found: no button showing 'Login'"):
        perform_action(pg, meta, {}, timeout_ms=500)
    assert pg.title() == "t"


def test_an_element_that_appears_late_is_waited_for(pg):
    meta = _meta(pg, f"<h1>Login</h1><button {HIT}>Login</button>", "button")
    pg.set_content("<title>t</title><h1>Login</h1><script>setTimeout(() => document.body.insertAdjacentHTML("
                   "'beforeend', `<button onclick=\"document.title='hit'\">Login</button>`), 700)</script>")
    perform_action(pg, meta, {}, timeout_ms=5000)
    assert pg.title() == "hit"


def test_a_hidden_element_of_the_kind_is_not_counted(pg):
    meta = _meta(pg, f"<button {HIT}>Login</button>", "button")
    pg.set_content(f"<title>t</title><button style='display:none'>Login</button><button {HIT}>Login</button>")
    for record in (meta, _old(meta)):               # by role, and by tag (the lookup of an old run)
        assert locate(pg, record, 1000)[1]["matches"] == 1
    perform_action(pg, _old(meta), {}, timeout_ms=3000)
    assert pg.title() == "hit"


def _old(meta):
    """The record as a run saved before this change holds it: no role, no position."""
    return {k: v for k, v in meta.items() if k not in ("role", "textIndex")}


def test_a_recording_without_a_role_goes_by_its_tag(pg):
    meta = _old(_meta(pg, f"<h1>Login</h1><button {HIT}>Login</button>", "button"))
    outcome = perform_action(pg, meta, {}, timeout_ms=3000)
    assert pg.title() == "hit" and outcome.located["by"] == "tag"
    pg.set_content("<h1>Login</h1>")
    with pytest.raises(RuntimeError, match="not found"):
        build_locator(pg, meta, timeout_ms=300)


def test_a_recording_without_a_tag_is_refused_not_guessed_from_the_text(pg):
    pg.set_content("<h1>Login</h1>")
    with pytest.raises(RuntimeError, match="recorded without its element kind"):
        build_locator(pg, {"text": "Login"}, timeout_ms=300)


def _code(meta, located=None):
    t = Transition(from_fp="a", to_fp="b", action_label="Click Login", action_norm_signature="s", risk=Risk.SAFE,
                   replay_meta=json.dumps(meta), located=located)
    return "\n".join(_step_code(t, 1)[0])


def _run_line(pg, code):
    line = next(l for l in code.splitlines() if l.startswith("page."))
    eval(line, {"page": pg})


@pytest.mark.parametrize("record", ["with what the run found", "from an old run"])
def test_the_drafted_test_clicks_the_button_too(pg, record):
    html = f"<h1>Login</h1><button {HIT}>Login</button>"
    meta = _meta(pg, html, "button")
    _, how = locate(pg, meta, 1000)
    code = _code(meta, how) if record == "with what the run found" else _code(_old(meta))
    assert ("get_by_role" in code) == (record == "with what the run found")
    assert "positional" not in code
    pg.set_content("<title>t</title>" + html)
    _run_line(pg, code)
    assert pg.title() == "hit"


def test_the_drafted_test_takes_the_same_one_of_several_and_says_so(pg):
    html = f"<div>Login</div><div><div style='cursor:pointer' {HIT}>Login</div></div>"
    meta = _meta(pg, html, "div")
    _, how = locate(pg, meta, 1000)
    code = _code(meta, how)
    assert "positional -- 2 elements of this kind show this text; #2 is used" in code
    pg.set_content("<title>t</title>" + html)
    _run_line(pg, code)
    assert pg.title() == "hit"


def test_the_drafted_test_for_a_recording_without_a_tag_fails_and_says_why():
    code = _code({"text": "Login"})
    assert "raise AssertionError" in code and "crawl again" in code and "get_by_text" not in code


# an id that `#id` cannot spell: a leading digit is a syntax error, a dot would read as a class
ODD_IDS = ["4F28JGFD", "user.name", "a:b", 'say"so', "plain-id_1"]


@pytest.mark.parametrize("ident", ODD_IDS)
def test_any_id_is_found_again_by_replay_and_by_the_drafted_test(pg, ident):
    html = ("<title>t</title><button>other</button><button>Go</button><script>"
            f"{{ const b = document.querySelectorAll('button')[1]; b.id = {json.dumps(ident)}; "
            "b.onclick = () => document.title = 'hit' }</script>")
    meta = {"tag": "button", "id": ident, "text": "gone"}          # only the id can find it
    pg.set_content(html)
    perform_action(pg, meta, {}, timeout_ms=2000)
    assert pg.title() == "hit"
    pg.set_content(html)
    _run_line(pg, _code(meta))
    assert pg.title() == "hit"


def test_the_drafted_form_fill_is_a_valid_selector_for_a_field_named_with_a_digit(pg):
    t = Transition(from_fp="a", to_fp="b", action_label="Submit", action_norm_signature="s", risk=Risk.SAFE,
                   replay_meta=json.dumps({"tag": "button", "id": "go"}), form_fields=["2fa_code"])
    code = "\n".join(_step_code(t, 1)[0])
    fill = next(l for l in code.splitlines() if l.startswith("page.fill("))
    pg.set_content("<input name='2fa_code'>")
    pg.set_default_timeout(2000)
    eval(fill, {"page": pg, "os": __import__("os")})
    assert pg.input_value("input")


class _Shop(BaseHTTPRequestHandler):
    PAGES = {
        "/": "<h1>Login</h1><button onclick=\"location='/in'\">Login</button>"
             "<div>Plan</div><div><div style='cursor:pointer' onclick=\"location='/plan'\">Plan</div></div>",
        "/in": "<title>in</title><p>signed in</p>",
        "/plan": "<title>plan</title><p>the plan</p>",
    }

    def do_GET(self):
        body = ("<!doctype html>" + self.PAGES.get(self.path, "")).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def test_a_crawl_reaches_the_page_behind_the_button_and_marks_the_positional_step(browser):
    from flowscout.crawler import crawl
    from flowscout.report import _flow_steps_html
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Shop)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with ThreadPoolExecutor(1) as apart:          # crawl starts its own Playwright, which this thread already runs
            run = apart.submit(crawl, {"project": "clicks", "start_url": base + "/", "allowed_domains": ["127.0.0.1"],
                "limits": {"max_depth": 2, "max_breadth_per_state": 8, "max_states": 8, "max_flows": 8},
                "semantic_dedup": {"enabled": False}}).result()
    finally:
        server.shutdown()
    assert {s.url_pattern.rsplit("/", 1)[-1] for s in run.states.values()} >= {"in", "plan"}
    steps = {t.action_label: (t, f) for f in run.flows for t in f.transitions}
    login, _ = next(v for k, v in steps.items() if "Login" in k)
    plan, plan_flow = next(v for k, v in steps.items() if "Plan" in k)
    assert login.located["by"] == "role" and login.located["matches"] == 1
    assert plan.located == {"by": "tag", "kind": "div", "matches": 2, "index": 1}
    html = _flow_steps_html(plan_flow, run.states)
    assert "positional, fragile: 2 &lt;div&gt; show this text, #2 is used" in html
    assert "positional" not in _flow_steps_html(next(f for f in run.flows if login in f.transitions), run.states)
    saved = run.to_json()
    assert any(t["located"] for f in saved["flows"] for t in f["transitions"])
