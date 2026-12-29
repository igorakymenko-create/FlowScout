"""Stage 5b, `rerun`: replay the flows a blast file selected and RECORD what every step did. The
plan (what may run), the recording (ran / failed / not reached / withheld), the header `verify`
will rely on; then the real thing in a browser. No verdicts here, by design."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout import blast, rerun
from flowscout.cli import main
from flowscout.crawler import BrowserClosed, StepObservation
from flowscout.models import Checkpoint, Flow, FlowStatus, Risk, RunResult, StateNode, Transition


def step(label, risk=Risk.SAFE, outcome="ok", sig=None, to="s2"):
    return Transition(from_fp="s1", to_fp=to, action_label=label, action_norm_signature=sig or label.lower().replace(" ", "-"),
                      risk=risk, outcome=outcome, replay_meta=json.dumps({"tag": "button", "text": label}))


def make_run(*flows, persona="default", handoff=(), **config):
    run = RunResult(project="p", start_url="https://app.test/", run_id="ref1",
                    config={"allowed_domains": ["app.test"], "limits": {"max_depth": 3}, "credentials": {"u": "x"}, "allow_mutating": True,
                            **config})
    run.states["s1"] = StateNode(fingerprint="s1", url_pattern="https://app.test/", raw_url="https://app.test/", title="h", candidates=[])
    for i, steps in enumerate(flows, 1):
        run.flows.append(Flow(id=i, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=list(steps),
                              persona=persona, origin_note=("Multi-actor handoff scenario" if i in handoff else "")))
    return run


def blast_for(run, tmp_path, touched=(), unknown=(), negatives=(), component="service:payment"):
    doc = {"format": blast.FORMAT, "run": "x", "component": {"id": component}, "set": {
        "component": component, "touched": list(touched), "unknown": list(unknown),
        "negatives": {"requested": len(negatives), "seed": 0, "available": len(negatives), "flows": list(negatives)},
        "reference": {"run_id": run.run_id, "structure_sha256": blast.structure_hash(run)}}}
    path = tmp_path / "blast.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path, doc


def obs(label, **kw):
    return StepObservation(label=label, signature=label.lower(), from_fp="s1", api_calls=kw.pop("api_calls", []),
                           trace_ids=kw.pop("trace_ids", ["t-" + label]), state_fp=kw.pop("state_fp", "s2"),
                           url_pattern="https://app.test/", **kw)


class Fake:
    """A runner that records what it was asked and answers from a script (per flow, in call order)."""
    def __init__(self, *scripts):
        self.scripts, self.calls = list(scripts), []

    def __call__(self, transitions, cfg, credentials, scratch):
        self.calls.append({"labels": [t.action_label for t in transitions], "cfg": cfg, "credentials": credentials})
        script = self.scripts.pop(0) if self.scripts else "ok"
        if isinstance(script, Exception):
            raise script
        if script == "ok":
            return [obs(t.action_label) for t in transitions]
        if isinstance(script, tuple) and script[0] == "fail_at":
            i = script[1]
            return [obs(t.action_label) for t in transitions[:i]] + [StepObservation(
                label=transitions[i].action_label, signature="x", from_fp="s1", error="locator not found")]
        if isinstance(script, tuple) and script[0] == "start_failed":
            scratch.checkpoints.append(Checkpoint(kind="error", flow_id=None, state_fp=None,
                                                  message="Could not load start_url for this replay", detail="refused"))
            return []
        raise AssertionError(script)


def go(run, tmp_path, runner, groups, label="control", include_mutating=False, wait_ms=10_000, **kw):
    path, doc = blast_for(run, tmp_path, **groups)
    return rerun.rerun(run, "ref-dir", doc, path, label, include_mutating, wait_ms, runner, **kw)


def statuses(doc, flow_id):
    return [s["status"] for s in next(f for f in doc["flows"] if f["flow_id"] == flow_id)["steps"]]


# ------------------------------------------------------------------------------- the plan

def test_a_flow_of_safe_steps_is_all_runnable():
    run = make_run([step("Open A"), step("Open B")])
    p = rerun.plan_flow(run.flows[0], include_mutating=False)
    assert p["runnable"] == 2 and [s["status"] for s in p["steps"]] == ["pending", "pending"]


def test_a_mutating_step_is_withheld_and_everything_after_it_is_not_reached():
    run = make_run([step("Open"), step("Add to cart", Risk.MUTATING), step("Open cart")])
    p = rerun.plan_flow(run.flows[0], include_mutating=False)
    assert [s["status"] for s in p["steps"]] == ["pending", rerun.WITHHELD_MUTATING, rerun.NOT_REACHED]
    assert p["runnable"] == 1 and "--include-mutating" in p["steps"][1]["why"] and "after step 2" in p["steps"][2]["why"]


def test_the_text_counts_steps_from_one_and_the_indexes_stay_zero_based():
    run = make_run([step("Add to cart", Risk.MUTATING), step("After")])
    p = rerun.plan_flow(run.flows[0], include_mutating=False)
    assert p["steps"][1]["why"].startswith("after step 1:") and [s["index"] for s in p["steps"]] == [0, 1]


def test_runnable_steps_that_are_not_a_prefix_fail_loudly():
    with pytest.raises(AssertionError, match="not a prefix"):
        list(rerun._prefix([{"index": 0, "status": "pending"}, {"index": 1, "status": "ran"}, {"index": 2, "status": "pending"}]))
    assert [s["index"] for s in rerun._prefix([{"index": 0, "status": "pending"}, {"index": 1, "status": "x"}])] == [0]


def test_include_mutating_runs_it():
    run = make_run([step("Open"), step("Add to cart", Risk.MUTATING)])
    assert rerun.plan_flow(run.flows[0], include_mutating=True)["runnable"] == 2


def test_a_destructive_step_is_never_replayed_whatever_the_flag():
    run = make_run([step("Open"), step("Delete account", Risk.DESTRUCTIVE)])
    p = rerun.plan_flow(run.flows[0], include_mutating=True)
    assert [s["status"] for s in p["steps"]] == ["pending", rerun.WITHHELD_DESTRUCTIVE] and p["runnable"] == 1


@pytest.mark.parametrize("outcome", ["skipped", "error", "blocked"])
def test_a_step_the_reference_never_executed_is_not_replayed(outcome):
    run = make_run([step("Open"), step("Weird", outcome=outcome, to=None), step("After")])
    p = rerun.plan_flow(run.flows[0], include_mutating=True)
    assert [s["status"] for s in p["steps"]] == ["pending", rerun.NOT_EXECUTED_IN_REFERENCE, rerun.NOT_REACHED]
    assert outcome in p["steps"][1]["why"]


def test_a_revisit_is_replayed_like_an_ok_step():
    run = make_run([step("Click X", outcome="revisit")])
    assert rerun.plan_flow(run.flows[0], include_mutating=False)["runnable"] == 1


# --------------------------------------------------------------- recording what happened

def test_every_step_that_ran_carries_its_observation_and_the_state_it_left(tmp_path):
    run = make_run([step("Open"), step("Click")])
    doc = go(run, tmp_path, Fake("ok"), dict(touched=[1]))
    flow = doc["flows"][0]
    assert statuses(doc, 1) == [rerun.RAN, rerun.RAN] and flow["group"] == "touched" and flow["replayed"] is True
    o = flow["steps"][0]["observation"]
    assert o["trace_ids"] == ["t-Open"] and o["state_fp"] == "s2" and o["api_calls"] == [] and o["backend_footprint"] is None
    assert flow["steps"][0]["reference_to_fp"] == "s2" and flow["started_at"] and flow["finished_at"]


def test_a_step_that_failed_is_recorded_not_dropped_and_the_ones_after_it_were_not_reached(tmp_path):
    run = make_run([step("A"), step("B"), step("C"), step("D")])
    doc = go(run, tmp_path, Fake(("fail_at", 1)), dict(touched=[1]))
    flow = doc["flows"][0]
    assert statuses(doc, 1) == [rerun.RAN, rerun.FAILED, rerun.NOT_REACHED, rerun.NOT_REACHED]
    assert flow["steps"][1]["why"] == "locator not found" and flow["steps"][1]["observation"] is not None
    assert flow["steps"][2]["why"] == "step 2 failed" and flow["steps"][2]["observation"] is None


def test_a_start_page_that_would_not_load_fails_nothing_but_reaches_nothing(tmp_path):
    run = make_run([step("A"), step("B")])
    doc = go(run, tmp_path, Fake(("start_failed",)), dict(touched=[1]))
    assert statuses(doc, 1) == [rerun.NOT_REACHED, rerun.NOT_REACHED]
    assert doc["flows"][0]["steps"][0]["why"] == "the start page could not be loaded"
    assert doc["flows"][0]["checkpoints"][0]["message"].startswith("Could not load start_url")


def test_the_runner_gets_only_the_runnable_prefix_with_the_flows_own_persona_and_the_rerun_config(tmp_path):
    run = make_run([step("Open"), step("Add to cart", Risk.MUTATING), step("After")], persona="admin",
                   personas=[{"name": "admin", "credentials": {"u": "admin-secret"}}, {"name": "default", "credentials": {}}],
                   record_api_calls=False)
    fake = Fake("ok")
    doc = go(run, tmp_path, fake, dict(touched=[1]), wait_ms=7000)
    call = fake.calls[0]
    assert call["labels"] == ["Open"], "the withheld mutating step and the one after it are not even offered"
    assert call["credentials"] == {"u": "admin-secret"}
    assert call["cfg"]["otel_propagation"] is True and call["cfg"]["record_api_calls"] is True
    assert call["cfg"]["limits"]["api_wait_ms"] == 7000 and call["cfg"]["limits"]["max_depth"] == 3
    assert statuses(doc, 1) == [rerun.RAN, rerun.WITHHELD_MUTATING, rerun.NOT_REACHED]
    assert any("record_api_calls is off" in n for n in doc["notes"]), "the operator turned recording off: say it was used anyway"


def test_without_the_recording_switched_off_there_is_no_such_note(tmp_path):
    doc = go(make_run([step("A")]), tmp_path, Fake("ok"), dict(touched=[1]))
    assert not any("record_api_calls" in n for n in doc["notes"])


def test_the_flow_groups_come_in_a_fixed_order_and_each_flow_knows_its_group(tmp_path):
    run = make_run([step("A")], [step("B")], [step("C")], [step("D")])
    doc = go(run, tmp_path, Fake(), dict(touched=[2], unknown=[1], negatives=[4, 3]))
    assert [(f["flow_id"], f["group"]) for f in doc["flows"]] == [(2, "touched"), (1, "unknown"), (4, "negative"), (3, "negative")]


def test_a_flow_with_nothing_runnable_is_listed_but_not_replayed(tmp_path):
    run = make_run([step("Add to cart", Risk.MUTATING)], [step("B")])
    fake = Fake("ok")
    doc = go(run, tmp_path, fake, dict(touched=[1, 2]))
    assert len(fake.calls) == 1 and doc["flows"][0]["replayed"] is False and doc["flows"][1]["replayed"] is True
    assert statuses(doc, 1) == [rerun.WITHHELD_MUTATING]


def test_a_browser_that_vanishes_stops_the_run_says_so_and_keeps_what_was_seen(tmp_path):
    run = make_run([step("A")], [step("B")], [step("C")])
    doc = go(run, tmp_path, Fake("ok", BrowserClosed("the browser closed")), dict(touched=[1, 2, 3]))
    assert doc["run_status"].startswith("stopped: the browser closed")
    assert statuses(doc, 1) == [rerun.RAN] and statuses(doc, 2) == [rerun.NOT_REACHED] and statuses(doc, 3) == [rerun.NOT_REACHED]
    assert doc["flows"][1]["replayed"] is False and doc["flows"][2]["steps"][0]["why"].startswith("the browser closed")


def test_one_flow_crashing_does_not_lose_the_others(tmp_path):
    run = make_run([step("A")], [step("B")])
    doc = go(run, tmp_path, Fake(RuntimeError("boom"), "ok"), dict(touched=[1, 2]))
    assert statuses(doc, 1) == [rerun.NOT_REACHED] and "boom" in doc["flows"][0]["crashed"]
    assert statuses(doc, 2) == [rerun.RAN] and doc["run_status"] == "complete"


# ----------------------------------------------------------------- the header `verify` relies on

def test_the_header_names_what_was_compared_against_and_how(tmp_path):
    run = make_run([step("A")])
    path, doc = blast_for(run, tmp_path, touched=[1])
    out = rerun.rerun(run, "ref-dir", doc, path, "fault", True, 4000, Fake("ok"), browser_version="136.0.7103.25")
    assert out["format"] == "flowscout-rerun/1" and out["label"] == "fault"
    assert out["reference"] == {"run": "ref-dir", "run_id": "ref1", "structure_sha256": blast.structure_hash(run)}
    assert out["blast"]["sha256"] == rerun.sha256_file(path) and out["blast"]["component"] == "service:payment"
    assert out["params"]["wait_ms"] == 4000 and out["params"]["include_mutating"] is True
    assert set(out["params"]["flowscout"]) == {"version", "commit", "dirty", "code_hash", "crawl_hash", "playwright_version", "browser_version"}
    assert out["params"]["flowscout"]["browser_version"] == "136.0.7103.25"      # what the browser that ran it said
    assert out["started_at"] <= out["finished_at"] and out["run_status"] == "complete"


def test_the_blast_hash_is_of_the_file_so_another_blast_file_means_another_hash(tmp_path):
    run = make_run([step("A")], [step("B")])
    p1, d1 = blast_for(run, tmp_path, touched=[1])
    a = rerun.rerun(run, "d", d1, p1, "control", False, 100, Fake("ok"))
    p2, d2 = blast_for(run, tmp_path, touched=[2])
    b = rerun.rerun(run, "d", d2, p2, "control", False, 100, Fake("ok"))
    assert a["blast"]["sha256"] != b["blast"]["sha256"] and a["reference"] == b["reference"]


def test_a_blast_file_from_another_run_is_refused(tmp_path):
    run = make_run([step("A")])
    path, doc = blast_for(run, tmp_path, touched=[1])
    other = make_run([step("A")], [step("Z")])
    with pytest.raises(rerun.RerunError, match="different run"):
        rerun.rerun(other, "d", doc, path, "control", False, 100, Fake("ok"))


def test_the_footprint_and_heat_passes_do_not_invalidate_the_blast_file(tmp_path):
    run = make_run([step("A")])
    path, doc = blast_for(run, tmp_path, touched=[1])
    run.flows[0].transitions[0].backend_footprint = {"status": "complete", "services": ["x"]}
    run.production_heat = {"flows": []}
    run.blast = {"components": []}
    rerun.check_reference(run, doc)


def test_a_bad_label_is_refused(tmp_path):
    run = make_run([step("A")])
    with pytest.raises(rerun.RerunError, match="label"):
        go(run, tmp_path, Fake(), dict(touched=[1]), label="chaos")


def test_a_flow_the_set_names_but_the_run_lacks_is_refused(tmp_path):
    run = make_run([step("A")])
    with pytest.raises(rerun.RerunError, match="not in this run"):
        go(run, tmp_path, Fake(), dict(touched=[1, 77]))


def test_a_flow_in_two_groups_is_refused():
    with pytest.raises(rerun.RerunError, match="two groups"):
        rerun.set_groups({"set": {"touched": [1], "unknown": [1], "negatives": {"flows": []}}})


def test_a_blast_file_from_before_stage_5b_says_what_to_do(tmp_path):
    p = tmp_path / "blast.json"
    p.write_text(json.dumps({"format": "flowscout-blast/1", "component": {"id": "x"}}), encoding="utf-8")
    with pytest.raises(rerun.RerunError, match="flowscout blast --component"):
        rerun.load_blast(p)
    with pytest.raises(rerun.RerunError, match="cannot read"):
        rerun.load_blast(tmp_path / "nope.json")


def test_rerun_judges_nothing_it_only_records(tmp_path):
    """No verdict word appears anywhere in what is written."""
    run = make_run([step("A"), step("B")])
    text = json.dumps(go(run, tmp_path, Fake(("fail_at", 1)), dict(touched=[1])))
    for word in ("confirmed", "silent", "unexpected", "verdict", "depends"):
        assert word not in text.lower()


def test_nothing_that_decides_identity_imports_rerun():
    import inspect
    from flowscout import change_detection, fingerprint, identity, semantic_dedup, project_state
    for mod in (fingerprint, identity, change_detection, semantic_dedup, project_state):
        assert "rerun" not in inspect.getsource(mod).replace("rerun.json", ""), mod.__name__


# -------------------------------------------------------------------------- the real thing

HOME = """<!doctype html><title>Home</title><h1>Home</h1><a href="/about">About</a>
<button data-test="cart">Add to cart</button><script>
document.querySelector('[data-test=cart]').onclick = async () => { await fetch('/api/cart', {method: 'POST', body: '{}'}); };
</script>"""
ABOUT = """<!doctype html><title>About</title><h1>About</h1><button data-test="ping">Ping</button><script>
fetch('/api/about-load');
document.querySelector('[data-test=ping]').onclick = async () => { await fetch('/api/ping', {method: 'POST', body: '{}'}); };
</script>"""


class _H(BaseHTTPRequestHandler):
    posts = []

    def log_message(self, *a):
        pass

    def _send(self, body, ctype="text/html"):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        if self.path.startswith("/api/"):
            return self._send("{}", "application/json")
        self._send(ABOUT if self.path == "/about" else HOME)

    def do_POST(self):
        _H.posts.append(self.path)
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self._send("{}", "application/json")


@pytest.fixture(scope="module")
def live():
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright
    try:
        with sync_playwright() as pw:
            pw.chromium.launch().close()
    except Exception:
        pytest.skip("Playwright Chromium is not available")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    from flowscout.crawler import crawl
    run = crawl({"project": "it", "start_url": url + "/", "allow_mutating": True,
                 "limits": {"max_depth": 3, "max_breadth_per_state": 6, "max_states": 10, "max_flows": 10},
                 "allowed_domains": ["127.0.0.1"], "semantic_dedup": {"enabled": False},
                 "record_api_calls": True, "otel_propagation": True})
    yield url, run
    server.shutdown()


def _ids(run):
    cart = next(f for f in run.flows if f.transitions[0].action_label.lower().startswith("click \"add to cart\""))
    ping = next(f for f in run.flows if len(f.transitions) == 2)
    about = next(f for f in run.flows if len(f.transitions) == 1 and f.transitions[0].action_label.startswith("Open"))
    return cart.id, ping.id, about.id


def _real(live, tmp_path, include_mutating):
    from playwright.sync_api import sync_playwright
    url, run = live
    cart, ping, about = _ids(run)
    path, doc = blast_for(run, tmp_path, touched=[ping], unknown=[cart], negatives=[about])
    _H.posts.clear()
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            out = rerun.rerun(run, "ref", doc, path, "control", include_mutating, 3000, rerun.real_runner(browser))
        finally:
            browser.close()
    return run, out, (cart, ping, about)


def test_a_real_rerun_records_every_step_and_does_not_touch_a_mutating_one(live, tmp_path):
    run, out, (cart, ping, about) = _real(live, tmp_path, include_mutating=False)
    assert statuses(out, cart) == [rerun.WITHHELD_MUTATING] and "/api/cart" not in _H.posts, "the cart was not touched"
    flow = next(f for f in out["flows"] if f["flow_id"] == ping)
    first, second = flow["steps"]
    assert [s["status"] for s in flow["steps"]] == [rerun.RAN, rerun.RAN]
    no_ids = lambda calls: [{k: v for k, v in c.items() if k != "trace_ids"} for c in calls]    # noqa: E731  (new random ids every run)
    assert no_ids(first["observation"]["api_calls"]) == [{"method": "GET", "path": "/api/about-load", "status": 200, "count": 1}]
    assert no_ids(second["observation"]["api_calls"]) == [{"method": "POST", "path": "/api/ping", "status": 200, "count": 1}]
    assert first["observation"]["trace_ids"] and set(first["observation"]["trace_ids"]).isdisjoint(second["observation"]["trace_ids"])
    ref = next(f for f in run.flows if f.id == ping)
    assert [s["observation"]["state_fp"] for s in flow["steps"]] == [t.to_fp for t in ref.transitions], \
        "an unchanged app reproduces the reference states"
    assert out["run_status"] == "complete" and statuses(out, about) == [rerun.RAN]


def test_with_include_mutating_the_cart_step_runs(live, tmp_path):
    run, out, (cart, ping, about) = _real(live, tmp_path, include_mutating=True)
    assert statuses(out, cart) == [rerun.RAN] and "/api/cart" in _H.posts


def test_a_step_that_cannot_be_found_is_recorded_as_failed_in_a_real_browser(live, tmp_path):
    from playwright.sync_api import sync_playwright
    url, run = live
    cart, ping, about = _ids(run)
    broken = json.loads(json.dumps(run.to_json()))
    for f in broken["flows"]:
        if f["id"] == ping:
            meta = json.loads(f["transitions"][1]["replay_meta"])
            for k in ("dataTest", "testId", "id", "text", "ariaLabel"):
                if k in meta:
                    meta[k] = "gone"
            f["transitions"][1]["replay_meta"] = json.dumps(meta)
    run2 = RunResult.from_json(broken)
    run2.config["limits"] = {**run2.config["limits"], "action_timeout_ms": 1500}
    path, doc = blast_for(run2, tmp_path, touched=[ping])
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            out = rerun.rerun(run2, "ref", doc, path, "fault", False, 1000, rerun.real_runner(browser))
        finally:
            browser.close()
    assert statuses(out, ping) == [rerun.RAN, rerun.FAILED]
    assert out["flows"][0]["steps"][1]["why"] and out["flows"][0]["checkpoints"]


def test_the_command_writes_rerun_json_and_says_what_it_did(live, tmp_path, capsys):
    url, run = live
    cart, ping, about = _ids(run)
    ref = tmp_path / "ref"
    ref.mkdir()
    (ref / "flows.json").write_text(json.dumps(run.to_json()), encoding="utf-8")
    path, _ = blast_for(run, tmp_path, touched=[ping], negatives=[about])
    main(["rerun", "--run", str(ref), "--blast", str(path), "--out", str(tmp_path / "out"), "--label", "control",
          "--wait-ms", "3000"])
    err = capsys.readouterr().err
    out = json.loads((tmp_path / "out" / "rerun.json").read_text(encoding="utf-8"))
    assert "rerun (control): 2 flow(s)" in err and "ran 3" in err
    assert out["format"] == "flowscout-rerun/1" and out["params"]["wait_ms"] == 3000


def test_the_command_refuses_a_blast_file_of_another_run_and_a_bad_wait(live, tmp_path, capsys):
    url, run = live
    ref = tmp_path / "ref"
    ref.mkdir()
    (ref / "flows.json").write_text(json.dumps(run.to_json()), encoding="utf-8")
    other = make_run([step("Z")])
    path, _ = blast_for(other, tmp_path, touched=[1])
    with pytest.raises(SystemExit) as exc:
        main(["rerun", "--run", str(ref), "--blast", str(path), "--out", str(tmp_path / "o"), "--label", "fault"])
    assert exc.value.code == 2 and "different run" in capsys.readouterr().err
    with pytest.raises(SystemExit) as exc:
        main(["rerun", "--run", str(ref), "--blast", str(path), "--out", str(tmp_path / "o"), "--label", "fault",
              "--wait-ms", "-3"])
    assert exc.value.code == 2 and "api_wait_ms" in capsys.readouterr().err


# ------------------------------------------------------ Stage 5b part 3: the footprint read pass

from pathlib import Path  # noqa: E402

from flowscout import otel  # noqa: E402

_FIX = Path(__file__).parent / "fixtures" / "otel"
_SPANS = otel.parse_spans((_FIX / "jaeger_v3_trace.json").read_text(encoding="utf-8"))
TRACE = _SPANS[0]["trace_id"]
BLOCK = {"kind": "jaeger", "url": "http://backend.test", "quiet_s": 1, "poll_s": 1, "max_wait_s": 30}


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, s):
        self.now += s
        assert self.now < 1000, "runaway polling"


class Traced(Fake):
    """Step A carries a trace id the backend knows, B has none, C carries one the backend never saw."""
    def __call__(self, transitions, cfg, credentials, scratch):
        self.calls.append({"labels": [t.action_label for t in transitions]})
        ids = {"A": [TRACE], "B": [], "C": ["c" * 32]}
        return [obs(t.action_label, trace_ids=ids.get(t.action_label, []), api_calls=[{"method": "GET", "path": "/x", "status": 200, "count": 1}])
                for t in transitions]


def traced_doc(tmp_path, block=BLOCK, footprint=None):
    run = make_run([step("A"), step("B"), step("C")], otel_backend=block) if block else make_run([step("A"), step("B"), step("C")])
    path, bl = blast_for(run, tmp_path, touched=[1])
    return rerun.rerun(run, "ref", bl, path, "control", False, 100, Traced(), footprint=footprint)


def fetcher(log, known=(TRACE,)):
    def fetch(tid):
        log.append(tid)
        return _SPANS if tid in known else None
    return fetch


def read(doc, block=BLOCK, log=None, **kw):
    log = [] if log is None else log
    clock = Clock()
    return rerun.read_footprints_into(doc, block, fetch=fetcher(log), clock=clock, sleep=clock.sleep, **kw)


def fp(doc, label):
    return next(s for s in doc["flows"][0]["steps"] if s["label"] == label)["observation"]["backend_footprint"]


def test_a_rerun_without_a_footprint_pass_says_so_and_keeps_the_backend_it_was_configured_with(tmp_path):
    doc = traced_doc(tmp_path)
    assert doc["otel_status"] == "not run" and doc["otel_backend"] == BLOCK
    assert fp(doc, "A") is None
    assert traced_doc(tmp_path, block=None)["otel_backend"] is None


def test_the_footprint_pass_ends_the_rerun_and_is_given_the_finished_document(tmp_path):
    seen = []
    doc = traced_doc(tmp_path, footprint=lambda d: seen.append((len(d["flows"]), d["finished_at"] != "")))
    assert seen == [(1, True)] and doc["otel_status"] == "not run", "the pass writes the status itself"


def test_every_traced_step_gets_the_footprint_of_its_own_traces(tmp_path):
    doc = traced_doc(tmp_path)
    status = read(doc)
    assert doc["otel_status"] == status and status.startswith("incomplete")
    a = fp(doc, "A")
    assert a["status"] == "complete" and a["services"] and a["traces_found"] == 1
    assert fp(doc, "B") is None, "no trace id: nothing to read, and nothing is claimed"
    assert fp(doc, "C")["status"] == "not_found" and fp(doc, "C")["traces_found"] == 0


def test_a_step_that_did_not_run_has_no_footprint_and_is_not_asked_about(tmp_path):
    run = make_run([step("A"), step("Add to cart", Risk.MUTATING)], otel_backend=BLOCK)
    path, bl = blast_for(run, tmp_path, touched=[1])
    doc = rerun.rerun(run, "ref", bl, path, "control", False, 100, Traced())
    log = []
    read(doc, log=log)
    assert set(log) == {TRACE} and doc["flows"][0]["steps"][1]["observation"] is None


def test_reading_again_does_not_fetch_a_complete_step_and_never_replaces_better_with_worse(tmp_path):
    doc = traced_doc(tmp_path)
    read(doc)
    first = json.dumps(fp(doc, "A"), sort_keys=True)
    log = []
    read(doc, log=log)
    assert TRACE not in log and json.dumps(fp(doc, "A"), sort_keys=True) == first
    clock = Clock()
    status = rerun.read_footprints_into(doc, BLOCK, fetch=lambda t: None, clock=clock, sleep=clock.sleep)
    assert json.dumps(fp(doc, "A"), sort_keys=True) == first, status


def test_an_unreachable_backend_is_a_status_not_a_crash_and_leaves_the_steps_alone(tmp_path):
    doc = traced_doc(tmp_path)

    def down(tid):
        raise otel.OtelBackendError("backend refused the connection")
    clock = Clock()
    status = rerun.read_footprints_into(doc, BLOCK, fetch=down, clock=clock, sleep=clock.sleep)
    assert status.startswith("unavailable: backend refused") and doc["otel_status"] == status
    assert fp(doc, "A") is None


def test_no_backend_in_the_config_is_skipped_and_a_bad_one_is_unavailable_not_a_traceback(tmp_path):
    doc = traced_doc(tmp_path, block=None)
    assert rerun.read_footprints_into(doc, None).startswith("skipped: the reference run's config has no otel_backend")
    assert rerun.read_footprints_into(doc, {"kind": "zipkin", "url": "http://x"}).startswith("unavailable: otel_backend")
    assert doc["otel_status"].startswith("unavailable")


def test_a_bug_in_the_reader_is_an_error_status(tmp_path, monkeypatch):
    doc = traced_doc(tmp_path)
    monkeypatch.setattr(otel, "read_footprints", lambda *a, **k: 1 / 0)
    assert rerun.read_footprints_into(doc, BLOCK) == "error: ZeroDivisionError"


def test_a_footprint_in_the_rerun_changes_nothing_a_verdict_could_be_blamed_on(tmp_path):
    """Reading footprints writes only `backend_footprint` and `otel_status`."""
    doc = traced_doc(tmp_path)
    before = json.loads(json.dumps(doc))
    read(doc)
    for f in doc["flows"]:
        for s in f["steps"]:
            s["observation"]["backend_footprint"] = None
    doc["otel_status"] = before["otel_status"]
    assert doc == before


def _write(tmp_path, doc, name="r"):
    d = tmp_path / name
    d.mkdir()
    (d / "rerun.json").write_text(json.dumps(doc), encoding="utf-8")
    return d / "rerun.json"


def _patch_backend(monkeypatch, log=None, known=(TRACE,)):
    def fetch_trace(cfg, tid, **kw):
        (log if log is not None else []).append(tid)
        return _SPANS if tid in known else None
    monkeypatch.setattr(otel, "fetch_trace", fetch_trace)


def test_the_footprint_command_reads_a_saved_rerun_in_place(tmp_path, monkeypatch, capsys):
    path = _write(tmp_path, traced_doc(tmp_path))
    _patch_backend(monkeypatch)
    main(["footprint", "--rerun", str(path)])
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["flows"][0]["steps"][0]["observation"]["backend_footprint"]["status"] == "complete"
    assert saved["otel_status"].startswith("incomplete") and "footprint: incomplete" in capsys.readouterr().err


def test_the_footprint_command_can_write_somewhere_else_and_leaves_the_original(tmp_path, monkeypatch):
    path = _write(tmp_path, traced_doc(tmp_path))
    original = path.read_text(encoding="utf-8")
    _patch_backend(monkeypatch)
    main(["footprint", "--rerun", str(path), "--out", str(tmp_path / "elsewhere")])
    assert path.read_text(encoding="utf-8") == original and (tmp_path / "elsewhere" / "rerun.json").exists()


def test_the_footprint_command_url_override_is_for_that_read_only(tmp_path, monkeypatch):
    path = _write(tmp_path, traced_doc(tmp_path))
    urls = []
    monkeypatch.setattr(otel, "fetch_trace", lambda cfg, tid, **kw: (urls.append(cfg.url), _SPANS)[1])
    main(["footprint", "--rerun", str(path), "--url", "http://other.test", "--wait", "5"])
    assert set(urls) == {"http://other.test"}
    assert json.loads(path.read_text(encoding="utf-8"))["otel_backend"] == BLOCK


def test_a_failed_late_read_keeps_the_good_status_and_the_good_footprints(tmp_path, monkeypatch):
    path = _write(tmp_path, traced_doc(tmp_path))
    _patch_backend(monkeypatch)
    main(["footprint", "--rerun", str(path)])
    good = json.loads(path.read_text(encoding="utf-8"))

    def down(cfg, tid, **kw):
        raise otel.OtelBackendError("down")
    monkeypatch.setattr(otel, "fetch_trace", down)
    with pytest.raises(SystemExit) as exc:
        main(["footprint", "--rerun", str(path)])
    assert exc.value.code == 1
    now = json.loads(path.read_text(encoding="utf-8"))
    assert now["otel_status"] == good["otel_status"] and now["flows"] == good["flows"]


@pytest.mark.parametrize("args, message", [
    (["--run", "x", "--rerun", "y"], "two different inputs"),
    ([], "give --run"),
])
def test_the_footprint_command_wants_exactly_one_input(args, message, capsys):
    with pytest.raises(SystemExit) as exc:
        main(["footprint", *args])
    assert exc.value.code == 2 and message in capsys.readouterr().err


def test_the_footprint_command_refuses_a_file_that_is_not_a_rerun_or_has_no_backend(tmp_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"format": "flowscout-blast/1"}), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        main(["footprint", "--rerun", str(bad)])
    assert exc.value.code == 2 and "not a flowscout-rerun/1 file" in capsys.readouterr().err
    path = _write(tmp_path, traced_doc(tmp_path, block=None), "nb")
    with pytest.raises(SystemExit) as exc:
        main(["footprint", "--rerun", str(path), "--url", "http://x"])
    assert exc.value.code == 2 and "no otel_backend" in capsys.readouterr().err
    with pytest.raises(SystemExit) as exc:
        main(["footprint", "--rerun", str(tmp_path / "missing.json")])
    assert exc.value.code == 2


def _ref_with_backend(live, tmp_path):
    url, run = live
    cart, ping, about = _ids(run)
    data = json.loads(json.dumps(run.to_json()))
    data["config"]["otel_backend"] = dict(BLOCK)
    ref = tmp_path / "ref"
    ref.mkdir()
    (ref / "flows.json").write_text(json.dumps(data), encoding="utf-8")
    path, _ = blast_for(RunResult.from_json(data), tmp_path, touched=[ping])
    return ref, path


def test_the_command_ends_with_the_footprint_read_and_prints_its_status(live, tmp_path, monkeypatch, capsys):
    ref, path = _ref_with_backend(live, tmp_path)
    asked = []
    monkeypatch.setattr(otel, "fetch_trace", lambda cfg, tid, **kw: (asked.append(tid), _SPANS)[1])
    main(["rerun", "--run", str(ref), "--blast", str(path), "--out", str(tmp_path / "o"), "--label", "control", "--wait-ms", "3000"])
    out = json.loads((tmp_path / "o" / "rerun.json").read_text(encoding="utf-8"))
    steps = [s for f in out["flows"] for s in f["steps"] if s["status"] == "ran"]
    assert steps and all(s["observation"]["backend_footprint"]["status"] == "complete" for s in steps)
    # one trace per REQUEST now (a step with a page load and a call has two): every trace of the steps is asked, once
    assert sorted(set(asked)) == sorted({i for s in steps for i in s["observation"]["trace_ids"]})
    assert len(set(asked)) >= len(steps) and out["otel_status"].startswith("ok:")
    assert "rerun: footprint: ok:" in capsys.readouterr().err


def test_no_footprint_skips_the_read_and_says_how_to_do_it_later(live, tmp_path, monkeypatch, capsys):
    ref, path = _ref_with_backend(live, tmp_path)
    monkeypatch.setattr(otel, "fetch_trace", lambda *a, **k: pytest.fail("the backend must not be asked"))
    main(["rerun", "--run", str(ref), "--blast", str(path), "--out", str(tmp_path / "o"), "--label", "control",
          "--wait-ms", "3000", "--no-footprint"])
    out = json.loads((tmp_path / "o" / "rerun.json").read_text(encoding="utf-8"))
    assert out["otel_status"].startswith("skipped: --no-footprint") and "footprint --rerun" in out["otel_status"]
    assert out["otel_backend"] == BLOCK


def test_an_unreachable_backend_still_leaves_the_recorded_replay_and_a_non_zero_exit(live, tmp_path, monkeypatch, capsys):
    ref, path = _ref_with_backend(live, tmp_path)

    def down(cfg, tid, **kw):
        raise otel.OtelBackendError("connection refused")
    monkeypatch.setattr(otel, "fetch_trace", down)
    with pytest.raises(SystemExit) as exc:
        main(["rerun", "--run", str(ref), "--blast", str(path), "--out", str(tmp_path / "o"), "--label", "control", "--wait-ms", "3000"])
    assert exc.value.code == 1
    out = json.loads((tmp_path / "o" / "rerun.json").read_text(encoding="utf-8"))
    assert out["otel_status"].startswith("unavailable") and any(s["status"] == "ran" for f in out["flows"] for s in f["steps"])


def test_the_footprint_url_and_wait_of_the_rerun_command_are_for_that_read_only(live, tmp_path, monkeypatch):
    ref, path = _ref_with_backend(live, tmp_path)
    seen = []
    monkeypatch.setattr(otel, "fetch_trace", lambda cfg, tid, **kw: (seen.append((cfg.url, cfg.max_wait_s)), _SPANS)[1])
    main(["rerun", "--run", str(ref), "--blast", str(path), "--out", str(tmp_path / "o"), "--label", "control", "--wait-ms", "3000",
          "--footprint-url", "http://other.test", "--footprint-wait", "7"])
    assert seen and set(seen) == {("http://other.test", 7.0)}
    assert json.loads((tmp_path / "o" / "rerun.json").read_text(encoding="utf-8"))["otel_backend"] == BLOCK


# ------------------------------------------------------------- Stage 5b part 2b: handoff flows

def handoff_run(steps_cfg=None, **kw):
    """A reference run with a 2-step scenario (add to cart, then place the order in the session of step 1)
    and the explore flow that followed step 2."""
    steps_cfg = steps_cfg or [{"seed_url": "https://app.test/product", "action": "Add To Cart", "capture_session": "cart"},
                              {"seed_url": "https://app.test/cart", "storage_state": "{cart}", "action": "Place Order"}]
    run = make_run([step("Open URL directly: /product"), step("Add To Cart", Risk.MUTATING)],
                   [step("Open URL directly: /cart"), step("Place Order", Risk.MUTATING)],
                   [step("Open URL directly: /cart"), step("Place Order", Risk.MUTATING), step("Then more")],
                   handoff={1, 2}, **kw)
    run.config["handoff"] = {"steps": steps_cfg}
    run.flows[0].dedup_reason = "handoff step 1/2: Open URL directly -> Add To Cart"
    run.flows[1].dedup_reason = "handoff step 2/2: Open URL directly -> Place Order"
    run.flows[2].origin_note = "handoff step 2/2: continued exploring after the handoff"
    return run


class FakeHandoff:
    def __init__(self, results=None, error=None):
        self.calls, self.results, self.error = [], results, error

    def __call__(self, cfg, steps, recorded, upto, creds):
        self.calls.append({"upto": upto, "steps": len(steps), "recorded": sorted(recorded), "creds": creds})
        if self.error:
            raise self.error
        if self.results is not None:
            return self.results
        return {n: {"log": [obs(t.action_label) for t in recorded[n].transitions], "checkpoints": [], "error": ""}
                for n in range(1, upto + 1)}


def go_handoff(run, tmp_path, groups, handoff, include=True, runner=None, **kw):
    path, doc = blast_for(run, tmp_path, **groups)
    return rerun.rerun(run, "ref", doc, path, "control", include, 100, runner or Fake("ok"), handoff_runner=handoff, **kw)


def test_a_handoff_flow_is_withheld_without_include_mutating_and_says_why():
    run = handoff_run()
    p = rerun.plan_flow(run.flows[1], include_mutating=False)
    assert [s["status"] for s in p["steps"]] == [rerun.WITHHELD_HANDOFF, rerun.NOT_REACHED] and p["runnable"] == 0
    assert "--include-mutating" in p["steps"][0]["why"]


def test_a_handoff_flow_with_nothing_in_its_way_is_runnable_with_the_flag():
    p = rerun.plan_flow(handoff_run().flows[1], include_mutating=True)
    assert p["runnable"] == 2 and [s["status"] for s in p["steps"]] == ["pending", "pending"]


def test_a_handoff_flow_with_a_blocker_is_not_replayed_and_the_reason_is_the_blockers():
    p = rerun.plan_flow(handoff_run().flows[1], include_mutating=True, handoff_blocker="scenario step 1: it contains a destructive step")
    assert [s["status"] for s in p["steps"]] == [rerun.HANDOFF_NOT_REPLAYED, rerun.NOT_REACHED]
    assert p["steps"][0]["why"].startswith("scenario step 1")


def test_a_flow_explored_after_a_handoff_step_is_never_replayed_from_the_start_page():
    p = rerun.plan_flow(handoff_run().flows[2], include_mutating=True)
    assert p["steps"][0]["status"] == rerun.HANDOFF_NOT_REPLAYED and "live session" in p["steps"][0]["why"] and p["runnable"] == 0


def test_the_scenario_step_of_a_flow_comes_from_its_recorded_reason():
    run = handoff_run()
    assert [rerun.handoff_step_number(f) for f in run.flows] == [1, 2, None] or rerun.handoff_step_number(run.flows[2]) == 2
    assert rerun.handoff_step_number(make_run([step("A")]).flows[0]) is None


def test_plan_handoff_needs_the_earlier_steps_of_the_scenario():
    run = handoff_run()
    plan = rerun.plan_handoff(run, [run.flows[1]])
    assert plan["upto"] == 2 and plan["blockers"] == {} and sorted(plan["recorded"]) == [1, 2]
    assert rerun.plan_handoff(run, [run.flows[0]])["upto"] == 1


@pytest.mark.parametrize("breakage, expect", [
    (lambda r: setattr(r.flows[0].transitions[1], "risk", Risk.DESTRUCTIVE), "needs scenario step 1 first"),
    (lambda r: setattr(r.flows[0].transitions[1], "outcome", "error"), "not executed in the reference"),
    (lambda r: r.config["handoff"]["steps"][0].update(persona="ghost"), "unknown persona"),
    (lambda r: r.flows.pop(0), "recorded no flow"),
    (lambda r: r.config.pop("handoff"), "no handoff scenario"),
    (lambda r: setattr(r.flows[1], "dedup_reason", "something else"), "does not match a step"),
])
def test_a_scenario_that_cannot_be_replayed_blocks_the_flow_with_a_reason(breakage, expect):
    run = handoff_run()
    target = run.flows[1]
    breakage(run)
    plan = rerun.plan_handoff(run, [target])
    assert plan["upto"] == 0 and expect in plan["blockers"][target.id]


def test_a_find_step_depending_on_a_captured_value_is_not_replayed_but_a_fixed_one_is():
    cfg = [{"seed_url": "https://app.test/product", "action": "Add To Cart", "capture": {"pattern": "(\\d+)", "as": "rid"}},
           {"find": {"contains": "Request {rid}"}, "action": "Approve"}]
    run = handoff_run(cfg)
    plan = rerun.plan_handoff(run, [run.flows[1]])
    assert plan["upto"] == 0 and "captured by an earlier step" in plan["blockers"][run.flows[1].id]
    fixed = handoff_run([cfg[0], {"find": {"contains": "Request 7"}, "action": "Approve"}])
    assert rerun.plan_handoff(fixed, [fixed.flows[1]])["upto"] == 2


def test_without_include_mutating_the_scenario_is_not_run_at_all(tmp_path):
    run = handoff_run()
    fake = FakeHandoff()
    doc = go_handoff(run, tmp_path, dict(touched=[2]), fake, include=False)
    assert fake.calls == [] and statuses(doc, 2) == [rerun.WITHHELD_HANDOFF, rerun.NOT_REACHED] and "handoff" not in doc


def test_the_scenario_is_run_once_up_to_the_latest_step_asked_for_and_each_flow_gets_its_own_steps(tmp_path):
    run = handoff_run()
    fake = FakeHandoff()
    doc = go_handoff(run, tmp_path, dict(touched=[2, 1]), fake)
    assert len(fake.calls) == 1 and fake.calls[0]["upto"] == 2 and fake.calls[0]["recorded"] == [1, 2]
    assert statuses(doc, 1) == [rerun.RAN, rerun.RAN] and statuses(doc, 2) == [rerun.RAN, rerun.RAN]
    first = next(f for f in doc["flows"] if f["flow_id"] == 1)["steps"][1]["observation"]
    second = next(f for f in doc["flows"] if f["flow_id"] == 2)["steps"][1]["observation"]
    assert first["trace_ids"] == ["t-Add To Cart"] and second["trace_ids"] == ["t-Place Order"]
    assert [f["flow_id"] for f in doc["flows"]] == [2, 1], "the set's order, not the scenario's"


def test_an_earlier_scenario_step_outside_the_set_still_runs_and_is_listed(tmp_path):
    run = handoff_run()
    doc = go_handoff(run, tmp_path, dict(touched=[2]), FakeHandoff())
    assert [(s["step"], s["flow_id"], s["in_replay_set"], s["ran"]) for s in doc["handoff"]["steps"]] == [(1, 1, False, True), (2, 2, True, True)]
    assert statuses(doc, 2) == [rerun.RAN, rerun.RAN]


def test_a_scenario_step_that_fails_keeps_what_it_saw_and_stops_the_later_steps(tmp_path):
    run = handoff_run()
    bad = {1: {"log": [obs("Open URL directly: /product"), StepObservation(label="Add To Cart", signature="x", from_fp="s1", error="not found")],
               "checkpoints": [], "error": "not found"}}
    doc = go_handoff(run, tmp_path, dict(touched=[1, 2]), FakeHandoff(results=bad))
    assert statuses(doc, 1) == [rerun.RAN, rerun.FAILED] and statuses(doc, 2) == [rerun.NOT_REACHED, rerun.NOT_REACHED]
    assert doc["flows"][1]["steps"][0]["why"] == "scenario step 1 failed: not found"
    assert [s["ran"] for s in doc["handoff"]["steps"]] == [False]


def test_a_blocked_flow_does_not_start_the_scenario_for_nothing(tmp_path):
    run = handoff_run()
    run.config.pop("handoff")
    fake = FakeHandoff()
    doc = go_handoff(run, tmp_path, dict(touched=[2]), fake)
    assert fake.calls == [] and statuses(doc, 2) == [rerun.HANDOFF_NOT_REPLAYED, rerun.NOT_REACHED]


def test_without_a_handoff_runner_the_flows_are_listed_as_not_reached(tmp_path):
    doc = go_handoff(handoff_run(), tmp_path, dict(touched=[2]), None)
    assert statuses(doc, 2) == [rerun.NOT_REACHED, rerun.NOT_REACHED]
    assert "no handoff replay is available" in doc["flows"][0]["steps"][0]["why"]


def test_a_browser_that_vanishes_in_the_scenario_stops_the_run(tmp_path):
    doc = go_handoff(handoff_run(), tmp_path, dict(touched=[2]), FakeHandoff(error=BrowserClosed("gone")))
    assert doc["run_status"].startswith("stopped: the browser closed") and statuses(doc, 2) == [rerun.NOT_REACHED] * 2


def test_a_scenario_that_crashes_is_recorded_on_its_flows_and_does_not_stop_the_run(tmp_path):
    doc = go_handoff(handoff_run(), tmp_path, dict(touched=[2]), FakeHandoff(error=RuntimeError("boom")))
    assert "boom" in doc["flows"][0]["crashed"] and doc["run_status"] == "complete"


def test_a_browser_that_vanished_earlier_keeps_the_scenario_from_starting(tmp_path):
    run = handoff_run()
    run.flows.append(Flow(id=4, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=[step("Z")]))
    fake = FakeHandoff()
    doc = go_handoff(run, tmp_path, dict(touched=[4, 2]), fake, runner=Fake(BrowserClosed("gone")))
    assert fake.calls == [] and statuses(doc, 2) == [rerun.NOT_REACHED] * 2 and doc["run_status"].startswith("stopped")


def test_the_scenario_gets_the_persona_credentials_and_the_rerun_config(tmp_path):
    run = handoff_run(personas=[{"name": "default", "credentials": {"u": "secret"}}])
    seen = {}

    class Spy(FakeHandoff):
        def __call__(self, cfg, steps, recorded, upto, creds):
            seen.update(cfg=cfg, creds=creds)
            return super().__call__(cfg, steps, recorded, upto, creds)
    go_handoff(run, tmp_path, dict(touched=[2]), Spy())
    assert seen["creds"] == {"default": {"u": "secret"}} and seen["cfg"]["limits"]["api_wait_ms"] == 100
    assert seen["cfg"]["otel_propagation"] is True


# --------------------------------------------------- the scenario in a real browser: the session continues

PRODUCT = """<!doctype html><title>Product</title><h1>Product</h1><button data-test="add">Add To Cart</button><script>
document.querySelector('[data-test=add]').onclick = async () => { await fetch('/api/cart', {method: 'POST', body: '{}'}); };
</script>"""
CART = """<!doctype html><title>Cart</title><h1>Cart</h1><button data-test="order">Place Order</button><script>
document.querySelector('[data-test=order]').onclick = async () => { await fetch('/api/order', {method: 'POST', body: '{}'}); };
</script>"""


class _Shop(BaseHTTPRequestHandler):
    carts = set()
    log = []

    def log_message(self, *a):
        pass

    def _sid(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            if part.strip().startswith("sid="):
                return part.strip()[4:]
        return ""

    def _send(self, body, ctype="text/html", status=200, cookie=""):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        if cookie:
            self.send_header("Set-Cookie", f"sid={cookie}; Path=/")
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        self._send(CART if self.path.startswith("/cart") else PRODUCT)

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        sid = self._sid()
        _Shop.log.append((self.path, sid, bool(self.headers.get("traceparent"))))
        if self.path == "/api/cart":
            sid = sid or f"s{len(_Shop.log)}"
            _Shop.carts.add(sid)
            return self._send("{}", "application/json", cookie=sid)
        self._send("{}", "application/json", status=200 if sid in _Shop.carts else 409)


@pytest.fixture(scope="module")
def shop():
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright
    try:
        with sync_playwright() as pw:
            pw.chromium.launch().close()
    except Exception:
        pytest.skip("Playwright Chromium is not available")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Shop)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    from flowscout.crawler import run_handoff_scenario
    cfg = {"project": "it", "start_url": url + "/", "allow_mutating": True, "allowed_domains": ["127.0.0.1"],
           "limits": {"max_depth": 3, "max_breadth_per_state": 6, "max_states": 10, "max_flows": 10},
           "semantic_dedup": {"enabled": False}, "record_api_calls": True, "otel_propagation": True,
           "handoff": {"steps": [{"seed_url": url + "/product", "action": "Add To Cart", "capture_session": "cart"},
                                 {"seed_url": url + "/cart", "storage_state": "{cart}", "action": "Place Order"}]}}
    run = run_handoff_scenario(cfg)
    assert not run.checkpoints, [c.message for c in run.checkpoints]
    yield url, run
    server.shutdown()


def _handoff_rerun(shop, tmp_path, include, groups):
    from playwright.sync_api import sync_playwright
    url, run = shop
    path, doc = blast_for(run, tmp_path, **groups)
    _Shop.log.clear()
    _Shop.carts.clear()
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            out = rerun.rerun(run, "ref", doc, path, "control", include, 3000, rerun.real_runner(browser),
                              handoff_runner=rerun.real_handoff_runner(browser))
        finally:
            browser.close()
    return run, out


def test_a_real_handoff_replay_continues_the_session_of_the_earlier_step(shop, tmp_path):
    run, out = _handoff_rerun(shop, tmp_path, True, dict(touched=[2]))
    flow = out["flows"][0]
    assert [s["status"] for s in flow["steps"]] == [rerun.RAN, rerun.RAN]
    order = flow["steps"][1]["observation"]
    assert [{k: v for k, v in c.items() if k != "trace_ids"} for c in order["api_calls"]] == \
        [{"method": "POST", "path": "/api/order", "status": 200, "count": 1}], \
        "the order was accepted: the session with the cart in it was the one used"
    assert order["trace_ids"] and [h["step"] for h in out["handoff"]["steps"]] == [1, 2]
    posts = [p for p, _, _ in _Shop.log]
    assert posts.count("/api/cart") == 2 and posts.count("/api/order") == 1, "step 1 ran, then ran again to capture its session"
    order_sid = next(s for p, s, _ in _Shop.log if p == "/api/order")
    sessions = sorted(_Shop.carts)                  # one per run of step 1: the step's own, then the captured one
    assert len(sessions) == 2 and order_sid == sessions[1], "the order used the session captured from step 1"


def test_a_real_handoff_flow_never_reaches_the_server_without_include_mutating(shop, tmp_path):
    run, out = _handoff_rerun(shop, tmp_path, False, dict(touched=[1, 2]))
    assert _Shop.log == [] and statuses(out, 1)[0] == rerun.WITHHELD_HANDOFF and statuses(out, 2)[0] == rerun.WITHHELD_HANDOFF


def test_a_real_scenario_whose_first_step_cannot_run_stops_there(shop, tmp_path):
    from playwright.sync_api import sync_playwright
    url, run = shop
    broken = RunResult.from_json(json.loads(json.dumps(run.to_json())))
    meta = json.loads(broken.flows[0].transitions[1].replay_meta)
    for k in ("dataTest", "testId", "id", "text", "ariaLabel"):
        if k in meta:
            meta[k] = "gone"
    broken.flows[0].transitions[1].replay_meta = json.dumps(meta)
    broken.config["limits"] = {**broken.config["limits"], "action_timeout_ms": 1500}
    path, doc = blast_for(broken, tmp_path, touched=[1, 2])
    _Shop.log.clear()
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            out = rerun.rerun(broken, "ref", doc, path, "fault", True, 1000, rerun.real_runner(browser),
                              handoff_runner=rerun.real_handoff_runner(browser))
        finally:
            browser.close()
    assert statuses(out, 1) == [rerun.RAN, rerun.FAILED] and statuses(out, 2) == [rerun.NOT_REACHED] * 2
    assert "/api/order" not in [p for p, _, _ in _Shop.log]


# ------------------------------------------- the scenario runner's own rules (no browser: fakes under it)

class _Ctx:
    def __init__(self, fail=False):
        self.fail, self.closed = fail, False

    def new_page(self):
        outer = self
        return type("P", (), {"goto": lambda s, *a, **k: (_ for _ in ()).throw(RuntimeError("no route")) if outer.fail else None})()

    def storage_state(self):
        return {"cookies": ["captured"]}

    def close(self):
        self.closed = True


class _Browser:
    def __init__(self, fail=False):
        self.fail, self.contexts = fail, []

    def new_context(self, storage_state=None):
        ctx = _Ctx(self.fail)
        ctx.storage = storage_state
        self.contexts.append(ctx)
        return ctx


def scenario_runner(monkeypatch, urls=None, fail_at=None, browser=None, performs=None):
    """real_handoff_runner with `_run_path` and `perform_action` replaced: records what each step was asked."""
    import flowscout.actions as actions
    import flowscout.crawler as crawler
    seen = []
    urls = urls or {}

    def fake_run_path(browser, cfg, path, scratch, creds, step_log=None):
        meta = json.loads(path[0].replay_meta)
        seen.append({"href": meta.get("href"), "storage": cfg.get("storage_state"), "creds": creds})
        if fail_at == len(seen):
            return None
        step_log.extend(obs(t.action_label) for t in path)
        return type("R", (), {"raw_url": urls.get(len(seen), "https://app.test/x")})()
    monkeypatch.setattr(crawler, "_run_path", fake_run_path)
    monkeypatch.setattr(actions, "load_and_wait", lambda page, url, config, **kw: page.goto(url, wait_until="load"))
    monkeypatch.setattr(actions, "perform_action", lambda page, meta, creds, **kw: (performs.append(meta) if performs is not None else None))
    return rerun.real_handoff_runner(browser or _Browser()), seen


def run_scenario(runner, run, upto=None):
    steps = run.config["handoff"]["steps"]
    plan = rerun.plan_handoff(run, [run.flows[1]])
    cfg = {"start_url": "https://app.test/", "project": "p", "limits": {}, "allow_mutating": True}
    return runner(cfg, steps, plan["recorded"], upto or len(steps), {"default": {"u": "x"}})


def test_a_value_captured_from_a_step_url_fills_the_next_steps_seed_url(monkeypatch):
    cfg = [{"seed_url": "https://app.test/product", "action": "Add", "capture": {"pattern": r"/order/(\d+)", "as": "rid"}},
           {"seed_url": "https://app.test/review/{rid}", "action": "Approve"}]
    runner, seen = scenario_runner(monkeypatch, urls={1: "https://app.test/order/42"})
    res = run_scenario(runner, handoff_run(cfg))
    assert [s["href"] for s in seen] == [json.loads(handoff_run(cfg).flows[0].transitions[0].replay_meta).get("href"), "https://app.test/review/42"]
    assert res[1]["error"] == res[2]["error"] == "" and seen[1]["creds"] == {"u": "x"}


def test_a_capture_with_no_group_takes_the_whole_match(monkeypatch):
    cfg = [{"seed_url": "https://app.test/product", "action": "Add", "capture": {"pattern": r"order-\d+", "as": "rid"}},
           {"seed_url": "https://app.test/review/{rid}", "action": "Approve"}]
    runner, seen = scenario_runner(monkeypatch, urls={1: "https://app.test/order-42"})
    run_scenario(runner, handoff_run(cfg))
    assert seen[1]["href"] == "https://app.test/review/order-42"


def test_a_capture_pattern_that_does_not_match_stops_the_scenario(monkeypatch):
    cfg = [{"seed_url": "https://app.test/product", "action": "Add", "capture": {"pattern": r"/order/(\d+)", "as": "rid"}},
           {"seed_url": "https://app.test/review/{rid}", "action": "Approve"}]
    runner, seen = scenario_runner(monkeypatch, urls={1: "https://app.test/elsewhere"})
    res = run_scenario(runner, handoff_run(cfg))
    assert "did not match" in res[1]["error"] and 2 not in res and len(seen) == 1


def test_a_seed_url_naming_a_value_nobody_captured_stops_the_scenario(monkeypatch):
    cfg = [{"seed_url": "https://app.test/product", "action": "Add"}, {"seed_url": "https://app.test/review/{rid}", "action": "Approve"}]
    runner, seen = scenario_runner(monkeypatch)
    res = run_scenario(runner, handoff_run(cfg))
    assert "never captured" in res[2]["error"] and len(seen) == 1


def test_a_step_asking_for_a_session_nobody_captured_stops_the_scenario(monkeypatch):
    cfg = [{"seed_url": "https://app.test/product", "action": "Add"},
           {"seed_url": "https://app.test/cart", "storage_state": "{cart}", "action": "Place Order"}]
    runner, seen = scenario_runner(monkeypatch)
    res = run_scenario(runner, handoff_run(cfg))
    assert res[2]["error"] == "no captured session named 'cart'" and len(seen) == 1


def test_the_captured_session_is_handed_to_the_step_that_asks_for_it(monkeypatch):
    browser, performs = _Browser(), []
    runner, seen = scenario_runner(monkeypatch, browser=browser, performs=performs)
    res = run_scenario(runner, handoff_run())
    assert seen[1]["storage"] == {"cookies": ["captured"]} and res[2]["error"] == ""
    assert len(browser.contexts) == 1 and browser.contexts[0].closed and len(performs) == 2, "the step's path was re-run to capture it"


def test_a_session_that_cannot_be_captured_stops_the_scenario_and_closes_its_context(monkeypatch):
    browser = _Browser(fail=True)
    runner, seen = scenario_runner(monkeypatch, browser=browser)
    res = run_scenario(runner, handoff_run())
    assert "could not capture session 'cart'" in res[1]["error"] and 2 not in res and browser.contexts[0].closed


def test_a_first_step_whose_start_page_does_not_load_stops_the_scenario_with_that_reason(monkeypatch):
    runner, seen = scenario_runner(monkeypatch, fail_at=1)
    res = run_scenario(runner, handoff_run())
    assert res[1]["error"] == "the start page could not be loaded" and 2 not in res


def test_a_failed_step_error_is_the_steps_own_error(monkeypatch):
    import flowscout.crawler as crawler
    runner, _ = scenario_runner(monkeypatch)

    def failing(browser, cfg, path, scratch, creds, step_log=None):
        step_log.append(StepObservation(label="x", signature="x", from_fp="s1", error="locator not found"))
        return None
    monkeypatch.setattr(crawler, "_run_path", failing)
    runner = rerun.real_handoff_runner(_Browser())             # bound to `_run_path` when it is made
    assert run_scenario(runner, handoff_run())[1]["error"] == "locator not found"


def test_a_flow_that_shares_a_scenario_step_with_another_is_not_the_recorded_one():
    run = handoff_run()
    twin = Flow(id=9, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason=run.flows[1].dedup_reason,
                transitions=list(run.flows[1].transitions), origin_note=rerun.HANDOFF_NOTE)
    run.flows.append(twin)
    plan = rerun.plan_handoff(run, [twin])
    assert "does not match a step" in plan["blockers"][9] and plan["upto"] == 0


def test_a_flow_recorded_for_a_scenario_of_another_length_is_not_a_step_of_this_one():
    run = handoff_run()
    run.flows[1].dedup_reason = "handoff step 2/3: Open URL directly -> Place Order"
    plan = rerun.plan_handoff(run, [run.flows[1]])
    assert "does not match a step" in plan["blockers"][run.flows[1].id] and plan["upto"] == 0


def test_a_deferred_flow_with_no_scenario_step_to_run_fails_loudly_instead_of_being_papered_over(tmp_path):
    run = handoff_run()
    plan = rerun.plan_flow(run.flows[1], include_mutating=True)
    for handoff in (None, {"steps": [], "recorded": {}, "blockers": {}, "upto": 0}):
        with pytest.raises(AssertionError, match="no scenario step to run"):
            rerun._replay_handoffs({}, run, handoff, [(plan, run.flows[1])], {}, {}, FakeHandoff(), "", lambda t: None)


def test_the_rerun_header_carries_the_conditions_the_reference_was_taken_under(tmp_path):
    from flowscout import run_notes
    ref = tmp_path / "ref"
    ref.mkdir()
    flagd = tmp_path / "f.json"
    flagd.write_text(json.dumps({"flags": {"paymentFailure": {"state": "ENABLED", "defaultVariant": "100%", "variants": {"100%": 1}}}}), encoding="utf-8")
    run_notes.record_flags(ref, flagd)
    run = make_run([step("A")])
    path, bl = blast_for(run, tmp_path, touched=[1])
    doc = rerun.rerun(run, str(ref), bl, path, "control", False, 100, Fake("ok"))
    assert doc["reference_notes"]["flags"]["active"][0]["flag"] == "paymentFailure"
    assert any("fault flags ON: paymentFailure=100%" in n for n in doc["notes"])


def test_a_reference_without_recorded_conditions_says_so(tmp_path):
    doc = go(make_run([step("A")]), tmp_path, Fake("ok"), dict(touched=[1]))
    assert doc["reference_notes"] is None and any("no recorded flag state" in n for n in doc["notes"])


def _flagd(tmp_path, on):
    p = tmp_path / "flagd.json"
    p.write_text(json.dumps({"flags": {"emailMemoryLeak": {"state": "ENABLED", "defaultVariant": "v",
                                                           "variants": {"v": 100 if on else 0}}}}), encoding="utf-8")
    return str(p)


def test_a_rerun_records_the_flag_state_and_condition_it_was_taken_under(tmp_path):
    from flowscout import run_notes
    run = make_run([step("A")])
    path, bl = blast_for(run, tmp_path, touched=[1])
    state = run_notes.read_flags(_flagd(tmp_path, on=True))
    doc = rerun.rerun(run, str(tmp_path), bl, path, "fault", False, 100, Fake("ok"), flags_at_run=state, condition="docker stop email")
    assert doc["flags_at_run"]["active"][0]["flag"] == "emailMemoryLeak" and doc["condition"] == "docker stop email"
    assert not any("CONTROL" in n for n in doc["notes"])


def test_a_control_taken_with_a_flag_on_is_flagged_in_its_notes(tmp_path):
    from flowscout import run_notes
    run = make_run([step("A")])
    path, bl = blast_for(run, tmp_path, touched=[1])
    on = rerun.rerun(run, str(tmp_path), bl, path, "control", False, 100, Fake("ok"),
                     flags_at_run=run_notes.read_flags(_flagd(tmp_path, on=True)))
    off = rerun.rerun(run, str(tmp_path), bl, path, "control", False, 100, Fake("ok"),
                      flags_at_run=run_notes.read_flags(_flagd(tmp_path, on=False)))
    none = rerun.rerun(run, str(tmp_path), bl, path, "control", False, 100, Fake("ok"))
    assert any("CONTROL rerun was taken with flags on or not evaluated: emailMemoryLeak=v" in n for n in on["notes"])
    assert not any("CONTROL" in n for n in off["notes"] + none["notes"])
    assert none["flags_at_run"] is None and none["condition"] == ""


def test_an_unreadable_flagd_file_is_an_error_not_an_empty_state(tmp_path):
    from flowscout import run_notes
    bad = tmp_path / "bad.json"
    bad.write_text("not json", encoding="utf-8")
    with pytest.raises(run_notes.NotesError):
        run_notes.read_flags(bad)


def test_a_control_with_an_unevaluated_flag_is_flagged_too(tmp_path):
    from flowscout import run_notes
    p = tmp_path / "flagd2.json"
    p.write_text(json.dumps({"flags": {"productCatalogFailure": {"state": "ENABLED", "defaultVariant": "off",
                 "variants": {"off": False, "on": True}, "targeting": {"fractional": [["off", 50], ["on", 50]]}}}}), encoding="utf-8")
    run = make_run([step("A")])
    path, bl = blast_for(run, tmp_path, touched=[1])
    doc = rerun.rerun(run, str(tmp_path), bl, path, "control", False, 100, Fake("ok"), flags_at_run=run_notes.read_flags(p))
    assert any("productCatalogFailure (not evaluated)" in n for n in doc["notes"])


# ------------------------------------------------------ the kind of a fault is said by the operator

def test_a_fault_run_records_the_kind_it_is_told_and_nothing_else(tmp_path):
    run = make_run([step("A")])
    path, doc = blast_for(run, tmp_path, touched=[1])
    go = lambda label, **kw: rerun.rerun(run, "d", doc, path, label, True, 100, Fake("ok"), **kw)       # noqa: E731
    assert go("fault", fault_kind="stopped")["fault_kind"] == "stopped"
    assert go("fault", condition="docker stop email")["fault_kind"] == ""                        # never read out of the text
    with pytest.raises(rerun.RerunError, match="--fault-kind must be one of"):
        go("fault", fault_kind="exploded")
    with pytest.raises(rerun.RerunError, match="only a --label fault run"):
        go("control", fault_kind="stopped")


def test_the_command_passes_the_fault_kind_on(tmp_path, monkeypatch, capsys):
    run = make_run([step("A")], credentials={})       # a written run holds no values: with them, --config is needed
    ref = tmp_path / "ref"
    ref.mkdir()
    (ref / "flows.json").write_text(json.dumps(run.to_json()), encoding="utf-8")
    path, _ = blast_for(run, tmp_path, touched=[1])
    with pytest.raises(SystemExit):
        main(["rerun", "--run", str(ref), "--blast", str(path), "--out", str(tmp_path / "o"), "--label", "fault",
              "--fault-kind", "exploded"])
    assert "invalid choice" in capsys.readouterr().err
    seen = {}

    def fake(*a, **kw):
        seen.update(kw)
        raise rerun.RerunError("stop here")
    monkeypatch.setattr(rerun, "rerun", fake)
    with pytest.raises(SystemExit):
        main(["rerun", "--run", str(ref), "--blast", str(path), "--out", str(tmp_path / "o"), "--label", "fault",
              "--fault-kind", "latency"])
    assert seen["fault_kind"] == "latency"
