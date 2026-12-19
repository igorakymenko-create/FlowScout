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
    for a, b, text in re.findall(r'<g class="eg call w\d(?: back)?" data-a="service:([^"]+)" data-b="service:([^"]+)"><path[^>]*><title>([^<]*)</title>', html):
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
    assert html.count('<g class="eg call') == 6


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
    assert "line with an arrow from a service to the service it calls" in html and 'id="calllinks"' not in html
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
    pg.click(".tab[data-tab=arch]")
    before = texts(pg)
    assert any(t.startswith("calls ") for t in before)
    title = lambda cid: pg.eval_on_selector(f'.comp[data-comp="{cid}"]', "e => e.querySelector('title').textContent")  # noqa: E731
    default = title("service:product-catalog")
    pg.click('#view-arch .comp[data-comp="service:frontend"]')
    during = texts(pg)
    assert during != before
    assert sorted(during) == sorted(["calls 2 services, called by 1 service",          # the selected one keeps its summary
                                     "calls frontend · 70 →", "← called by frontend · 34"])     # the others say how they relate to it
    assert title("service:product-catalog").split("\n")[0] == "← called by frontend · 34"
    assert title("service:product-catalog").split("\n")[1:] == default.split("\n")
    dim = lambda sel: "dim" in pg.get_attribute(sel, "class")  # noqa: E731
    assert not dim('.comp[data-comp="service:cart"]') and not dim('.comp[data-comp="service:frontend-proxy"]')
    assert dim('.comp[data-comp="service:checkout"]')                                  # it has no call with the selected one
    edge = lambda a, b: pg.get_attribute(f'.eg.call[data-a="service:{a}"][data-b="service:{b}"]', "class").split()  # noqa: E731
    assert "sel" in edge("frontend", "cart") and "sel" in edge("frontend-proxy", "frontend")
    assert "dim" in edge("checkout", "cart") and "dim" in edge("cart", "flagd") and "sel" not in edge("cart", "flagd")
    pg.click('#view-arch .comp[data-comp="service:frontend"]')
    assert texts(pg) == before and title("service:product-catalog") == default
    assert pg.query_selector_all("[data-was]") == []
    assert not errors
    pg.close()


