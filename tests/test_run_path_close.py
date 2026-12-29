"""A browser that is gone must stay visible even when closing the page's context raises (a `finally` that raised
used to replace BrowserClosed, or a normal return, with an ordinary exception: an interrupted run could look
normal again). Fake browser objects only."""
import pytest

from flowscout.crawler import BrowserClosed, _run_path
from flowscout.models import RunResult


class Page:
    def __init__(self, goto_error):
        self._goto_error = goto_error

    def goto(self, *a, **k):
        if self._goto_error:
            raise self._goto_error

    def wait_for_timeout(self, ms):
        pass

    def __getattr__(self, name):                     # anything else the replay touches is not what this test is about
        raise AssertionError(f"unexpected page.{name}")


class Context:
    def __init__(self, goto_error, close_error):
        self._goto_error, self._close_error, self.closed = goto_error, close_error, 0

    def new_page(self):
        return Page(self._goto_error)

    def close(self):
        self.closed += 1
        if self._close_error:
            raise self._close_error


class Browser:
    def __init__(self, connected, goto_error=None, close_error=None):
        # `connected` is one answer, or a list: one answer per is_connected() call, the last one repeating
        self._answers, self.context = list(connected) if isinstance(connected, list) else [connected], Context(goto_error, close_error)

    def is_connected(self):
        return self._answers.pop(0) if len(self._answers) > 1 else self._answers[0]

    def new_context(self, **k):
        return self.context


def go(browser):
    run = RunResult(project="p", start_url="http://x.test/", config={})
    config = {"start_url": "http://x.test/", "allowed_domains": ["x.test"], "allow_mutating": True}
    return _run_path(browser, config, [], run, {}), run


def test_a_dead_browser_whose_context_will_not_close_is_still_browser_closed():
    gone = Browser(connected=False, goto_error=RuntimeError("Target closed"), close_error=RuntimeError("Target closed"))
    with pytest.raises(BrowserClosed, match="stopped: the browser closed unexpectedly"):
        go(gone)
    assert gone.context.closed == 1


def test_a_failed_close_with_the_browser_alive_is_dropped_and_the_checkpoint_stays():
    alive = Browser(connected=True, goto_error=RuntimeError("net::ERR_TIMED_OUT"), close_error=RuntimeError("odd"))
    result, run = go(alive)
    assert result is None and [c.message for c in run.checkpoints] == ["Could not load start_url for this replay"]


def test_a_clean_close_changes_nothing():
    alive = Browser(connected=True, goto_error=RuntimeError("net::ERR_TIMED_OUT"))
    result, run = go(alive)
    assert result is None and alive.context.closed == 1


def test_a_browser_that_dies_after_a_normal_looking_failure_is_still_browser_closed():
    # the failed load is first written down as an ordinary checkpoint (the browser was still there), then the browser
    # is gone when the context is closed: without the check the call returns None as if nothing had happened
    dying = Browser(connected=[True, False], goto_error=RuntimeError("net::ERR_TIMED_OUT"), close_error=RuntimeError("Target closed"))
    with pytest.raises(BrowserClosed, match="closing the page's context"):
        go(dying)
