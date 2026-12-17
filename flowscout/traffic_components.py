"""Load of services, databases and queues for `flowscout traffic` (plan item 16). Same backend, same period, same
windows as the route counts. A count that cannot be established is left out WITH its reason, never approximated.

- counts are instant metric queries GROUPED by attributes, never filtered with `attribute = nil` (Tempo 3.0.0 loses
  spans with it); in every piece the groups must add up to the same selector counted without grouping;
- services: server spans, without the libraries that full traces show to make only nested ones. Requests with no caller
  anywhere in the traces (an operation all of whose sampled spans have no parent) stay in the count and are shown apart;
  the rest must agree with the client spans of the services that call it (another instrumentation);
- databases: client spans with `db.system(.name)`, not nested in another such span of the same service. The database
  itself is not asked: there is no independent check;
- queues: `producer` spans by destination; consumed by `process` spans, else `receive`; a batch of several messages is
  refused; a consumer must agree with what was published;
- a client span that names no target (rpc.service, upstream_cluster, server.address) is attributed to the host of its
  url.full / http.url; which service that host is, the traces tell, as for any other target. Grouped, never filtered;
  only host names leave the answer, and what has no host is shown as unresolved;
- a copy of a span in any sampled trace refuses the whole file (checked for every service, not one kind);
- CALLERS come from metrics, not from the sample: every `{kind=client}` group by caller, library and target over the
  whole period is a pair, so a caller of one request is found as surely as one of ten thousand. The sample is used for
  structure only: which service a target reaches (learnt per target, from any caller) and which library of a caller is
  the outer one. What it cannot place is listed as unresolved WITH its count, never dropped and never guessed; the groups
  of each caller must add up to that caller's client spans, else no services section.
"""
from __future__ import annotations

from collections import Counter
from urllib.parse import urlsplit

from . import otel
from .api_calls import normalize_api_path
from .traffic import TOLERANCE_FLOOR, SeriesLimit, TrafficError, _quoted, iso, search_slices

KINDS = ("services", "databases", "queues")
SAMPLE_SLICES, SAMPLE_PER_SLICE = 6, 10
MIN_TRACES = 30          # or every span of the service is in the sample

SERVICE_RULE = ("server spans of the service, without the instrumentation libraries that only make server spans nested "
                "in another server span of it (learnt from full traces)")
NO_CALLER_RULE = ("an operation (span name) all of whose sampled server spans have no parent span: nothing in any trace "
                  "called it: health checks and scrapes, and also requests of a client that sends no telemetry. "
                  "Counted, and shown apart")
SERVICE_CHECK = (f"the requests with a parent span (those without one are a named line, `no_parent`, and stay in the total) "
                 f"against the client spans of the calling services, within the tolerance (or {TOLERANCE_FLOOR} requests); "
                 "a difference inside it is named in the row (`difference`), never silent")
PAIRS_RULE = ("every client span group by caller, library and target over the period is a pair; the sampled traces say which "
              "service a target reaches (any caller) and which library of a caller is the outer one, never which pairs "
              "exist or how many calls they carry; a pair they cannot place is unresolved, with its count")
PAIRS_CHECK = "the groups of each caller add up to that caller's client spans, in every piece"
CAPPED_WHY = "its distinct targets exceed the backend's series limit, so its calls cannot be attributed"
TARGET_RULE = ("a client span with no rpc.service, upstream_cluster or server.address is attributed to the host of its "
               "url.full, else http.url; which service a host is, full traces show. Without a host it stays unresolved")
DATABASE_RULE = ("client spans with db.system(.name) not nested in another such span of the same service; one span, one "
                 "call")
DATABASE_CHECK = "no independent check: the database itself is not asked"
QUEUE_RULE = ("published: producer spans per destination; consumed: per consuming service its `process` spans, else its "
              "`receive` spans; a batch of more than one message is refused")
QUEUE_CHECK = "each consumer against the messages published to the destination, within the tolerance"
ENTRY_RULE = ("the service whose routes are counted, its gateway, and every service whose callers are all outside the "
              "application (they handle no requests of it)")

SERVICE_BY = ("resource.service.name", "instrumentation:name", "name")
CALL_BY = ("resource.service.name", "instrumentation:name", "span.rpc.service", "span.upstream_cluster",
           "span.server.address")
CALLER_BY = ("resource.service.name",)
# Tempo takes at most 5 attributes in a `by (...)`: the database calls are told apart by a second grouping of the same spans
DB_CALL_BY = ("resource.service.name", "instrumentation:name", "span.server.address", "span.db.system",
              "span.db.system.name")
