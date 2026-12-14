"""Blast radius, an UPPER ESTIMATE (Stage 5a of the "Backend footprint and
production heat via OpenTelemetry" roadmap entry): for every service,
database and queue the footprints name, which flows touch it.

Read-only context, like heat: it lives in `RunResult.blast` and nowhere else
and feeds no fingerprint, flow identity, dedup or change detection. It
needs no browser: it reads the footprints already in flows.json.

"Touched" is NOT "depends on". A footprint lists what a step's trace
passed through; the demo's `ad` service is in every step, and the cart does
not need it. What a flow really needs can only be shown by a run with that
component broken (Stage 5c). The word "depends" is reserved for that
verdict and never appears in this module's output.

Three groups per component and flow:
  touched     a step of the flow has the component in its footprint (also
              from a partial reading: a positive sighting stays one);
  not touched EVERY step of the flow was read completely and the component
              is in none (absence is only evidence from a complete reading
              of a request that had finished);
  unknown     anything else: no trace ids, not read, not found, partial,
              or a request that had not finished when the step was recorded.

Units: `service:NAME`; `db:SYSTEM@ADDRESS` (what an operator can stop) or,
when the spans carry no address, the coarse `db:SYSTEM` (said so in the
report); `queue:SYSTEM:DESTINATION`.
"""
from __future__ import annotations

import hashlib
import json
import random

from .otel import is_legacy_footprint, unfinished_calls

FORMAT = "flowscout-blast/1"
UBIQUITOUS_SHARE = 0.9          # touched by this share of all flows: a platform component
UBIQUITOUS_MIN_FLOWS = 5        # ... but only said of a run big enough for "nearly every flow" to mean something
MAX_FLOWS_LISTED = 200
DEFAULT_NEGATIVES = 5


class BlastError(ValueError):
    """There is nothing to estimate from (no footprint was read)."""


def footprint_components(fp: dict) -> set[str]:
    """The component units one footprint names."""
    out = {f"service:{s}" for s in fp.get("services", [])}
    instances = fp.get("db_instances") or []
    addressed = {i.split("@", 1)[0] for i in instances}
    unaddressed = set(fp.get("db_unaddressed") or [])
    for system in fp.get("db_systems", []):
        if system in unaddressed or system not in addressed:
            out.add(f"db:{system}")                       # coarse: no address on (some of) these spans
    out.update(f"db:{i}" for i in instances)
    out.update(f'queue:{m.get("system", "?")}:{m.get("destination") or "?"}' for m in fp.get("messaging", []))
    return out


def footprint_pairs(fp: dict) -> set[tuple[str, str]] | None:
    """(service unit, database / queue unit) pairs one footprint names, e.g. ("service:cart", "db:redis@h:6379"):
    which service's span touched the unit. None when the footprint predates the pairs (unknown, not "none")."""
    pairs = fp.get("service_calls")
    if pairs is None:
        return None
    return {(f"service:{service}", unit) for service, unit in pairs}


def _touches(seen: set, component: str) -> bool:
    """A coarse database unit (no address) is touched by any instance of that
    system too: a flow whose spans carried an address still used the database."""
    if component in seen:
        return True
    return _is_coarse(component) and any(c.startswith(component + "@") for c in seen)


def _kind(component: str) -> str:
    return component.split(":", 1)[0]


def _is_coarse(component: str) -> bool:
    return component.startswith("db:") and "@" not in component


def classify_step(t) -> tuple[set[str], str]:
    """(components seen, why absence proves nothing or "" when it does).
    The reason is "" only for a complete reading of a finished request."""
    outcome = getattr(t, "outcome", "ok")
    if outcome in ("skipped", "error", "blocked", "rejected", "no-effect"):
        return set(), f"not executed ({outcome})"
    if not t.trace_ids:
        return set(), "no trace ids (propagation off or nothing tagged)"
    fp = t.backend_footprint
    if not fp:
        return set(), "footprint not read"
    seen = footprint_components(fp) if fp.get("status") != "not_found" else set()
    if fp.get("status") == "not_found":
        return seen, "no trace found"
    unfinished = unfinished_calls(t)
    if unfinished:
        return seen, "request had not finished: " + ", ".join(unfinished)
    if fp.get("status") != "complete" or fp.get("traces_found") != fp.get("traces_total"):
        return seen, "partial reading"
    return seen, ""


