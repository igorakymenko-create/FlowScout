"""`flowscout map`: one self-contained HTML page that draws what FlowScout already knows, so an operator can answer
without help: which application this is, which paths users take most, what breaks when a component fails, and which
steps have no data and why.

Columns, left to right: UI steps (by page) -> services -> databases and queues. A line step -> service means the step
TOUCHES the service (the footprint is a set of what a request passed through, not who called whom); a line
service -> database / queue means a span of that service touched it (read from the span's own service, no parent span
needed). Footprints read before those pairs existed fall back to step -> store lines, drawn dotted.

Layers over it, each from data produced elsewhere and only READ here:

  heat    `RunResult.production_heat` (or a heat file matched in memory). Only an OBSERVED step with a step-specific
          production match carries heat: its count and rank in text and as a fill. A call that several steps make is
          the page's traffic, not the step's: it is listed once (panel, tooltip) as "used by N steps".
  blast   per run, which flows touch a component (tooltip).
  verify  one or more `verify.json`: what really happened to the flows of the component that was broken, shown in the
          component's panel and as colour on the steps when that component is selected.

Honesty on the page itself: a step is grey for one of three reasons, said in words on the step: "partial" (a request
had not finished: dashed lines), "no data" (no backend request happened in the step: the page may have been loaded
earlier) and "not traced / not read". An absent line never reads as "this step uses no service". Components every
observed step touches form an "entry layer" block without lines. Browser telemetry is not a component and is not
drawn. When a call's trace was kept apart (`by_call`), lines from the step's own calls are solid and lines that only
come from calls shared with other steps or from the page's own work are pale.

Nothing here feeds identity, fingerprints, dedup or change detection. No network, no JavaScript library, no
timestamp of its own: the same input gives the same bytes. Labels of steps are shortened; no query string, request
body, response body or local path is ever on the page.
"""
from __future__ import annotations

import html
import json
from pathlib import Path

from . import blast as blast_mod
from . import heat as heat_mod
from .models import RunResult
from .otel import call_key

LABEL_MAX = 44
ENTRY_MIN_STEPS = 5                      # a component is "entry layer" only when at least this many steps have a footprint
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
NO_DATA_LONG = "the page may have been loaded earlier (prefetch / cache)"
LAYER_NOTES = (
    "A line from a step to a service means the step TOUCHES it: the footprint is what the requests of that step "
    "passed through, not who called whom. Lines from a service to a database or queue come from that service's own "
    "spans; footprints read before this existed show step-to-store lines (dotted).",
    "Service-to-service calls are not drawn (they need the parent span of each call).",
    "Heat is the rank of the production traffic behind a step's own call, only for observed steps. A call many steps "
    "make is the page's traffic and is shown once as 'used by N steps'. A step without a step-specific match carries "
    "no heat; that is not 'unused'.",
    "Consumers of a queue (e.g. Kafka `accounting`, `fraud-detection`) run in separate traces and are not in the "
    "footprint: a fault of a consumer cannot show here.",
    "Browser telemetry (the page's own tracing SDK) exists in the data and is not a backend component: it is not drawn.",
    "A grey step has no complete footprint: its lack of lines proves nothing about what the backend did.",
)

