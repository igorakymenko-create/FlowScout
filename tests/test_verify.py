"""verify: a pure comparison of rerun.json documents. Synthetic runs: each test builds the documents it needs."""
import copy
import json

import pytest

from flowscout import verify as V


def fp(services=("frontend", "cart"), errors=0, status="complete"):
    return {"status": status, "traces_found": 1, "traces_total": 1, "services": list(services), "db_systems": [],
            "db_instances": [], "db_unaddressed": [], "messaging": [], "span_count": 5, "error_spans": errors,
            "client_services": [], "client_span_count": 0}


def step(i, status="ran", calls=None, services=("frontend", "cart"), response=200, state="s1", errors=0, footprint="default", why=""):
    obs = {"api_calls": calls if calls is not None else [{"method": "GET", "path": "/api/cart", "status": 200, "count": 1}],
           "api_calls_truncated": False, "trace_ids": ["t1"], "trace_note": "", "own_trace_id": "t1",
           "response_status": response, "state_fp": state, "url_pattern": "/", "validation_errors": [],
           "captcha_detected": False, "state_note": "",
           "backend_footprint": fp(services, errors) if footprint == "default" else footprint}
    return {"index": i, "status": status, "why": why, "signature": f"sig{i}", "reference_from_fp": f"f{i}",
            "observation": obs}


def flow(fid, group, steps):
    return {"flow_id": fid, "persona": "p", "group": group, "steps": steps}


def run(label, flows, flags=None, condition="", **over):
    d = {"format": "flowscout-rerun/1", "label": label, "_path": f"{label}.json",
         "reference": {"run": "ref", "run_id": "r1", "structure_sha256": "abc"},
         "blast": {"path": "b.json", "sha256": "bb", "component": "service:payment", "negatives": 2},
         "params": {"wait_ms": 1000, "include_mutating": False, "flowscout": {"commit": "c0", "dirty": False}},
         "reference_notes": {"flags": {"active": [], "unevaluated": [], "all_off": True}},
         "flags_at_run": flags, "condition": condition, "run_status": "complete", "flows": flows}
    d.update(over)
    return d


OFF = {"active": [], "unevaluated": [], "all_off": True}
ON = {"active": [{"flag": "cartFailure", "variant": "on"}], "unevaluated": [], "all_off": False}


def pair(group, control_steps, fault_steps, n_controls=2):
    ctl = [run("control", [flow(1, group, copy.deepcopy(control_steps))], OFF) for _ in range(n_controls)]
    flt = run("fault", [flow(1, group, fault_steps)], ON)
    return V.verify(ctl, flt)


def verdict(doc):
    return doc["flows"][0]["verdict"]


# ----------------------------------------------------------------------------------- the table
@pytest.mark.parametrize("group,fault_services,expected", [
    ("touched", ("frontend",), "confirmed"), ("touched", ("frontend", "cart"), "silent"),
    ("negative", ("frontend",), "unexpected"), ("negative", ("frontend", "cart"), "consistent"),
    ("unknown", ("frontend",), "discovered"), ("unknown", ("frontend", "cart"), "no_effect")])
def test_the_verdict_is_a_label_over_prediction_and_fact(group, fault_services, expected):
    # a second flow keeps "no flow differs" from firing; only the first flow's verdict is read
    ctl = [run("control", [flow(1, group, [step(0)]), flow(2, "touched", [step(0)])], OFF) for _ in range(2)]
    flt = run("fault", [flow(1, group, [step(0, services=fault_services)]), flow(2, "touched", [step(0, services=("frontend",))])], ON)
    assert verdict(V.verify(ctl, flt)) == expected


def test_a_dependency_confirmed_is_not_the_same_label_as_independence_confirmed():
    assert V._TABLE[("touched", "changed")] != V._TABLE[("negative", "unchanged")]


# ------------------------------------------------------------------------------------- signals
def test_a_step_that_fails_in_the_fault_is_a_change_and_the_rest_is_a_cascade():
    doc = pair("touched", [step(0), step(1), step(2)],
               [step(0), step(1, status="failed", why="boom"), step(2, status="not_reached", footprint=None)])
    f = doc["flows"][0]
    assert f["fact"] == "changed" and f["first_divergence"] == 1 and f["cascade_steps"] == [2]
    assert f["evidence"][0]["signal"] == "step status"


