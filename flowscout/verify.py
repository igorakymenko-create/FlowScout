"""`flowscout verify` (Stage 5c): compare a FAULT rerun with one or more CONTROL reruns and say, per flow, whether
the blast estimate's prediction held. A pure function over `rerun.json` files: no browser, no backend, so a verdict
can be recomputed (or the rules changed) without repeating an experiment.

Two layers, kept apart on purpose:
  - the FACT of a flow: `changed` (a stable signal differs between the controls and the fault), `unchanged`
    (every step was compared and nothing differs) or `undetermined` (something was not observable);
  - the VERDICT: a label over (prediction x fact). A touched flow that changed CONFIRMS a dependency; a touched
    flow that did not is `silent` (touching is not depending); a negative that changed is `unexpected` (the estimate
    was incomplete); a negative that did not is `consistent`; a flow the estimate could not place (`unknown`)
    is `discovered` when it changed and `no_effect` when it did not. An undetermined fact is verdict `unknown`.

IMPACT of a change (a second label, over the flows whose fact is `changed`, never part of the verdict): `broken`
means THE ACTION WAS NOT CARRIED OUT (the step failed, the answer is an error, a call that changes something was fine
in every control and failed, hung or was not made, the submission was rejected, blocked or had no effect where the
controls' was not, or a validation message appeared where there was none);
`degraded` (it was carried out and something differs: the page's state or a text on it, or a call that only reads
hangs, fails, goes missing or is new) and `backend_only` (the interface and its answers are the same, only the backend
differs: error spans, a component that is not touched any more -- a silent business failure that UI testing cannot
see, the order placed but the confirmation never sent).

Stability: a signal that differs BETWEEN controls is noise of the system, not an effect of the fault: it is set
aside and listed. With one control stability cannot be checked, and the report says so.

Nothing here feeds identity (fingerprints, flow identity, dedup, change detection).
"""
from __future__ import annotations

import json
from pathlib import Path

from . import build_info
from . import rerun as rerun_mod
from .api_calls import is_asset_path
from .heat import SAFE_METHODS
from .blast import classify_step, footprint_components

FORMAT = "flowscout-verify/1"
VERDICTS = ("confirmed", "silent", "unexpected", "consistent", "discovered", "no_effect", "unknown")
# (prediction, fact) -> verdict
_TABLE = {("touched", "changed"): "confirmed", ("touched", "unchanged"): "silent",
          ("negative", "changed"): "unexpected", ("negative", "unchanged"): "consistent",
          ("unknown", "changed"): "discovered", ("unknown", "unchanged"): "no_effect"}


IMPACTS = ("backend_only", "degraded", "broken")          # least to most severe


_NOT_DONE = ("failed", "pending", "absent")


def impact_of(signal: str, control=None, fault=None) -> str:
    """The impact of one difference (see the module docstring): the signal and what it was and became."""
    if signal in ("step status", "response_status"):
        return "broken"
    if signal == "outcome":                        # rejected / blocked / no-effect (step_effect.py)
        return "broken" if fault and not control else "degraded"
    if signal == "validation_errors":
        return "broken" if fault and not control else "degraded"
    if signal == "state":
        return "degraded"
    if signal.startswith("api call "):
        state = str(fault)
        not_done = control == "ok" and (state in _NOT_DONE or state.startswith("http "))
        return "broken" if not_done and signal.split(" ")[2] not in SAFE_METHODS else "degraded"
    if signal.startswith("component ") or signal == "server error spans":
        return "backend_only"
    raise AssertionError(f"a signal without an impact: {signal!r}")


class VerifyError(ValueError):
    """The runs cannot be compared (they do not belong together): nothing is written."""


# ------------------------------------------------------------------------------------------- loading

def load(path) -> dict:
    p = Path(path)
    p = p / "rerun.json" if p.is_dir() else p
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise VerifyError(f"cannot read {p}: {exc}") from exc
    if not isinstance(doc, dict) or doc.get("format") != rerun_mod.FORMAT:
        raise VerifyError(f"{p} is not a {rerun_mod.FORMAT} file")
    doc["_path"] = str(p)
    return doc


