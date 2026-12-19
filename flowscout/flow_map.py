"""`flowscout map`: one self-contained HTML page that draws what FlowScout already knows, so an operator can answer
without help: which application this is, which paths users take most, what breaks when a component fails, and which
steps have no data and why.

Columns, left to right: UI steps (by page) -> services -> databases and queues. A line step -> service means the step
TOUCHES the service (the footprint is a set of what a request passed through, not who called whom); a line
service -> database / queue means a span of that service touched it (read from the span's own service, no parent span
needed). Footprints read before those pairs existed fall back to step -> store lines, drawn dotted.

Layers over it, each from data produced elsewhere and only READ here:

  heat    `RunResult.production_heat` (or a heat file matched in memory). Only an OBSERVED step whose own call is in
          the file has a number: "called N times in M min", and a fill. A page read is listed once (panel, tooltip) as
          "used by N steps".
  blast   per run, which flows touch a component (tooltip).
  verify  one or more `verify.json`: a fault experiment. The tested component gets a marker with the kind and date of
          the fault; a step is coloured by the evidence ON THAT STEP (never by its flow's verdict), and a route says
          which of its steps broke.

On top, "key findings": a few sentences generated from the above that say no more than the data does.

Routes: a flow is an ordered list of steps; a route is that list in words ("Home → Cart icon → Go to Shopping
Cart"). Routes of all runs are one set (the same sequence of steps found twice is one route); the flows of a handoff
scenario are one route (the session passes from one to the next); a route that is the beginning of a longer one is
folded into it ("also ends here"). A route carries NO number: how often a whole route is taken is not known (a traffic
file counts calls). Order: routes a fault test affected, then routes that change something, then the rest by name.

Honesty on the page itself: a step is grey for one of three reasons, said in words on the step: "partial" (a request
had not finished: dashed lines), "no data" (the click sent no request to the backend) and "not traced / not read". An
absent line never reads as "this step uses no service". Components every observed step touches are CRITICAL
candidates ("used by every page"), drawn without lines from the steps: with `by_call` they split into "entry" (on the
path of at least two thirds of the steps' named requests) and "business" (reached through the page's own calls);
without it they stay one group. Browser telemetry is not a component and is not drawn. When a call's trace was kept apart (`by_call`), lines from the step's own calls are solid and lines that only
come from calls shared with other steps or from the page's own work are pale.

Nothing here feeds identity, fingerprints, dedup or change detection. No network, no JavaScript library, no
timestamp of its own: the same input gives the same bytes. Labels of steps are shortened; no query string, request
body, response body or local path is ever on the page.
"""
from __future__ import annotations

import html
import json
import re
from datetime import timezone
from pathlib import Path

from . import blast as blast_mod
from . import urlscrub
from . import heat as heat_mod
from . import map_load
from .models import RunResult
from .otel import call_key

LABEL_MAX = 44
ENTRY_MIN_STEPS = 5                      # a component is "used by every page" only when at least this many steps were observed
ENTRY_SHARE = 2 / 3                      # an every-page service is "entry" when on the path of this share of the named requests
IMPACT_ORDER = ("broken", "degraded", "backend_only")
_VERDICT_RANK = {"confirmed": 0, "unexpected": 1, "discovered": 2, "silent": 3, "no_effect": 4, "consistent": 5, "unknown": 6}
# how good a step's reading is; the best reading of a step seen twice is the one drawn
_STATUS_RANK = {"observed": 5, "partial": 4, "not_found": 3, "not_read": 2, "untraced": 2, "no_requests": 1, "unrecorded": 1, "not_run": 0}
STATUS_TEXT = {
    "observed": "",
    "partial": "partial: a request had not finished",
    "no_requests": "no data: no backend requests in this step",
    "untraced": "requests made, not traced",
    "unrecorded": "calls not recorded",
    "not_read": "trace not read",
    "not_found": "trace not found in the backend",
    "not_run": "step did not run",
}
ROUTES_NOTE = "how often a whole route is taken is unknown (needs session data: `flowscout traffic --kinds sessions --routes-from`)"
ORDER_RULE = ("Routes a fault test affected come first (broken, degraded, quiet failure), then routes that change "
              "something (cart, order), then the rest, alphabetically.")
FAULT_NOTE = "Fault markers are past experiments with a date, not the live state of the system."
# a step's state in a fault experiment, worst first
STATES = ("broken", "degraded", "backend_only", "not_reached", "unknown", "no_change", "consistent")
CHANGED = STATES[:4]
STATE_WORD = {
    "broken": "broke",
    "degraded": "degraded",
    "backend_only": "quiet failure: backend only",
    "not_reached": "not reached after the failure",
    "unknown": "could not be judged",
    "no_change": "no change",
    "consistent": "consistent (not expected to change)",
}
KIND_DID = {"stopped": "stopped", "errors": "returned errors", "latency": "slowed down", "other": "faulted",
            "": "broken in a test (type not recorded)"}
KIND_MARK = {"stopped": "stopped", "errors": "returned errors", "latency": "slowed down", "other": "other fault",
             "": "type not recorded"}
NO_DATA_LINES = ("this click sent no request to the backend;", "the page was shown from the app's cache or without new data")
NO_DATA_LONG = " ".join(NO_DATA_LINES)
LAYER_NOTES = (
    "A line from a step to a service means the step TOUCHES it: the footprint is what the requests of that step "
    "passed through, not who called whom. Lines from a service to a database or queue come from that service's own "
    "spans; footprints read before this existed show step-to-store lines (dotted).",
    "@calls",                       # replaced by _layer_notes: what the service-to-service lines are, or why there are none
    "A step's number is the production count of its own call, only for observed steps. A step's own call is one that changes "
    "something (POST, PUT, PATCH, DELETE) or reads one object (its route has a parameter). Every other read (a header "
    "cart, recommendations, a list) is the page's work and gives no step a number; no number is not 'unused'. Among "
    "a step's own calls, one the traffic file has is preferred.",
    "A step's number counts ALL calls of that route, from every step and every visitor: steps that make the same call "
    "carry the same number, which is not any one step's share.",
    "The rule for a step's own call can be wrong: a read with a parameter that every page makes (/api/users/{id}, "
    "/{locale}/menu) is taken for the step's own. A GraphQL operation counts as a step's own only when one step makes it, "
    "and its number is of the whole GraphQL route, all operations together.",
    "How often users took a route is not known: that needs session data (not available), a traffic file counts calls.",
    FAULT_NOTE,
    "Consumers of a queue (e.g. Kafka `accounting`, `fraud-detection`) run in separate traces and are not in the "
    "footprint: a fault of a consumer cannot show here.",
    "'Used by every page' means the footprint of every observed step contains the component. It is a candidate for a "
    "single point of failure, not a proof: only a fault experiment shows what breaks.",
    "Browser telemetry (the page's own tracing SDK) exists in the data and is not a backend component: it is not drawn.",
    "A grey step has no complete footprint: its lack of lines proves nothing about what the backend did.",
)

ROW, ROW_TALL, LINE = 30, 58, 15
LOAD_LINE, BAR, BAR_MIN = 12, 6, 3          # the words and the bar of a component's load
GAP, MARK = 20, 32                        # between component boxes; the two lines of a fault test inside one
STEP_X, STEP_W = 34, 470                  # the 34 px on the left are for the route numbers
ENTRY_X, SVC_X, SVC_W = 580, 580, 210
STORE_X, STORE_W = 900, 230
WIDTH = 1140


CALLS_NOTE = ("Lines from a service to a service (an arrow at the callee) are the calls the traffic file counted: client spans by "
              "caller and target over the period, with the file's own counts. A caller that is not a service of the file (a browser, "
              "a load generator) is named in words on the service it calls, and is not drawn. Calls that could not be attributed to "
              "a service are not drawn; the Key findings say how many.")
NO_CALLS_NOTE = ("Service-to-service calls are not drawn: they come from the caller pairs of a traffic file, and "
                 "{why}.")


def _layer_notes(data: dict) -> list[str]:
    load = data.get("load")
    if load and load.get("calls") is not None:
        calls = CALLS_NOTE
        if load.get("calls_not_drawn"):
            calls += f" {len(load['calls_not_drawn'])} counted pair(s) could not be drawn (see the traffic file)."
    else:
        calls = NO_CALLS_NOTE.format(why="the traffic file has no caller pairs" if load else "no traffic file was given")
    return [calls if n == "@calls" else n for n in LAYER_NOTES]


class MapError(ValueError):
    """The inputs cannot be drawn."""


def _short(text: str, n: int = LABEL_MAX) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[:n - 1] + "…"


def load_run(path) -> RunResult:
    try:
        return RunResult.from_json(json.loads((Path(path) / "flows.json").read_text(encoding="utf-8")))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise MapError(f"cannot read {Path(path).name}/flows.json: {exc!r}") from exc


# ------------------------------------------------------------------------------------------------ names
def _title_prefix(run_list) -> str:
    """The part of the page titles every (or most) pages share: 'Otel Demo - Home', 'Otel Demo - Cart' -> 'Otel Demo'."""
    heads = {}
    for _, run, _ in run_list:
        for node in run.states.values():
            title = (node.title or "").strip()
            if title:
                head = title.split(" - ")[0].strip() if " - " in title else ""
                if head:
                    heads[head] = heads.get(head, 0) + 1
    if not heads:
        return ""
    best = max(sorted(heads), key=lambda h: heads[h])
    return best if heads[best] >= 2 else ""


def app_name(run_list, explicit: str = "") -> str:
    """The application's name for a human: given by the operator, else what the pages' titles share, else the
    host of the start URL. The project name is for the machine and is never preferred."""
    if explicit.strip():
        return explicit.strip()
    prefix = _title_prefix(run_list)
    if prefix:
        return prefix
    start = run_list[0][1].start_url or ""
    host = start.split("//", 1)[-1].split("/", 1)[0]
    return host or run_list[0][1].project


def default_label(run) -> str:
    handoff = (run.config or {}).get("handoff")
    if handoff:
        actions = [str(s.get("action", "")).strip() for s in handoff.get("steps", []) if isinstance(s, dict) and s.get("action")]
        return "scenario: " + " → ".join(actions) if actions else "scenario"
    return "autonomous crawl"


# ------------------------------------------------------------------------------------------------ the data model
def _status(t, seen, why: str) -> str:
    if not why:
        return "observed"
    if why.startswith("not executed"):
        return "not_run"
    if why.startswith("no trace ids"):
        calls = getattr(t, "api_calls", None)
        return "unrecorded" if calls is None else ("no_requests" if calls == [] else "untraced")
    if why == "footprint not read":
        return "not_read"
    if why == "no trace found":
        return "not_found"
    return "partial"                                       # a request had not finished / a partial reading


def _choice_key(t, page: str):
    """Steps that pick an option of one control on one page are one group (`select` + its name); None for the rest."""
    if not getattr(t, "is_choice", False):
        return None
    try:
        meta = json.loads(t.replay_meta or "{}")
    except ValueError:
        return None
    name = meta.get("selectName") or meta.get("className") or ""
    return (page, meta.get("tag", ""), meta.get("type", ""), name) if name or meta.get("tag") else None


def _group_label(key, count: int) -> str:
    name = key[3]
    base = {"select-option": "Select", "radio": "Choose", "checkbox": "Toggle"}.get(key[2], "Choose")
    pretty = name.split("-")[0] if name and "__" in name else name
    return f"{base} {pretty or 'option'} ({count} options)"


def _heat_rows(run) -> dict:
    return {(row["label"], fid): row for row in ((run.production_heat or {}).get("steps") or []) for fid in row.get("flows", [])}


