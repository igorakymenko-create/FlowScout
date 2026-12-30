"""Stop, progress, one run per project, and what a run that did not finish leaves behind (part b of the new page)."""
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.error import URLError
from urllib.request import Request, urlopen

import pytest

from flowscout import crawler, progress
from flowscout.web import assemble
from flowscout.web import runs as runs_module

ROOT = Path(__file__).resolve().parents[1]

HOME = b"""<!doctype html><title>Home</title><h1>Home</h1>
<a href="/a">Page A</a> <a href="/b">Page B</a> <a href="/c">Page C</a> <a href="/pick">Pick</a>"""
SUB = b"""<!doctype html><title>Sub PATH</title><h1>Sub PATH</h1>
<a href="/PATH/deeper">Deeper of PATH</a> <a href="/">Back</a>"""
PICK = b"""<!doctype html><title>Pick</title><h1>Pick</h1><form onsubmit="return false">
<fieldset><legend>Size</legend><label><input type="radio" name="size" value="s">Small</label>
<label><input type="radio" name="size" value="l">Large</label></fieldset>
<fieldset><legend>Colour</legend><label><input type="radio" name="colour" value="r">Red</label>
<label><input type="radio" name="colour" value="g">Green</label></fieldset>
</form><button type="button" onclick="document.body.append('shown')">Show</button>"""


@pytest.fixture(scope="module")
def site():
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright
    try:
        with sync_playwright() as pw:
            pw.chromium.launch().close()
    except Exception:
        pytest.skip("Playwright Chromium is not available")
    slow = {"s": 0.0}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            time.sleep(slow["s"])
            to = {"/to-www": "www.localhost", "/to-other": "localhost"}.get(self.path)
            if to:
                self.send_response(302)
                self.send_header("Location", f"http://{to}:{self.server.server_address[1]}/")
                self.end_headers()
                return
            part = self.path.strip("/").split("/")[0]
            body = HOME if not part else PICK if part == "pick" else SUB.replace(b"PATH", part.encode())
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                pass                                # the browser was closed while waiting

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield {"host": f"127.0.0.1:{srv.server_address[1]}", "slow": slow}
    srv.shutdown()


@pytest.fixture
def work(tmp_path, monkeypatch):
    """A folder of its own for runs/ and projects/, and nothing left over from another test."""
    monkeypatch.chdir(tmp_path)
    for store in (assemble._runs, assemble._active, runs_module._last):
        store.clear()
    yield tmp_path
    deadline = time.monotonic() + 60
    for operation in list(assemble._active.values()):
        operation.progress.request_stop()
    while assemble._active and time.monotonic() < deadline:
        time.sleep(0.1)


def _config(site, project="t", **more):
    host = site["host"]
    limits = {"max_depth": 2, "max_breadth_per_state": 6, "max_states": 20, "max_flows": 30,
              "stable_quiet_ms": 0, "api_wait_ms": 0, **more.pop("limits", {})}
    return {"project": project, "start_url": f"http://{host}/", "allowed_domains": [host], "limits": limits,
            "semantic_dedup": {"enabled": False}, "record_api_calls": False, **more}


@pytest.fixture
def browsers(monkeypatch):
    """Every browser any run launches, to ask afterwards whether it was closed."""
    from playwright.sync_api import BrowserType
    real, launched = BrowserType.launch, []

    def launch(self, *args, **kwargs):
        launched.append(real(self, *args, **kwargs))
        return launched[-1]
    monkeypatch.setattr(BrowserType, "launch", launch)
    return launched


def _closed(launched) -> bool:
    return bool(launched) and not any(b.is_connected() for b in launched)


def _watched(on_step, run_it):
    watch = progress.Progress()
    watch.on_step = on_step
    with progress.watching(watch):
        return watch, run_it()


def _stop_when(condition):
    def on_step(watch):
        if condition(watch):
            watch.request_stop()
    return on_step