ROW, ROW_TALL = 30, 46
STEP_X, STEP_W = 16, 470
ENTRY_X, SVC_X, SVC_W = 640, 640, 180
STORE_X, STORE_W = 880, 230
WIDTH = 1130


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
    blast_per_run, heat_per_run = {}, {}
    for label, run, _ in runs:
        if heat_data is not None and not run.production_heat:
            run.production_heat = heat_mod.analyze(run, heat_data)
        heat_per_run[label] = run.production_heat or None
        try:
            blast_per_run[label] = run.blast or blast_mod.analyze(run)
        except blast_mod.BlastError:
            blast_per_run[label] = None
        index = _heat_rows(run)
        ph = run.production_heat or {}
        for e in ph.get("shared_calls") or []:
            cur = shared_calls.setdefault(e["call"], {"call": e["call"], "count": e["count"], "shared_by": e["shared_by"],
                                                      "steps": set(), "route": e.get("route", "")})
            cur["steps"] |= set(e.get("steps", []))
        shared_flows = {(label, fid): e["call"] for e in ph.get("shared_calls") or [] for fid in e.get("flows", [])}
        for flow in run.flows:
            if flow.status.value != "unique" or not flow.transitions:
                continue
            for t in flow.transitions:
                node = run.states.get(t.from_fp)
                page = node.url_pattern if node else "(entry: direct URL)"
                if page not in pages:
                    pages.append(page)
                key = (page, t.action_norm_signature)
                seen, why = blast_mod.classify_step(t)
                status = _status(t, seen, why)
                fp = t.backend_footprint or {}
                if key not in steps:
                    order.append(key)
                    steps[key] = {"page": page, "label": _short(t.action_label), "full_label": t.action_label,
                                  "components": set(), "pairs": None, "split": None, "calls": set(), "status": status,
                                  "flows": {}, "heat": None, "shared": None, "choice": _choice_key(t, page)}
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
                if (label, flow.id) in shared_flows and st["shared"] is None:
                    st["shared"] = shared_flows[(label, flow.id)]

    ordered = sorted(order, key=lambda k: (pages.index(k[0]), order.index(k)))
    for n, key in enumerate(ordered):
        steps[key]["id"] = f"s{n}"
    step_list = [steps[k] for k in ordered]

    # one rule for "shared" as heat.py has: a call that two or more steps make
    users: dict[str, int] = {}
    for st in step_list:
        for c in st["calls"]:
            users[c] = users.get(c, 0) + 1
    for st in step_list:
        if st["status"] != "observed":               # a step that was not observed never carries heat
            st["heat"] = st["shared"] = None
            continue
        if st["heat"] is not None and st["heat"].get("confidence") not in ("high", "medium"):
            st["heat"] = None                        # shared / low / none: no step-specific match
    counts = sorted({s["heat"]["count"] for s in step_list if s["heat"] and s["heat"].get("count") is not None}, reverse=True)
    for st in step_list:
        if st["heat"]:
            st["heat"]["rank"] = counts.index(st["heat"]["count"]) + 1

    comps: dict[str, dict] = {}
    for st in step_list:
        for c in st["components"]:
            comps.setdefault(c, {"id": c, "kind": c.split(":", 1)[0], "steps": set()})["steps"].add(st["id"])
        for _, store in st["pairs"] or ():
            comps.setdefault(store, {"id": store, "kind": store.split(":", 1)[0], "steps": set()})
    with_fp = [st for st in step_list if st["components"]]
    entry = set()
    if len(with_fp) >= ENTRY_MIN_STEPS:
        entry = set.intersection(*(st["components"] for st in with_fp))
    pairs_all = sorted({p for st in step_list for p in (st["pairs"] or ())})
    # services that appear only as the service of a pair still get a node
    for service, _ in pairs_all:
        comps.setdefault(service, {"id": service, "kind": "service", "steps": set()})
    for c in comps.values():
        c["entry"] = c["id"] in entry

    data = {
        "app": app_name(runs, name),
        "start_url": runs[0][1].start_url,
        "runs": [{"label": label, "project": run.project, "started_at": run.started_at, "built_by": run.built_by or {},
                  "otel_status": run.otel_status, "heat": _heat_summary(heat_per_run[label]),
                  "flows": sum(1 for f in run.flows if f.status.value == "unique")} for label, run, _ in runs],
        "pages": pages, "steps": step_list,
        "components": [comps[c] for c in sorted(comps)],
        "pairs": [list(p) for p in pairs_all],
        "entry": sorted(entry),
        "shared_calls": sorted(({**e, "steps": sorted(e["steps"])} for e in shared_calls.values()),
                               key=lambda e: (-e["count"], e["call"])),
        "call_users": users,
        "ranks": len(counts),
        "blast": {label: _blast_summary(b) for label, b in blast_per_run.items()},
    }
    data["groups"] = _groups(step_list)
    data["verify"] = _verify_layers(verifies, runs, step_list)
    data["lit"] = {c["id"]: connected(data, c["id"]) for c in data["components"]}
    data["panel"] = {c["id"]: _panel(data, c["id"]) for c in data["components"]}
    data["no_backend_data"] = sum(1 for s in step_list if not s["components"])
    return data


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
    return {"source": ph.get("source", ""), "period": ph.get("period") or {}, "sampled": ph.get("sampled")}


def _blast_summary(b):
    if not b:
        return None
    return {c["id"]: {"touched": c["touched_total"], "unknown": c["unknown_total"], "untouched": c["untouched_total"]}
            for c in b["components"]}


