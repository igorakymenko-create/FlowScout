"""A wizard of four steps on one URL (tests/fixtures/wizard_one_url.html): what is read of one page, and the walk."""
import functools
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

from flowscout.crawler import _discover_state, crawl  # noqa: E402
from flowscout.models import RunResult  # noqa: E402


class _Quiet(SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def wizard():
    folder = str(Path(__file__).parent / "fixtures")
    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_Quiet, directory=folder))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/wizard_one_url.html"
    server.shutdown()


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


def state(page):
    run = RunResult(project="w", start_url=page.url, config={"allowed_domains": ["127.0.0.1"]})
    found = _discover_state(page, ["127.0.0.1"], run)
    return found[0], run.seen_fields[found[0]], found


def walked(base, query, allow_mutating=False, max_depth=8):
    return crawl({"project": "w", "start_url": base + query, "allow_mutating": allow_mutating,
                  "allowed_domains": ["127.0.0.1"], "semantic_dedup": {"enabled": False},
                  "limits": {"max_depth": max_depth, "max_breadth_per_state": 8, "max_states": 12, "max_flows": 30}})


@pytest.mark.parametrize("kind", ["buttons", "cards", "radios"])
def test_two_steps_built_alike_have_one_fingerprint(page, wizard, kind):
    page.goto(f"{wizard}?answers={kind}")
    first = state(page)[0]
    page.click("#next")
    assert page.locator("p").inner_text() == "Do you have an injury?"
    assert state(page)[0] == first                       # the question is text, and text is not in the fingerprint
    page.click("#next")
    assert state(page)[0] != first


@pytest.mark.parametrize("kind", ["buttons", "cards", "radios"])
def test_the_crawl_walks_all_four_steps_and_they_count_as_one_of_max_depth(wizard, kind):
    run = walked(wizard, f"?answers={kind}", max_depth=2)
    shown = sorted(sorted(c.label for c in s.candidates) for s in run.states.values())
    assert shown == [["Create plan", "Stretching"], ["Easy", "Hard", "I accept the terms", "Next"],
                     ["Next", "No", "Yes"], ["Next", "No", "Yes"]], shown      # steps 1 and 2 are two states
    assert max(len(f.transitions) for f in run.flows) >= 3 and not [c for c in run.checkpoints if c.kind == "error"]


@pytest.mark.parametrize("allow_mutating", [False, True])
def test_a_step_that_requires_a_radio_and_a_checkbox_is_passed(wizard, allow_mutating):
    """Its "Next" sends nothing that can be seen from the page: the block only asks to choose, so it is pressed with
    the guard on too; what is required is chosen first."""
    run = walked(wizard, "?start=3", allow_mutating)
    assert any(c.label == "Create plan" for st in run.states.values() for c in st.candidates), "step 4 not reached"
    labels = [t.action_label for f in run.flows for t in f.transitions]
    assert any("level ticked by FlowScout" in x and "terms ticked by FlowScout" in x for x in labels), labels


def test_what_is_known_about_the_fields_and_the_locked_option(page, wizard):
    page.goto(wizard + "?start=3")
    fields = state(page)[1]
    assert [(f["type"], f["label"], f["required"]) for f in fields] == [
        ("radio", "Easy", True), ("radio", "Hard", True), ("checkbox", "I accept the terms", True)]
    page.goto(wizard + "?start=4")
    _fp, _fields, found = state(page)
    assert [c.label for c in found[4]] == ["Stretching", "Create plan"]
    assert [d["text"] for d in found[6]] == ["Coach calls (Premium)"]      # aria-disabled: listed, never pressed