def _wait(run_id, seconds=90):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if assemble._runs[run_id].status != "running":
            return assemble._runs[run_id]
        time.sleep(0.05)
    raise AssertionError("the run did not end")


def _state_bytes(work) -> dict:
    return {str(p.relative_to(work)): p.read_bytes() for p in (work / "projects").rglob("*") if p.is_file()}


def _stopping_runs(monkeypatch, on_step):
    """Every operation the server starts from now on gets `on_step`."""
    class Hooked(progress.Progress):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.on_step = on_step
    monkeypatch.setattr(assemble.progress, "Progress", Hooked)


# -- the crawler ---------------------------------------------------------------------------------------------------

def test_stop_ends_the_walk_closes_the_browser_and_says_who_stopped(site, browsers):
    watch, run = _watched(_stop_when(lambda w: w.pressed == 3), lambda: crawler.crawl(_config(site)))
    assert run.run_status == progress.STOPPED
    assert watch.pressed == 3 and 0 < len(run.flows) < 4
    assert run.semantic_dedup_status == "skipped: the run was stopped"
    assert run.checkpoints == [], [c.message for c in run.checkpoints]
    assert _closed(browsers)


def test_after_a_stop_no_further_page_is_asked_for_in_the_other_languages(site, monkeypatch):
    from flowscout import locales
    config = {**_config(site, locales={"patterns": {"en": "/en", "uk": "/uk"}, "primary": "en"}),
              "start_url": f"http://{site['host']}/en"}
    real, visited = locales._visit, []
    watch = progress.Progress()

    def visit(page, url):
        visited.append(url)
        watch.request_stop()
        return real(page, url)
    monkeypatch.setattr(locales, "_visit", visit)
    with progress.watching(watch):
        run = crawler.crawl(config)
    assert run.run_status == progress.STOPPED
    assert len(visited) == 2, visited                   # the page in hand is finished: itself and its other language


def test_a_stop_that_is_already_there_loads_nothing(site, browsers, monkeypatch):
    loaded = []
    monkeypatch.setattr(crawler, "load_and_wait", lambda *a, **k: loaded.append(1))
    watch = progress.Progress()
    watch.request_stop()
    with progress.watching(watch):
        run = crawler.crawl(_config(site))
    assert run.run_status == progress.STOPPED and not loaded and not run.states and _closed(browsers)


def test_stop_during_the_second_look_keeps_the_walk(site, browsers):
    config = _config(site, limits={"max_breadth_per_state": 1, "second_pass": True})
    seen = []

    def on_step(watch):
        seen.append(watch.stage)
        if watch.stage == progress.SECOND_LOOK:
            watch.request_stop()
    _watch, run = _watched(on_step, lambda: crawler.crawl(config))
    assert seen[-1] == progress.SECOND_LOOK and progress.WALKING in seen
    assert run.run_status == progress.STOPPED and run.flows
    assert _closed(browsers)


def test_stop_in_a_scripted_scenario(site, browsers):
    config = _config(site, handoff={"steps": [{"seed_url": f"http://{site['host']}/a", "explore": True},
                                              {"seed_url": f"http://{site['host']}/b", "explore": True}]})
    _watch, run = _watched(_stop_when(lambda w: w.pressed == 3), lambda: crawler.run_handoff_scenario(config))
    assert run.run_status == progress.STOPPED and run.handoff_stop == progress.STOPPED
    assert _closed(browsers)


def test_stop_while_the_other_languages_are_checked(site, browsers):
    config = {**_config(site, locales={"patterns": {"en": "/en", "uk": "/uk"}, "primary": "en"}),
              "start_url": f"http://{site['host']}/en"}
    seen = []

    def on_step(watch):
        seen.append(watch.stage)
        if watch.stage == progress.LANGUAGES:
            watch.request_stop()
    _watch, run = _watched(on_step, lambda: crawler.crawl(config))
    assert seen[-1] == progress.LANGUAGES and run.run_status == progress.STOPPED and run.flows
    assert _closed(browsers)