def test_the_first_diverging_step_is_named_and_the_later_ones_are_compared_too():
    doc = pair("touched", [step(0), step(1), step(2)],
               [step(0), step(1, response=500), step(2, response=500)])
    f = doc["flows"][0]
    assert f["first_divergence"] == 1 and f["cascade_steps"] == []           # the step RAN: what follows is not a cascade
    assert sorted({e["step"] for e in f["evidence"]}) == [1, 2]


def test_a_step_after_a_difference_that_is_identical_is_seen_as_identical():
    # the ads hang on the page, the order after it goes through exactly as in the controls
    hang = [call(status=None, pending=True)]
    f = pair("touched", [step(0), step(1, state="s2")], [step(0, calls=hang), step(1, state="s2")])["flows"][0]
    assert f["first_divergence"] == 0 and {e["step"] for e in f["evidence"]} == {0} and f["cascade_steps"] == []


def test_a_failed_call_that_the_controls_made_fine_is_a_change():
    bad = [{"method": "GET", "path": "/api/cart", "status": 500, "count": 1}]
    f = pair("touched", [step(0)], [step(0, calls=bad)])["flows"][0]
    assert f["fact"] == "changed" and any(e["signal"] == "api call GET /api/cart" and e["fault"] == "http 500" for e in f["evidence"])


def test_a_call_that_every_control_made_and_the_fault_did_not_is_a_change():
    f = pair("touched", [step(0)], [step(0, calls=[])])["flows"][0]
    assert f["fact"] == "changed" and f["evidence"][0]["fault"] == "absent"


def test_200_and_304_are_the_same_state():
    c = [{"method": "GET", "path": "/api/cart", "status": 304, "count": 1}]
    assert pair("touched", [step(0)], [step(0, calls=c)])["flows"][0]["fact"] == "unchanged"


def test_more_error_spans_than_any_control_is_a_change():
    ctl = [run("control", [flow(1, "touched", [step(0, errors=1)])], OFF), run("control", [flow(1, "touched", [step(0, errors=0)])], OFF)]
    flt = run("fault", [flow(1, "touched", [step(0, errors=2)])], ON)
    assert V.verify(ctl, flt)["flows"][0]["fact"] == "changed"
    flt = run("fault", [flow(1, "touched", [step(0, errors=1)])], ON)
    assert V.verify(ctl, flt)["flows"][0]["fact"] == "unchanged"


def test_a_new_component_is_a_change():
    f = pair("touched", [step(0)], [step(0, services=("frontend", "cart", "email"))])["flows"][0]
    assert f["fact"] == "changed" and f["evidence"][0]["signal"] == "component service:email"


# ------------------------------------------------------------------------------------ stability
def test_a_signal_that_differs_between_the_controls_is_set_aside_not_read_as_an_effect():
    ctl = [run("control", [flow(1, "touched", [step(0, services=("frontend", "cart"))])], OFF),
           run("control", [flow(1, "touched", [step(0, services=("frontend",))])], OFF)]
    flt = run("fault", [flow(1, "touched", [step(0, services=("frontend",))])], ON)
    f = V.verify(ctl, flt)["flows"][0]
    assert f["fact"] == "unchanged" and any(s["signal"] == "component service:cart" for s in f["set_aside"])


def test_with_one_control_stability_is_reported_unchecked():
    doc = pair("touched", [step(0)], [step(0, response=500)], n_controls=1)
    assert doc["control_runs"] == 1 and doc["stability_checked"] is False
    assert any("stability unchecked" in w for w in doc["warnings"])
    assert pair("touched", [step(0)], [step(0, response=500)])["stability_checked"] is True


def test_a_step_that_failed_in_a_control_makes_the_flow_unknown():
    ctl = [run("control", [flow(1, "touched", [step(0, status="failed")])], OFF), run("control", [flow(1, "touched", [step(0)])], OFF)]
    flt = run("fault", [flow(1, "touched", [step(0, response=500)])], ON)
    f = V.verify(ctl, flt)["flows"][0]
    assert f["fact"] == "undetermined" and f["verdict"] == "unknown" and "failed in a control" in f["why_undetermined"]


# ----------------------------------------------------------------------------- observability
def test_no_change_is_not_proof_when_a_footprint_was_not_read():
    f = pair("touched", [step(0)], [step(0, footprint=fp(status="partial"))])["flows"][0]
    assert f["fact"] == "undetermined" and f["verdict"] == "unknown" and f["unobserved"][0]["step"] == 0


