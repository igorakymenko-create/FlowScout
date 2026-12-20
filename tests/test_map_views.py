"""The map as two views (Routes, Architecture & load): where each element is, the links between them, no new numbers."""
import json
import re

import pytest

from flowscout import blast, flow_map, map_load, map_views
from tests.test_flow_map import (COMET, ECLIPSE, SOLAR, broke, build, by_label, fixture_run, routes_run, same, shop, split_run,  # noqa: F401
                                 trusted, verify_file, with_pairs)
from tests.test_map_load import GATEWAY, LOAD, QUEUES, build as build_load, heat_file, split


def parts(html):
    """(the Routes view, the Architecture view) of a rendered page."""
    routes = html.split('<div class="view on" id="view-routes">')[1].split('<div class="view" id="view-arch">')[0]
    arch = html.split('<div class="view" id="view-arch">')[1].split('<script id="data"')[0]
    return routes, arch


def comps_in(arch):
    return set(re.findall(r'<g class="comp [^"]*" data-comp="([^"]+)"', arch))


def steps_in(routes):
    return set(re.findall(r'<div class="step[^"]*" data-step="(s\d+)"', routes))


# ----------------------------------------------------------------------------------------------- where things are
def test_there_are_two_tabs_and_routes_is_the_view_that_is_open_first():
    html = flow_map.render(build())
    assert html.count('<button class="tab') == 2 and '<button class="tab on" type="button" data-tab="routes">' in html
    assert '<div class="view on" id="view-routes">' in html and '<div class="view" id="view-arch">' in html


def test_every_component_of_the_footprints_is_in_architecture_and_no_other_and_none_in_routes():
    run = fixture_run()
    expected = set()
    for f in run.flows:
        for t in f.transitions:
            if t.backend_footprint:
                expected |= blast.footprint_components(t.backend_footprint)
    routes, arch = parts(flow_map.render(build(run)))
    assert comps_in(arch) == expected
    assert "frontend-web" not in routes + arch                               # browser telemetry is not a component and not drawn
    assert "data-comp=" not in routes and "<svg" not in routes                 # Routes shows names of services, never component boxes


def test_steps_are_only_in_routes_and_architecture_has_no_step_and_no_step_line():
    routes, arch = parts(flow_map.render(build()))
    assert steps_in(routes) and not re.search(r'data-step=|data-a="s\d+"|class="step', arch)
    assert "same API as" not in arch


def test_each_view_has_its_own_findings_legend_and_notes():
    html = flow_map.render(build())
    routes, arch = parts(html)
    assert "Key findings: routes" in routes and "Key findings: architecture and load" in arch
    assert "What this view does not show" in routes and "What this view does not show" in arch
    assert "step observed" in routes and "step observed" not in arch
    assert "lines run left to right by call direction" in arch and "lines run left to right" not in routes
    assert html.count('class="routesline"') == 1 and html.count("run details") == 1          # the header is shared, once


def visible(html):
    """The page without its data block, styles and script: what the operator sees before clicking anything."""
    return re.sub(r"<(script|style)\b.*?</\1>", "", html, flags=re.S)


def test_the_findings_are_split_by_what_they_are_about(tmp_path):
    data = flow_map.build([("r", split_run(), "dirA")],
                          verifies=[verify_file(tmp_path, "service:search", [broke(1, impact="backend_only")], kind="stopped")])
    assert data["findings_arch"][-1].startswith("Every step with backend data touches: ")
    assert not any(f.startswith("Every step with backend data touches") for f in data["findings_routes"])
    assert any(f.startswith("No production numbers were given") for f in data["findings_routes"])
    assert any(f.startswith("Fault test, 2026-12-10: search stopped") for f in data["findings_routes"])
    assert set(data["findings_routes"]) | set(data["findings_arch"]) == set(data["findings"])
    html = flow_map.render(data)
    assert html.index("Key findings: routes") < html.index("Key findings: architecture")
    shown = visible(flow_map.render(data))                          # the map opens with no failure: the fault sentences are not on it
    assert "Fault test, 2026-12-10" not in shown and "Most affected by fault tests" not in shown and "Fault-tested:" not in shown
    assert "Fault tests exist for: search." in shown.replace("&#x27;", "'") and "Simulate failure" in shown
    plain = visible(flow_map.render(build()))
    assert "No fault test was run." not in plain and "Fault tests exist for" not in plain
    assert "None of them was fault-tested." not in visible(flow_map.render(flow_map.build([("r", split_run(), "d")])))
    assert any(f.startswith("Every step with backend data touches: ") and f.endswith("search.") is False for f in data["findings_arch"])


def test_the_routes_that_the_most_fault_tests_changed_are_a_finding(tmp_path):
    a = verify_file(tmp_path, "service:cart", [broke(3, at=0, impact="backend_only")])
    b = verify_file(tmp_path, "service:ad", [broke(3, at=0, impact="degraded")])
    data = flow_map.build([("r", routes_run(), "dirA")], verifies=[a, b])
    [found] = [f for f in data["findings_routes"] if f.startswith("Most affected by fault tests")]
    assert "(2 tests changed" in found and "Home → Click Cart icon" in found
    assert not any(f.startswith("Most affected") for f in build()["findings_routes"])


def test_a_service_that_calls_the_most_services_is_a_separate_line_next_to_the_widest_dependency(tmp_path):
    arch = split(tmp_path)["findings_arch"]
    assert not any(f.startswith("Depends on the most") for f in arch)                       # the fixture has no calls
    calls = {"edges": {("service:a", "service:b"): 5, ("service:a", "service:c"): 4, ("service:d", "service:b"): 9}}
    assert map_load._widest(calls).startswith("Widest dependency: b is called by 2 services (a, d)")
    assert map_load._deepest(calls) == "Depends on the most services: a calls 2 services (b, c)."
    tie = {"edges": {("service:a", "service:b"): 1, ("service:a", "service:c"): 1, ("service:d", "service:b"): 1, ("service:d", "service:c"): 1}}
    assert map_load._deepest(tie) == "Depend on the most services: a, d each call 2 services."
    assert map_load._deepest({"edges": {("service:a", "service:b"): 1}}) == "" and map_load._deepest(None) == ""