def _verify_layers(verifies, runs, step_list) -> list[dict]:
    out = []
    for path in verifies:
        try:
            v = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise MapError(f"cannot read {Path(path).name}: {exc!r}") from exc
        ref = ((v.get("inputs") or {}).get("reference") or {}).get("run", "")
        label = next((lab for lab, _, src in runs if _same_dir(src, ref)), None)
        per_step: dict[str, dict] = {}
        if label is not None:
            result = {f["flow_id"]: f for f in v.get("flows", [])}
            for st in step_list:
                hits = [result[f] for f in st["flows"].get(label, []) if f in result]
                if hits:
                    best = min(hits, key=lambda r: (_VERDICT_RANK.get(r["verdict"], 9),
                                                    IMPACT_ORDER.index(r["impact"]) if r.get("impact") in IMPACT_ORDER else 9))
                    per_step[st["id"]] = {"verdict": best["verdict"], "impact": best.get("impact") or ""}
        out.append({"component": v.get("component", ""), "run": label, "summary": (v.get("summary") or {}).get("verdicts", {}),
                    "steps": per_step, "matched": label is not None})
    return sorted(out, key=lambda x: x["component"])


def _same_dir(a: str, b: str) -> bool:
    norm = lambda p: str(p).replace("\\", "/").rstrip("/").lower()    # noqa: E731
    return bool(a) and bool(b) and norm(a) == norm(b)


def _services_of_store(data, store: str) -> list[str]:
    return sorted({s for s, t in data["pairs"] if t == store})


def connected(data: dict, comp: str) -> dict:
    """What lights up when `comp` is selected; everything else dims, components included.
    entry-layer component: itself (it touches every step, so the steps stay lit, the other components dim);
    service: its databases and queues, and the steps that touch it;
    database / queue: the services that use it and the steps behind those services (and the steps that touch it
    directly where the pairs of their footprint are unknown)."""
    by_id = {c["id"]: c for c in data["components"]}
    steps = {s["id"]: s for s in data["steps"]}
    if comp not in by_id:
        return {"steps": [], "comps": []}
    kind = by_id[comp]["kind"]
    lit_steps, lit_comps = set(), {comp}
    if by_id[comp]["entry"]:
        lit_steps = {sid for sid, s in steps.items() if s["components"]}
    elif kind == "service":
        lit_steps = {sid for sid, s in steps.items() if comp in s["components"]}
        lit_comps |= {t for s, t in data["pairs"] if s == comp and not by_id.get(t, {}).get("entry")}
    else:
        services = [s for s in _services_of_store(data, comp)]
        lit_comps |= set(services)
        for sid, s in steps.items():
            if any(sv in s["components"] for sv in services) or (s["pairs"] is None and comp in s["components"]):
                lit_steps.add(sid)
    return {"steps": sorted(lit_steps), "comps": sorted(lit_comps)}


def _panel(data: dict, comp: str) -> dict:
    """The table a person acts on: the steps that stand behind a component, hottest first, each with its production
    count and rank and what `verify` found for it; the calls shared with other steps listed once on top."""
    steps = {s["id"]: s for s in data["steps"]}
    lit = connected(data, comp)
    verify = next((v for v in data["verify"] if v["component"] == comp and v["matched"]), None)
    rows, shared = [], {}
    for sid in lit["steps"]:
        s = steps[sid]
        h = s["heat"] or {}
        rows.append({"id": sid, "label": s["label"], "page": s["page"], "status": s["status"], "flows": {k: v for k, v in s["flows"].items()},
                     "count": h.get("count"), "rank": h.get("rank"), "call": h.get("call", ""),
                     "verdict": (verify["steps"].get(sid) or {}).get("verdict") if verify else None,
                     "impact": (verify["steps"].get(sid) or {}).get("impact") if verify else None})
        for call in s["calls"]:
            e = next((x for x in data["shared_calls"] if x["call"] == call), None)
            if e is not None:
                shared[call] = e
    rows.sort(key=lambda r: (r["rank"] is None, r["rank"] or 0, r["status"] != "observed", r["label"]))
    return {"component": comp, "entry": next(c for c in data["components"] if c["id"] == comp)["entry"], "rows": rows,
            "shared": [{"call": e["call"], "count": e["count"], "used_by": e["shared_by"]}
                       for e in sorted(shared.values(), key=lambda e: (-e["count"], e["call"]))],   # a set's order differs per process
            "verify": ({"summary": verify["summary"], "run": verify["run"]} if verify else None)}


# ----------------------------------------------------------------------------------------------------- drawing
def _esc(x) -> str:
    return html.escape(str(x), quote=True)


def _row_height(step) -> int:
    return ROW_TALL if step["status"] == "no_requests" else ROW