PRESENT_BY = ("resource.service.name", "kind", "resource.telemetry.sdk.language")
HOST_BY = ("span.rpc.service", "span.upstream_cluster", "span.server.address", "span.http.url", "span.url.full")
DB_BY = ("resource.service.name", "span.db.system", "span.db.system.name", "span.server.address", "span.server.port")
DB_OLD_BY = ("resource.service.name", "span.db.system", "span.db.system.name", "span.net.peer.name",
             "span.net.peer.port")
MESSAGE_BY = ("resource.service.name", "kind", "span.messaging.system", "span.messaging.destination.name",
              "span.messaging.operation")
MESSAGE_OLD_BY = ("resource.service.name", "kind", "span.messaging.system", "span.messaging.destination",
                  "span.messaging.operation.type")
BATCH_BY = ("resource.service.name", "span.messaging.system", "span.messaging.destination.name",
            "span.messaging.batch.message_count")


def _query(sel: str, by: tuple) -> str:
    return f"{sel} | count_over_time() by ({', '.join(by)})"


def grouped(backend, sel: str, by: tuple, pieces: list) -> Counter:
    """The groups of a selector over every piece, which must add up to the selector counted ungrouped, piece by piece."""
    out: Counter = Counter()
    for a, b in pieces:
        groups = backend.count(sel, by, a, b)
        total = sum(backend.count(sel, (), a, b).values())
        if sum(groups.values()) != total:
            raise TrafficError(f"from {iso(a)} to {iso(b)} the backend counts {total} spans of {sel}, but "
                               f"{sum(groups.values())} when grouped: spans were lost or repeated, so the counts cannot be "
                               "trusted")
        out += groups
    return out


def _attr(span: dict, *names) -> str:
    return otel._attr_value(span.get("attributes"), names)


def _db_system(span: dict) -> str:
    return _attr(span, *otel.ATTRIBUTE_ALIASES["db_system"])


def _host(url: str) -> str:
    try:
        return urlsplit(url).hostname or ""
    except ValueError:
        return ""


def _target(span: dict) -> str:
    """What a client span says it called, in the order the metric side can group by."""
    return (_attr(span, "rpc.service") or _attr(span, "upstream_cluster") or _attr(span, "server.address")
            or _host(_attr(span, "url.full") or _attr(span, "http.url")))


class Calls:
    """The client spans of the period by caller, library and target: `groups` {(caller, library, rpc, cluster, address):
    spans}; `databases` {(caller, library, address, db system, db system name): spans} (the same spans grouped the other way,
    to tell a database call from a call to a service); `totals` {caller: client spans}; `capped` {caller: why} for a caller
    whose distinct targets exceeded the backend's series limit (its groups are in neither, its count is in `totals`)."""

    def __init__(self, groups: Counter, databases: Counter, totals: Counter, capped: dict):
        self.groups, self.databases, self.totals, self.capped = groups, databases, totals, capped


def call_groups(backend, pieces: list) -> Calls:
    """Every client span group, from metrics only. In every piece, in each of the two groupings, the groups of each caller
    must add up to that caller's client spans (counted by caller alone), and those to all client spans, or TrafficError.
    When an answer is over the series limit the callers are grouped one by one; a caller still over it is `capped`, the
    others and the section stay."""
    selector = "{kind=client}"
    out = {"groups": Counter(), "databases": Counter()}
    totals: Counter = Counter()
    capped: dict = {}
    for a, b in pieces:
        per_caller = backend.count(selector, CALLER_BY, a, b)
        everything = sum(backend.count(selector, (), a, b).values())
        if sum(per_caller.values()) != everything:
            raise TrafficError(f"from {iso(a)} to {iso(b)} the backend counts {everything} client spans, but "
                               f"{sum(per_caller.values())} when grouped by caller: spans were lost or repeated, so the "
                               "counts cannot be trusted")
        for name, by in (("groups", CALL_BY), ("databases", DB_CALL_BY)):
            try:
                found = backend.count(selector, by, a, b)
            except SeriesLimit:
                found = Counter()
                for (caller,) in per_caller:
                    try:
                        found += backend.count("{kind=client && resource.service.name=" + _quoted(caller) + "}", by, a, b)
                    except SeriesLimit:
                        capped[caller] = CAPPED_WHY
            seen: Counter = Counter()
            for key, n in found.items():
                seen[(key[0],)] += n
            for caller, n in per_caller.items():
                if caller[0] not in capped and seen[caller] != n:
                    raise TrafficError(f"from {iso(a)} to {iso(b)} {caller[0]} has {n} client spans, but {seen[caller]} "
                                       "in their groups: spans were lost or repeated, so the callers cannot be trusted")
            if any(k not in per_caller for k in seen):
                raise TrafficError(f"from {iso(a)} to {iso(b)} the groups name a caller that the count by caller does not")
            out[name] += found
        totals += Counter({k[0]: n for k, n in per_caller.items()})
    for caller in capped:
        for name in out:
            for key in [k for k in out[name] if k[0] == caller]:
                del out[name][key]
    return Calls(out["groups"], out["databases"], totals, capped)