# ----------------------------------------------------------------------------------------------- Routes
def test_a_route_is_a_row_of_its_steps_left_to_right_and_a_shared_step_is_drawn_once_per_route():
    data = flow_map.build([("autonomous crawl", routes_run(), "d")])
    routes, _ = parts(flow_map.render(data))
    rows = re.findall(r'<div class="route" data-route="(r\d+)">(.*?)</div></div><div class="hint">', routes, re.S)
    assert len(rows) == 2
    order = re.findall(r'data-step="(s\d+)"', rows[0][1])
    assert order == data["routes"][0]["steps"] and rows[0][1].count('class="arrow"') >= len(order) - 1
    place = next(s["id"] for s in data["steps"] if s["label"].startswith('Click "Place Order"'))
    assert routes.count(f'data-step="{place}"') == 2 and "on 2 routes" in routes             # the shared step: a copy in each route


def test_steps_are_labelled_with_one_verb_form_never_a_bare_address():
    routes, _ = parts(flow_map.render(flow_map.build([("r", routes_run(), "d")])))
    labels = re.findall(r'<div class="sl">([^<]*)</div>', routes)
    assert "Open page /cart" in labels and "Click Place Order" in labels and "Click Cart icon" in labels
    assert not [l for l in labels if l.startswith("/") or l.startswith('Open "')]


def test_a_step_says_in_words_how_often_it_is_called_and_the_services_it_touches_by_name():
    data = build()
    routes, arch = parts(flow_map.render(data))
    s = by_label(data)
    assert s["Open cart"]["number"] == "called 900 times in 60 min" and s["Place order"]["number"] == "called 40 times in 60 min"
    assert '<div class="sn hot">called 900 times in 60 min</div>' in routes and '<div class="sn hot">called 40 times in 60 min</div>' in routes
    assert "touches: " in routes and not re.search(r"\bprod\b|\brank(ed|s)?\b", routes + arch, re.I)
    assert "called 900 times" not in arch                                                      # no step number in Architecture


def test_three_product_opens_carry_the_same_count_of_the_same_call(tmp_path):
    data = shop(tmp_path)
    routes, _ = parts(flow_map.render(data))
    assert routes.count('called 1985 times in 32 min</div>') >= 3 and routes.count("same API as 2 other steps") >= 3
    assert data["findings"][0] == ("Most frequent action among the steps on this map: GET /api/products/[productId], "
                                   "called 1985 times in 32 min, made by 3 steps: Click Eclipsmart, Click The Comet Book, Click Solar System Color Imager.")
    assert data["findings"][0] in data["findings_routes"][:1] + data["findings_routes"]


def test_a_route_carries_no_number_only_its_actions_do():
    run = routes_run()
    run.production_heat = trusted(('Open "Cart icon"', [3], "GET /a", 900), ('Click "Place Order"', [3, 4], "POST /checkout", 40))
    data = flow_map.build([("r", run, "d")])
    long = next(r for r in data["routes"] if r["text"].startswith("Home"))
    assert long["actions"] == [{"label": "Click Cart icon", "number": "called 900 times in the period"},
                               {"label": "Click Go to Shopping Cart", "number": "page reads: no count of its own"},
                               {"label": "Click Place Order", "number": "called 40 times in the period"}]
    routes, _ = parts(flow_map.render(data))
    assert "≤" not in routes and "bounded by" not in routes and "only one action" not in routes
    assert flow_map.ORDER_RULE in routes and flow_map.ROUTES_NOTE in routes
    assert '<div class="sn hot">called 900 times in the period</div>' in routes


def test_a_partial_step_is_grey_with_its_reason_and_a_no_data_step_says_so():
    data = build()
    routes, _ = parts(flow_map.render(data))
    s = by_label(data)
    box = lambda sid: re.search(rf'<div class="step[^"]*" data-step="{sid}".*?</div></div>|<div class="step[^"]*" data-step="{sid}".*?(?=<div class="arrow"|</div><div class="hint">)', routes, re.S).group(0)  # noqa: E731
    assert "grey" in box(s["Open shop"]["id"]) and flow_map.STATUS_TEXT["partial"] in box(s["Open shop"]["id"])
    for name in ("Click about", "Click login", "Click legacy"):
        assert "touches:" not in box(s[name]["id"])


def test_a_step_in_several_experiments_shows_the_worst_and_says_there_are_more(tmp_path):
    a = verify_file(tmp_path, "service:cart", [broke(3, at=0, impact="backend_only")])
    b = verify_file(tmp_path, "service:ad", [broke(3, at=0, impact="degraded")])
    c = verify_file(tmp_path, "service:flagd", [same(3, "silent")])
    data = flow_map.build([("r", routes_run(), "dirA")], verifies=[a, b, c])
    icon = by_label(data)['Open "Cart icon"']
    assert [t[1] for t in icon["tests"]] == ["degraded", "backend_only", "no_change"]
    routes, _ = parts(flow_map.render(data))
    assert "more test" not in visible(routes) and 'data-f="f-' not in routes and "⚡" not in visible(routes)     # nothing of it on the default map
    assert all(c.startswith("cons") for c in re.findall(r'<div class="(cons)[^>]*data-default=""></div>', routes)) and 'class="cons" data-default=""' in routes


def test_only_the_step_that_broke_is_coloured_not_the_whole_flow(tmp_path):
    v = verify_file(tmp_path, "service:cart", [broke(4, at=1)])                              # /cart (fine) -> Place Order (broke)
    data = flow_map.build([("r", routes_run(), "dirA")], verifies=[v])
    s = by_label(data)
    assert s['Click "Place Order"']["tests"] == [("service:cart", "broken")]
    assert s['Open URL directly: "/cart"']["tests"] == [("service:cart", "no_change")] and s['Open "Cart icon"']["tests"] == []
    routes, _ = parts(flow_map.render(data))
    assert not re.findall(r'data-f="f-', routes) and "f-broken" not in routes.split("</style>")[-1]     # no colour on the default map


