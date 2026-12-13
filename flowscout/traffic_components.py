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
- a copy of a span in any sampled trace refuses the whole file (checked for every service, not one kind).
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
SERVICE_CHECK = (f"the requests with a caller against the client spans of the calling services, within the tolerance (or "
                 f"{TOLERANCE_FLOOR} requests)")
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


def attribute_targets(backend, pieces: list, calls: Counter) -> tuple[Counter, dict]:
    """(client spans by (caller, library, target), what happened to those that named no target) from the CALL_BY
    groups. Resolved by host and unresolved add up to all of them, or the second grouping is not trusted."""
    out: Counter = Counter()
    bare: Counter = Counter()
    for (caller, library, rpc, cluster, address), n in calls.items():
        target = rpc or cluster or address
        if target:
            out[(caller, library, target)] += n
        elif n:
            bare[(caller, library)] += n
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
                if seen != total:
                    raise TrafficError(f"{caller} ({library}) has {total} client spans without a target in one grouping "
                                       f"and {seen} in the other: spans were lost or repeated")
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
                 "by_caller": by_caller}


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


def services_section(sample: Sample, per_name: Counter, client: Counter, handles: set, entry: set,
                     tolerance: float, roots: Counter | None = None) -> dict:
    """`per_name`: (service, library, span name) -> server spans; `client`: (caller, library, target) -> client spans;
    `handles`: the services with server spans (the application's request handlers)."""
    learnt: dict = {}                                    # service -> keys; a key two services share tells nothing
    for service, spans in sample.servers.items():
        for library, _, place, caller, key, _ in spans.values():
            if place == "outer" and key:
                learnt.setdefault(service, set()).add(key)
    owners = Counter(key for keys in learnt.values() for key in keys)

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
        keys = learnt.get(service, set())
        callers = sorted({k[0] for k in keys})
        orphans = None
        if roots is not None:           # those of the operations already shown apart are not said twice
            orphans = Counter()
            for (s, lib, name), n in roots.items():
                if s == service and lib not in skip and name not in lonely:
                    orphans[name] += n
        if callers and not any(c in handles for c in callers):
            entries.add(service)
        row = {"service": service, "count": count}
        if no_caller:
            row["no_caller"] = {"count": no_caller, "operations": sorted({_operation_name(n) for n in lonely})}
        called = count - no_caller
        if keys and not any(c in handles for c in callers):
            row["check"] = f"no independent check: called from outside the application only ({', '.join(callers)})"
        elif not called and not keys:
            row["check"] = "nothing called it in the sampled traces"
        else:
            shared = sorted(k for k in keys if owners[k] > 1)
            seen = sum(client[k] for k in keys)
            if not keys:
                what = _with_caller(called, orphans) if orphans != Counter() else f"{called} requests have a caller"
                excluded.append({"service": service, "why": f"{what}, but the sampled traces show "
                                                            "no client span that sends them, so nothing checks the count"})
                continue
            if shared:
                excluded.append({"service": service, "why": f"the callers cannot be told apart: what {shared[0][0]} sends "
                                                            "goes to more than one service"})
                continue
            if _differs(called, seen, tolerance):
                what = _with_caller(called, orphans, "requests ")
                excluded.append({"service": service, "why": f"{what}, but its callers "
                                                            f"({', '.join(callers)}) sent {seen}"})
                continue
            row["check"] = f"{_with_caller(called, orphans)}, {seen} sent by {', '.join(callers)}"
        rows.append(row)
    rows.sort(key=lambda r: (-r["count"], r["service"]))
    return {"query": "; ".join([_query("{kind=server}", SERVICE_BY), _query("{kind=client}", CALL_BY)]),
            "counting_rule": SERVICE_RULE, "no_caller_rule": NO_CALLER_RULE, "check": SERVICE_CHECK,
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
        client, targetless = attribute_targets(backend, pieces, grouped(backend, "{kind=client}", CALL_BY, pieces))
        section = services_section(sample, per_name, client, handles, entry, tolerance,
                                   parentless(backend, pieces, per_name))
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
