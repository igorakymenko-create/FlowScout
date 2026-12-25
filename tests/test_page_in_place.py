"""The walk keeps the page of its last trial open: a trial that starts from the path just walked replays nothing,
and only after the open page was read again and has the fork's fingerprint (Dec 2026). Needs a Playwright
Chromium; skipped when it can't be launched."""
import json
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout import cli, crawler
from flowscout.crawler import _OpenPage, _run_path, crawl
from flowscout.models import Risk, RunResult, Transition
from flowscout.report import render_html

PAGES = {
    "/": '<title>Home</title><a href="/a">Go A</a>',
    "/a": '<title>A</title><a href="/b">Go B</a> <a href="/side">Go Side</a>',
    "/b": '<title>B</title><a href="/c">Go C</a>',
    "/c": '<title>C</title><button onclick="this.textContent=\'done\'">Press</button>',
    "/side": '<title>Side</title><p>end</p>',
}


class _Site(BaseHTTPRequestHandler):
    hits: Counter = Counter()

    def do_GET(self):
        path = self.path.split("?")[0]
        type(self).hits[path] += 1
        self.send_response(200 if path in PAGES else 404)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(("<!doctype html>" + PAGES.get(path, "")).encode())

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module", autouse=True)
def chromium():
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright
    try:
        with sync_playwright() as pw:
            pw.chromium.launch().close()
    except Exception:
        pytest.skip("Playwright Chromium is not available")


@pytest.fixture
def site():
    _Site.hits = Counter()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/"
    server.shutdown()


def _config(url, **extra):
    return {"project": "inplace", "start_url": url, "allowed_domains": ["127.0.0.1"],
            "limits": {"max_depth": 5, "max_breadth_per_state": 10, "max_states": 20, "max_flows": 60}, **extra}


def _shape(run):
    return ([(f.status.value, [(t.action_label, t.outcome, t.from_fp, t.to_fp) for t in f.transitions],
              f.end_state_fp) for f in run.flows], sorted(run.states))


def _told(run):
    """Every flow with each step's outcome and error, and the checkpoints: what a failure here needs to be explained."""
    lines = [f"  #{f.id} {f.status.value} ({f.dedup_reason}): "
             + " > ".join(f"{t.action_label} [{t.outcome}]" + (f" {t.detail[:300]}" if t.detail else "")
                          for t in f.transitions) for f in run.flows]
    lines += [f"  checkpoint {c.kind}: {c.message} {c.detail[:300]}" for c in run.checkpoints]
    return "\n".join(lines)


def test_a_crawl_is_the_same_with_and_without_and_loads_less(site, monkeypatch):
    with_it = crawl(_config(site))
    loads_with = sum(_Site.hits.values())
    _Site.hits.clear()
    monkeypatch.setattr(_OpenPage, "is_at", lambda self, path: False)
    without = crawl(_config(site))
    told = f"with the page kept open:\n{_told(with_it)}\nwithout:\n{_told(without)}"
    assert _shape(with_it) == _shape(without), told
    assert not without.in_place
    assert with_it.in_place["reused"] >= 3 and with_it.in_place["steps_not_replayed"] > with_it.in_place["reused"]
    assert with_it.in_place.get("differed", 0) == 0
    assert loads_with < sum(_Site.hits.values())


def test_nothing_is_left_open_after_the_walk(site, monkeypatch):
    made = []
    real = _OpenPage.__init__
    monkeypatch.setattr(_OpenPage, "__init__", lambda self: (made.append(self), real(self))[1])
    closed = []
    real_close = _OpenPage.close
    monkeypatch.setattr(_OpenPage, "close", lambda self: (closed.append(self.context), real_close(self))[1])
    crawl(_config(site))
    assert made and all(p.context is None for p in made)
    assert any(c is not None for c in closed)


# ------------------------------------------------------------------------------------------- one trial at a time
@pytest.fixture
def walk(site):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        config = _config(site)
        run = RunResult(project="inplace", start_url=site, config=config)

        def trial(path, open_page, cfg=config):
            return _run_path(browser, cfg, path, run, {}, open_page=open_page)

        def step(found, label):
            c = next(c for c in found.candidates if label in c.selector)
            return Transition(from_fp=found.fp, to_fp=None, action_label=label, action_norm_signature=c.norm_signature,
                              risk=Risk.SAFE, replay_meta=c.selector)

        yield trial, step, run, config
        browser.close()