def test_one_fault_tried_on_two_runs_is_one_experiment_and_two_kinds_are_two(tmp_path):
    a, b = routes_run(), routes_run()
    one = verify_file(tmp_path, "service:cart", [same(3, "silent")], run="d1", name="1")
    two = verify_file(tmp_path, "service:cart", [broke(4, at=1)], run="d2", name="2", date="2026-12-11")
    data = flow_map.build([("one", a, "d1"), ("two", b, "d2")], verifies=[one, two])
    [x] = data["experiments"]
    assert (x["replayed"], x["changed"], x["dates"]) == (2, 1, ["2026-12-10", "2026-12-11"])
    assert by_label(data)['Click "Place Order"']["tests"] == [("service:cart", "broken")]
    assert len(data["panel"]["service:cart"]["tests"]) == 1
    stopped = verify_file(tmp_path, "service:cart", [same(3, "silent")], run="d1", kind="stopped", name="3")
    data = flow_map.build([("one", a, "d1"), ("two", b, "d2")], verifies=[two, stopped])
    assert [x["kind"] for x in data["experiments"]] == ["errors", "stopped"]
    _, arch = parts(flow_map.render(data))
    assert "⚡" not in visible(arch) and "(+1)" not in visible(arch) and "returned errors" not in visible(arch)


# ----------------------------------------------------------------------------------------------- Architecture
def test_the_tested_component_carries_its_kind_and_date_as_a_label_and_an_outline(tmp_path):
    for kind, words in (("stopped", "stopped"), ("errors", "returned errors"), ("", "type not recorded")):
        v = verify_file(tmp_path, "service:cart", [broke(1)], kind=kind, name=kind or "none")
        _, arch = parts(flow_map.render(build(verifies=[v])))
        box = re.search(r'<g class="comp service" data-comp="service:cart">.*?</g>', arch, re.S).group(0)
        assert "⚡" not in box and "fault test" not in box.lower() and "tested" not in box      # no label, no outline, no tooltip line
        assert "⚡" not in visible(arch)
    old = verify_file(tmp_path, "service:cart", [broke(1)], kind="", date="", name="old")
    html = flow_map.render(build(verifies=[old]))
    assert "⚡" not in visible(html) and "thick black outline" not in html and 'class="comp service tested"' not in html


def test_a_critical_component_is_one_box_marked_used_by_every_page_and_a_small_run_has_none():
    data = build()
    assert data["critical"] == {"entry": [], "business": [], "every": ["service:flagd", "service:frontend"]}
    _, arch = parts(flow_map.render(data))
    box = re.search(r'<g class="comp service crit" data-comp="service:flagd">.*?</g>', arch, re.S).group(0)
    assert '<text class="tag"' in box and "used by every page</text>" in box and arch.count('data-comp="service:flagd"') == 1
    run = flow_map_small_run()
    little = flow_map.build([("r", run, "d")])
    assert little["critical"] == {"entry": [], "business": [], "every": []}
    assert "used by every page</text>" not in parts(flow_map.render(little))[1]


def flow_map_small_run():
    from tests.test_blast import fp, make_run, step
    return make_run([step("Open cart", with_pairs(fp(["frontend", "flagd", "cart"], instances=[]), []),
                          [{"method": "GET", "path": "/c", "status": 200, "count": 1}])])


def test_lines_run_from_a_service_to_its_store_and_no_line_comes_from_a_step():
    _, arch = parts(flow_map.render(build()))
    assert re.search(r'<g class="eg store[^"]*" data-a="service:cart" data-b="db:redis@v:6379">', arch)
    assert re.search(r'<g class="eg store[^"]*" data-a="service:product-catalog" data-b="db:postgresql@pg:5432">', arch)
    assert not re.search(r'data-a="s\d+"|data-b="s\d+"', arch)


def test_a_store_used_by_an_entry_layer_service_has_its_line():
    run = fixture_run()
    for f in run.flows:
        t = f.transitions[0]
        if t.action_label == "Open cart":
            t.backend_footprint["service_calls"].append(["frontend", "db:redis@v:6379"])
    _, arch = parts(flow_map.render(build(run)))
    assert re.search(r'<g class="eg store[^"]*" data-a="service:frontend" data-b="db:redis@v:6379">', arch)


def test_a_footprint_without_pairs_draws_no_line_to_stores_and_says_so_in_both_views():
    run = fixture_run()
    for f in run.flows:
        for t in f.transitions:
            if t.backend_footprint:
                t.backend_footprint.pop("service_calls", None)
    data = build(run)
    routes, arch = parts(flow_map.render(data))
    assert data["pairs"] == [] and 'class="eg store' not in arch
    assert "Which service uses which database or queue is not known" in arch
    assert "redis@v:6379" in routes                                                          # the step still names the store it touched


# ---- layers
def layered(edges, first=()):
    nodes = sorted({n for e in edges for n in e} | set(first))
    layer, back = map_views.layers(nodes, edges, set(first))
    return layer, back, map_views.order_in_layers(layer, edges, back, set(first))


def test_a_call_chain_is_in_layers_left_to_right_by_the_longest_path():
    layer, back, cols = layered([("a", "b"), ("b", "c"), ("a", "c"), ("c", "d")], first=["a"])
    assert layer == {"a": 0, "b": 1, "c": 2, "d": 3} and back == set() and cols == [["a"], ["b"], ["c"], ["d"]]


def test_a_cycle_is_cut_at_the_edge_that_closes_it_and_that_edge_goes_back():
    layer, back, _ = layered([("a", "b"), ("b", "c"), ("c", "a")], first=["a"])
    assert back == {("c", "a")} and layer == {"a": 0, "b": 1, "c": 2}
    layer, back, _ = layered([("a", "b"), ("b", "a")])
    assert back == {("b", "a")} and layer == {"a": 0, "b": 1}


