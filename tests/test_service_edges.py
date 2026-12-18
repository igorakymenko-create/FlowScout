"""Service -> service calls on the map (plan item 14): which pairs become edges, that every drawn edge is the file's own
count, the words on the boxes, what a selection says, and what a file without `pairs` shows."""
import json
import re

import pytest

from flowscout import flow_map, heat, map_load
from tests.test_flow_map import fixture_run, page, split_run  # noqa: F401
from tests.test_map_load import GATEWAY, heat_file, split


def pair(caller, callee, count, role="counted", library="grpc"):
    return {"caller": caller, "library": library, "target": "t", "count": count, "callee": callee, "role": role}


PAIRS = [
    pair("frontend-proxy", "frontend", 70),
    pair("frontend", "product-catalog", 30),
    pair("frontend", "product-catalog", 4, library="http"),             # the same two services by another library: one edge, summed
    pair("frontend", "cart", 20),
    pair("checkout", "cart", 5),                                         # checkout is no service row: it publishes to a queue
    pair("recommendation", "cart", 12),                                  # a database caller with no row of its own: still a service
    pair("cart", "flagd", 7),                                            # flagd is in `excluded`: still a service
    pair("load-generator", "frontend-proxy", 50),                        # not a service of the file: outside the application
    pair("frontend-web", "frontend-proxy", 40, library="@opentelemetry/browser"),
    pair("cart", "redis", 10, role="database"),
    pair("frontend", "product-catalog", 9, role="nested library"),
    pair("cart", "", 3, role="unresolved"),
    pair("product-catalog", "ghost", 3),                                 # the callee is no service of the file
    pair("cart", "cart", 2),                                             # a service calling itself
]

DBS = {**GATEWAY["databases"], "rows": GATEWAY["databases"]["rows"] + [{"unit": "db:redis@v:6379", "count": 5, "callers": {"recommendation": 5}}]}
WITH_PAIRS = {**GATEWAY, "databases": DBS, "services": {**GATEWAY["services"], "pairs": PAIRS,
                                      "rows": GATEWAY["services"]["rows"] + [{"service": "product-catalog", "count": 60, "check": "checked"},
                                                                             {"service": "frontend-proxy", "count": 160, "check": "checked"}]}}


def rows(sections=WITH_PAIRS):
    return sections["services"], sections["databases"], sections["queues"]


def drawn(html):
    """(caller, callee) -> count of every service-call edge of the page, read from its tooltip."""
    out = {}
    for a, b, text in re.findall(r'<path class="edge calls w\d" data-a="service:([^"]+)" data-b="service:([^"]+)"[^>]*><title>([^<]*)</title>', html):
        out[(a, b)] = int(re.search(r": ([\d,]+) ", text).group(1).replace(",", ""))
    return out


def test_only_counted_pairs_of_two_services_become_edges_and_the_counts_are_the_files():
    calls = map_load.service_calls(*rows())
    assert calls["edges"] == {("service:frontend-proxy", "service:frontend"): 70, ("service:frontend", "service:product-catalog"): 34,
                              ("service:frontend", "service:cart"): 20, ("service:checkout", "service:cart"): 5,
                              ("service:cart", "service:flagd"): 7, ("service:recommendation", "service:cart"): 12}
    assert {(d["caller"], d["callee"]) for d in calls["not_drawn"]} == {("product-catalog", "ghost"), ("cart", "cart")}


def test_a_caller_outside_the_application_is_words_on_the_callee_and_a_browser_says_so():
    calls = map_load.service_calls(*rows())
    assert calls["external"] == {"service:frontend-proxy": [("load-generator", 50), ("browser (frontend-web)", 40)]}
    assert not any("load-generator" in a or "frontend-web" in a for a, _ in calls["edges"])


def test_a_file_without_pairs_has_no_service_calls():
    assert map_load.service_calls({"rows": [], "excluded": []}) is None


def test_every_drawn_edge_is_the_files_own_count_and_nothing_else_is_drawn(tmp_path):
    html = flow_map.render(split(tmp_path, sections=WITH_PAIRS))
    want = {}
    for p in PAIRS:
        if p["role"] == "counted" and p["callee"] and p["caller"] != p["callee"] and p["callee"] != "ghost" and p["caller"] not in ("load-generator", "frontend-web"):
            want[(p["caller"], p["callee"])] = want.get((p["caller"], p["callee"]), 0) + p["count"]
    assert drawn(html) == want and len(want) == 6
    assert html.count('class="edge calls') == 6


