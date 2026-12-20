"""What can break if one component fails: a PREDICTION from the dependency graph, never a result.

The graph is only what the map already holds (`map_views.edges_of`): service to service calls, service to database and
service to queue lines, queue to consumer lines. Nothing is counted here and nothing is measured; the word is "can".

Direction rule. A line `A -> B` says A depends on B (A calls B, uses it, publishes to it). If B fails, every A with a line
to B can be affected, and so can everything that depends on A, and so on up the chain (a walk against the arrows).

Asynchronous rule. A queue decouples. The line `queue -> consumer` is drawn in the direction the messages travel, but the
consumer depends on the queue, never the queue on the consumer. So: a failed consumer affects nobody through the queue
(the messages wait); a failed queue affects its producers (their publishes fail) and its consumers (they lose input).

Cycles. A breadth-first walk with a visited set: a component is listed once, at its shortest distance. A component that
the failed one itself depends on, directly or not, is also marked: it is on a cycle with it.

Steps. A step's footprint is what the requests of that step passed through, so a step can break when its footprint holds
the failed component (a chain of dependents inside the same trace is in the footprint by construction). A step whose
footprint holds only a dependent of the failed component is NOT marked: the entry service depends, through a chain, on
nearly everything, and marking every step for every failure would say nothing. Five states, never two:
  can      the footprint has the failed component;
  page     "via page data": the step's own footprint does not hold it, but a call of the step's page does (a call that
           other steps on the same page recorded as the page's own, e.g. the header's cart read, and whose footprint
           holds the failed component). Only what the runs recorded: a page read that no step recorded is not known;
  absent   the footprint was read and the component is not in it (the same evidence rule as `blast`);
  none     no backend request was seen in the step (a click served from the page's cache);
  unread   the footprint was not read, not found or partial (nothing can be said).
A route can break when any of its steps can; it is said to keep clear of the failure only when every step is `absent` or
`none`; when a step is `unread` and none can break, it says it cannot tell.
"""
from __future__ import annotations

from collections import defaultdict

CAN, PAGE, ABSENT, NONE, UNREAD = "can", "page", "absent", "none", "unread"
STEP_WORDS = {
    CAN: "can break: its footprint holds the failed component",
    PAGE: "can break via page data: a call of its page leads to the failed component (its own footprint does not hold it)",
    ABSENT: "not in its footprint: the footprint was read and the failed component is not in it",
    NONE: "made no backend requests: counts as not affected",
    UNREAD: "footprint not read (cannot tell)",
}
LEVEL_WORDS = {1: "directly", 2: "one hop further", 3: "two or more hops further"}
LEVEL_TAG = {1: "direct", 2: "+1", 3: "+2…"}                      # the corner tag of a box
FAULT_WORD = {"broken": "broken", "degraded": "degraded", "backend_only": "quiet failure", "not_reached": "not reached",
              "unknown": "could not be judged", "no_change": "no change", "consistent": "consistent"}
CHANGED = ("broken", "degraded", "backend_only")          # "not_reached" is not one of them: see `compare`
UNCHANGED = ("no_change", "consistent")
# the order of the verdicts, worst first (the same as the map's own)
STATES = ("broken", "degraded", "backend_only", "not_reached", "unknown", "no_change", "consistent")


def _short(c: str) -> str:
    return c.split(":", 1)[-1]


def needs(edges) -> dict:
    """{component: the components it depends on} from lines (a, b, kind): the direction and asynchronous rules."""
    out: dict = defaultdict(set)
    for a, b, kind in edges:
        if a == b:
            continue
        if kind == "consume":
            out[b].add(a)               # queue -> consumer: the consumer depends on the queue
        else:
            out[a].add(b)               # call, store: the caller depends on what it calls / uses / publishes to
    return out