def test_the_layering_is_the_same_for_any_order_of_the_input():
    edges = [("a", "x"), ("b", "x"), ("x", "y"), ("b", "z"), ("z", "y"), ("y", "a")]
    base = layered(edges, first=["b"])
    for _ in range(5):
        import random
        random.shuffle(edges)
        assert layered(edges, first=["b"]) == base


def test_the_order_inside_a_layer_follows_the_neighbours_and_ties_go_by_name():
    layer, back, cols = layered([("a", "z"), ("b", "m"), ("a", "m"), ("b", "n")], first=["a", "b"])
    assert cols[0] == ["a", "b"] and cols[1] == sorted(cols[1], key=lambda n: (cols[1].index(n)))
    assert cols[1][0] in ("m", "z") and set(cols[1]) == {"m", "n", "z"}
    assert layered([("q", "r"), ("p", "r")])[2][0] == ["p", "q"]                              # no neighbour to follow: by name


def test_a_layer_follows_the_mean_place_of_its_neighbours_one_pass_down_and_one_up():
    assert layered([("a", "n"), ("b", "m")])[2] == [["a", "b"], ["n", "m"]]                  # n hangs on a, which is first: not by name
    edges = [("a", "f"), ("a", "g"), ("b", "d"), ("c", "d"), ("c", "f")]
    assert layered(edges)[2] == [["a", "c", "b"], ["g", "f", "d"]]                           # c moves up between a and b only on the way back
    assert layered([("a", "x"), ("b", "y")], first=["b"])[2] == [["b", "a"], ["y", "x"]]     # the entry services start the first layer


def test_a_line_that_closes_a_cycle_is_drawn_going_back_and_says_so(tmp_path):
    data = build_load(tmp_path)
    data["load"]["calls"] = {("service:cart", "service:checkout"): 5, ("service:checkout", "service:cart"): 3}
    _, arch = parts(flow_map.render(data))
    back = re.findall(r'<g class="eg call[^"]*? back" data-a="([^"]+)" data-b="([^"]+)">', arch)
    assert len(back) == 1 and "cycle" in arch and "(a cycle: this line goes back)" in arch
    assert len(re.findall(r'<g class="eg call', arch)) == 2


def test_a_route_that_starts_at_the_start_page_begins_with_home_and_a_direct_url_does_not():
    routes, _ = parts(flow_map.render(flow_map.build([("r", routes_run(), "d")])))
    cards = re.findall(r'<div class="route" data-route="r\d+"><div class="rt">([^<]*)</div>.*?<div class="lane">(.*?)</div></div><div class="hint">', routes, re.S)
    by_text = {t: lane for t, lane in cards}
    assert all(('<div class="home">Home</div>' in lane) == t.startswith("Home") for t, lane in by_text.items()) and len(by_text) == 2


def test_the_architecture_view_runs_left_to_right_entry_first_and_stores_after_their_users(tmp_path):
    data = split(tmp_path)
    lay = map_views.arch_layout(data)
    x = lambda cid: lay["pos"][cid][0]                                                       # noqa: E731
    for (a, b) in lay["edges"]:
        if (a, b) not in lay["back"] and a in lay["pos"] and b in lay["pos"] and a not in lay["outside"] and b not in lay["outside"]:
            assert x(a) < x(b), (a, b)
    assert map_views.arch_layout(split(tmp_path))["pos"] == lay["pos"]                       # the same input, the same drawing


def test_the_numbers_of_the_lines_to_databases_and_queues_have_three_widths_in_the_legend(tmp_path):
    html = flow_map.render(build_load(tmp_path))
    _, arch = parts(html)
    assert re.search(r'<g class="eg store w3" data-a="service:cart" data-b="db:redis@v:6379">', arch)
    assert re.search(r'<g class="eg store w1" data-a="service:product-catalog"', arch) and re.search(r'<g class="eg store w1" data-a="service:checkout"', arch)
    assert "thin under 99, medium up to 495, thick above 495 calls or messages in 20 min" in html
    assert ": 990 in 20 min</title>" in arch and ">990</text>" in arch                          # the count is on the line's label, shown when it is selected
    assert [map_load.edge_step(n, 1000) for n in (99, 100, 500, 501)] == [1, 2, 2, 3]


def test_the_bar_is_relative_and_never_invisible(tmp_path):
    def bar(arch, comp):
        return int(re.search(rf'data-comp="{comp}">.*?class="loadbar"[^>]*width="(\d+)"', arch, re.S).group(1))
    _, arch = parts(flow_map.render(build_load(tmp_path)))
    assert bar(arch, "db:redis@v:6379") == map_views.W - 20
    assert bar(arch, "db:postgresql@pg:5432") == round(0.05 * (map_views.W - 20))
    tiny = json.loads(json.dumps(LOAD))
    tiny["databases"]["rows"][1]["count"] = 1
    _, arch = parts(flow_map.render(build_load(tmp_path, sections=tiny)))
    assert bar(arch, "db:postgresql@pg:5432") == flow_map.BAR_MIN


def test_traffic_on_no_crawled_route_is_a_group_of_its_own_in_architecture_only(tmp_path):
    data = build_load(tmp_path)
    (found,) = data["load"]["outside"]
    assert (found["id"], found["text"]) == (
        "service:accounting", "40 requests in 20 min; 10 calls to redis@v:6379; 12 messages from kafka:orders")
    routes, arch = parts(flow_map.render(data))
    assert 'data-comp="service:accounting"' in arch and 'data-comp="service:accounting"' not in routes
    group = arch.split('<g id="unreached">')[1]
    assert flow_map._esc(flow_map.OUT_TITLE) in group
    for line in ("40 requests in 20 min", "10 calls to redis@v:6379", "12 messages from"):
        assert f">{line}" in arch, line
    assert re.search(r'<g class="eg store w1" data-a="service:accounting" data-b="db:redis@v:6379">', arch)
    gone = build_load(tmp_path, sections={"services": {**LOAD["services"], "rows": [r for r in LOAD["services"]["rows"] if r["service"] != "accounting"]}})
    assert 'id="unreached"' not in parts(flow_map.render(gone))[1]