def _at_a(trial, step):
    open_page = _OpenPage()
    home = trial([], None)
    first = step(home, "Go A")
    return open_page, first, trial([first], open_page)


def test_the_open_page_is_used_when_it_still_matches(walk):
    trial, step, run, _ = walk
    open_page, first, a = _at_a(trial, step)
    _Site.hits.clear()
    result = trial([first, step(a, "Go B")], open_page)
    assert result.url_pattern.endswith("/b")
    assert run.in_place == {"reused": 1, "steps_not_replayed": 1}
    assert _Site.hits["/"] == 0 and _Site.hits["/a"] == 0 and _Site.hits["/b"] == 1
    open_page.close()


def test_a_page_that_differs_is_not_used(walk):
    trial, step, run, _ = walk
    open_page, first, a = _at_a(trial, step)
    second = step(a, "Go B")
    open_page.page.evaluate("document.body.insertAdjacentHTML('beforeend', '<button>Appeared</button>')")
    _Site.hits.clear()
    result = trial([first, second], open_page)
    assert run.in_place == {"differed": 1}
    assert _Site.hits["/"] == 1 and _Site.hits["/a"] == 1          # replayed from the start
    assert result.url_pattern.endswith("/b")
    open_page.close()


def test_a_page_that_cannot_be_read_is_not_used(walk):
    trial, step, run, _ = walk
    open_page, first, a = _at_a(trial, step)
    second = step(a, "Go B")
    open_page.page.close()
    assert trial([first, second], open_page).url_pattern.endswith("/b")
    assert run.in_place == {"differed": 1}
    open_page.close()


def test_only_the_path_just_walked_counts(walk):
    trial, step, run, _ = walk
    open_page, first, a = _at_a(trial, step)
    same_words = Transition(**{**first.__dict__})
    _Site.hits.clear()
    assert trial([same_words, step(a, "Go B")], open_page).url_pattern.endswith("/b")   # another path, equal labels
    assert not run.in_place and _Site.hits["/"] == 1
    open_page.close()


def test_a_shorter_or_longer_path_is_not_the_one_just_walked():
    open_page, one, two = _OpenPage(), object(), object()
    open_page.page, open_page.path = object(), [one, two]
    assert open_page.is_at([one, two])
    assert not open_page.is_at([one]) and not open_page.is_at([]) and not open_page.is_at([one, two, one])


def test_a_step_that_fails_leaves_nothing_open(walk):
    trial, step, run, _ = walk
    open_page, first, a = _at_a(trial, step)
    broken = step(a, "Go B")
    broken.replay_meta = json.dumps({"tag": "button", "text": "Not there", "id": "", "dataTest": ""})
    assert trial([first, broken], open_page) is None
    assert open_page.page is None and run.in_place["reused"] == 1


def test_a_run_with_a_mock_clock_always_replays(walk):
    trial, step, run, config = walk
    clocked = {**config, "mock_clock": {"start_at": "2026-01-01T00:00:00Z"}}
    open_page = _OpenPage()
    first = step(trial([], None), "Go A")
    a = trial([first], open_page, clocked)
    _Site.hits.clear()
    trial([first, step(a, "Go B")], open_page, clocked)
    assert not run.in_place and _Site.hits["/"] == 1
    open_page.close()


def test_the_run_says_what_it_did(site, tmp_path, capsys):
    path = tmp_path / "c.json"
    path.write_text(json.dumps(_config(site)), encoding="utf-8")
    cli.main(["crawl", "--config", str(path), "--out", str(tmp_path / "out"), "--no-state"])
    err = capsys.readouterr().err
    assert "page already in place:" in err and "step(s) not replayed, 0 differed" in err
    saved = json.loads((tmp_path / "out" / "flows.json").read_text(encoding="utf-8"))
    run = RunResult.from_json(saved)
    assert run.in_place == saved["in_place"] and run.in_place["reused"] > 0
    assert "Page already in place" in render_html(run)
    run.in_place = {}
    assert "Page already in place" not in render_html(run)
    assert "in_place" not in run.to_json()