def attribute_targets(backend, pieces: list, calls: Calls) -> tuple[Counter, dict, Counter]:
    """(client spans by (caller, library, target), what happened to those that named no target, database calls by
    (caller, library, address)). A span with a db system is a database call, not a call to a service: those are taken out
    of the groups first (the second grouping says how many, per caller, library and address). Resolved by host and
    unresolved add up to all of the target-less ones, or the second grouping of them is not trusted."""
    out: Counter = Counter()
    bare: Counter = Counter()
    databases: Counter = Counter()
    left: Counter = Counter()                         # database spans of the second grouping not yet found in the first
    for (caller, library, address, old, new), n in calls.databases.items():
        if old or new:
            left[(caller, library, address)] += n
    for (caller, library, rpc, cluster, address), n in calls.groups.items():
        if not (rpc or cluster) and left[(caller, library, address)]:
            taken = min(n, left[(caller, library, address)])
            left[(caller, library, address)] -= taken
            databases[(caller, library, address)] += taken
            n -= taken
        target = rpc or cluster or address
        if not n:
            continue
        if target:
            out[(caller, library, target)] += n
        else:
            bare[(caller, library)] += n
    if +left:
        raise TrafficError("database client spans of the second grouping are not in the first: spans were lost or repeated")
    no_address: Counter = Counter()                   # database spans with no address: part of the target-less groups
    for (caller, library, address), n in databases.items():
        if not address:
            no_address[(caller, library)] += n
    by_caller = []
    for (caller, library), total in sorted(bare.items()):
        hosts: Counter = Counter()
        row = {"caller": caller, "library": library}
        if library:                                  # without a name the library's spans cannot be selected
            selector = ("{kind=client && resource.service.name=" + _quoted(caller) + " && instrumentation:name="
                        + _quoted(library) + "}")
            try:
                groups = grouped(backend, selector, HOST_BY, pieces)
            except SeriesLimit as exc:
                row["why"] = str(exc)
            else:
                seen = 0
                for (rpc, cluster, address, url, full), n in groups.items():
                    if rpc or cluster or address:
                        continue
                    seen += n
                    host = _host(full or url)
                    if host:
                        hosts[host] += n
                if seen - no_address[(caller, library)] != total:
                    raise TrafficError(f"{caller} ({library}) has {total} client spans without a target in one grouping "
                                       f"and {seen - no_address[(caller, library)]} in the other: spans were lost or "
                                       "repeated")
        for host, n in hosts.items():
            out[(caller, library, host)] += n
        unresolved = total - sum(hosts.values())
        if unresolved:
            out[(caller, library, "")] += unresolved
        row.update(hosts=dict(sorted(hosts.items())), unresolved=unresolved)
        by_caller.append(row)
    total = sum(bare.values())
    unresolved = sum(r["unresolved"] for r in by_caller)
    return out, {"rule": TARGET_RULE, "total": total, "resolved": total - unresolved, "unresolved": unresolved,
                 "by_caller": by_caller}, databases