def test_a_change_in_another_signal_still_counts_when_the_footprint_is_unread():
    f = pair("touched", [step(0)], [step(0, footprint=fp(status="partial"), response=500)])["flows"][0]
    assert f["fact"] == "changed"


def test_a_step_that_called_nothing_has_nothing_to_observe():
    def quiet():
        s = step(0, calls=[], footprint=None)
        s["observation"]["trace_ids"] = []
        return s
    assert pair("touched", [quiet()], [quiet()])["flows"][0]["fact"] == "unchanged"
    # ... but a step whose calls were never recorded (None) says nothing
    unrecorded = step(0, footprint=None)
    unrecorded["observation"].update(trace_ids=[], api_calls=None)
    assert pair("touched", [copy.deepcopy(unrecorded)], [unrecorded])["flows"][0]["fact"] == "undetermined"


def test_a_flow_that_was_not_reached_in_the_fault_is_undetermined():
    f = pair("touched", [step(0)], [step(0, status="not_reached", footprint=None)])["flows"][0]
    assert f["fact"] == "undetermined"


# -------------------------------------------------------------------------- "fault not applied"
def test_when_nothing_differs_the_report_says_so_first():
    doc = pair("touched", [step(0)], [step(0)])
    assert doc["warnings"][0].startswith("NO FLOW DIFFERS") and doc["summary"]["changed"] == 0
    assert not any("NO FLOW" in w for w in pair("touched", [step(0)], [step(0, response=500)])["warnings"])


# ----------------------------------------------------------------------------------- refusals
def test_refusals():
    ok = lambda: [run("control", [flow(1, "touched", [step(0)])], OFF)]
    fault = lambda **k: run("fault", [flow(1, "touched", [step(0)])], ON, **k)
    V.verify(ok(), fault())
    with pytest.raises(V.VerifyError, match="structure"):
        V.verify(ok(), fault(reference={"run": "ref", "run_id": "r1", "structure_sha256": "zzz"}))
    with pytest.raises(V.VerifyError, match="run id"):
        V.verify(ok(), fault(reference={"run": "ref", "run_id": "r2", "structure_sha256": "abc"}))
    with pytest.raises(V.VerifyError, match="blast file"):
        V.verify(ok(), fault(blast={"path": "b", "sha256": "other", "component": "c", "negatives": 1}))
    with pytest.raises(V.VerifyError, match="wait_ms"):
        V.verify(ok(), fault(params={"wait_ms": 5, "include_mutating": False, "flowscout": {"commit": "c0", "dirty": False}}))
    with pytest.raises(V.VerifyError, match="include_mutating"):
        V.verify(ok(), fault(params={"wait_ms": 1000, "include_mutating": True, "flowscout": {"commit": "c0", "dirty": False}}))
    with pytest.raises(V.VerifyError, match="commit"):
        V.verify(ok(), fault(params={"wait_ms": 1000, "include_mutating": False, "flowscout": {"commit": "c1", "dirty": False}}))
    with pytest.raises(V.VerifyError, match="replay set"):
        V.verify(ok(), run("fault", [flow(2, "touched", [step(0)])], ON))
    with pytest.raises(V.VerifyError, match="not 'control'"):
        V.verify([run("fault", [flow(1, "touched", [step(0)])], OFF)], fault())
    with pytest.raises(V.VerifyError, match="not 'fault'"):
        V.verify(ok(), run("control", [flow(1, "touched", [step(0)])], OFF))
    with pytest.raises(V.VerifyError, match="flags ON"):
        V.verify([run("control", [flow(1, "touched", [step(0)])], ON)], fault())
    with pytest.raises(V.VerifyError, match="reference run was taken with fault flags ON"):
        V.verify(ok(), fault(reference_notes={"flags": ON}))