def build(runs, verifies=(), heat_file=None, name: str = "") -> dict:
    """The whole picture as plain data (what the page is drawn from, and what the tests read).
    `runs`: [(label, RunResult, source directory)]; the directory is only used to match a verify file to its run."""
    if not runs:
        raise MapError("no run given")
    heat_data = heat_mod.load_heat_file(heat_file) if heat_file is not None else None
    steps: dict[tuple, dict] = {}
    order: list[tuple] = []
    pages: list[str] = []
    shared_calls: dict[str, dict] = {}
    calls_map: dict[str, dict] = {}               # "METHOD path" -> the route of the traffic file it matches
    blast_per_run, heat_per_run = {}, {}
    raw_routes: list[dict] = []                    # one per flow (crawler) / per scenario (all its flows)
    flow_steps: dict[tuple, list] = {}             # (run label, flow id) -> its step keys, in order
    blocked_flows = 0
    for label, run, _ in runs:
        if heat_data is not None:                  # a file given for this map wins over what the run stored
            run.production_heat = heat_mod.analyze(run, heat_data)
        heat_per_run[label] = run.production_heat or None
        try:
            blast_per_run[label] = run.blast or blast_mod.analyze(run)
        except blast_mod.BlastError:
            blast_per_run[label] = None
        index = _heat_rows(run)
        ph = run.production_heat or {}
        calls_map.update(ph.get("calls") or {})
        for e in ph.get("shared_calls") or []:
            of = e.get("of") or e["call"]
            shared_calls.setdefault(of, {"call": of, "count": e["count"], "shared_by": e["shared_by"], "steps": set(),
                                         "route": e.get("route", "")})["steps"] |= set(e.get("steps", []))
        is_scenario = bool((run.config or {}).get("handoff"))
        scenario = {"keys": [], "flows": []}
        blocked_flows += sum(1 for f in run.flows if f.status.value == "blocked")
        for flow in run.flows:
            if flow.status.value != "unique" or not flow.transitions:
                continue
            keys = []
            toggles = []                             # positions of the steps that only go back to a state of this flow
            before = set()
            for t in flow.transitions:
                node = run.states.get(t.from_fp)
                page = node.url_pattern if node else "(entry: direct URL)"
                back = run.states.get(t.to_fp) if t.to_fp else None
                if t.outcome == "revisit" and t.to_fp in before and back is not None and node is not None \
                        and back.url_pattern == node.url_pattern:
                    toggles.append(len(keys))
                before.add(t.from_fp)
                if page not in pages:
                    pages.append(page)
                key = (page, t.action_norm_signature)
                keys.append(key)
                flow_steps.setdefault((label, flow.id), []).append(key)
                seen, why = blast_mod.classify_step(t)
                status = _status(t, seen, why)
                fp = t.backend_footprint or {}
                if key not in steps:
                    order.append(key)
                    steps[key] = {"page": page, "label": _short(t.action_label), "full_label": t.action_label,
                                  "components": set(), "pairs": None, "split": None, "calls": set(), "status": status,
                                  "flows": {}, "heat": None, "page_calls": [], "own_unmatched": [], "own_action": False, "carries": set(), "requests": [],
                                  "choice": _choice_key(t, page)}
                st = steps[key]
                if _STATUS_RANK[status] > _STATUS_RANK[st["status"]]:
                    st["status"] = status
                ids = st["flows"].setdefault(label, [])
                if flow.id not in ids:
                    ids.append(flow.id)
                st["components"] |= seen
                for c in getattr(t, "api_calls", None) or []:
                    if isinstance(c, dict) and c.get("path"):
                        st["calls"].add(call_key(c))
                        if c.get("carries_choice") is True:             # the run says a query value of it is the option the step chose
                            st["carries"].add(call_key(c))
                pairs = blast_mod.footprint_pairs(fp) if fp else None
                if pairs is not None:
                    st["pairs"] = (st["pairs"] or set()) | pairs
                by_call = fp.get("by_call") if fp else None
                if by_call:
                    st["split"] = st["split"] or {}
                    for call, piece in by_call["calls"].items():
                        st["split"].setdefault(call, set()).update(blast_mod.footprint_components(piece))
                    st["split"].setdefault("(page)", set()).update(blast_mod.footprint_components(by_call.get("unattributed") or {}))
                row = index.get((t.action_label, flow.id))
                if row is not None and st["heat"] is None:
                    st["heat"] = {k: row.get(k) for k in ("call", "count", "confidence", "route", "shared_by")}
                    st["heat"]["of"] = row.get("of") or row.get("call")      # what the count counts
            if is_scenario:                          # the flows of a handoff scenario are one journey, in order
                scenario["toggles"] = scenario.get("toggles", []) + [len(scenario["keys"]) + i for i in toggles]
                scenario["keys"] += keys
                scenario["flows"].append(flow.id)
            else:
                raw_routes.append({"label": label, "kind": "crawler", "flows": [flow.id], "keys": keys, "toggles": toggles})
        if scenario["keys"]:
            raw_routes.append({"label": label, "kind": "scenario", "flows": scenario["flows"], "keys": scenario["keys"],
                               "toggles": scenario.get("toggles", [])})

    ordered = sorted(order, key=lambda k: (pages.index(k[0]), order.index(k)))
    for n, key in enumerate(ordered):
        steps[key]["id"] = f"s{n}"
    step_list = [steps[k] for k in ordered]

    # Calls are counted over the steps of the whole map, all runs together, by the route they match: two ids of one
    # object are one call.
    def identity(call: str) -> str:
        method, _, rest = call.partition(" ")
        hit = calls_map.get(f"{method} {rest.split(' ')[0]}")
        return f"{method} {hit['route']}" if hit else call

    users: dict[str, int] = {}
    for st in step_list:
        for c in {identity(c) for c in st["calls"]}:
            users[c] = users.get(c, 0) + 1
    for st in step_list:
        if st["status"] != "observed":               # a step that was not observed never carries heat
            st["heat"] = None
            continue
        if st["heat"] is not None and st["heat"].get("confidence") not in ("high", "medium"):
            st["heat"] = None                        # shared / page / low / none: no step-specific match
        for c in st["calls"]:
            method, _, rest = c.partition(" ")
            hit = calls_map.get(f"{method} {rest.split(' ')[0]}")
            st["own_action"] |= heat_mod.is_own(method, hit["route"] if hit else rest.split(" ")[0])
        st["requests"] = []                         # the step's requests by path template, for its panel
        for c in sorted(st["calls"]):
            method, _, rest = c.partition(" ")
            hit = calls_map.get(f"{method} {rest.split(' ')[0]}")
            of = identity(c)
            st["requests"].append({"call": _no_query(of), "count": hit["count"] if hit else None, "carries": c in st["carries"],
                                   "own": heat_mod.is_own(method, hit["route"] if hit else rest.split(" ")[0]),
                                   "shared_by": users.get(of, 1), "number": bool(st["heat"] and st["heat"].get("of") == of)})
        if not st["heat"]:
            for c in sorted(st["calls"]):
                method, _, rest = c.partition(" ")
                hit = calls_map.get(f"{method} {rest.split(' ')[0]}")
                of = identity(c)
                if calls_map and not hit and heat_mod.is_own(method, rest.split(" ")[0]):
                    st["own_unmatched"].append(of)            # its own call, which the traffic file does not have
                if of not in shared_calls:                    # not listed by the heat section itself
                    if not hit or (heat_mod.is_own(method, hit["route"]) and not (" " in rest and users[of] > 1)):
                        continue
                    shared_calls[of] = {"call": of, "count": hit["count"], "shared_by": users[of], "steps": set(),
                                        "route": hit["route"]}
                st["page_calls"].append(of)
                shared_calls[of]["steps"].add(st["label"])
    for of, e in shared_calls.items():
        e["shared_by"] = users.get(of) or e["shared_by"]
    counts = sorted({s["heat"]["count"] for s in step_list if s["heat"] and s["heat"].get("count") is not None}, reverse=True)
    for st in step_list:
        if st["heat"]:
            st["heat"]["level"] = counts.index(st["heat"]["count"]) + 1        # for the fill and the order, never shown

    comps: dict[str, dict] = {}
    for st in step_list:
        for c in st["components"]:
            comps.setdefault(c, {"id": c, "kind": c.split(":", 1)[0], "steps": set()})["steps"].add(st["id"])
        for _, store in st["pairs"] or ():
            comps.setdefault(store, {"id": store, "kind": store.split(":", 1)[0], "steps": set()})
    observed = [st for st in step_list if st["status"] == "observed" and st["components"]]
    every = set()
    if len(observed) >= ENTRY_MIN_STEPS:
        every = set.intersection(*(st["components"] for st in observed))
    tiers, shares = _tiers(every, observed, comps)
    pairs_all = sorted({p for st in step_list for p in (st["pairs"] or ())})
    # services that appear only as the service of a pair still get a node
    for service, _ in pairs_all:
        comps.setdefault(service, {"id": service, "kind": "service", "steps": set()})
    for c in comps.values():
        c["tier"] = tiers.get(c["id"], "")
        c["critical"] = c["id"] in tiers

    data = {
        "app": app_name(runs, name),
        "start_url": runs[0][1].start_url,
        "runs": [{"label": label, "project": run.project, "started_at": run.started_at, "built_by": run.built_by or {},
                  "otel_status": run.otel_status, "heat": _heat_summary(heat_per_run[label]),
                  "kind": "handoff scenario" if (run.config or {}).get("handoff") else "autonomous crawl",
                  "run_id": run.run_id,
                  "flows": sum(1 for f in run.flows if f.status.value == "unique")} for label, run, _ in runs],
        "pages": pages, "steps": step_list,
        "flow_steps": {k: [steps[x]["id"] for x in v] for k, v in flow_steps.items()},
        "components": [comps[c] for c in sorted(comps)],
        "pairs": [list(p) for p in pairs_all],
        "critical": {tier: sorted(c for c, x in tiers.items() if x == tier) for tier in ("entry", "business", "every")},
        "shares": shares, "observed_steps": len(observed),
        "shared_calls": sorted(({**e, "steps": sorted(e["steps"])} for e in shared_calls.values()),
                               key=lambda e: (-e["count"], e["call"])),
        "call_users": users,
        "same_count": {of: sum(1 for s in step_list if s["heat"] and s["heat"]["of"] == of)
                       for of in sorted({s["heat"]["of"] for s in step_list if s["heat"]})},
        "levels": len(counts),
        "blast": {label: _blast_summary(b) for label, b in blast_per_run.items()},
    }
    data["inputs"] = _inputs(data)
    data["groups"] = _groups(step_list)
    data["verify"] = _verify_layers(verifies, runs, data["flow_steps"])
    data["experiments"] = _experiments(data["verify"])
    has_heat = any(r["heat"] for r in data["runs"])
    minutes = next((m for m in (_minutes(r["heat"]) for r in data["runs"] if r["heat"]) if m), None)
    data["when"] = f"in {minutes} min" if minutes else "in the period"
    for st in step_list:
        st["number"] = _number_text(st, data["when"], has_heat)
        st["same_api"] = max(data["same_count"].get(st["heat"]["of"], 0) - 1, 0) if st["heat"] else 0
        st["what"] = _what_happened(st, data["when"])
        found = [(x["component"], x["states"][st["id"]]) for x in data["experiments"] if st["id"] in x["states"]]
        st["tests"] = sorted(found, key=lambda f: (STATES.index(f[1]), f[0]))
    data["routes"], data["route_counts"] = _routes(raw_routes, steps, step_list, runs[0][1].start_url, data, blocked_flows)
    on_routes: dict[str, int] = {}
    for r in data["routes"]:
        for sid in set(r["steps"]):
            on_routes[sid] = on_routes.get(sid, 0) + 1
    for st in step_list:
        st["routes"] = on_routes.get(st["id"], 0)
    data["no_backend_data"] = sum(1 for s in step_list if not s["components"])
    _route_sessions(data, heat_data, runs)
    data["load"] = None
    if heat_data is not None and (heat_data.components or heat_data.kinds_missing):
        minutes = map_load._minutes(heat_data.period_from, heat_data.period_to, heat_data.excluded_windows)
        data["load"] = map_load.build(heat_data.components, heat_data.kinds_missing,
                                      f"in {minutes} min" if minutes else "in the period",
                                      {c["id"] for c in data["components"]}, {s for s, _ in data["pairs"]})
        for c in data["components"]:
            c["load"] = data["load"]["components"][c["id"]]
    for c in data["components"]:
        c["entry"] = _entry_lines(data, c["id"])
    data["lit"] = {c["id"]: connected(data, c["id"]) for c in data["components"]}
    data["panel"] = {c["id"]: _panel(data, c["id"]) for c in data["components"]}
    data["findings"] = (data["load"]["findings"] if data["load"] else []) + _findings(data, has_heat) + _session_findings(data)
    return data


def _tiers(every: set, observed: list, comps: dict):
    """Split the components every observed step touches. With `by_call` (the footprint split by the API call behind
    each trace): a SERVICE on the path of at least ENTRY_SHARE of the steps' named requests is "entry" (every request
    passes through it), any other is "business" (the page needs it, through its own calls); databases and queues are
    "business". Without `by_call` nothing can be told apart and they are one group, "every".
    -> ({component: tier}, {component: [named requests it is on the path of, named requests, steps whose page-level
    requests (assets, no named call) it is on the path of, steps]})"""
    pieces = [set(v) for st in observed if st["split"] for call, v in st["split"].items() if call != "(page)"]
    if not pieces:
        return {c: "every" for c in every}, {}
    page_pieces = [set(st["split"].get("(page)", ())) for st in observed if st["split"]]
    tiers, shares = {}, {}
    for c in sorted(every):
        n = sum(1 for piece in pieces if c in piece)
        shares[c] = [n, len(pieces), sum(1 for piece in page_pieces if c in piece), len(page_pieces)]
        tiers[c] = "entry" if c.startswith("service:") and n / len(pieces) >= ENTRY_SHARE else "business"
    return tiers, shares


def _human(label: str) -> str:
    """A step's action in words for a route, one verb form for all: `Open page /cart` (a page opened by its address, or a
    link known only by its address), `Click Add To Cart` (a link or a button), `Select EUR in currency`, `Fill form and submit ...`."""
    text = " ".join((label or "").split())
    m = re.match(r'^Open URL directly: "(.*)"$', text)
    if m:
        return "Open page " + _short(m.group(1), 60)
    m = re.match(r'^(?:Open|Click) "(.*?)"( \(.*\))?$', text)
    if m:
        name = m.group(1)
        return ("Open page " if name.startswith(("/", "http://", "https://")) else "Click ") + _short(name, 60) + (m.group(2) or "")
    return _short(text, 60)


def _routes(raw, steps, step_list, start_url: str, data: dict, blocked: int):
    """One set of routes for the reader. A route is an ordered list of steps; the same sequence found in two runs is one
    route; the flows of a handoff scenario are one route; a route that is the beginning of a longer one is not listed
    but noted on the longer ("also ends here"). A route has no number: only its actions have one."""
    key_id = {k: s["id"] for k, s in steps.items()}
    by_id = {s["id"]: s for s in step_list}
    merged: dict[tuple, dict] = {}
    for r in raw:
        ids = tuple(key_id[k] for k in r["keys"])
        cur = merged.setdefault(ids, {"kinds": set(), "origins": {}, "flows": {}, "toggles": set()})
        cur["toggles"] |= set(r.get("toggles") or [])
        cur["kinds"].add(r["kind"])
        cur["origins"].setdefault(r["label"], r["kind"])
        cur["flows"].setdefault(r["label"], [])
        cur["flows"][r["label"]] += [f for f in r["flows"] if f not in cur["flows"][r["label"]]]
    seqs = sorted(merged)
    is_prefix = lambda a, b: len(a) < len(b) and b[:len(a)] == a                      # noqa: E731
    folded = {a for a in seqs if any(is_prefix(a, b) for b in seqs)}
    home = lambda ids: by_id[ids[0]]["page"].rstrip("/") == (start_url or "").rstrip("/") and by_id[ids[0]]["page"] != "(entry: direct URL)"   # noqa: E731
    routes = []
    for ids in (s for s in seqs if s not in folded):
        m = merged[ids]
        shown = [i for i in range(len(ids)) if i not in m["toggles"]]       # a click that only goes back is not a step
        at_shown = {i: n for n, i in enumerate(shown)}
        text = " → ".join((["Home"] if home(ids) else []) + [_human(by_id[ids[i]]["full_label"]) for i in shown])
        crawler = "crawler" in m["kinds"]
        scen = sorted(lab for lab, k in m["origins"].items() if k == "scenario")
        origin = ("found by the crawler" + ("; also from " + "; ".join(scen) if scen else "")) if crawler else "from " + "; ".join(scen)
        effects, quiet, states = [], [], {}
        for x in data["experiments"]:
            at: dict[int, str] = {}                       # position on the route -> the worst state seen there
            for label, fids in m["flows"].items():
                offset = 0
                for fid in fids:
                    for i, state in enumerate(x["flows"].get((label, fid), [])):
                        pos = offset + i
                        if pos not in at or STATES.index(state) < STATES.index(at[pos]):
                            at[pos] = state
                    offset += len(data["flow_steps"].get((label, fid), []))
            if not at:
                continue
            for pos, state in at.items():
                sid = ids[pos]
                if sid not in states or STATES.index(state) < STATES.index(states[sid][0]):
                    states[sid] = (state, x["name"])
            head = f'Fault test: {x["name"]} {x["did"]}'
            worst = min(at.values(), key=STATES.index)
            if worst in CHANGED:
                first = min(p for p, state in at.items() if state == worst)
                first = max((n for i, n in at_shown.items() if i <= first), default=0) if first in m["toggles"] else at_shown[first]
                effects.append({"component": x["component"], "state": worst, "position": first + 1,
                                "text": f'{head} → step {first + 1} ({_human(by_id[ids[shown[first]]]["full_label"])}) {STATE_WORD[worst]}'})
            else:
                quiet.append(f"{head}: {STATE_WORD[worst]} on this route")
        effects.sort(key=lambda e: (STATES.index(e["state"]), e["component"]))
        changes = any(by_id[sid]["heat"] and heat_mod._is_mutating(by_id[sid]["heat"]["of"].split(" ")[0]) for sid in ids)
        ends_also = [{"after": len(a) - len([i for i in merged[a]["toggles"] if i < len(a)]), "label": _human(by_id[a[-1]]["full_label"])}
                     for a in seqs if is_prefix(a, ids)]
        comps_on = sorted(set().union(*(by_id[sid]["components"] for sid in ids)))
        routes.append({"text": text, "kind": "crawler" if crawler else "scenario", "origin": origin, "steps": [ids[i] for i in shown], "flows": m["flows"],
                       "actions": [{"label": _human(by_id[ids[i]]["full_label"]), "number": by_id[ids[i]]["number"]} for i in shown],
                       "toggled_back": len(m["toggles"]),
                       "effects": effects, "quiet": quiet, "changes": changes, "states": states, "ends_also": ends_also,
                       "lit": {"steps": sorted(set(ids)), "comps": comps_on}})
    routes.sort(key=lambda r: (STATES.index(r["effects"][0]["state"]) if r["effects"] else len(STATES) + (not r["changes"]), r["text"]))
    for n, r in enumerate(routes):
        r["id"] = f"r{n}"
    counts = {"total": len(routes), "crawler": sum(1 for r in routes if r["kind"] == "crawler"),
              "scenario": sum(1 for r in routes if r["kind"] == "scenario"), "folded": len(folded), "blocked_flows": blocked}
    return routes, counts


def _groups(step_list) -> list[dict]:
    """Choice groups: the steps that pick an option of one control on one page, collapsed into one node (the members
    are listed when the node is clicked)."""
    by_key: dict[tuple, list] = {}
    for st in step_list:
        if st["choice"] is not None:
            by_key.setdefault(st["choice"], []).append(st["id"])
    return [{"key": list(k), "label": _group_label(k, len(v)), "members": v} for k, v in sorted(by_key.items()) if len(v) >= 2]