def _check_same_build(everyone: list[dict], warnings: list[str]) -> None:
    """The runs of one experiment must be taken by the same CODE (its hash: a commit of the docs is not another
    code) and the same browser stack. A run that predates the hash is compared by commit, strictly, as before."""
    first = everyone[0]["params"]["flowscout"]
    for doc in everyone[1:]:
        other = doc["params"]["flowscout"]
        cmp = build_info.compare(first, other)
        where = f"{Path(everyone[0]['_path']).parent.name or everyone[0]['_path']} and {Path(doc['_path']).parent.name or doc['_path']}"
        if cmp.by_commit and (first.get("commit") or "") != (other.get("commit") or ""):
            raise VerifyError(f"the runs differ in FlowScout commit ({where}: {first.get('commit') or '?'} / "
                              f"{other.get('commit') or '?'}); one of them predates the hash of the code, so the "
                              "commit is all there is to compare")
        if cmp.code:
            raise VerifyError(f"the runs differ in FlowScout code ({where}: {build_info.label(first)} / "
                              f"{build_info.label(other)})")
        if cmp.browser:
            raise VerifyError(f"the runs differ in the browser ({where}: {build_info.browser_label(first)} / "
                              f"{build_info.browser_label(other)})")
        if (first.get("commit") or "") != (other.get("commit") or "") and not cmp.by_commit:
            warnings.append(f"{where} were taken on different commits ({first.get('commit') or '?'} / "
                            f"{other.get('commit') or '?'}) with the same code: accepted")


def _active(flags) -> list[str]:
    return [f"{a['flag']}={a['variant']}" for a in (flags or {}).get("active", [])]


def check_comparable(controls: list[dict], fault: dict) -> list[str]:
    """Refuse (VerifyError) what cannot be compared; return the warnings of what can."""
    warnings: list[str] = []
    for doc in controls:
        if doc.get("label") != "control":
            raise VerifyError(f"{doc['_path']} is labelled {doc.get('label')!r}, not 'control'")
    if fault.get("label") != "fault":
        raise VerifyError(f"{fault['_path']} is labelled {fault.get('label')!r}, not 'fault'")
    everyone = controls + [fault]
    for what, get in (("reference structure", lambda d: d["reference"]["structure_sha256"]),
                      ("reference run id", lambda d: d["reference"]["run_id"]),
                      ("blast file", lambda d: d["blast"]["sha256"]),
                      ("wait_ms", lambda d: d["params"]["wait_ms"]),
                      ("include_mutating", lambda d: d["params"]["include_mutating"]),
                      ("replay set", lambda d: [(f["flow_id"], f.get("group")) for f in d["flows"]])):
        values = [get(d) for d in everyone]
        if any(v != values[0] for v in values):
            raise VerifyError(f"the runs differ in {what}: " + "; ".join(
                f"{Path(d['_path']).parent.name or d['_path']}={str(v)[:16]}" for d, v in zip(everyone, values)))
    _check_same_build(everyone, warnings)
    if any(d["params"]["flowscout"].get("dirty") and not d["params"]["flowscout"].get("code_hash") for d in everyone):
        warnings.append("a run was taken with uncommitted changes in FlowScout: the commit does not say what ran")
    notes = fault.get("reference_notes")
    if not notes or "flags" not in notes:
        warnings.append("the reference run has no recorded flag state: whether the system was healthy when it was taken is not known")
    elif _active(notes["flags"]):
        raise VerifyError("the reference run was taken with fault flags ON (" + ", ".join(_active(notes["flags"]))
                          + "): every verdict against it would be inverted; take a new reference")
    for doc in controls:
        on = _active(doc.get("flags_at_run"))
        if on:
            raise VerifyError(f"{doc['_path']} is a control taken with flags ON ({', '.join(on)}): it is not a control")
        if doc.get("flags_at_run") is None and not doc.get("condition"):
            warnings.append(f"{doc['_path']}: no flag state recorded for this control (--flagd-file): that nothing was broken is not known")
        elif (doc.get("flags_at_run") or {}).get("unevaluated"):
            warnings.append(f"{doc['_path']}: flags with targeting rules were not evaluated in this control")
    if not _active(fault.get("flags_at_run")) and not fault.get("condition"):
        warnings.append("the fault run records neither a flag that is on nor a --condition: nothing is known to have been broken in it")
    for doc in everyone:
        if doc.get("run_status") != "complete":
            warnings.append(f"{doc['_path']}: {doc.get('run_status')}: the flows it did not reach are undetermined")
    return warnings


# ------------------------------------------------------------------------------------------ signals

def _http_state(code) -> str:
    """A status as a state: 200/304 (a cache answers differently from one run to the next) are the same."""
    if code is None:
        return "none"
    return "ok" if code < 400 else f"http {code}"


