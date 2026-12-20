"""The load of components on the map (plan item 16), from the `services` / `databases` / `queues` sections of a
traffic file. Words first: every box says its number and rank, a neutral bar shows relative size, no new colour. What the
file did not count is said so, never left blank."""
from __future__ import annotations

from .heat import parse_time

SECTIONS = ("services", "databases", "queues")
EDGE_SHARES = (0.1, 0.5)            # of the busiest drawn service -> store pair: thin below the first, thick above the second
NOT_COUNTED = "load not counted"
NO_CALLS = "no database or queue calls seen"
NO_PAIRS = "service calls not available: the traffic file has no caller pairs"
SERVICE_CHARS, STORE_CHARS = 36, 38          # characters of one line in a box of the services / the databases column


def _minutes(period_from: str, period_to: str, excluded: list) -> int | None:
    start, end = parse_time(period_from), parse_time(period_to)
    if not start or not end:
        return None
    seconds = (end - start).total_seconds()
    for w in excluded:
        seconds -= (parse_time(w["to"]) - parse_time(w["from"])).total_seconds()
    return max(1, round(seconds / 60))


def _ordinal(n: int) -> str:
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def _count(n: int, word: str) -> str:
    return f"{n:,} {word}{'' if n == 1 else 's'}"


def _short(component: str) -> str:
    return component.split(":", 1)[1]


def _wrap(words: list, width: int) -> list:
    """The words joined by spaces into lines of at most `width` (a longer word stands alone)."""
    lines: list = []
    for word in words:
        if lines and len(lines[-1]) + 1 + len(word) <= width:
            lines[-1] += " " + word
        else:
            lines.append(word)
    return lines


def _used_by(callers: list) -> list:
    """Every caller of a database with its count, as text for the box: `calls by: a 2,644, b 13`."""
    items = [f"{s} {n:,}" + ("," if i < len(callers) - 1 else "") for i, (s, n) in enumerate(callers)]
    return _wrap(["calls by:", *items], STORE_CHARS)


def _ranked(rows: list, key: str, prefix: str) -> dict:
    """{component id: (row, rank, how many are ranked)}; equal counts share a rank."""
    counts = [r["count"] for r in rows]
    return {prefix + r[key]: (r, 1 + sum(1 for c in counts if c > r["count"]), len(counts)) for r in rows}


def _silent(sections: dict, services: set, calling: set) -> set:
    """The services of which it may be SAID that no database or queue call was seen: both were counted, nothing was
    left out whole, and the service itself was not left out of one."""
    if not ("databases" in sections and "queues" in sections):
        return set()
    out_of = [e for k in ("databases", "queues") for e in sections[k].get("excluded", [])]
    if any("service" not in e for e in out_of):
        return set()
    return services - calling - {"service:" + e["service"] for e in out_of}


def _label(caller: str, library: str) -> str:
    """How a caller outside the application is named: a browser says so (what the file's own library name shows)."""
    return f"browser ({caller})" if "browser" in library.lower() else caller