def _heat_summary(ph):
    if not ph:
        return None
    return {"source": ph.get("source", ""), "period": ph.get("period") or {}, "sampled": ph.get("sampled"),
            "traffic": ph.get("traffic", ""), "excluded": len(ph.get("excluded_windows") or []),
            "gateway_checked": ph.get("gateway_checked"), "old_rule": ph.get("rule") != heat_mod.RULE,
            "file": ph.get("file") or {}}


def _blast_summary(b):
    if not b:
        return None
    return {c["id"]: {"touched": c["touched_total"], "unknown": c["unknown_total"], "untouched": c["untouched_total"]}
            for c in b["components"]}


def _minutes(heat) -> int | None:
    start, end = (heat_mod.parse_time((heat.get("period") or {}).get(k)) for k in ("from", "to"))
    return round((end - start).total_seconds() / 60) if start and end else None


def _no_query(call: str) -> str:
    """A call as the page may show it: never with a query string (the recorder keeps none; a file that has one is not shown)."""
    return re.sub(r"\?\S*", "", call)


def _read_names(calls) -> str:
    """The reads of a step in a few words: the last named segment of each path, "cart, recommendations"."""
    names = []
    for c in sorted(calls):
        path = _no_query(c.partition(" ")[2].split(" ")[0])
        segs = [x for x in path.split("/") if x and x != "{id}" and not x.startswith("[")]
        name = segs[-1] if segs else path
        if name not in names:
            names.append(name)
    return ", ".join(names)


def _what_happened(st: dict, when: str) -> str:
    """What the step did, in words, first thing in its panel (and the tooltip of its card)."""
    if st["status"] == "no_requests":
        return NO_DATA_LONG[0].upper() + NO_DATA_LONG[1:] + "."
    if st["status"] != "observed":
        return STATUS_TEXT[st["status"]][0].upper() + STATUS_TEXT[st["status"]][1:] + "."
    if st["heat"]:
        return (f'Makes its own call, {st["heat"]["of"]}: {st["heat"]["count"]:,} calls {when} in the traffic file, from every step and every caller'
                + (f' (the same count on {st["same_api"] + 1} steps: the total of that call, not this step\'s share).' if st.get("same_api") else "."))
    if not st["calls"]:
        return "No request of this step was recorded."
    if st["own_unmatched"]:
        return "Makes its own call, " + ", ".join(_no_query(c) for c in st["own_unmatched"]) + ", which the traffic file does not have: no number."
    if st["own_action"]:
        return "Makes its own call, but the traffic file gives no number for it."
    counts = _counts_sentence(st, when)
    if st["carries"]:
        more = sorted(st["calls"] - st["carries"])
        return (f"Reloads {_and(_read_names(st['carries']))} with the chosen value." + (f" It also reads {_and(_read_names(more))}." if more else "")
                + counts)
    return f"Reads {_and(_read_names(st['calls']))} (page data)." + counts


def _and(names: str) -> str:
    head, sep, last = names.rpartition(", ")
    return f"{head} and {last}" if sep else names


def _counts_sentence(st: dict, when: str) -> str:
    """The counts of the step's reads, labelled for what they are: the traffic file's totals per path template across all pages."""
    got = [(_read_names([r["call"]]), r["count"]) for r in st["requests"] if not r["own"] and r["count"] is not None]
    if not got:
        return " The traffic file has no count for these reads; the step has no count of its own."
    nums = " and ".join(f"{n:,}" + (f" ({name})" if len(got) > 1 else "") for name, n in got)
    return (f" {'These requests are' if len(got) > 1 else 'This request is'} made {nums} times {when} across all pages; "
            "how many come from this step is not known, so the step has no count of its own.")


def _number_text(st: dict, when: str, has_heat: bool) -> str:
    """What a step says where a number would be, in words."""
    if st["status"] != "observed":
        return "no data" if st["status"] == "no_requests" else STATUS_TEXT[st["status"]]
    if st["heat"]:
        return f'called {st["heat"]["count"]} times {when}'
    if not has_heat:
        return ""
    if st["own_action"]:
        return "no production data for its own action"
    if st["calls"]:
        return "reloads page data with the chosen value" if st["carries"] else "page reads: no count of its own"
    return "no production data"


def _flow_states(result: dict, n: int) -> list[str]:
    """The state of each of the `n` steps of one flow in a fault experiment, from the evidence ON the step."""
    fact = result.get("fact")
    if fact == "unchanged":
        return ["consistent" if result.get("verdict") == "consistent" else "no_change"] * n
    evidence = result.get("evidence") or []
    if fact != "changed" or not evidence:
        return ["unknown"] * n
    cascade = set(result.get("cascade_steps") or [])
    unobserved = {u.get("step") for u in result.get("unobserved") or []}
    out = []
    for i in range(n):
        impacts = [e.get("impact") for e in evidence if e.get("step") == i and e.get("impact") in IMPACT_ORDER]
        out.append(min(impacts, key=IMPACT_ORDER.index) if impacts else "not_reached" if i in cascade
                   else "unknown" if i in unobserved else "no_change")
    return out


def _verify_layers(verifies, runs, flow_steps) -> list[dict]:
    out = []
    for path in verifies:
        try:
            v = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise MapError(f"cannot read {Path(path).name}: {exc!r}") from exc
        inputs = v.get("inputs") or {}
        ref = (inputs.get("reference") or {}).get("run", "")
        label = next((lab for lab, _, src in runs if _same_dir(src, ref)), None)
        flows = {}                                       # flow id -> (step ids, state of each, did it change)
        for f in v.get("flows", []):
            ids = flow_steps.get((label, f.get("flow_id")))
            if ids:
                flows[f["flow_id"]] = (ids, _flow_states(f, len(ids)), f.get("fact") == "changed")
        kind = (inputs.get("fault_condition") or {}).get("kind", "")
        out.append({"component": v.get("component", ""), "run": label, "matched": label is not None, "flows": flows,
                    "kind": kind if kind in KIND_DID else "", "date": str(inputs.get("fault_started_at", ""))[:10]})
    return sorted(out, key=lambda x: (x["component"], x["kind"], x["date"], x["run"] or ""))


def _experiments(layers) -> list[dict]:
    """One experiment per (component, kind of fault): the same fault tried on several runs is one fact."""
    merged: dict[tuple, dict] = {}
    for v in layers:
        if not v["matched"]:
            continue
        x = merged.setdefault((v["component"], v["kind"]), {
            "component": v["component"], "kind": v["kind"], "name": v["component"].split(":", 1)[-1], "did": KIND_DID[v["kind"]],
            "mark": KIND_MARK[v["kind"]], "dates": set(), "states": {}, "flows": {}, "replayed": 0, "changed": 0, "unjudged": 0})
        x["dates"].add(v["date"] or "date not recorded")
        for fid, (ids, states, changed) in sorted(v["flows"].items()):
            x["flows"][(v["run"], fid)] = states
            x["replayed"] += 1
            x["changed"] += changed
            x["unjudged"] += all(s == "unknown" for s in states)
            for sid, state in zip(ids, states):
                if sid not in x["states"] or STATES.index(state) < STATES.index(x["states"][sid]):
                    x["states"][sid] = state
    out = []
    for key in sorted(merged):
        x = merged[key]
        x["dates"] = sorted(x["dates"])
        out.append(x)
    return out


def _listed(names, most: int = 4) -> str:
    names = list(dict.fromkeys(names))
    return ", ".join(names[:most]) + (f" and {len(names) - most} more" if len(names) > most else "")


def _test_sentence(data: dict, x: dict) -> str:
    """What one fault experiment showed, in one sentence."""
    parts = []
    for state, verb in (("broken", "broke"), ("degraded", "degraded"),
                        ("backend_only", "failed quietly (the page looks the same, the backend did not do its job)")):
        names = [_human(s["full_label"]) for s in data["steps"] if x["states"].get(s["id"]) == state]
        if names:
            parts.append(f"{_listed(names)} {verb}")
    said = "; ".join(parts) if parts else "no change seen"
    tail = f'{x["changed"]} of {x["replayed"]} replayed flows changed' + (f', {x["unjudged"]} could not be judged' if x["unjudged"] else "")
    return f'Fault test, {", ".join(x["dates"])}: {x["name"]} {x["did"]} → {said} ({tail}).'


def _findings(data: dict, has_heat: bool) -> list[str]:
    """The answers on top of the page. Each sentence says only what the data says, and says what is missing."""
    out = []
    numbered = [s for s in data["steps"] if s["heat"]]
    if not has_heat:
        out.append("No production numbers were given: which action is the most frequent is unknown.")
    elif not numbered:
        out.append("No step on this map has a production number of its own: which action is the most frequent is unknown.")
    else:
        top = max(s["heat"]["count"] for s in numbered)
        for of in sorted({s["heat"]["of"] for s in numbered if s["heat"]["count"] == top}):
            names = [_human(s["full_label"]) for s in numbered if s["heat"]["of"] == of]
            out.append(f'Most frequent action among the steps on this map: {of}, called {top} times {data["when"]}, made by '
                       f'{len(names)} step{"s" if len(names) != 1 else ""}: {_listed(names, 3)}.')
    critical = sorted(c for tier in data["critical"].values() for c in tier)
    if critical:
        tested = {x["component"] for x in data["experiments"]}
        name = lambda c: c.split(":", 1)[1]                                                    # noqa: E731
        yes, no = [name(c) for c in critical if c in tested], [name(c) for c in critical if c not in tested]
        out.append(f'Every step with backend data touches: {", ".join(name(c) for c in critical)}. '
                   + (f'Fault-tested: {", ".join(yes)} (below). Not tested: {", ".join(no) or "none"}.' if yes
                      else "None of them was fault-tested.")
                   + " Only a fault test shows what breaks without them.")
    out += [_test_sentence(data, x) for x in data["experiments"]] or ["No fault test was run."]
    out += [f'A fault test of {v["component"].split(":", 1)[-1]} was given, but no run on this map matches it: not shown.'
            for v in data["verify"] if not v["matched"]]
    if data["no_backend_data"]:
        out.append(f'No backend data for {data["no_backend_data"]} of {len(data["steps"])} steps (grey: the step made no backend '
                   "request, was not traced or its trace was not read; the reason is on each step).")
    return out


def _same_dir(a: str, b: str) -> bool:
    norm = lambda p: str(p).replace("\\", "/").rstrip("/").lower()    # noqa: E731
    return bool(a) and bool(b) and norm(a) == norm(b)


def _services_of_store(data, store: str) -> list[str]:
    return sorted({s for s, t in data["pairs"] if t == store})


def _users_of_store(data, store: str) -> list[str]:
    """Those of the footprints and those the traffic file alone knows (a service no crawled step reaches)."""
    load = data.get("load")
    counted = {s for s, t in load["edges"] if t == store} | {s for t, s in load["consumed"] if t == store} if load else set()
    return sorted({*_services_of_store(data, store), *counted})


def _stores_of_service(data, service: str) -> set:
    load = data.get("load")
    counted = {t for s, t in load["edges"] if s == service} | {t for t, s in load["consumed"] if s == service} if load else set()
    return {t for s, t in data["pairs"] if s == service} | counted


def _is_gateway(data, comp: str) -> bool:
    entry = data["load"]["entry"] if data.get("load") else {}
    return bool(entry.get("gateway")) and comp == f"service:{entry['gateway']}"


def _entry_lines(data, comp: str) -> list[str]:
    """The gateway's mark (the other entry services say "entry" where the rest say their rank). "All browser traffic" is
    said only when every named request of the observed steps passed through it."""
    if _is_gateway(data, comp):
        share = data["shares"].get(comp)
        if share and share[1] and share[0] == share[1]:
            return ["entry — all browser traffic", "passes through it"]
        return ["entry — the gateway"]
    return []


def _is_entry(data, comp: str) -> bool:
    entry = data["load"]["entry"] if data.get("load") else {}
    return comp.startswith("service:") and comp.split(":", 1)[1] in entry.get("services", ())


def _why(data, comp: str) -> list[str]:
    """For the gateway: why no line goes from it to a database and none from a single step to it."""
    if not _is_gateway(data, comp):
        return []
    out = []
    if any(c["id"] == comp and c["critical"] for c in data["components"]):
        out.append("It is the gateway: the requests of every step pass through it, so it belongs to no single step; its "
                   "lines to the steps are hidden until switched on above the map.")
    if comp in data["load"]["silent"]:
        out.append("No call from it to a database or queue was seen, so no line goes from it to one.")
    return out


def connected(data: dict, comp: str) -> dict:
    """What lights up when `comp` is selected; everything else dims, components included. One rule for every component,
    critical ones too (they are only drawn differently):
    service: its databases and queues, and the steps that touch it;
    database / queue: the services that use it, wherever they are drawn, and the steps behind those services (and the
    steps that touch it directly where the pairs of their footprint are unknown)."""
    by_id = {c["id"]: c for c in data["components"]}
    steps = {s["id"]: s for s in data["steps"]}
    if comp not in by_id:
        return {"steps": [], "comps": []}
    lit_steps, lit_comps = set(), {comp}
    if by_id[comp]["kind"] == "service":
        lit_steps = {sid for sid, s in steps.items() if comp in s["components"]}
        lit_comps |= _stores_of_service(data, comp)
    else:
        services = _services_of_store(data, comp)
        lit_comps |= set(_users_of_store(data, comp))
        for sid, s in steps.items():
            if any(sv in s["components"] for sv in services) or (s["pairs"] is None and comp in s["components"]):
                lit_steps.add(sid)
    return {"steps": sorted(lit_steps), "comps": sorted(lit_comps)}


def _panel(data: dict, comp: str) -> dict:
    """The table a person acts on: the steps that stand behind a component, hottest first, each with its production
    count and rank and what `verify` found for it; the calls shared with other steps listed once on top. For a critical
    component ("used by every page") the list of steps is "all of them" and says so; what is useful is whether a fault
    was tried on it, what it uses and is used by, and through which calls the pages reach it."""
    steps = {s["id"]: s for s in data["steps"]}
    by_id = {c["id"]: c for c in data["components"]}
    lit = connected(data, comp)
    tests = [x for x in data["experiments"] if x["component"] == comp]
    rows, shared = [], {}
    for sid in lit["steps"]:
        s = steps[sid]
        h = s["heat"] or {}
        rows.append({"id": sid, "label": s["label"], "page": s["page"], "status": s["status"], "flows": {k: v for k, v in s["flows"].items()},
                     "count": h.get("count"), "number": s["number"], "call": h.get("of", ""), "same": s["same_api"],
                     "states": [STATE_WORD[x["states"][sid]] for x in tests if sid in x["states"]]})
        for e in data["shared_calls"]:
            if e["call"] in s["page_calls"] or e["call"] in s["calls"] or s["label"] in e["steps"]:
                shared[e["call"]] = e
    rows.sort(key=lambda r: (r["count"] is None, -(r["count"] or 0), r["status"] != "observed", r["label"]))
    via: dict[str, int] = {}
    for s in data["steps"]:
        for call, in_piece in (s["split"] or {}).items():
            if call != "(page)" and comp in in_piece:
                via[call] = via.get(call, 0) + 1
    c = by_id[comp]
    return {"component": comp, "critical": c["critical"], "tier": c["tier"], "rows": rows,
            "observed": data["observed_steps"], "no_data": data["no_backend_data"], "share": data["shares"].get(comp),
            "uses": sorted(t for s, t in data["pairs"] if s == comp), "used_by": _users_of_store(data, comp) if c["kind"] != "service" else [],
            "why": _why(data, comp), "entry": " ".join(c["entry"]) or ("entry service" if _is_entry(data, comp) else ""),
            "entry_rule": data["load"]["entry"].get("rule", "") if _is_entry(data, comp) else "",
            "reach": REACH if c["critical"] and c["kind"] == "service" else "",
            "via": [{"call": k, "steps": n} for k, n in sorted(via.items(), key=lambda kv: (-kv[1], kv[0]))][:6],
            "shared": [{"call": e["call"], "count": e["count"], "used_by": e["shared_by"]}
                       for e in sorted(shared.values(), key=lambda e: (-e["count"], e["call"]))],   # a set's order differs per process
            "tests": [_test_sentence(data, x) for x in tests], "when": data["when"],
            "load": (c.get("load") or {}).get("detail", [])}


