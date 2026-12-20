"""The load of components on the map (plan item 16): said in words, a neutral bar, what was not counted said too."""
import json
import re

import pytest

from flowscout import flow_map, heat, map_load
from tests.test_blast import fp, make_run, step
from tests.test_flow_map import build as build_plain, fixture_run, page, split_run, with_pairs  # noqa: F401

LOAD = {
    "services": {
        "rows": [{"service": "frontend", "count": 5210, "check": "checked"},
                 {"service": "cart", "count": 40, "check": "40 with a caller, 40 sent by frontend",
                  "no_caller": {"count": 3, "operations": ["GET /health"]}},
                 {"service": "accounting", "count": 40, "check": "checked"}],
        "excluded": [{"service": "flagd", "why": "the callers cannot be told apart"}],
        "entry": {"services": ["frontend"], "rule": "the rule"}},
    "databases": {
        "rows": [{"unit": "db:redis@v:6379", "count": 1000, "callers": {"cart": 990, "accounting": 10}},
                 {"unit": "db:postgresql@pg:5432", "count": 50, "callers": {"product-catalog": 50}}],
        "excluded": [], "check": "no independent check"},
    "queues": {
        "rows": [{"unit": "queue:kafka:orders", "count": 12, "published": {"checkout": 12},
                  "consumed": {"accounting": 12}}],
        "excluded": [{"unit": "queue:kafka:orders", "service": "fraud-detection", "why": "it received 3"}]},
}


def heat_file(tmp_path, sections=LOAD, **extra):
    path = tmp_path / "heat.json"
    path.write_text(json.dumps({
        "format": heat.FORMAT, "source": "t", "query": "q", "traffic": "load", "count_unit": "requests",
        "period": {"from": "2026-01-01T00:00:00Z", "to": "2026-01-01T00:30:00Z"},
        "excluded_windows": [{"from": "2026-01-01T00:00:00Z", "to": "2026-01-01T00:10:00Z", "reason": "run"}],
        "routes": [{"method": "GET", "route": "/api/cart", "count": 7}], **sections, **extra}))
    return path


def build(tmp_path, **kw):
    return flow_map.build([("autonomous crawl", fixture_run(), "dirA")], heat_file=heat_file(tmp_path, **kw))


def lines(data):
    return {c["id"]: c["load"]["lines"] for c in data["components"]}


def test_every_component_says_its_load_and_rank_in_words(tmp_path):
    got = lines(build(tmp_path))
    assert got["service:frontend"] == ["5,210 requests in 20 min", "entry", map_load.NO_CALLS]  # the excluded window is not time
    assert got["service:cart"] == ["40 requests in 20 min", "1st of 2 services"]               # the entry service is not ranked
    assert got["db:redis@v:6379"] == ["1,000 calls in 20 min", "1st of 2 databases", "calls by: cart 990, accounting 10"]
    assert got["queue:kafka:orders"] == ["12 messages in 20 min", "to accounting: 12"]


def test_what_was_not_counted_is_said_never_left_blank(tmp_path):
    data = build(tmp_path)
    assert lines(data)["service:flagd"] == ["load not counted", map_load.NO_CALLS]
    assert data["panel"]["service:flagd"]["load"] == ["load not counted: the callers cannot be told apart", map_load.NO_CALLS]
    assert lines(data)["service:checkout"] == ["none in the traffic file"]             # it publishes: nothing more to say
    assert "consumer fraud-detection not counted: it received 3" in data["panel"]["queue:kafka:orders"]["load"]
    part = build(tmp_path, sections={"services": LOAD["services"]}, kinds_missing={"databases": "spans were lost"})
    assert part["panel"]["db:redis@v:6379"]["load"] == ["load not counted: spans were lost"]
    assert lines(part)["queue:kafka:orders"] == ["load not counted"]
    assert "spans were lost" in flow_map.render(part)


def test_key_findings_name_the_busiest_after_the_entry_services_and_the_busiest_database(tmp_path):
    found = " ".join(build(tmp_path)["findings"])
    assert "Busiest after entry services (frontend): cart, accounting, 40 requests in 20 min." in found
    assert "Not counted, so it may be busier: flagd." in found
    assert "Busiest database: redis@v:6379, 1,000 calls in 20 min, from cart 990, accounting 10." in found
    assert "1 service with production traffic that no crawled step reaches: accounting." in found


