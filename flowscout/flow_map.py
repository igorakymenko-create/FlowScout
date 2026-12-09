"""`flowscout map`: one self-contained HTML page that draws what FlowScout already knows (first version, to decide
whether a map is useful in this form at all).

Three columns, left to right: UI steps (grouped by page) -> services -> databases and queues. The edges are what the
footprints say: a step TOUCHES a component (it does not necessarily call it: the footprint keeps sets, not the
parent/child relation). Three layers over it, each from data produced elsewhere and only READ here:

  heat    `RunResult.production_heat` (or a heat file, matched in memory): the width of a step's edges follows the
          step's RANK (decision D5 of Stage 4: counts and ranks, never percentages); the count is in the tooltip and
          in the `data-count` of the edge. A step the file does not match gets dashed edges and "no production match",
          never a zero.
  blast   `RunResult.blast` (or computed): which flows of which run touch a component.
  verify  one or more `verify.json`: what really happened to the flows of the component that was broken.

Honesty on the page itself: a step with no trace ids, no footprint, a partial / not found reading or a request that
had not finished is grey and says so (it is never left out); client (browser) telemetry is shown apart from the
backend; a queue carries a note that its consumers run in other traces and are not in the footprint.

Nothing here feeds identity, fingerprints, dedup or change detection. No network, no JavaScript library, no
timestamp of its own: the same input gives the same bytes. Labels of steps are shortened; no query string, request
body or response body is ever read.
"""
from __future__ import annotations

import html
import json
from pathlib import Path

from . import blast as blast_mod
from . import heat as heat_mod
from .models import RunResult

LABEL_MAX = 56
IMPACT_ORDER = ("broken", "degraded", "backend_only")
# what a step shows when a verify file is given: the strongest thing that happened to a flow through it
_VERDICT_RANK = {"confirmed": 0, "unexpected": 1, "discovered": 2, "silent": 3, "no_effect": 4, "consistent": 5, "unknown": 6}
LAYER_NOTES = (
    "A line means the step TOUCHES the component: the footprint is a set of what a request passed through, not who "
    "called whom. Service-to-service and service-to-database calls are not drawn.",
    "Heat is the rank of the step's call in the production file; the page never shows a percentage and an unmatched "
    "step is dashed, not zero.",
    "Consumers of a queue (e.g. Kafka `accounting`, `fraud-detection`) run in separate traces and are not in the "
    "footprint: a fault of a consumer cannot show here.",
    "A grey step was not observed (no trace ids, not read, partial, not found or a request still pending): its lack "
    "of lines proves nothing.",
)


def _short(text: str) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= LABEL_MAX else text[:LABEL_MAX - 1] + "…"


class MapError(ValueError):
    """The inputs cannot be drawn."""


def load_run(path) -> RunResult:
    try:
        return RunResult.from_json(json.loads((Path(path) / "flows.json").read_text(encoding="utf-8")))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise MapError(f"cannot read {path}/flows.json: {exc!r}") from exc


# ------------------------------------------------------------------------------------------------ the data model
def _heat_index(run) -> dict:
    """(label, flow id) -> the heat row of that step; only the rows of steps FlowScout ranked."""
    out = {}
    for row in ((run.production_heat or {}).get("steps") or []):
        for fid in row.get("flows", []):
            out.setdefault((row["label"], fid), row)
    return out


