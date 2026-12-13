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


def test_traffic_on_no_crawled_route_is_on_the_map_only(tmp_path):
    data = build(tmp_path)
    (found,) = data["load"]["outside"]
    assert (found["id"], found["text"]) == (
        "service:accounting", "40 requests in 20 min; 10 calls to redis@v:6379; 12 messages from kafka:orders")
    html = flow_map.render(data)
    assert "<th>component</th><th>kind</th><th>load</th>" not in html and "nothing here says unused" in html
    assert 'data-comp="service:accounting"' not in html


def test_key_findings_name_the_busiest_after_the_entry_services_and_the_busiest_database(tmp_path):
    found = " ".join(build(tmp_path)["findings"])
    assert "Busiest after entry services (frontend): cart, accounting, 40 requests in 20 min." in found
    assert "Not counted, so it may be busier: flagd." in found
    assert "Busiest database: redis@v:6379, 1,000 calls in 20 min, from cart 990, accounting 10." in found
    assert "1 service with production traffic that no crawled step reaches: accounting." in found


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


GATEWAY = {**LOAD, "services": {**LOAD["services"],
                                "entry": {"services": ["frontend", "frontend-proxy"], "gateway": "frontend-proxy",
                                          "rule": "the rule"}}}


def split(tmp_path, sections=GATEWAY, **kw):
    return flow_map.build([("r", split_run(), "d")], heat_file=heat_file(tmp_path, sections=sections, **kw))


def svg(data):
    return flow_map.render(data).split("<svg")[1].split("</svg>")[0]


def test_services_no_step_reaches_are_drawn_on_the_map_with_their_lines(tmp_path):
    data = build(tmp_path)
    drawn = svg(data)
    group = drawn.split('<g id="unreached">')[1]
    assert flow_map._esc(flow_map.OUT_TITLE) in group and flow_map._esc(flow_map.OUT_NOTE) in group and 'data-out="service:accounting"' in group
    for line in ("40 requests in 20 min", "10 calls to redis@v:6379", "12 messages from"):
        assert f">{line}" in group, line
    assert re.search(r'class="edge pair w1" data-a="service:accounting" data-b="db:redis@v:6379"', drawn)
    assert 'id="unreached"' not in svg(build(tmp_path, sections={"services": {
        **LOAD["services"], "rows": [r for r in LOAD["services"]["rows"] if r["service"] != "accounting"]}}))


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


def test_in_the_browser_the_new_boxes_do_not_overlap_and_follow_a_selection(page, tmp_path):
    out = tmp_path / "m.html"
    flow_map.write(out, [("r", split_run(), "d")], heat_file=heat_file(tmp_path, sections={
        **GATEWAY, "databases": {**LOAD["databases"], "rows": [{"unit": "db:postgresql@pg:5432", "count": 50,
                                                                "callers": {"product-catalog": 40, "accounting": 10}}]}}))
    pg = page[0].context.browser.new_page()
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.goto(out.as_uri())
    box = "els => els.map(e => { const b = e.getBBox(); return [b.x, b.y, b.x + b.width, b.y + b.height] })"
    for selector in (".cbox", ".outbox rect:not(.loadbar)"):
        rects = sorted(pg.eval_on_selector_all(selector, box), key=lambda r: (r[0], r[1]))
        assert rects and all(b[1] >= a[3] for a, b in zip(rects, rects[1:]) if a[0] == b[0]), (selector, rects)
    frame = pg.eval_on_selector_all("#unreached rect.frame", box)[0]
    for inner in pg.eval_on_selector_all("#unreached text, .outbox rect", box):
        assert frame[0] <= inner[0] and inner[2] <= frame[2] and frame[1] <= inner[1] and inner[3] <= frame[3] + 1, inner
    others = pg.eval_on_selector_all(".comp rect:not(.loadbar)", box)
    assert all(r[3] <= frame[1] for r in others)
    words = pg.eval_on_selector_all(".cbox", box), pg.eval_on_selector_all("#critical text.entry-mark, #critical text.load", box)
    assert all(any(c[0] <= t[0] and t[2] <= c[2] and c[1] <= t[1] and t[3] <= c[3] + 1 for c in words[0]) for t in words[1])
    dimmed = lambda q: "dim" in pg.get_attribute(q, "class")                          # noqa: E731
    pg.click('.comp[data-comp="db:postgresql@pg:5432"]')
    assert not dimmed('.outbox[data-out="service:accounting"]') and not dimmed('.cbox[data-box="service:product-catalog"]')
    assert dimmed('.cbox[data-box="service:search"]') and "accounting" in pg.inner_text("#panel")
    assert dimmed('.cwords[data-box="service:search"]') and not dimmed('.cwords[data-box="service:product-catalog"]')
    on_top = """p => { p.scrollIntoView({block: 'center'}); const at = p.getPointAtLength(6), m = p.getScreenCTM();
        return document.elementFromPoint(at.x * m.a + m.e, at.y * m.d + m.f) === p }"""
    assert pg.eval_on_selector('.edge.pair[data-a="service:accounting"]', on_top)          # nothing covers the line
    pg.click('.cbox[data-box="service:frontend-proxy"]', position={"x": 190, "y": 4})
    assert dimmed('.outbox[data-out="service:accounting"]') and "It is the gateway" in pg.inner_text("#panel")
    assert not errors
    pg.close()


QUEUES = {"rows": [{"unit": "queue:kafka:orders", "count": 12, "published": {"checkout": 10, "emitter": 2},
                    "consumed": {"accounting": 12, "cart": 7}},
                   {"unit": "queue:kafka:audit", "count": 3, "published": {"accounting": 3}, "consumed": {}}],
          "excluded": []}


