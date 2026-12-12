"""The load of components on the map (plan item 16): said in words, a neutral bar, what was not counted said too."""
import json
import re

import pytest

from flowscout import flow_map, heat, map_load
from tests.test_flow_map import build as build_plain, fixture_run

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
    assert got["service:frontend"] == ["5,210 requests in 20 min", "1st of 3 services"]       # the excluded window is not time
    assert got["service:cart"] == ["40 requests in 20 min", "2nd of 3 services"]               # equal counts share a rank
    assert got["db:redis@v:6379"] == ["1,000 calls in 20 min", "1st of 2 databases", "from cart: 990",
                                      "from accounting: 10"]
    assert got["queue:kafka:orders"] == ["12 messages in 20 min", "to accounting: 12"]


def test_what_was_not_counted_is_said_never_left_blank(tmp_path):
    data = build(tmp_path)
    assert lines(data)["service:flagd"] == ["load not counted"]
    assert data["panel"]["service:flagd"]["load"] == ["load not counted: the callers cannot be told apart"]
    assert lines(data)["service:checkout"] == ["none in the traffic file"]
    assert "consumer fraud-detection not counted: it received 3" in data["panel"]["queue:kafka:orders"]["load"]
    part = build(tmp_path, sections={"services": LOAD["services"]}, kinds_missing={"databases": "spans were lost"})
    assert part["panel"]["db:redis@v:6379"]["load"] == ["load not counted: spans were lost"]
    assert lines(part)["queue:kafka:orders"] == ["load not counted"]
    assert "spans were lost" in flow_map.render(part)


def test_traffic_on_no_crawled_route_has_its_own_block(tmp_path):
    data = build(tmp_path)
    assert data["load"]["outside"] == [{"id": "service:accounting", "text":
                                        "40 requests in 20 min; 10 calls to redis@v:6379; 12 messages from kafka:orders"}]
    html = flow_map.render(data)
    assert "Seen in production traffic, not on any crawled route" in html and "10 calls to redis@v:6379" in html
    assert 'data-comp="service:accounting"' not in html


def test_key_findings_name_the_busiest_after_the_entry_services_and_the_busiest_database(tmp_path):
    found = " ".join(build(tmp_path)["findings"])
    assert "Busiest service after the entry services (frontend: the rule): cart, accounting, 40 requests" in found
    assert "Not counted, so it may be busier: flagd." in found
    assert "Busiest database: redis@v:6379, 1,000 calls in 20 min, from cart 990, accounting 10." in found
    assert "1 service with production traffic on no crawled route: accounting." in found


def test_lines_to_databases_and_queues_have_three_widths_with_their_numbers_in_the_legend(tmp_path):
    html = flow_map.render(build(tmp_path))
    widths = dict(re.findall(r'class="edge pair (w\d)" data-a="(service:[^"]+)"', html))
    assert 'class="edge pair w3" data-a="service:cart" data-b="db:redis@v:6379"' in html
    assert 'class="edge pair w1" data-a="service:product-catalog"' in html
    assert 'class="edge pair w1" data-a="service:checkout"' in html and widths
    assert "thin under 99, medium up to 495, thick above 495 calls or messages in 20 min" in html
    assert ": 990 in 20 min</title>" in html
    assert [map_load.edge_step(n, 1000) for n in (99, 100, 500, 501)] == [1, 2, 2, 3]


def test_the_bar_is_relative_and_never_invisible(tmp_path):
    html = flow_map.render(build(tmp_path))
    bar = lambda comp: int(re.search(rf'data-comp="{comp}">.*?class="loadbar"[^>]*width="(\d+)"', html).group(1))  # noqa: E731
    assert bar("db:redis@v:6379") == flow_map.STORE_W - 16
    assert bar("db:postgresql@pg:5432") == round(0.05 * (flow_map.STORE_W - 16))
    tiny = json.loads(json.dumps(LOAD))
    tiny["databases"]["rows"][1]["count"] = 1
    html = flow_map.render(build(tmp_path, sections=tiny))
    assert bar("db:postgresql@pg:5432") == flow_map.BAR_MIN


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