class Sample:
    """What full traces of the services show. Every span is taken once, whatever number of searches returned it. A trace
    reaches beyond the period and into excluded windows: only the spans that start in a counted piece are learnt from,
    as only those are in the metric counts the sample is compared with."""

    def __init__(self, pieces: list):
        self.pieces = pieces
        self.traces = 0
        self.servers: dict = {}          # service -> {span id: (library, name, place, caller service, call key, root)}
        self.server_traces: dict = {}    # service -> number of traces that hold one of its server spans
        self.db: dict = {}               # service -> {span id: (library, nested)}
        self.db_traces: dict = {}
        self.producers: dict = {}
        self.producer_traces: dict = {}

    def add(self, spans: list) -> None:
        """One whole trace: [(service, library, span, is browser telemetry)]."""
        self.traces += 1
        stored = Counter((service, s.get("spanId")) for service, _, s, _ in spans)
        copied = sum(1 for n in stored.values() if n > 1)
        if copied:
            raise TrafficError(f"{copied} of {len(stored)} spans of a sampled trace are stored more than once (an exporter "
                               "that retried?): every count over this period would be inflated")
        by_id = {s.get("spanId"): (service, library, s) for service, library, s, _ in spans}
        seen: set = set()
        for service, library, span, _ in spans:
            kind, sid = span.get("kind"), span.get("spanId")
            if not self._counted(span):
                continue
            if kind == "SPAN_KIND_SERVER":
                place, caller, key = self._server_place(span, by_id, service)
                self.servers.setdefault(service, {})[sid] = (library, span.get("name") or "", place, caller, key,
                                                             not span.get("parentSpanId"))
                seen.add(("server", service))
            elif kind == "SPAN_KIND_CLIENT" and _db_system(span):
                self.db.setdefault(service, {})[sid] = (library, self._under(span, by_id, service, _db_system))
                seen.add(("db", service))
            elif kind == "SPAN_KIND_PRODUCER":
                nested = self._under(span, by_id, service, lambda s: s.get("kind") == "SPAN_KIND_PRODUCER")
                self.producers.setdefault(service, {})[sid] = (library, nested)
                seen.add(("producer", service))
        holders = {"server": self.server_traces, "db": self.db_traces, "producer": self.producer_traces}
        for what, service in seen:
            holders[what][service] = holders[what].get(service, 0) + 1

    def _counted(self, span: dict) -> bool:
        start = int(span.get("startTimeUnixNano") or 0) / 1e9
        return any(a <= start < b for a, b in self.pieces)

    @staticmethod
    def _under(span, by_id, service, test) -> bool:
        parent, seen = span.get("parentSpanId") or "", set()
        while parent and parent not in seen:
            seen.add(parent)
            found = by_id.get(parent)
            if found is None or found[0] != service:
                return False
            if test(found[2]):
                return True
            parent = found[2].get("parentSpanId") or ""
        return False

    @staticmethod
    def _server_place(span, by_id, service):
        """("outer" | "nested" | "unknown", calling service, what the metric side would group its client span as)."""
        parent, seen = span.get("parentSpanId") or "", set()
        first = True
        while parent and parent not in seen:
            seen.add(parent)
            found = by_id.get(parent)
            if found is None:
                return "unknown", "", None
            owner, library, above = found
            if owner != service:
                key = (owner, library, _target(above)) if first and above.get("kind") == "SPAN_KIND_CLIENT" else None
                return "outer", owner, key
            if above.get("kind") == "SPAN_KIND_SERVER":
                return "nested", "", None
            parent, first = above.get("parentSpanId") or "", False
        return "outer", "", None


def take_sample(backend, pieces: list, wanted: list) -> Sample:
    """Traces for every (service, condition), spread over the period."""
    total = sum(b - a for a, b in pieces)
    ids: list = []
    for service, condition in wanted:
        selector = "{resource.service.name=" + _quoted(service) + " && " + condition + "}"
        for a, b in pieces:
            slices = max(1, round(SAMPLE_SLICES * (b - a) / total))
            for start, end in search_slices(a, b, slices):
                ids += backend.search(selector, start, end, SAMPLE_PER_SLICE)
    sample = Sample(pieces)
    for trace_id in dict.fromkeys(ids):
        sample.add(backend.spans(trace_id))
    return sample


def _nesting(spans: dict, traces: int, counted: int, what: str) -> tuple[list, str]:
    """(libraries that only make nested spans, why the service cannot be counted, else "") from the sampled spans
    {span id: (library, ..., nested)} against the number the metric counts."""
    if traces < MIN_TRACES and len(spans) != counted:
        return [], (f"the sample holds {len(spans)} of its {counted} {what} in {traces} traces: at least {MIN_TRACES} "
                    "traces, or all of the spans, are needed")
    libraries: dict = {}
    for library, nested in spans.values():
        libraries.setdefault(library, set()).add(nested)
    mixed = sorted(n for n, v in libraries.items() if len(v) > 1)
    if mixed:
        return [], f"the library {mixed[0]!r} makes both outer and nested {what}: a metric cannot count one once"
    excluded = sorted(n for n, v in libraries.items() if v == {True})
    if not all(excluded):
        return [], f"the nested {what} name no instrumentation library, so they cannot be left out"
    return excluded, ""


def _differs(a: int, b: int, tolerance: float) -> bool:
    return abs(a - b) > max(TOLERANCE_FLOOR, tolerance * max(a, b))


def _operation_name(name: str) -> str:
    """A span name without anything that could be a value: no query string, ids folded."""
    method, _, rest = name.partition(" ")
    if rest.startswith("/"):
        return f"{method} {normalize_api_path(rest.split('?', 1)[0])}"
    return name.split("?", 1)[0][:120]


# ---------------------------------------------------------------- services

def parentless(backend, pieces: list, per_name: Counter) -> Counter | None:
    """The server spans with no parent span, by the SERVICE_BY groups. None when they and the spans with a parent do not
    add up to all of them: then no sentence may say which requests had a caller."""
    try:
        roots = grouped(backend, "{kind=server && nestedSetParent<0}", SERVICE_BY, pieces)
        others = grouped(backend, "{kind=server && nestedSetParent>=0}", SERVICE_BY, pieces)
    except TrafficError:
        return None
    return roots if roots + others == per_name else None