def test_warnings():
    ctl = [run("control", [flow(1, "touched", [step(0)])], OFF)]
    flt = lambda **k: run("fault", [flow(1, "touched", [step(0, response=500)])], ON, **k)
    base = V.verify(ctl, flt())["warnings"]
    assert not any("dirty" in w or "uncommitted" in w or "recorded" in w for w in base)
    dirty = {"wait_ms": 1000, "include_mutating": False, "flowscout": {"commit": "c0", "dirty": True}}
    assert any("uncommitted" in w for w in V.verify([run("control", [flow(1, "touched", [step(0)])], OFF, params=dirty)], flt(params=dirty))["warnings"])
    assert any("no recorded flag state" in w for w in V.verify(ctl, flt(reference_notes=None))["warnings"])
    assert any("neither a flag that is on nor a --condition" in w for w in V.verify(ctl, run("fault", [flow(1, "touched", [step(0, response=500)])], OFF))["warnings"])
    # a fault that no flag expresses: a --condition is enough
    assert not any("neither" in w for w in V.verify(ctl, run("fault", [flow(1, "touched", [step(0, response=500)])], OFF, condition="docker stop email"))["warnings"])
    assert any("no flag state recorded for this control" in w for w in V.verify([run("control", [flow(1, "touched", [step(0)])], None)], flt())["warnings"])
    stopped = V.verify(ctl, flt(run_status="stopped: the browser closed"))
    assert any("stopped" in w for w in stopped["warnings"])


def test_summary_by_prediction_and_render():
    ctl = [run("control", [flow(1, "touched", [step(0)]), flow(2, "negative", [step(0)])], OFF) for _ in range(2)]
    flt = run("fault", [flow(1, "touched", [step(0, response=500)]), flow(2, "negative", [step(0, response=500)])], ON)
    doc = V.verify(ctl, flt)
    assert doc["summary"]["by_prediction"]["touched"]["confirmed"] == 1 and doc["summary"]["by_prediction"]["negative"]["unexpected"] == 1
    text = "\n".join(V.render(doc))
    assert "touched 1: 1 confirmed" in text and "1 UNEXPECTED" in text and "flow 2: unexpected / broken - step 1" in text


def test_a_validation_text_is_compared_as_a_text_not_as_letters():
    # the observation's validation_errors is a string (the page's alert); a list-minded sort once made it a pile of letters
    def s(v):
        x = step(0)
        x["observation"]["validation_errors"] = v
        return x
    f = pair("touched", [s("alert:Checkout")], [s("")])["flows"][0]
    e = [x for x in f["evidence"] if x["signal"] == "validation_errors"][0]
    assert e["control"] == "alert:Checkout" and e["fault"] == ""
    assert pair("touched", [s("")], [s(None)])["flows"][0]["fact"] == "unchanged"      # none and empty are the same


def test_the_report_names_several_signals_of_the_first_diverging_step():
    bad = [call(status=500), call("/api/b", 500), call("/api/c", 500), call("/api/d", 500), call("/api/e", 500)]
    doc = pair("touched", [step(0)], [step(0, calls=bad)])
    text = "\n".join(V.render(doc))
    assert "api call GET /api/cart" in text and "api call GET /api/b" in text and "+1 more" in text


def test_load_reads_a_file_or_a_directory_and_refuses_anything_else(tmp_path):
    d = run("control", [])
    d.pop("_path")
    (tmp_path / "rerun.json").write_text(json.dumps(d), encoding="utf-8")
    assert V.load(tmp_path)["label"] == "control" and V.load(tmp_path / "rerun.json")["label"] == "control"
    (tmp_path / "bad.json").write_text(json.dumps({"format": "other"}), encoding="utf-8")
    with pytest.raises(V.VerifyError):
        V.load(tmp_path / "bad.json")
    with pytest.raises(V.VerifyError):
        V.load(tmp_path / "nope.json")


# ------------------------------------------------------------------ the finer rules (found by mutation)
def call(path="/api/cart", status=200, **kw):
    return {"method": "GET", "path": path, "status": status, "count": 1, **kw}


@pytest.mark.parametrize("calls,state", [
    ([call(status=404)], "http 404"), ([call(status=399)], None), ([call(status=302)], None), ([call(status=400)], "http 400"),
    ([call(status=None, pending=True)], "pending"), ([call(status=None, failed=True)], "failed"),
    ([call(status=None, failed=True, aborted=True)], "aborted"),
    ([call(status=200), call(status=500)], "http 500"), ([call(status=500), call(status=200)], "http 500"),
    ([call(status=None, pending=True), call(status=500)], "http 500")])
def test_what_a_call_state_is(calls, state):
    f = pair("touched", [step(0)], [step(0, calls=calls)])["flows"][0]
    if state is None:
        assert f["fact"] == "unchanged"
    else:
        assert [e["fault"] for e in f["evidence"] if e["signal"] == "api call GET /api/cart"] == [state]