def test_a_file_without_the_sections_draws_the_map_as_before(tmp_path):
    data = build(tmp_path, sections={})
    html = flow_map.render(data)
    assert data["load"] is None
    assert not re.search(r'<text class="load"|<rect class="loadbar"|id="outside"|class="legend-load"|class="edge pair w', html)
    assert build_plain()["load"] is None


@pytest.mark.parametrize("bad", [{"services": []}, {"databases": {"rows": [{"unit": "db:x"}]}},
                                 {"queues": {"rows": [{"count": 1}]}}])
def test_a_malformed_section_is_refused(tmp_path, bad):
    with pytest.raises(heat.HeatFileError, match="must be an object"):
        heat.load_heat_file(heat_file(tmp_path, sections=bad))


GATEWAY = {**LOAD, "services": {**LOAD["services"],
                                "entry": {"services": ["frontend", "frontend-proxy"], "gateway": "frontend-proxy",
                                          "rule": "the rule"}}}


def split(tmp_path, sections=GATEWAY, **kw):
    return flow_map.build([("r", split_run(), "d")], heat_file=heat_file(tmp_path, sections=sections, **kw))


def svg(data):
    return flow_map.render(data).split("<svg")[1].split("</svg>")[0]


def test_selecting_a_database_keeps_the_caller_no_step_reaches_and_names_it(tmp_path):
    data = build(tmp_path)
    assert "service:accounting" in data["lit"]["db:redis@v:6379"]["comps"]
    assert data["panel"]["db:redis@v:6379"]["used_by"] == ["service:accounting", "service:cart"]
    assert "used by service(s): accounting, cart" in flow_map.render(data)


def test_a_database_box_lists_every_caller_with_its_count(tmp_path):
    many = json.loads(json.dumps(LOAD))
    many["databases"]["rows"][0]["callers"] = {"cart": 2644, "accounting": 13, "product-catalog": 7, "recommendation": 1}
    said = lines(build(tmp_path, sections=many))["db:redis@v:6379"][2:]
    assert " ".join(said) == "calls by: cart 2,644, accounting 13, product-catalog 7, recommendation 1"
    assert len(said) > 1 and all(len(x) <= map_load.STORE_CHARS for x in said)
    drawn = svg(build(tmp_path, sections=many))
    assert all(f">{x}</text>" in drawn for x in said)


def test_the_busiest_service_is_the_first_finding_and_names_the_gateway_first(tmp_path):
    found = split(tmp_path)["findings"]
    assert found[0].startswith("Busiest after entry services (frontend-proxy, frontend): cart, accounting, 40 requests in 20 min.")
    assert "the rule" not in found[0] and found[1].startswith("Busiest database:")
    assert any(f.startswith("Most frequent action") or "production number" in f for f in found[3:])


def test_the_gateway_says_all_browser_traffic_and_why_it_has_no_line(tmp_path):
    data = split(tmp_path)
    marks = {c["id"]: c["entry"] for c in data["components"]}
    assert marks["service:frontend-proxy"] == ["entry — all browser traffic", "passes through it"]
    assert marks["service:frontend"] == [] and marks["service:search"] == []
    assert data["panel"]["service:frontend"]["entry"] == "entry service"
    panel = data["panel"]["service:frontend-proxy"]
    assert panel["why"][0].startswith("It is the gateway: the requests of every step pass through it")
    assert panel["why"][1].startswith("No call from it to a database or queue was seen")
    assert panel["entry_rule"] == "the rule" and data["panel"]["service:frontend"]["why"] == []
    drawn = svg(data)
    assert ">entry — all browser traffic</text>" in drawn


def test_a_gateway_that_not_every_request_passes_is_not_said_to_carry_all_traffic(tmp_path):
    other = {**LOAD, "services": {**LOAD["services"], "entry": {"services": ["gateway"], "gateway": "gateway", "rule": "r"}}}
    data = split(tmp_path, sections=other)
    assert data["shares"]["service:gateway"][:2] == [12, 18]
    assert data["panel"]["service:gateway"]["entry"] == "entry — the gateway"
    assert "all browser traffic" not in flow_map.render(data).split("<svg")[1].split("</svg>")[0]