def test_watching_a_run_does_not_change_what_it_finds(site):
    config = _config(site, limits={"second_pass": True, "max_breadth_per_state": 2})
    plain = crawler.crawl(config)
    watch, watched = _watched(None, lambda: crawler.crawl(config))
    of = lambda run: (sorted(run.states), [[t.action_label for t in f.transitions] for f in run.flows],
                      run.skipped_candidates)
    assert of(watched) == of(plain) and watched.run_status == "complete"
    snap = watch.snapshot()
    assert snap["pressed"] > 3 and snap["pages"] == len(watched.states) and snap["now_page"] and snap["now_button"]


def test_what_is_said_about_a_press_is_the_controls_own_words_and_never_what_was_typed():
    words = lambda meta: progress._words(SimpleNamespace(replay_meta=json.dumps(meta)))
    assert words({"tag": "button", "text": "  Place\n order "}) == "Place order"
    assert words({"tag": "input", "type": "submit", "text": "Sign in"}) == "Sign in"
    assert words({"tag": "input", "type": "text", "text": "what was typed"}) == "a field"
    assert words({"tag": "textarea", "text": "what was typed"}) == "a field"
    assert words({"tag": "direct-nav", "text": "/x?token=1"}) == "opening an address"
    assert words({"tag": "button", "text": ""}) == "a control with no text"


def test_a_secret_in_a_page_title_or_a_button_is_masked_before_it_is_said():
    run = SimpleNamespace(states={"a": SimpleNamespace(title="Hello s3cret", url_pattern="/")}, flows=[], checkpoints=[],
                          masked=lambda text: text.replace("s3cret", "***"))
    watch = progress.Progress()
    with progress.watching(watch):
        progress.press(run, SimpleNamespace(from_fp="a", replay_meta=json.dumps({"tag": "a", "text": "Log out s3cret"})))
    assert (watch.now_page, watch.now_button, watch.pressed) == ("Hello ***", "Log out ***", 1)


# -- the server's operations ----------------------------------------------------------------------------------------

def test_a_stopped_run_leaves_the_baseline_byte_for_byte(site, work, monkeypatch):
    first = _wait(assemble.start_run(_config(site)))
    assert first.status == "done" and first.summary.get("run_status") is None
    before = _state_bytes(work)
    assert before
    _stopping_runs(monkeypatch, _stop_when(lambda w: w.pressed == 2))
    run_id = assemble.start_run(_config(site))                  # check=False: a finished run would be recorded
    handle = _wait(run_id)
    assert handle.status == "done" and handle.summary["run_status"] == progress.STOPPED
    assert _state_bytes(work) == before
    out = work / "runs" / run_id
    assert not (out / "change_report.json").exists() and (out / "report.html").exists()
    assert not (out / "running.json").exists() and not assemble._active
    listed = runs_module.get_run_status(run_id)
    assert listed["why"] == "stopped" and listed["run_status"] == progress.STOPPED


def test_a_stop_after_the_last_step_still_records_nothing_and_a_later_one_is_refused(site, work, monkeypatch):
    _wait(assemble.start_run(_config(site)))
    before = _state_bytes(work)
    real, after = assemble.crawl, []

    def crawl_then_stop(config):
        run = real(config)
        assert assemble.request_stop(current[0]) is True
        return run
    monkeypatch.setattr(assemble, "crawl", crawl_then_stop)
    real_report = assemble.render_html

    def report(*args, **kwargs):
        after.append(assemble.request_stop(current[0]))         # the result is being written
        return real_report(*args, **kwargs)
    monkeypatch.setattr(assemble, "render_html", report)
    current = []
    real_thread = threading.Thread

    def thread(*args, **kwargs):
        current.append(kwargs["args"][0])
        return real_thread(*args, **kwargs)
    monkeypatch.setattr(assemble.threading, "Thread", thread)
    handle = _wait(assemble.start_run(_config(site)))
    assert handle.summary["run_status"] == progress.STOPPED and after == [False]
    assert _state_bytes(work) == before