def test_the_boxes_and_panels_say_who_calls_whom_with_counts(tmp_path):
    data = split(tmp_path, sections=WITH_PAIRS)
    comp = {c["id"]: c["load"] for c in data["components"]}
    assert comp["service:frontend"]["lines"][-1] == "calls 2 services, called by 1 service" and comp["service:frontend"]["call_at"] == [3, 1]
    assert comp["service:product-catalog"]["lines"][-1] == "called by 1 service"
    assert comp["service:frontend-proxy"]["lines"][-3:] == ["calls 1 service", "from outside: load-generator 50,", "browser (frontend-web) 40"]
    assert "calls: product-catalog 34, cart 20" in comp["service:frontend"]["detail"]
    assert "called by: frontend-proxy 70" in comp["service:frontend"]["detail"]
    assert "from outside the application: load-generator 50, browser (frontend-web) 40" in comp["service:frontend-proxy"]["detail"]
    assert any(line.startswith("from outside:") for line in comp["service:frontend-proxy"]["lines"])


def test_the_legend_has_its_own_scale_and_the_old_sentence_is_replaced(tmp_path):
    html = flow_map.render(split(tmp_path, sections=WITH_PAIRS))
    assert "line with an arrow from a service to the service it calls" in html and 'id="calllinks"' in html
    assert "Service-to-service calls are not drawn" not in html
    assert "could not be drawn" in html                                  # the two pairs that are no edge are said, not dropped


def test_a_file_without_pairs_says_so_and_draws_no_edge(tmp_path):
    data = split(tmp_path, sections=GATEWAY)
    html = flow_map.render(data)
    assert data["load"]["calls"] is None
    assert map_load.NO_PAIRS in html and 'class="edge calls' not in html and 'id="calllinks"' not in html
    assert "have no caller pairs" in html or "has no caller pairs" in html
    assert not any("calls " in line and "service" in line for c in data["components"] for line in c["load"]["lines"])


def test_no_traffic_file_says_so_in_the_layer_note():
    html = flow_map.render(flow_map.build([("r", split_run(), "d")]))
    assert "no traffic file was given" in html and 'class="edge calls' not in html


def test_the_service_called_by_most_services_is_a_finding_with_can(tmp_path):
    findings = split(tmp_path, sections=WITH_PAIRS)["load"]["findings"]
    assert any(f.startswith("Widest dependency: cart is called by 3 services (checkout, frontend, recommendation)") and " can " in f for f in findings), findings


def test_one_caller_is_no_widest_dependency():
    calls = {"edges": {("service:a", "service:b"): 3, ("service:b", "service:c"): 1}}
    assert map_load._widest(calls) == ""


def test_the_loader_refuses_malformed_pairs(tmp_path):
    bad = {**GATEWAY, "services": {**GATEWAY["services"], "pairs": [{"caller": "a", "callee": "b", "count": "7", "role": "counted"}]}}
    with pytest.raises(heat.HeatFileError, match="services.pairs"):
        heat.load_heat_file(heat_file(tmp_path, sections=bad))


def test_relations_say_it_from_the_view_of_the_selected_service():
    rel = map_load.relations({("service:checkout", "service:cart"): 6, ("service:frontend", "service:checkout"): 20,
                              ("service:cart", "service:checkout"): 2})
    assert rel["service:checkout"]["service:cart"] == ["← called by checkout · 6", "calls checkout · 2 →"]
    assert rel["service:checkout"]["service:frontend"] == ["calls checkout · 20 →"]
    assert rel["service:cart"]["service:checkout"] == ["← called by cart · 2", "calls cart · 6 →"]


def test_a_zero_count_is_not_said_and_no_bare_unknown_is_shown():
    assert flow_map._blast_words("run", {"touched": 3, "untouched": 0, "unknown": 0}) == "run: touched by 3 flow(s)"
    assert flow_map._blast_words("run", {"touched": 0, "untouched": 4, "unknown": 0}) == "run: touched by no flow, not touched by 4 flow(s)"
    said = flow_map._blast_words("run", {"touched": 1, "untouched": 2, "unknown": 5})
    assert "5 could not be judged (a step of them was not read completely)" in said and "unknown" not in said