# ----------------------------------------------------------------------------------------------------- drawing
def _esc(x) -> str:
    return html.escape(str(x), quote=True)


def _row_height(step) -> int:
    base = ROW_TALL if step["status"] == "no_requests" else ROW
    return base + LINE * bool(step["same_api"]) + LINE * bool(step["tests"])


CRIT_HEAD = ("these serve every step; their lines", "to the steps are hidden (button):",
             "possible single points of failure")
REACH = ("Every step with backend data passes through it, so a failure here can affect every step. Only a fault test "
         "shows what it does to each.")
CRIT_GROUPS = (("entry", "entry: on the path of most requests"), ("business", "business: every page needs it"),
               ("every", "all of them (no per-call data to tell them apart)"))


def _layout(data: dict) -> dict:
    """Deterministic positions. Steps in page order (and a second order by heat); services and stores ordered by the
    mean row of what touches them (one barycentre pass), ties by name. The critical block ("used by every page") is on
    top of the services column; a critical database stays in the databases column, marked."""
    y, pos, pages_y = 70, {}, {}
    for page in data["pages"]:
        in_page = [s for s in data["steps"] if s["page"] == page]
        if not in_page:
            continue
        pages_y[page] = y
        y += 22
        for s in in_page:
            pos[s["id"]] = y
            y += _row_height(s) + 4
        y += 8
    height_steps = y
    heat_pos, yy = {}, 70
    for s in sorted(data["steps"], key=lambda s: ((s["heat"] or {}).get("level") is None, (s["heat"] or {}).get("level") or 0,
                                                  s["status"] != "observed", s["label"], s["id"])):
        heat_pos[s["id"]] = yy
        yy += _row_height(s) + 4
    centre = {sid: pos[sid] + _row_height(next(s for s in data["steps"] if s["id"] == sid)) / 2 for sid in pos}
    services = [c for c in data["components"] if c["kind"] == "service" and not c["critical"]]
    stores = [c for c in data["components"] if c["kind"] != "service"]

    def bary(c):
        if c["kind"] == "service":
            ys = [centre[sid] for sid in c["steps"] if sid in centre]
        else:
            owners = _services_of_store(data, c["id"])
            by_svc = {x["id"]: x for x in data["components"]}
            ys = [centre[sid] for sv in owners for sid in by_svc[sv]["steps"] if sid in centre] or \
                 [centre[sid] for sid in c["steps"] if sid in centre]
        return (sum(ys) / len(ys) if ys else 1e9, c["id"])
    services.sort(key=bary)
    stores.sort(key=bary)
    tested = {x["component"] for x in data["experiments"]}
    rows, crit_y, cy = [], {}, 125
    for tier, head in CRIT_GROUPS:
        ids = data["critical"][tier]
        if not ids:
            continue
        rows.append({"kind": "head", "text": head, "y": cy})
        cy += 16
        for cid in [c for c in ids if c.startswith("service:")] + [c for c in ids if not c.startswith("service:")]:
            marked = cid in tested and cid.startswith("service:")
            cy += 6 if marked else 0                       # room for the outline of a tested row
            rows.append({"kind": "row" if cid.startswith("service:") else "ref", "comp": cid, "y": cy})
            crit_y[cid] = cy - 4
            cy += 17 + (MARK + 4 if marked else 0)
            if cid.startswith("service:"):
                c = next(c for c in data["components"] if c["id"] == cid)
                cy += _load_height(c) + _entry_height(c) + 6
        cy += 6
    crit_h = (cy - 52) if rows else 0
    svc_y0 = 52 + crit_h + 24 if rows else 70
    svc_y, sy = {}, svc_y0
    for c in services:
        svc_y[c["id"]] = sy
        sy += _comp_height(c, c["id"] in tested) + GAP
    store_y, ty = {}, 80
    for c in stores:
        store_y[c["id"]] = ty
        ty += _comp_height(c, c["id"] in tested) + GAP
    bottom = max(height_steps, sy + 20, ty + 20)
    out_y, out_frame = {}, None
    outside = data["load"]["outside"] if data["load"] else []
    if outside:                                                 # its own group, below both columns of components
        top = max(sy, ty) + 12
        oy, ost = top + 46, top + 46
        for x in outside:
            if x["id"].startswith("service:"):
                out_y[x["id"]] = oy
                oy += _out_height(x) + GAP
            else:
                out_y[x["id"]] = ost
                ost += _out_height(x) + GAP
        out_frame = (top, max(oy, ost) - top - GAP + 10)
        bottom = max(bottom, top + out_frame[1])
    return {"out_y": out_y, "out_frame": out_frame, "pos": pos, "heat_pos": heat_pos, "centre": centre, "pages_y": pages_y, "svc_y": svc_y, "store_y": store_y,
            "crit_rows": rows, "crit_h": crit_h, "crit_y": crit_y, "height": bottom + 30, "services": services, "stores": stores}


def _heat_fill(level, levels) -> str:
    """A sequential scale on the order of the counts (1 = darkest). Light enough that the text stays readable."""
    if level is None:
        return ""
    t = 1.0 if levels <= 1 else (levels - level) / (levels - 1)
    r, g, b = (round(232 - 150 * t), round(240 - 110 * t), round(254 - 40 * t))
    return f"#{r:02x}{g:02x}{b:02x}"


def _curve(x1, y1, x2, y2) -> str:
    mid = (x1 + x2) / 2
    return f"M{x1},{y1} C{mid},{y1} {mid},{y2} {x2},{y2}"


def _edges(data, lay) -> list[str]:
    out = []
    comp = {c["id"]: c for c in data["components"]}
    svc_y, store_y = lay["svc_y"], lay["store_y"]
    users = data["call_users"]
    for s in data["steps"]:
        sy = lay["centre"][s["id"]]
        x1 = STEP_X + STEP_W
        pairs_known = s["pairs"] is not None
        own = set()
        if s["split"]:
            own = set().union(*[v for c, v in s["split"].items() if c != "(page)" and users.get(c, 0) == 1] or [set()])
        for cid in sorted(s["components"]):
            c = comp[cid]
            if c["critical"] or (c["kind"] != "service" and pairs_known):
                continue
            if c["kind"] == "service":
                x2, y2, kind = SVC_X, svc_y[cid] + 12, "svc"
            else:                                           # footprint without pairs: the store is drawn from the step, dotted
                x2, y2, kind = STORE_X, store_y[cid] + 12, "direct"
            cls = "edge"
            if s["status"] != "observed":
                cls += " partial"
            elif kind == "direct":
                cls += " direct"
            elif s["split"] is not None and cid not in own:
                cls += " page"
            ends = "step,store" if kind == "direct" else "step,svc"           # the column its end is in: the end follows the column
            out.append(f'<path class="{cls}" data-a="{s["id"]}" data-b="{_esc(cid)}" data-x1="{x1}" data-x2="{x2}" data-y2="{y2}" '
                       f'd="{_curve(x1, sy, x2, y2)}" data-ends="{ends}"><title>{_esc(s["label"])} → {_esc(cid)}'
                       f'{" (the page\'s work or a call other steps make too)" if "page" in cls else ""}</title></path>')
    out += _store_edges(data, lay) + _every_edges(data, lay) + _call_edges(data, lay)
    return out


def _busiest(load: dict) -> int:
    return max([*load["edges"].values(), *load["consumed"].values()], default=0)


def _service_anchors(lay) -> dict:
    """Where a line leaves or enters a service box on its right side: the services column, the "used by every page" block and
    the group of services no step reaches."""
    return {**{c: (SVC_X + SVC_W, y + 12) for c, y in {**lay["svc_y"], **lay["out_y"]}.items() if c.startswith("service:")},
            **{c: (SVC_X + SVC_W - 4, y) for c, y in lay["crit_y"].items() if c.startswith("service:")}}


CALL_BULGE_MAX = 90                     # the arcs of service calls bulge into the gutter before the databases column


def _call_edges(data, lay) -> list[str]:
    """Service -> service calls as arcs on the right of the services column, an arrow at the callee. Width in the three steps of
    the layer's own scale (its busiest edge); every count is the traffic file's."""
    load = data["load"]
    calls = load["calls"] if load else None
    if not calls:
        return []
    busiest = max(calls.values())
    at = _service_anchors(lay)
    out = []
    for (a, b), n in sorted(calls.items()):
        if a not in at or b not in at:
            continue
        (x1, y1), (x2, y2) = at[a], at[b]
        bulge = min(CALL_BULGE_MAX, 12 + abs(y2 - y1) * 0.08)
        path = f"M{x1},{y1} C{x1 + bulge:.0f},{y1} {x2 + bulge:.0f},{y2} {x2 + 2},{y2}"
        out.append(f'<path class="edge calls w{map_load.edge_step(n, busiest)}" data-a="{_esc(a)}" data-b="{_esc(b)}" d="{path}" '
                   f'marker-end="url(#arrow)"><title>{_esc(a)} calls {_esc(b)}: {n:,} {_esc(load["when"])}</title></path>')
    return out


def _store_edges(data, lay) -> list[str]:
    """The lines between services and databases / queues: those of the footprints, then every one the traffic file has
    and the footprints do not, and from each queue to those who read it. A box that names a queue has its line."""
    load = data["load"]
    busiest = _busiest(load) if load else 0
    at_service = _service_anchors(lay)
    at_store = {c: y + 12 for c, y in {**lay["out_y"], **lay["store_y"]}.items() if not c.startswith("service:")}
    pairs = [tuple(p) for p in data["pairs"]]
    out = []

    def line(a, b, path, n, said, kind="", ends="svc,store"):
        width = f" w{map_load.edge_step(n, busiest)}" if n is not None else ""
        said = f': {said}{n:,} {load["when"]}' if n is not None else ""
        out.append(f'<path class="edge pair{kind}{width}" data-a="{_esc(a)}" data-b="{_esc(b)}" d="{path}" data-ends="{ends}">'
                   f'<title>{_esc(a)} → {_esc(b)}{_esc(said)}</title></path>')

    for service, store in pairs + sorted(set(load["edges"]) - set(pairs) if load else ()):
        if service not in at_service or store not in at_store:
            continue
        x1, y1 = at_service[service]
        line(service, store, _curve(x1, y1, STORE_X, at_store[store]), load["edges"].get((service, store)) if load else None, "")
    for (queue, service), n in sorted(load["consumed"].items()) if load else ():
        if service not in at_service or queue not in at_store:
            continue
        x2, y2 = at_service[service]
        line(queue, service, _curve(STORE_X, at_store[queue] + 8, x2, y2 + 8), n, "consumes ", " consume", "store,svc")
    return out


def _every_edges(data, lay) -> list[str]:
    """From each step to the services of the "used by every page" block it touches; hidden until switched on."""
    out = []
    for cid, y2 in lay["crit_y"].items():
        if not cid.startswith("service:"):
            continue
        for s in data["steps"]:
            if cid not in s["components"]:
                continue
            x1, x2, y1 = STEP_X + STEP_W, ENTRY_X + 4, lay["centre"][s["id"]]
            out.append(f'<path class="edge every" data-a="{s["id"]}" data-b="{_esc(cid)}" data-x1="{x1}" data-x2="{x2}" '
                       f'data-y2="{y2}" d="{_curve(x1, y1, x2, y2)}" data-ends="step,svc"><title>{_esc(s["label"])} → {_esc(cid)}</title></path>')
    return out


def render(data: dict, title: str = "") -> str:
    lay = _layout(data)
    levels = data["levels"]
    has_heat = any(r["heat"] for r in data["runs"])
    out = ['<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">', f"<title>{_esc(title or data['app'] + ' — flow map')}</title>",
           _STYLE, "</head><body>"]
    out.append(_header(data))
    out.append(_legend(has_heat, bool(lay["crit_rows"]), bool(data["experiments"]), data))
    every = ('<button id="everylinks" type="button" data-other="hide the lines to &quot;used by every page&quot;">'
             'show the lines to "used by every page"</button> '
             if any(c.startswith("service:") for c in lay["crit_y"]) else "")
    has_calls = bool(data["load"] and data["load"].get("calls"))
    calls_btn = ('<button id="calllinks" type="button" data-other="show service calls">hide service calls</button> '
                 if has_calls else "")
    out.append(f'<div class="bar">{every}{calls_btn}<button id="sortheat" type="button">sort steps by how often called</button> '
               '<span id="sortnote"></span></div>')
    out.append('<div class="wrap"><div class="mapbox">')
    out.append(f'<svg id="map" xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{lay["height"]}" '
               f'viewBox="0 0 {WIDTH} {lay["height"]}" role="img" aria-label="flow map">')
    if data["load"] and data["load"].get("calls"):
        out.append('<defs><marker id="arrow" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="7" markerHeight="7" markerUnits="userSpaceOnUse" orient="auto">'
                   '<path d="M0,0 L8,4 L0,8 z" fill="#35507c"/></marker></defs>')
    out.append(f'<text class="col" x="{STEP_X}" y="30">What users do (steps, by page)</text>'
               f'<text class="col" x="{SVC_X}" y="30">Services</text><text class="col" x="{STORE_X}" y="30">Databases and queues</text>')
    out.append('<g id="edges">' + "".join(_edges(data, lay)) + "</g>")
    out.append('<g id="steps">')
    for page, py in lay["pages_y"].items():
        out.append(f'<text class="page" data-page="1" x="{STEP_X}" y="{py + 14}">{_esc(page)}</text>')
    group_of = {m: g for g in data["groups"] for m in g["members"]}
    names = {x["component"]: x["name"] for x in data["experiments"]}
    for s in data["steps"]:
        out.append(_step_node(s, lay, levels, group_of, data["same_count"], names))
    out.append("</g>")
    out.append('<g id="components">')
    if lay["crit_rows"]:
        out.append(_critical_block(data, lay))
    for c in lay["services"]:
        out.append(_comp_node(data, c, SVC_X, lay["svc_y"][c["id"]], SVC_W))
    for c in lay["stores"]:
        out.append(_comp_node(data, c, STORE_X, lay["store_y"][c["id"]], STORE_W))
    out.append(_outside_group(data, lay))
    out.append("</g>")
    out.append('<g id="faults">' + "".join(_fault_markers(data, lay)) + "</g>")
    out.append("</svg></div>")
    out.append('<aside id="side">' + _routes_html(data) +
               '<div id="panel"><h2>Component panel</h2><p class="hint">Click a component to see which steps stand behind it, '
               "how often they are called, and what happened to them in a fault test. Click a route to see its steps in order.</p></div></aside></div>")
    out.append(_traffic_notes(data))
    out.append("<h2>What this map does not show</h2><ul>" + "".join(f"<li>{_esc(n)}</li>" for n in _layer_notes(data)) + "</ul>")
    out.append(f'<script id="data" type="application/json">{_data_json(data, lay)}</script>')
    out.append(_SCRIPT)
    out.append("</body></html>\n")
    return "\n".join(out)


def _cons_text(name: str, state: str, more: int) -> str:
    return f"⚡ {name} test: {STATE_WORD[state]}" + (f" (+{more} more test{'s' if more > 1 else ''})" if more else "")