def test_a_call_only_the_fault_made_and_a_call_only_the_controls_made_are_both_changes():
    new = pair("touched", [step(0)], [step(0, calls=[call(), call("/api/retry")])])["flows"][0]
    assert [(e["control"], e["fault"]) for e in new["evidence"]] == [("absent", "ok")]
    gone = pair("touched", [step(0, calls=[call(), call("/api/x")])], [step(0, calls=[call()])])["flows"][0]
    assert [(e["control"], e["fault"]) for e in gone["evidence"]] == [("ok", "absent")]


def test_controls_that_disagree_on_a_call_set_it_aside():
    ctl = [run("control", [flow(1, "touched", [step(0, calls=[call(), call("/api/x")])])], OFF),
           run("control", [flow(1, "touched", [step(0, calls=[call()])])], OFF)]
    for fault_calls in ([call()], [call(), call("/api/x")], [call(), call("/api/x", 500)]):
        f = V.verify(ctl, run("fault", [flow(1, "touched", [step(0, calls=fault_calls)])], ON))["flows"][0]
        assert any(s["signal"] == "api call GET /api/x" for s in f["set_aside"])
        assert not any(e["signal"] == "api call GET /api/x" for e in f["evidence"])


@pytest.mark.parametrize("field,a,b", [("response_status", 200, 500), ("state_fp", "s1", "s2"), ("validation_errors", "", "alert:Otel Demo - Checkout")])
def test_scalar_signals_change_and_are_set_aside_when_the_controls_differ(field, a, b):
    def s(v):
        x = step(0)
        x["observation"][field] = v
        return x
    ctl = [run("control", [flow(1, "touched", [s(a)])], OFF) for _ in range(2)]
    changed = V.verify(ctl, run("fault", [flow(1, "touched", [s(b)])], ON))["flows"][0]
    assert changed["fact"] == "changed" and changed["evidence"][0]["signal"] in ("response_status", "state", "validation_errors")
    mixed = [run("control", [flow(1, "touched", [s(a)])], OFF), run("control", [flow(1, "touched", [s(b)])], OFF)]
    for fault_value in (a, b):
        f = V.verify(mixed, run("fault", [flow(1, "touched", [s(fault_value)])], ON))["flows"][0]
        assert f["fact"] == "unchanged" and f["set_aside"]


def test_a_failed_step_is_one_change_not_a_pile_of_them():
    failed = step(0, status="failed", calls=[], why="boom", footprint=None)
    failed["observation"]["response_status"] = None
    f = pair("touched", [step(0)], [failed])["flows"][0]
    assert [e["signal"] for e in f["evidence"]] == ["step status"] and f["evidence"][0]["detail"] == "boom"


def test_a_component_some_controls_saw_is_not_new_in_the_fault():
    ctl = [run("control", [flow(1, "touched", [step(0, services=("frontend", "cart"))])], OFF),
           run("control", [flow(1, "touched", [step(0, services=("frontend",))])], OFF)]
    f = V.verify(ctl, run("fault", [flow(1, "touched", [step(0, services=("frontend", "cart"))])], ON))["flows"][0]
    assert f["fact"] == "unchanged"


def test_a_step_with_trace_ids_whose_footprint_is_unread_is_unobserved_even_when_it_made_no_calls():
    s = step(0, calls=[], footprint=fp(status="partial"))
    assert pair("touched", [copy.deepcopy(s)], [s])["flows"][0]["fact"] == "undetermined"


def test_a_flow_where_every_run_failed_the_same_step_is_not_called_unchanged():
    bad = lambda: step(0, status="failed", footprint=None)
    f = V.verify([run("control", [flow(1, "touched", [bad()])], OFF)], run("fault", [flow(1, "touched", [bad()])], ON))["flows"][0]
    assert f["fact"] == "undetermined" and "not stable enough to compare" in f["why_undetermined"]


def test_a_flow_cut_short_in_the_fault_without_a_failure_is_undetermined():
    f = pair("touched", [step(0), step(1)], [step(0), step(1, status="not_reached", footprint=None)])["flows"][0]
    assert f["fact"] == "undetermined" and "step 2: not_reached in the fault run" in f["why_undetermined"]