def build(runs: list[tuple[str, RunResult]], verifies=(), heat_file=None) -> dict:
    """The whole picture as plain data (what the page is drawn from, and what the tests read).
    `runs`: [(directory name shown on the page, RunResult)]."""
    if not runs:
        raise MapError("no run given")
    heat_data = None
    if heat_file is not None:
        heat_data = heat_mod.load_heat_file(heat_file)
    steps: dict[tuple, dict] = {}
    pages: list[str] = []
    components: dict[str, dict] = {}
    client: dict[str, int] = {}
    blast_per_run = {}
    heat_per_run = {}
    for run_name, run in runs:
        if heat_data is not None and not run.production_heat:
            run.production_heat = heat_mod.analyze(run, heat_data)
        index = _heat_index(run)
        heat_per_run[run_name] = run.production_heat or None
        try:
            blast_per_run[run_name] = run.blast or blast_mod.analyze(run)
        except blast_mod.BlastError:
            blast_per_run[run_name] = None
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
                fp = t.backend_footprint or {}
                step = steps.setdefault(key, {
                    "page": page, "label": _short(t.action_label), "components": set(), "client": set(),
                    "why": why or "", "observed": False, "flows": {}, "heat": None, "statuses": set()})
                step["flows"].setdefault(run_name, [])
                if flow.id not in step["flows"][run_name]:
                    step["flows"][run_name].append(flow.id)
                step["components"] |= seen
                step["client"] |= set(fp.get("client_services") or [])
                if fp.get("status"):
                    step["statuses"].add(fp["status"])
                if not why:
                    step["observed"], step["why"] = True, ""          # one complete reading anywhere is enough
                elif not step["observed"] and not step["why"]:
                    step["why"] = why
                row = index.get((t.action_label, flow.id))
                if row is not None and step["heat"] is None:
                    step["heat"] = {k: row.get(k) for k in ("call", "count", "confidence", "route", "shared_by", "note")}
                    step["heat"]["run"] = run_name
        for st in steps.values():
            for c in st["components"]:
                components.setdefault(c, {"id": c, "kind": c.split(":", 1)[0], "steps": set()})
            for c in st["client"]:
                client[c] = client.get(c, 0) + 1
    # components get their steps once all steps are known
    ordered_keys = sorted(steps, key=lambda k: (pages.index(k[0]), list(steps).index(k)))
    for n, key in enumerate(ordered_keys):
        steps[key]["id"] = f"s{n}"
        for c in steps[key]["components"]:
            components[c]["steps"].add(f"s{n}")
    # heat ranks (ties share one), over the matched steps shown on this map
    matched = sorted({s["heat"]["count"] for s in steps.values()
                      if s["heat"] and s["heat"].get("confidence") in ("high", "medium") and s["heat"].get("count") is not None},
                     reverse=True)
    for s in steps.values():
        h = s["heat"]
        if h and h.get("confidence") in ("high", "medium") and h.get("count") is not None:
            h["rank"] = matched.index(h["count"]) + 1
        elif h:
            h["rank"] = None
    return {
        "runs": [{"name": name, "project": run.project, "start_url": run.start_url, "started_at": run.started_at,
                  "built_by": run.built_by or {}, "otel_status": run.otel_status,
                  "heat": _heat_summary(heat_per_run[name]), "flows": sum(1 for f in run.flows if f.status.value == "unique")}
                 for name, run in runs],
        "pages": pages,
        "steps": [steps[k] for k in ordered_keys],
        "components": [components[c] for c in sorted(components)],
        "client": [{"name": n, "steps": client[n]} for n in sorted(client)],
        "ranks": len(matched),
        "blast": {name: _blast_summary(b) for name, b in blast_per_run.items()},
        "verify": _verify_layers(verifies, runs, steps),
    }


def _heat_summary(ph):
    if not ph:
        return None
    return {"source": ph.get("source", ""), "period": ph.get("period") or {}, "sampled": ph.get("sampled"),
            "warnings": list(ph.get("warnings") or [])}


def _blast_summary(b):
    if not b:
        return None
    return {c["id"]: {"touched": c["touched_total"], "unknown": c["unknown_total"], "untouched": c["untouched_total"],
                      "ubiquitous": c["ubiquitous"], "coarse": c["coarse"]} for c in b["components"]}


def _verify_layers(verifies, runs, steps) -> list[dict]:
    """For each verify.json: the component that was broken and, per step, what happened to the flows through it."""
    out = []
    for path in verifies:
        try:
            v = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise MapError(f"cannot read {path}: {exc!r}") from exc
        ref = ((v.get("inputs") or {}).get("reference") or {}).get("run", "")
        run_name = next((n for n, _ in runs if _same_dir(n, ref)), None)
        per_step: dict[str, dict] = {}
        if run_name is not None:
            flow_result = {f["flow_id"]: f for f in v.get("flows", [])}
            for st in steps.values():
                hits = [flow_result[f] for f in st["flows"].get(run_name, []) if f in flow_result]
                if hits:
                    best = min(hits, key=lambda r: (_VERDICT_RANK.get(r["verdict"], 9),
                                                    IMPACT_ORDER.index(r["impact"]) if r.get("impact") in IMPACT_ORDER else 9))
                    per_step[st["id"]] = {"verdict": best["verdict"], "impact": best.get("impact") or ""}
        out.append({"component": v.get("component", ""), "run": run_name, "reference": ref,
                    "summary": (v.get("summary") or {}).get("verdicts", {}), "steps": per_step,
                    "matched": run_name is not None})
    return sorted(out, key=lambda x: x["component"])