def _call_state(call: dict) -> str:
    if call.get("pending"):
        return "pending"
    if call.get("failed"):
        return "aborted" if call.get("aborted") else "failed"
    return _http_state(call.get("status"))


def _call_key(call: dict) -> str:
    return " ".join(x for x in (call.get("method", ""), call.get("path", ""), call.get("operation") or "") if x)


def _calls(obs: dict) -> dict[str, str]:
    """key -> worst state of its calls in this step (a key may repeat with different statuses)."""
    states: dict[str, set] = {}
    for c in obs.get("api_calls") or []:
        if isinstance(c, dict) and not (c.get("aborted") and is_asset_path(c.get("path", ""))):   # a cancelled image fetch is noise
            states.setdefault(_call_key(c), set()).add(_call_state(c))
    return {k: ("ok" if s == {"ok"} else sorted(s - {"ok"})[0]) for k, s in states.items()}


def _view(step: dict, persona: str):
    return rerun_mod._StepView(step, persona)


def _footprint_reason(step: dict, persona: str) -> str:
    """"" when this step's footprint is a complete reading (or there is nothing to read: no call at all was
    made); otherwise why absence of a component proves nothing."""
    obs = step["observation"]
    if not obs.get("trace_ids") and obs.get("api_calls") == []:
        return ""                                      # the step called nothing: an empty footprint is the whole truth
    return classify_step(_view(step, persona))[1]


def _stable(values: list):
    """(value, True) when every control agrees; (None, False) when they differ."""
    return (values[0], True) if all(v == values[0] for v in values) else (None, False)


def compare_step(index: int, controls: list[dict], fault: dict, persona: str, intervention: str | None = None) -> dict:
    """Signals of one step that RAN in every control and ran or failed in the fault. Returns
    {"changes": [...], "set_aside": [...], "unobserved": "reason" or ""}. `intervention` is the component the fault
    was made on: its own presence or absence in a footprint is the fault itself (stop a service and its spans vanish),
    not an effect of it, so it is not a signal (a service that is up but fails still shows in the error spans)."""
    changes, set_aside = [], []

    def scalar(name, get):
        values = [get(c["observation"]) for c in controls]
        value, agree = _stable(values)
        if not agree:
            set_aside.append({"step": index, "signal": name, "controls": values})
        elif fault["status"] == "ran" and get(fault["observation"]) != value:
            changes.append({"step": index, "signal": name, "control": value, "fault": get(fault["observation"])})

    scalar("response_status", lambda o: _http_state(o.get("response_status")))
    scalar("outcome", lambda o: o.get("outcome") or "")
    scalar("state", lambda o: o.get("state_fp"))
    scalar("validation_errors", lambda o: o.get("validation_errors") or "")      # a text (the page's alert / inline errors)
    if fault["status"] != "ran":
        return {"changes": changes, "set_aside": set_aside, "unobserved": ""}
    maps = [_calls(c["observation"]) for c in controls]
    fmap = _calls(fault["observation"])
    for key in sorted(set(fmap).union(*maps)):
        states = [m.get(key, "absent") for m in maps]
        state, agree = _stable(states)
        if not agree:
            set_aside.append({"step": index, "signal": f"api call {key}", "controls": states})
        elif fmap.get(key, "absent") != state:
            changes.append({"step": index, "signal": f"api call {key}", "control": state, "fault": fmap.get(key, "absent")})
    reasons = [_footprint_reason(s, persona) for s in controls + [fault]]
    if any(reasons):
        return {"changes": changes, "set_aside": set_aside, "unobserved": next(r for r in reasons if r)}
    seen = [footprint_components(c["observation"]["backend_footprint"]) if c["observation"].get("backend_footprint") else set()
            for c in controls]
    fseen = footprint_components(fault["observation"]["backend_footprint"]) if fault["observation"].get("backend_footprint") else set()
    seen = [s - {intervention} for s in seen]
    fseen = fseen - {intervention}
    always, ever = set.intersection(*seen), set().union(*seen)
    for c in sorted(ever - always):
        set_aside.append({"step": index, "signal": f"component {c}", "controls": [c in s for s in seen]})
    for c in sorted(always - fseen):
        changes.append({"step": index, "signal": f"component {c}", "control": "touched", "fault": "not touched"})
    for c in sorted(fseen - ever):
        changes.append({"step": index, "signal": f"component {c}", "control": "not touched", "fault": "touched"})
    errors = [(c["observation"].get("backend_footprint") or {}).get("error_spans", 0) for c in controls]
    ferr = (fault["observation"].get("backend_footprint") or {}).get("error_spans", 0)
    if ferr > max(errors):
        changes.append({"step": index, "signal": "server error spans", "control": max(errors), "fault": ferr})
    return {"changes": changes, "set_aside": set_aside, "unobserved": ""}


