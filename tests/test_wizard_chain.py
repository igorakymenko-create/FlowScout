"""What is a wizard's step and what is not, told by behaviour; its limits; and that only a collision of two steps
moves a fingerprint."""
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout import wizard
from flowscout.crawler import _depth, _wizard_fp, crawl
from flowscout.models import Flow, FlowStatus, Risk, RunResult, Transition
from flowscout.report import render_html

H = lambda t: ("h", t)
C = lambda t: ("c", t)
B = lambda t: ("b", t)


@pytest.mark.parametrize("before,after,step", [
    ([H("Step 1"), C("Yes"), C("No"), B("Next")], [H("Step 2"), C("Yes"), C("No"), B("Next")], True),
    ([H("Plan"), C("radio a"), B("Next")], [H("Plan"), C("radio b"), B("Next")], True),
    ([H("Menu"), C("a")], [H("Menu"), C("a"), C("b")], False),                       # only added
    ([H("Cart"), B("Add to cart")], [H("Cart"), B("Remove")], False),                # a button renamed itself
    ([H("News 1"), B("Next"), B("Back")], [H("News 2"), B("Next"), B("Back")], False),   # nothing to choose
    ([H("Plan"), C("Yes"), B("Next")], [H("Done"), B("Start again")], False),        # the end: nothing to choose
    ([H("Plan"), C("Yes")], [H("Plan"), C("Yes")], False),
])
def test_what_counts_as_a_step(before, after, step):
    assert wizard.is_step(before, after) is step


def test_the_signature_takes_headings_and_labels_masked_and_not_which_was_pressed():
    one = [H("Level"), C("Yes"), B("Next")]
    assert wizard.signature(one) == wizard.signature([B("Yes"), C("Next"), H("Level")])
    assert wizard.signature(one) != wizard.signature([H("Goal"), C("Yes"), B("Next")])
    assert wizard.signature(one) != wizard.signature([("x", "Level"), C("Yes"), B("Next")])     # a heading is not a label

    class Masker:
        def text(self, text, in_field=False):
            return text.replace("ann", "X").replace("bob", "X")
    assert wizard.signature([H("Hello ann")], Masker()) == wizard.signature([H("Hello bob")], Masker())


def step(from_fp, block):
    t = Transition(from_fp=from_fp, to_fp=None, action_label="Next", action_norm_signature="Next", risk=Risk.SAFE)
    t.wizard, t.block_before = True, block
    return t


def test_only_a_fingerprint_seen_with_another_block_is_changed():
    run = RunResult(project="p", start_url="http://h.test/", config={})
    path = [step("plain1", "a")]
    assert _wizard_fp(run, path, "plain2", "b") == "plain2"              # no collision: untouched
    assert _wizard_fp(run, path, "plain1", "a") == "plain1"              # the same block: the same state
    assert _wizard_fp(run, path, "plain1", "") == "plain1"               # nothing read
    second = _wizard_fp(run, path, "plain1", "b")
    assert second != "plain1" and run.wizard_plain == {second: "plain1"}
    path.append(step(second, "b"))
    assert _wizard_fp(run, path, "plain1", "a") == "plain1"              # back at the start
    assert _wizard_fp(run, path, "plain1", "b") == second                # a choice pressed on the second step
    assert _wizard_fp(run, [], "plain1", "b") == "plain1"
    # the earlier step left from a chained state: it is found by the plain fingerprint behind it
    third = _wizard_fp(run, [step(second, "b")], "plain1", "c")
    assert third not in ("plain1", second)


def test_a_wizards_steps_count_once():
    plain = Transition(from_fp="a", to_fp="b", action_label="Open", action_norm_signature="o", risk=Risk.SAFE)
    assert _depth([plain]) == 1 and _depth([plain, step("b", "x")]) == 2
    assert _depth([plain, step("b", "x"), step("c", "y"), step("d", "z"), plain]) == 3


class _Page:
    """A block that reads as the next of `reads`; `waited` counts the second readings."""

    def __init__(self, *reads):
        self.reads, self.waited, self.url = list(reads), 0, "u"

    def evaluate(self, *a):
        return self.reads.pop(0)

    def wait_for_timeout(self, ms):
        assert ms >= 1000
        self.waited += 1


class _Block:
    def evaluate(self, js):
        return True


def watched(before, *reads):
    w = wizard.Watch.__new__(wizard.Watch)
    w.page = _Page(*reads)
    w.url, w.block, w.pressed, w.before = "u", _Block(), "", before
    return w


def test_the_second_reading_is_taken_only_where_it_decides():
    same = [H("A"), C("x")]
    w = watched(same, same)
    assert w.result(False) == (False, same, same) and w.page.waited == 0
    moved = watched([H("Left 9"), B("x")], [H("Left 8"), B("x")])
    assert moved.result(False)[0] is False and moved.page.waited == 0       # no step either way: not worth a second
    in_chain = watched([H("Left 9"), C("x")], [H("Left 9"), C("x")], [H("Left 8"), C("x")])
    assert in_chain.result(True) == (False, [C("x")], [C("x")])             # stood still, then moved: left out
    step_ = watched([H("Q 1"), C("x"), H("T 9")], [H("Q 2"), C("y"), H("T 8")], [H("Q 2"), C("y"), H("T 7")])
    assert step_.result(False) == (True, [H("Q 1"), C("x")], [H("Q 2"), C("y")]) and step_.page.waited == 1
    left = watched(same, same, same)              # readable, and still refused: it is another page
    left.page.url = "elsewhere"
    assert left.result(True) is None


PAGES: dict = {}