def _number_lines(s, same_count, with_what: bool = True) -> list[str]:
    """What a step's card says about its number, in sentences (the tooltip of the card, and the number section of its panel)."""
    heat, out = s["heat"], []
    if s["status"] != "observed":
        out.append(STATUS_TEXT[s["status"]] + ((" — " + NO_DATA_LONG) if s["status"] == "no_requests" else ""))
    elif heat:
        out.append(f'{heat["count"]} calls of {heat["of"]} in the period of the traffic file, from every step and every caller')
        if same_count.get(heat["of"], 0) > 1:
            out.append(f'the same count on {same_count[heat["of"]]} steps: the total of that call, not this step\'s share')
    elif s["own_unmatched"]:
        out.append("no number: the traffic file has no route for its own call " + ", ".join(_no_query(c) for c in s["own_unmatched"]))
    elif s["page_calls"]:
        if with_what:
            out.append(s["what"])
        out.append("no number: its calls are reads of the page, not of one object, so not this step's own: " + ", ".join(_no_query(c) for c in s["page_calls"]))
    return out


CRIT_NOTE = {"hidden": "used by every page (its lines are hidden; turn them on with the toggle \"show the lines to used by every page\"):",
             "shown": "used by every page (its lines are shown):"}


ROUTES_WITH_SESSIONS = ("a route's number is the sessions that made the own requests of its steps in that order (other requests "
                        "between them allowed); a session counts on every route it matches, so the numbers do not add up; "
                        "steps with no request of their own cannot be seen in the stream")


def _route_sessions(data, heat_data, runs) -> None:
    """Give each route its number of sessions (plan item 17) or the reason it has none: `route["sessions"]` is
    {"text", "lines"}, and `data["routes_note"]` says what the whole list lacks, if anything."""
    sec = heat_data.sessions if heat_data is not None else {}
    missing = (heat_data.kinds_missing.get("sessions") if heat_data is not None else None)
    note = ROUTES_NOTE
    if missing:
        note = f"the sessions of the routes were not read: {missing}"
    mine = sorted((r.run_id, r.started_at) for _, r, _ in runs)
    theirs = sorted((x.get("run_id", ""), x.get("started_at", "")) for x in (sec.get("routes_from") or []))
    if sec and theirs != mine:
        note = ("the session numbers of this traffic file were read for other runs than the ones this map is built from "
                f"(file: {', '.join(f'{a} at {b}' for a, b in theirs) or 'none'}; map: "
                f"{', '.join(f'{a or chr(63)} at {b or chr(63)}' for a, b in mine)}): not shown")
        sec = {}
    if sec and theirs == mine:
        note = (ROUTES_WITH_SESSIONS)
    data["routes_note"] = note
    for r in data["routes"]:
        r["sessions"] = None
    if not sec:
        return
    when, traffic = data["when"], (heat_data.traffic or "not said")
    by_pattern = {tuple(p["calls"]): p for p in sec["patterns"]}
    no_session = {c["call"]: c["without_session"] for c in sec.get("calls") or []}
    patterns = route_patterns(data)
    texts = {}
    for pat in patterns:
        texts.setdefault(tuple(pat["calls"]), []).append(next(r["text"] for r in data["routes"] if r["id"] == pat["route"]))
    for pat, r in zip(patterns, data["routes"]):
        calls, lines = tuple(pat["calls"]), []
        if not calls:
            r["sessions"] = {"text": "no number: no step of this route makes a request of its own (they read page data or "
                                     "send nothing), so a session cannot be told to have walked it",
                             "lines": [], "calls": [], "n": 0}
            continue
        found = by_pattern.get(calls)
        if found is None:
            r["sessions"] = {"text": "no number: this route's request pattern is not in this traffic file (it was read for "
                                     "other routes)", "lines": [], "calls": list(calls), "n": 0}
            continue
        lower = [c for c in dict.fromkeys(calls) if no_session.get(c)]
        least = "at least " if lower else ""
        s, w = found["sessions"], found["walks"]
        outcome, note = _outcome(found.get("last_status"), pat["last"], w)
        count = (f"{least}{s:,} visitor{'s' if s != 1 else ''} (session{'s' if s != 1 else ''}) walked it, {least}{w:,} "
                 f"time{'s' if w != 1 else ''} in total{outcome} {when}"
                 if s else f"no visitor (session) walked it {when}")
        if note:
            lines.append(note)
        if lower:
            lines.append("at least: " + "; ".join(f"{no_session[c]:,} requests of {c} carried no session and cannot be placed"
                                                  for c in lower))
        if found.get("merged_requests"):
            lines.append(f"{found['merged_requests']:,} requests of these calls were merged as repeats (identical reads of one "
                         f"session within {sec.get('merge_s', 0):g} s are one action)")
        if len(calls) < pat["n"]:
            lines.append(f"matched on {len(calls)} of {pat['n']} steps (the others make no request of their own)")
        same = [t for t in texts[calls] if t != r["text"]]
        if same:
            lines.append("same requests as " + "; ".join(same) + ": traffic cannot tell these routes apart, so this is the number of "
                         "their common request pattern, not of this route alone")
        lines.append("pattern: " + " → ".join(calls) + f"; traffic: {traffic}; a session counts on every route it matches")
        r["sessions"] = {"text": count, "lines": lines, "calls": list(calls), "n": s, "walks": w, "least": bool(lower)}


def _outcome(last_status, last_step_has_call: bool, walks: int) -> tuple[str, str]:
    """(what is added to the count, a line saying why not) for the success of a route's walks: the status of the request of the
    last step. 400 and more failed; 3xx redirected, never failed; no status: not known."""
    if not last_step_has_call:
        return "", "success not checked: the last step of this route makes no request of its own"
    if not last_status:
        return "", "success not checked: this traffic file has no response statuses"
    known = walks - last_status.get("unknown", 0)
    if walks and not known:
        return "", "success not checked: the last request of these walks carried no response status"
    text = f", of which {last_status.get('failed', 0):,} failed (status 400 or more)"
    if last_status.get("redirected"):
        text += f" and {last_status['redirected']:,} redirected"
    if last_status.get("unknown"):
        return text, f"success unknown for {last_status['unknown']:,} of the {walks:,} (no status on the request)"
    return text, ""


def _session_findings(data) -> list[str]:
    """The most-walked request pattern, with every route that shares it (never one of several indistinguishable routes)."""
    numbered = [r for r in data["routes"] if r["sessions"] and r["sessions"].get("n")]
    if not numbered:
        return []
    top = max(r["sessions"]["n"] for r in numbered)
    patterns = {}
    for r in numbered:
        if r["sessions"]["n"] == top:
            patterns.setdefault(tuple(r["sessions"]["calls"]), []).append(r)
    out = []
    for calls, routes in sorted(patterns.items()):
        least = "at least " if any(r["sessions"]["least"] for r in routes) else ""
        out.append(f'Most visitors (sessions), {least}{top:,}, walked the request pattern {" → ".join(calls)} '
                   f'({len(routes)} route{"s" if len(routes) != 1 else ""}: {_listed([r["text"] for r in routes], 3)}'
                   + ("; these routes make the same requests, so traffic cannot tell them apart" if len(routes) > 1 else "") + ").")
    return out


def route_patterns(data) -> list[dict]:
    """The pattern of each route: the number call (`heat["of"]`) of the steps that have one, in order. `k` of the route's
    `n` steps are in it; the others make no request of their own and cannot be told apart in a stream of requests."""
    by_id = {s["id"]: s for s in data["steps"]}
    return [{"route": r["id"], "calls": [by_id[sid]["heat"]["of"] for sid in r["steps"] if by_id[sid]["heat"]],
             "n": len(r["steps"]), "last": bool(r["steps"]) and bool(by_id[r["steps"][-1]]["heat"])} for r in data["routes"]]


def _step_panels(data) -> dict:
    """What a step's panel shows (plan: step panels), in the order agreed: what happened in words, the services touched, the requests by
    path template, the number, the fault verdicts, where the step was seen, and the members of its group as a section of their own."""
    group_of = {m: g for g in data["groups"] for m in g["members"]}
    by_id = {x["id"]: x for x in data["steps"]}
    crit = {c for tier in data["critical"].values() for c in tier}
    out = {}
    for s in data["steps"]:
        g = group_of.get(s["id"])
        out[s["id"]] = {
            "label": s["full_label"], "page": s["page"], "what": s["what"],
            "comps": sorted(s["components"]), "crit": sorted(c for c in s["components"] if c in crit), "crit_note": CRIT_NOTE if crit & s["components"] else None, "requests": s["requests"],
            "number": _number_lines(s, data["same_count"], with_what=False),
            "faults": [{"component": x["name"], "mark": x["mark"], "state": STATE_WORD[x["states"][s["id"]]], "dates": x["dates"]}
                       for x in data["experiments"] if s["id"] in x["states"]],
            "seen": [{"run": label, "flows": ids} for label, ids in s["flows"].items()],
            "group": {"label": g["label"], "members": [by_id[m]["label"] for m in g["members"]]} if g else None,
        }
    return out


def _step_node(s, lay, levels, group_of, same_count, names) -> str:
    y = lay["pos"][s["id"]]
    h = _row_height(s)
    cls = "step" + ("" if s["status"] == "observed" else " grey" + (" nodata" if s["status"] in ("no_requests", "unrecorded") else ""))
    worst = s["tests"][0] if s["tests"] and s["tests"][0][1] in CHANGED else None
    default_f = f"f-{worst[1]}" if worst else ""
    cons = _cons_text(names[worst[0]], worst[1], sum(1 for t in s["tests"][1:] if t[1] in CHANGED)) if worst else ""
    heat = s["heat"]
    fill = _heat_fill(heat["level"], levels) if heat else ""
    tip = [s["label"], f'on {s["routes"]} route(s)' if s["routes"] else "on no listed route"] + _number_lines(s, same_count)
    for comp, state in s["tests"]:
        tip.append(f"fault test of {names[comp]}: {STATE_WORD[state]}")
    g = group_of.get(s["id"])
    if g is not None:
        tip.append("one of: " + g["label"])
    parts = [f'<g class="{cls}{" " + default_f if default_f else ""}" data-step="{s["id"]}" data-y="{y}" data-h="{h}" data-f="{default_f}">',
             f'<rect class="box" x="{STEP_X}" y="{y}" width="{STEP_W}" height="{h}" rx="4"' + (f' style="fill:{fill}"' if fill else "") + "/>",
             f'<rect class="stripe" x="{STEP_X}" y="{y}" width="6" height="{h}"/>',
             f'<text class="lbl" x="{STEP_X + 12}" y="{y + 19}">{_esc(("▸ " if g else "") + s["label"])}</text>']
    if s["number"]:
        parts.append(f'<text class="note{" hot" if heat else ""}" x="{STEP_X + STEP_W - 8}" y="{y + 19}" text-anchor="end">{_esc(s["number"])}</text>')
    low = y + 19
    if s["status"] == "no_requests":
        parts.append(f'<text class="nodata-l" x="{STEP_X + 12}" y="{y + 36}">{_esc(NO_DATA_LINES[0])}</text>'
                     f'<text class="nodata-l" x="{STEP_X + 12}" y="{y + 50}">{_esc(NO_DATA_LINES[1])}</text>')
        low = y + 50
    if s["same_api"]:
        low += LINE
        parts.append(f'<text class="same" x="{STEP_X + STEP_W - 8}" y="{low}" text-anchor="end">same API as {s["same_api"]} other step'
                     f'{"s" if s["same_api"] > 1 else ""}</text>')
    if s["tests"]:
        low += LINE
        parts.append(f'<text class="cons" x="{STEP_X + 12}" y="{low}" data-default="{_esc(cons)}">{_esc(cons)}</text>')
    parts.append(f'<title>{_esc(chr(10).join(tip))}</title></g>')
    return "".join(parts)


def _fault_label(data, comp: str) -> list[str]:
    return [f'⚡ fault test: {x["mark"]}, {", ".join(x["dates"])}' for x in data["experiments"] if x["component"] == comp]


def _fault_lines(data, comp: str) -> tuple[str, str]:
    """The same in two lines, for the block: the first experiment's kind and date, and how many more there are."""
    found = [x for x in data["experiments"] if x["component"] == comp]
    more = f" (+{len(found) - 1})" if len(found) > 1 else ""
    return f' fault test: {found[0]["mark"]}', ", ".join(found[0]["dates"]) + more


def _fault_markers(data, lay) -> list[str]:
    """The tested components, marked in a layer of their own: a mark and an outline, not a colour. A selection dims a
    marker exactly when it dims that component, or the outline would stay bright around a faded name."""
    out = []
    comps = {c["id"]: c for c in data["components"]}
    for cid in sorted({x["component"] for x in data["experiments"]} & set(comps)):
        kind, date = _fault_lines(data, cid)
        if cid in lay["svc_y"] or cid in lay["store_y"]:
            x, y, w = (SVC_X, lay["svc_y"][cid], SVC_W) if cid in lay["svc_y"] else (STORE_X, lay["store_y"][cid], STORE_W)
            h = _comp_height(comps[cid], True)
            box = (x, y, w, h)                                      # the outline IS the block's own edge
            tx, ty = x + 8, y + h - 19
        else:
            row = next((r for r in lay["crit_rows"] if r.get("comp") == cid and r["kind"] == "row"), None)
            if row is None:
                continue
            below = _load_height(comps[cid]) + _entry_height(comps[cid])
            box = (ENTRY_X + 4, row["y"] - 14, SVC_W - 8, 19 + MARK + below)
            tx, ty = ENTRY_X + 10, row["y"] + 16 + below
        out.append(f'<g class="fault" data-fault="{_esc(cid)}"><rect x="{box[0]}" y="{box[1]}" width="{box[2]}" height="{box[3]}" rx="5"/>'
                   f'<text x="{tx}" y="{ty}"><tspan class="bolt">⚡</tspan><tspan>{_esc(kind)}</tspan>'
                   f'<tspan x="{tx + 18}" dy="12">{_esc(date)}</tspan></text></g>')
    return out


def _critical_block(data, lay) -> str:
    """"Used by every page": a failure of any of these affects the whole interface. No lines from the steps (every step
    would draw one); the lines to the databases they use start at their own row."""
    x, shares = ENTRY_X, data["shares"]
    parts = [f'<g class="crit" id="critical"><rect x="{x}" y="52" width="{SVC_W}" height="{lay["crit_h"]}" rx="4"/>',
             f'<text class="crit-t" x="{x + 8}" y="68">used by every page</text>',
             *[f'<text class="note" x="{x + 8}" y="{81 + 13 * i}">{_esc(line)}</text>' for i, line in enumerate(CRIT_HEAD)]]
    for r in lay["crit_rows"]:
        if r["kind"] == "head":
            parts.append(f'<text class="crit-h" x="{x + 8}" y="{r["y"]}">{_esc(r["text"])}</text>')
            continue
        cid = r["comp"]
        attr = "data-comp" if r["kind"] == "row" else "data-ref"
        name = cid.split(":", 1)[1]
        share = shares.get(cid)
        tip = f"{cid}: in the footprint of every observed step"
        if share:
            tip += f"; on the path of {share[0]} of {share[1]} named requests and of the page's own requests in {share[2]} of {share[3]} steps"
        if r["kind"] == "ref":
            tip += "; drawn in the databases column"
        comp = next(c for c in data["components"] if c["id"] == cid)
        for line in (comp.get("load") or {}).get("detail", []):
            tip += chr(10) + line
        if r["kind"] == "row":
            tall = 19 + _entry_height(comp) + _load_height(comp) + (MARK if any(e["component"] == cid for e in data["experiments"]) else 0)
            parts.append(f'<rect class="cbox" data-box="{_esc(cid)}" x="{x + 4}" y="{r["y"] - 14}" width="{SVC_W - 8}" '
                         f'height="{tall}" rx="4"><title>{_esc(tip)}</title></rect>')
        parts.append(f'<text class="entry-n{" ref" if r["kind"] == "ref" else ""}" {attr}="{_esc(cid)}" x="{x + 12}" y="{r["y"]}">'
                     f'{_esc(name if r["kind"] == "row" else name + " ↦")}<title>{_esc(tip)}</title></text>')
        if share and r["kind"] == "row":
            shown = "page assets" if share[0] == 0 and share[2] else f"{share[0]}/{share[1]}"       # reached only by the page's own requests
            parts.append(f'<text class="note" x="{x + SVC_W - 8}" y="{r["y"]}" text-anchor="end">{shown}</text>')
        if r["kind"] == "row":                                   # in one group, so that a selection dims them with the box
            parts.append(f'<g class="cwords" data-box="{_esc(cid)}">' + _entry_svg(comp, x + 12, r["y"] + 3)
                         + _load_svg(comp, x + 12, r["y"] + 3 + _entry_height(comp), SVC_W - 24) + "</g>")
    parts.append(f'<title>Components every observed step touches ({sum(len(v) for v in data["critical"].values())}): '
                 f'candidates for a single point of failure. No lines are drawn from each step to them.</title></g>')
    return "".join(parts)


