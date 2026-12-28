"""The button after a page's choices is kept under the breadth limit, told by its place, never by its text."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from playwright.sync_api import sync_playwright

from flowscout.actions import discover_candidates
from flowscout.crawler import _order_for, crawl
from flowscout.models import ElementCandidate, Risk, RunResult, StateNode

_DECOYS = "".join(f'<button type="button">Tool {n}</button>' for n in range(6))
_CHOICES = ('<label><input type="radio" name="size" value="s">Small</label>'
            '<label><input type="radio" name="size" value="l">Large</label>')
_TILES = ('<div id="t"><div class="tile" tabindex="0">Calm</div><div class="tile" tabindex="0">Brisk</div></div>'
          '<script>for (const t of document.querySelectorAll(".tile")) { t.style.cursor = "pointer";'
          't.addEventListener("click", () => t.classList.toggle("on")); }</script>')


def _page(step: str) -> str:
    return (f"<!doctype html><title>s</title><header><button type=button>Skin</button></header><main>{_DECOYS}"
            f"<section><h2>One question</h2>{step}</section></main><footer><button type=button>Legal</button></footer>")


@pytest.fixture()                                   # not module-wide: crawl() starts its own Playwright
def page():
    with sync_playwright() as p:
        browser = p.chromium.launch()
        yield browser.new_page()
        browser.close()


def _marked(page, html: str) -> set[str]:
    page.set_content(html)
    found = discover_candidates(page, "x.test", ["x.test"])[0]
    return {c.label for c in found if json.loads(c.selector).get("afterChoices")}


@pytest.mark.parametrize("choices", [_CHOICES, _TILES], ids=["radios", "tiles"])
def test_the_buttons_after_the_choices_are_marked_and_nothing_else(page, choices):
    step = f'<button type="button">Help</button>{choices}<button>Zurück</button><button>Weiter</button>'
    assert _marked(page, _page(step)) == {"Zurück", "Weiter"}


def test_a_link_and_a_menu_button_are_never_marked(page):
    step = (_CHOICES + '<a href="/next">Next page</a><button aria-haspopup="true">More</button>'
            '<button aria-expanded="false">Details</button><button>Go</button>')
    assert _marked(page, _page(step)) == {"Go"}


def test_a_button_of_another_block_is_not_marked(page):
    html = _page(_CHOICES) .replace("</main>", "<section><h2>Elsewhere</h2><button>Far</button></section></main>")
    assert _marked(page, html) == set()


def test_one_box_or_a_dropdown_is_no_group(page):
    assert _marked(page, _page('<label><input type="checkbox">Agree</label><button>Go</button>')) == set()
    options = "".join(f'<option value="{v}">{v}</option>' for v in "abc")       # found again on replay
    assert _marked(page, _page(f'<select>{options}</select><button>Add</button>')) == set()


def test_the_pages_chrome_is_on_neither_side(page):
    radio = '<label><input type="radio" name="t" value="{0}">{0}</label>'
    bar = radio.format("light") + radio.format("dark")
    assert _marked(page, f"<header>{bar}</header><main><button>Go</button></main>") == set()          # no group
    one = radio.format("x")
    assert _marked(page, f"<header>{one}</header><main>{radio.format('y')}<button>Go</button></main>") == set()
    plain = f"<main>{bar}<button>Go</button></main><footer><button>Legal</button></footer>"           # no heading
    assert _marked(page, plain) == {"Go"}


def _button(n: int, risk=Risk.SAFE, **meta) -> ElementCandidate:
    return ElementCandidate(signature=f"s{n}", norm_signature=f"n{n}", label=f"b{n}",
                            selector=json.dumps({"tag": "button", **meta}), risk=risk)


def _order(candidates, allow_mutating: bool) -> list[int]:
    node = StateNode(fingerprint="f", url_pattern="u", raw_url="u", title="t", candidates=candidates)
    run = RunResult(project="p", start_url="u", config={"allow_mutating": allow_mutating})
    return _order_for(node, 3, run, set())


@pytest.mark.parametrize("allow_mutating", [False, True])
def test_the_marked_button_takes_the_last_kept_place(allow_mutating):
    buttons = [_button(n) for n in range(5)] + [_button(5, afterChoices=True)]
    assert _order(buttons, allow_mutating) == [0, 1, 5]


def test_two_places_at_most():
    buttons = [_button(n) for n in range(4)] + [_button(n, afterChoices=True) for n in (4, 5, 6)]
    assert _order(buttons, False) == [0, 5, 4]


def test_a_submit_takes_no_place_when_the_run_only_reads():
    buttons = [_button(n) for n in range(4)] + [_button(4, Risk.MUTATING, submits=True)]
    assert _order(buttons, False) == [0, 1, 2]
    assert _order(buttons, True) == [0, 1, 4]


def test_a_button_safety_withholds_takes_no_place_when_the_run_only_reads():
    buttons = [_button(n) for n in range(4)] + [_button(4, Risk.MUTATING, afterChoices=True)]
    assert _order(buttons, False) == [0, 1, 2]
    assert _order(buttons, True) == [0, 1, 4]


_FIRST = """<!doctype html><title>q</title><button>Tool 1</button><button>Tool 2</button><button>Tool 3</button>
<main id="m"></main><script>
let at = 1;
function draw() { m.innerHTML = `<h2>Question ${at} of 3</h2>
  <label><input type="radio" name="a" value="y">Yes</label><label><input type="radio" name="a" value="n">No</label>
  <button id="n">Onward</button>`;
  document.getElementById('n').onclick = () => { if (at < 3) { at += 1; draw(); } }; }
draw();
</script>"""


class _S(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        data = _FIRST.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def test_the_walk_leaves_the_first_step_under_a_tight_breadth_limit():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _S)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        run = crawl({"project": "f", "start_url": f"http://127.0.0.1:{server.server_address[1]}/",
                     "allow_mutating": False, "allowed_domains": ["127.0.0.1"], "semantic_dedup": {"enabled": False},
                     "limits": {"max_depth": 2, "max_breadth_per_state": 3, "max_states": 8, "max_flows": 20}})
    finally:
        server.shutdown()
    pressed = [t.action_label for f in run.flows for t in f.transitions if t.action_label == 'Click "Onward"']
    assert pressed, [t.action_label for f in run.flows for t in f.transitions]
    assert len(run.states) == 3
