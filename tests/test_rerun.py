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
                    config={"allowed_domains": ["app.test"], "limits": {"max_depth": 3}, "credentials": {"u": "x"}, **config})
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


def test_a_handoff_flow_is_not_replayed_from_the_start_page_and_says_so():
    run = make_run([step("Open URL directly"), step("Click Approve", Risk.MUTATING)], handoff={1})
    p = rerun.plan_flow(run.flows[0], include_mutating=True)
    assert [s["status"] for s in p["steps"]] == [rerun.HANDOFF_NOT_REPLAYED, rerun.NOT_REACHED] and p["runnable"] == 0
    assert "session captured" in p["steps"][0]["why"]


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
    assert doc["notes"] == []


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
    out = rerun.rerun(run, "ref-dir", doc, path, "fault", True, 4000, Fake("ok"))
    assert out["format"] == "flowscout-rerun/1" and out["label"] == "fault"
    assert out["reference"] == {"run": "ref-dir", "run_id": "ref1", "structure_sha256": blast.structure_hash(run)}
    assert out["blast"]["sha256"] == rerun.sha256_file(path) and out["blast"]["component"] == "service:payment"
    assert out["params"]["wait_ms"] == 4000 and out["params"]["include_mutating"] is True
    assert set(out["params"]["flowscout"]) == {"commit", "dirty"}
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
    assert first["observation"]["api_calls"] == [{"method": "GET", "path": "/api/about-load", "status": 200, "count": 1}]
    assert second["observation"]["api_calls"] == [{"method": "POST", "path": "/api/ping", "status": 200, "count": 1}]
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
    assert len(set(asked)) == len(steps) and out["otel_status"].startswith("ok:")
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