def _same_dir(a: str, b: str) -> bool:
    norm = lambda p: str(p).replace("\\", "/").rstrip("/").lower()    # noqa: E731
    return bool(a) and bool(b) and norm(a) == norm(b)


# ----------------------------------------------------------------------------------------------------- drawing
ROW = 30
STEP_X, STEP_W = 16, 330
SVC_X, SVC_W = 560, 200
STORE_X, STORE_W = 930, 240
WIDTH = 1200


def _layout(data: dict) -> dict:
    """Deterministic positions. Steps in page order; services and stores ordered by the mean row of the steps that
    touch them (one barycentre pass), ties by name."""
    y, rows, pages_y = 70, {}, {}
    for page in data["pages"]:
        in_page = [s for s in data["steps"] if s["page"] == page]
        if not in_page:
            continue
        pages_y[page] = y
        y += 22
        for s in in_page:
            rows[s["id"]] = y
            y += ROW
        y += 8
    height_steps = y
    step_y = {sid: v + ROW / 2 - 6 for sid, v in rows.items()}

    def order(kind_set, ):
        comps = [c for c in data["components"] if c["kind"] in kind_set]
        def bary(c):
            ys = [step_y[s] for s in c["steps"] if s in step_y]
            return (sum(ys) / len(ys) if ys else 1e9, c["id"])
        return sorted(comps, key=bary)
    services = order({"service"})
    stores = order({"db", "queue"})
    svc_y = {c["id"]: 80 + i * ROW for i, c in enumerate(services)}
    store_y = {c["id"]: 80 + i * (ROW + 18) for i, c in enumerate(stores)}
    bottom = max([height_steps] + [80 + len(services) * ROW + 130] + [80 + len(stores) * (ROW + 14) + 20])
    return {"rows": rows, "step_y": step_y, "pages_y": pages_y, "svc_y": svc_y, "store_y": store_y,
            "height": bottom + 40, "services": services, "stores": stores}


def _edge_width(step, ranks) -> float:
    h = step["heat"]
    if not h or h.get("rank") is None:
        return 1.2
    if ranks <= 1:
        return 4.0
    return round(2.0 + 4.0 * (ranks - h["rank"]) / (ranks - 1), 2)


def _esc(x) -> str:
    return html.escape(str(x), quote=True)


def _step_note(step) -> str:
    """What the grey says: nothing was seen at all, or only part of it (what was seen stays on the map)."""
    if not step["components"]:
        return "not observed: no trace ids" if "no trace ids" in step["why"] else "not observed"
    return "partial: " + ("request pending" if "not finished" in step["why"] else step["why"].split(":")[0])


def _verdict_text(layer) -> str:
    return ", ".join(f"{k} {v}" for k, v in sorted(layer["summary"].items()) if v)