def test_steps_withheld_the_same_way_in_every_run_end_the_comparison_without_doubt():
    held = lambda: step(1, status="withheld_mutating", footprint=None)
    held_ = lambda: {**held(), "observation": None}
    f = pair("touched", [step(0), held_()], [step(0), held_()])["flows"][0]
    assert f["fact"] == "unchanged"


def test_fault_warning_depends_on_flag_or_condition_only():
    ctl = [run("control", [flow(1, "touched", [step(0, response=200)])], OFF)]
    f = lambda flags, cond="": run("fault", [flow(1, "touched", [step(0, response=500)])], flags, condition=cond)
    assert not any("neither" in w for w in V.verify(ctl, f(ON))["warnings"])
    assert not any("neither" in w for w in V.verify(ctl, f(OFF, "docker stop email"))["warnings"])
    assert any("neither" in w for w in V.verify(ctl, f(None))["warnings"])


def test_a_control_with_unevaluated_flags_is_warned_about():
    uneval = {"active": [], "unevaluated": [{"flag": "x", "why": "w"}], "all_off": False}
    w = V.verify([run("control", [flow(1, "touched", [step(0)])], uneval)],
                 run("fault", [flow(1, "touched", [step(0, response=500)])], ON))["warnings"]
    assert any("targeting rules were not evaluated" in x for x in w)


def test_a_flow_in_which_nothing_ran_anywhere_is_undetermined_not_unchanged():
    held = lambda: {**step(0, status="withheld_mutating", footprint=None), "observation": None}
    f = pair("touched", [held(), held()], [held(), held()])["flows"][0]
    assert f["fact"] == "undetermined" and f["why_undetermined"] == "no step ran" and f["verdict"] == "unknown"


def test_a_step_withheld_in_the_controls_but_run_in_the_fault_is_not_compared():
    held = {**step(0, status="withheld_mutating", footprint=None), "observation": None}
    f = pair("touched", [held], [step(0)])["flows"][0]
    assert f["fact"] == "undetermined"


def test_controls_that_disagree_about_a_step_the_plan_decides_are_refused():
    held = lambda: {**step(0, status="withheld_mutating", footprint=None), "observation": None}
    other = lambda: {**step(0, status="not_executed_in_reference", footprint=None), "observation": None}
    ctl = [run("control", [flow(1, "touched", [held()])], OFF), run("control", [flow(1, "touched", [other()])], OFF)]
    with pytest.raises(V.VerifyError, match="disagree about a step the plan decides"):
        V.verify(ctl, run("fault", [flow(1, "touched", [held()])], ON))


def test_the_cli_exit_codes(tmp_path, capsys):
    import argparse
    from flowscout import cli
    def write(name, doc):
        d = tmp_path / name
        d.mkdir()
        doc = {k: v for k, v in doc.items() if k != "_path"}
        (d / "rerun.json").write_text(json.dumps(doc), encoding="utf-8")
        return str(d)
    ctl = [write(f"c{i}", run("control", [flow(1, "negative", [step(0)])], OFF)) for i in range(2)]
    fault = write("f", run("fault", [flow(1, "negative", [step(0, response=500)])], ON))
    out = str(tmp_path / "out")
    ns = lambda **k: argparse.Namespace(control=ctl, fault=fault, out=out, fail_on=[], **k)
    cli.cmd_verify(ns())                                          # a finished comparison: 0, whatever it found
    doc = json.loads((tmp_path / "out" / "verify.json").read_text(encoding="utf-8"))
    assert doc["flows"][0]["verdict"] == "unexpected"
    with pytest.raises(SystemExit) as e:
        cli.cmd_verify(argparse.Namespace(control=ctl, fault=fault, out=out, fail_on=["unexpected"]))
    assert e.value.code == 1
    cli.cmd_verify(argparse.Namespace(control=ctl, fault=fault, out=out, fail_on=["discovered"]))
    with pytest.raises(SystemExit) as e:
        cli.cmd_verify(argparse.Namespace(control=ctl, fault=fault, out=out, fail_on=["bogus"]))
    assert e.value.code == 2
    with pytest.raises(SystemExit) as e:
        cli.cmd_verify(argparse.Namespace(control=[fault], fault=fault, out=out, fail_on=[]))     # a fault given as a control
    assert e.value.code == 2