def _step_key(flow, t) -> tuple:
    return (flow.persona, t.from_fp, t.action_norm_signature, tuple(t.trace_ids or ()))


def _prepare(run):
    """What analyze and flow_set both start from: the flows, each step read once, the components."""
    flows = [f for f in run.flows if f.status.value == "unique" and f.transitions]
    steps: dict[tuple, tuple[set, str, str]] = {}          # key -> (components, why-not-proof, label)
    for flow in flows:
        for t in flow.transitions:
            key = _step_key(flow, t)
            seen, why = classify_step(t)
            current = steps.get(key)
            # copies of one step (after a reload) can differ in how well they were read: keep the best
            if current is None or (why == "", len(seen)) > (current[1] == "", len(current[0])):
                steps[key] = (seen, why, t.action_label)
    if not any(why == "" or seen for seen, why, _ in steps.values()):
        raise BlastError("no step of this run has a footprint (is otel_backend set, and was the footprint read? "
                         "see `flowscout footprint`)")
    flow_steps = {f.id: [steps[_step_key(f, t)] for t in f.transitions] for f in flows}
    universe = sorted({c for entries in flow_steps.values() for seen, _, _ in entries for c in seen})
    return flows, steps, flow_steps, universe


def _classify(comp: str, flows, flow_steps):
    """Per flow: touched / not touched / unknown for one component (full lists, in flow order)."""
    touched, untouched, unknown, touched_steps = [], [], [], {}
    unknown_why: dict[str, int] = {}
    for flow in flows:
        entries = flow_steps[flow.id]
        hits = [(seen, label) for seen, _, label in entries if _touches(seen, comp)]
        if hits:
            touched.append(flow.id)
            for _, label in hits:
                touched_steps[label] = touched_steps.get(label, 0) + 1
        elif all(not why for _, why, _ in entries):
            untouched.append(flow.id)
        else:
            unknown.append(flow.id)
            for _, why, _ in entries:
                if why:
                    k = why.split(":", 1)[0]
                    unknown_why[k] = unknown_why.get(k, 0) + 1
    return touched, untouched, unknown, touched_steps, unknown_why


def analyze(run) -> dict:
    """The blast-radius estimate of a run (JSON-able, stored as `run.blast`)."""
    flows, steps, flow_steps, universe = _prepare(run)
    flow_heat = {h["flow_id"]: h for h in ((run.production_heat or {}).get("flows") or [])
                 if h.get("confidence") in ("high", "medium") and h.get("count") is not None}

    reasons: dict[str, int] = {}
    for _, why, _ in steps.values():
        if why:
            key = why.split(":", 1)[0]
            reasons[key] = reasons.get(key, 0) + 1

    components = []
    for comp in universe:
        touched, untouched, unknown, touched_steps, unknown_why = _classify(comp, flows, flow_steps)
        routes = {}
        for fid in touched:
            h = flow_heat.get(fid)
            if h:
                method = "GET" if h["call"].startswith("page ") else h["call"].split(" ", 1)[0]
                routes[(method, h["route"])] = h["count"]              # a route shared by flows counts once
        components.append({
            "id": comp, "kind": _kind(comp), "coarse": _is_coarse(comp),
            "touched": touched[:MAX_FLOWS_LISTED], "touched_total": len(touched),
            "unknown": unknown[:MAX_FLOWS_LISTED], "unknown_total": len(unknown),
            "untouched_total": len(untouched), "untouched": untouched[:MAX_FLOWS_LISTED],
            "unknown_because": dict(sorted(unknown_why.items(), key=lambda kv: -kv[1])),
            "steps": sorted(touched_steps, key=lambda s: (-touched_steps[s], s))[:10],
            "weight": sum(routes.values()) if routes else None,
            "weighted_flows": sum(1 for fid in touched if fid in flow_heat),
            "ubiquitous": len(flows) >= UBIQUITOUS_MIN_FLOWS and len(touched) / len(flows) >= UBIQUITOUS_SHARE,
        })
    components.sort(key=lambda c: (c["weight"] is None, -(c["weight"] or 0), -c["touched_total"], c["id"]))
    for i, c in enumerate(components, 1):
        c["rank"] = i if c["weight"] is not None else None
    legacy = sum(1 for flow in flows for t in flow.transitions
                 if t.backend_footprint and is_legacy_footprint(t.backend_footprint))
    return {
        "format": FORMAT, "flows": len(flows), "steps": len(steps), "legacy_footprints": legacy,
        "steps_reliable": sum(1 for _, why, _ in steps.values() if not why),
        "steps_unreliable_because": dict(sorted(reasons.items(), key=lambda kv: -kv[1])),
        "heat": bool(run.production_heat), "components": components,
    }