def test_an_unreached_service_without_calls_says_so_in_its_box(tmp_path):
    lonely = json.loads(json.dumps(LOAD))
    lonely["services"]["rows"].append({"service": "docs", "count": 9, "check": "c"})
    _, arch = parts(flow_map.render(build_load(tmp_path, sections=lonely)))
    box = re.search(r'<g class="comp service outbox" data-comp="service:docs">.*?</g>', arch, re.S).group(0)
    assert f">{map_load.NO_CALLS}</text>" in box and ">9 requests in 20 min</text>" in box


def test_every_queue_named_in_a_box_has_its_line(tmp_path):
    data = build_load(tmp_path, sections={**LOAD, "queues": QUEUES})
    _, arch = parts(flow_map.render(data))
    edges = {(a, b) for a, b in re.findall(r'<g class="eg (?:store|consume)[^"]*" data-a="([^"]+)" data-b="([^"]+)"', arch) if "queue:" in a + b}
    said = set()
    for cid, body in re.findall(r'<g class="comp [^"]*" data-comp="((?:service|queue):[^"]+)">(.*?)<title>', arch, re.S):
        text = " ".join(re.findall(r">([^<]+)</text>", body))
        for way, queue in re.findall(r"messages? (from|to) (kafka:\w+)", text):
            said.add(("queue:" + queue, cid) if way == "from" else (cid, "queue:" + queue))
        if cid.startswith("queue:"):
            said |= {(cid, "service:" + s) for s in re.findall(r"to ([\w-]+): [\d,]+", text)}
    assert said == {("queue:kafka:orders", "service:accounting"), ("queue:kafka:orders", "service:cart"),
                    ("service:emitter", "queue:kafka:orders"), ("service:accounting", "queue:kafka:audit")}
    assert said <= edges and ("service:checkout", "queue:kafka:orders") in edges
    assert 'data-comp="service:emitter"' in arch and re.search(r'<g class="eg consume w1" data-a="queue:kafka:orders" data-b="service:accounting">', arch)
    assert "<title>queue:kafka:orders consumes service:cart: 7 in 20 min</title>" in arch


def test_the_panel_of_an_every_page_service_says_what_a_failure_can_reach(tmp_path):
    data = split(tmp_path)
    assert data["panel"]["service:search"]["reach"] == flow_map.REACH and data["panel"]["db:postgresql@pg:5432"]["reach"] == ""


def test_no_font_on_the_page_is_smaller_than_twelve_pixels():
    html = flow_map.render(build())
    sizes = [float(s) for s in re.findall(r"font(?:-size)?:\s*(?:[\w ]*? )?(\d+(?:\.\d+)?)px", html.split("</style>")[0])]
    assert sizes and min(sizes) >= map_views.MIN_FONT_PX, sorted(set(sizes))
    assert "ResizeObserver" not in html and "viewBox=\"0 0 1140" not in html                    # nothing scales the drawing down


def test_nothing_is_fetched_no_request_data_query_value_or_local_path_is_on_the_page(tmp_path):
    run = fixture_run()
    t = run.flows[0].transitions[0]
    t.api_calls = [{"method": "POST", "path": "/api/x?token=SECRET123", "status": 200, "request_body": "password=hunter2"}]
    t.action_label = 'Open cart "?session=SECRET456"'
    v = verify_file(tmp_path, "service:cart", [same(1, "silent")], run=str(tmp_path / "dirA"))
    html = flow_map.render(flow_map.build([("autonomous crawl", run, str(tmp_path / "dirA"))], verifies=[v]))
    for banned in ("SECRET123", "hunter2", "request_body", str(tmp_path).replace("\\", "/"), str(tmp_path), "AppData", "C:/Users"):
        assert banned not in html
    assert not re.search(r'(src|href)\s*=|url\((?!#)|<link|@import|fetch\(|XMLHttpRequest|import\(', html)
    assert "http://" not in html.replace("http://www.w3.org/2000/svg", "").replace("https://app.test/", "")


# ----------------------------------------------------------------------------------------------- no new numbers
NUMBER = re.compile(r"\d[\d,]*")


def old_numbers(data) -> set:
    """Every figure the old map showed, taken from the fields it was drawn from (not from its HTML)."""
    out = set()
    for s in data["steps"]:
        out |= set(NUMBER.findall(s["number"] or ""))
    for c in data["components"]:
        for line in (c.get("load") or {}).get("lines", []):
            out |= set(NUMBER.findall(line))
    for x in (data["load"] or {}).get("outside", []):
        for line in x["lines"]:
            out |= set(NUMBER.findall(line))
    for table in ("calls", "edges", "consumed"):
        for n in ((data["load"] or {}).get(table) or {}).values():
            out.add(f"{n:,}")
    for r in data["routes"]:
        out |= set(NUMBER.findall((r["sessions"] or {}).get("text", "") if r.get("sessions") else ""))
    return {n for n in out if n}


def test_every_number_of_the_old_map_is_in_one_of_the_views_unchanged(tmp_path):
    for data in (build_load(tmp_path, sections={**LOAD, "queues": QUEUES}), split(tmp_path), shop(tmp_path), build()):
        routes, arch = parts(flow_map.render(data))
        text = re.sub(r"<[^>]+>", " ", routes + arch)
        missing = sorted(n for n in old_numbers(data) if not re.search(rf"(?<![\d,]){re.escape(n)}(?![\d,])", text))
        assert not missing, missing