def _with_caller(called: int, orphans: Counter | None, verb: str = "") -> str:
    """The counted requests in words. `orphans`: {span name: spans with no parent} of the counted ones, or None."""
    if orphans is None:
        return f"{called} requests (how many of them have a parent span could not be established)"
    without = sum(orphans.values())
    if not without:
        return f"{called} {verb}with a caller"
    most, n = max(sorted(orphans.items()), key=lambda item: item[1])
    share = "mostly " if 2 * n > without else "the most: "
    return (f"{called} requests: {called - without} with a caller, {without} without a parent span "
            f"({share}{_operation_name(most)}: {n})")


def learnt_keys(sample: Sample) -> dict:
    """service -> {(caller, library, target)}: the client span that was the direct parent of a sampled server span of it.
    Structure only: it says where a target leads, never which calls exist."""
    learnt: dict = {}
    for service, spans in sample.servers.items():
        for library, _, place, caller, key, _ in spans.values():
            if place == "outer" and key:
                learnt.setdefault(service, set()).add(key)
    return learnt


def resolve_pairs(learnt: dict, client: Counter, databases: Counter, totals: Counter, capped: dict) -> list:
    """Every pair of the period with what became of it: {caller, library, target, count, callee, role, why}; role is
    `counted` (the callee's caller sum takes it), `nested library` (the same call seen by a library below the outer one),
    `database`, or `unresolved` (with the reason). The target's service is learnt PER TARGET, from any caller."""
    leads: dict = {}
    outer: dict = {}
    for service, keys in learnt.items():
        for caller, library, target in keys:
            leads.setdefault(target or (caller, library), set()).add(service)      # no target: told by caller and library
            outer.setdefault(target, set()).add(library)
    by_pair: dict = {}
    for (caller, library, target), n in client.items():
        by_pair.setdefault((caller, target, "" if target else library), {})[library] = n    # no target: one pair per library
    pairs = []
    for (caller, target, alone), libraries in sorted(by_pair.items()):
        services = leads.get(target or (caller, alone), set())
        why = ""
        if not services:
            why = ("the span names no target" if not target
                   else "the sampled traces never show this target reaching a service")
        elif len(services) > 1:
            why = f"the target goes to more than one service ({', '.join(sorted(services))})"
        counted: list = []
        if not why:
            counted = list(libraries) if len(libraries) == 1 else [x for x in libraries if x in outer[target]]
            if not counted:
                why = "its client spans are in several libraries and the sampled traces do not show which is the outer"
        for library, n in sorted(libraries.items()):
            row = {"caller": caller, "library": library, "target": target, "count": n}
            if why:
                row.update(callee="", role="unresolved", why=why)
                if len(services) > 1:
                    row["candidates"] = sorted(services)
            else:
                (callee,) = services
                row.update(callee=callee, role="counted" if library in counted else "nested library")
            pairs.append(row)
    for (caller, library, address), n in sorted(databases.items()):
        pairs.append({"caller": caller, "library": library, "target": address, "count": n, "callee": "",
                      "role": "database"})
    for caller, why in sorted(capped.items()):
        pairs.append({"caller": caller, "library": "", "target": "", "count": totals[caller], "callee": "",
                      "role": "unresolved", "why": why})
    return pairs


def _unresolved_note(pairs: list) -> str:
    """The unresolved calls in a few words, for a service whose caller sum does not match."""
    lost = [p for p in pairs if p["role"] == "unresolved"]
    if not lost:
        return ""
    biggest = sorted(lost, key=lambda p: (-p["count"], p["caller"], p["target"]))[:3]
    named = ", ".join(f"{p['caller']} -> {p['target'] or 'no target'} {p['count']}" for p in biggest)
    return f"; {sum(p['count'] for p in lost)} client calls could not be attributed to any service ({named})"