def _load_height(c) -> int:
    load = c.get("load")
    return 0 if not load else LOAD_LINE * len(load["lines"]) + (BAR if load["share"] is not None else 0) + 2


def _load_svg(c, x: int, y: int, w: int) -> str:
    """The load under `y`: its words, then a neutral bar of relative size (never shorter than visible)."""
    load = c.get("load")
    if not load:
        return ""
    first, n = load.get("call_at") or (0, 0)                  # the summary of the service calls: a selection rewrites it
    out = [f'<text class="load" x="{x}" y="{y + LOAD_LINE * (i + 1) - 2}"{" data-sum" if first <= i < first + n else ""}>{_esc(line)}</text>'
           for i, line in enumerate(load["lines"])]
    if load["share"] is not None:
        out.append(f'<rect class="loadbar" x="{x}" y="{y + LOAD_LINE * len(load["lines"]) + 1}" '
                   f'width="{max(BAR_MIN, round(load["share"] * w))}" height="4"/>')
    return "".join(out)


def _entry_height(c) -> int:
    return LOAD_LINE * len(c.get("entry") or ())


def _entry_svg(c, x: int, y: int) -> str:
    return "".join(f'<text class="entry-mark" x="{x}" y="{y + LOAD_LINE * (i + 1) - 2}">{_esc(line)}</text>'
                   for i, line in enumerate(c.get("entry") or ()))


def _comp_height(c, tested: bool = False) -> int:
    return ROW - 2 + (10 if c["kind"] == "queue" or c["critical"] else 0) + (MARK if tested else 0) + _entry_height(c) + _load_height(c)


def _blast_words(label: str, e: dict) -> str:
    """The tooltip line of a component for one run: the flows that touch it and those that do not; a count of zero is not said, and
    the flows that could not be judged (none of their steps touched it, and a step was not read completely) say so in words, not as a bare "unknown"."""
    parts = [f'touched by {e["touched"]} flow(s)' if e["touched"] else "touched by no flow"]
    if e["untouched"]:
        parts.append(f'not touched by {e["untouched"]} flow(s)')
    if e["unknown"]:
        parts.append(f'{e["unknown"]} could not be judged (a step of them was not read completely)')
    return f'{label}: ' + ", ".join(parts)


def _comp_node(data, c, x, y, w) -> str:
    name = c["id"].split(":", 1)[1]
    blast_lines = []
    for label, b in sorted((data["blast"] or {}).items()):
        if b and c["id"] in b:
            e = b[c["id"]]
            blast_lines.append(_blast_words(label, e))
    users = _users_of_store(data, c["id"]) if c["kind"] != "service" else []
    tip = [c["id"]] + ([f"used by service(s): {', '.join(u.split(':', 1)[1] for u in users)}"] if users else []) + \
          (["critical: in the footprint of every observed step"] if c["critical"] else []) + \
          [f"touched by {len(c['steps'])} step(s)"] + blast_lines + _fault_label(data, c["id"]) + \
          (c.get("load") or {}).get("detail", [])
    queue, crit = c["kind"] == "queue", c["critical"]
    h = _comp_height(c, any(x["component"] == c["id"] for x in data["experiments"]))
    out = [f'<g class="comp {c["kind"]}{" crit" if crit else ""}" data-comp="{_esc(c["id"])}"><rect x="{x}" y="{y}" width="{w}" height="{h}" rx="4"/>'
           f'<text x="{x + 8}" y="{y + 16}">{_esc(name)}</text>']
    if crit:
        out.append(f'<text class="crit-tag" x="{x + 8}" y="{y + 32}">critical: every page needs it</text>')
    if queue:
        out.append(f'<text class="blind" x="{x + 8}" y="{y + 33}">consumers in separate traces, not in the footprint</text>')
    top = y + 22 + (16 if queue or crit else 0)
    out.append(_entry_svg(c, x + 8, top) + _load_svg(c, x + 8, top + _entry_height(c), w - 16))
    out.append(f'<title>{_esc(chr(10).join(tip))}</title></g>')
    return "".join(out)


OUT_TITLE = "Seen in production traffic — no crawled step reaches them"
OUT_NOTE = "no step's trace holds them; a queue's consumer runs in a separate trace"


def _out_height(x: dict) -> int:
    return 22 + LOAD_LINE * len(x["lines"]) + (BAR if x["share"] is not None else 0) + 6


def _outside_group(data: dict, lay: dict) -> str:
    """What the traffic file has and no crawled step reaches, drawn on the map as a group of its own."""
    if not lay["out_frame"]:
        return ""
    top, tall = lay["out_frame"]
    parts = [f'<g id="unreached"><rect class="frame" x="{SVC_X - 10}" y="{top}" width="{STORE_X + STORE_W - SVC_X + 16}" '
             f'height="{tall}" rx="6"/><text class="out-t" x="{SVC_X}" y="{top + 18}">{_esc(OUT_TITLE)}</text>'
             f'<text class="note" x="{SVC_X}" y="{top + 33}">{_esc(OUT_NOTE)}</text>']
    for x in data["load"]["outside"]:
        kind, name = x["id"].split(":", 1)
        left, w = (SVC_X, SVC_W) if kind == "service" else (STORE_X, STORE_W)
        y = lay["out_y"][x["id"]]
        parts.append(f'<g class="outbox {kind}" data-out="{_esc(x["id"])}"><rect x="{left}" y="{y}" width="{w}" '
                     f'height="{_out_height(x)}" rx="4"/><text x="{left + 8}" y="{y + 16}">{_esc(name)}</text>'
                     + _load_svg({"load": x}, left + 8, y + 22, w - 16)
                     + f'<title>{_esc(x["id"] + chr(10) + x["text"])}</title></g>')
    return "".join(parts) + "</g>"


def _action_text(action: dict) -> str:
    return action["label"] + (f" — {action['number']}" if action["number"] else "")


def _session_html(r) -> str:
    x = r.get("sessions")
    if not x:
        return ""
    return (f'<div class="sess">{_esc(x["text"])}</div>' + "".join(f'<div class="hint">{_esc(l)}</div>' for l in x["lines"]))


def _routes_html(data) -> str:
    rows = []
    for r in data["routes"]:
        effects = "".join(f'<div class="fx fx-{e["state"]}">{_esc(e["text"])}</div>' for e in r["effects"])
        quiet = "".join(f'<div class="hint">{_esc(q)}</div>' for q in r["quiet"])
        actions = "".join(f"<li>{_esc(_action_text(a))}</li>" for a in r["actions"])
        sess = _session_html(r)
        ends = "".join(f'<div class="hint">also ends here: after step {e["after"]} ({_esc(e["label"])})</div>' for e in r["ends_also"])
        rows.append(f'<div class="route" data-route="{r["id"]}"><div class="rt">{_esc(r["text"])}</div>{sess}{effects}{quiet}'
                    f'<ol>{actions}</ol><div class="hint">{_esc(r["origin"])}</div>{ends}</div>')
    body = "".join(rows) or '<p class="hint">no route</p>'
    return (f'<div id="routes"><h2>Routes ({len(data["routes"])})</h2><p class="hint">{_esc(ORDER_RULE)} '
            f'Note: {_esc(data["routes_note"])}.</p>{body}</div>')


def _call_rel(data) -> dict:
    """For each service, the services it calls or is called by (they stay in view when it is selected) and the words of the
    relation of each to it (they replace the summary line of the box, and head the tooltip, while it is selected)."""
    return map_load.relations(data["load"]["calls"])


def _data_json(data, lay) -> str:
    by_id = {s["id"]: s for s in data["steps"]}
    # for each tested component, what each step shows when it is selected
    faults: dict[str, dict] = {}
    for x in data["experiments"]:
        for sid, state in x["states"].items():
            cur = faults.setdefault(x["component"], {}).get(sid)
            if cur is None or STATES.index(state) < STATES.index(cur[0]):
                faults[x["component"]][sid] = [state, _cons_text(x["name"], state, 0)]
    slim = {
        "lit": data["lit"], "panel": data["panel"], "faults": faults,
        "ypage": lay["pos"], "yheat": lay["heat_pos"], "centre": lay["centre"], "stepx": STEP_X, "width": WIDTH, "storex": STORE_X, "svcx": SVC_X, "svcw": SVC_W,
        "rows": {s["id"]: _row_height(s) for s in data["steps"]},
        "groups": [{"label": g["label"], "members": [{"id": m, "label": by_id[m]["label"]} for m in g["members"]]} for g in data["groups"]],
        "comp_to_group": {m: g["label"] for g in data["groups"] for m in g["members"]},
        "inputs": data["inputs"], "when": data["when"], "step_panel": _step_panels(data),
        **({"call_rel": _call_rel(data)} if data["load"] and data["load"].get("calls") else {}),
        "routes": {r["id"]: {"text": r["text"], "origin": r["origin"], "steps": r["steps"], "lit": r["lit"],
                             "effects": r["effects"], "quiet": r["quiet"], "ends_also": r["ends_also"],
                             "states": {sid: [state, _cons_text(name, state, 0)] for sid, (state, name) in r["states"].items()},
                             "actions": [_action_text(a) for a in r["actions"]]}
                   for r in data["routes"]},
    }
    return json.dumps(slim, sort_keys=True).replace("</", "<\\/")


def _read_options_text(options: dict) -> str:
    """How `flowscout traffic` read a file, in words; says so when the file does not tell."""
    if not options:
        return "read options not recorded (a file written before they were)"
    parts = [f'service {options.get("service") or "?"}',
             f'gateway {options["gateway"]} ({options.get("gateway_how", "?")})' if options.get("gateway")
             else f'gateway {options.get("gateway_how", "not stated")}']
    if "tolerance" in options:
        parts.append(f'tolerance {options["tolerance"]:.0%}')
    if "settle_s" in options:
        parts.append(f'settle {options["settle_s"]} s')
    if options.get("allow_idle"):
        parts.append("idle minutes allowed")
    if options.get("pad_s") is not None and options.get("excluded_windows_given"):
        parts.append(f'{options["excluded_windows_given"]} window(s) excluded, padded {options["pad_s"]} s')
    parts.append("kinds " + (",".join(options["kinds"]) if options.get("kinds") else "routes only"))
    return "; ".join(parts)


def _inputs(data: dict) -> dict:
    """What the map was drawn from, in the map's own data: the runs and the traffic file(s) with how they were read."""
    files, seen = [], set()
    for r in data["runs"]:
        heat = r["heat"]
        if not heat:
            continue
        f = heat.get("file") or {}
        ident = (f.get("name", ""), f.get("sha256", ""), heat["source"], tuple(sorted(heat["period"].items())))
        if ident in seen:
            continue
        seen.add(ident)
        files.append({"name": f.get("name") or "", "sha256": f.get("sha256") or "", "source": heat["source"],
                      "period": heat["period"], "traffic": heat["traffic"], "sampled": heat["sampled"],
                      "read_options": f.get("read_options") or {}, "written_by": f.get("written_by") or {},
                      "recorded": bool(f)})
    return {"runs": [{k: r[k] for k in ("label", "kind", "project", "run_id", "started_at", "flows")} for r in data["runs"]],
            "traffic_files": files, "steps": len(data["steps"])}


def _numbers_line(heat) -> str:
    """Whose requests the production numbers are, from the header of the heat file."""
    if not heat:
        return "production numbers: none (no heat file)"
    start, end = (heat_mod.parse_time(heat["period"].get(k)) for k in ("from", "to"))
    if start and end:
        start, end = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
        same_day = start.date() == end.date()
        when = (f'{round((end - start).total_seconds() / 60)} min ({start:%Y-%m-%d %H:%M}–'
                f'{end:%H:%M}' if same_day else f'period {start:%Y-%m-%d %H:%M} – {end:%Y-%m-%d %H:%M}') + " UTC" + (")" if same_day else "")
    else:
        when = "period not stated"
    sampled = {True: "yes", False: "no"}.get(heat["sampled"], "unknown")
    return (f'production numbers: {heat["traffic"] or "the heat file does not say whose traffic"}, {when}, sampled: {sampled}'
            f' · source: {heat["source"] or "not stated"}'
            + (f' · {heat["excluded"]} window(s) excluded from the count' if heat["excluded"]
               else " · no time was excluded (a FlowScout run inside the period would be counted)")
            + (" · NOT CHECKED AGAINST A GATEWAY: requests may be counted twice" if heat.get("gateway_checked") is False else "")
            + (" · read by an earlier rule: give the heat file again (--heat)" if heat["old_rule"] else ""))


def _inputs_html(inputs: dict) -> str:
    """The inputs of the map in a few lines: run count, step count, and each traffic file with how it was read."""
    lines = [f'inputs: {len(inputs["runs"])} run{"s" if len(inputs["runs"]) != 1 else ""}, '
             f'{inputs["steps"]} step{"s" if inputs["steps"] != 1 else ""} drawn']
    for f in inputs["traffic_files"]:
        who = f["traffic"] or "the file does not say whose traffic"
        built = heat_mod_build_label(f["written_by"])
        lines.append(f'traffic file: {f["name"] or "name not recorded"}'
                     + (f' (sha256 {f["sha256"][:12]})' if f["sha256"] else "")
                     + f' · {who} · {f["source"] or "source not stated"} · written by {built} · '
                     + _read_options_text(f["read_options"]))
    if not inputs["traffic_files"]:
        lines.append("traffic file: none")
    return '<div class="inputs">' + "".join(f"<div>{_esc(x)}</div>" for x in lines) + "</div>"


def heat_mod_build_label(info: dict) -> str:
    from . import build_info
    return build_info.label(info) if info else "a FlowScout that did not record its build"