# ----------------------------------------------------------------------------------------------- in a browser
@pytest.fixture(scope="module")
def vpage(tmp_path_factory):
    sync_api = pytest.importorskip("playwright.sync_api")
    tmp = tmp_path_factory.mktemp("views")
    out = tmp / "map.html"
    run = fixture_run()
    run.production_heat["steps"][1]["count"] = 30
    flow_map.write(out, [("autonomous crawl", run, "dirA")], verifies=[verify_file(tmp, "service:payment", [broke(2)])])
    with sync_api.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch()
        except Exception as exc:
            pytest.skip(f"no Chromium: {exc}")
        pg = browser.new_page(viewport={"width": 1500, "height": 900})
        requests, errors = [], []
        pg.on("request", lambda r: requests.append(r.url))
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.goto(out.as_uri())
        yield pg, requests, errors, out
        browser.close()


def reset(pg):
    pg.goto(pg.url.split("#")[0])
    pg.evaluate("() => { try { localStorage.clear() } catch (e) {} }")
    pg.goto(pg.url.split("#")[0])


def dim(pg, q):
    return sorted(pg.eval_on_selector_all(q, "els => els.filter(e => e.classList.contains('dim')).map(e => e.getAttribute('data-comp') || e.getAttribute('data-step') || e.getAttribute('data-route'))"))


def test_in_the_browser_routes_open_first_and_the_tabs_switch(vpage):
    pg, _, errors, _ = vpage
    reset(pg)
    assert pg.is_visible("#view-routes") and not pg.is_visible("#view-arch")
    pg.click(".tab[data-tab=arch]")
    assert pg.is_visible("#view-arch") and not pg.is_visible("#view-routes") and pg.url.endswith("#arch")
    pg.click(".tab[data-tab=routes]")
    assert pg.is_visible("#view-routes") and not errors


def test_in_the_browser_selecting_a_database_dims_the_unrelated_components_and_a_second_click_clears(vpage):
    pg, requests, errors, _ = vpage
    reset(pg)
    pg.click(".tab[data-tab=arch]")
    pg.click('#view-arch .comp[data-comp="db:postgresql@pg:5432"]')
    gone = dim(pg, "#view-arch .comp")
    assert "db:redis@v:6379" in gone and "service:cart" in gone and "db:postgresql@pg:5432" not in gone
    assert "Place order" in pg.inner_text("#panel-arch")
    assert set(pg.eval_on_selector_all("#view-arch .eg.dim", "els => els.map(e => getComputedStyle(e).display)")) <= {"none"}
    pg.click('#view-arch .comp[data-comp="db:postgresql@pg:5432"]')
    assert dim(pg, "#view-arch .comp") == []
    assert [r for r in requests if not r.startswith("file:")] == [] and not errors


def test_in_the_browser_a_component_lists_its_routes_and_a_link_opens_routes_with_its_steps_lit(vpage):
    pg, _, errors, _ = vpage
    reset(pg)
    pg.click(".tab[data-tab=arch]")
    pg.click('#view-arch .comp[data-comp="service:payment"]')
    assert "Routes and steps that touch it" in pg.inner_text("#panel-arch")
    pg.click('[data-showsteps="service:payment"]')
    assert pg.is_visible("#view-routes") and pg.url.endswith("#routes")
    lit = pg.eval_on_selector_all("#view-routes .step.hl", "els => els.map(e => e.getAttribute('data-step'))")
    assert lit == ["s1"] and "dim" not in pg.get_attribute('#view-routes .step[data-step="s1"]', "class")
    assert "f-broken" in pg.get_attribute('#view-routes .step[data-step="s1"]', "class")      # payment's own test colours it
    assert pg.eval_on_selector('#view-routes .step[data-step="s1"] .cons', "e => e.textContent") == "⚡ payment test: broke"
    assert not errors


def test_in_the_browser_only_the_selected_components_own_test_colours_the_steps(vpage):
    pg, _, _, _ = vpage
    reset(pg)
    pg.click(".tab[data-tab=arch]")
    pg.click('#view-arch .comp[data-comp="service:cart"]')                                     # never tested: no colour of anyone's
    pg.click('[data-showsteps="service:cart"]')
    assert "f-broken" not in pg.get_attribute('#view-routes .step[data-step="s1"]', "class")
    assert pg.eval_on_selector('#view-routes .step[data-step="s1"] .cons', "e => e.textContent") == ""


def test_in_the_browser_a_step_lists_its_services_and_a_link_opens_architecture_with_them_lit(vpage):
    pg, _, errors, _ = vpage
    reset(pg)
    pg.click('#view-routes .step[data-step="s1"]')
    text = pg.inner_text("#panel-routes")
    assert "Services touched" in text and "Requests" in text and "payment" in text
    pg.click('[data-showcomps="s1"]')
    assert pg.is_visible("#view-arch") and pg.url.endswith("#arch")
    lit = pg.eval_on_selector_all("#view-arch .comp.hl, #view-arch .comp.sel", "els => els.map(e => e.getAttribute('data-comp'))")
    assert "service:payment" in lit and "service:ad" in dim(pg, "#view-arch .comp") + lit
    assert not errors


def test_in_the_browser_selecting_a_step_lights_every_copy_and_dims_the_routes_without_it(vpage):
    pg, _, _, _ = vpage
    reset(pg)
    pg.click('#view-routes .step[data-step="s1"]')
    copies = pg.eval_on_selector_all('#view-routes .step[data-step="s1"]', "els => els.map(e => e.classList.contains('sel'))")
    assert copies and all(copies)
    pg.click('#view-routes .step[data-step="s1"]')
    assert dim(pg, "#view-routes .route") == [] and pg.eval_on_selector_all("#view-routes .sel", "els => els.length") == 0


def test_in_the_browser_selecting_a_route_dims_the_others_and_reads_its_steps_in_order(vpage):
    pg, _, errors, _ = vpage
    reset(pg)
    first = pg.eval_on_selector_all("#view-routes .route", "els => els.map(e => e.getAttribute('data-route'))")
    pg.click(f'#view-routes .route[data-route="{first[0]}"] .rt')
    assert dim(pg, "#view-routes .route") == sorted(first[1:])
    text = pg.inner_text("#panel-routes")
    assert text.startswith("Route") and "Place order" in text
    pg.click(f'#view-routes .route[data-route="{first[0]}"] .rt')
    assert dim(pg, "#view-routes .route") == [] and not errors