def service_calls(services: dict, databases: dict | None = None, queues: dict | None = None):
    """Service -> service calls of the traffic file (plan item 14): the `counted` pairs whose caller and callee are both
    services of the file (its service rows, and the services it names as the caller of a database or the publisher / consumer of a
    queue: a consumer has no server spans of its own). A caller that is not one (a browser, a load generator) is OUTSIDE the application:
    it is named on the callee in words and is no node. None when the file has no `pairs` (an older file). The counts are the
    file's own; two pairs of the same two services (two libraries) are one edge with their sum."""
    if "pairs" not in services:
        return None
    known = {r["service"] for r in services["rows"]} | {e["service"] for e in services.get("excluded", []) if "service" in e}
    for r in (databases or {}).get("rows", []):                    # a service the file names as a database caller or a queue
        known |= set(r.get("callers") or {})                       # publisher / consumer is a service too, with or without
    for r in (queues or {}).get("rows", []):                       # server spans of its own
        known |= set(r.get("published") or {}) | set(r.get("consumed") or {})
    edges: dict = {}
    external: dict = {}
    not_drawn: list = []
    for p in services["pairs"]:
        if p.get("role") != "counted":
            continue
        caller, callee, n = p["caller"], p["callee"], p["count"]
        if callee not in known or caller == callee:
            not_drawn.append({"caller": caller, "callee": callee, "count": n,
                              "why": "the callee is not a service of the file" if callee not in known else "a service calling itself"})
        elif caller in known:
            key = ("service:" + caller, "service:" + callee)
            edges[key] = edges.get(key, 0) + n
        else:
            by = external.setdefault("service:" + callee, {})
            label = _label(caller, p.get("library", ""))
            by[label] = by.get(label, 0) + n
    return {"edges": edges, "external": {c: sorted(v.items(), key=lambda kv: (-kv[1], kv[0])) for c, v in external.items()},
            "not_drawn": not_drawn}


def _services_word(n: int) -> str:
    return f"{n} service{'' if n == 1 else 's'}"


def _call_words(calls: dict, comps: dict) -> None:
    """The words of a box and of its panel for the service calls: how many services it calls and is called by (the counts are
    services only), the lists sorted by count, and the callers outside the application on a line of their own."""
    out_of: dict = {}
    into: dict = {}
    for (a, b), n in calls["edges"].items():
        out_of.setdefault(a, []).append((b, n))
        into.setdefault(b, []).append((a, n))
    ordered = lambda rows: sorted(rows, key=lambda r: (-r[1], r[0]))      # noqa: E731
    for cid in comps:
        if not cid.startswith("service:"):
            continue
        calls_to, called_by = ordered(out_of.get(cid, [])), ordered(into.get(cid, []))
        outside = calls["external"].get(cid, [])
        said = [x for x in (f"calls {_services_word(len(calls_to))}" if calls_to else "",
                            f"called by {_services_word(len(called_by))}" if called_by else "") if x]
        lines = _wrap([", ".join(said)], SERVICE_CHARS) if said else []
        detail = []
        if calls_to:
            detail.append("calls: " + ", ".join(f"{_short(b)} {n:,}" for b, n in calls_to))
        if called_by:
            detail.append("called by: " + ", ".join(f"{_short(a)} {n:,}" for a, n in called_by))
        if outside:
            text = "from outside the application: " + ", ".join(f"{who} {n:,}" for who, n in outside)
            lines += _wrap(["from", "outside:", *[f"{who} {n:,}" + ("," if i < len(outside) - 1 else "") for i, (who, n) in enumerate(outside)]],
                           SERVICE_CHARS)
            detail.append(text)
        if said:                                                  # which lines are the summary: a selection replaces them
            comps[cid]["call_at"] = [len(comps[cid]["lines"]), len(_wrap([", ".join(said)], SERVICE_CHARS))]
        comps[cid]["lines"] = comps[cid]["lines"] + lines
        comps[cid]["detail"] = comps[cid]["detail"] + detail


def relations(edges: dict) -> dict:
    """What a selection says on the boxes of the other services (plan item 14): for each service, the services it calls or is called
    by, and for each of them the words of the relation TO THE SELECTED ONE, with the count: "← called by checkout · 6" on a service
    the selected one calls, "calls checkout · 20 →" on one that calls it (both lines when both)."""
    out: dict = {}
    for (a, b), n in sorted(edges.items()):
        out.setdefault(a, {}).setdefault(b, []).append(f"← called by {_short(a)} · {n:,}")
        out.setdefault(b, {}).setdefault(a, []).append(f"calls {_short(b)} · {n:,} →")
    return {sel: {other: sorted(lines, key=lambda t: not t.startswith("←")) for other, lines in rel.items()} for sel, rel in out.items()}