def _header(data) -> str:
    runs = data["runs"]
    rows = []
    for r in runs:
        b = r["built_by"]
        build = (f'FlowScout {b.get("version", "?")}' + (f' @ {b["commit"]}' if b.get("commit") else "")
                 + (f' (code {b["code_hash"][:12]})' if b.get("code_hash") else " (no code hash: older run)")) if b else "no build recorded"
        heat = r["heat"]
        heat_txt = ("no heat file" if not heat else f'heat: {heat["source"] or "?"}, period {heat["period"].get("from") or "?"} to '
                    f'{heat["period"].get("to") or "?"}' + (", sampled" if heat["sampled"] else ""))
        rows.append(f'<tr><td>{_esc(r["label"])}</td><td>{_esc(r["kind"])}</td><td>{_esc(r["project"])}</td>'
                    f'<td>{_esc(r["run_id"] or "not recorded")}</td><td>{r["flows"]} flows</td>'
                    f'<td>{_esc(r["started_at"] or "")}</td><td>{_esc(build)}</td><td>{_esc(r["otel_status"] or "")}</td>'
                    f'<td>{_esc(heat_txt)}</td></tr>')
    rc = data["route_counts"]
    extra = []
    if rc["folded"]:
        extra.append(f'{rc["folded"]} shorter route(s) end inside a longer one and are noted there')
    if rc["blocked_flows"]:
        extra.append(f'{rc["blocked_flows"]} crawler flow(s) were blocked and are not drawn')
    return (f'<h1>{_esc(data["app"])}</h1><div class="start">{_esc(data["start_url"])}</div>'
            '<div class="findings"><h2>Key findings: the answers, read first</h2><ul>' + "".join(f"<li>{_esc(f)}</li>" for f in data["findings"]) + "</ul></div>"
            + "".join(f'<div class="numbers">{_esc(line)}</div>' for line in dict.fromkeys(_numbers_line(r["heat"]) for r in runs))
            + f'<div class="routesline"><b>routes: {rc["total"]} ({rc["crawler"]} found by the crawler, {rc["scenario"]} from scenarios)</b>'
            + (f' <span class="hint">· {_esc("; ".join(extra))}</span>' if extra else "") + "</div>"
            + f'<details class="runs"><summary>run details ({len(runs)} run{"s" if len(runs) != 1 else ""})</summary>'
            '<table class="hdr"><tr><th>run</th><th>kind</th><th>project</th><th>run id</th><th>flows</th><th>started</th>'
            '<th>build</th><th>footprint</th><th>heat</th></tr>'
            + "".join(rows) + "</table>" + _inputs_html(data["inputs"]) + "</details>")


def _load_legend(data: dict) -> str:
    load = data["load"]
    drawn = [*load["edges"].values(), *load["consumed"].values()]
    text = ('<span class="lg"><i class="sw bar-sw"></i> bar: load relative to the busiest of its kind, in the period of '
            'the traffic file</span>')
    if drawn:
        low, high = (round(share * max(drawn)) for share in map_load.EDGE_SHARES)
        text += (f'<span class="lg">line to a database or queue: thin under {low:,}, medium up to {high:,}, thick above '
                 f'{high:,} calls or messages {_esc(load["when"])}</span>')
    if load.get("calls"):
        low, high = (round(share * max(load["calls"].values())) for share in map_load.EDGE_SHARES)
        text += (f'<span class="lg"><i class="sw call-sw"></i> line with an arrow from a service to the service it calls: thin under '
                 f'{low:,}, medium up to {high:,}, thick above {high:,} calls {_esc(load["when"])}</span>')
    if load["consumed"]:
        text += '<span class="lg"><i class="sw consume-sw"></i> from a queue to a service that reads it</span>'
    return '<div class="legend-load">' + text + "</div>"


def _traffic_notes(data: dict) -> str:
    """What the drawing cannot say by itself about the traffic file."""
    load = data["load"]
    if not load:
        return ""
    missing = "".join(f"<p class=\"hint\">The load of {_esc(k)} is not in the traffic file: {_esc(v)}</p>"
                      for k, v in sorted(load["missing"].items()))
    no_calls = (f'<p class="hint">{_esc(map_load.NO_PAIRS)}</p>' if load.get("calls") is None else "")
    return ('<p class="hint">Loads are only what the traffic file contains: not an inventory, and nothing here says '
            f'unused.</p>{missing}{no_calls}')


def _legend(has_heat: bool, has_crit: bool = False, has_tests: bool = False, data: dict | None = None) -> str:
    items = ['<span class="lg"><i class="sw step-sw"></i> step observed</span>',
             '<span class="lg"><i class="sw grey-sw"></i> grey: no complete data (reason on the step)</span>',
             '<span class="lg"><i class="sw line-sw"></i> touches (not "calls")</span>',
             '<span class="lg"><i class="sw pale-sw"></i> pale: the page\'s work or a call other steps make too</span>',
             '<span class="lg"><i class="sw dash-sw"></i> partial reading</span>',
             '<span class="lg"><i class="sw dot-sw"></i> step to store, pairs unknown</span>']
    if has_crit:
        items.append('<span class="lg"><i class="sw crit-sw"></i> critical: used by every page</span>')
    if has_heat:
        items.append('<span class="lg"><i class="sw heat-sw"></i> darker blue = called more often in production</span>')
    tests = ""
    if has_tests:
        tests = ('<div class="legend-tests">In a fault test (stripe and outline): '
                 '<span class="lg"><i class="sw s-broken"></i> red: broke — the action was not carried out</span>'
                 '<span class="lg"><i class="sw s-degraded"></i> orange: degraded — carried out, but something is different</span>'
                 '<span class="lg"><i class="sw s-backend_only"></i> amber: quiet failure — the page looks fine, '
                 'the backend did not do its job</span>'
                 '<span class="lg"><i class="sw s-consistent"></i> green: consistent, not expected to change and did not (when selected)</span>'
                 '<span class="lg">no colour: no change, or could not be judged</span>'
                 '<span class="lg">⚡ thick black outline: the component the fault was made on</span></div>')
    return '<div class="legend">' + " ".join(items) + tests + (_load_legend(data) if data and data["load"] else "") + "</div>"


_STYLE = """<style>
body{font:13px/1.4 system-ui,sans-serif;margin:16px;color:#1d2330;background:#fff}
h1{font-size:28px;margin:0}h2{font-size:14px;margin:14px 0 6px}.start{color:#586174;margin:2px 0 6px;font-size:13px}
.routesline{margin:4px 0}
.numbers{margin:4px 0;font-size:12px;color:#586174}.legend-tests{font-size:12px;margin-top:3px}
.findings{border:2px solid #1f4fd8;border-left-width:10px;background:#eef3ff;border-radius:6px;padding:10px 18px;margin:10px 0;max-width:1100px;font-size:17px}.findings h2{font-size:19px;margin:0 0 6px}.findings ul{margin:0;padding-left:20px}.findings li{margin:5px 0}
details.runs{margin:4px 0 8px}details.runs summary{cursor:pointer;color:#586174;font-size:12px}
table.hdr{border-collapse:collapse;margin:4px 0 8px}table.hdr td,table.hdr th{border:1px solid #cfd5df;padding:3px 8px;text-align:left;font-size:12px}
.legend{margin:6px 0}.lg{margin-right:14px;font-size:12px}.sw{display:inline-block;width:22px;height:10px;vertical-align:middle;margin-right:4px}
.step-sw{background:#e8f0fe;border:1px solid #5b7bd5}.grey-sw{background:#ececec;border:1px solid #aaa}
.line-sw{border-top:2px solid #5d6b82;height:0}.pale-sw{border-top:2px solid #c3cad6;height:0}.dash-sw{border-top:2px dashed #999;height:0}.dot-sw{border-top:2px dotted #8a6d3b;height:0}
.heat-sw{background:linear-gradient(90deg,#e8f0fe,#4e86d6);border:1px solid #5b7bd5}.crit-sw{background:#fff7ed;border:2px solid #c2410c;height:6px}
.bar{margin:4px 0}button{font:12px system-ui}
.wrap{display:flex;gap:12px;align-items:flex-start}.mapbox{overflow:auto;flex:1 1 auto;border:1px solid #d9dee7;background:#fcfdff}
#side{flex:0 0 360px;display:flex;flex-direction:column;gap:10px}
#routes,#panel{border:1px solid #d9dee7;padding:8px 10px;background:#fff;overflow:auto}#routes{max-height:520px}#panel{max-height:520px}
#routes h2,#panel h2{margin-top:0}
.route{padding:5px 6px;margin:0 0 4px;border:1px solid #e3e7ee;border-radius:4px;cursor:pointer;font-size:12px}.route:hover{background:#f4f6fa}
.route.sel{border-color:#1f4fd8;background:#eef3ff}.rt{font-weight:600}.sess{color:#1f4fd8;margin:2px 0}.route ol{margin:3px 0;padding-left:18px}
.fx{margin:3px 0;padding:3px 6px;border-left:6px solid;font-weight:600}.fx-broken,.fx-not_reached{border-color:#b3261e;background:#fbe3e1}
.fx-degraded{border-color:#e8710a;background:#fdeadb}.fx-backend_only{border-color:#c9a400;background:#fcf4cc}
#panel table{border-collapse:collapse;width:100%;font-size:12px}#panel td,#panel th{border-bottom:1px solid #e3e7ee;padding:3px 4px;text-align:left;vertical-align:top}
#panel .sh{background:#f4f6fa;padding:4px 6px;margin:4px 0;font-size:12px}#panel .crit-line{background:#fff7ed;border:1px solid #c2410c;padding:5px 7px;margin:4px 0}.hint{color:#586174}
#panel details{margin:6px 0}#panel summary{cursor:pointer;color:#35507c}
svg{display:block}
text{font-size:12px;fill:#1d2330}text.col{font-weight:600;font-size:14px}text.page{fill:#586174;font-size:11px;font-style:italic}
text.note{fill:#6a7385;font-size:11px}text.note.hot{fill:#0d2f73;font-weight:600}text.blind{fill:#8a5a00;font-size:10px}text.nodata-l{fill:#7a5a00;font-size:11px;font-style:italic}
text.num{fill:#1f4fd8;font-weight:700;font-size:12px}
.step rect.box{fill:#e8f0fe;stroke:#5b7bd5}.step rect.stripe{fill:none}.step.grey rect.box{fill:#ececec;stroke:#aaa}.step.grey text.lbl{fill:#666}.step.nodata rect.box{fill:#f4f1e8;stroke:#c9b87a;stroke-dasharray:4 3}
.comp rect{fill:#fff;stroke:#35507c}.comp.db rect{fill:#f3f8ee;stroke:#5c7f3a}.comp.queue rect{fill:#fff6e6;stroke:#b36b00}.comp,.step,.entry-n{cursor:pointer}
.comp.crit rect{fill:#fff7ed;stroke:#c2410c;stroke-width:2}text.crit-tag{fill:#9a3412;font-size:10px}
.crit rect{fill:#fff7ed;stroke:#c2410c;stroke-width:2}.crit rect.cbox{fill:#fff;stroke:#35507c;stroke-width:1;cursor:pointer}text.entry-mark{font-size:10px;font-weight:600;fill:#9a3412}.crit text.load,.crit text.entry-mark,.crit text.note,.crit rect.loadbar{pointer-events:none}
#unreached rect.frame{fill:none;stroke:#6a7385;stroke-width:1.5;stroke-dasharray:7 4}text.out-t{font-weight:600}text.out-t,#unreached>text.note{paint-order:stroke;stroke:#fcfdff;stroke-width:5px}.outbox rect{fill:#fff;stroke:#35507c}.outbox.db rect{fill:#f3f8ee;stroke:#5c7f3a}.outbox.queue rect{fill:#fff6e6;stroke:#b36b00}.outbox rect.loadbar{fill:#8b93a3;stroke:none}
text.crit-t{font-weight:600;fill:#9a3412}text.crit-h{fill:#9a3412;font-size:10px;font-weight:600}
text.entry-n{fill:#1d2330}text.entry-n:hover{text-decoration:underline}text.entry-n.ref{fill:#5c7f3a}
.edge{fill:none;stroke:#5d6b82;opacity:.5;stroke-width:1.4}.edge.page{stroke:#c3cad6;opacity:.7}.edge.partial{stroke:#999;stroke-dasharray:5 4}.edge.direct{stroke:#8a6d3b;stroke-dasharray:2 3}
.edge.pair{stroke:#35507c;opacity:.6;stroke-width:1.8}.edge.pair.consume{stroke:#b36b00}.consume-sw{border-top:2px solid #b36b00;height:0}.edge.every{display:none;stroke:#c2410c;opacity:.35;stroke-width:1}#map.every .edge.every{display:inline}#map.every .edge.every.dim{display:none}.edge.pair.w1{stroke-width:1}.edge.pair.w2{stroke-width:3}.edge.pair.w3{stroke-width:5.5}
text.load{font-size:10px;fill:#1d2330}rect.loadbar,.comp rect.loadbar,.crit rect.loadbar{fill:#8b93a3;stroke:none}.bar-sw{background:#8b93a3;height:4px}.legend-load{font-size:12px;margin-top:3px}
.edge.calls{stroke:#35507c;opacity:.35}.edge.calls.w1{stroke-width:1}.edge.calls.w2{stroke-width:2.5}.edge.calls.w3{stroke-width:4.5}.edge.calls.sel{opacity:.95;stroke:#1f4fd8}.edge.calls.dim{display:inline;opacity:.06}#map.nocalls .edge.calls{display:none}.call-sw{border-top:2px solid #35507c;height:0}
.cl{color:#1f4fd8;cursor:pointer;text-decoration:underline}.step.sel rect.box{stroke:#1f4fd8;stroke-width:3}.dim{opacity:.12}.edge.dim{display:none}.edge.sel{opacity:.95;stroke:#1f4fd8}.comp.sel rect{stroke-width:3}
text.same{fill:#586174;font-size:10px;font-style:italic}text.cons{font-weight:700;font-size:11px}
.step.f-broken rect.box{stroke:#b3261e;stroke-width:3}.step.f-broken rect.stripe{fill:#b3261e}.step.f-broken text.cons{fill:#b3261e}
.step.f-degraded rect.box{stroke:#e8710a;stroke-width:3}.step.f-degraded rect.stripe{fill:#e8710a}.step.f-degraded text.cons{fill:#a34e00}
.step.f-backend_only rect.box{stroke:#c9a400;stroke-width:3}.step.f-backend_only rect.stripe{fill:#e6bd00}.step.f-backend_only text.cons{fill:#6f5a00}
.step.f-consistent rect.box{stroke:#2e7d32;stroke-width:3}.step.f-consistent rect.stripe{fill:#2e7d32}.step.f-consistent text.cons{fill:#1b5e20}
.s-broken{background:#b3261e}.s-degraded{background:#e8710a}.s-backend_only{background:#e6bd00}.s-consistent{background:#2e7d32}
.fault{pointer-events:none}.fault rect{fill:none;stroke:#111;stroke-width:3.5}.fault text{font-size:10px;font-weight:700;fill:#111}.fault tspan.bolt{font-size:17px}
</style>"""