def dependents(edges, failed: str) -> dict:
    """{component: {"hop": n, "via": [the components one hop nearer to the failed one it depends on]}} for everything
    that can be affected if `failed` fails. The failed component is never in it."""
    dep = needs(edges)
    rev: dict = defaultdict(set)
    for a, bs in dep.items():
        for b in bs:
            rev[b].add(a)
    hop = {failed: 0}
    frontier = [failed]
    while frontier:
        nxt = []
        for u in sorted(frontier):
            for a in sorted(rev[u]):
                if a not in hop:
                    hop[a] = hop[u] + 1
                    nxt.append(a)
        frontier = nxt
    return {c: {"hop": h, "via": sorted(v for v in dep[c] if hop.get(v) == h - 1)} for c, h in hop.items() if c != failed}


def on_cycle(edges, failed: str, levels: dict) -> list:
    """The dependents that the failed component itself depends on (directly or not): a cycle runs through both."""
    dep = needs(edges)
    seen, todo = set(), [failed]
    while todo:
        u = todo.pop()
        for v in dep[u]:
            if v not in seen:
                seen.add(v)
                todo.append(v)
    return sorted(c for c in levels if c in seen)


def chain_edges(edges, failed: str, levels: dict) -> list:
    """The lines (as drawn: [a, b]) that carry the failure one hop: from a dependent to what it depends on one hop nearer."""
    near = {failed: 0, **{c: v["hop"] for c, v in levels.items()}}
    out = []
    for a, b, kind in edges:
        d, s = (b, a) if kind == "consume" else (a, b)            # d depends on s
        if d in levels and near.get(s) == near[d] - 1:
            out.append([a, b])
    return sorted(out)


def page_data(data: dict) -> dict:
    """{page: {call: components}}: the calls the steps of a page recorded as the page's own (not one step's), each with
    the components its own footprint held. Only what the runs recorded."""
    out: dict = {}
    for s in data["steps"]:
        split = s.get("split") or {}
        for call in s.get("page_calls") or []:
            if split.get(call):
                out.setdefault(s.get("page"), {}).setdefault(call, set()).update(split[call])
    return out


def step_state(step: dict, failed: str, pages: dict | None = None) -> str:
    """can / page / absent / none / unread for one step of the map (its `components` set, its reading `status`, and
    the calls recorded for its page)."""
    if failed in step["components"]:
        return CAN
    status = step["status"]
    if status == "no_requests":
        return NONE                                             # the click made no backend request: nothing of the page's is its own
    if pages and any(failed in comps for comps in pages.get(step.get("page"), {}).values()):
        return PAGE
    if status == "observed":
        return ABSENT
    return UNREAD                                               # partial, not read, not found, untraced, unrecorded, not run


def _path(failed: str, levels: dict, comps: set, skip: set) -> list:
    """The chain of dependents along one real request path: the components of `comps` (what that call's trace passed
    through), from the topmost dependent that is not "used by every page" down to the failed component."""
    inside = [c for c in comps if c in levels and c not in skip]
    if not inside:
        return [failed]
    top = max(inside, key=lambda c: (levels[c]["hop"], c))
    chain = [top]
    while chain[-1] != failed:
        nearer = levels[chain[-1]]["via"] if chain[-1] in levels else []
        here = sorted(v for v in nearer if v in comps) or sorted(nearer)
        if not here:
            break
        chain.append(here[0])
    return chain if chain[-1] == failed else chain + [failed]


def _step_chain(step: dict, failed: str, levels: dict, skip: set, pages: dict) -> str:
    """In words, along the real request path: "via product-catalog → postgresql (GET /api/products/{id})". For a step that
    reaches the component through its page's data, "via page data" and the call."""
    own = [(call, comps) for call, comps in sorted((step.get("split") or {}).items()) if failed in comps]
    page = [] if own or failed in step["components"] else [(call, comps) for call, comps in sorted(pages.get(step.get("page"), {}).items()) if failed in comps]
    calls = own or page
    seen: dict = {}
    for call, comps in calls:
        seen.setdefault(tuple(_path(failed, levels, comps, skip)), []).append(call)
    if not calls:                                            # no per-call footprint: the whole footprint of the step
        seen[tuple(_path(failed, levels, step["components"], skip))] = []
    parts = []
    for path, cs in list(seen.items())[:3]:
        parts.append(" → ".join(_short(c) for c in path) + (f" ({', '.join(cs)})" if cs else ""))
    head = "via page data: " if page else "via "
    return head + "; ".join(parts) + "."