def compare_flow(controls: list[dict], fault: dict, intervention: str | None = None) -> dict:
    """The fact of one flow: changed / unchanged / undetermined, with evidence. `controls` and `fault` are the
    flow's records of each run. The first step that differs is the headline; the steps after it are compared too
    (a page that lost its ads does not make the order after it a cascade). They are a CASCADE only after a step
    that FAILED in the fault run: nothing after it was reached."""
    persona = fault.get("persona", "")
    out = {"fact": "", "impact": None, "first_divergence": None, "evidence": [], "cascade_steps": [], "set_aside": [],
           "unobserved": [], "why_undetermined": ""}
    problems: list[str] = []
    n = len(fault["steps"])
    for i in range(n):
        csteps = [c["steps"][i] for c in controls]
        fstep = fault["steps"][i]
        bad = next((s for s in csteps if s["status"] != "ran"), None)
        if bad is not None:
            if bad["status"] == rerun_mod.FAILED:
                problems.append(f"step {i + 1} failed in a control: the flow is not stable enough to compare")
            elif bad["status"] != rerun_mod.NOT_REACHED and fstep["status"] == bad["status"]:
                # a status the PLAN decides (withheld, not executed in the reference) is the same in every run of one
                # set: two controls that differ here are not runs of the same plan
                if any(s["status"] != bad["status"] for s in csteps):
                    raise VerifyError(f"flow {fault['flow_id']} step {i + 1}: the controls disagree about a step the plan "
                                      "decides: " + ", ".join(sorted({s["status"] for s in csteps})))
                # withheld the same way everywhere: nothing more to compare (the break below ends the flow)
            else:
                problems.append(f"step {i + 1}: {bad['status']} in a control")
            break
        if fstep["status"] not in ("ran", rerun_mod.FAILED):
            problems.append(f"step {i + 1}: {fstep['status']} in the fault run")
            break
        r = compare_step(i, csteps, fstep, persona, intervention)
        out["set_aside"] += r["set_aside"]
        if r["unobserved"]:
            out["unobserved"].append({"step": i, "why": r["unobserved"]})
        status_change = fstep["status"] == rerun_mod.FAILED
        if status_change:
            r["changes"].insert(0, {"step": i, "signal": "step status", "control": "ran", "fault": "failed",
                                    "detail": str(fstep.get("why", ""))[:200]})
        for c in r["changes"]:
            c["impact"] = impact_of(c["signal"], c.get("control"), c.get("fault"))
        if r["changes"] and out["first_divergence"] is None:
            out["first_divergence"] = i
        out["evidence"] += r["changes"]
        if status_change:
            out["cascade_steps"] = list(range(i + 1, n))
            break
    if out["evidence"]:
        out["fact"] = "changed"
        out["impact"] = max((e["impact"] for e in out["evidence"]), key=IMPACTS.index)
    else:
        if out["unobserved"]:
            problems.append("steps whose backend footprint could not be read in every run: "
                            + ", ".join(str(u["step"] + 1) for u in out["unobserved"]))
        if not any(s["status"] == "ran" for s in fault["steps"]):
            problems.append("no step ran")
        out["fact"] = "undetermined" if problems else "unchanged"
        out["why_undetermined"] = "; ".join(problems)
    return out


# ------------------------------------------------------------------------------------------- verify