def render(data: dict, title: str = "FlowScout map") -> str:
    lay = _layout(data)
    comp_y = {**lay["svc_y"], **lay["store_y"]}
    comp_x = {c["id"]: (SVC_X if c["kind"] == "service" else STORE_X) for c in data["components"]}
    has_heat = any(s["heat"] for s in data["steps"])
    ranks = data["ranks"]
    out = []
    out.append("<!DOCTYPE html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">")
    out.append(f"<title>{_esc(title)}</title>")
    out.append(_STYLE)
    out.append("</head><body>")
    out.append(f"<h1>{_esc(title)}</h1>")
    out.append(_header(data))
    out.append(_legend(has_heat))
    out.append(f'<label class="tgl"><input type="checkbox" id="showclient" checked> browser telemetry</label>')
    out.append(f'<svg id="map" xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{lay["height"]}" '
               f'viewBox="0 0 {WIDTH} {lay["height"]}" role="img" aria-label="flow map">')
    out.append(f'<text class="col" x="{STEP_X}" y="30">UI steps (by page)</text>'
               f'<text class="col" x="{SVC_X}" y="30">services</text>'
               f'<text class="col" x="{STORE_X}" y="30">databases and queues</text>')
    # edges first, so boxes sit on top
    out.append('<g id="edges">')
    for s in data["steps"]:
        sy = lay["step_y"][s["id"]]
        for cid in sorted(s["components"]):
            if cid not in comp_y:
                continue
            x1, x2, y2 = STEP_X + STEP_W, comp_x[cid], comp_y[cid] + 8
            mid = (x1 + x2) / 2
            cls = "edge"
            if not s["observed"]:
                cls += " partial"
            elif has_heat and (not s["heat"] or s["heat"].get("rank") is None):
                cls += " nomatch"
            width = _edge_width(s, ranks) if has_heat else 1.2
            h = s["heat"] or {}
            tip = f'{s["label"]} → {cid}'
            if has_heat:
                tip += (f' | production count {h["count"]} (rank {h["rank"]}, {h.get("confidence")})'
                        if h.get("rank") is not None else " | no production match")
            out.append(f'<path class="{cls}" data-step="{s["id"]}" data-comp="{_esc(cid)}" '
                       f'data-count="{"" if h.get("rank") is None else h["count"]}" '
                       f'data-rank="{"" if h.get("rank") is None else h["rank"]}" stroke-width="{width}" '
                       f'd="M{x1},{sy} C{mid},{sy} {mid},{y2} {x2},{y2}"><title>{_esc(tip)}</title></path>')
    out.append("</g>")
    # steps
    out.append('<g id="steps">')
    for page, py in lay["pages_y"].items():
        out.append(f'<text class="page" x="{STEP_X}" y="{py + 14}">{_esc(page)}</text>')
    for s in data["steps"]:
        y = lay["rows"][s["id"]]
        cls = "step" if s["observed"] else "step grey"
        h = s["heat"]
        tip = f'{s["label"]}\nflows: ' + "; ".join(f"{r}: {', '.join(map(str, f))}" for r, f in sorted(s["flows"].items()))
        if not s["observed"]:
            tip += f'\nnot observed: {s["why"] or "no footprint"}'
        if h:
            tip += (f'\nproduction: {h.get("call")} count {h["count"]} rank {h["rank"]}' if h.get("rank") is not None
                    else "\nno production match")
        out.append(f'<g class="{cls}" data-step="{s["id"]}"><rect x="{STEP_X}" y="{y}" width="{STEP_W}" height="{ROW - 6}" rx="4"/>'
                   f'<text x="{STEP_X + 8}" y="{y + 15}">{_esc(s["label"])}</text>'
                   + (f'<text class="note" x="{STEP_X + STEP_W - 6}" y="{y + 15}" text-anchor="end">{_esc(_step_note(s))}</text>'
                      if not s["observed"] else "")
                   + f'<title>{_esc(tip)}</title></g>')
    out.append("</g>")
    # components
    out.append('<g id="components">')
    for c in lay["services"] + lay["stores"]:
        x = comp_x[c["id"]]
        w = SVC_W if c["kind"] == "service" else STORE_W
        y = comp_y[c["id"]]
        name = c["id"].split(":", 1)[1]
        blast_lines = []
        for rname, b in sorted((data["blast"] or {}).items()):
            if b and c["id"] in b:
                e = b[c["id"]]
                blast_lines.append(f'{rname}: touched by {e["touched"]} flow(s), unknown {e["unknown"]}, not touched {e["untouched"]}')
        tip = f'{c["id"]}\nin {len(c["steps"])} step(s)' + "".join("\n" + ln for ln in blast_lines)
        out.append(f'<g class="comp {c["kind"]}" data-comp="{_esc(c["id"])}"><rect x="{x}" y="{y}" width="{w}" height="{ROW - 2 + (10 if c["kind"] == "queue" else 0)}" rx="4"/>'
                   f'<text x="{x + 8}" y="{y + 16}">{_esc(name)}</text><title>{_esc(tip)}</title></g>')
        if c["kind"] == "queue":
            out.append(f'<text class="blind" x="{x + 8}" y="{y + 33}">consumers in separate traces, not in the footprint</text>')
    out.append("</g>")
    # client telemetry, apart from the backend
    if data["client"]:
        cy = 80 + len(lay["services"]) * ROW + 30
        out.append(f'<g id="client"><text class="col" x="{SVC_X}" y="{cy}">browser telemetry (not backend)</text>')
        for i, cl in enumerate(data["client"]):
            out.append(f'<g class="clientbox"><rect x="{SVC_X}" y="{cy + 8 + i * ROW}" width="{SVC_W}" height="{ROW - 6}" rx="4"/>'
                       f'<text x="{SVC_X + 8}" y="{cy + 24 + i * ROW}">{_esc(cl["name"])}</text>'
                       f'<title>{_esc(cl["name"])}: browser SDK, seen in {cl["steps"]} step(s); not a component that can be stopped</title></g>')
        out.append("</g>")
    out.append("</svg>")
    out.append('<div id="info">Click a component to highlight the steps that touch it; click again to clear.</div>')
    out.append(_verify_panel(data))
    out.append("<h2>What this map does not show</h2><ul>" + "".join(f"<li>{_esc(n)}</li>" for n in LAYER_NOTES) + "</ul>")
    out.append(f'<script id="data" type="application/json">{_data_json(data)}</script>')
    out.append(_SCRIPT)
    out.append("</body></html>\n")
    return "\n".join(out)


def _data_json(data: dict) -> str:
    slim = {"verify": data["verify"], "components": {c["id"]: sorted(c["steps"]) for c in data["components"]}}
    return json.dumps(slim, sort_keys=True).replace("</", "<\\/")


def _header(data: dict) -> str:
    rows = []
    for r in data["runs"]:
        b = r["built_by"]
        build = (f'{b.get("version", "?")} @ {b.get("commit") or "unknown"}' if b else "no build recorded") + (
            f' (code {b["code_hash"][:12]})' if b.get("code_hash") else (" (no code hash: older run)" if b else ""))
        heat = r["heat"]
        heat_txt = ("no heat file" if not heat else f'heat: {heat["source"] or "?"}, period {heat["period"].get("from") or "?"} to '
                    f'{heat["period"].get("to") or "?"}' + (", sampled" if heat["sampled"] else ""))
        rows.append(f'<tr><td>{_esc(Path(r["name"]).name)}</td><td>{_esc(r["project"])}</td><td>{_esc(r["started_at"] or "")}</td>'
                    f'<td>{_esc(build)}</td><td>{r["flows"]} unique flows</td><td>{_esc(r["otel_status"] or "")}</td><td>{_esc(heat_txt)}</td></tr>')
    return ('<table class="hdr"><tr><th>run</th><th>project</th><th>started</th><th>FlowScout build</th><th>flows</th>'
            '<th>footprint</th><th>heat</th></tr>' + "".join(rows) + "</table>")


def _legend(has_heat: bool) -> str:
    items = ['<span class="lg"><i class="sw step-sw"></i> step observed</span>',
             '<span class="lg"><i class="sw grey-sw"></i> not observed (reason in the tooltip)</span>',
             '<span class="lg"><i class="sw line-sw"></i> touches (not "calls")</span>',
             '<span class="lg"><i class="sw dash-sw"></i> partial reading</span>']
    if has_heat:
        items.append('<span class="lg"><i class="sw wide-sw"></i> wider = higher production rank (count in the tooltip)</span>')
        items.append('<span class="lg"><i class="sw nomatch-sw"></i> dotted = no production match</span>')
    return '<div class="legend">' + " ".join(items) + "</div>"


def _verify_panel(data: dict) -> str:
    if not data["verify"]:
        return ""
    lines = []
    for v in data["verify"]:
        where = f'run {v["run"]}' if v["matched"] else "no run given matches this verify file's reference run: not drawn"
        lines.append(f'<li><b>{_esc(v["component"])}</b> broken: {_esc(_verdict_text(v) or "no flow")} ({_esc(where)}). '
                     f'Click that component to colour the steps.</li>')
    return "<h2>Failure layer (verify)</h2><ul>" + "".join(lines) + "</ul>"


_STYLE = """<style>
body{font:13px/1.4 system-ui,sans-serif;margin:16px;color:#1d2330;background:#fff}
h1{font-size:18px;margin:0 0 8px}h2{font-size:14px;margin:18px 0 6px}
table.hdr{border-collapse:collapse;margin-bottom:8px}table.hdr td,table.hdr th{border:1px solid #cfd5df;padding:3px 8px;text-align:left;font-size:12px}
.legend{margin:6px 0}.lg{margin-right:14px;font-size:12px}.sw{display:inline-block;width:22px;height:10px;vertical-align:middle;margin-right:4px}
.step-sw{background:#e8f0fe;border:1px solid #5b7bd5}.grey-sw{background:#ececec;border:1px solid #aaa}
.line-sw{border-top:2px solid #7a869a;height:0}.dash-sw{border-top:2px dashed #999;height:0}.wide-sw{border-top:5px solid #7a869a;height:0}.nomatch-sw{border-top:2px dotted #b36b00;height:0}
.tgl{font-size:12px;margin-left:8px}
svg{display:block;border:1px solid #d9dee7;margin-top:6px;background:#fcfdff}
text{font-size:12px;fill:#1d2330}text.col{font-weight:600;font-size:13px}text.page{fill:#586174;font-size:11px;font-style:italic}text.note{fill:#777;font-size:10px}text.blind{fill:#8a5a00;font-size:10px}
.step rect{fill:#e8f0fe;stroke:#5b7bd5}.step.grey rect{fill:#ececec;stroke:#aaa}.step.grey text{fill:#666}
.comp rect{fill:#fff;stroke:#35507c}.comp.db rect{fill:#f3f8ee;stroke:#5c7f3a}.comp.queue rect{fill:#fff6e6;stroke:#b36b00}.comp{cursor:pointer}
.clientbox rect{fill:#f4f0fa;stroke:#8a72b0}.hide{display:none}
.edge{fill:none;stroke:#7a869a;opacity:.45}.edge.partial{stroke:#999;stroke-dasharray:5 4}.edge.nomatch{stroke:#b36b00;stroke-dasharray:2 3}
.dim{opacity:.12}.edge.sel{opacity:.95;stroke:#1f4fd8}.comp.sel rect{stroke-width:3}
.v-confirmed rect{fill:#f8c9c4;stroke:#b3261e}.v-silent rect{fill:#fff3c4;stroke:#a07800}.v-consistent rect,.v-no_effect rect{fill:#d9efd9;stroke:#2e7d32}
.v-unexpected rect,.v-discovered rect{fill:#f2c9f2;stroke:#8a1c8a}.v-unknown rect{fill:#e2e2e2;stroke:#777}
#info{margin:6px 0;color:#444}
</style>"""

_SCRIPT = """<script>
(function(){
var D=JSON.parse(document.getElementById('data').textContent);
var info=document.getElementById('info'),sel=null;
function clear(){
  document.querySelectorAll('.dim,.sel').forEach(function(e){e.classList.remove('dim','sel')});
  document.querySelectorAll('.step').forEach(function(e){e.setAttribute('class',e.getAttribute('class').replace(/ ?v-\\S+/g,''))});
  sel=null;
}
function pick(comp){
  if(sel===comp){clear();info.textContent='Click a component to highlight the steps that touch it; click again to clear.';return}
  clear();sel=comp;
  var steps=D.components[comp]||[];
  document.querySelectorAll('.edge').forEach(function(e){e.classList.add(e.getAttribute('data-comp')===comp?'sel':'dim')});
  document.querySelectorAll('.step').forEach(function(e){if(steps.indexOf(e.getAttribute('data-step'))<0)e.classList.add('dim')});
  document.querySelectorAll('.comp').forEach(function(e){if(e.getAttribute('data-comp')===comp)e.classList.add('sel')});
  var v=D.verify.filter(function(x){return x.component===comp})[0],txt=comp+': touched by '+steps.length+' step(s).';
  if(v){
    Object.keys(v.steps).forEach(function(id){var e=document.querySelector('.step[data-step="'+id+'"]');
      if(e&&steps.indexOf(id)>=0)e.setAttribute('class',e.getAttribute('class')+' v-'+v.steps[id].verdict)});
    txt+=' Verify: colour = verdict of the flows through the step (red confirmed, yellow silent, green consistent / no effect, purple unexpected / discovered, grey unknown).';
  }
  info.textContent=txt;
}
document.querySelectorAll('.comp').forEach(function(e){e.addEventListener('click',function(){pick(e.getAttribute('data-comp'))})});
var cb=document.getElementById('showclient');
if(cb)cb.addEventListener('change',function(){var g=document.getElementById('client');if(g)g.classList.toggle('hide',!cb.checked)});
})();
</script>"""


def write(out_path, runs, verifies=(), heat_file=None, title="FlowScout map") -> dict:
    data = build(runs, verifies=verifies, heat_file=heat_file)
    Path(out_path).write_text(render(data, title), encoding="utf-8", newline="\n")
    return data