def services_section(sample: Sample, per_name: Counter, client: Counter, handles: set, entry: set,
                     tolerance: float, roots: Counter | None = None, databases: Counter | None = None,
                     totals: Counter | None = None, capped: dict | None = None) -> dict:
    """`per_name`: (service, library, span name) -> server spans; `client`: (caller, library, target) -> client spans;
    `handles`: the services with server spans (the application's request handlers)."""
    pairs = resolve_pairs(learnt_keys(sample), client, databases or Counter(), totals or Counter(), capped or {})
    lost = _unresolved_note(pairs)
    ambiguous = {s for p in pairs if p.get("candidates") for s in p["candidates"]}
    blind = sorted(c for c in (capped or {}) if c in handles)     # callers in the application whose calls cannot be placed
    received: dict = {}                                  # service -> {caller: calls}
    for p in pairs:
        if p["role"] == "counted":
            received.setdefault(p["callee"], Counter())[p["caller"]] += p["count"]

    rows, excluded, entries = [], [], set(entry)
    for service in sorted(handles):
        raw = sum(n for (s, _, _), n in per_name.items() if s == service)
        spans = sample.servers.get(service, {})
        unnested = {sid: (v[0], v[2] == "nested") for sid, v in spans.items() if v[2] != "unknown"}
        skip, why = _nesting(unnested, sample.server_traces.get(service, 0), raw, "server spans")
        if why:
            excluded.append({"service": service, "why": why})
            continue
        count = sum(n for (s, lib, _), n in per_name.items() if s == service and lib not in skip)
        outer = [v for v in spans.values() if v[0] not in skip and v[2] != "unknown"]
        names: dict = {}
        for _, name, _, _, _, root in outer:
            names.setdefault(name, set()).add(root)
        lonely = sorted(n for n, v in names.items() if v == {True})
        no_caller = sum(n for (s, lib, name), n in per_name.items() if s == service and lib not in skip and name in lonely)
        by_caller = received.get(service, Counter())
        callers = sorted(by_caller)
        orphans = None
        if roots is not None:           # those of the operations already shown apart are not said twice
            orphans = Counter()
            for (s, lib, name), n in roots.items():
                if s == service and lib not in skip and name not in lonely:
                    orphans[name] += n
        outside_only = bool(callers) and not any(c in handles for c in callers)
        if outside_only and not blind:
            entries.add(service)
        row = {"service": service, "count": count}
        if no_caller:
            row["no_caller"] = {"count": no_caller, "operations": sorted({_operation_name(n) for n in lonely})}
        called = count - no_caller
        without = sum(orphans.values()) if orphans else 0
        with_parent = called - without       # what the callers' client spans are checked against; the total stays `count`
        if without and not outside_only:      # an entry service is not checked: its parentless requests are its own business
            row["no_parent"] = {"count": without, "operations": sorted({_operation_name(n) for n in orphans})}
        if outside_only and blind:
            excluded.append({"service": service, "why": f"the callers seen ({', '.join(callers)}) are outside the "
                                                        f"application, but {', '.join(blind)} (in it) could not be "
                                                        f"attributed: whether it is called from inside is not known{lost}"})
            continue
        if outside_only:
            row["check"] = f"no independent check: called from outside the application only ({', '.join(callers)})"
        elif not called and not callers:
            row["check"] = "nothing called it in the sampled traces"
        else:
            seen = sum(by_caller.values())
            if service in ambiguous:
                shared = next(p for p in pairs if service in p.get("candidates", ()))
                excluded.append({"service": service, "why": f"the callers cannot be told apart: what {shared['caller']} "
                                                            f"sends to {shared['target'] or 'no target'} goes to more than "
                                                            "one service"})
                continue
            if not callers:
                what = _with_caller(called, orphans) if orphans != Counter() else f"{called} requests have a caller"
                excluded.append({"service": service, "why": f"{what}, but no client span that sends them could be "
                                                            f"attributed to it: nothing checks the count{lost}"})
                continue
            if _differs(with_parent, seen, tolerance):
                what = _with_caller(called, orphans, "requests ")
                excluded.append({"service": service, "why": f"{what}, but its callers "
                                                            f"({', '.join(callers)}) sent {seen}{lost}"})
                continue
            row["check"] = f"{_with_caller(called, orphans)}, {seen} sent by {', '.join(callers)}"
            if with_parent != seen:          # inside the tolerance, and said: a difference is a named line, never silent
                n = abs(with_parent - seen)
                row["difference"] = {("calls_without_server_span" if seen > with_parent else "server_spans_without_call"): n}
                row["check"] += (f"; {n} {'call' if n == 1 else 'calls'} without a server span" if seen > with_parent else
                                 f"; {n} server {'span' if n == 1 else 'spans'} with a parent but no call counted")
                row["check"] += f" (allowed: within the tolerance or {TOLERANCE_FLOOR} requests)"
        if by_caller:
            row["callers"] = dict(sorted(by_caller.items()))
        rows.append(row)
    rows.sort(key=lambda r: (-r["count"], r["service"]))
    unresolved = [{k: p[k] for k in ("caller", "library", "target", "count", "why")} for p in pairs
                  if p["role"] == "unresolved"]
    counts = Counter(p["role"] for p in pairs)
    return {"query": "; ".join([_query("{kind=server}", SERVICE_BY), _query("{kind=client}", CALL_BY),
                                _query("{kind=client}", DB_CALL_BY), _query("{kind=client}", CALLER_BY)]),
            "counting_rule": SERVICE_RULE, "no_caller_rule": NO_CALLER_RULE, "check": SERVICE_CHECK,
            "pairs_rule": PAIRS_RULE,
            "pairs_check": {"rule": PAIRS_CHECK, "client_spans": sum((totals or Counter()).values()),
                            "pairs": dict(sorted(counts.items())),
                            "unresolved_calls": sum(u["count"] for u in unresolved)},
            "pairs": pairs, "unresolved": unresolved,
            "entry": {"services": sorted(entries), "rule": ENTRY_RULE}, "rows": rows, "excluded": excluded}