def queue_edges(html):
    return {(a, b) for a, b in re.findall(r'class="edge pair[^"]*" data-a="([^"]+)" data-b="([^"]+)"', html)
            if "queue:" in a + b}


def test_every_queue_named_in_a_box_has_its_line(tmp_path):
    data = build(tmp_path, sections={**LOAD, "queues": QUEUES})
    drawn = svg(data)
    edges = queue_edges(drawn)
    said = set()
    for cid, name, body in re.findall(r'data-(?:comp|out)="((?:service|queue):[^"]+)">(?:<rect[^>]*/>)<text[^>]*>([^<]*)</text>(.*?)<title>', drawn):
        text = " ".join(re.findall(r">([^<]+)</text>", body))           # a box wraps its words over lines
        for way, queue in re.findall(r"messages? (from|to) (kafka:\w+)", text):
            said.add(("queue:" + queue, cid) if way == "from" else (cid, "queue:" + queue))
        if cid.startswith("queue:"):
            said |= {(cid, "service:" + s) for s in re.findall(r"to ([\w-]+): [\d,]+", text)}
    assert said == {("queue:kafka:orders", "service:accounting"), ("queue:kafka:orders", "service:cart"),
                    ("service:emitter", "queue:kafka:orders"), ("service:accounting", "queue:kafka:audit")}
    assert said <= edges and ("service:checkout", "queue:kafka:orders") in edges
    assert 'data-out="service:emitter"' in drawn                        # a producer no step reaches has its box
    assert re.search(r'class="edge pair consume w1" data-a="queue:kafka:orders" data-b="service:accounting"', drawn)
    assert "<title>queue:kafka:orders → service:cart: consumes 7 in 20 min</title>" in drawn
    assert "from a queue to a service that reads it" in flow_map.render(data)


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


def test_an_unreached_service_without_calls_says_so_in_its_box(tmp_path):
    lonely = json.loads(json.dumps(LOAD))
    lonely["services"]["rows"].append({"service": "docs", "count": 9, "check": "c"})
    box = re.search(r'data-out="service:docs">.*?</g>', svg(build(tmp_path, sections=lonely)), re.S).group(0)
    assert f">{map_load.NO_CALLS}</text>" in box and ">9 requests in 20 min</text>" in box


def test_entry_services_are_not_ranked_and_the_gateway_has_its_mark_instead(tmp_path):
    sections = json.loads(json.dumps(GATEWAY))
    sections["services"]["rows"].append({"service": "frontend-proxy", "count": 9000, "check": "c"})
    got = lines(split(tmp_path, sections=sections))
    assert got["service:frontend-proxy"] == ["9,000 requests in 20 min", map_load.NO_CALLS]
    assert got["service:frontend"][1] == "entry"
    ranked = build(tmp_path, sections=sections)["load"]["components"]
    assert ranked["service:cart"]["lines"][1] == "1st of 2 services"


def test_the_panel_of_an_every_page_service_says_what_a_failure_can_reach(tmp_path):
    data = split(tmp_path)
    assert data["panel"]["service:search"]["reach"] == flow_map.REACH
    assert data["panel"]["db:postgresql@pg:5432"]["reach"] == ""
    assert 'id="everylinks"' in flow_map.render(data) and 'id="everylinks"' not in flow_map.render(build_plain_small())


def test_in_the_browser_the_lines_to_every_page_services_are_off_until_asked_for(page, tmp_path):
    out = tmp_path / "m.html"
    data = flow_map.write(out, [("r", split_run(), "d")], heat_file=heat_file(tmp_path, sections=GATEWAY))
    critical = [c["id"] for c in data["components"] if c["critical"] and c["kind"] == "service"]
    expected = sum(1 for s in data["steps"] for c in critical if c in s["components"])
    pg = page[0].context.browser.new_page()
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.goto(out.as_uri())
    shown = lambda: pg.eval_on_selector_all(".edge.every", "els => els.filter(e => getComputedStyle(e).display !== 'none').length")   # noqa: E731
    assert expected and pg.locator(".edge.every").count() == expected and shown() == 0
    pg.click("#everylinks")
    assert shown() == expected and pg.inner_text("#everylinks").startswith("hide")
    pg.click('.cbox[data-box="service:search"]', position={"x": 190, "y": 4})
    assert 0 < shown() < expected and "can affect every step" in pg.inner_text("#panel")
    pg.click('.cbox[data-box="service:search"]', position={"x": 190, "y": 4})
    pg.click("#sortheat")
    moved = pg.eval_on_selector_all(".edge.every", """els => els.every(e => { const id = e.getAttribute('data-a'),
        s = document.querySelector('.step[data-step="' + id + '"] rect.box'), dy = new DOMMatrix(getComputedStyle(s.parentNode).transform).m42;
        return Math.abs(e.getPointAtLength(0).y - (+s.getAttribute('y') + dy + +s.getAttribute('height') / 2)) < 3 })""")
    assert moved, "the hidden lines follow the steps when they are sorted"
    pg.click("#everylinks")
    assert shown() == 0 and pg.inner_text("#everylinks").startswith("show")
    assert not errors
    pg.close()


def test_a_service_that_only_reads_a_queue_is_not_said_to_make_no_call(tmp_path):
    queues = json.loads(json.dumps(LOAD["queues"]))
    queues["rows"][0]["consumed"] = {"ad": 12}
    queues["excluded"] = []
    data = build(tmp_path, sections={**LOAD, "queues": queues})
    assert "ad" not in quiet(data) and "payment" in quiet(data)


def test_what_the_file_could_not_count_is_said_under_the_map(tmp_path):
    html = flow_map.render(build(tmp_path, sections={"services": LOAD["services"]}, kinds_missing={"databases": "spans were lost"}))
    assert '<p class="hint">The load of databases is not in the traffic file: spans were lost</p>' in html
