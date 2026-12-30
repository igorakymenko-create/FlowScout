"""A wizard's two passes: pressed first with nothing chosen, then with each value; a value the page asks for."""
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytest.importorskip("playwright.sync_api")

from flowscout import crawler  # noqa: E402
from flowscout.crawler import _depth, _pairs_after, crawl  # noqa: E402
from flowscout.models import ElementCandidate, Risk, StateNode, Transition  # noqa: E402

_START = """<!doctype html><title>q</title><main id="m"></main><script>
let at = 1, chosen = '';
const radios = (...names) => names.map(n => `<label><input type="radio" name="a" value="${n}">${n}</label>`).join('');
function draw() {
  m.innerHTML = STEPS[at]();
  for (const r of m.querySelectorAll('input')) r.onchange = () => { chosen = r.value; };
  const go = document.getElementById('go');
  if (go) go.onclick = () => NEXT();
}
"""
# Step 1 goes on without a choice, and "Slow" leads to a step of its own.
_BRANCH = _START + """
const STEPS = {1: () => `<h2>Pace</h2>${radios('Fast', 'Slow')}<button id="go">Onward</button>`,
  2: () => `<h2>Length</h2>${radios('Short', 'Long')}<button id="go">Onward</button>`,
  3: () => `<h2>Rest days</h2>${radios('One', 'Two')}<button id="go">Onward</button>`};
function NEXT() { if (at === 1) { at = chosen === 'Slow' ? 3 : 2; draw(); } }
draw();</script>"""
# Nothing happens until one is chosen, and the page does not say "required".
_ASKS = _START + """
const STEPS = {1: () => `<h2>Pace</h2>${radios('Fast', 'Slow')}<button id="go">Onward</button>`,
  2: () => `<h2>Length</h2>${radios('Short', 'Long')}<button id="go">Onward</button>`};
function NEXT() { if (at === 1 && chosen) { at = 2; draw(); } }
draw();</script>"""


def _tiles(page: str) -> str:
    """The same page with choices that are plain elements with a click handler."""
    return page.replace("""const radios = (...names) => names.map(n => `<label><input type="radio" name="a" value="${n}">${n}</label>`).join('');""",
                        """const radios = (...names) => names.map(n => `<div class="o" style="cursor:pointer">${n}</div>`).join('');""").replace(
        "for (const r of m.querySelectorAll('input')) r.onchange = () => { chosen = r.value; };",
        "for (const r of m.querySelectorAll('.o')) r.addEventListener('click', () => { chosen = r.textContent; r.classList.add('on'); });")


PAGES = {"/branch": _BRANCH, "/asks": _ASKS, "/branch-tiles": _tiles(_BRANCH), "/asks-tiles": _tiles(_ASKS)}


class _S(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        data = PAGES[self.path].encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture(scope="module")
def site():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _S)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def walked(url):
    """(run, its flows as the last quoted word of each press)."""
    run = crawl({"project": "p", "start_url": url, "allow_mutating": False, "allowed_domains": ["127.0.0.1"],
                 "semantic_dedup": {"enabled": False},
                 "limits": {"max_depth": 2, "max_breadth_per_state": 8, "max_states": 12, "max_flows": 30}})
    return run, [" > ".join(re.sub(r'.*"(\w+)".*', r"\1", t.action_label) for t in f.transitions) for f in run.flows]


@pytest.mark.parametrize("page", ["/branch", "/branch-tiles"])
def test_each_value_is_tried_before_the_button_that_led_on(site, page):
    run, paths = walked(site + page)
    assert len(run.states) == 3, paths                       # the step only "Slow" leads to is found
    with_value = [p for p in paths if p.endswith("> Onward") and p.split(" > ")[-2] != "Onward"]
    assert with_value and any(p.startswith("Onward > ") for p in paths), paths      # and with nothing chosen
    assert not [c for c in run.checkpoints if c.kind == "error"]


@pytest.mark.parametrize("page", ["/asks", "/asks-tiles"])
def test_a_value_the_page_asks_for_is_chosen_and_the_button_pressed_again(site, page):
    run, paths = walked(site + page)
    assert len(run.states) == 2, paths
    assert any(p.count(" > ") == 1 and p.endswith("> Onward") for p in paths), paths
    assert run.to_json()["flows"][0]["transitions"][0].keys().isdisjoint({"wizard", "before_forward", "block_before"})


def test_the_passes_go_on_past_a_value_at_the_same_max_depth(site):
    run, paths = walked(site + "/branch-tiles")
    assert "Slow > Onward > One" in paths, paths      # the value is no step: the step it leads to is walked, too


# "Back" leads to a step already seen; "Delete everything" is a value safety never presses.
PAGES["/back"] = _tiles(_START + """
const STEPS = {1: () => `<h2>Pace</h2>${radios('Fast', 'Delete everything')}<button id="go">Onward</button>`,
  2: () => `<h2>Length</h2>${radios('Short', 'Long')}<button onclick="at=1;draw()">Back</button>`};
function NEXT() { at = 2; draw(); }
draw();</script>""")


def test_a_value_safety_withholds_is_not_chosen_and_a_step_back_gets_no_passes(site, monkeypatch):
    histories: list = []
    real = crawler._order_for
    monkeypatch.setattr(crawler, "_order_for", lambda node, breadth, run, history, *a, **kw:
                        histories.append(history) or real(node, breadth, run, history, *a, **kw))
    run, paths = walked(site + "/back")
    assert not any("Delete" in p or "everything" in p for p in paths), paths
    assert not any(p.endswith("> Back") and p.split(" > ")[-2] in ("Short", "Long") for p in paths), paths
    assert any(p.endswith("> Onward") and "Fast" in p for p in paths), paths
    signatures = {t.action_norm_signature for f in run.flows for t in f.transitions if "Onward" in t.action_label}
    assert len(signatures) == 1 and not signatures & histories[-1], histories[-1]     # only values led back to it


def _choice(n, type_="radio-choice"):
    return ElementCandidate(signature=f"c{n}", norm_signature=f"c{n}", label=f"c{n}", risk=Risk.SAFE, is_choice=True,
                            selector='{"tag": "radio", "type": "%s"}' % type_)


def test_what_is_pressed_after_the_first_press():
    node = StateNode(fingerprint="f", url_pattern="u", raw_url="u", title="t",
                     candidates=[_choice(0), _choice(1), _choice(2, "select-option")])
    order = [0, 1, 2]
    assert _pairs_after(node, order, 9, True, False, Risk.SAFE) == [(0, 9), (1, 9)]        # not the dropdown's
    assert _pairs_after(node, order, 9, False, True, Risk.SAFE) == [(0, 9)]
    assert _pairs_after(node, order, 9, False, True, Risk.MUTATING) == []                  # not submitted twice
    assert _pairs_after(node, order, 9, False, False, Risk.SAFE) == []


def test_a_value_chosen_on_the_way_is_no_step_of_max_depth():
    step = Transition(from_fp="a", to_fp="b", action_label="x", action_norm_signature="x", risk=Risk.SAFE)
    step.wizard = True
    chosen = Transition(**{**step.__dict__, "wizard": False, "before_forward": True})
    assert _depth([step, chosen, step]) == 1