# ---------------------------------------------------------------- databases

def _db_rows(backend, pieces: list, selector: str) -> Counter:
    """{(service, system, address as the footprint writes it): spans} of the client spans with a db system."""
    new = grouped(backend, selector, DB_BY, pieces)
    out: Counter = Counter()
    addressless: set = set()
    addressed: set = set()
    for (service, old_system, system, host, port), n in new.items():
        name = system or old_system
        if not name:
            continue
        address = otel._clean_address(host, port)
        (addressed if address else addressless).add((service, name))
        out[(service, name, address)] += n
    fallback = addressless - addressed
    if fallback:
        old: Counter = Counter()
        for (service, old_system, system, host, port), n in grouped(backend, selector, DB_OLD_BY, pieces).items():
            if (service, system or old_system) in fallback:
                old[(service, system or old_system, otel._clean_address(host, port))] += n
        for pair in fallback:
            want = out.pop((*pair, ""), 0)
            found = {k: n for k, n in old.items() if k[:2] == pair}
            if sum(found.values()) != want:
                raise TrafficError(f"the two groupings of the {pair[1]} spans of {pair[0]} disagree "
                                   f"({want} and {sum(found.values())})")
            out.update(found)
    return out


def databases_section(backend, pieces: list, sample: Sample) -> dict:
    rows = _db_rows(backend, pieces, "{kind=client}")
    excluded, skipped = [], {}
    for service in sorted({k[0] for k in rows}):
        counted = sum(n for k, n in rows.items() if k[0] == service)
        skip, why = _nesting(sample.db.get(service, {}), sample.db_traces.get(service, 0), counted, "database spans")
        if why:
            excluded.append({"service": service, "why": why})
        elif skip:
            skipped[service] = skip
    for service, libraries in skipped.items():
        without = " && ".join(["kind=client", "resource.service.name=" + _quoted(service),
                               *[f"instrumentation:name != {_quoted(n)}" for n in libraries]])
        for key in [k for k in rows if k[0] == service]:
            del rows[key]
        rows.update(_db_rows(backend, pieces, "{" + without + "}"))

    spans = [{"service": s, "db_system": system, "db_address": address, "messaging_system": "",
              "messaging_destination": "", "client": False, "error": False} for s, system, address in rows]
    instances = otel.reduce_footprint(spans)["db_instances"]
    units: dict = {}
    for span, n in zip(spans, rows.values()):
        units.setdefault(otel._span_unit(span, instances), Counter())[span["service"]] += n
    bad = {e["service"] for e in excluded}
    out = []
    for unit, callers in units.items():
        if bad & set(callers):
            excluded.append({"unit": unit, "why": "the calls of " + ", ".join(sorted(bad & set(callers)))
                                                  + " cannot be counted, so its total would be short"})
            continue
        out.append({"unit": unit, "count": sum(callers.values()), "callers": dict(sorted(callers.items()))})
    out.sort(key=lambda r: (-r["count"], r["unit"]))
    return {"query": _query("{kind=client}", DB_BY), "counting_rule": DATABASE_RULE, "check": DATABASE_CHECK,
            "libraries_left_out": {s: skipped[s] for s in sorted(skipped)}, "rows": out, "excluded": excluded}


# ---------------------------------------------------------------- queues

def _messages(backend, pieces: list) -> Counter:
    """{(service, "producer" | "process" | "receive", system, destination): spans}."""
    new = grouped(backend, "{}", MESSAGE_BY, pieces)
    rows: Counter = Counter()
    unnamed: set = set()
    for (service, kind, system, destination, operation), n in new.items():
        if not system:
            continue
        if not destination or (kind != "producer" and not operation):
            unnamed.add((service, kind, system))
            continue
        rows[(service, kind, system, destination, operation)] += n
    if unnamed:
        for (service, kind, system, destination, operation), n in grouped(backend, "{}", MESSAGE_OLD_BY, pieces).items():
            if (service, kind, system) in unnamed:
                rows[(service, kind, system, destination, operation)] += n
    out: Counter = Counter()
    for (service, kind, system, destination, operation), n in rows.items():
        role = "producer" if kind == "producer" else operation if operation in ("process", "receive") else ""
        if role:
            out[(service, role, system, otel.normalize_destination(destination) or "?")] += n
    return out