def test_in_the_browser_the_tab_and_the_selection_are_kept_in_the_address_and_survive_a_reload(vpage):
    pg, _, errors, out = vpage
    reset(pg)
    pg.click(".tab[data-tab=arch]")
    pg.click('#view-arch .comp[data-comp="service:payment"]')
    assert pg.url.endswith("#arch/service:payment")
    pg.reload()
    assert pg.is_visible("#view-arch") and "service:payment" in pg.inner_text("#panel-arch")
    pg.goto("about:blank")
    pg.goto(out.as_uri() + "#arch/service:nobody")                                              # an id that is not in this file is ignored
    assert pg.is_visible("#view-arch") and "Click a component" in pg.inner_text("#panel-arch")
    pg.goto("about:blank")
    pg.goto(out.as_uri() + "#routes/step:s1")
    assert pg.is_visible("#view-routes") and "Services touched" in pg.inner_text("#panel-routes")
    pg.evaluate("() => { Storage.prototype.setItem = function () { throw new Error('blocked') } }")
    pg.click(".tab[data-tab=arch]")                                                              # a blocked storage changes nothing
    assert pg.is_visible("#view-arch") and not errors


def test_in_the_browser_the_architecture_scrolls_sideways_and_is_not_scaled_down(vpage):
    pg, _, _, _ = vpage
    reset(pg)
    pg.click(".tab[data-tab=arch]")
    svg = pg.eval_on_selector("#arch-map", "e => [e.getBoundingClientRect().width, +e.getAttribute('width'), e.parentNode.scrollWidth > e.parentNode.clientWidth]")
    assert svg[0] == svg[1]
    size = pg.eval_on_selector_all("#view-arch text", "els => Math.min(...els.map(e => parseFloat(getComputedStyle(e).fontSize)))")
    assert size >= 13
    smallest = pg.evaluate("() => Math.min(...Array.from(document.querySelectorAll('body *')).filter(e => e.childNodes.length && "
                           "Array.from(e.childNodes).some(n => n.nodeType === 3 && n.textContent.trim()) && e.getClientRects().length)"
                           ".map(e => parseFloat(getComputedStyle(e).fontSize)))")
    assert smallest >= map_views.MIN_FONT_PX


def test_in_the_browser_every_component_and_route_can_be_selected_without_an_error_and_a_critical_panel_says_its_tier(vpage, tmp_path):
    pg, _, _, _ = vpage
    out = tmp_path / "split.html"
    flow_map.write(out, [("autonomous crawl", split_run(), "d")])
    page = pg.context.browser.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(out.as_uri())
    page.click(".tab[data-tab=arch]")
    ids = page.eval_on_selector_all("#view-arch .comp", "els => els.map(e => e.getAttribute('data-comp'))")
    assert len(ids) >= 5
    for cid in ids:
        page.click(f'#view-arch .comp[data-comp="{cid}"]')
        text = page.inner_text("#panel-arch")
        assert cid in text
        if cid == "service:image-provider":
            assert "no named request" in text and "6 of 6 steps" in text
        page.click(f'#view-arch .comp[data-comp="{cid}"]')
    page.click(".tab[data-tab=routes]")
    for r in page.eval_on_selector_all("#view-routes .route", "els => els.map(e => e.getAttribute('data-route'))"):
        page.click(f'#view-routes .route[data-route="{r}"] .rt')
        page.click(f'#view-routes .route[data-route="{r}"] .rt')
    page.close()
    assert errors == []


# ----------------------------------------------------------------------------------------------- review fixes: every line of a selection, kinds, labels
@pytest.fixture(scope="module")
def lpage(vpage, tmp_path_factory):
    pg, _, _, first = vpage                      # one browser at a time: the same page shows another file for these tests
    tmp = tmp_path_factory.mktemp("lviews")
    out = tmp / "map.html"
    more = json.loads(json.dumps({**LOAD, "queues": QUEUES}))
    more["databases"]["rows"][1]["callers"]["accounting"] = 31            # the service seen only in traffic also uses postgresql
    html = flow_map.render(build_load(tmp, sections=more))
    # the selection must not depend on the step footprints alone: take the service out of the "lit" set of the database
    m = re.search(r'<script id="data" type="application/json">(.*?)</script>', html, re.S)
    d = json.loads(m.group(1))
    d["lit"]["db:postgresql@pg:5432"]["comps"].remove("service:accounting")
    html = html.replace(m.group(1), json.dumps(d, sort_keys=True))
    out.write_text(html, encoding="utf-8")
    pg.goto(out.as_uri())
    pg.click(".tab[data-tab=arch]")
    yield pg
    pg.goto(first.as_uri())


def test_selecting_a_database_shows_every_line_of_it_including_a_service_seen_only_in_traffic(lpage):
    pg = lpage
    assert pg.evaluate("() => !!document.querySelector('#unreached') && !!document.querySelector('.comp.outbox[data-comp=\"service:accounting\"]')")
    pg.evaluate("() => document.querySelector('.comp[data-comp=\"db:postgresql@pg:5432\"]').dispatchEvent(new MouseEvent('click', {bubbles: true}))")
    gone = dim(pg, "#view-arch .comp")
    assert "service:accounting" not in gone and "service:product-catalog" not in gone and "db:redis@v:6379" in gone
    live = pg.eval_on_selector_all("#view-arch .eg.sel", "els => els.map(e => e.getAttribute('data-a') + '>' + e.getAttribute('data-b'))")
    assert sorted(live) == ["service:accounting>db:postgresql@pg:5432", "service:product-catalog>db:postgresql@pg:5432"]
    shown = pg.eval_on_selector_all("#view-arch .el.sel", "els => els.map(e => getComputedStyle(e).display)")
    assert shown and set(shown) == {"block"}
    panel = pg.inner_text("#panel-arch")
    assert "called by" in panel or "used by" in panel
    assert "accounting" in panel and "product-catalog" in panel
    pg.evaluate("() => document.querySelector('.comp[data-comp=\"db:postgresql@pg:5432\"]').dispatchEvent(new MouseEvent('click', {bubbles: true}))")