def test_a_failed_run_says_why_after_a_restart_and_leaves_the_baseline(site, work):
    _wait(assemble.start_run(_config(site)))
    before = _state_bytes(work)
    broken = {**_config(site), "start_url": "http://127.0.0.1:1/", "allowed_domains": ["127.0.0.1:1"]}
    run_id = assemble.start_run(broken)
    handle = _wait(run_id)
    assert handle.status == "error" and "the start page did not load" in handle.error
    assert _state_bytes(work) == before and not assemble._active
    assembled = runs_module.get_run_status(run_id)
    assert assembled["why"] == "start_page"
    assemble._runs.clear()                                       # a restart
    listed = next(r for r in runs_module.list_runs() if r["run_id"] == run_id)
    assert listed["status"] == "error" and listed["why"] == "start_page"
    assert runs_module.found(run_id) is None
    assert not (work / "runs" / run_id / "running.json").exists()


def test_a_stopped_run_sends_nothing_about_the_case_file(site, work, monkeypatch):
    asked = []
    monkeypatch.setattr(assemble, "analyze_gaps", lambda *a, **k: asked.append(1))
    _stopping_runs(monkeypatch, _stop_when(lambda w: w.pressed == 1))
    cases = work / "cases.csv"
    cases.write_text("id,title,steps\n1,Open,Open Page A\n", encoding="utf-8")
    _wait(assemble.start_run(_config(site), tcms_path=str(cases)))
    assert asked == [] and not cases.exists()


def test_the_api_says_refused_stopped_and_too_late(site, work, monkeypatch):
    from fastapi.testclient import TestClient
    from flowscout.web import app
    client = TestClient(app.app)

    def busy(*args, **kwargs):
        raise assemble.AlreadyRunning("run-1", "t")
    for name in ("resume_flow_in_run", "resume_all_blocked_in_run", "explore_combination_in_run",
                 "explore_combinations_pairwise_in_run", "create_run"):
        monkeypatch.setattr(assemble, name, busy)
    for url, body in (("/api/runs/r/resume", {"flow_id": 1}), ("/api/runs/r/resume-all", {}),
                      ("/api/runs/r/explore-combination", {"state_fp": "a", "candidate_indices": [0]}),
                      ("/api/runs/r/explore-combinations-pairwise", {"state_fp": "a"}), ("/api/runs", {})):
        answer = client.post(url, json=body)
        assert answer.status_code == 409 and answer.json()["run_id"] == "run-1", url

    class Run:
        summary = lambda self: {}
    for name in ("resume_flow_in_run", "resume_all_blocked_in_run"):
        monkeypatch.setattr(assemble, name, lambda *a, **k: {"run": Run(), "delta": {}, "results": [], "stopped": True})
    for url, body in (("/api/runs/r/resume", {"flow_id": 1}), ("/api/runs/r/resume-all", {})):
        assert client.post(url, json=body).json()["delta"] == {"stopped": True}

    monkeypatch.setattr(assemble, "request_stop", lambda run_id: False)
    assert client.post("/api/runs/r/stop").status_code == 409


def test_a_run_leaves_the_running_list_and_ends_in_one_step(site, work, monkeypatch):
    """The page asks what is running and then what the runs are: between the two there is no moment at which a run is
    in neither. Found on the page: the ended run stayed "Running" for ever, with no changes to show."""
    between = []

    class Watched:
        def __init__(self):
            self.real = threading.Lock()

        def __enter__(self):
            self.real.acquire()

        def __exit__(self, *exc):
            between.extend(run_id for run_id, handle in assemble._runs.items()
                           if handle.status == "running" and run_id not in assemble._active)
            self.real.release()
    monkeypatch.setattr(assemble, "_lock", Watched())
    assert _wait(assemble.start_run(_config(site))).status == "done"
    assert between == []