def test_what_was_not_counted_is_not_said_to_be_absent_from_the_gateway(tmp_path):
    data = split(tmp_path, sections={"services": GATEWAY["services"]}, kinds_missing={"databases": "lost", "queues": "lost"})
    assert [w.split(":")[0] for w in data["panel"]["service:frontend-proxy"]["why"]] == ["It is the gateway"]
    called = json.loads(json.dumps(GATEWAY))
    called["databases"]["rows"][0]["callers"]["frontend-proxy"] = 1
    assert len(split(tmp_path, sections=called)["panel"]["service:frontend-proxy"]["why"]) == 1


QUEUES = {"rows": [{"unit": "queue:kafka:orders", "count": 12, "published": {"checkout": 10, "emitter": 2},
                    "consumed": {"accounting": 12, "cart": 7}},
                   {"unit": "queue:kafka:audit", "count": 3, "published": {"accounting": 3}, "consumed": {}}],
          "excluded": []}


def queue_edges(html):
    return {(a, b) for a, b in re.findall(r'class="edge pair[^"]*" data-a="([^"]+)" data-b="([^"]+)"', html)
            if "queue:" in a + b}


def test_selecting_a_queue_or_its_reader_lights_the_other(tmp_path):
    data = build(tmp_path, sections={**LOAD, "queues": QUEUES})
    assert {"service:accounting", "service:cart", "service:checkout", "service:emitter"} <= set(data["lit"]["queue:kafka:orders"]["comps"])
    assert "queue:kafka:orders" in data["lit"]["service:cart"]["comps"]
    assert "used by service(s): accounting, cart, checkout, emitter" in flow_map.render(data)


def build_plain_small():
    return flow_map.build([("r", make_run([step("Open cart", with_pairs(fp(["cart"], instances=[]), []), [])]), "d")])


def quiet(data):
    return {c["id"].split(":", 1)[1] for c in data["components"] if map_load.NO_CALLS in c["load"]["lines"]}


def test_no_calls_is_said_of_a_service_with_none_and_only_when_that_is_known(tmp_path):
    data = build(tmp_path)
    assert {"frontend", "ad", "flagd", "payment"} <= quiet(data) and not quiet(data) & {"cart", "checkout", "product-catalog"}
    assert not quiet(build(tmp_path, sections={"services": LOAD["services"]}))
    whole = json.loads(json.dumps(LOAD))
    whole["databases"]["excluded"] = [{"unit": "db:x", "why": "lost"}]
    assert not quiet(build(tmp_path, sections=whole))
    one = json.loads(json.dumps(LOAD))
    one["queues"]["excluded"] = [{"unit": "queue:kafka:orders", "service": "ad", "why": "it received 3"}]
    assert "ad" not in quiet(build(tmp_path, sections=one)) and "payment" in quiet(build(tmp_path, sections=one))
    empty = {**LOAD, "databases": {"rows": [], "excluded": []}, "queues": {"rows": [], "excluded": []}}
    kept = quiet(build(tmp_path, sections=empty))
    assert not kept & {"cart", "product-catalog", "checkout"} and "ad" in kept      # the footprints show those three calling


def test_entry_services_are_not_ranked_and_the_gateway_has_its_mark_instead(tmp_path):
    sections = json.loads(json.dumps(GATEWAY))
    sections["services"]["rows"].append({"service": "frontend-proxy", "count": 9000, "check": "c"})
    got = lines(split(tmp_path, sections=sections))
    assert got["service:frontend-proxy"] == ["9,000 requests in 20 min", map_load.NO_CALLS]
    assert got["service:frontend"][1] == "entry"
    ranked = build(tmp_path, sections=sections)["load"]["components"]
    assert ranked["service:cart"]["lines"][1] == "1st of 2 services"


def test_a_service_that_only_reads_a_queue_is_not_said_to_make_no_call(tmp_path):
    queues = json.loads(json.dumps(LOAD["queues"]))
    queues["rows"][0]["consumed"] = {"ad": 12}
    queues["excluded"] = []
    data = build(tmp_path, sections={**LOAD, "queues": queues})
    assert "ad" not in quiet(data) and "payment" in quiet(data)


def test_what_the_file_could_not_count_is_said_under_the_map(tmp_path):
    html = flow_map.render(build(tmp_path, sections={"services": LOAD["services"]}, kinds_missing={"databases": "spans were lost"}))
    assert '<p class="hint">The load of databases is not in the traffic file: spans were lost</p>' in html
