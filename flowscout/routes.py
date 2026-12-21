"""The routes of a run, as data: the steps a flow is made of, the routes those steps form, and the keys that name them.

Moved out of `flow_map` (step 2a of the integration plan) so that what the map draws and what `flowscout traffic
--routes-from` counts come from ONE builder: the traffic reader used to call `flow_map.build`, a view module, so a change
of the map could change a traffic file while the crawl hash stayed put. This module has no HTML, no fault test, no
number text: the map decorates what is built here.

Keys of steps, routes and flows are in `keys.py` (re-exported here).
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import blast as blast_mod
from . import heat as heat_mod
from . import rerun as rerun_mod
from .keys import ENTRY_PAGE, flow_key, page_of, route_key, step_key   # noqa: F401
from .models import RunResult
from .otel import call_key

LABEL_MAX = 44
# how good a step's reading is; the best reading of a step seen twice is the one drawn
_STATUS_RANK = {"observed": 5, "partial": 4, "not_found": 3, "not_read": 2, "untraced": 2, "no_requests": 1, "unrecorded": 1, "not_run": 0}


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


def is_scenario(run) -> bool:
    """A handoff scenario is told by what the run RECORDED: its flows carry the crawler's own note ("Multi-actor handoff
    scenario", or "continued exploring after the handoff"). The `handoff` section of the config says only what a
    handoff command would run: an autonomous crawl taken with such a config is still a crawl."""
    return any(rerun_mod.is_handoff_flow(f) or rerun_mod.continues_a_handoff(f) for f in run.flows)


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


def _heat_rows(run) -> dict:
    return {(row["label"], fid): row for row in ((run.production_heat or {}).get("steps") or []) for fid in row.get("flows", [])}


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


def collect(runs, heat_data) -> dict:
    """The steps and raw routes of the runs: what `flow_map.build` used to gather before it decorated anything.
    `runs`: [(label, RunResult, directory)]; `heat_data` a read heat file or None (it then wins over what a run stored)."""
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
        scenario_run = is_scenario(run)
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
                page = node.url_pattern if node else ENTRY_PAGE
                back = run.states.get(t.to_fp) if t.to_fp else None
                if t.outcome == "revisit" and t.to_fp in before and back is not None and node is not None \
                        and back.url_pattern == node.url_pattern:
                    toggles.append(len(keys))
                before.update((t.from_fp, t.to_fp))          # a state the flow was in: where a step started, and where it arrived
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
                                  "choice": _choice_key(t, page),
                                  "key": step_key(page, t.action_norm_signature)}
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
            if scenario_run:                         # the flows of a handoff scenario are one journey, in order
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
    return {"steps": steps, "pages": pages, "shared_calls": shared_calls, "calls_map": calls_map, "blast_per_run": blast_per_run,
            "heat_per_run": heat_per_run, "raw_routes": raw_routes, "flow_steps": flow_steps, "blocked_flows": blocked_flows,
            "step_list": step_list}


def settle_heat(step_list) -> None:
    """A step that was not observed never carries heat, and only a step-specific match (high or medium confidence) does."""
    for st in step_list:
        if st["status"] != "observed":
            st["heat"] = None
        elif st["heat"] is not None and st["heat"].get("confidence") not in ("high", "medium"):
            st["heat"] = None                        # shared / page / low / none: no step-specific match


def card_key(r) -> tuple:
    """Routes with this key are one card (they differ only in clicks that go back)."""
    return (r["text"], tuple(r["steps"]))


def card_order(r) -> tuple:
    return (not r["changes"], r["text"])


def shape_routes(raw, steps, step_list, start_url: str):
    """The structure of the routes, with nothing of how a map draws them: (shapes, how many sequences were folded into a
    longer one, the steps by id). A route is an ordered list of steps; the same sequence found in two runs is one route;
    the flows of a handoff scenario are one route; a route that is the beginning of a longer one is not listed but noted
    on the longer ("also ends here"). The map decorates each shape (fault tests, numbers, lit components) and the traffic
    reader takes the same shapes for its patterns, so the two cannot differ."""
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
    home = lambda ids: by_id[ids[0]]["page"].rstrip("/") == (start_url or "").rstrip("/") and by_id[ids[0]]["page"] != ENTRY_PAGE   # noqa: E731
    shapes = []
    for ids in (s for s in seqs if s not in folded):
        m = merged[ids]
        shown = [i for i in range(len(ids)) if i not in m["toggles"]]       # a click that only goes back is not a step
        at_shown = {i: n for n, i in enumerate(shown)}
        text = " → ".join((["Home"] if home(ids) else []) + [_human(by_id[ids[i]]["full_label"]) for i in shown])
        crawler = "crawler" in m["kinds"]
        scen = sorted(lab for lab, k in m["origins"].items() if k == "scenario")
        origin = ("found by the crawler" + ("; also from " + "; ".join(scen) if scen else "")) if crawler else "from " + "; ".join(scen)
        changes = any(by_id[sid]["heat"] and heat_mod._is_mutating(by_id[sid]["heat"]["of"].split(" ")[0]) for sid in ids)
        ends_also = [{"after": len(a) - len([i for i in merged[a]["toggles"] if i < len(a)]), "label": _human(by_id[a[-1]]["full_label"])}
                     for a in seqs if is_prefix(a, ids)]
        comps_on = sorted(set().union(*(by_id[sid]["components"] for sid in ids)))
        shapes.append({"ids": ids, "m": m, "shown": shown, "at_shown": at_shown, "text": text,
                       "kind": "crawler" if crawler else "scenario", "origin": origin, "steps": [ids[i] for i in shown],
                       "changes": changes, "ends_also": ends_also, "comps_on": comps_on, "home": home(ids)})
    return shapes, len(folded), by_id

def pattern_rows(route_list, step_list) -> list[dict]:
    """The pattern of each route: the number call (`heat["of"]`) of the steps that have one, in order. `k` of the route's
    `n` steps are in it; the others make no request of their own and cannot be told apart in a stream of requests."""
    by_id = {s["id"]: s for s in step_list}
    return [{"route": r["id"], "calls": [by_id[sid]["heat"]["of"] for sid in r["steps"] if by_id[sid]["heat"]],
             "n": len(r["steps"]), "last": bool(r["steps"]) and bool(by_id[r["steps"][-1]]["heat"])} for r in route_list]


def patterns(runs, heat_file=None) -> list[dict]:
    """The route patterns of `runs` in the order and with the ids the map gives its routes, without building a map."""
    if not runs:
        raise MapError("no run given")
    heat_data = heat_mod.load_heat_file(heat_file) if heat_file is not None else None
    c = collect(runs, heat_data)
    settle_heat(c["step_list"])
    shapes, _, _ = shape_routes(c["raw_routes"], c["steps"], c["step_list"], runs[0][1].start_url)
    cards: dict[tuple, dict] = {}
    for sh in shapes:
        card = cards.setdefault(card_key(sh), {"text": sh["text"], "steps": sh["steps"], "changes": False})
        card["changes"] = card["changes"] or sh["changes"]
    ordered = sorted(cards.values(), key=card_order)
    return pattern_rows([{"id": f"r{n}", "steps": r["steps"]} for n, r in enumerate(ordered)], c["step_list"])
