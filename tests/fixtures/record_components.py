"""Re-records `traffic_tempo_components.json.gz`: the answers of a real Tempo to everything `flowscout traffic` asks for
one window of the OpenTelemetry demo, reduced to the fields the reader uses, plus the sections it must write.

    python tests/fixtures/record_components.py --url http://127.0.0.1:3200 --from 2026-12-11T14:04:00Z --to 2026-12-11T14:06:00Z

Needs the demo's Tempo with its stored data (the window is from 2026-12-11) and no one else writing to it. Reduced:
a span keeps only its kind, name (no query string), ids, start and the attributes the reader looks at (service,
sdk language, rpc.service, upstream_cluster, server.address, db.system, db.system.name, and the HOST of a URL: no path, no
query, no credentials); a series keeps its labels, with a URL label cut to its host. The recorded answers are replayed
once and must give the sections that the live backend gave, or nothing is written."""
from __future__ import annotations

import argparse
import gzip
import json
import re
import sys
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from flowscout import traffic  # noqa: E402
from flowscout import traffic_components as tc  # noqa: E402
from flowscout.otel import backend_from_config  # noqa: E402

TARGET = ROOT / "tests" / "fixtures" / "traffic_tempo_components.json.gz"
KEEP = {"rpc.service", "upstream_cluster", "server.address", "db.system", "db.system.name", "url.full", "http.url"}
URLS = {"url.full", "http.url", "span.url.full", "span.http.url"}


def _host_only(text: str) -> str:
    m = re.match(r"(https?://)([\w.-]+)", text or "")
    return f"{m.group(1)}{m.group(2)}/" if m else ""


def _reduce_trace(doc: dict) -> dict:
    out = []
    for rs in doc.get("batches") or doc.get("resourceSpans") or []:
        keep = [a for a in (rs.get("resource") or {}).get("attributes", [])
                if a.get("key") in ("service.name", "telemetry.sdk.language")]
        scopes = []
        for sc in rs.get("scopeSpans") or []:
            spans = []
            for s in sc.get("spans") or []:
                attrs = []
                for a in s.get("attributes") or []:
                    if a.get("key") in KEEP:
                        value = a["value"].get("stringValue", "")
                        attrs.append({"key": a["key"], "value": {"stringValue": _host_only(value)
                                                                 if a["key"] in URLS else value}})
                span = {"attributes": attrs, "kind": s.get("kind"), "name": (s.get("name") or "").split("?", 1)[0],
                        "spanId": s.get("spanId"), "startTimeUnixNano": s.get("startTimeUnixNano")}
                if s.get("parentSpanId"):
                    span["parentSpanId"] = s["parentSpanId"]
                spans.append(span)
            scopes.append({"scope": {"name": (sc.get("scope") or {}).get("name", "")}, "spans": spans})
        out.append({"resource": {"attributes": keep}, "scopeSpans": scopes})
    return {"batches": out}


def _reduce_series(doc: dict) -> dict:
    series = []
    for s in doc.get("series") or []:
        labels = []
        for label in s.get("labels") or []:
            value = label.get("value") or {}
            if label.get("key") in URLS and value.get("stringValue", "nil") != "nil":
                value = {"stringValue": _host_only(value["stringValue"])}
            labels.append({"key": label["key"], "value": value})
        series.append({**s, "labels": labels})
    return {**{k: v for k, v in doc.items() if k != "series"}, "series": series}


def _reduce(path: str, doc: dict) -> dict:
    if path.startswith("/api/traces/"):
        return _reduce_trace(doc)
    if path.startswith("/api/metrics/"):
        return _reduce_series(doc)
    return doc


def _key(path: str, params: dict) -> str:
    return path + "?" + urllib.parse.urlencode(sorted(params.items()))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--from", dest="start", required=True)
    ap.add_argument("--to", dest="end", required=True)
    ap.add_argument("--out", default=str(TARGET))
    args = ap.parse_args()
    cfg = backend_from_config({"kind": "tempo", "url": args.url})
    live = traffic.Tempo(cfg)
    recorded: dict = {}

    def recording(path, params):
        raw = live._http(path, params)
        recorded[_key(path, params)] = _reduce(path, raw)
        return raw

    opts = dict(service="frontend", start=traffic.epoch(args.start), end=traffic.epoch(args.end),
                traffic="demo load generator", kinds=tc.KINDS)
    doc, _ = traffic.read(traffic.Tempo(cfg, recording), traffic.Options(**opts))
    sections = {k: doc[k] for k in ("routes", *tc.KINDS)}
    replay, _ = traffic.read(traffic.Tempo(cfg, lambda path, params: recorded[_key(path, params)]),
                             traffic.Options(**opts))
    if {k: replay[k] for k in sections} != sections:
        raise SystemExit("the reduced answers do not give what the live backend gave: nothing written")
    Path(args.out).write_bytes(gzip.compress(json.dumps(
        {"from": args.start, "to": args.end, "expected": sections, "responses": recorded},
        sort_keys=True).encode(), mtime=0))
    print(f"recorded {len(recorded)} answers; services: {len(sections['services']['rows'])} counted, "
          f"{len(sections['services']['excluded'])} left out")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