def test_the_component_the_fault_was_made_on_is_not_evidence_of_itself():
    # a stopped service's spans vanish: that is the fault, not its effect (else every touched flow is `confirmed`)
    on_cart = {"path": "b.json", "sha256": "bb", "component": "service:cart", "negatives": 2}
    def go(control, fault):
        ctl = [run("control", [flow(1, "touched", [step(0, services=control)])], OFF, blast=on_cart) for _ in range(2)]
        return V.verify(ctl, run("fault", [flow(1, "touched", [step(0, services=fault)])], ON, blast=on_cart))["flows"][0]
    assert go(("frontend", "cart"), ("frontend",))["fact"] == "unchanged"
    assert go(("frontend",), ("frontend", "cart"))["fact"] == "unchanged"                 # nor is its appearance
    g = go(("frontend", "cart", "email"), ("frontend",))
    assert [e["signal"] for e in g["evidence"]] == ["component service:email"]


# ------------------------------------------------------------------------------------- impact
@pytest.mark.parametrize("signal,control,fault,impact", [
    ("step status", "ran", "failed", "broken"), ("response_status", "ok", "http 500", "broken"),
    ("state", "a", "b", "degraded"),                                       # only the page is different
    ("validation_errors", "", "alert:Not enough stock", "broken"),         # the page refused the action
    ("validation_errors", "alert:Order placed", "", "degraded"), ("validation_errors", "alert:a", "alert:b", "degraded"),
    ("api call POST /api/checkout", "ok", "http 422", "broken"), ("api call DELETE /api/cart", "ok", "failed", "broken"),
    ("api call PUT /api/x", "ok", "pending", "broken"), ("api call PATCH /api/x", "ok", "absent", "broken"),
    ("api call POST /api/cart", "ok", "aborted", "degraded"),              # the browser cancelled it
    ("api call POST /api/cart", "http 422", "http 500", "degraded"),       # it did not work before the fault either
    ("api call POST /api/cart", "absent", "ok", "degraded"),
    ("api call GET /api/data", "ok", "http 500", "degraded"), ("api call GET /api/data", "ok", "absent", "degraded"),
    ("component service:email", "touched", "not touched", "backend_only"), ("server error spans", 0, 1, "backend_only")])
def test_what_each_difference_stands_for(signal, control, fault, impact):
    assert V.impact_of(signal, control, fault) == impact


def test_a_signal_without_an_impact_is_loud():
    with pytest.raises(AssertionError, match="without an impact"):
        V.impact_of("something new")


def test_the_three_impacts_of_the_acceptance_runs():
    # paymentFailure: the order answers 422 (the call that places it) and the page is different
    paid = lambda **kw: step(0, calls=[{**call(), "method": "POST", "path": "/api/checkout", **kw}])           # noqa: E731
    broken = pair("touched", [paid()], [step(0, calls=[{**call(status=422), "method": "POST", "path": "/api/checkout"}], state="s2")])["flows"][0]
    assert broken["impact"] == "broken"
    assert pair("touched", [step(0)], [step(0, state="s2")])["flows"][0]["impact"] == "degraded"             # the page alone
    # ad stopped: a call that never answers
    degraded = pair("touched", [step(0)], [step(0, calls=[call(status=None, pending=True)])])["flows"][0]
    assert degraded["impact"] == "degraded" and degraded["verdict"] == "confirmed"
    # email stopped: the order is placed and answers as before, one error span in the backend
    backend = pair("touched", [step(0, errors=0)], [step(0, errors=1)])["flows"][0]
    assert backend["impact"] == "backend_only" and backend["verdict"] == "confirmed"
    assert pair("touched", [step(0)], [step(0)])["flows"][0]["impact"] is None


def test_the_impact_of_a_flow_is_the_worst_of_all_its_steps():
    f = pair("touched", [step(0, errors=0), step(1)], [step(0, errors=1), step(1, response=500)])["flows"][0]
    assert f["impact"] == "broken" and {e["impact"] for e in f["evidence"]} == {"backend_only", "broken"}


