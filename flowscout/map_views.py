"""The map as two views in one file (plan: map in two views).

  Routes                  what the crawler found: every route as a row of steps, left to right; per step the services it
                          touches (names only), its own number, its fault colour; per route its sessions, its fault effects.
  Architecture & load     what the traffic file found: services, databases and queues in layers by call direction, with the
                          load of each, who calls whom, the fault tests made on each component.

Nothing is counted here: every number is a field `flow_map.build` already produced. The two views are linked by clicks: a
component lists the routes and steps that touch it and opens Routes with them lit; a step lists its services and opens
Architecture with them lit. Fonts are never scaled down: both views are laid out in real pixels and scroll sideways.
"""
from __future__ import annotations

import json

from . import cascade
from . import flow_map as fm
from . import map_load

W = 290                                 # width of a component box
GAP_X, GAP_Y, PAD = 110, 18, 24         # between layers, between boxes in a layer, around the drawing
LINE = 18                               # one line of text in a box (13 px text)
HEAD = 30                               # the name line
BAR = 10
MIN_FONT_PX = 12                        # nothing on the page is set smaller (a test reads the style)


# ----------------------------------------------------------------------------------------------- layers (Architecture)
def edges_of(data: dict) -> dict:
    """Every line of the Architecture view as {(from, to): {"n": count or None, "kind": "call"|"store"|"consume"}}, from
    the traffic file's calls, the files' service-to-store pairs and the queue consumers: nothing from the crawl but the pairs."""
    load = data["load"]
    ids = {c["id"] for c in data["components"]} | {x["id"] for x in (load["outside"] if load else [])}
    out: dict = {}
    for (a, b), n in sorted(((load or {}).get("calls") or {}).items()):
        if a in ids and b in ids:
            out[(a, b)] = {"n": n, "kind": "call"}
    stores = [tuple(p) for p in data["pairs"]] + (sorted(set(load["edges"]) - {tuple(p) for p in data["pairs"]}) if load else [])
    for a, b in stores:
        if a in ids and b in ids:
            out[(a, b)] = {"n": load["edges"].get((a, b)) if load else None, "kind": "store"}
    for (q, s), n in sorted(((load or {}).get("consumed") or {}).items()):
        if q in ids and s in ids:
            out[(q, s)] = {"n": n, "kind": "consume"}
    return out


def layers(nodes: list, edges, first: set) -> tuple[dict, set]:
    """(layer of each node, the edges that go back). Deterministic: the order of every visit is by name, the entry services
    first. A cycle is cut at the edge that closes it on the first depth-first path; that edge is drawn going back, and
    does not count for the layer of anything. The layer of a node is the longest path to it from a node nobody calls."""
    out: dict = {n: [] for n in nodes}
    for a, b in sorted(edges):
        if a in out and b in out and a != b:
            out[a].append(b)
    state, back = {}, set()

    def visit(u):
        state[u] = 1
        for v in out[u]:
            if state.get(v) == 1:
                back.add((u, v))
            elif v not in state:
                visit(v)
        state[u] = 2

    for n in sorted(nodes, key=lambda n: (n not in first, n)):
        if n not in state:
            visit(n)
    preds: dict = {n: [] for n in nodes}
    for a in nodes:
        for b in out[a]:
            if (a, b) not in back:
                preds[b].append(a)
    layer: dict = {}

    def depth(n):
        if n not in layer:
            layer[n] = 0 if not preds[n] else 1 + max(depth(p) for p in preds[n])
        return layer[n]

    for n in sorted(nodes):
        depth(n)
    return layer, back


def order_in_layers(layer: dict, edges, back: set, first: set) -> list[list]:
    """The nodes of each layer top to bottom: first by (entry, name), then one pass down and one up by the mean place of
    the neighbours (barycentre), ties by name. The same input gives the same order."""
    count = max(layer.values(), default=-1) + 1
    cols = [sorted([n for n in layer if layer[n] == k], key=lambda n: (n not in first, n)) for k in range(count)]
    live = [(a, b) for a, b in edges if (a, b) not in back and a in layer and b in layer]

    def place():
        return {n: i for col in cols for i, n in enumerate(col)}

    for direction in ("down", "up"):
        ks = range(1, count) if direction == "down" else range(count - 2, -1, -1)
        for k in ks:
            at = place()
            near = (lambda n: [a for a, b in live if b == n]) if direction == "down" else (lambda n: [b for a, b in live if a == n])

            def centre(n):
                ys = [at[m] for m in near(n)]
                return (sum(ys) / len(ys) if ys else at[n], n)
            cols[k] = sorted(cols[k], key=centre)
    return cols


def box_lines(data: dict, c: dict, tested: bool) -> list[tuple[str, str]]:
    """The lines of a component box: (class, text). The same words as the old map's, in one list so the height is exact."""
    lines = []
    if c.get("critical"):
        lines.append(("tag", "used by every page"))
    if c["kind"] == "queue":
        lines += [("blind", "consumers in separate traces,"), ("blind", "not in the footprint")]   # two lines: the box is 290 px wide
    lines += [("entry", t) for t in (c.get("entry") or ())]
    load = c.get("load")
    if load:
        lines += [("load", t) for t in load["lines"]]
    return lines


def box_height(lines, c) -> int:
    load = c.get("load")
    return HEAD + LINE * len(lines) + (BAR if load and load.get("share") is not None else 0) + 8