def _layout(data: dict) -> dict:
    """Deterministic positions. Steps in page order (and a second order by heat); services and stores ordered by the
    mean row of what touches them (one barycentre pass), ties by name."""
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
    for s in sorted(data["steps"], key=lambda s: ((s["heat"] or {}).get("rank") is None, (s["heat"] or {}).get("rank") or 0,
                                                  s["status"] != "observed", s["label"], s["id"])):
        heat_pos[s["id"]] = yy
        yy += _row_height(s) + 4
    centre = {sid: pos[sid] + _row_height(next(s for s in data["steps"] if s["id"] == sid)) / 2 for sid in pos}
    entry = [c for c in data["components"] if c["entry"]]
    services = [c for c in data["components"] if c["kind"] == "service" and not c["entry"]]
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
    entry_h = (38 + 18 * len(entry)) if entry else 0
    svc_y0 = 70 + entry_h + (36 if entry else 0)
    svc_y = {c["id"]: svc_y0 + i * ROW for i, c in enumerate(services)}
    store_y = {c["id"]: 80 + i * (ROW + 20) for i, c in enumerate(stores)}
    bottom = max(height_steps, svc_y0 + len(services) * ROW + 20, 80 + len(stores) * (ROW + 20) + 20)
    return {"pos": pos, "heat_pos": heat_pos, "centre": centre, "pages_y": pages_y, "svc_y": svc_y, "store_y": store_y,
            "entry": entry, "entry_h": entry_h, "height": bottom + 30, "services": services, "stores": stores}


def _heat_fill(rank, ranks) -> str:
    """A sequential scale on the RANK (1 = darkest). Light enough that the text stays readable."""
    if rank is None:
        return ""
    t = 1.0 if ranks <= 1 else (ranks - rank) / (ranks - 1)
    r, g, b = (round(232 - 150 * t), round(240 - 110 * t), round(254 - 40 * t))
    return f"#{r:02x}{g:02x}{b:02x}"


def _curve(x1, y1, x2, y2) -> str:
    mid = (x1 + x2) / 2
    return f"M{x1},{y1} C{mid},{y1} {mid},{y2} {x2},{y2}"


def _edges(data, lay) -> list[str]:
    out = []
    comp = {c["id"]: c for c in data["components"]}
    svc_y, store_y = lay["svc_y"], lay["store_y"]
    entry_anchor_y = 52 + (lay["entry_h"] + 16) / 2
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
            if c["entry"] or (c["kind"] != "service" and pairs_known):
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
            out.append(f'<path class="{cls}" data-a="{s["id"]}" data-b="{_esc(cid)}" data-x1="{x1}" data-x2="{x2}" data-y2="{y2}" '
                       f'd="{_curve(x1, sy, x2, y2)}"><title>{_esc(s["label"])} → {_esc(cid)}'
                       f'{" (the page\'s work or a call other steps make too)" if "page" in cls else ""}</title></path>')
    for service, store in data["pairs"]:
        if store not in store_y:
            continue
        if comp[service]["entry"]:
            x1, y1 = SVC_X + SVC_W, entry_anchor_y
        elif service in svc_y:
            x1, y1 = SVC_X + SVC_W, svc_y[service] + 12
        else:
            continue
        out.append(f'<path class="edge pair" data-a="{_esc(service)}" data-b="{_esc(store)}" d="{_curve(x1, y1, STORE_X, store_y[store] + 12)}">'
                   f'<title>{_esc(service)} → {_esc(store)}</title></path>')
    return out


def render(data: dict, title: str = "") -> str:
    lay = _layout(data)
    ranks = data["ranks"]
    has_heat = any(r["heat"] for r in data["runs"])
    out = ['<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">', f"<title>{_esc(title or data['app'] + ' — flow map')}</title>",
           _STYLE, "</head><body>"]
    out.append(_header(data))
    out.append(_legend(has_heat, ranks))
    out.append('<div class="bar"><button id="sortheat" type="button">sort steps by heat</button> '
               '<span id="sortnote"></span></div>')
    out.append('<div class="wrap"><div class="mapbox">')
    out.append(f'<svg id="map" xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{lay["height"]}" '
               f'viewBox="0 0 {WIDTH} {lay["height"]}" role="img" aria-label="flow map">')
    out.append(f'<text class="col" x="{STEP_X}" y="30">What users do (steps, by page)</text>'
               f'<text class="col" x="{SVC_X}" y="30">Services</text><text class="col" x="{STORE_X}" y="30">Databases and queues</text>')
    out.append('<g id="edges">' + "".join(_edges(data, lay)) + "</g>")
    out.append('<g id="steps">')
    for page, py in lay["pages_y"].items():
        out.append(f'<text class="page" data-page="1" x="{STEP_X}" y="{py + 14}">{_esc(page)}</text>')
    group_of = {m: g for g in data["groups"] for m in g["members"]}
    for s in data["steps"]:
        out.append(_step_node(s, lay, ranks, has_heat, group_of))
    out.append("</g>")
    out.append('<g id="components">')
    if lay["entry"]:
        out.append(_entry_block(data, lay))
    for c in lay["services"]:
        out.append(_comp_node(data, c, SVC_X, lay["svc_y"][c["id"]], SVC_W))
    for c in lay["stores"]:
        out.append(_comp_node(data, c, STORE_X, lay["store_y"][c["id"]], STORE_W))
    out.append("</g></svg></div>")
    out.append('<aside id="panel"><h2>Component panel</h2><p class="hint">Click a component to see which steps stand behind it, '
               "how often users take them, and what happened to them when it was broken.</p></aside></div>")
    out.append(_verify_panel(data))
    out.append("<h2>What this map does not show</h2><ul>" + "".join(f"<li>{_esc(n)}</li>" for n in LAYER_NOTES) + "</ul>")
    out.append(f'<script id="data" type="application/json">{_data_json(data, lay)}</script>')
    out.append(_SCRIPT)
    out.append("</body></html>\n")
    return "\n".join(out)