def build(sections: dict, missing: dict, when: str, component_ids: set, paired: set = frozenset()) -> dict:
    """`paired`: the services the footprints show calling a database or a queue."""
    services = sections.get("services") or {"rows": [], "excluded": []}
    databases = sections.get("databases") or {"rows": [], "excluded": []}
    queues = sections.get("queues") or {"rows": [], "excluded": []}
    comps: dict = {}

    entry = set((services.get("entry") or {}).get("services") or [])
    gateway = (services.get("entry") or {}).get("gateway")
    top = max((r["count"] for r in services["rows"]), default=0)
    ranks = _ranked([r for r in services["rows"] if r["service"] not in entry], "service", "service:")
    for row in services["rows"]:
        cid = "service:" + row["service"]
        said = f"{_count(row['count'], 'request')} {when}"
        if row["service"] in entry:                       # every request comes in through it: not a place in a ranking
            lines = [said] if row["service"] == gateway else [said, "entry"]        # the gateway's box has its own mark
            heading = f"handled {said} — an entry service, not ranked"
        else:
            _, rank, of = ranks[cid]
            lines = [said, f"{_ordinal(rank)} of {of} services"]
            heading = f"handled {said} — {_ordinal(rank)} of {of} services counted, entry services apart"
        detail = [heading, f"check: {row['check']}"]
        detail += [f"from {s}: {n:,}" for s, n in sorted((row.get("callers") or {}).items(), key=lambda kv: (-kv[1], kv[0]))]
        if row.get("no_caller"):
            lonely = row["no_caller"]
            detail.append(f"{lonely['count']:,} of them had no caller: {', '.join(lonely['operations'])}")
        if row.get("no_parent"):
            orphan = row["no_parent"]
            detail.append(f"{orphan['count']:,} of them had no parent span: {', '.join(orphan['operations'])}")
        comps[cid] = {"lines": lines, "share": row["count"] / top, "detail": detail}

    top = max((r["count"] for r in databases["rows"]), default=0)
    for cid, (row, rank, of) in _ranked(databases["rows"], "unit", "").items():
        said = f"{_count(row['count'], 'call')} {when}"
        callers = sorted(row["callers"].items(), key=lambda kv: (-kv[1], kv[0]))
        comps[cid] = {"lines": [said, f"{_ordinal(rank)} of {of} databases", *_used_by(callers)],
                      "share": row["count"] / top,
                      "detail": [f"received {said} — {_ordinal(rank)} of {of} databases counted",
                                 *[f"from {s}: {n:,}" for s, n in callers], databases.get("check", "")]}

    top = max((r["count"] for r in queues["rows"]), default=0)
    for row in queues["rows"]:
        got = sorted(row["consumed"].items())
        comps[row["unit"]] = {
            "lines": [f"{_count(row['count'], 'message')} {when}", *[f"to {s}: {n:,}" for s, n in got]],
            "share": row["count"] / top if top else None,
            "detail": [f"{_count(row['count'], 'message')} published {when}",
                       *[f"published by {s}: {n:,}" for s, n in sorted(row["published"].items())],
                       *[f"consumed by {s}: {n:,}" for s, n in got]]}

    left_out = {}
    for e in services.get("excluded", []):
        if "service" in e:
            left_out["service:" + e["service"]] = e["why"]
    for section in (databases, queues):
        for e in section.get("excluded", []):
            if "unit" in e and "service" not in e:
                left_out[e["unit"]] = e["why"]
    for e in queues.get("excluded", []):                      # one consumer of a counted queue left out
        if "unit" in e and "service" in e and e["unit"] in comps:
            comps[e["unit"]]["detail"].append(f"consumer {e['service']} not counted: {e['why']}")
    for cid, why in left_out.items():
        comps[cid] = {"lines": [NOT_COUNTED], "share": None, "detail": [f"{NOT_COUNTED}: {why}"]}

    have = {"service": "services" in sections, "db": "databases" in sections, "queue": "queues" in sections}
    for cid in component_ids:
        kind = cid.split(":", 1)[0]
        if cid in comps:
            continue
        if have.get(kind):
            comps[cid] = {"lines": ["none in the traffic file"], "share": None,
                          "detail": ["the traffic file has nothing for this component in the period"]}
        else:
            why = missing.get({"service": "services", "db": "databases", "queue": "queues"}[kind], "not asked for")
            comps[cid] = {"lines": [NOT_COUNTED], "share": None, "detail": [f"{NOT_COUNTED}: {why}"]}

    edges: dict = {}
    for row in databases["rows"]:
        for service, n in row["callers"].items():
            edges[("service:" + service, row["unit"])] = n
    for row in queues["rows"]:
        for service, n in row["published"].items():
            edges[("service:" + service, row["unit"])] = n

    consumed = {(row["unit"], "service:" + s): n for row in queues["rows"] for s, n in row["consumed"].items()}

    # seen in production traffic, on no crawled route
    used: dict = {}
    for row in databases["rows"]:
        for service, n in row["callers"].items():
            used.setdefault("service:" + service, []).append(f"{_count(n, 'call')} to {_short(row['unit'])}")
    for row in queues["rows"]:
        for service, n in row["published"].items():
            used.setdefault("service:" + service, []).append(f"{_count(n, 'message')} to {_short(row['unit'])}")
        for service, n in row["consumed"].items():
            used.setdefault("service:" + service, []).append(f"{_count(n, 'message')} from {_short(row['unit'])}")
    every_service = {c for c in set(comps) | set(used) | component_ids if c.startswith("service:")}
    silent = _silent(sections, every_service, {s for s, _ in edges} | {s for _, s in consumed} | set(paired))
    for cid in silent & set(comps):
        comps[cid]["lines"] = comps[cid]["lines"] + [NO_CALLS]
        comps[cid]["detail"] = comps[cid]["detail"] + [NO_CALLS]
    calls = service_calls(services, databases, queues)
    if calls:
        _call_words(calls, comps)
    outside = []
    for cid in sorted((set(comps) | set(used)) - component_ids):
        load = comps.get(cid, {"lines": [], "share": None})
        said = [x for x in load["lines"][:1]]
        width = SERVICE_CHARS if cid.startswith("service:") else STORE_CHARS
        lines = [x for line in load["lines"] + used.get(cid, []) for x in _wrap(line.split(" "), width)]
        outside.append({"id": cid, "text": "; ".join(said + used.get(cid, [])), "lines": lines, "share": load["share"]})

    return {"components": comps, "edges": edges, "consumed": consumed, "silent": silent, "outside": outside, "when": when,
            "entry": (services.get("entry") or {}), "missing": dict(missing),
            "calls": calls["edges"] if calls else None, "calls_not_drawn": calls["not_drawn"] if calls else [],
            "unresolved": [{"caller": u["caller"], "target": u.get("target", ""), "count": u["count"]} for u in (services.get("unresolved") or [])],
            "findings": _findings(services, databases, outside, when, calls)}