def queues_section(backend, pieces: list, sample: Sample, tolerance: float) -> dict:
    messages = _messages(backend, pieces)
    excluded = []
    batches: set = set()
    if any(role != "producer" for _, role, _, _ in messages):
        for (service, system, destination, size), n in grouped(backend, "{}", BATCH_BY, pieces).items():
            if system and size.isdigit() and int(size) > 1 and n:
                batches.add((service, system, otel.normalize_destination(destination) or "?"))

    bad_producers: dict = {}
    for service in sorted({s for s, role, _, _ in messages if role == "producer"}):
        counted = sum(n for (s, role, _, _), n in messages.items() if s == service and role == "producer")
        skip, why = _nesting(sample.producers.get(service, {}), sample.producer_traces.get(service, 0), counted,
                             "producer spans")
        if why or skip:
            bad_producers[service] = why or f"the library {skip[0]!r} only makes nested producer spans: not supported"

    units: dict = {}
    for (service, role, system, destination), n in sorted(messages.items()):
        unit = units.setdefault((system, destination), {"published": {}, "consumed": {}})
        if role == "producer":
            unit["published"][service] = n
        elif role == "process" or (service, "process", system, destination) not in messages:
            unit["consumed"][service] = n
    out = []
    for (system, destination), unit in sorted(units.items()):
        name = f"queue:{system}:{destination}"
        bad = sorted(set(unit["published"]) & set(bad_producers))
        if bad:
            excluded.append({"unit": name, "why": f"{bad[0]}: {bad_producers[bad[0]]}"})
            continue
        published = sum(unit["published"].values())
        consumed = {}
        for service, n in unit["consumed"].items():
            if (service, system, destination) in batches:
                excluded.append({"unit": name, "service": service,
                                 "why": "a batch of more than one message: its spans are not messages"})
            elif _differs(n, published, tolerance):
                excluded.append({"unit": name, "service": service,
                                 "why": f"it received {n}, {published} were published"})
            else:
                consumed[service] = n
        out.append({"unit": name, "published": unit["published"], "consumed": consumed, "count": published})
    out.sort(key=lambda r: (-r["count"], r["unit"]))
    return {"query": "; ".join([_query("{}", MESSAGE_BY), _query("{}", BATCH_BY)]), "counting_rule": QUEUE_RULE,
            "check": QUEUE_CHECK, "rows": out, "excluded": excluded}


# ---------------------------------------------------------------- the three together

def read_components(backend, pieces: list, kinds: tuple, entry: set, tolerance: float) -> tuple[dict, dict]:
    """({kind: section}, {kind: why it is missing}). A copy of a span raises: it spoils the whole period."""
    present = grouped(backend, "{}", PRESENT_BY, pieces)
    browsers = {s for s, _, language in present if language.strip().lower() in otel.CLIENT_SDK_LANGUAGES}
    handles = {s for (s, kind, _), n in present.items() if kind == "server" and n and s not in browsers}
    per_name = grouped(backend, "{kind=server}", SERVICE_BY, pieces)
    database = {s for (s, _, _) in _db_rows(backend, pieces, "{kind=client}")}
    producing = {s for (s, kind, _), n in present.items() if kind == "producer" and n}
    wanted = ([(s, "kind=server") for s in sorted(handles)] + [(s, "kind=client") for s in sorted(database)]
              + [(s, "kind=producer") for s in sorted(producing)])
    sample = take_sample(backend, pieces, wanted)

    def services() -> dict:
        calls = call_groups(backend, pieces)
        client, targetless, databases = attribute_targets(backend, pieces, calls)
        section = services_section(sample, per_name, client, handles, entry, tolerance,
                                   parentless(backend, pieces, per_name), databases, calls.totals, calls.capped)
        section["query"] += "; " + _query("{kind=client && resource.service.name=CALLER && instrumentation:name=LIBRARY}",
                                          HOST_BY)
        section["query"] += "; " + "; ".join(_query(f"{{kind=server && nestedSetParent{c}}}", SERVICE_BY)
                                             for c in ("<0", ">=0"))
        section["no_target"] = targetless
        return section

    builders = {
        "services": services,
        "databases": lambda: databases_section(backend, pieces, sample),
        "queues": lambda: queues_section(backend, pieces, sample, tolerance),
    }
    sections, missing = {}, {}
    for kind in kinds:
        try:
            sections[kind] = builders[kind]()
        except TrafficError as exc:
            missing[kind] = str(exc)
    return sections, missing
