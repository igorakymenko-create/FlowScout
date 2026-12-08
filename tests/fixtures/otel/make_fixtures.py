"""How the fixtures in this directory were made (run by hand, against a
running OpenTelemetry demo with Jaeger v2 on :16686 and Tempo on :3200;
NOT run by the tests).

The responses come from a real backend, but only a WHITELIST survives:
trace/span ids, parent, span name, kind, status code, and the few
attributes the footprint reader uses. Everything else a real response
carries (host names, CPU models, container ids, command lines, URLs with
query strings, SQL text, exception messages) is dropped, not scrubbed:
a blacklist always misses something and this repository is public.
test_fixtures_contain_only_whitelisted_data in tests/test_otel.py enforces it.

    python make_fixtures.py <trace-id>
"""
import json
import sys
import urllib.error
import urllib.request

KEEP_SPAN_ATTRS = {"db.system", "db.system.name", "messaging.system", "messaging.destination.name",
                   "messaging.destination", "server.address", "server.port", "net.peer.name", "net.peer.port"}
KEEP_RESOURCE_ATTRS = {"service.name"}
KEEP_SPAN_FIELDS = ("traceId", "spanId", "parentSpanId", "name", "kind")


def _attrs(items, keep):
    return [a for a in items or [] if a.get("key") in keep]


def _span(s):
    out = {k: s[k] for k in KEEP_SPAN_FIELDS if k in s}
    status = s.get("status") or {}
    out["status"] = {"code": status["code"]} if "code" in status else {}
    out["attributes"] = _attrs(s.get("attributes"), KEEP_SPAN_ATTRS)
    return out


def _resource_spans(items):
    return [{"resource": {"attributes": _attrs(rs.get("resource", {}).get("attributes"), KEEP_RESOURCE_ATTRS)},
             "scopeSpans": [{"scope": {}, "spans": [_span(s) for s in ss.get("spans", [])]}
                            for ss in rs.get("scopeSpans", [])]} for rs in items]


def sanitize(doc):
    if "result" in doc:                                    # Jaeger v3
        return {"result": {"resourceSpans": _resource_spans(doc["result"]["resourceSpans"])}}
    if "batches" in doc:                                   # Tempo v1
        return {"batches": _resource_spans(doc["batches"])}
    if "trace" in doc:                                     # Tempo v2
        t = doc["trace"]
        return {"trace": {"resourceSpans": _resource_spans(t["resourceSpans"])} if t else {}}
    raise ValueError("unknown response shape")


def _get(url):
    try:
        resp = urllib.request.urlopen(urllib.request.Request(url, headers={"Accept": "application/json"}), timeout=15)
        return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")


def main(trace_id):
    missing = "0" * 31 + "1"
    targets = {
        "jaeger_v3": "http://127.0.0.1:16686/jaeger/ui/api/v3/traces/%s",
        "tempo_v1": "http://127.0.0.1:3200/api/traces/%s",
        "tempo_v2": "http://127.0.0.1:3200/api/v2/traces/%s",
    }
    for name, url in targets.items():
        status, body = _get(url % trace_id)
        assert status == 200, (name, status)
        lines = [json.dumps(sanitize(json.loads(l))) for l in body.splitlines() if l.strip()]
        open(f"{name}_trace.json", "w", encoding="utf-8").write("\n".join(lines) + "\n")
        status, body = _get(url % missing)
        open(f"{name}_missing.json", "w", encoding="utf-8").write(json.dumps({"status": status, "body": body}) + "\n")


if __name__ == "__main__":
    main(sys.argv[1])