class _S(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        data = PAGES[self.path.split("?")[0]].encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture(scope="module")
def site():
    pytest.importorskip("playwright.sync_api")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _S)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def walked(site, path, **limits):
    return crawl({"project": "c", "start_url": site + path, "allow_mutating": False, "allowed_domains": ["127.0.0.1"],
                  "semantic_dedup": {"enabled": False},
                  "limits": {"max_depth": 2, "max_breadth_per_state": 8, "max_states": 20, "max_flows": 30, **limits}})


# Ten questions built alike, each step redrawn; a timer in the heading that changes by itself; "Restart" loops.
PAGES["/long"] = """<!doctype html><title>q</title><main id="m"></main><script>
let at = 1, left = 900;
function draw() { m.innerHTML = `<h2>Question ${at} of 10</h2><h3 class="t">Time left ${left}</h3>
  <button>Yes</button><button>No</button><button id="n">Next</button>`;
  n.onclick = () => { if (at < 10) { at += 1; draw(); } }; }
draw(); setInterval(() => { left -= 1; const t = document.querySelector('.t'); if (t) t.textContent = 'Time left ' + left; }, 400);
</script>"""


def test_a_long_wizard_stops_at_max_wizard_steps_and_a_timer_makes_no_steps(site):
    run = walked(site, "/long", max_wizard_steps=4, max_states=20)
    assert len(run.states) == 5, [s.fingerprint for s in run.states.values()]     # the start and four steps
    presses = max(len(f.transitions) for f in run.flows)
    assert presses == 4                                  # "Next" four times: past the repeat cap of 2
    assert any(s["reason"] == "max_depth limit reached" for s in run.skipped_candidates)


def test_the_way_forward_is_not_cut_by_breadth_after_the_first_step(site):
    """On the first step nothing says yet which control leads on; from the second, the one that led there is kept."""
    PAGES["/wide"] = PAGES["/long"].replace("<button>Yes</button>",
                                            "<button>Yes</button>${at > 1 ? '<button>Maybe</button><button>Later</button><button>Skip</button>' : ''}")
    run = walked(site, "/wide", max_wizard_steps=3, max_breadth_per_state=3)
    assert len(run.states) == 4, [t.action_label for f in run.flows for t in f.transitions]
    assert any(s["label"] == 'Click "No"' and "breadth" in s["reason"] for s in run.skipped_candidates)


def test_the_walk_says_when_a_press_is_inside_a_chain(site, monkeypatch):
    told: list = []
    real = wizard.Watch.result
    monkeypatch.setattr(wizard.Watch, "result", lambda self, in_chain: told.append(in_chain) or real(self, in_chain))
    run = walked(site, "/long", max_wizard_steps=1)
    assert len(run.states) == 2
    assert told[0] is False and True not in told[:3]                 # the first page's own presses
    walked(site, "/long", max_wizard_steps=2)
    assert True in told


# No wizard: a menu that opens, a button that renames itself, a counter, a list that only grows.
PAGES["/plain"] = """<!doctype html><title>p</title><h1>Shop</h1>
<button onclick="menu.hidden = !menu.hidden">Menu</button><div id="menu" hidden><h2>More</h2><button>One</button><button>Two</button></div>
<button onclick="this.textContent = this.textContent === 'Add to cart' ? 'Remove' : 'Add to cart'">Add to cart</button>
<button onclick="list.insertAdjacentHTML('beforeend', '<input type=checkbox>')">Add row</button><div id="list"></div>
<h2 id="c">Seen 0</h2><script>let n = 0; setInterval(() => c.textContent = 'Seen ' + (++n), 300);</script>"""


class _Blind:
    def __init__(self, *a):
        pass

    def result(self, in_chain):
        return None


def test_outside_a_collision_no_fingerprint_moves(site, monkeypatch):
    def states(path):
        run = walked(site, path, max_depth=2)
        return sorted(run.states), sorted({(t.from_fp, t.action_label, t.to_fp) for f in run.flows for t in f.transitions})
    seeing = states("/plain")
    monkeypatch.setattr(wizard, "Watch", _Blind)
    assert states("/plain") == seeing
    blind_states, _ = states("/long")
    assert len(blind_states) == 1                        # the control: without the rule the wizard is one state


PAGES["/writes"] = """<!doctype html><title>w</title><main id="m"></main><script>
m.innerHTML = '<h2>Step 1</h2><button id="a">Yes</button><button>No</button>';
a.onclick = () => { m.innerHTML = '<h2>Step 2</h2><label><input type="radio" name="r" value="a">A</label><input name="who"><button>Send it</button>'; };
</script>"""


def test_a_wizard_that_stops_at_a_step_with_text_fields_is_named(site):
    run = walked(site, "/writes", max_depth=4)
    messages = [c.message for c in run.checkpoints]
    assert messages == ['A wizard stopped after 1 step(s): Click "Send it" was not pressed'], messages
    assert "contact form" in run.checkpoints[0].detail
    assert "A wizard stopped after 1 step(s)" in render_html(run)                  # the report names it


def test_a_steps_wizard_marks_survive_a_copy_and_are_not_written():
    step = Transition(from_fp="a", to_fp="b", action_label="Next", action_norm_signature="next", risk=Risk.SAFE)
    step.wizard, step.block_before = True, "block"
    copy = Transition(**{**step.__dict__})
    assert (copy.wizard, copy.block_before) == (True, "block")
    run = RunResult(project="p", start_url="http://x/", config={})
    run.flows = [Flow(id=1, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=[step])]
    written = run._document()["flows"][0]["transitions"][0]
    assert "wizard" not in written and "block_before" not in written and written["action_label"] == "Next"
    assert step.wizard                                                            # writing takes nothing from the walk
