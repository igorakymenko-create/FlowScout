"""The pure part of Stage 3: parsing real Jaeger/Tempo answers and reducing
them to a footprint. Fixtures are real responses (whitelist-sanitized), see
tests/fixtures/otel/make_fixtures.py."""
import json
from pathlib import Path

import pytest

from flowscout.otel import (
    ATTRIBUTE_ALIASES, RECOGNISED_ATTRIBUTES, normalize_destination, normalize_id, parse_spans, reduce_footprint,
)

FIX = Path(__file__).parent / "fixtures" / "otel"
BACKENDS = ["jaeger_v3", "tempo_v1", "tempo_v2"]


def _trace(name):
    return (FIX / f"{name}_trace.json").read_text(encoding="utf-8")


def _missing(name):
    return json.loads((FIX / f"{name}_missing.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("backend", BACKENDS)
def test_each_real_answer_yields_the_order_footprint(backend):
    fp = reduce_footprint(parse_spans(_trace(backend)))
    assert fp["span_count"] == 62 and fp["error_spans"] == 0
    assert {"checkout", "frontend", "payment", "shipping", "email", "cart"} <= set(fp["services"])
    assert fp["db_systems"] == ["postgresql", "redis"]            # db.system.name AND the older db.system
    assert fp["messaging"] == [{"system": "kafka", "destination": "orders"}]


def test_all_three_backends_agree_exactly_on_the_same_trace():
    prints = [reduce_footprint(parse_spans(_trace(b))) for b in BACKENDS]
    assert prints[0] == prints[1] == prints[2]


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_missing_trace_is_none_not_an_empty_footprint(backend):
    answer = _missing(backend)
    # Jaeger's 404 body is a JSON error, Tempo v1's is empty (both are for the
    # client to turn into "not found" by status); Tempo v2 answers 200 with an empty trace.
    if answer["status"] == 200:
        assert parse_spans(answer["body"]) is None
    else:
        assert answer["status"] == 404


def test_ids_are_normalized_across_hex_and_base64():
    jaeger = parse_spans(_trace("jaeger_v3"))
    tempo = parse_spans(_trace("tempo_v1"))
    assert {s["span_id"] for s in jaeger} == {s["span_id"] for s in tempo}
    assert {s["trace_id"] for s in jaeger} == {s["trace_id"] for s in tempo}
    assert normalize_id("FZseKVhtwXMViTqW8bSlbQ==") == "159b1e29586dc17315893a96f1b4a56d"
    assert normalize_id("AABB" * 4 + "CCDD" * 4) == ("aabb" * 4 + "ccdd" * 4)
    assert normalize_id(None) == "" and normalize_id("not an id!") == "not an id!"


def test_a_streamed_answer_in_several_lines_is_read_whole_and_deduplicated():
    one = json.loads(_trace("jaeger_v3").splitlines()[0])
    spans = one["result"]["resourceSpans"]
    half = len(spans) // 2
    chunks = [{"result": {"resourceSpans": spans[:half]}}, {"result": {"resourceSpans": spans[half:]}},
              {"result": {"resourceSpans": spans[:1]}}]            # the first chunk repeated
    body = "\n".join(json.dumps(c) for c in chunks)
    assert reduce_footprint(parse_spans(body)) == reduce_footprint(parse_spans(_trace("jaeger_v3")))


def test_not_json_is_an_error_not_a_missing_trace():
    with pytest.raises(ValueError):
        parse_spans("<html>502 Bad Gateway</html>")
    assert parse_spans("") is None


def _doc(spans, service="svc"):
    return json.dumps({"result": {"resourceSpans": [
        {"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]},
         "scopeSpans": [{"spans": spans}]}]}})


def test_error_spans_are_counted_and_no_message_or_exception_text_is_kept():
    secret = "card 4111-1111-1111-1111 declined for jane@example.com"
    body = _doc([
        {"traceId": "a" * 32, "spanId": "1" * 16, "name": "ok", "status": {}},
        {"traceId": "a" * 32, "spanId": "2" * 16, "name": "pay", "status": {"code": "STATUS_CODE_ERROR", "message": secret},
         "events": [{"name": "exception", "attributes": [{"key": "exception.message", "value": {"stringValue": secret}}]}],
         "attributes": [{"key": "http.url", "value": {"stringValue": "https://x/?token=" + secret}}]},
        {"traceId": "a" * 32, "spanId": "3" * 16, "name": "num", "status": {"code": 2}},
        {"traceId": "a" * 32, "spanId": "4" * 16, "name": "fine", "status": {"code": "STATUS_CODE_OK", "message": "all good"}},
    ])
    fp = reduce_footprint(parse_spans(body))
    assert fp["error_spans"] == 2 and fp["span_count"] == 4       # a message alone is not an error
    assert secret not in json.dumps(fp) and "4111" not in json.dumps(fp) and "token" not in json.dumps(fp)


def test_the_rename_table_is_the_only_place_that_knows_the_names():
    assert ATTRIBUTE_ALIASES["db_system"][0] == "db.system.name"       # newest first
    body = _doc([{"traceId": "a" * 32, "spanId": "1" * 16, "name": "q",
                  "attributes": [{"key": "db.system", "value": {"stringValue": "mysql"}}]}])
    assert parse_spans(body)[0]["db_system"] == "mysql"
    both = _doc([{"traceId": "a" * 32, "spanId": "1" * 16, "name": "q", "attributes": [
        {"key": "db.system", "value": {"stringValue": "old"}}, {"key": "db.system.name", "value": {"stringValue": "new"}}]}])
    assert parse_spans(both)[0]["db_system"] == "new"                  # the newest name wins when both exist


def test_messaging_destinations_lose_per_instance_parts():
    assert normalize_destination("orders") == "orders"
    assert normalize_destination("reply-3f2a9c1e-7b4d-4e6a-8c2f-1a2b3c4d5e6f") == "reply-{id}"
    assert normalize_destination("user.1234567.events") == "user.{id}.events"
    assert normalize_destination("tenant/acme/jobs") == "tenant/acme/jobs"
    body = _doc([{"traceId": "a" * 32, "spanId": "1" * 16, "name": "send", "attributes": [
        {"key": "messaging.system", "value": {"stringValue": "rabbitmq"}},
        {"key": "messaging.destination", "value": {"stringValue": "reply-3f2a9c1e-7b4d-4e6a-8c2f-1a2b3c4d5e6f"}}]}])
    assert reduce_footprint(parse_spans(body))["messaging"] == [{"system": "rabbitmq", "destination": "reply-{id}"}]


def test_fixtures_contain_only_whitelisted_data():
    """A blacklist always misses something and the repository is public:
    fixtures may hold structure plus the attributes the reader uses, and
    nothing else a real response carries."""
    allowed_span_fields = {"traceId", "spanId", "parentSpanId", "name", "kind", "status", "attributes"}

    def walk(doc):
        stack = [doc]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                if "spanId" in node:
                    assert set(node) <= allowed_span_fields, set(node) - allowed_span_fields
                    assert set(node["status"]) <= {"code"}
                    assert {a["key"] for a in node["attributes"]} <= RECOGNISED_ATTRIBUTES
                if "resource" in node:
                    assert {a["key"] for a in node["resource"]["attributes"]} <= RECOGNISED_ATTRIBUTES
                if "scope" in node:
                    assert node["scope"] == {}
                stack.extend(node.values())
            elif isinstance(node, list):
                stack.extend(node)

    for backend in BACKENDS:
        for line in _trace(backend).splitlines():
            walk(json.loads(line))
    text = "".join(_trace(b) for b in BACKENDS).lower()
    for needle in ("host.name", "cpu", "container", "command_line", "user_agent", "http.url", "url.full", "exception", "ryzen"):
        assert needle not in text


def test_a_pretty_printed_answer_is_read_like_a_one_line_one():
    body = _trace("jaeger_v3")
    pretty = json.dumps(json.loads(body.splitlines()[0]), indent=2)       # what a re-indenting proxy sends
    assert "\n" in pretty and pretty.splitlines()[0] == "{"
    assert reduce_footprint(parse_spans(pretty)) == reduce_footprint(parse_spans(body))


def test_a_body_that_is_neither_one_document_nor_json_lines_still_raises():
    with pytest.raises(ValueError):
        parse_spans('{"result": {}}\nnot json')