def test_the_summary_counts_impacts_per_prediction_and_the_report_shows_them():
    ctl = [run("control", [flow(1, "touched", [step(0)]), flow(2, "touched", [step(0)]), flow(3, "touched", [step(0)]),
                           flow(4, "touched", [step(0)])], OFF) for _ in range(2)]
    flt = run("fault", [flow(1, "touched", [step(0, response=500)]), flow(2, "touched", [step(0, calls=[call(status=None, pending=True)])]),
                        flow(3, "touched", [step(0, errors=1)]), flow(4, "touched", [step(0)])], ON)
    doc = V.verify(ctl, flt)
    assert doc["summary"]["impacts"]["touched"] == {"backend_only": 1, "degraded": 1, "broken": 1}
    text = chr(10).join(V.render(doc))
    assert "touched 4: 3 confirmed (1 broken, 1 degraded, 1 backend_only), 1 silent" in text
    assert "flow 1: confirmed / broken" in text and "flow 2: confirmed / degraded" in text and "flow 3: confirmed / backend_only" in text


def test_impacts_are_counted_under_the_prediction_of_their_flow():
    ctl = [run("control", [flow(1, "touched", [step(0)]), flow(2, "negative", [step(0)]), flow(3, "unknown", [step(0)])], OFF) for _ in range(2)]
    flt = run("fault", [flow(1, "touched", [step(0, response=500)]), flow(2, "negative", [step(0, errors=1)]),
                        flow(3, "unknown", [step(0, calls=[call(status=None, pending=True)])])], ON)
    imp = V.verify(ctl, flt)["summary"]["impacts"]
    assert imp["touched"] == {"backend_only": 0, "degraded": 0, "broken": 1}
    assert imp["negative"] == {"backend_only": 1, "degraded": 0, "broken": 0}
    assert imp["unknown"] == {"backend_only": 0, "degraded": 1, "broken": 0}


def test_the_report_says_when_the_rest_of_a_flow_was_not_reached():
    doc = pair("touched", [step(0), step(1), step(2)],
               [step(0), step(1, status="failed", why="boom"), step(2, status="not_reached", footprint=None)])
    assert "1 later step(s) not reached: its cascade" in chr(10).join(V.render(doc))
    ran_on = pair("touched", [step(0), step(1)], [step(0, response=500), step(1)])
    assert "not reached" not in chr(10).join(V.render(ran_on))


def test_a_cancelled_image_fetch_is_neither_a_change_nor_an_unobserved_step():
    img = {"method": "GET", "path": "/images/products/Kit.jpg", "status": None, "failed": True, "aborted": True, "count": 1}
    # one control had it cancelled by a navigation, the others did not: that is not a difference, and not a doubt
    ctl = [run("control", [flow(1, "touched", [step(0, calls=[call(), img])])], OFF), run("control", [flow(1, "touched", [step(0)])], OFF)]
    f = V.verify(ctl, run("fault", [flow(1, "touched", [step(0)])], ON))["flows"][0]
    assert f["fact"] == "unchanged" and f["unobserved"] == [] and f["set_aside"] == []
    # a cancelled API call still is both
    api = {"method": "GET", "path": "/api/x", "status": None, "failed": True, "aborted": True, "count": 1}
    g = V.verify([run("control", [flow(1, "touched", [step(0, calls=[call(), api])])], OFF)],
                 run("fault", [flow(1, "touched", [step(0)])], ON))["flows"][0]
    assert g["fact"] != "unchanged"


def test_an_image_that_really_fails_in_the_fault_run_is_still_a_signal():
    gone = {"method": "GET", "path": "/images/products/Kit.jpg", "status": 404, "count": 1}
    fine = {"method": "GET", "path": "/images/products/Kit.jpg", "status": 200, "count": 1}
    f = pair("touched", [step(0, calls=[call(), fine])], [step(0, calls=[call(), gone])])["flows"][0]
    assert f["fact"] == "changed" and any("Kit.jpg" in e["signal"] and e["fault"] == "http 404" for e in f["evidence"])


def test_the_verdicts_carry_the_kind_and_time_of_the_fault():
    ctl = [run("control", [flow(1, "touched", [step(0)])], OFF) for _ in range(2)]
    flt = run("fault", [flow(1, "touched", [step(0, response=500)])], ON, fault_kind="errors", started_at="2026-12-10T10:00:00Z")
    inputs = V.verify(ctl, flt)["inputs"]
    assert inputs["fault_condition"]["kind"] == "errors" and inputs["fault_started_at"] == "2026-12-10T10:00:00Z"
    old = V.verify(ctl, run("fault", [flow(1, "touched", [step(0, response=500)])], ON))["inputs"]
    assert old["fault_condition"]["kind"] == "" and old["fault_started_at"] == ""