def test_one_run_per_project_at_a_time(site, work, monkeypatch):
    hold = threading.Event()
    real = assemble.crawl
    monkeypatch.setattr(assemble, "crawl", lambda config: (hold.wait(60), real(config))[1])
    run_id = assemble.start_run(_config(site))
    try:
        with pytest.raises(assemble.AlreadyRunning) as refused:
            assemble.start_run(_config(site))
        assert refused.value.run_id == run_id
        other = assemble.start_run(_config(site, project="other"))       # another project is not in its way
        variant = assemble.start_run(_config(site, variant="tenant-b"))  # and neither is another baseline
        with pytest.raises(ValueError):
            runs_module.delete_run(run_id)
        cases = work / "cases.csv"
        cases.write_text("x", encoding="utf-8")
        with pytest.raises(assemble.AlreadyRunning):
            assemble.create_run(_config(site), tcms_path=str(cases))
        assert not cases.exists()
        assert {r["run_id"] for r in runs_module.list_runs() if r["status"] == "running"} == {run_id, other, variant}
    finally:
        hold.set()
    for each in (run_id, other, variant):
        _wait(each)
    assert _wait(assemble.start_run(_config(site))).status == "done"


def test_what_the_page_is_told_about_a_run_going_on(site, work, monkeypatch):
    _wait(assemble.start_run(_config(site)))
    hold, at = threading.Event(), threading.Event()

    def on_step(watch):
        if watch.pressed == 2:
            at.set()
            hold.wait(60)
    _stopping_runs(monkeypatch, on_step)
    run_id = assemble.start_run(_config(site, credentials={"user": "someone", "password": "never-shown"}))
    try:
        assert at.wait(60)
        (live,) = runs_module.active()
        assert live["run_id"] == run_id and live["kind"] == "run" and live["stage"] == progress.WALKING
        assert live["pressed"] == 2 and live["max_paths"] == 30 and live["max_pages"] == 21
        assert live["last_run_s"] is not None and live["long_wait_s"] == 8 and not live["stopping"]
        assert "never-shown" not in json.dumps(live)
        assert assemble.request_stop(run_id) is True
        assert runs_module.active()[0]["stopping"]
    finally:
        hold.set()
    _wait(run_id)
    assert runs_module.active() == [] and assemble.request_stop(run_id) is None


def test_no_last_duration_when_the_limits_differ(site, work, monkeypatch):
    _wait(assemble.start_run(_config(site)))
    assert runs_module.last_duration("x-1", "t", _config(site)) is not None
    assert runs_module.last_duration("x-2", "t", _config(site, limits={"max_depth": 3})) is None
    assert runs_module.last_duration("x-3", "someone-else", _config(site)) is None


def _finished_run(site, **more):
    run_id = assemble.start_run(_config(site, **more))
    assert _wait(run_id).status == "done"
    return run_id, assemble.RUNS_DIR / run_id / "flows.json"


def test_stop_during_one_resume_leaves_the_run_as_it_was(site, work, monkeypatch, browsers):
    run_id, flows = _finished_run(site, limits={"max_depth": 1})
    run = assemble._load_run(run_id)
    target = next(f for f in run.flows if f.resumable)
    before = flows.read_bytes()
    _stopping_runs(monkeypatch, _stop_when(lambda w: w.pressed == 2))
    del browsers[:]
    result = assemble.resume_flow_in_run(run_id, target.id, {"max_depth": 4})
    assert result["stopped"] and result["delta"]["new_flows"] == 0
    assert flows.read_bytes() == before and _closed(browsers) and not assemble._active