def _widest(calls) -> str:
    """The service called by the most services: what a fault of it can reach (plan item 14, "can" as agreed)."""
    into: dict = {}
    for (a, b), _n in (calls or {"edges": {}})["edges"].items():
        into.setdefault(b, set()).add(a)
    if not into:
        return ""
    most = max(len(v) for v in into.values())
    top = sorted(b for b, v in into.items() if len(v) == most)
    if most < 2:
        return ""
    if len(top) == 1:
        who = sorted(_short(a) for a in into[top[0]])
        return (f"Widest dependency: {_short(top[0])} is called by {_services_word(most)} ({', '.join(who)}): "
                f"if it fails, they can lose a dependency.")
    return (f"Widest dependencies: {', '.join(_short(b) for b in top)} are each called by {_services_word(most)}: "
            f"if one fails, the services that call it can lose a dependency.")


def _deepest(calls) -> str:
    """The service that calls the most distinct other services: what a fault of any of them can reach from it."""
    out: dict = {}
    for (a, b), _n in (calls or {"edges": {}})["edges"].items():
        out.setdefault(a, set()).add(b)
    if not out:
        return ""
    most = max(len(v) for v in out.values())
    top = sorted(a for a, v in out.items() if len(v) == most)
    if most < 2:
        return ""
    if len(top) == 1:
        who = sorted(_short(b) for b in out[top[0]])
        return f"Depends on the most services: {_short(top[0])} calls {_services_word(most)} ({', '.join(who)})."
    return f"Depend on the most services: {', '.join(_short(a) for a in top)} each call {_services_word(most)}."