def _step_node(s, lay, ranks, has_heat, group_of) -> str:
    y = lay["pos"][s["id"]]
    h = _row_height(s)
    cls = "step" + ("" if s["status"] == "observed" else " grey" + (" nodata" if s["status"] in ("no_requests", "unrecorded") else ""))
    heat = s["heat"]
    fill = _heat_fill(heat["rank"], ranks) if heat else ""
    tip = [s["label"], "flows: " + "; ".join(f"{r}: {', '.join(map(str, f))}" for r, f in sorted(s["flows"].items()))]
    if s["status"] != "observed":
        tip.append(STATUS_TEXT[s["status"]] + ((" — " + NO_DATA_LONG) if s["status"] == "no_requests" else ""))
    elif heat:
        tip.append(f'production: {heat["call"]}, count {heat["count"]}, rank {heat["rank"]}')
    elif s["shared"]:
        tip.append(f'no step-specific production match; its call {s["shared"]} is shared by several steps')
    elif has_heat:
        tip.append("no production match")
    g = group_of.get(s["id"])
    if g is not None:
        tip.append("one of: " + g["label"])
    right = ""
    if s["status"] != "observed":
        right = STATUS_TEXT[s["status"]] if s["status"] != "no_requests" else "no data"
    elif heat:
        right = f'prod {heat["count"]} · rank {heat["rank"]}'
    elif s["shared"]:
        right = "shared call, no step match"
    elif has_heat:
        right = "no production match"
    parts = [f'<g class="{cls}" data-step="{s["id"]}" data-y="{y}" data-h="{h}">',
             f'<rect x="{STEP_X}" y="{y}" width="{STEP_W}" height="{h}" rx="4"' + (f' style="fill:{fill}"' if fill else "") + "/>",
             f'<text class="lbl" x="{STEP_X + 8}" y="{y + 19}">{_esc(("▸ " if g else "") + s["label"])}</text>']
    if right:
        parts.append(f'<text class="note{" hot" if heat else ""}" x="{STEP_X + STEP_W - 8}" y="{y + 19}" text-anchor="end">{_esc(right)}</text>')
    if s["status"] == "no_requests":
        parts.append(f'<text class="nodata-l" x="{STEP_X + 8}" y="{y + 36}">no data — {NO_DATA_LONG}</text>')
    parts.append(f'<title>{_esc(chr(10).join(tip))}</title></g>')
    return "".join(parts)


def _entry_block(data, lay) -> str:
    h = lay["entry_h"]
    names = "".join(f'<text class="entry-n" data-comp="{_esc(c["id"])}" x="{ENTRY_X + 10}" y="{104 + 18 * i}">{_esc(c["id"].split(":", 1)[1])}</text>'
                    for i, c in enumerate(lay["entry"]))
    return (f'<g class="entry" id="entry"><rect x="{ENTRY_X}" y="52" width="{SVC_W}" height="{h + 16}" rx="4"/>'
            f'<text class="note" x="{ENTRY_X + 8}" y="68">entry layer</text>'
            f'<text class="note" x="{ENTRY_X + 8}" y="81">touched by every observed step</text>{names}'
            f'<title>Components every step with a footprint touches ({len(data["entry"])}): they say nothing about one step, so no lines are drawn to them.</title></g>')