def route_state(codes: list) -> str:
    """can / none / unread for a route from the states of its steps (see the module text)."""
    if CAN in codes or PAGE in codes:
        return CAN
    return UNREAD if UNREAD in codes else NONE


def words(failed: str, levels: dict) -> str:
    """The levels in words first: "can be affected: directly: a, b; one hop further, via b: c; ..."."""
    if not levels:
        return f"If {_short(failed)} fails, no other component can be affected: nothing in the graph depends on it."
    parts = []
    for h in (1, 2, 3):
        names = sorted((c for c, v in levels.items() if min(v["hop"], 3) == h), key=lambda c: (levels[c]["hop"], c))
        if not names:
            continue
        if h == 1:
            parts.append(f"{LEVEL_WORDS[1]}: " + ", ".join(_short(c) for c in names))
        elif h == 2:
            via = sorted({_short(v) for c in names for v in levels[c]["via"]})
            parts.append(f"{LEVEL_WORDS[2]}, via {', '.join(via)}: " + ", ".join(_short(c) for c in names))
        else:                                                    # each one says through whom: they are not at one distance
            parts.append(f"{LEVEL_WORDS[3]}: " + ", ".join(f"{_short(c)} (via {', '.join(_short(v) for v in levels[c]['via'])})" for c in names))
    return f"If {_short(failed)} fails, these can be affected, {'; '.join(parts)}."


def _plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def predict(data: dict, edges, failed: str, every_step_note: bool = False) -> dict:
    """The whole prediction for one failed component (plain data: it goes into the page as it is)."""
    edges = sorted(edges)
    levels = dependents(edges, failed)
    cycle = on_cycle(edges, failed, levels)
    pages = page_data(data)
    steps = {s["id"]: step_state(s, failed, pages) for s in data["steps"]}
    skip = {c for tier in (data.get("critical") or {}).values() for c in tier}
    by_id = {s["id"]: s for s in data["steps"]}
    routes = {}
    for r in data["routes"]:
        codes = [steps[sid] for sid in r["steps"]]
        routes[r["id"]] = [route_state(codes), sum(1 for c in codes if c in (CAN, PAGE)), len(codes),
                           sum(1 for c in codes if c == UNREAD), sum(1 for c in codes if c == PAGE)]
    n_steps = sum(1 for c in steps.values() if c in (CAN, PAGE))
    n_page = sum(1 for c in steps.values() if c == PAGE)
    n_routes = sum(1 for v in routes.values() if v[0] == CAN)
    n_services = sum(1 for c in levels if c.startswith("service:"))        # databases and queues depend on nobody: only services are dependents
    find = f"If {_short(failed)} fails: {_plural(n_services, 'service')}, {_plural(n_steps, 'step')}{f' ({n_page} via page data)' if n_page else ''}, {_plural(n_routes, 'route')} can be affected."
    deps = sorted(needs(edges)[failed] - set(levels) - {failed})
    explain = f"Can be affected: those who call {_short(failed)}, directly or through others."
    if deps:
        explain += f" {_short(failed)}'s own dependencies ({', '.join(_short(d) for d in deps)}) are not affected: {_short(failed)} depends on them, not the other way round."
    entry = any(failed in tier for tier in (data.get("critical") or {}).values())
    return {
        "failed": failed, "levels": {c: [v["hop"], v["via"]] for c, v in sorted(levels.items())},
        "cycle": cycle, "chain": chain_edges(edges, failed, levels), "steps": steps, "routes": routes,
        "step_chain": {sid: t for sid, t in ((s["id"], _step_chain(s, failed, levels, skip, pages)) for s in data["steps"] if steps[s["id"]] in (CAN, PAGE)) if t},
        "words": words(failed, levels), "find": find, "deps": deps, "explain": explain, "every": entry,
        "counts": {"services": n_services, "steps": n_steps, "page": n_page, "routes": n_routes},
    }