_SCRIPT = """<script>
(function(){
var D=JSON.parse(document.getElementById('data').textContent),sel=null,selRoute=null,selStep=null,heatOrder=false,NS='http://www.w3.org/2000/svg';
var svg=document.getElementById('map'),panel=document.getElementById('panel');
var HINT='<h2>Component panel</h2><p class="hint">Click a component to see which steps stand behind it. Click a route to see its steps in order.</p>';
function all(q){return Array.prototype.slice.call(document.querySelectorAll(q))}
function esc(s){return String(s).replace(/[&<>"]/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]})}
// state: [name, text] of a step in the selected test or route; reset: what the page shows with nothing selected
function paint(e,state,reset){
  var cls=e.getAttribute('class').replace(/ ?f-\\S+/g,''),f=reset?e.getAttribute('data-f'):(state?'f-'+state[0]:''),t=e.querySelector('text.cons');
  e.setAttribute('class',cls+(f?' '+f:''));
  if(t)t.textContent=reset?t.getAttribute('data-default'):(state?state[1]:'');
}
function clear(){
  all('.dim,.sel').forEach(function(e){e.classList.remove('dim','sel')});
  all('.step').forEach(function(e){paint(e,null,true)});
  all('.num').forEach(function(e){e.parentNode.removeChild(e)});
  all('[data-was]').forEach(function(e){e.textContent=e.getAttribute('data-was');e.removeAttribute('data-was')});
  sel=null;selRoute=null;selStep=null;
}
function dimTo(lit,comp){
  all('.step').forEach(function(e){if(lit.steps.indexOf(e.getAttribute('data-step'))<0)e.classList.add('dim')});
  all('.comp').forEach(function(e){var c=e.getAttribute('data-comp');if(lit.comps.indexOf(c)<0)e.classList.add('dim');else if(c===comp)e.classList.add('sel')});
  all('.entry-n').forEach(function(e){var c=e.getAttribute('data-comp')||e.getAttribute('data-ref');if(lit.comps.indexOf(c)<0)e.classList.add('dim')});
  all('.fault').forEach(function(e){if(lit.comps.indexOf(e.getAttribute('data-fault'))<0)e.classList.add('dim')});
  all('.cbox,.cwords').forEach(function(e){if(lit.comps.indexOf(e.getAttribute('data-box'))<0)e.classList.add('dim')});
  all('.outbox').forEach(function(e){if(lit.comps.indexOf(e.getAttribute('data-out'))<0)e.classList.add('dim')});
  all('.edge').forEach(function(e){var a=e.getAttribute('data-a'),b=e.getAttribute('data-b');
    if(e.classList.contains('calls')){if(comp)e.classList.add(a===comp||b===comp?'sel':'dim');return}
    var ok=(lit.steps.indexOf(a)>=0||lit.comps.indexOf(a)>=0)&&lit.comps.indexOf(b)>=0;e.classList.add(ok?'sel':'dim')});
}
function stepsTable(p){
  var h='<table><tr><th>step</th><th>calls in production</th><th>fault test</th></tr>';
  p.rows.forEach(function(r){
    var n=r.count==null?'<span class="hint">'+esc(r.number)+'</span>':esc(r.number)+'<br><span class="hint">all calls of '+esc(r.call)+(r.same?' (same API as '+r.same+' other steps)':'')+'</span>';
    h+='<tr><td>'+esc(r.label)+'<br><span class="hint">'+esc(r.page)+'</span></td><td>'+n+'</td><td>'+r.states.map(esc).join('<br>')+'</td></tr>'});
  return h+'</table>';
}
function panelHtml(comp){
  var p=D.panel[comp],h='<h2>'+esc(comp)+'</h2>';
  if(p.entry)h+='<p><b>'+esc(p.entry)+'</b><br><span class="hint">"entry": '+esc(p.entry_rule)+'</span></p>';
  p.why.forEach(function(s){h+='<p>'+esc(s)+'</p>'});
  if(p.load.length)h+='<div class="sh">'+p.load.map(function(s,i){return i?esc(s):'<b>'+esc(s)+'</b>'}).join('<br>')+'</div>';
  var short=function(c){return esc(c.split(':').slice(1).join(':'))};
  var tests=p.tests.map(function(s){return '<p><b>'+esc(s)+'</b></p>'}).join('');
  if(p.critical){
    h+='<div class="crit-line"><b>touched by all '+p.observed+' observed steps</b> — a single point of failure candidate ('+(p.tests.length?'tested, below':'not tested')+')'+(p.no_data?' <span class="hint">('+p.no_data+' more steps have no data)</span>':'')+'</div>';
    if(p.reach)h+='<p><b>'+esc(p.reach)+'</b></p>';
    if(p.tier==='entry'||p.tier==='business')h+='<p class="hint">'+(p.tier==='entry'?'entry: on the path of most requests':'business: every page needs it, through the page\\'s own calls')+(p.share?(p.share[0]===0&&p.share[2]?' (no named request; the page\\'s own requests, such as assets, in '+p.share[2]+' of '+p.share[3]+' steps)':' ('+p.share[0]+' of '+p.share[1]+' named requests)'):'')+'</p>';
    h+=tests||'<p><b>not tested</b> — only a fault experiment shows what breaks.</p>';
    if(p.uses.length)h+='<p>uses: '+p.uses.map(short).join(', ')+'</p>';
    if(p.used_by.length)h+='<p>used by: '+p.used_by.map(short).join(', ')+'</p>';
    if(p.via.length)h+='<p>reached through: '+p.via.map(function(v){return esc(v.call)+' ('+(v.steps===1?'1 step':v.steps+' steps')+')'}).join(', ')+'</p>';
    return h+'<details><summary>show all '+p.rows.length+' steps</summary>'+stepsTable(p)+'</details>';
  }
  h+=tests;
  if(p.shared.length){h+='<div class="sh"><b>Calls of the page</b> (not one step\\'s own, no step number):<br>'+p.shared.map(function(s){return esc(s.call)+' — used by '+s.used_by+' steps, called '+s.count+' times '+p.when}).join('<br>')+'</div>'}
  return h+stepsTable(p);
}
function routeHtml(r){
  var h='<h2>Route</h2><p><b>'+esc(r.text)+'</b></p><p class="hint">'+esc(r.origin)+'</p>';
  r.effects.forEach(function(e){h+='<div class="fx fx-'+e.state+'">'+esc(e.text)+'</div>'});
  r.quiet.forEach(function(q){h+='<p class="hint">'+esc(q)+'</p>'});
  h+='<ol>'+r.actions.map(function(a){return '<li>'+esc(a)+'</li>'}).join('')+'</ol>';
  if(r.ends_also.length)h+='<p class="hint">Also ends here: '+r.ends_also.map(function(e){return 'after step '+e.after+' ('+esc(e.label)+')'}).join('; ')+'</p>';
  return h;
}
function pick(comp){
  if(sel===comp){clear();panel.innerHTML=HINT;return}
  clear();sel=comp;
  var lit=D.lit[comp]||{steps:[],comps:[]};
  dimTo(lit,comp);
  var rel=D.call_rel&&D.call_rel[comp]||{};
  Object.keys(rel).forEach(function(n){      // the services it calls and is called by stay in view, and say how they relate to it
    all('.comp,.entry-n,.cbox,.cwords,.outbox').forEach(function(e){
      if((e.getAttribute('data-comp')||e.getAttribute('data-box')||e.getAttribute('data-out')||e.getAttribute('data-ref'))!==n)return;
      e.classList.remove('dim');
      e.querySelectorAll('text[data-sum]').forEach(function(t,i){t.setAttribute('data-was',t.textContent);t.textContent=i?'':rel[n].join('; ')});
      e.querySelectorAll('title').forEach(function(t){t.setAttribute('data-was',t.textContent);t.textContent=rel[n].join('\\n')+'\\n'+t.textContent})})});
  // a selection shows ITS test only: a component never tested colours nothing, or its panel would seem to claim the colour
  var f=D.faults[comp]||{};
  all('.step').forEach(function(e){paint(e,f[e.getAttribute('data-step')]||null,false)});
  panel.innerHTML=panelHtml(comp);
}
function requestWords(r){
  var role=r.number?'the number of this step':(r.carries?'carries the chosen value':(r.own?'its own call':'a read of the page'));
  return '<li><b>'+esc(r.call)+'</b> — '+role+(r.count==null?'; the traffic file has no route for it':'; the file counts '+r.count.toLocaleString('en-US')+' calls of this route '+D.when+', from every step and every caller')
    +(r.shared_by>1?'; '+r.shared_by+' steps make it':'')+'</li>';
}
function stepHtml(id){
  var p=D.step_panel[id],h='<h2>'+esc(p.label)+'</h2><p class="hint">'+esc(p.page)+'</p><p><b>'+esc(p.what)+'</b></p>';
  var cl=function(c){return '<span class="cl" data-comp="'+esc(c)+'">'+esc(c.split(':').slice(1).join(':'))+'</span>'},
    own=p.comps.filter(function(c){return p.crit.indexOf(c)<0}),ev=p.comps.filter(function(c){return p.crit.indexOf(c)>=0});
  h+='<div class="sh"><b>Services touched</b><br>'+(p.comps.length?(own.length?own.map(cl).join(', '):'')
    +(ev.length?(own.length?'<br>':'')+'<i>'+(svg.classList.contains('every')?p.crit_note.shown:p.crit_note.hidden)+'</i> '+ev.map(cl).join(', '):''):'none: no backend component in its footprint')+'</div>';
  h+='<div class="sh"><b>Requests</b> (by path template)'+(p.requests.length?'<ul>'+p.requests.map(requestWords).join('')+'</ul>':'<br>none recorded')+'</div>';
  h+='<div class="sh"><b>The number</b><br>'+(p.number.length?p.number.map(esc).join('<br>'):'none: '+esc(p.what))+'</div>';
  h+='<div class="sh"><b>Fault verdicts</b><br>'+(p.faults.length?p.faults.map(function(f){return esc(f.mark)+' '+esc(f.component)+': '+esc(f.state)+' ('+f.dates.map(esc).join(', ')+')'}).join('<br>'):'not fault-tested: no fault experiment names this step')+'</div>';
  h+='<div class="sh"><b>Where it was seen</b><br>'+p.seen.map(function(x){return esc(x.run)+': flow '+x.flows.map(esc).join(', ')}).join('<br>')+'</div>';
  if(p.group)h+='<div class="sh"><b>Group</b> — collapsed: the steps that pick one option of the same control on the same page.<br><b>'+esc(p.group.label)+'</b><ul>'+p.group.members.map(function(m){return '<li>'+esc(m)+'</li>'}).join('')+'</ul></div>';
  return h;
}
function pickStep(id){
  if(selStep===id){clear();panel.innerHTML=HINT;return}
  clear();selStep=id;
  var p=D.step_panel[id];
  all('.step').forEach(function(e){if(e.getAttribute('data-step')===id)e.classList.add('sel')});
  dimTo({steps:[id],comps:p.comps},null);
  panel.innerHTML=stepHtml(id);
  panel.querySelectorAll('.cl').forEach(function(a){a.addEventListener('click',function(){pick(a.getAttribute('data-comp'))})});
}
function pickRoute(id){
  if(selRoute===id){clear();panel.innerHTML=HINT;return}
  clear();selRoute=id;
  var r=D.routes[id];
  all('.route').forEach(function(e){if(e.getAttribute('data-route')===id)e.classList.add('sel')});
  dimTo(r.lit,null);
  all('.step').forEach(function(e){paint(e,r.states[e.getAttribute('data-step')]||null,false)});
  var at={};r.steps.forEach(function(sid,i){(at[sid]=at[sid]||[]).push(i+1)});
  Object.keys(at).forEach(function(sid){var g=document.querySelector('.step[data-step="'+sid+'"]');if(!g)return;
    var t=document.createElementNS(NS,'text');t.setAttribute('class','num');t.setAttribute('x',D.stepx-6);t.setAttribute('y',(+g.getAttribute('data-y'))+19);
    t.setAttribute('text-anchor','end');t.textContent=at[sid].join(',');g.appendChild(t)});
  panel.innerHTML=routeHtml(r);
}
all('.comp').forEach(function(e){e.addEventListener('click',function(){pick(e.getAttribute('data-comp'))})});
all('.cbox').forEach(function(e){e.addEventListener('click',function(){pick(e.getAttribute('data-box'))})});
all('.entry-n').forEach(function(e){e.addEventListener('click',function(){pick(e.getAttribute('data-comp')||e.getAttribute('data-ref'))})});
all('.route').forEach(function(e){e.addEventListener('click',function(){pickRoute(e.getAttribute('data-route'))})});
all('.step').forEach(function(e){e.addEventListener('click',function(){pickStep(e.getAttribute('data-step'))})});
function place(order){
  all('.step').forEach(function(e){var id=e.getAttribute('data-step'),y=order[id];
    var dy=y-parseFloat(e.getAttribute('data-y'));e.setAttribute('transform','translate(0,'+dy+')')});
  all('text[data-page]').forEach(function(e){e.style.display=heatOrder?'none':''});
  all('.edge[data-x1]').forEach(function(e){var id=e.getAttribute('data-a'),y1=order[id]+D.rows[id]/2,x1=+e.getAttribute('data-x1'),x2=+e.getAttribute('data-x2'),y2=+e.getAttribute('data-y2'),m=(x1+x2)/2;
    e.setAttribute('d','M'+x1+','+y1+' C'+m+','+y1+' '+m+','+y2+' '+x2+','+y2)});
}
// the width of the page is not a constant: the databases column stands at the right edge of the map block, the services column
// in the middle of it, and the lines that end in them follow
var box=document.querySelector('.mapbox'),shifted=-1;
function curve(x1,y1,x2,y2){var m=(x1+x2)/2;return 'M'+x1+','+y1+' C'+m+','+y1+' '+m+','+y2+' '+x2+','+y2}
function fit(){
  var w=Math.max(D.width,Math.floor(box.clientWidth)),dx=w-D.width;
  if(dx===shifted)return;
  shifted=dx;
  var sx=Math.max(0,Math.floor(w/2-D.svcw/2-D.svcx)),by={step:0,svc:sx,store:dx};
  svg.setAttribute('width',w);svg.setAttribute('viewBox','0 0 '+w+' '+svg.getAttribute('height'));
  var isStore=function(c){return /^(db|queue):/.test(c||'')},isSvc=function(c){return /^service:/.test(c||'')};
  var move=function(e,d){if(d)e.setAttribute('transform','translate('+d+',0)');else e.removeAttribute('transform')};
  all('.comp').forEach(function(e){var c=e.getAttribute('data-comp');if(isStore(c))move(e,dx);else if(isSvc(c))move(e,sx)});
  all('.outbox').forEach(function(e){var c=e.getAttribute('data-out');if(isStore(c))move(e,dx);else if(isSvc(c))move(e,sx)});
  all('#critical').forEach(function(e){move(e,sx)});
  all('.edge.calls').forEach(function(e){move(e,sx)});
  all('text.col').forEach(function(e){var x=+e.getAttribute('x');if(x===D.storex)move(e,dx);else if(x===D.svcx)move(e,sx)});
  all('#unreached > text').forEach(function(e){move(e,sx)});
  all('#unreached rect.frame').forEach(function(e){var x=e.getAttribute('data-x0');if(x===null){x=e.getAttribute('x');e.setAttribute('data-x0',x);e.setAttribute('data-w0',e.getAttribute('width'))}
    e.setAttribute('x',+x+sx);e.setAttribute('width',+e.getAttribute('data-w0')+dx-sx)});
  all('.edge[data-ends]').forEach(function(e){
    var n=e.getAttribute('d').match(/-?\\d+(\\.\\d+)?/g).map(Number),k=e.getAttribute('data-ends').split(',');
    if(!e.hasAttribute('data-ox1')){e.setAttribute('data-ox1',n[0]);e.setAttribute('data-ox2',n[6])}
    var x1=+e.getAttribute('data-ox1')+by[k[0]],x2=+e.getAttribute('data-ox2')+by[k[1]];
    if(e.hasAttribute('data-x2'))e.setAttribute('data-x2',x2);
    e.setAttribute('d',curve(x1,n[1],x2,n[7]))});
}
fit();
if(window.ResizeObserver)new ResizeObserver(fit).observe(box);else window.addEventListener('resize',fit);
var every=document.getElementById('everylinks');
if(every)every.addEventListener('click',function(){var on=svg.classList.toggle('every');
  var next=every.getAttribute('data-other');every.setAttribute('data-other',every.textContent);every.textContent=next});
var callbtn=document.getElementById('calllinks');
if(callbtn)callbtn.addEventListener('click',function(){svg.classList.toggle('nocalls');
  var next=callbtn.getAttribute('data-other');callbtn.setAttribute('data-other',callbtn.textContent);callbtn.textContent=next});
var btn=document.getElementById('sortheat'),note=document.getElementById('sortnote');
btn.addEventListener('click',function(){heatOrder=!heatOrder;place(heatOrder?D.yheat:D.ypage);
  btn.textContent=heatOrder?'back to pages':'sort steps by how often called';note.textContent=heatOrder?'most called first; steps without a number follow':''});
})();
</script>"""


def write(out_path, runs, verifies=(), heat_file=None, name: str = "", title: str = "") -> dict:
    data = build(runs, verifies=verifies, heat_file=heat_file, name=name)
    Path(out_path).write_text(urlscrub.scrub_text(render(data, title)), encoding="utf-8", newline="\n")
    return data