def test_stop_during_resume_all_keeps_the_flows_already_finished(site, work, monkeypatch, browsers):
    run_id, flows = _finished_run(site, limits={"max_depth": 1})
    assert sum(f.resumable for f in assemble._load_run(run_id).flows) > 2
    real, done, tried = assemble.resume_flow, [], []

    def resume_and_count(run, *args, **kwargs):
        tried.append(1)
        real(run, *args, **kwargs)
        done.append(len(run.flows))
    monkeypatch.setattr(assemble, "resume_flow", resume_and_count)
    # stop once the second flow has already added something: that half must not reach the file
    _stopping_runs(monkeypatch, _stop_when(lambda w: bool(done) and w.paths > done[0]))
    before = len(json.loads(flows.read_text(encoding="utf-8"))["flows"])
    del browsers[:]
    result = assemble.resume_all_blocked_in_run(run_id, depth_increment=3)
    assert result["stopped"] and len(done) == 1 and len(tried) == 2 and [r["status"] for r in result["results"]] == ["ok"]
    assert len(json.loads(flows.read_text(encoding="utf-8"))["flows"]) == done[0] > before
    assert result["delta"]["new_flows"] == done[0] - before
    assert _closed(browsers) and not assemble._active


def test_a_run_being_continued_cannot_be_deleted(site, work, monkeypatch):
    run_id, flows = _finished_run(site, limits={"max_depth": 1})
    target = next(f for f in assemble._load_run(run_id).flows if f.resumable)
    refused = []

    def on_step(watch):
        if not refused:
            with pytest.raises(ValueError):
                runs_module.delete_run(run_id)
            refused.append(1)
    _stopping_runs(monkeypatch, on_step)
    assemble.resume_flow_in_run(run_id, target.id, {"max_depth": 2})
    assert refused and flows.exists()


def test_a_marker_this_server_left_behind_is_not_an_interrupted_run(work):
    d = work / "runs" / "mine"
    d.mkdir(parents=True)
    (d / "running.json").write_text('{"project": "t"}', encoding="utf-8")
    assert runs_module._unfinished("mine", d)["why"] == "interrupted"
    assemble._runs["mine"] = assemble.RunHandle(run_id="mine", config={}, status="done")
    assert runs_module._unfinished("mine", d) is None


def test_a_control_left_out_twice_is_listed_once(work):
    d = work / "runs" / "r"
    d.mkdir(parents=True)
    skip = {"state_fp": "a", "label": 'Open "X"', "reason": "max_depth limit reached"}
    (d / "flows.json").write_text(json.dumps({"project": "t", "config": {}, "summary": {},
                                              "skipped_candidates": [skip, dict(skip)],
                                              "second_pass": {"left": [dict(skip)]}}), encoding="utf-8")
    (group,) = runs_module.found("r")["not_opened"]
    assert group["count"] == 1 and len(group["items"]) == 1


def _choices(run_id):
    run = assemble._load_run(run_id)
    for fp, node in run.states.items():
        picked = [i for i, c in enumerate(node.candidates) if c.is_choice]
        if picked:
            return fp, picked
    raise AssertionError("no page with choices")


@pytest.mark.parametrize("operation", ["combination", "pairwise"])
def test_stop_during_a_combination_writes_nothing(site, work, monkeypatch, browsers, operation):
    run_id, flows = _finished_run(site)
    fp, picked = _choices(run_id)
    before = flows.read_bytes()
    _stopping_runs(monkeypatch, _stop_when(lambda w: True))
    del browsers[:]
    if operation == "combination":
        result = assemble.explore_combination_in_run(run_id, fp, picked[:1], {})
    else:
        result = assemble.explore_combinations_pairwise_in_run(run_id, fp, {})
        assert result["pairwise"]["results"] == []
    assert result["stopped"] and flows.read_bytes() == before and _closed(browsers) and not assemble._active


def test_a_resume_is_refused_while_the_project_is_being_crawled(site, work, monkeypatch):
    run_id, _flows = _finished_run(site, limits={"max_depth": 1})
    target = next(f for f in assemble._load_run(run_id).flows if f.resumable)
    hold = threading.Event()
    real = assemble.crawl
    monkeypatch.setattr(assemble, "crawl", lambda config: (hold.wait(60), real(config))[1])
    going = assemble.start_run(_config(site))
    try:
        with pytest.raises(assemble.AlreadyRunning):
            assemble.resume_flow_in_run(run_id, target.id, {})
        with pytest.raises(assemble.AlreadyRunning):
            assemble.resume_all_blocked_in_run(run_id)
    finally:
        hold.set()
    _wait(going)