def structure_hash(run) -> str:
    """A fingerprint of the STRUCTURE of a run: its flows and their steps, and the run id. Not of
    anything later passes add to flows.json (footprints, heat, blast): those rewrite the file
    without changing what a rerun replays, and must not make a control and a fault run look like
    they were made from different references."""
    flows = []
    for f in run.flows:
        flows.append([f.id, f.persona, f.status.value, [
            [t.from_fp, t.to_fp, t.action_norm_signature, t.action_label, t.replay_meta, t.outcome]
            for t in f.transitions]])
    flows.sort(key=lambda x: str(x[0]))
    flows = run.masked(flows)          # as written: a run read back without its values has the same structure
    payload = json.dumps({"run_id": run.run_id or "", "flows": flows}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _in_order(ids) -> list:
    """Flow ids in their natural order (numbers as numbers), whatever order they came in."""
    try:
        return sorted(ids)
    except TypeError:
        return sorted(ids, key=str)


def flow_set(run, component: str, negatives: int = DEFAULT_NEGATIVES, seed: int = 0) -> dict:
    """The flows an experiment on `component` replays: every flow that touches it, every flow whose
    reading cannot say (unknown), and a seeded sample of `negatives` flows read completely as not
    touching it. Drawn once, here, and written to blast.json, so a control run and a fault run
    replay exactly the same set."""
    if negatives < 0:
        raise BlastError("--negatives must be 0 or more")
    flows, _, flow_steps, universe = _prepare(run)
    if component not in universe:
        names = ", ".join(universe[:12])
        raise BlastError(f"no component {component!r} in this run's footprints (known: {names}"
                         + (" ..." if len(universe) > 12 else "") + ")")
    touched, untouched, unknown, _, _ = _classify(component, flows, flow_steps)
    pool = _in_order(untouched)
    chosen = random.Random(seed).sample(pool, min(negatives, len(pool)))
    chosen = _in_order(chosen)
    out = {
        "component": component, "touched": touched, "unknown": unknown,
        "negatives": {"requested": negatives, "seed": seed, "available": len(pool), "flows": chosen},
        "reference": {"run_id": run.run_id or "", "structure_sha256": structure_hash(run)},
    }
    if len(pool) < negatives:
        out["negatives"]["note"] = (f"only {len(pool)} flow(s) were read completely as not touching {component}; "
                                    "all of them are used")
    return out


def component_detail(blast: dict, component: str) -> dict:
    """One component's record, or a BlastError naming what exists."""
    for c in blast["components"]:
        if c["id"] == component:
            return c
    names = ", ".join(c["id"] for c in blast["components"][:12])
    unread = blast["steps"] - blast["steps_reliable"]
    raise BlastError(f"no component {component!r} in this run's footprints (known: {names}"
                     + (" ..." if len(blast["components"]) > 12 else "") + ")"
                     + (f"; {unread} of {blast['steps']} steps were not read completely, so a component only "
                        "they reach would be missing too" if unread else ""))