def texts(pg):
    return pg.eval_on_selector_all("text[data-sum]", "els => els.map(e => e.textContent)")


def test_in_the_browser_a_selection_rewrites_the_related_boxes_and_a_deselect_restores_them(page, tmp_path):
    out = tmp_path / "m.html"
    flow_map.write(out, [("r", split_run(), "d")], heat_file=heat_file(tmp_path, sections=WITH_PAIRS))
    pg = page[0].context.browser.new_page()
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.goto(out.as_uri())
    before = texts(pg)
    assert any(t.startswith("calls ") for t in before)
    title = lambda cid: pg.eval_on_selector(f'.cbox[data-box="{cid}"], .comp[data-comp="{cid}"]', "e => e.querySelector('title').textContent")  # noqa: E731
    default = title("service:product-catalog")
    pg.click('[data-comp="service:frontend"]')
    during = texts(pg)
    assert during != before
    assert sorted(during) == sorted(["calls 2 services, called by 1 service",          # the selected one keeps its summary
                                     "calls frontend · 70 →", "← called by frontend · 34"])     # the others say how they relate to it
    assert title("service:product-catalog").split("\n")[0] == "← called by frontend · 34"
    assert title("service:product-catalog").split("\n")[1:] == default.split("\n")
    dim = lambda sel: "dim" in pg.get_attribute(sel, "class")  # noqa: E731
    assert not dim('.outbox[data-out="service:cart"]') and not dim('.cbox[data-box="service:frontend-proxy"]')
    assert dim('.outbox[data-out="service:checkout"]')                                  # it has no call with the selected one
    edge = lambda a, b: pg.get_attribute(f'.edge.calls[data-a="service:{a}"][data-b="service:{b}"]', "class").split()  # noqa: E731
    assert "sel" in edge("frontend", "cart") and "sel" in edge("frontend-proxy", "frontend")
    assert "dim" in edge("checkout", "cart") and "dim" in edge("cart", "flagd") and "sel" not in edge("cart", "flagd")
    pg.click('[data-comp="service:frontend"]')
    assert texts(pg) == before and title("service:product-catalog") == default
    assert pg.query_selector_all("[data-was]") == []
    assert not errors
    pg.close()