def test_what_was_not_opened_is_grouped_by_why(site, work):
    run_id, _flows = _finished_run(site, limits={"max_depth": 1, "max_breadth_per_state": 2})
    found = runs_module.found(run_id)
    groups = {g["why"]: g for g in found["not_opened"]}
    assert "max_breadth_per_state" in groups
    group = groups["max_breadth_per_state"]
    assert group["count"] >= 1 and group["items"][0]["label"] and group["items"][0]["page"]
    assert found["summary"]["states_discovered"] and found["why"] is None and found["changes"]["baseline"]


def test_each_reason_has_its_group():
    skip = lambda reason, risk="safe": runs_module._group_of({"reason": reason, "risk": risk})
    assert skip("breadth limit exceeded") == "max_breadth_per_state"
    assert skip("max_depth limit reached") == "max_depth"
    assert skip("looks like delete", "destructive") == "destructive"
    assert skip("mutating action withheld (allow_mutating=false)", "mutating") == "mutating"
    assert skip("obstructed by another element: x") == "covered"
    assert skip("no credentials for this persona") == "no_credentials"
    assert skip("something else") == "other"
    assert runs_module.reason("stopped: the browser closed", None)["why"] == "browser"
    assert runs_module.reason(None, "Executable doesn't exist at x")["why"] == "no_browser"
    assert runs_module.reason(None, "boom")["why"] == "other" and runs_module.reason(None, None)["why"] is None


# -- a real server: closed while it runs ----------------------------------------------------------------------------

def _serve(folder):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "flowscout.web.app:app", "--port", str(port)],
                            cwd=folder, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    for _ in range(300):
        try:
            urlopen(base + "/api/runs", timeout=1).close()
            return proc, base
        except (URLError, OSError):
            time.sleep(0.1)
    proc.kill()
    raise AssertionError("the server did not start")


def _call(url, body=None):
    data = None if body is None else json.dumps(body).encode()
    request = Request(url, data=data, method="GET" if body is None else "POST",
                      headers={"Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=60) as answer:
            return answer.status, json.loads(answer.read())
    except Exception as exc:
        if not hasattr(exc, "code"):
            raise
        return exc.code, json.loads(exc.read())


def _until(condition, seconds=90):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = condition()
        if value:
            return value
        time.sleep(0.1)
    raise AssertionError("never happened")


def test_a_server_closed_during_a_run_calls_it_interrupted_and_records_nothing(site, work):
    proc, base = _serve(work)
    try:
        status, first = _call(base + "/api/runs?baseline=record", _config(site))
        assert status == 200, first
        _until(lambda: _call(base + f"/api/runs/{first['run_id']}")[1].get("status") == "done")
        before = _state_bytes(work)
        assert before
        site["slow"]["s"] = 1.0
        status, going = _call(base + "/api/runs?baseline=record", _config(site))
        assert status == 200
        status, refused = _call(base + "/api/runs?baseline=record", _config(site))
        assert status == 409 and refused["run_id"] == going["run_id"]
        _until(lambda: _call(base + "/api/active")[1][0]["pressed"] >= 1)
        assert _call(base + "/api/runs/no-such/stop", {})[0] == 404
    finally:
        proc.kill()
        proc.wait(30)
        site["slow"]["s"] = 0.0
    proc, base = _serve(work)
    try:
        listed = {r["run_id"]: r for r in _call(base + "/api/runs")[1]}
        gone = listed[going["run_id"]]
        assert gone["status"] == "error" and gone["why"] == "interrupted" and gone["run_status"] == "interrupted"
        assert _call(base + f"/api/runs/{going['run_id']}")[1]["why"] == "interrupted"
        assert _call(base + f"/api/runs/{going['run_id']}/found")[0] == 404
        assert _call(base + "/api/active")[1] == []
        assert _state_bytes(work) == before
    finally:
        proc.kill()
        proc.wait(30)