def _comp_node(data, c, x, y, w) -> str:
    name = c["id"].split(":", 1)[1]
    blast_lines = []
    for label, b in sorted((data["blast"] or {}).items()):
        if b and c["id"] in b:
            e = b[c["id"]]
            blast_lines.append(f'{label}: touched by {e["touched"]} flow(s), unknown {e["unknown"]}, not touched {e["untouched"]}')
    users = _services_of_store(data, c["id"]) if c["kind"] != "service" else []
    tip = [c["id"]] + ([f"used by service(s): {', '.join(u.split(':', 1)[1] for u in users)}"] if users else []) + \
          [f"touched by {len(c['steps'])} step(s)"] + blast_lines
    queue = c["kind"] == "queue"
    h = ROW - 2 + (10 if queue else 0)
    out = [f'<g class="comp {c["kind"]}" data-comp="{_esc(c["id"])}"><rect x="{x}" y="{y}" width="{w}" height="{h}" rx="4"/>'
           f'<text x="{x + 8}" y="{y + 16}">{_esc(name)}</text><title>{_esc(chr(10).join(tip))}</title></g>']
    if queue:
        out.append(f'<text class="blind" x="{x + 8}" y="{y + 33}">consumers in separate traces, not in the footprint</text>')
    return "".join(out)


def _data_json(data, lay) -> str:
    slim = {
        "lit": data["lit"], "panel": data["panel"], "verify": [{k: v for k, v in layer.items()} for layer in data["verify"]],
        "ypage": lay["pos"], "yheat": lay["heat_pos"], "centre": lay["centre"],
        "rows": {s["id"]: _row_height(s) for s in data["steps"]},
        "groups": [{"label": g["label"], "members": [{"id": m, "label": next(s["label"] for s in data["steps"] if s["id"] == m)}
                                                      for m in g["members"]]} for g in data["groups"]],
        "comp_to_group": {m: g["label"] for g in data["groups"] for m in g["members"]},
    }
    return json.dumps(slim, sort_keys=True).replace("</", "<\\/")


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
        rows.append(f'<tr><td title="project: {_esc(r["project"])}">{_esc(r["label"])}</td><td>{r["flows"]} flows</td>'
                    f'<td>{_esc(r["started_at"] or "")}</td><td>{_esc(build)}</td><td>{_esc(r["otel_status"] or "")}</td>'
                    f'<td>{_esc(heat_txt)}</td></tr>')
    n_steps = len(data["steps"])
    nb = data["no_backend_data"]
    return (f'<h1>{_esc(data["app"])}</h1><div class="start">{_esc(data["start_url"])}</div>'
            f'<div class="coverage"><b>no backend data for {nb} of {n_steps} steps</b> '
            f'(grey: the step made no backend request, was not traced or its trace was not read; the reason is on each step)</div>'
            '<table class="hdr"><tr><th>run</th><th>flows</th><th>started</th><th>build</th><th>footprint</th><th>heat</th></tr>'
            + "".join(rows) + "</table>")


def _legend(has_heat: bool, ranks: int) -> str:
    items = ['<span class="lg"><i class="sw step-sw"></i> step observed</span>',
             '<span class="lg"><i class="sw grey-sw"></i> grey: no complete data (reason on the step)</span>',
             '<span class="lg"><i class="sw line-sw"></i> touches (not "calls")</span>',
             '<span class="lg"><i class="sw pale-sw"></i> pale: the page\'s work or a call other steps make too</span>',
             '<span class="lg"><i class="sw dash-sw"></i> partial reading</span>',
             '<span class="lg"><i class="sw dot-sw"></i> step to store, pairs unknown</span>']
    if has_heat:
        items.append('<span class="lg"><i class="sw heat-sw"></i> darker blue = hotter in production (rank, see the number)</span>')
    return '<div class="legend">' + " ".join(items) + "</div>"


def _verify_panel(data) -> str:
    if not data["verify"]:
        return ""
    lines = []
    for v in data["verify"]:
        where = f'run "{v["run"]}"' if v["matched"] else "no run given matches this verify file: not drawn"
        verdicts = ", ".join(f"{k} {n}" for k, n in sorted(v["summary"].items()) if n) or "no flow"
        lines.append(f'<li><b>{_esc(v["component"])}</b> broken: {_esc(verdicts)} ({_esc(where)}). Select that component to see it.</li>')
    return "<h2>Failure layer (verify)</h2><ul>" + "".join(lines) + "</ul>"