def test_in_the_browser_the_databases_column_stands_at_the_right_edge_of_the_map_block_at_any_width(page, tmp_path):
    out = tmp_path / "m.html"
    flow_map.write(out, [("r", split_run(), "d")], heat_file=heat_file(tmp_path, sections=WITH_PAIRS))
    pg = page[0].context.browser.new_page(viewport={"width": 1560, "height": 900})
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.goto(out.as_uri())
    probe = """() => { const box = document.querySelector('.mapbox').getBoundingClientRect(), svg = document.getElementById('map'),
        db = document.querySelector('.comp[data-comp^="db:"]').getBoundingClientRect(),
        frame = document.querySelector('#unreached rect.frame').getBoundingClientRect(),
        outs = Array.from(document.querySelectorAll('.outbox[data-out^="db:"], .outbox[data-out^="queue:"]')).map(e => frame.right - e.getBoundingClientRect().right),
        moved = Array.from(document.querySelectorAll('.comp[data-comp^="db:"], .outbox[data-out^="db:"]')).map(e => e.getAttribute('transform')),
        dx = +svg.getAttribute('width') - 1140,
        num = (e, i) => +e.getAttribute('d').match(/-?[\\d.]+/g)[i],
        ends = Array.from(document.querySelectorAll('.edge[data-ends$=",store"]')).map(e => num(e, 6)),
        starts = Array.from(document.querySelectorAll('.edge[data-ends^="store"]')).map(e => num(e, 0)),
        svcends = Array.from(document.querySelectorAll('.edge[data-ends$=",svc"]')).map(e => num(e, 6)),
        svcstarts = Array.from(document.querySelectorAll('.edge[data-ends^="svc"]')).map(e => num(e, 0)),
        crit = document.querySelector('#critical > rect').getBoundingClientRect(), mapbox = document.querySelector('.mapbox').getBoundingClientRect(),
        left = q => { const e = document.querySelector(q); return e ? e.getBoundingClientRect().left : null },
        cols = {crit: crit.left, comp: left('.comp[data-comp^="service:"]'), out: left('.outbox[data-out^="service:"] rect'), frame: left('#unreached rect.frame'),
                title: left('#unreached text.out-t'), head: Array.from(document.querySelectorAll('text.col')).find(e => e.textContent === 'Services').getBoundingClientRect().left},
        sx = Math.round(crit.left - mapbox.left - 1 - 580),
        arcs = Array.from(document.querySelectorAll('.edge.calls')).map(e => e.getAttribute('transform'));
        return {cols, outs, moved, sx, svcends, svcstarts, arcs, mid: (crit.left + crit.right) / 2 - (mapbox.left + mapbox.right) / 2, gap: box.right - db.right, frame: box.right - frame.right, dx, ends, starts} }"""
    for width in (1560, 2200, 1700, 1900):                                   # wider, and narrower again, on the same page
        pg.set_viewport_size({"width": width, "height": 900})
        pg.wait_for_function("() => +document.getElementById('map').getAttribute('width') === Math.max(1140, document.querySelector('.mapbox').clientWidth)")
        got = pg.evaluate(probe)
        assert 0 <= got["gap"] <= 16 and 0 <= got["frame"] <= 16, (width, got)
        assert got["outs"] and all(0 <= x <= 12 for x in got["outs"]), (width, got)             # the boxes of the dashed group too
        assert got["dx"] > 0 and got["ends"] and got["starts"] and all(x == 900 + got["dx"] for x in got["ends"] + got["starts"]), (width, got)
    pg.set_viewport_size({"width": 2200, "height": 900})
    pg.wait_for_function("() => +document.getElementById('map').getAttribute('width') === Math.max(1140, document.querySelector('.mapbox').clientWidth) && document.querySelector('.mapbox').clientWidth > 1700")
    got = pg.evaluate(probe)
    assert abs(got["mid"] - 0) <= 3, got                                   # the services column is in the middle of the map block
    assert got["sx"] > 0 and got["svcends"] and got["svcstarts"]
    assert all(x - got["sx"] in (580, 584, 790) for x in got["svcends"]), got           # the lines from the steps end at the moved column
    assert all(x - got["sx"] in (786, 790) for x in got["svcstarts"]), got         # the lines to the databases start at its right side
    cols = got["cols"]
    assert abs(cols["out"] - cols["crit"]) <= 1.5 and abs(cols["frame"] - (cols["out"] - 10)) <= 1.5 and abs(cols["title"] - cols["out"]) <= 3, cols
    assert abs(cols["head"] - cols["crit"]) <= 3, cols                                                  # and the column's heading
    assert got["arcs"] and all(a == f"translate({got['sx']},0)" for a in got["arcs"]), got
    pg.set_viewport_size({"width": 1000, "height": 900})               # narrower than the map: it scrolls, nothing moves
    pg.wait_for_function("() => +document.getElementById('map').getAttribute('width') === 1140")
    got = pg.evaluate(probe)
    assert got["dx"] == 0 and all(x == 900 for x in got["ends"] + got["starts"]) and got["moved"] == [None] * len(got["moved"]), got
    assert not errors
    pg.close()


def test_in_the_browser_a_service_box_of_the_column_moves_with_it(page, tmp_path):
    out = tmp_path / "m.html"
    flow_map.write(out, [("r", fixture_run(), "d")], heat_file=heat_file(tmp_path, sections=WITH_PAIRS))
    pg = page[0].context.browser.new_page(viewport={"width": 1560, "height": 900})
    pg.goto(out.as_uri())
    left = """() => { const b = e => e.getBoundingClientRect().left, boxes = Array.from(document.querySelectorAll('.comp[data-comp^="service:"] rect:not(.loadbar)')).map(b);
        return {boxes, width: +document.getElementById('map').getAttribute('width'), box: b(document.querySelector('.mapbox'))} }"""
    narrow = pg.evaluate(left)
    assert narrow["boxes"] and len({round(x) for x in narrow["boxes"]}) == 1
    pg.set_viewport_size({"width": 2200, "height": 900})
    pg.wait_for_function("() => +document.getElementById('map').getAttribute('width') > 1700")
    wide = pg.evaluate(left)
    assert round(wide["boxes"][0] - wide["box"] - 1 + 105) == round(wide["width"] / 2) and len({round(x) for x in wide["boxes"]}) == 1, (narrow, wide)
    pg.close()