def verify(controls: list[dict], fault: dict) -> dict:
    """The `verify.json` document. Raises VerifyError when the runs are not comparable."""
    warnings = check_comparable(controls, fault)
    flows = []
    for ff in fault["flows"]:
        records = []
        for c in controls:
            match = [x for x in c["flows"] if x["flow_id"] == ff["flow_id"]]
            records.append(match[0])
        # the controls' steps lists have the plan's length, the same in every run (the replay set is checked equal)
        res = compare_flow(records, ff, fault["blast"].get("component"))
        group = ff.get("group")
        prediction = {"touched": "touched", "unknown": "unknown", "negative": "negative"}[group]
        verdict = "unknown" if res["fact"] == "undetermined" else _TABLE[(prediction, res["fact"])]
        flows.append({"flow_id": ff["flow_id"], "prediction": prediction, "fact": res["fact"], "verdict": verdict,
                      "impact": res["impact"], **{
            k: res[k] for k in ("first_divergence", "evidence", "cascade_steps", "set_aside", "unobserved", "why_undetermined")}})
    changed = sum(1 for f in flows if f["fact"] == "changed")
    if not changed:
        warnings.insert(0, "NO FLOW DIFFERS from the control: the fault may not have been applied "
                           "(check the condition before reading anything into the verdicts)")
    counts = {v: sum(1 for f in flows if f["verdict"] == v) for v in VERDICTS}
    by_prediction = {p: {v: sum(1 for f in flows if f["prediction"] == p and f["verdict"] == v) for v in VERDICTS}
                     for p in ("touched", "unknown", "negative")}
    return {
        "format": FORMAT,
        "component": fault["blast"].get("component"),
        "control_runs": len(controls), "stability_checked": len(controls) > 1,
        "inputs": {"controls": [c["_path"] for c in controls], "fault": fault["_path"],
                   "fault_condition": {"flags_on": _active(fault.get("flags_at_run")), "condition": fault.get("condition", ""),
                                       "kind": fault.get("fault_kind", "")},
                   "fault_started_at": fault.get("started_at", ""),
                   "reference": fault["reference"], "blast_sha256": fault["blast"]["sha256"],
                   "wait_ms": fault["params"]["wait_ms"], "include_mutating": fault["params"]["include_mutating"],
                   "flowscout": fault["params"]["flowscout"]},
        "warnings": warnings + ([] if len(controls) > 1 else
                                ["control_runs: 1 - stability unchecked: a difference that is only the system's own variance would be read as an effect"]),
        "summary": {"flows": len(flows), "changed": changed, "verdicts": counts, "by_prediction": by_prediction,
                    "impacts": {p: {i: sum(1 for f in flows if f["prediction"] == p and f["impact"] == i) for i in IMPACTS}
                                for p in ("touched", "unknown", "negative")}},
        "flows": flows,
        "cut_short": fault.get("cut_short") or [],      # reference flows no run of this experiment could follow
    }


def render(doc: dict) -> list[str]:
    """The console report: warnings first, then what the estimate got right and wrong."""
    out = [f"verify {doc['component'] or '?'}: {doc['control_runs']} control run(s) vs the fault run"]
    out += [f"  ! {w}" for w in doc["warnings"]]
    by = doc["summary"]["by_prediction"]
    t, u, n = by["touched"], by["unknown"], by["negative"]
    imp = doc["summary"]["impacts"]

    def impacts(prediction):
        shown = ", ".join(f"{imp[prediction][i]} {i}" for i in reversed(IMPACTS) if imp[prediction][i])
        return f" ({shown})" if shown else ""
    out.append(f"  touched {sum(t.values())}: {t['confirmed']} confirmed{impacts('touched')}, {t['silent']} silent, {t['unknown']} undetermined")
    out.append(f"  not placed by the estimate {sum(u.values())}: {u['discovered']} discovered{impacts('unknown')}, "
               f"{u['no_effect']} no effect, {u['unknown']} undetermined")
    out.append(f"  negatives {sum(n.values())}: {n['consistent']} consistent, {n['unexpected']} UNEXPECTED{impacts('negative')}, "
               f"{n['unknown']} undetermined")
    for f in doc["flows"]:
        if f["fact"] == "changed":
            steps: dict[int, list] = {}
            for e in f["evidence"]:
                steps.setdefault(e["step"], []).append(e)
            parts = []
            for step, evidence in steps.items():
                shown = "; ".join(f"{e['signal']} ({str(e['control'])[:40]} -> {str(e['fault'])[:40]})" for e in evidence[:4])
                parts.append(f"step {step + 1}: {shown}" + (f"; +{len(evidence) - 4} more" if len(evidence) > 4 else ""))
            out.append(f"  flow {f['flow_id']}: {f['verdict']} / {f['impact']} - " + " | ".join(parts)
                       + (f" | {len(f['cascade_steps'])} later step(s) not reached: its cascade" if f["cascade_steps"] else ""))
        elif f["verdict"] == "unknown":
            out.append(f"  flow {f['flow_id']}: unknown - {f['why_undetermined']}")
    out += [f"  {line}" for line in rerun_mod.cut_short_lines(doc.get("cut_short") or [])]
    return out