def arch_layout(data: dict) -> dict:
    """Positions of every box of the Architecture view, and the lines between them."""
    tested = {x["component"] for x in data["experiments"]}
    edges = edges_of(data)
    outside = (data["load"] or {}).get("outside") or []
    outside_ids = {x["id"] for x in outside}
    comps = {c["id"]: c for c in data["components"]}
    nodes = sorted(comps)
    entry = {c for c in nodes if fm._is_entry(data, c)}
    layer, back = layers(nodes, [e for e in edges if e[0] in comps and e[1] in comps], entry)
    cols = order_in_layers(layer, [e for e in edges if e[0] in comps and e[1] in comps], back, entry)
    lines = {n: box_lines(data, comps[n], n in tested) for n in nodes}
    height = {n: box_height(lines[n], comps[n]) for n in nodes}
    pos, bottom = {}, 0
    for k, col in enumerate(cols):
        y = PAD + 8
        for n in col:
            pos[n] = (PAD + k * (W + GAP_X), y)
            y += height[n] + GAP_Y
        bottom = max(bottom, y)
    width = PAD * 2 + max(len(cols), 1) * W + max(len(cols) - 1, 0) * GAP_X
    frame = None
    if outside:
        per_row = max(1, (width - PAD * 2 + GAP_X) // (W + GAP_X))
        top = bottom + 14
        x0, y = PAD, top + 56
        row_h = 0
        for i, x in enumerate(outside):
            if i and i % per_row == 0:
                y += row_h + GAP_Y
                row_h = 0
            c = {"id": x["id"], "kind": x["id"].split(":", 1)[0], "load": x, "entry": (), "critical": False}
            lines[x["id"]] = [("load", t) for t in x["lines"]]
            height[x["id"]] = box_height(lines[x["id"]], c)
            comps.setdefault(x["id"], c)
            pos[x["id"]] = (x0 + (i % per_row) * (W + GAP_X), y)
            row_h = max(row_h, height[x["id"]])
        frame = (top, y + row_h - top + 10)
        bottom = y + row_h + 20
    return {"pos": pos, "lines": lines, "height": height, "back": back, "edges": edges, "width": width,
            "bottom": bottom + PAD, "frame": frame, "tested": tested, "layer": layer, "comps": comps, "outside": outside_ids}


# ----------------------------------------------------------------------------------------------- drawing
def _bez(p, t):
    (x0, y0), (x1, y1), (x2, y2), (x3, y3) = p
    u = 1 - t
    return (u ** 3 * x0 + 3 * u * u * t * x1 + 3 * u * t * t * x2 + t ** 3 * x3,
            u ** 3 * y0 + 3 * u * u * t * y1 + 3 * u * t * t * y2 + t ** 3 * y3)


LABEL_H = 20


def label_spot(points, text, boxes, placed):
    """Where an edge's count label goes: a point on the line whose label rectangle touches no box and no label already placed,
    the nearest to the middle of the line. A line that runs behind a box (it crosses layers) gets its label in a gap between columns.
    Returns (x, y, free, rectangle): free is False only when no spot on the line is clear (the least-covered one is used)."""
    w = 8.4 * len(text) + 12
    best, best_key = None, None
    for t in sorted((k / 100 for k in range(4, 97)), key=lambda k: abs(k - 0.5)):
        for dy in (0, -13, 13, -26, 26):                     # on the line, or just above / below it
            x, y = _bez(points, t)
            y += dy
            r = (x - w / 2, y - LABEL_H / 2, x + w / 2, y + LABEL_H / 2)
            hit = 10 * sum(1 for b in boxes if r[0] < b[2] and r[2] > b[0] and r[1] < b[3] and r[3] > b[1])     # under a box is worse than
            hit += sum(1 for b in placed if r[0] < b[2] and r[2] > b[0] and r[1] < b[3] and r[3] > b[1])      # over another label
            key = (hit, abs(t - 0.5) + abs(dy) / 100)
            if best_key is None or key < best_key:
                best, best_key = (x, y, r), key
        if best_key[0] == 0:
            break
    x, y, r = best
    return x, y, best_key[0] == 0, r


def _arch_edges(data, lay) -> tuple[str, str]:
    """The lines (drawn under the boxes) and their count labels (drawn over the boxes, shown when the line is selected)."""
    load = data["load"]
    calls = [e["n"] for e in lay["edges"].values() if e["kind"] == "call"]
    others = [e["n"] for e in lay["edges"].values() if e["kind"] != "call" and e["n"] is not None]
    busy = {"call": max(calls, default=0), "store": max(others, default=0), "consume": max(others, default=0)}
    boxes = [(x - 3, y - 3, x + W + 3, y + lay["height"][c] + 3) for c, (x, y) in lay["pos"].items()]
    out, labels, placed = [], [], []
    for (a, b), e in sorted(lay["edges"].items()):
        if a not in lay["pos"] or b not in lay["pos"]:
            continue
        (xa, ya), (xb, yb) = lay["pos"][a], lay["pos"][b]
        ya += min(lay["height"][a], 60) / 2
        yb += min(lay["height"][b], 60) / 2
        back = (a, b) in lay["back"]
        if back or xb <= xa:
            x1, x2 = xa + W, xb
            pts = [(x1, ya), (x1 + 70, ya - 40), (x2 - 70, yb - 40), (x2, yb)]
        else:
            x1, x2 = xa + W, xb - 2
            mid = (x1 + x2) / 2
            pts = [(x1, ya), (mid, ya), (mid, yb), (x2, yb)]
        path = f"M{pts[0][0]:.0f},{pts[0][1]:.0f} C" + " ".join(f"{x:.0f},{y:.0f}" for x, y in pts[1:])
        n = e["n"]
        width = f" w{map_load.edge_step(n, busy[e['kind']])}" if n is not None and busy[e["kind"]] else ""
        verb = {"call": "calls", "store": "uses", "consume": "consumes"}[e["kind"]]
        said = f": {n:,} {load['when']}" if n is not None and load else ""
        words = (f"{n:,}" if n is not None else "") + (" · cycle" if back else "")
        out.append(f'<g class="eg {e["kind"]}{width}{" back" if back else ""}" data-a="{fm._esc(a)}" data-b="{fm._esc(b)}">'
                   f'<path class="edge" d="{path}" marker-end="url(#arrow)">'
                   f'<title>{fm._esc(a)} {verb} {fm._esc(b)}{fm._esc(said)}{" (a cycle: this line goes back)" if back else ""}</title></path></g>')
        if words:
            near = [r for r, ends in placed if ends & {a, b}]       # only labels that can be on screen with this one (a selection shows the lines of one component)
            lx, ly, free, rect = label_spot(pts, words, boxes, near)
            placed.append((rect, {a, b}))
            labels.append(f'<g class="el" data-a="{fm._esc(a)}" data-b="{fm._esc(b)}" data-free="{int(free)}">'
                          f'<text class="elabel" x="{lx:.0f}" y="{ly + 5:.0f}" text-anchor="middle">{fm._esc(words)}</text></g>')
    return "".join(out), "".join(labels)


def _box(data, lay, cid) -> str:
    c = lay["comps"][cid]
    x, y = lay["pos"][cid]
    h = lay["height"][cid]
    name = cid.split(":", 1)[1]
    outside = cid in lay["outside"]
    cls = f'comp {c["kind"]}{" crit" if c.get("critical") else ""}{" outbox" if outside else ""}'
    tip = [cid]
    if c["kind"] != "service":
        users = fm._users_of_store(data, cid)
        if users:
            tip.append("used by service(s): " + ", ".join(u.split(":", 1)[1] for u in users))
    if not outside:
        tip.append(f"touched by {len(c['steps'])} step(s)")
        tip += [fm._blast_words(label, b[cid]) for label, b in sorted((data["blast"] or {}).items()) if b and cid in b]
    tip += (c.get("load") or {}).get("detail", []) if not outside else [c["load"]["text"]]
    kind = c["kind"]
    rx = {"queue": 26, "db": 3}.get(kind, 5)
    parts = [f'<g class="{cls}" data-comp="{fm._esc(cid)}"><rect class="b" x="{x}" y="{y}" width="{W}" height="{h}" rx="{rx}"/>']
    if kind == "db":                                   # a cylinder: the top is an ellipse
        parts.append(f'<ellipse class="cap" cx="{x + W / 2}" cy="{y + 6}" rx="{W / 2}" ry="6"/>')
    elif kind == "queue":                              # a queue: slots at the right end of the name line
        parts += [f'<rect class="slot" x="{x + W - 112 + 12 * i}" y="{y + 9}" width="8" height="14" rx="2"/>' for i in range(4)]
    word = {"db": "database", "queue": "queue"}.get(kind, "")
    parts.append(f'<text class="name" x="{x + (16 if kind == "queue" else 10)}" y="{y + (26 if kind == "db" else 21)}">{fm._esc(name)}</text>')
    if word:
        parts.append(f'<text class="kind" x="{x + W - (18 if kind == "queue" else 10)}" y="{y + (21 if kind == "queue" else 26)}" text-anchor="end">{word}</text>')
    ly = y + HEAD
    load = c.get("load")
    first, n_sum = (load or {}).get("call_at") or (0, 0)             # the summary of the service calls: a selection rewrites it
    at = 0
    for kind, text in lay["lines"][cid]:
        ly += LINE
        mark = ""
        if kind == "load":
            mark = " data-sum" if first <= at < first + n_sum else ""
            at += 1
        parts.append(f'<text class="{kind}" x="{x + (16 if c["kind"] == "queue" else 10)}" y="{ly - 4}"{mark}>{fm._esc(text)}</text>')
    if load and load.get("share") is not None:
        parts.append(f'<rect class="loadbar" x="{x + 10}" y="{ly + 2}" width="{max(fm.BAR_MIN, round(load["share"] * (W - 20)))}" height="5"/>')
    parts.append(f'<title>{fm._esc(chr(10).join(tip))}</title></g>')
    return "".join(parts)


def arch_svg(data: dict) -> tuple[str, dict]:
    lay = arch_layout(data)
    out = [f'<svg id="arch-map" xmlns="http://www.w3.org/2000/svg" width="{lay["width"]}" height="{lay["bottom"]}" '
           f'viewBox="0 0 {lay["width"]} {lay["bottom"]}" role="img" aria-label="architecture and load">',
           '<defs><marker id="arrow" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="8" markerHeight="8" markerUnits="userSpaceOnUse" '
           'orient="auto"><path d="M0,0 L8,4 L0,8 z" fill="#35507c"/></marker></defs>']
    if lay["frame"]:
        top, tall = lay["frame"]
        out.append(f'<g id="unreached"><rect class="frame" x="{PAD - 10}" y="{top}" width="{lay["width"] - 2 * PAD + 20}" height="{tall}" rx="6"/>'
                   f'<text class="out-t" x="{PAD}" y="{top + 22}">{fm._esc(fm.OUT_TITLE)}</text>'
                   f'<text class="note" x="{PAD}" y="{top + 42}">{fm._esc(fm.OUT_NOTE)}</text></g>')
    edges, labels = _arch_edges(data, lay)
    out.append('<g id="edges">' + edges + "</g>")
    out.append('<g id="components">' + "".join(_box(data, lay, cid) for cid in sorted(lay["pos"], key=lambda c: (lay["pos"][c], c))) + "</g>")
    out.append('<g id="labels">' + labels + "</g>")
    out.append("</svg>")
    return "".join(out), lay


# ----------------------------------------------------------------------------------------------- Routes
def _step_box(s, data, levels, group_of, names, crit) -> str:
    heat = s["heat"]
    fill = fm._heat_fill(heat["level"], levels) if heat else ""
    cls = "step" + ("" if s["status"] == "observed" else " grey" + (" nodata" if s["status"] in ("no_requests", "unrecorded") else ""))
    own = [c.split(":", 1)[1] for c in sorted(s["components"]) if c not in crit]
    every = sum(1 for c in s["components"] if c in crit)
    tip = [fm._human(s["full_label"]), f'on {s["routes"]} route(s)' if s["routes"] else "on no listed route"] + fm._number_lines(s, data["same_count"])
    g = group_of.get(s["id"])
    if g is not None:
        tip.append("one of: " + g["label"])
    rows = [f'<div class="sl">{fm._esc(("▸ " if g else "") + fm._human(s["full_label"]))}</div>']
    if s["number"]:
        rows.append(f'<div class="sn{" hot" if heat else ""}">{fm._esc(s["number"])}</div>')
    if s["status"] == "no_requests":
        rows.append(f'<div class="nd">{fm._esc(fm.NO_DATA_LINES[0])} {fm._esc(fm.NO_DATA_LINES[1])}</div>')
    elif s["status"] != "observed":
        rows.append(f'<div class="nd">{fm._esc(fm.STATUS_TEXT[s["status"]])}</div>')
    if s["same_api"]:
        rows.append(f'<div class="same">same API as {s["same_api"]} other step{"s" if s["same_api"] > 1 else ""}</div>')
    if own or every:
        rows.append(f'<div class="ss">touches: {fm._esc(", ".join(own) if own else "")}'
                    + (f'{" · " if own else ""}{every} used by every page' if every else "") + "</div>")
    if s["tests"]:
        rows.append('<div class="cons" data-default=""></div>')     # filled only while the component of a fault test is chosen
    if s["routes"] > 1:
        rows.append(f'<div class="on">on {s["routes"]} routes</div>')
    return (f'<div class="{cls}" data-step="{s["id"]}" data-f="" tabindex="0" title="{fm._esc(chr(10).join(tip))}"'
            + (f' style="background:{fill}"' if fill else "") + ">" + "".join(rows) + "</div>")


def routes_html(data: dict) -> str:
    levels = data["levels"]
    group_of = {m: g for g in data["groups"] for m in g["members"]}
    names = {x["component"]: x["name"] for x in data["experiments"]}
    crit = {c for tier in data["critical"].values() for c in tier}
    steps = {s["id"]: s for s in data["steps"]}
    cards = []
    for r in data["routes"]:
        ends = "".join(f'<div class="hint">also ends here: after step {e["after"]} ({fm._esc(e["label"])})</div>' for e in r["ends_also"])
        toggled = (f'<div class="hint">{r["toggled_back"]} click(s) that only go back to an earlier state are not steps of this route</div>'
                   if r.get("toggled_back") else "")
        lane = ('<div class="home">Home</div><div class="arrow">→</div>' if r.get("home") else "") + '<div class="arrow">→</div>'.join(
            _step_box(steps[sid], data, levels, group_of, names, crit) for sid in r["steps"])
        cards.append(f'<div class="route" data-route="{r["id"]}"><div class="rt">{fm._esc(r["text"])}</div><div class="rp"></div>{fm._session_html(r)}'
                     f'<div class="lane">{lane}</div><div class="hint">{fm._esc(r["origin"])}</div>{ends}{toggled}</div>')
    listed = {sid for r in data["routes"] for sid in r["steps"]}
    loose = [s for s in data["steps"] if s["id"] not in listed]
    extra = ""
    if loose:
        extra = ('<div class="route loose"><div class="rt">Steps on no listed route</div><div class="lane">'
                 + '<div class="arrow"> </div>'.join(_step_box(s, data, levels, group_of, names, crit) for s in loose) + "</div></div>")
    return (f'<h2>Routes ({len(data["routes"])})</h2><p class="hint">{fm._esc(fm.ORDER_RULE)} Note: {fm._esc(data["routes_note"])}.</p>'
            + "".join(cards) + extra if cards or extra else '<h2>Routes</h2><p class="hint">no route</p>')


# ----------------------------------------------------------------------------------------------- notes, legend, findings
ROUTE_NOTES = (
    "A service named on a step means the step TOUCHES it: the footprint is what the requests of that step passed through, "
    "not who called whom. The requests of a step, by path template, are in its panel.",
    "A step's number is the production count of its own call, only for observed steps. A step's own call is one that changes "
    "something (POST, PUT, PATCH, DELETE) or reads one object (its route has a parameter). Every other read (a header "
    "cart, recommendations, a list) is the page's work and gives no step a number; no number is not 'unused'. Among "
    "a step's own calls, one the traffic file has is preferred.",
    fm.LAYER_NOTES[3],
    fm.LAYER_NOTES[4],
    fm.FAULT_NOTE,
    fm.LAYER_NOTES[10],
)
ARCH_NOTES = (
    "A line from a service to a database or queue comes from that service's own spans. Lines run left to right by call "
    "direction: services nobody calls on the left, what they call to the right; a line that goes back (drawn dashed, marked "
    "\"cycle\") closes a cycle of calls.",
    "@calls",
    "Every number on this view is the traffic file's: what each component handled in the period, not an inventory, and "
    "nothing here says unused.",
    fm.LAYER_NOTES[7],
    fm.LAYER_NOTES[8],
    fm.LAYER_NOTES[9],
    fm.FAULT_NOTE,
)


NO_PAIRS_NOTE = ("Which service uses which database or queue is not known: the footprints of these runs were read before that was "
                 "recorded, so no line is drawn to them (a step still names the stores it touched).")


def _notes(items) -> str:
    return "<h2>What this view does not show</h2><ul>" + "".join(f"<li>{fm._esc(n)}</li>" for n in items) + "</ul>"


def arch_notes(data: dict) -> list:
    calls_note = fm._layer_notes(data)[1]
    notes = [calls_note if n == "@calls" else n for n in ARCH_NOTES]
    if not data["pairs"] and any(c["kind"] != "service" for c in data["components"]):
        notes.insert(1, NO_PAIRS_NOTE)
    return notes


def routes_legend(data: dict) -> str:
    has_heat = any(r["heat"] for r in data["runs"])
    items = ['<span class="lg"><i class="sw step-sw"></i> step observed</span>',
             '<span class="lg"><i class="sw grey-sw"></i> grey: no complete data (reason on the step)</span>']
    if has_heat:
        items.append('<span class="lg"><i class="sw heat-sw"></i> darker blue = called more often in production</span>')
    return '<div class="legend">' + " ".join(items) + _predict_legend(data) + "</div>"


def _predict_legend(data: dict) -> str:
    """Said only once a failure is simulated: the map itself shows none."""
    tests = ""
    if data["experiments"]:
        tests = ('<span class="lg">If the failed component was also tested, the step stripe shows the test: '
                 '<i class="sw s-broken"></i> broke (the action was not carried out) '
                 '<i class="sw s-degraded"></i> degraded (carried out, but something is different) '
                 '<i class="sw s-backend_only"></i> quiet failure (the page looks fine, the backend did not do its job) '
                 '<i class="sw s-consistent"></i> consistent; <i class="sw s-not_reached"></i> not reached: the flow stopped at an earlier step</span>')
    return ('<div class="legend-predict"><span class="lg"><i class="sw pred-sw"></i> dashed violet outline: CAN be affected if the failure '
            'chosen in Architecture &amp; load (press "Simulate failure") happened — a prediction from the dependency graph, not a test</span>'
            + tests + '</div>')


def arch_legend(data: dict) -> str:
    items = ['<span class="lg"><i class="sw comp-sw"></i> service (a plain box)</span>',
             '<span class="lg"><i class="sw db-sw"></i> database (a cylinder, marked "database")</span>',
             '<span class="lg"><i class="qsym"><b></b><b></b><b></b><b></b></i> queue: messages wait in it (a rounded box with slots, marked "queue")</span>',
             '<span class="lg"><b>A → B</b>: A calls B, so A depends on B (to a database or queue: A uses it); '
             'lines run left to right by call direction, a dashed line goes back (a cycle)</span>']
    if any(c["critical"] for c in data["components"]):
        items.append('<span class="lg"><i class="sw crit-sw"></i> used by every page: a candidate for a single point of failure</span>')
    return '<div class="legend">' + " ".join(items) + (fm._load_legend(data) if data["load"] else "") + _predict_legend(data) + "</div>"


def calm_findings(data: dict, items: list[str]) -> list[str]:
    """The findings of a map that shows no failure: the fault tests' own sentences are left out (they show when a failure of
    the component is simulated), and one neutral line says which components have a test."""
    tested = sorted({x["component"].split(":", 1)[-1] for x in data["experiments"]})
    out = []
    for f in items:
        if f.startswith(("Fault test, ", "No fault test was run", "Most affected by fault tests")):
            continue
        if f.startswith(fm.EVERY_STEP):
            f = f.split(". Fault-tested:")[0].split(". None of them was fault-tested")[0].rstrip(".") + "."
        out.append(f)
    if tested:
        out.append(f"Fault tests exist for: {', '.join(tested)}. Choose a component in Architecture & load and press "
                   "\"Simulate failure\" to see what they showed.")
    return out


def findings(data: dict, which: str) -> str:
    items = calm_findings(data, data["findings_routes" if which == "routes" else "findings_arch"])
    return ('<div class="findings"><h2>Key findings: ' + ("routes" if which == "routes" else "architecture and load") + '</h2><ul>'
            + "".join(f"<li>{fm._esc(f)}</li>" for f in items) + "</ul></div>")


# ----------------------------------------------------------------------------------------------- data for the script
GRAPH_NOTE = ("A call that was never made in the period, or never sampled, is not in the graph, and neither is what depends on it.")


def graph_note(data: dict) -> str:
    """What the dependency graph may be missing, said while a failure is simulated."""
    load = data["load"]
    if not load:
        return ("The graph comes from the footprints of the crawled steps only (no traffic file was given): services and calls "
                "that no crawled step reached are missing. " + GRAPH_NOTE)
    lost = load.get("unresolved") or []
    if lost:
        top = sorted(lost, key=lambda u: (-u["count"], u["caller"], u["target"]))[:3]
        named = ", ".join(f"{u['caller']} to {u['target'] or 'no target'} {u['count']:,}" for u in top)
        return (f"The graph may be incomplete: {sum(u['count'] for u in lost):,} client calls could not be attributed to a service "
                f"({named}{', ...' if len(lost) > len(top) else ''}). A dependent behind such a call is not shown. " + GRAPH_NOTE)
    return "The graph is what the traffic file and the footprints show. " + GRAPH_NOTE


def cascade_json(data: dict, lay: dict) -> dict:
    edges = [(a, b, e["kind"]) for (a, b), e in sorted(lay["edges"].items())]
    ids = sorted({c["id"] for c in data["components"]} | {x["id"] for x in (data["load"]["outside"] if data["load"] else [])})
    pred = cascade.predict_all(data, edges, ids)
    cmp = {}
    for x in data["experiments"]:
        if x["component"] in pred:
            c = cascade.compare(data, pred[x["component"]], x)
            c["line"] = cascade.tested_line(c)
            cmp.setdefault(x["component"], []).append(c)
    return {"cascade": pred, "compare": cmp, "pwords": cascade.STEP_WORDS, "pnote": graph_note(data),
            "level_tag": {str(k): v for k, v in cascade.LEVEL_TAG.items()}}


def views_json(data: dict, lay: dict) -> str:
    by_id = {s["id"]: s for s in data["steps"]}
    faults: dict = {}
    for x in data["experiments"]:
        for sid, state in x["states"].items():
            cur = faults.setdefault(x["component"], {}).get(sid)
            if cur is None or fm.STATES.index(state) < fm.STATES.index(cur[0]):
                faults[x["component"]][sid] = [state, fm._cons_text(x["name"], state, 0)]
    panels = fm._step_panels(data)
    for sid, p in panels.items():
        p["label"] = fm._human(by_id[sid]["full_label"])
    touching = {c["id"]: [r["id"] for r in data["routes"] if c["id"] in r["lit"]["comps"]] for c in data["components"]}
    slim = {
        "lit": data["lit"], "panel": data["panel"], "faults": faults, "when": data["when"], "step_panel": panels,
        "touching": touching,
        "edges": [[a, b, e["kind"], e["n"]] for (a, b), e in sorted(lay["edges"].items())],
        "comp_steps": {c["id"]: sorted(data["lit"][c["id"]]["steps"]) for c in data["components"]},
        "inputs": data["inputs"], **cascade_json(data, lay),
        **({"call_rel": fm._call_rel(data)} if data["load"] and data["load"].get("calls") else {}),
        "routes": {r["id"]: {"text": r["text"], "origin": r["origin"], "steps": r["steps"], "lit": r["lit"],
                             "effects": r["effects"], "quiet": r["quiet"], "ends_also": r["ends_also"],
                             "states": {sid: [state, fm._cons_text(name, state, 0)] for sid, (state, name) in r["states"].items()}}
                   for r in data["routes"]},
        "step_label": {sid: fm._human(s["full_label"]) for sid, s in by_id.items()},
        "groups": [{"label": g["label"], "members": [{"id": m, "label": by_id[m]["label"]} for m in g["members"]]} for g in data["groups"]],
    }
    return json.dumps(slim, sort_keys=True).replace("</", "<\\/")


STYLE = """<style>
body{font:15px/1.45 system-ui,sans-serif;margin:16px;color:#1d2330;background:#fff}
h1{font-size:30px;margin:0}h2{font-size:17px;margin:14px 0 6px}.start{color:#586174;margin:2px 0 6px;font-size:14px}
.routesline{margin:4px 0;font-size:14px}.numbers{margin:4px 0;font-size:13px;color:#586174}.hint{color:#586174;font-size:13px}
.findings{border:2px solid #1f4fd8;border-left-width:10px;background:#eef3ff;border-radius:6px;padding:10px 18px;margin:10px 0;max-width:1100px;font-size:17px}
.findings h2{font-size:19px;margin:0 0 6px}.findings ul{margin:0;padding-left:20px}.findings li{margin:5px 0}
details.runs{margin:4px 0 8px}details.runs summary{cursor:pointer;color:#586174;font-size:13px}
table.hdr{border-collapse:collapse;margin:4px 0 8px}table.hdr td,table.hdr th{border:1px solid #cfd5df;padding:3px 8px;text-align:left;font-size:13px}
.inputs{font-size:13px;color:#586174;margin:4px 0}
.tabs{display:flex;gap:6px;margin:12px 0 0;border-bottom:2px solid #1f4fd8}
.tab{font:600 16px system-ui;padding:8px 18px;border:2px solid #cfd5df;border-bottom:none;border-radius:6px 6px 0 0;background:#f4f6fa;cursor:pointer;color:#35507c}
.tab.on{background:#1f4fd8;border-color:#1f4fd8;color:#fff}
.view{display:none;padding-top:8px}.view.on{display:block}
.legend{margin:6px 0}.lg{margin-right:14px;font-size:13px}.legend-tests,.legend-load{font-size:13px;margin-top:3px}
.sw{display:inline-block;width:22px;height:10px;vertical-align:middle;margin-right:4px}
.step-sw{background:#e8f0fe;border:1px solid #5b7bd5}.grey-sw{background:#ececec;border:1px solid #aaa}
.heat-sw{background:linear-gradient(90deg,#e8f0fe,#4e86d6);border:1px solid #5b7bd5}.crit-sw{background:#fff7ed;border:2px solid #c2410c;height:6px}
.comp-sw{background:#fff;border:1px solid #35507c;border-radius:2px}.db-sw{background:#f3f8ee;border:1px solid #5c7f3a;border-radius:50%/45%;height:12px}.qsym{display:inline-flex;gap:3px;align-items:center;vertical-align:middle;margin-right:4px;padding:2px 8px;background:#fff6e6;border:1px solid #b36b00;border-radius:10px}.qsym b{display:block;width:6px;height:9px;background:#f1c98a;border:1px solid #b36b00;border-radius:2px}
.bar-sw{background:#8b93a3;height:4px}.call-sw{border-top:2px solid #35507c;height:0}.consume-sw{border-top:2px solid #b36b00;height:0}
.s-not_reached{background:#7a1f1a}.s-broken{background:#b3261e}.s-degraded{background:#e8710a}.s-backend_only{background:#e6bd00}.s-consistent{background:#2e7d32}
.layout{display:flex;gap:12px;align-items:flex-start}.scroll{overflow:auto;flex:1 1 auto;min-width:0;border:1px solid #d9dee7;background:#fcfdff;padding:8px}
.panel{flex:0 0 400px;border:1px solid #d9dee7;padding:8px 12px;background:#fff;overflow:auto;max-height:80vh;position:sticky;top:8px;font-size:14px}
.panel h2{margin-top:0}.panel table{border-collapse:collapse;width:100%;font-size:13px}.panel td,.panel th{border-bottom:1px solid #e3e7ee;padding:3px 4px;text-align:left;vertical-align:top}
.panel .sh{background:#f4f6fa;padding:4px 6px;margin:4px 0;font-size:13px}.panel .crit-line{background:#fff7ed;border:1px solid #c2410c;padding:5px 7px;margin:4px 0}
.panel details{margin:6px 0}.panel summary{cursor:pointer;color:#35507c}
.cl,.go{color:#1f4fd8;cursor:pointer;text-decoration:underline}.go{display:inline-block;margin:4px 0;font-weight:600}
.route{padding:8px 10px;margin:0 0 10px;border:1px solid #e3e7ee;border-radius:5px;cursor:pointer;background:#fff}.route.sel{border-color:#1f4fd8;background:#eef3ff}
.route.dim,.step.dim{opacity:.3}.rt{font-weight:600;font-size:15px}.sess{color:#1f4fd8;margin:2px 0;font-size:14px}
.fx{margin:3px 0;padding:3px 6px;border-left:6px solid;font-weight:600;font-size:14px}.fx-broken,.fx-not_reached{border-color:#b3261e;background:#fbe3e1}
.fx-degraded{border-color:#e8710a;background:#fdeadb}.fx-backend_only{border-color:#c9a400;background:#fcf4cc}
.lane{display:flex;align-items:stretch;padding:8px 0;overflow-x:auto}.arrow{align-self:center;padding:0 7px;color:#586174;font-size:20px;flex:0 0 auto}
.home{align-self:center;padding:6px 10px;border:1px dashed #8a93a5;border-radius:5px;color:#586174;font-size:14px;flex:0 0 auto}
.step{flex:0 0 210px;box-sizing:border-box;border:1px solid #5b7bd5;border-left:8px solid #5b7bd5;background:#e8f0fe;border-radius:5px;padding:6px 8px;cursor:pointer;font-size:14px}
.step.grey{background:#ececec;border-color:#aaa}.step.nodata{background:#f4f1e8;border-color:#c9b87a;border-style:dashed}
.step .sl{font-weight:600;font-size:14px}.step .sn{font-size:13px;color:#2b3445}.step .sn.hot{color:#0d2f73;font-weight:600}
.step .nd{font-size:13px;font-style:italic;color:#7a5a00}.step .same,.step .on{font-size:13px;color:#2b3445;font-style:italic}.step .ss{font-size:13px;color:#1b3a7a}
.step .cons{font-weight:700;font-size:13px}.step.sel{outline:3px solid #1f4fd8}.step.hl{outline:3px solid #1f4fd8;background-color:#dfe8ff}
.step.f-broken{border-color:#b3261e;border-left-color:#b3261e;border-width:3px 3px 3px 10px}.step.f-broken .cons{color:#b3261e}
.step.f-degraded{border-color:#e8710a;border-left-color:#e8710a;border-width:3px 3px 3px 10px}.step.f-degraded .cons{color:#a34e00}
.step.f-backend_only{border-color:#c9a400;border-left-color:#e6bd00;border-width:3px 3px 3px 10px}.step.f-backend_only .cons{color:#6f5a00}
.step.f-not_reached{border-color:#7a1f1a;border-left-color:#7a1f1a;border-style:dashed;border-width:3px 3px 3px 10px}.step.f-not_reached .cons{color:#7a1f1a}
.pw.pe{color:#111;font-weight:600}.pw.pe-none{font-weight:400;font-style:italic;color:#4a5568}
.step.f-consistent{border-color:#2e7d32;border-left-color:#2e7d32;border-width:3px 3px 3px 10px}.step.f-consistent .cons{color:#1b5e20}
svg{display:block}text{font-size:13px;fill:#1d2330}text.name{font-size:15px;font-weight:700}
text.tag{font-size:13px;font-weight:600;fill:#9a3412}text.entry{font-size:13px;font-weight:600;fill:#9a3412}text.blind{font-size:13px;fill:#8a5a00}text.load{font-size:13px}
text.fault{font-size:13px;font-weight:700;fill:#111}text.note{fill:#6a7385}text.out-t{font-weight:700;font-size:15px}
.comp{cursor:pointer}.comp ellipse.cap{fill:#e4efd8;stroke:#5c7f3a;stroke-width:1.4}.comp rect.slot{fill:#f1c98a;stroke:#b36b00;stroke-width:1}text.kind{font-size:13px;font-weight:600;fill:#4a6a2c}.comp rect.b{fill:#fff;stroke:#35507c;stroke-width:1.4}.comp.db rect.b{fill:#f3f8ee;stroke:#5c7f3a}.comp.queue rect.b{fill:#fff6e6;stroke:#b36b00}
.comp.crit rect.b{fill:#fff7ed;stroke:#c2410c;stroke-width:2}.comp.sel rect.b{stroke:#1f4fd8;stroke-width:4}
.comp.hl rect.b{stroke:#1f4fd8;stroke-width:4}.comp rect.loadbar{fill:#8b93a3}#unreached rect.frame{fill:none;stroke:#6a7385;stroke-width:1.5;stroke-dasharray:7 4}
.comp.dim{opacity:.18}.eg.dim,.el.dim{display:none}.edge{fill:none;stroke:#35507c;opacity:.45;stroke-width:1.8}.eg.consume .edge{stroke:#b36b00}
.eg.w1 .edge{stroke-width:1.2}.eg.w2 .edge{stroke-width:3}.eg.w3 .edge{stroke-width:5.5}.eg.back .edge{stroke-dasharray:7 5}
.eg.sel .edge{opacity:.95;stroke:#1f4fd8}.el{display:none}.el.sel{display:block}.elabel{font-size:13px;font-weight:700;fill:#1f4fd8;paint-order:stroke;stroke:#fff;stroke-width:5px;stroke-linejoin:round}
.pred-sw{background:#fff;border:2px dashed #6d28d9;height:6px}.legend-predict{font-size:13px;margin-top:3px}
#failbar{display:none;border:2px dashed #6d28d9;background:#faf7ff;border-radius:6px;padding:8px 14px;margin:10px 0;max-width:1100px;font-size:15px}
#failbar.on{display:block}#failbar button{font:600 14px system-ui;margin-left:10px;cursor:pointer}
#failbar .find{font-weight:700;font-size:16px;margin:4px 0}#failbar .hint{margin:4px 0}
.comp.pr rect.b{stroke:#6d28d9;stroke-width:3.5;stroke-dasharray:9 5}.comp.failed rect.b{stroke:#6d28d9;stroke-width:5.5}
.comp.pr.sel rect.b,.comp.failed.sel rect.b{stroke:#1f4fd8}
.eg.pc .edge{stroke:#6d28d9;stroke-dasharray:7 5;opacity:.95;stroke-width:3}
rect.ptag{fill:#fff;stroke:#6d28d9;stroke-width:1.5}text.ptag{font-size:13px;font-weight:700;fill:#5b21b6}
rect.ptag.nd{stroke:#6a7385;stroke-dasharray:3 3}text.ptag.nd{fill:#4a5568;font-weight:600}.comp.pn rect.b{stroke:#6a7385;stroke-width:2.5;stroke-dasharray:3 4}
.step.p-can,.step.p-page{outline:3px dashed #6d28d9;outline-offset:2px}.step.p-page{outline-style:dotted}.step.sel.p-can,.step.hl.p-can{outline:3px solid #1f4fd8}
.pw{font-size:13px;font-weight:600;margin-top:3px;color:#5b21b6}.pw.pw-absent,.pw.pw-none,.pw.pw-unread{color:#4a5568;font-weight:400;font-style:italic}
.rp{font-size:14px;font-weight:600;color:#5b21b6}.rp:empty{display:none}
.cmp{border:1px solid #6d28d9;border-radius:4px;background:#faf7ff}.cmp ul{margin:2px 0;padding-left:18px}
</style>"""

SCRIPT = """<script>
(function(){
var D=JSON.parse(document.getElementById('data').textContent),NS='http://www.w3.org/2000/svg';
var HINT_R='<h2>Step panel</h2><p class="hint">Click a step to see what it called and which services it touches. Click a route to read it alone.</p>';
var HINT_A='<h2>Component panel</h2><p class="hint">Click a component to see who calls it, what it handled, and which routes and steps touch it.</p>';
var pr=document.getElementById('panel-routes'),pa=document.getElementById('panel-arch'),selStep=null,selRoute=null,selComp=null,selFail=null;
function all(q){return Array.prototype.slice.call(document.querySelectorAll(q))}
function esc(s){return String(s).replace(/[&<>"]/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]})}
function short(c){return c.split(':').slice(1).join(':')}
// ---- the tab and the selection live in the hash (and, as a fallback, in localStorage); a stored id that is not in this file is ignored
var KEY='flowscout-map:'+document.title;
function store(v){try{localStorage.setItem(KEY,v)}catch(e){}}
function stored(){try{return localStorage.getItem(KEY)||''}catch(e){return ''}}
function known(tab,id){
  if(!id)return true;
  if(tab==='routes')return id.indexOf('step:')===0?!!D.step_panel[id.slice(5)]:!!D.routes[id];
  return !!D.panel[id]||!!document.querySelector('.comp[data-comp="'+id+'"]');
}
function show(tab){
  all('.view').forEach(function(v){v.classList.toggle('on',v.id==='view-'+tab)});
  all('.tab').forEach(function(t){t.classList.toggle('on',t.getAttribute('data-tab')===tab)});
  if(tab==='arch')scrollToFail();
}
function remember(){
  var tab=document.getElementById('view-arch').classList.contains('on')?'arch':'routes';
  var id=tab==='arch'?(selComp||''):(selStep?'step:'+selStep:(selRoute||''));
  var h='#'+tab+(id?'/'+id:'')+(selFail?'&fail='+selFail:'');
  try{history.replaceState(null,'',h)}catch(e){}
  store(h);
}
// ---- clearing
function clearRoutes(){
  all('.dim,.sel,.hl').forEach(function(e){if(e.closest('#view-routes'))e.classList.remove('dim','sel','hl')});
  all('#view-routes .step').forEach(function(e){paint(e,null,true)});
  all('#view-routes .num').forEach(function(e){e.parentNode.removeChild(e)});
  selStep=null;selRoute=null;pr.innerHTML=HINT_R;
  paintExperiment();
}
function clearArch(){
  all('#view-arch .dim,#view-arch .sel,#view-arch .hl').forEach(function(e){e.classList.remove('dim','sel','hl')});
  all('#view-arch [data-was]').forEach(function(e){e.textContent=e.getAttribute('data-was');e.removeAttribute('data-was')});
  selComp=null;pa.innerHTML=HINT_A;
}
function paint(e,state,reset){
  var cls=e.getAttribute('class').replace(/ ?f-\\S+/g,''),f=reset?e.getAttribute('data-f'):(state?'f-'+state[0]:''),t=e.querySelector('.cons');
  e.setAttribute('class',cls+(f?' '+f:''));
  if(t)t.textContent=reset?t.getAttribute('data-default'):(state?state[1]:'');
}
// ---- Routes
function stepsTable(p){
  var h='<table><tr><th>step</th><th>calls in production</th><th>fault test</th></tr>';
  p.rows.forEach(function(r){
    var n=r.count==null?'<span class="hint">'+esc(r.number)+'</span>':esc(r.number)+'<br><span class="hint">all calls of '+esc(r.call)+(r.same?' (same API as '+r.same+' other steps)':'')+'</span>';
    h+='<tr><td>'+esc(D.step_label[r.id]||r.label)+'<br><span class="hint">'+esc(r.page)+'</span></td><td>'+n+'</td><td>'+r.states.map(esc).join('<br>')+'</td></tr>'});
  return h+'</table>';
}
function requestWords(r){
  var role=r.number?'the number of this step':(r.carries?'carries the chosen value':(r.own?'its own call':'a read of the page'));
  return '<li><b>'+esc(r.call)+'</b> — '+role+(r.count==null?'; the traffic file has no route for it':'; the file counts '+r.count.toLocaleString('en-US')+' calls of this route '+D.when+', from every step and every caller')
    +(r.shared_by>1?'; '+r.shared_by+' steps make it':'')+'</li>';
}
function stepHtml(id){
  var p=D.step_panel[id],h='<h2>'+esc(p.label)+'</h2><p class="hint">'+esc(p.page)+'</p><p><b>'+esc(p.what)+'</b></p>';
  var cl=function(c){return '<span class="cl" data-comp="'+esc(c)+'">'+esc(short(c))+'</span>'},
    own=p.comps.filter(function(c){return p.crit.indexOf(c)<0}),ev=p.comps.filter(function(c){return p.crit.indexOf(c)>=0});
  h+='<div class="sh"><b>Services touched</b><br>'+(p.comps.length?(own.length?own.map(cl).join(', '):'')
    +(ev.length?(own.length?'<br>':'')+'<i>used by every page:</i> '+ev.map(cl).join(', '):''):'none: no backend component in its footprint')+'</div>';
  if(p.comps.length)h+='<span class="go" data-showcomps="'+esc(id)+'">Show these in Architecture &amp; load →</span>';
  h+='<div class="sh"><b>Requests</b> (by path template)'+(p.requests.length?'<ul>'+p.requests.map(requestWords).join('')+'</ul>':'<br>none recorded')+'</div>';
  h+='<div class="sh"><b>The number</b><br>'+(p.number.length?p.number.map(esc).join('<br>'):'none: '+esc(p.what))+'</div>';
  h+='<div class="sh"><b>Fault verdicts</b><br>'+(p.faults.length?p.faults.map(function(f){return esc(f.mark)+' '+esc(f.component)+': '+esc(f.state)+' ('+f.dates.map(esc).join(', ')+')'}).join('<br>'):'not fault-tested: no fault experiment names this step')+'</div>';
  h+='<div class="sh"><b>Where it was seen</b><br>'+p.seen.map(function(x){return esc(x.run)+': flow '+x.flows.map(esc).join(', ')}).join('<br>')+'</div>';
  h+=failStep(id);
  if(p.group)h+='<div class="sh"><b>Group</b> — the steps that pick one option of the same control on the same page.<br><b>'+esc(p.group.label)+'</b><ul>'+p.group.members.map(function(m){return '<li>'+esc(m)+'</li>'}).join('')+'</ul></div>';
  return h;
}
function failStep(id){
  if(!selFail)return '';
  var P=D.cascade[selFail],c=P.steps[id];
  return '<div class="sh cmp"><b>If '+esc(short(selFail))+' fails (a prediction)</b><br>'+esc(D.pwords[c])+(P.step_chain[id]?'<br>'+esc(P.step_chain[id]):'')+failStepTest(id)+'</div>';
}
function failStepTest(id){
  var x=expOf(selFail);if(!x)return '';
  var f=(D.faults[selFail]||{})[id],k=setOf(x.steps,id);
  return '<br><b>The test:</b> '+(f?esc(VW[f[0]]||f[0]):'not run')+(k?' — '+esc(SETW[k]):'');
}
function failRoute(id){
  if(!selFail)return '';
  var x=expOf(selFail);
  return '<div class="sh cmp"><b>If '+esc(short(selFail))+' fails (a prediction)</b><br>'+esc(routeWords(D.cascade[selFail].routes[id],selFail))
    +(x?'<br><b>The test:</b> '+esc(routeTest(x,id)):'')+'</div>';
}
function routeWords(v,id){
  if(v[0]==='can')return v[1]+' of '+v[2]+' steps can break'+(v[4]?' ('+v[4]+' via page data)':'');
  var keep='no step of this route reaches '+short(id)+' — expected to keep working';
  if(v[0]==='unread')return keep+', except '+v[3]+(v[3]===1?' step':' steps')+' whose footprint could not be read';
  return keep;
}
function routeHtml(r,rid){
  var h='<h2>Route</h2><p><b>'+esc(r.text)+'</b></p><p class="hint">'+esc(r.origin)+'</p>';
  h+='<ol>'+r.steps.map(function(s){return '<li>'+esc(D.step_label[s])+'</li>'}).join('')+'</ol>';
  h+=failRoute(rid);
  if(r.ends_also.length)h+='<p class="hint">Also ends here: '+r.ends_also.map(function(e){return 'after step '+e.after+' ('+esc(e.label)+')'}).join('; ')+'</p>';
  return h;
}
function pickStep(id,quiet){
  if(selStep===id&&!quiet){clearRoutes();remember();return}
  clearRoutes();selStep=id;
  all('#view-routes .step[data-step="'+id+'"]').forEach(function(e){e.classList.add('sel')});
  all('#view-routes .route').forEach(function(e){if(!e.querySelector('.step[data-step="'+id+'"]'))e.classList.add('dim')});
  pr.innerHTML=stepHtml(id);
  pr.querySelectorAll('.cl').forEach(function(a){a.addEventListener('click',function(){goComps([a.getAttribute('data-comp')],a.getAttribute('data-comp'))})});
  pr.querySelectorAll('[data-showcomps]').forEach(function(a){a.addEventListener('click',function(){goComps(D.step_panel[id].comps,null)})});
  remember();
}
function pickRoute(id,quiet){
  if(selRoute===id&&!quiet){clearRoutes();remember();return}
  clearRoutes();selRoute=id;var r=D.routes[id];
  all('#view-routes .route').forEach(function(e){e.classList.toggle('sel',e.getAttribute('data-route')===id);if(e.getAttribute('data-route')!==id)e.classList.add('dim')});
  pr.innerHTML=routeHtml(r,id);remember();
}
// ---- Architecture
function comps(){return all('#view-arch .comp')}
function dimTo(list,main){
  if(selFail){      // while a failure is simulated nothing is dimmed: only the failure highlight shows, and the chosen box is marked
    comps().forEach(function(e){if(e.getAttribute('data-comp')===main)e.classList.add('sel')});
    all('#view-arch .eg').forEach(function(e){if(main&&(e.getAttribute('data-a')===main||e.getAttribute('data-b')===main))e.classList.add('sel')});
    return;
  }
  comps().forEach(function(e){var c=e.getAttribute('data-comp');if(list.indexOf(c)<0)e.classList.add('dim');else if(c===main)e.classList.add('sel');else e.classList.add('hl')});
  all('#view-arch .eg,#view-arch .el').forEach(function(e){var a=e.getAttribute('data-a'),b=e.getAttribute('data-b');
    var on=main?(a===main||b===main):(list.indexOf(a)>=0&&list.indexOf(b)>=0);e.classList.add(on?'sel':'dim')});
}
var REL={call:['calls','called by'],store:['uses','used by'],consume:['consumes','consumed by']};
function linesHtml(comp){
  var out=[],inn=[];
  D.edges.forEach(function(e){
    var w=REL[e[2]],n=e[3]==null?'':' · '+e[3].toLocaleString('en-US');
    if(e[0]===comp)out.push([w[0],e[1],n]);else if(e[1]===comp)inn.push([w[1],e[0],n]);
  });
  var rows=out.concat(inn);
  if(!rows.length)return '';
  return '<div class="sh"><b>Lines of this component</b>'+rows.map(function(r){return '<br>'+r[0]+' <span class="cl" data-comp="'+esc(r[1])+'">'+esc(short(r[1]))+'</span>'+esc(r[2])}).join('')+'</div>';
}
function nameList(ids,label){return ids.length?'<ul>'+ids.map(function(i){return '<li>'+esc(label(i))+'</li>'}).join('')+'</ul>':' none<br>'}
function cmpHtml(comp){
  return (D.compare[comp]||[]).map(function(c){
    var S=c.steps,R=c.routes,sl=function(i){return D.step_label[i]||i},rl=function(i){return D.routes[i].text};
    return '<div class="sh cmp"><b>Prediction against the fault test</b><br>'+esc(c.line)
      +'<br><b>Predicted and confirmed</b> — '+S.confirmed.length+' steps, '+R.confirmed.length+' routes'+nameList(S.confirmed,sl)
      +'<b>Predicted, not affected</b> — '+S.not_affected.length+' steps, '+R.not_affected.length+' routes (a fallback, cache or retry may be why; the reason is not known from the data)'+nameList(S.not_affected,sl)
      +'<b>Affected, not predicted</b> — '+S.not_predicted.length+' steps, '+R.not_predicted.length+' routes'+nameList(S.not_predicted,sl)
      +'<b>Predicted, not testable</b> — '+S.not_testable.length+' steps, '+R.not_testable.length+' routes (not run, or could not be judged)'+nameList(S.not_testable,sl)
      +'<b>Not reached</b> — '+S.not_reached.length+' steps (the flow stopped at an earlier step that broke, so these never ran: they neither confirm nor refute the prediction)'+nameList(S.not_reached,sl)
      +'<details><summary>routes</summary>confirmed: '+nameList(R.confirmed,rl)+'not affected: '+nameList(R.not_affected,rl)+'not predicted: '+nameList(R.not_predicted,rl)+'not testable: '+nameList(R.not_testable,rl)+'</details></div>';
  }).join('');
}
function simHtml(comp){
  return selFail===comp?'<span class="go" data-clearfail="1">Clear the simulated failure</span>'
    :'<span class="go" data-simfail="'+esc(comp)+'">Simulate failure of '+esc(short(comp))+' (what can break)</span>';
}
function wireSim(root){
  root.querySelectorAll('[data-simfail]').forEach(function(a){a.addEventListener('click',function(){setFail(a.getAttribute('data-simfail'))})});
  root.querySelectorAll('[data-clearfail]').forEach(function(a){a.addEventListener('click',function(){clearFail()})});
}
function panelHtml(comp){
  var p=D.panel[comp],h='<h2>'+esc(comp)+'</h2>'+simHtml(comp)+cmpHtml(comp);
  if(p.entry)h+='<p><b>'+esc(p.entry)+'</b><br><span class="hint">"entry": '+esc(p.entry_rule)+'</span></p>';
  p.why.forEach(function(s){h+='<p>'+esc(s)+'</p>'});
  if(p.load.length)h+='<div class="sh">'+p.load.map(function(s,i){return i?esc(s):'<b>'+esc(s)+'</b>'}).join('<br>')+'</div>';
  h+=linesHtml(comp);
  p.tests.forEach(function(s){h+='<p><b>'+esc(s)+'</b></p>'});
  if(p.critical){
    h+='<div class="crit-line"><b>touched by all '+p.observed+' observed steps</b> — a single point of failure candidate ('+(p.tests.length?'tested':'not tested')+')'+(p.no_data?' <span class="hint">('+p.no_data+' more steps have no data)</span>':'')+'</div>';
    if(p.reach)h+='<p><b>'+esc(p.reach)+'</b></p>';
    if(p.tier==='entry'||p.tier==='business')h+='<p class="hint">'+(p.tier==='entry'?'entry: on the path of most requests':'business: every page needs it, through the page\\'s own calls')+(p.share?(p.share[0]===0&&p.share[2]?' (no named request; the page\\'s own requests, such as assets, in '+p.share[2]+' of '+p.share[3]+' steps)':' ('+p.share[0]+' of '+p.share[1]+' named requests)'):'')+'</p>';
    if(!p.tests.length)h+='<p><b>not tested</b> — only a fault experiment shows what breaks.</p>';
    if(p.uses.length)h+='<p>uses: '+p.uses.map(short).join(', ')+'</p>';
    if(p.used_by.length)h+='<p>used by: '+p.used_by.map(short).join(', ')+'</p>';
    if(p.via.length)h+='<p>reached through: '+p.via.map(function(v){return esc(v.call)+' ('+(v.steps===1?'1 step':v.steps+' steps')+')'}).join(', ')+'</p>';
  }else{
    if(p.shared.length)h+='<div class="sh"><b>Calls of the page</b> (not one step\\'s own, no step number):<br>'+p.shared.map(function(s){return esc(s.call)+' — used by '+s.used_by+' steps, called '+s.count+' times '+p.when}).join('<br>')+'</div>';
  }
  var rs=D.touching[comp]||[],st=D.comp_steps[comp]||[];
  h+='<div class="sh"><b>Routes and steps that touch it</b><br>'+(rs.length?rs.map(function(r){return '<span class="go" data-route="'+r+'">'+esc(D.routes[r].text)+'</span>'}).join('<br>'):'no listed route')+'</div>';
  if(st.length)h+='<span class="go" data-showsteps="'+esc(comp)+'">Show these '+st.length+' steps in Routes →</span>';
  return h+'<details><summary>the '+p.rows.length+' steps behind it, with their numbers</summary>'+stepsTable(p)+'</details>';
}
function pickComp(comp,quiet){
  if(selComp===comp&&!quiet){clearArch();remember();return}
  clearArch();selComp=comp;
  var lit=D.lit[comp]||{comps:[comp]},list=lit.comps.slice(),rel=D.call_rel&&D.call_rel[comp]||{};
  Object.keys(rel).forEach(function(n){if(list.indexOf(n)<0)list.push(n)});
  D.edges.forEach(function(e){      // every line of the component: the box at its other end is lit too, also one of the group seen only in traffic
    var o=e[0]===comp?e[1]:(e[1]===comp?e[0]:null);if(o&&list.indexOf(o)<0)list.push(o)});
  dimTo(list,comp);
  Object.keys(rel).forEach(function(n){      // the services it calls and is called by say how they relate to it, in place of their summary line
    comps().forEach(function(e){
      if(e.getAttribute('data-comp')!==n)return;
      e.classList.remove('dim');
      e.querySelectorAll('text[data-sum]').forEach(function(t,i){t.setAttribute('data-was',t.textContent);t.textContent=i?'':rel[n].join('; ')});
      e.querySelectorAll('title').forEach(function(t){t.setAttribute('data-was',t.textContent);t.textContent=rel[n].join('\\n')+'\\n'+t.textContent})})});
  pa.innerHTML=D.panel[comp]?panelHtml(comp):'<h2>'+esc(comp)+'</h2>'+simHtml(comp)+'<p class="hint">Seen in the traffic file only: no crawled step reaches it.</p>'+linesHtml(comp);
  wireSim(pa);
  pa.querySelectorAll('.cl').forEach(function(a){a.addEventListener('click',function(){pickComp(a.getAttribute('data-comp'))})});
  pa.querySelectorAll('[data-route]').forEach(function(a){a.addEventListener('click',function(){goRoute(a.getAttribute('data-route'))})});
  pa.querySelectorAll('[data-showsteps]').forEach(function(a){a.addEventListener('click',function(){goSteps(a.getAttribute('data-showsteps'))})});
  remember();
}
// ---- the links between the views
function goComps(list,main){
  show('arch');clearArch();
  if(main){pickComp(main,true);return}
  dimTo(list,null);pa.innerHTML='<h2>Highlighted</h2><p class="hint">'+list.map(short).map(esc).join(', ')+'</p>';remember();
}
function goSteps(comp){
  show('routes');clearRoutes();
  var ids=D.comp_steps[comp]||[],f=D.faults[comp]||{};
  all('#view-routes .route').forEach(function(e){if(!ids.some(function(s){return e.querySelector('.step[data-step="'+s+'"]')}))e.classList.add('dim')});
  all('#view-routes .step').forEach(function(e){var s=e.getAttribute('data-step');paint(e,f[s]||null,false);if(ids.indexOf(s)>=0)e.classList.add('hl');else e.classList.add('dim')});
  pr.innerHTML='<h2>Steps that touch '+esc(short(comp))+'</h2><p class="hint">'+ids.length+' steps are lit'+(Object.keys(f).length?'; the colours are the fault test of this component':'')+'.</p>';
  remember();
}
function goRoute(id){show('routes');pickRoute(id,true)}
function scrollToFail(){      // the failed box may be far to the right: bring it into the visible part of the map
  if(!selFail)return;
  var e=document.querySelector('#view-arch .comp[data-comp="'+selFail+'"]'),sc=document.querySelector('#view-arch .scroll');
  if(!e||!sc||!sc.clientWidth)return;
  var r=e.querySelector('rect.b'),x=+r.getAttribute('x'),w=+r.getAttribute('width');
  if(x<sc.scrollLeft||x+w>sc.scrollLeft+sc.clientWidth)sc.scrollLeft=Math.max(0,x-60);
}
// ---- a simulated failure: a prediction from the dependency graph; the word is "can"
var bar=document.getElementById('failbar'),SVGNS=NS;
function ptag(e,text,cls){
  var r=e.querySelector('rect.b'),x=+r.getAttribute('x')+ +r.getAttribute('width')-8,w=Math.round(text.length*7.4+16),
    g=document.createElementNS(NS,'rect'),t=document.createElementNS(NS,'text');
  g.setAttribute('class','ptag pj '+(cls||''));g.setAttribute('x',x-w);g.setAttribute('y',+r.getAttribute('y')-13);g.setAttribute('width',w);g.setAttribute('height',17);g.setAttribute('rx',8);
  t.setAttribute('class','ptag pj '+(cls||''));t.setAttribute('x',x-w/2);t.setAttribute('y',+r.getAttribute('y')+0);t.setAttribute('text-anchor','middle');t.textContent=text;
  e.appendChild(g);e.appendChild(t);
}
var LV={1:'can · direct',2:'can · one hop further',3:'can · two or more hops'};
function clearFail(quiet){
  all('.pj').forEach(function(e){e.parentNode.removeChild(e)});
  all('.pr,.pn,.failed,.pc,.p-can,.p-page,.p-absent,.p-none,.p-unread').forEach(function(e){e.classList.remove('pr','pn','failed','pc','p-can','p-page','p-absent','p-none','p-unread')});
  all('#view-routes .step').forEach(function(e){paint(e,null,true)});
  all('.rp').forEach(function(e){e.textContent=''});
  bar.className='';bar.innerHTML='';selFail=null;
  if(!quiet){refreshPanels();remember()}
}
var SETW={confirmed:'predicted and confirmed',not_affected:'predicted, not affected',not_predicted:'affected, not predicted',not_testable:'predicted, not testable',not_reached:'not reached'};
var VW={broken:'broke',degraded:'degraded',backend_only:'quiet failure',consistent:'consistent',no_change:'no change',unknown:'could not be judged',not_reached:'not reached'};
function expOf(id){return (D.compare[id]||[])[0]||null}
function setOf(sets,id){var k=null;Object.keys(sets).forEach(function(n){if(sets[n].indexOf(id)>=0)k=n});return k}
function routeTest(x,rid){
  var v=x.route_verdict[rid],k=setOf(x.routes,rid);
  return (v?VW[v]||v:'not run')+(k?' ('+SETW[k]+')':'');
}
function setCounts(x){
  return ['confirmed','not_affected','not_predicted','not_testable','not_reached'].map(function(k){
    return '<b>'+x.steps[k].length+'</b> '+SETW[k]}).join(' · ')+' <span class="hint">(steps; routes: '+
    ['confirmed','not_affected','not_predicted','not_testable'].map(function(k){return x.routes[k].length+' '+SETW[k]}).join(', ')+')</span>';
}
function paintExperiment(){      // the fault test of the simulated component, if there is one: only that component's colours show
  all('#view-routes .step .pe').forEach(function(e){e.parentNode.removeChild(e)});
  if(!selFail)return;
  var x=expOf(selFail),f=D.faults[selFail]||{};
  if(!x)return;
  all('#view-routes .step').forEach(function(e){
    var sid=e.getAttribute('data-step'),k=setOf(x.steps,sid);
    paint(e,f[sid]||null,false);
    if(!k&&!f[sid])return;
    var d=document.createElement('div');d.className='pw pe pj pe-'+(k||'none');
    d.textContent='test: '+(f[sid]?VW[f[sid][0]]||f[sid][0]:'not run')+(k?' — '+SETW[k]:'');e.appendChild(d)});
}
function refreshPanels(){
  if(selComp)pickComp(selComp,true);
  if(selStep)pickStep(selStep,true);else if(selRoute)pickRoute(selRoute,true);
}
function setFail(id,quiet){
  var P=D.cascade[id];if(!P)return;
  clearFail(true);selFail=id;
  comps().forEach(function(e){
    var c=e.getAttribute('data-comp');
    if(c===id){e.classList.add('failed');ptag(e,'fails (simulated)')}
    else if(P.levels[c]){e.classList.add('pr');ptag(e,LV[Math.min(P.levels[c][0],3)])}
    else if(P.deps.indexOf(c)>=0){e.classList.add('pn');ptag(e,short(id)+' depends on it — not affected','nd')}
  });
  var chain={};P.chain.forEach(function(p){chain[p[0]+'|'+p[1]]=1});
  all('#view-arch .eg').forEach(function(e){if(chain[e.getAttribute('data-a')+'|'+e.getAttribute('data-b')])e.classList.add('pc')});
  all('#view-routes .step').forEach(function(e){
    var c=P.steps[e.getAttribute('data-step')],d=document.createElement('div');
    e.classList.add('p-'+c);d.className='pw pj pw-'+c;
    d.textContent=(c==='can'||c==='page')&&P.step_chain[e.getAttribute('data-step')]?'can break '+P.step_chain[e.getAttribute('data-step')]:(c==='can'?'can break if '+short(id)+' fails':D.pwords[c]);e.appendChild(d)});
  all('#view-routes .route').forEach(function(e){
    var rid=e.getAttribute('data-route'),v=P.routes[rid],rp=e.querySelector('.rp'),x=expOf(id);
    if(rp&&v)rp.textContent='If '+short(id)+' fails: '+routeWords(v,id)+(x?' · test: '+routeTest(x,rid):'')});
  paintExperiment();
  var x=expOf(id),cm=x?'<div class="hint">'+esc(x.line)+'</div><div>'+setCounts(x)+'</div><details><summary>the five sets, with names</summary>'+cmpHtml(id)+'</details>':'';
  bar.className='on';
  bar.innerHTML='<b>Simulated failure: '+esc(short(id))+'</b> <span class="hint">a prediction from the dependency graph, not a test</span><button type="button" id="clearfail">Clear failure</button>'
    +'<div class="find">'+esc(P.find)+'</div><div>'+esc(P.words)+'</div><div>'+esc(P.explain)+'</div>'
    +(P.every?'<div class="hint">It is on the path of every request: every step that reached the backend can break.</div>':'')
    +(P.cycle.length?'<div class="hint">On a cycle with it (it depends on them too): '+P.cycle.map(short).map(esc).join(', ')+'.</div>':'')
    +cm+'<div class="hint">'+esc(D.pnote)+'</div>';
  document.getElementById('clearfail').addEventListener('click',function(){clearFail()});
  scrollToFail();
  if(!quiet){refreshPanels();remember()}
}
// ---- wiring
all('.tab').forEach(function(t){t.addEventListener('click',function(){show(t.getAttribute('data-tab'));remember()})});
all('#view-routes .route').forEach(function(e){e.addEventListener('click',function(ev){if(ev.target.closest('.step'))return;pickRoute(e.getAttribute('data-route'))})});
all('#view-routes .step').forEach(function(e){e.addEventListener('click',function(){pickStep(e.getAttribute('data-step'))})});
comps().forEach(function(e){e.addEventListener('click',function(){pickComp(e.getAttribute('data-comp'))})});
pr.innerHTML=HINT_R;pa.innerHTML=HINT_A;
// ---- start: the hash, else the stored one, else Routes
(function(){
  var h=(location.hash||stored()||'#routes').replace(/^#/,''),fl=h.match(/&fail=(.*)$/);
  if(fl)h=h.slice(0,fl.index);
  var m=h.match(/^(routes|arch)(?:\\/(.*))?$/),tab=m?m[1]:'routes',id=m&&m[2]?decodeURIComponent(m[2]):'';
  if(fl&&D.cascade[decodeURIComponent(fl[1])])setFail(decodeURIComponent(fl[1]),true);
  show(tab);
  if(!known(tab,id))return;
  if(tab==='routes'&&id)(id.indexOf('step:')===0?pickStep(id.slice(5),true):pickRoute(id,true));
  if(tab==='arch'&&id)pickComp(id,true);
})();
})();
</script>"""


def render(data: dict, title: str = "") -> str:
    svg, lay = arch_svg(data)
    out = ['<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">',
           f"<title>{fm._esc(title or data['app'] + ' — flow map')}</title>", STYLE, "</head><body>", fm._header_top(data)]
    out.append('<div class="tabs"><button class="tab on" type="button" data-tab="routes">Routes</button>'
               '<button class="tab" type="button" data-tab="arch">Architecture &amp; load</button></div>')
    out.append('<div id="failbar"></div><div class="view on" id="view-routes">' + findings(data, "routes") + routes_legend(data)
               + '<div class="layout"><div class="scroll" id="routes">' + routes_html(data) + '</div><aside class="panel" id="panel-routes"></aside></div>'
               + _notes(ROUTE_NOTES) + "</div>")
    out.append('<div class="view" id="view-arch">' + findings(data, "arch") + arch_legend(data)
               + '<div class="layout"><div class="scroll">' + svg + '</div><aside class="panel" id="panel-arch"></aside></div>'
               + fm._traffic_notes(data) + _notes(arch_notes(data)) + "</div>")
    out.append(f'<script id="data" type="application/json">{views_json(data, lay)}</script>')
    out.append(SCRIPT)
    out.append("</body></html>\n")
    return "\n".join(out)