def predict_all(data: dict, edges, components) -> dict:
    return {c: predict(data, edges, c) for c in components}


# ---------------------------------------------------------------------------------------------- prediction against tests
def _route_verdict(states: list) -> str | None:
    """A route's verdict in one experiment: the worst of its steps' (None: none of its steps was judged)."""
    seen = [s for s in states if s is not None]
    return min(seen, key=STATES.index) if seen else None


def compare(data: dict, pred: dict, experiment: dict) -> dict:
    """The prediction of one failed component against one fault experiment of it, in four sets for steps and for routes:
      confirmed         predicted, and the test says broken / degraded / quiet failure / not reached
      not_affected      predicted, and the test says no change or consistent (a fallback, cache or retry may be why: the
                        reason is not known from the data and is not guessed)
      not_predicted     the test shows an effect the prediction did not name (a gap in the graph or in the footprints)
      not_testable      predicted, but the test could not judge the step, or did not run it
      not_reached       the flow stopped at an earlier step that broke, so this step never ran: it neither confirms nor
                        refutes a prediction (its own cause is the earlier step), and is listed apart, predicted or not
    """
    states = experiment["states"]
    by_id = {s["id"]: s for s in data["steps"]}
    out = {"component": pred["failed"], "name": experiment["name"], "dates": experiment["dates"], "kind": experiment["kind"],
           "steps": {"confirmed": [], "not_affected": [], "not_predicted": [], "not_testable": [], "not_reached": []},
           "routes": {"confirmed": [], "not_affected": [], "not_predicted": [], "not_testable": []}}
    for sid in by_id:
        can = pred["steps"][sid] in (CAN, PAGE)
        st = states.get(sid)
        if st == "not_reached":
            out["steps"]["not_reached"].append(sid)
        elif st in CHANGED:
            out["steps"]["confirmed" if can else "not_predicted"].append(sid)
        elif can:
            out["steps"]["not_affected" if st in UNCHANGED else "not_testable"].append(sid)
    for r in data["routes"]:
        can = pred["routes"][r["id"]][0] == CAN
        verdict = _route_verdict([None if states.get(sid) == "not_reached" else states.get(sid) for sid in r["steps"]])
        if verdict in CHANGED:
            out["routes"]["confirmed" if can else "not_predicted"].append(r["id"])
        elif can:
            out["routes"]["not_affected" if verdict in UNCHANGED else "not_testable"].append(r["id"])
    out["route_verdict"] = {r["id"]: _route_verdict([None if states.get(sid) == "not_reached" else states.get(sid) for sid in r["steps"]])
                            for r in data["routes"]}
    tested = [states[sid] for sid in by_id if sid in states]
    out["tested"] = {k: sum(1 for s in tested if s == k) for k in STATES if any(s == k for s in tested)}
    return out


def tested_line(cmp: dict) -> str:
    """Key finding when a failed component was also tested: "Tested on <date>: X broken, Y degraded, Z not affected"."""
    t = cmp["tested"]
    bits = [f"{t[k]} {FAULT_WORD[k]}" for k in ("broken", "degraded", "backend_only", "not_reached") if k in t]
    bits.append(f"{t.get('no_change', 0) + t.get('consistent', 0)} not affected")
    if t.get("unknown"):
        bits.append(f"{t['unknown']} could not be judged")
    return f"Tested on {', '.join(cmp['dates'])} ({cmp['name']} {cmp['kind'] or 'fault'}), steps: " + ", ".join(bits) + "."