_STYLE = """<style>
body{font:13px/1.4 system-ui,sans-serif;margin:16px;color:#1d2330;background:#fff}
h1{font-size:28px;margin:0}h2{font-size:14px;margin:14px 0 6px}.start{color:#586174;margin:2px 0 6px;font-size:13px}
.coverage{margin:4px 0 8px;padding:5px 8px;background:#fff6e0;border:1px solid #e6c36b;display:inline-block}
table.hdr{border-collapse:collapse;margin-bottom:8px}table.hdr td,table.hdr th{border:1px solid #cfd5df;padding:3px 8px;text-align:left;font-size:12px}
.legend{margin:6px 0}.lg{margin-right:14px;font-size:12px}.sw{display:inline-block;width:22px;height:10px;vertical-align:middle;margin-right:4px}
.step-sw{background:#e8f0fe;border:1px solid #5b7bd5}.grey-sw{background:#ececec;border:1px solid #aaa}
.line-sw{border-top:2px solid #5d6b82;height:0}.pale-sw{border-top:2px solid #c3cad6;height:0}.dash-sw{border-top:2px dashed #999;height:0}.dot-sw{border-top:2px dotted #8a6d3b;height:0}
.heat-sw{background:linear-gradient(90deg,#e8f0fe,#4e86d6);border:1px solid #5b7bd5}
.bar{margin:4px 0}button{font:12px system-ui}
.wrap{display:flex;gap:12px;align-items:flex-start}.mapbox{overflow:auto;flex:1 1 auto;border:1px solid #d9dee7;background:#fcfdff}
#panel{flex:0 0 360px;border:1px solid #d9dee7;padding:8px 10px;max-height:760px;overflow:auto;background:#fff}
#panel h2{margin-top:0}#panel table{border-collapse:collapse;width:100%;font-size:12px}#panel td,#panel th{border-bottom:1px solid #e3e7ee;padding:3px 4px;text-align:left;vertical-align:top}
#panel .sh{background:#f4f6fa;padding:4px 6px;margin:4px 0;font-size:12px}.hint{color:#586174}
svg{display:block}
text{font-size:12px;fill:#1d2330}text.col{font-weight:600;font-size:14px}text.page{fill:#586174;font-size:11px;font-style:italic}
text.note{fill:#6a7385;font-size:11px}text.note.hot{fill:#0d2f73;font-weight:600}text.blind{fill:#8a5a00;font-size:10px}text.nodata-l{fill:#7a5a00;font-size:11px;font-style:italic}
.step rect{fill:#e8f0fe;stroke:#5b7bd5}.step.grey rect{fill:#ececec;stroke:#aaa}.step.grey text.lbl{fill:#666}.step.nodata rect{fill:#f4f1e8;stroke:#c9b87a;stroke-dasharray:4 3}
.comp rect{fill:#fff;stroke:#35507c}.comp.db rect{fill:#f3f8ee;stroke:#5c7f3a}.comp.queue rect{fill:#fff6e6;stroke:#b36b00}.comp,.step,.entry{cursor:pointer}
.entry rect{fill:#f3f3f6;stroke:#8c93a3;stroke-dasharray:3 3}text.entry-n{fill:#4a5163}
.edge{fill:none;stroke:#5d6b82;opacity:.5;stroke-width:1.4}.edge.page{stroke:#c3cad6;opacity:.7}.edge.partial{stroke:#999;stroke-dasharray:5 4}.edge.direct{stroke:#8a6d3b;stroke-dasharray:2 3}
.edge.pair{stroke:#35507c;opacity:.6;stroke-width:1.8}
.dim{opacity:.12}.edge.sel{opacity:.95;stroke:#1f4fd8}.comp.sel rect,.entry.sel rect{stroke-width:3}
.v-confirmed rect{fill:#f8c9c4!important;stroke:#b3261e}.v-silent rect{fill:#fff3c4!important;stroke:#a07800}.v-consistent rect,.v-no_effect rect{fill:#d9efd9!important;stroke:#2e7d32}
.v-unexpected rect,.v-discovered rect{fill:#f2c9f2!important;stroke:#8a1c8a}.v-unknown rect{fill:#e2e2e2!important;stroke:#777}
</style>"""