def _findings(services: dict, databases: dict, outside: list, when: str, calls=None) -> list[str]:
    out = []
    entry = set((services.get("entry") or {}).get("services") or [])
    gateway = (services.get("entry") or {}).get("gateway")
    after = [r for r in services["rows"] if r["service"] not in entry]
    if after:
        most = max(r["count"] for r in after)
        names = ", ".join(r["service"] for r in after if r["count"] == most)
        first = ", ".join(sorted(entry, key=lambda s: (s != gateway, s)))          # the gateway first
        # mostly requests with no parent span: the ranking is not caller load, and says so
        top = [r for r in after if r["count"] == most]
        apart = [(r["service"], (r.get("no_parent") or {}).get("count", 0)) for r in top]
        apart = [(s, n) for s, n in apart if 2 * n > most]
        split = ""
        if len(apart) == 1 and len(top) == 1:
            split = f" ({apart[0][1]:,} without a parent span)"
        elif apart:
            split = " (without a parent span: " + ", ".join(f"{s} {n:,}" for s, n in apart) + ")"
        text = f"Busiest after entry services ({first}): {names}, {_count(most, 'request')}{split} {when}."
        uncounted = [e["service"] for e in services.get("excluded", []) if "service" in e]
        if uncounted:
            text += f" Not counted, so it may be busier: {', '.join(uncounted)}."
        out.append(text)
    if databases["rows"]:
        first = max(databases["rows"], key=lambda r: r["count"])
        callers = ", ".join(f"{s} {n:,}" for s, n in sorted(first["callers"].items(), key=lambda kv: (-kv[1], kv[0])))
        text = f"Busiest database: {_short(first['unit'])}, {_count(first['count'], 'call')} {when}, from {callers}."
        uncounted = [_short(e["unit"]) for e in databases.get("excluded", []) if "unit" in e]
        if uncounted:
            text += f" Not counted: {', '.join(uncounted)}."
        out.append(text)
    widest = _widest(calls)
    if widest:
        out.append(widest)
    deepest = _deepest(calls)
    if deepest:
        out.append(deepest)
    lost = services.get("unresolved") or []
    if lost:                                  # said, not dropped: calls the file could not attribute to a service
        top = sorted(lost, key=lambda u: (-u["count"], u["caller"], u["target"]))[:3]
        named = ", ".join(f"{u['caller']} to {u['target'] or 'no target'} {u['count']:,}" for u in top)
        out.append(f"Unresolved: {_count(sum(u['count'] for u in lost), 'client call')} could not be attributed to any "
                   f"service ({named}{', ...' if len(lost) > len(top) else ''}).")
    names = [_short(x["id"]) for x in outside if x["id"].startswith("service:")]
    if names:
        out.append(f"{_count(len(names), 'service')} with production traffic that no crawled step reaches: "
                   f"{', '.join(names)}.")
    return out


def edge_step(n: int, busiest: int) -> int:
    """1 thin, 2 medium, 3 thick."""
    return 1 if n < EDGE_SHARES[0] * busiest else 2 if n <= EDGE_SHARES[1] * busiest else 3