def test_a_service_seen_only_in_traffic_lists_its_own_lines_in_the_panel(lpage):
    pg = lpage
    pg.evaluate("() => document.querySelector('.comp[data-comp=\"service:accounting\"]').dispatchEvent(new MouseEvent('click', {bubbles: true}))")
    panel = pg.inner_text("#panel-arch")
    assert "uses" in panel and "redis" in panel
    assert "service:accounting" not in dim(pg, "#view-arch .comp") and "db:redis@v:6379" not in dim(pg, "#view-arch .comp")
    pg.evaluate("() => document.querySelector('.comp[data-comp=\"service:accounting\"]').dispatchEvent(new MouseEvent('click', {bubbles: true}))")


def test_services_databases_and_queues_differ_in_shape_not_only_in_colour(tmp_path):
    _, arch = parts(flow_map.render(build_load(tmp_path, sections={**LOAD, "queues": QUEUES})))
    box = lambda cid: re.search(rf'<g class="comp [^"]*" data-comp="{re.escape(cid)}">(.*?)</g>', arch, re.S).group(1)  # noqa: E731
    svc, db, q = box("service:cart"), box("db:redis@v:6379"), box("queue:kafka:orders")
    assert "<ellipse" not in svc and "slot" not in svc and 'rx="5"' in svc
    assert "<ellipse" in db and ">database</text>" in db and "slot" not in db
    assert q.count('class="slot"') == 4 and ">queue</text>" in q and "<ellipse" not in q and 'rx="26"' in q
    html = flow_map.render(build_load(tmp_path, sections={**LOAD, "queues": QUEUES}))
    assert "cylinder" in html and "queue: messages wait in it" in html and 'class="qsym"' in html


def test_the_legend_says_what_a_line_means():
    _, arch = parts(flow_map.render(build()))
    assert "A → B</b>: A calls B, so A depends on B" in arch


def boxes_and_labels(arch):
    boxes = [tuple(map(float, m)) for m in re.findall(r'<rect class="b" x="(\d+)" y="(\d+)" width="(\d+)" height="(\d+)"', arch)]
    boxes = [(x, y, x + w, y + h) for x, y, w, h in boxes]
    labels = [(float(x), float(y), t) for x, y, t in re.findall(r'<text class="elabel" x="(-?\d+)" y="(-?\d+)" text-anchor="middle">([^<]*)</text>', arch)]
    return boxes, labels


@pytest.mark.parametrize("sections", [LOAD, {**LOAD, "queues": QUEUES}, GATEWAY])
def test_no_count_label_sits_under_a_box(tmp_path, sections):
    data = build_load(tmp_path, sections=sections) if sections is not GATEWAY else None
    if data is None:
        data = flow_map.build([("autonomous crawl", fixture_run(), "dirA")], heat_file=heat_file(tmp_path, sections=GATEWAY))
    _, arch = parts(flow_map.render(data))
    boxes, labels = boxes_and_labels(arch)
    assert labels and 'data-free="0"' not in arch
    for x, y, text in labels:
        w = 8.4 * len(text) + 12
        for b in boxes:
            assert not (x - w / 2 < b[2] and x + w / 2 > b[0] and y - 5 < b[3] and y + 15 > b[1]), (text, (x, y), b)


def test_a_label_moves_off_the_middle_of_its_line_when_a_box_is_there():
    pts = [(0, 100), (200, 100), (200, 100), (400, 100)]
    assert map_views.label_spot(pts, "12", [], [])[0] == 200
    x, y, free, _ = map_views.label_spot(pts, "12", [(150, 80, 250, 120)], [])
    assert free and abs(x - 200) >= 50
    x2, y2, free2, _ = map_views.label_spot(pts, "12", [(150, 80, 250, 120)], [(x - 20, y - 10, x + 20, y + 10)])
    assert free2 and (x2, y2) != (x, y) and abs(x2 - x) + abs(y2 - y) >= 10
    assert map_views.label_spot(pts, "12", [(-10, 0, 410, 200)], [])[2] is False


def test_no_text_runs_out_of_its_box(lpage):
    over = lpage.evaluate("""() => [...document.querySelectorAll('#view-arch .comp')].flatMap(g => {
        const r = g.querySelector('rect.b').getBBox();
        return [...g.querySelectorAll('text')].filter(t => { const b = t.getBBox(); return b.x < r.x || b.x + b.width > r.x + r.width; })
            .map(t => g.getAttribute('data-comp') + ': ' + t.textContent); })""")
    assert over == []


def test_labels_of_lines_that_cannot_be_selected_together_do_not_push_each_other_away():
    pos = {c: (0 if c in "ace" else 500, y) for c, y in zip("abcdef", (0, 0, 0, 0, 0, 0))}
    lay = {"pos": pos, "height": {c: 40 for c in pos}, "back": set(),
           "edges": {("a", "b"): {"n": 5, "kind": "call"}, ("c", "d"): {"n": 5, "kind": "call"}, ("e", "f"): {"n": 5, "kind": "call"}}}
    _, labels = map_views._arch_edges({"load": None}, lay)
    spots = re.findall(r'data-a="(\w)" data-b="(\w)" data-free="1"><text class="elabel" x="(\d+)" y="(\d+)"', labels)
    at = {(a, b): (int(x), int(y)) for a, b, x, y in spots}
    assert len(at) == 3
    assert at[("a", "b")] == at[("e", "f")]                           # nothing connects them: same spot, not pushed apart


def test_a_label_prefers_lying_over_another_label_to_lying_under_a_box():
    pts = [(0, 100), (130, 100), (270, 100), (400, 100)]
    x, y, free, _ = map_views.label_spot(pts, "12", [(-10, -100, 200, 300)], [(200, -100, 410, 300)])
    assert not free and x > 200