_SCRIPT = """<script>
(function(){
var D=JSON.parse(document.getElementById('data').textContent),sel=null,heatOrder=false;
var svg=document.getElementById('map'),panel=document.getElementById('panel');
function all(q){return Array.prototype.slice.call(document.querySelectorAll(q))}
function esc(s){return String(s).replace(/[&<>"]/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]})}
function clear(){
  all('.dim,.sel').forEach(function(e){e.classList.remove('dim','sel')});
  all('.step').forEach(function(e){e.setAttribute('class',e.getAttribute('class').replace(/ ?v-\\S+/g,''))});
  sel=null;
}
function panelHtml(comp){
  var p=D.panel[comp],h='<h2>'+esc(comp)+'</h2>';
  if(p.entry)h+='<p class="hint">Entry layer: every observed step touches it, so it says nothing about one step.</p>';
  if(p.verify){h+='<p><b>Broken in a test run:</b> '+Object.keys(p.verify.summary).filter(function(k){return p.verify.summary[k]}).map(function(k){return esc(k)+' '+p.verify.summary[k]}).join(', ')+'</p>'}
  if(p.shared.length){h+='<div class="sh"><b>Calls shared by several steps</b> (the page\\'s traffic, not one step\\'s):<br>'+p.shared.map(function(s){return esc(s.call)+' — used by '+s.used_by+' steps, count '+s.count}).join('<br>')+'</div>'}
  h+='<table><tr><th>step</th><th>prod</th><th>verify</th></tr>';
  p.rows.forEach(function(r){
    var prod=r.count==null?'<span class="hint">'+(r.status==='observed'?'no step match':'no data')+'</span>':r.count+' · rank '+r.rank;
    var v=r.verdict?esc(r.verdict)+(r.impact?' / '+esc(r.impact):''):'';
    h+='<tr><td>'+esc(r.label)+'<br><span class="hint">'+esc(r.page)+'</span></td><td>'+prod+'</td><td>'+v+'</td></tr>'});
  return h+'</table>';
}
function pick(comp){
  if(sel===comp){clear();panel.innerHTML='<h2>Component panel</h2><p class="hint">Click a component to see which steps stand behind it.</p>';return}
  clear();sel=comp;
  var lit=D.lit[comp]||{steps:[],comps:[]};
  all('.step').forEach(function(e){if(lit.steps.indexOf(e.getAttribute('data-step'))<0)e.classList.add('dim')});
  all('.comp').forEach(function(e){var c=e.getAttribute('data-comp');if(lit.comps.indexOf(c)<0)e.classList.add('dim');else if(c===comp)e.classList.add('sel')});
  all('.entry-n').forEach(function(e){if(lit.comps.indexOf(e.getAttribute('data-comp'))<0)e.classList.add('dim')});
  all('.edge').forEach(function(e){var a=e.getAttribute('data-a'),b=e.getAttribute('data-b');
    var ok=(lit.steps.indexOf(a)>=0||lit.comps.indexOf(a)>=0)&&lit.comps.indexOf(b)>=0;e.classList.add(ok?'sel':'dim')});
  var v=D.verify.filter(function(x){return x.component===comp&&x.matched})[0];
  if(v)Object.keys(v.steps).forEach(function(id){var e=document.querySelector('.step[data-step="'+id+'"]');
    if(e&&lit.steps.indexOf(id)>=0)e.setAttribute('class',e.getAttribute('class')+' v-'+v.steps[id].verdict)});
  panel.innerHTML=panelHtml(comp);
}
all('.comp').forEach(function(e){e.addEventListener('click',function(){pick(e.getAttribute('data-comp'))})});
all('.entry-n').forEach(function(e){e.addEventListener('click',function(){pick(e.getAttribute('data-comp'))})});
all('.step').forEach(function(e){var g=D.comp_to_group[e.getAttribute('data-step')];if(!g)return;
  e.addEventListener('click',function(){var gr=D.groups.filter(function(x){return x.label===g})[0];
    panel.innerHTML='<h2>'+esc(g)+'</h2><p class="hint">Collapsed: the steps that pick one option of the same control on the same page.</p><ul>'+gr.members.map(function(m){return '<li>'+esc(m.label)+'</li>'}).join('')+'</ul>'})});
function place(order){
  all('.step').forEach(function(e){var id=e.getAttribute('data-step'),y=order[id],h=D.rows[id],r=e.querySelector('rect');
    var dy=y-parseFloat(e.getAttribute('data-y'));e.setAttribute('transform','translate(0,'+dy+')')});
  all('text[data-page]').forEach(function(e){e.style.display=heatOrder?'none':''});
  all('.edge[data-x1]').forEach(function(e){var id=e.getAttribute('data-a'),y1=order[id]+D.rows[id]/2,x1=+e.getAttribute('data-x1'),x2=+e.getAttribute('data-x2'),y2=+e.getAttribute('data-y2'),m=(x1+x2)/2;
    e.setAttribute('d','M'+x1+','+y1+' C'+m+','+y1+' '+m+','+y2+' '+x2+','+y2)});
}
var btn=document.getElementById('sortheat'),note=document.getElementById('sortnote');
btn.addEventListener('click',function(){heatOrder=!heatOrder;place(heatOrder?D.yheat:D.ypage);
  btn.textContent=heatOrder?'back to pages':'sort steps by heat';note.textContent=heatOrder?'hottest first; steps with no production match follow':''});
})();
</script>"""


def write(out_path, runs, verifies=(), heat_file=None, name: str = "", title: str = "") -> dict:
    data = build(runs, verifies=verifies, heat_file=heat_file, name=name)
    Path(out_path).write_text(render(data, title), encoding="utf-8", newline="\n")
    return data
