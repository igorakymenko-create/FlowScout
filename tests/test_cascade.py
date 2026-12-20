"""What can break if X fails: the dependency graph, the direction and asynchronous rules, cycles, levels, steps, routes, the
words, the comparison with a fault test; and the page (a failure simulated in the browser)."""
import json
import re

import pytest

from flowscout import cascade, flow_map, map_views
from tests.test_flow_map import broke, fixture_run, same, verify_file
from tests.test_map_load import heat_file
from tests.test_service_edges import WITH_PAIRS

CALL, STORE, CONSUME = "call", "store", "consume"


def e(a, b, kind=CALL):
    return (f"service:{a}" if ":" not in a else a, f"service:{b}" if ":" not in b else b, kind)


def hops(levels):
    return {c.split(":", 1)[1]: v["hop"] for c, v in levels.items()}


# ----------------------------------------------------------------------------------------------- the graph and its rules
def test_if_b_fails_everything_that_calls_it_can_be_affected_and_so_on_up_the_chain_but_nothing_below_it():
    edges = [e("a", "b"), e("b", "c"), e("c", "d"), e("x", "b")]
    assert hops(cascade.dependents(edges, "service:c")) == {"b": 1, "a": 2, "x": 2}
    assert hops(cascade.dependents(edges, "service:a")) == {}                       # nobody calls a
    assert hops(cascade.dependents(edges, "service:d")) == {"c": 1, "b": 2, "a": 3, "x": 3}
    assert "service:c" not in cascade.dependents(edges, "service:c")                  # never its own dependent


def test_a_service_that_uses_a_database_depends_on_it_and_the_database_depends_on_nobody():
    edges = [e("product-catalog", "db:pg", STORE), e("frontend", "product-catalog")]
    assert hops(cascade.dependents(edges, "db:pg")) == {"product-catalog": 1, "frontend": 2}
    assert cascade.dependents(edges, "service:product-catalog").keys() == {"service:frontend"}   # the database is not hurt by its user


QUEUE = "queue:kafka:orders"
ASYNC = [e("checkout", QUEUE, STORE), e(QUEUE, "accounting", CONSUME), e(QUEUE, "fraud", CONSUME), e("frontend", "checkout")]


def test_a_queue_decouples_a_failed_consumer_affects_nobody_through_it():
    assert cascade.dependents(ASYNC, "service:accounting") == {}
    assert cascade.dependents(ASYNC, "service:fraud") == {}


def test_a_failed_queue_affects_its_producers_and_its_consumers_and_what_depends_on_the_producer():
    assert hops(cascade.dependents(ASYNC, QUEUE)) == {"checkout": 1, "accounting": 1, "fraud": 1, "frontend": 2}


def test_a_failed_producer_does_not_reach_the_queue_or_its_consumers():
    assert hops(cascade.dependents(ASYNC, "service:checkout")) == {"frontend": 1}


def test_a_cycle_ends_every_component_is_listed_once_at_its_shortest_distance_and_the_cycle_is_named():
    edges = [e("a", "b"), e("b", "a"), e("c", "a"), e("d", "c"), e("d", "b")]
    levels = cascade.dependents(edges, "service:a")
    assert hops(levels) == {"b": 1, "c": 1, "d": 2} and levels["service:d"]["via"] == ["service:b", "service:c"]
    assert cascade.on_cycle(edges, "service:a", levels) == ["service:b"]               # b depends on a, and a on b
    assert cascade.on_cycle([e("a", "b"), e("c", "a")], "service:a", cascade.dependents([e("a", "b"), e("c", "a")], "service:a")) == []


def test_a_self_call_is_not_a_dependency_and_the_result_does_not_depend_on_the_order_of_the_lines():
    edges = [e("a", "a"), e("b", "a"), e("c", "b"), e("c", "a")]
    assert hops(cascade.dependents(edges, "service:a")) == {"b": 1, "c": 1}
    assert cascade.dependents(edges, "service:a") == cascade.dependents(list(reversed(edges)), "service:a")


def test_via_names_the_nearer_component_the_dependent_reaches_it_through_every_shortest_path():
    edges = [e("top", "m1"), e("top", "m2"), e("m1", "base"), e("m2", "base"), e("top", "base")]
    levels = cascade.dependents(edges, "service:base")
    assert levels["service:top"] == {"hop": 1, "via": ["service:base"]}                # the direct line is the shortest
    edges = edges[:-1]
    assert cascade.dependents(edges, "service:base")["service:top"] == {"hop": 2, "via": ["service:m1", "service:m2"]}


def test_the_levels_are_said_in_words_direct_one_hop_further_two_or_more():
    edges = [e("a", "b"), e("b", "c"), e("c", "d"), e("d", "e"), e("x", "d")]
    text = cascade.words("service:e", cascade.dependents(edges, "service:e"))
    assert text == ("If e fails, these can be affected, directly: d; one hop further, via d: c, x; "
                    "two or more hops further: b (via c), a (via b).")
    assert cascade.words("service:a", {}) == "If a fails, no other component can be affected: nothing in the graph depends on it."


def test_the_lines_that_carry_the_failure_one_hop_are_named_for_drawing():
    levels = cascade.dependents(ASYNC, QUEUE)
    assert cascade.chain_edges(ASYNC, QUEUE, levels) == sorted([["service:checkout", QUEUE], [QUEUE, "service:accounting"],
                                                                [QUEUE, "service:fraud"], ["service:frontend", "service:checkout"]])
    assert cascade.chain_edges(ASYNC, "service:accounting", {}) == []


# ----------------------------------------------------------------------------------------------- steps and routes
def step(status, comps):
    return {"id": "s", "status": status, "components": set(comps)}


@pytest.mark.parametrize("status,comps,want", [
    ("observed", ["service:cart"], cascade.CAN),
    ("observed", ["service:frontend"], cascade.ABSENT),               # a step that holds only a dependent is not marked
    ("observed", [], cascade.ABSENT),
    ("no_requests", [], cascade.NONE),
    ("partial", ["service:ad"], cascade.UNREAD),
    ("partial", ["service:cart"], cascade.CAN),                        # a positive sighting stays one
    ("untraced", [], cascade.UNREAD), ("unrecorded", [], cascade.UNREAD), ("not_read", [], cascade.UNREAD),
    ("not_found", [], cascade.UNREAD), ("not_run", [], cascade.UNREAD),
])
def test_a_step_can_break_only_when_its_footprint_holds_the_failed_component(status, comps, want):
    assert cascade.step_state(step(status, comps), "service:cart") == want


def test_no_backend_requests_and_footprint_not_read_are_said_in_different_words():
    assert cascade.STEP_WORDS[cascade.NONE] == "made no backend requests: counts as not affected"
    assert cascade.STEP_WORDS[cascade.UNREAD] == "footprint not read (cannot tell)"
    assert len(set(cascade.STEP_WORDS.values())) == 5


@pytest.mark.parametrize("codes,want", [
    (["can", "absent"], "can"), (["absent", "none"], "none"), (["none", "none"], "none"),
    (["unread", "absent"], "unread"), (["unread", "can"], "can"), (["unread"], "unread")])
def test_a_route_can_break_when_a_step_can_keeps_clear_only_when_every_step_was_read_and_otherwise_cannot_tell(codes, want):
    assert cascade.route_state(codes) == want


def graph_data(tmp_path, **kw):
    return flow_map.build([("r", fixture_run(), "dirA")], heat_file=heat_file(tmp_path, sections=WITH_PAIRS), **kw)


def edges_of(data):
    return [(a, b, v["kind"]) for (a, b), v in sorted(map_views.edges_of(data).items())]


def test_postgresql_cascade_on_the_fixture_levels_steps_and_routes(tmp_path):
    data = graph_data(tmp_path)
    p = cascade.predict(data, edges_of(data), "db:postgresql@pg:5432")
    assert {c.split(":", 1)[1]: v[0] for c, v in p["levels"].items()} == {"product-catalog": 1, "frontend": 2, "frontend-proxy": 3}
    assert p["steps"] == {"s0": "absent", "s1": "can", "s2": "absent", "s3": "absent", "s4": "absent", "s5": "unread",
                          "s6": "none", "s7": "unread", "s8": "unread"}
    assert p["routes"]["r8"][:3] == ["can", 1, 1] and p["routes"]["r6"][0] == "none" and p["routes"]["r7"][0] == "unread"
    assert p["counts"] == {"services": 3, "steps": 1, "page": 0, "routes": 1}
    assert p["find"] == "If postgresql@pg:5432 fails: 3 services, 1 step, 1 route can be affected."
    assert p["step_chain"] == {"s1": "via product-catalog → postgresql@pg:5432."}


def test_a_failed_cart_cascades_to_its_callers_and_a_queue_or_database_is_counted_apart(tmp_path):
    data = graph_data(tmp_path)
    p = cascade.predict(data, edges_of(data), "service:cart")
    assert {c.split(":", 1)[1]: v[0] for c, v in p["levels"].items()} == {"checkout": 1, "frontend": 1, "recommendation": 1, "frontend-proxy": 2}
    assert p["steps"]["s0"] == "can" and p["counts"]["steps"] == 1
    q = cascade.predict(data, edges_of(data), "queue:kafka:orders")
    assert q["counts"]["services"] == 2 and "service:accounting" in q["levels"]
    d = cascade.predict(data, edges_of(data), "db:redis@v:6379")
    assert d["find"].startswith("If redis@v:6379 fails: ") and "service:cart" in d["levels"]


def test_the_entry_service_is_marked_as_on_every_request_and_the_other_services_are_not(tmp_path):
    data = flow_map.build([("r", fixture_run(), "dirA")], heat_file=heat_file(tmp_path, sections=WITH_PAIRS))
    data["critical"] = {"entry": ["service:frontend"], "business": [], "every": []}
    assert cascade.predict(data, edges_of(data), "service:frontend")["every"] is True
    assert cascade.predict(data, edges_of(data), "service:cart")["every"] is False


def test_the_prediction_is_the_same_for_any_order_of_the_lines(tmp_path):
    data = graph_data(tmp_path)
    ed = edges_of(data)
    assert cascade.predict(data, ed, "service:cart") == cascade.predict(data, list(reversed(ed)), "service:cart")


# ----------------------------------------------------------------------------------------------- against a fault test
def test_the_prediction_is_compared_with_a_fault_test_in_four_sets(tmp_path):
    data = flow_map.build([("r", fixture_run(), "dirA")], heat_file=heat_file(tmp_path, sections=WITH_PAIRS),
                          verifies=[verify_file(tmp_path, "service:cart", [broke(1), broke(6, at=0, impact="degraded")], kind="stopped")])
    [x] = data["experiments"]
    assert x["component"] == "service:cart"
    p = cascade.predict(data, edges_of(data), "service:cart")
    c = cascade.compare(data, p, x)
    assert set(c["steps"]) == {"confirmed", "not_affected", "not_predicted", "not_testable", "not_reached"}
    # the flows of the fixture: 1 = Open cart (s0), 5 = Open shop (s5, partial: not predicted), 2 = Place order (s1)
    assert c["steps"]["confirmed"] == ["s0"]
    assert c["steps"]["not_predicted"] == ["s5"]                                       # affected, not predicted: a gap
    route_of = {r["steps"][0]: r["id"] for r in data["routes"]}
    assert c["routes"]["confirmed"] == [route_of["s0"]] and c["routes"]["not_predicted"] == [route_of["s5"]]
    assert c["tested"] == {"broken": 1, "degraded": 1}


def test_a_predicted_step_the_test_found_unchanged_is_not_affected_and_one_it_did_not_judge_is_not_testable(tmp_path):
    data = flow_map.build([("r", fixture_run(), "dirA")], heat_file=heat_file(tmp_path, sections=WITH_PAIRS),
                          verifies=[verify_file(tmp_path, "service:cart", [same(1)], kind="stopped")])
    [x] = data["experiments"]
    c = cascade.compare(data, cascade.predict(data, edges_of(data), "service:cart"), x)
    assert c["steps"]["not_affected"] == ["s0"] and c["steps"]["confirmed"] == [] and c["steps"]["not_predicted"] == []
    assert c["routes"]["not_affected"] == [next(r["id"] for r in data["routes"] if r["steps"] == ["s0"])]
    x2 = dict(x, states={})                                                             # the test never ran the step
    c2 = cascade.compare(data, cascade.predict(data, edges_of(data), "service:cart"), x2)
    assert c2["steps"]["not_testable"] == ["s0"] and c2["steps"]["not_affected"] == []


def test_the_tested_line_counts_the_verdicts_in_words():
    c = {"tested": {"broken": 6, "degraded": 1, "no_change": 2, "consistent": 1, "unknown": 1}, "dates": ["2026-12-20"], "name": "cart", "kind": "stopped"}
    assert cascade.tested_line(c) == ("Tested on 2026-12-20 (cart stopped), steps: 6 broken, 1 degraded, 3 not affected, 1 could not be judged.")


# ----------------------------------------------------------------------------------------------- the page
def page_data(html):
    return json.loads(re.search(r'<script id="data" type="application/json">(.*?)</script>', html, re.S).group(1))


def test_the_page_carries_the_prediction_of_every_component_and_the_legend_and_a_place_for_each_route(tmp_path):
    data = graph_data(tmp_path)
    html = flow_map.render(data)
    d = page_data(html)
    ids = {c["id"] for c in data["components"]} | {x["id"] for x in data["load"]["outside"]}
    assert set(d["cascade"]) == ids
    assert html.count('<div class="rp"></div>') == len(data["routes"])
    assert html.count("dashed violet outline: CAN be affected") == 2 and html.count("the step stripe shows the test") == (2 if data["experiments"] else 0)
    assert 'id="failbar"' in html and set(d["pwords"]) == {"can", "page", "absent", "none", "unread"}
    assert "will" not in " ".join(d["pwords"].values()).lower().split()


def test_the_page_says_what_the_graph_may_be_missing(tmp_path):
    data = graph_data(tmp_path)
    assert "no traffic file" not in map_views.graph_note(data) and "never made in the period" in map_views.graph_note(data)
    data["load"]["unresolved"] = [{"caller": "frontend", "target": "", "count": 62}, {"caller": "lg", "target": "agent", "count": 46}]
    note = map_views.graph_note(data)
    assert note.startswith("The graph may be incomplete: 108 client calls could not be attributed to a service "
                           "(frontend to no target 62, lg to agent 46).") and "not shown" in note
    plain = flow_map.build([("r", fixture_run(), "dirA")])
    assert "no traffic file was given" in map_views.graph_note(plain) and "crawled steps only" in map_views.graph_note(plain)


def test_the_traffic_files_unresolved_calls_reach_the_data(tmp_path):
    sections = json.loads(json.dumps(WITH_PAIRS))
    sections["services"]["pairs"].append({"caller": "cart", "library": "x", "target": "", "count": 3, "callee": "", "role": "unresolved"})
    sections["services"]["unresolved"] = [{"caller": "cart", "library": "x", "target": "", "count": 3, "why": "no target"}]
    data = flow_map.build([("r", fixture_run(), "dirA")], heat_file=heat_file(tmp_path, sections=sections))
    assert data["load"]["unresolved"] == [{"caller": "cart", "target": "", "count": 3}]


@pytest.fixture(scope="module")
def fpage(tmp_path_factory):
    sync_api = pytest.importorskip("playwright.sync_api")
    tmp = tmp_path_factory.mktemp("failpage")
    out = tmp / "map.html"
    data = flow_map.build([("r", fixture_run(), "dirA")], heat_file=heat_file(tmp, sections=WITH_PAIRS),
                          verifies=[verify_file(tmp, "service:cart", [broke(1), broke(6, at=0, impact="degraded")], kind="stopped"),
                                    verify_file(tmp, "service:frontend", [broke(1), same(2), {**same(3), "fact": "?"}, same(4)], kind="errors")])
    out.write_text(flow_map.render(data), encoding="utf-8")
    with sync_api.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch()
        except Exception as exc:
            pytest.skip(f"no Chromium: {exc}")
        pg = browser.new_page(viewport={"width": 1500, "height": 900})
        errors = []
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.goto(out.as_uri())
        yield pg, errors, data, out
        browser.close()


def fresh(pg, out):
    pg.goto(out.as_uri())
    pg.evaluate("() => { try { localStorage.clear() } catch (e) {} }")
    pg.goto(out.as_uri())
    pg.click(".tab[data-tab=arch]")


def click(pg, sel):
    pg.evaluate("(s) => document.querySelector(s).dispatchEvent(new MouseEvent('click', {bubbles: true}))", sel)


def simulate(pg, comp):
    click(pg, f'#view-arch .comp[data-comp="{comp}"]')
    click(pg, f'[data-simfail="{comp}"]')


def test_simulating_a_failure_outlines_the_dependents_tags_their_level_and_dims_nothing(fpage):
    pg, errors, data, out = fpage
    fresh(pg, out)
    simulate(pg, "db:postgresql@pg:5432")
    cls = pg.eval_on_selector_all("#view-arch .comp", "els => els.map(e => [e.getAttribute('data-comp'), e.getAttribute('class')])")
    got = {c: ("failed" if "failed" in k.split() else "pr" if "pr" in k.split() else "") for c, k in cls}
    assert not any({"dim", "pdim"} & set(k.split()) for _, k in cls)                 # nothing is dimmed: the unaffected stay visible
    assert got["db:postgresql@pg:5432"] == "failed" and got["service:product-catalog"] == "pr" and got["service:frontend"] == "pr"
    assert got["service:cart"] == "" and got["db:redis@v:6379"] == ""
    tags = set(pg.eval_on_selector_all("#view-arch text.ptag", "els => els.map(e => e.textContent)"))
    assert tags == {"fails (simulated)", "can · direct", "can · one hop further", "can · two or more hops"}
    bar = pg.inner_text("#failbar")
    assert "If postgresql@pg:5432 fails: 3 services, 1 step, 1 route can be affected." in bar
    assert "directly: product-catalog; one hop further, via product-catalog: frontend; two or more hops further: frontend-proxy (via frontend)." in bar
    assert "never made in the period" in bar and "will" not in re.findall(r"\w+", bar)
    chain = pg.eval_on_selector_all("#view-arch .eg.pc", "els => els.map(e => e.getAttribute('data-a') + '>' + e.getAttribute('data-b'))")
    assert sorted(chain) == sorted(["service:frontend>service:product-catalog", "service:frontend-proxy>service:frontend", "service:product-catalog>db:postgresql@pg:5432"])
    assert errors == []


def test_the_steps_and_routes_say_in_words_whether_they_can_break_and_why_not(fpage):
    pg, errors, data, out = fpage
    fresh(pg, out)
    simulate(pg, "db:postgresql@pg:5432")
    pg.click(".tab[data-tab=routes]")
    want = {s["id"]: cascade.step_state(s, "db:postgresql@pg:5432") for s in data["steps"]}
    got = pg.eval_on_selector_all("#view-routes .step", "els => els.map(e => [e.getAttribute('data-step'), e.querySelector('.pw').className, e.querySelector('.pw').textContent, e.className])")
    assert {sid for sid, *_ in got} == set(want)
    for sid, cls, _, k in got:
        assert f"pw-{want[sid]}" in cls.split() and f"p-{want[sid]}" in k.split(), sid
    words = {sid: text for sid, _, text, _ in got}
    assert words["s1"] == "can break via product-catalog → postgresql@pg:5432."
    assert words["s6"] == "made no backend requests: counts as not affected"
    assert words["s7"] == "footprint not read (cannot tell)" and words["s2"].startswith("not in its footprint")
    rp = pg.eval_on_selector_all("#view-routes .route .rp", "els => els.map(e => e.textContent)")
    assert "If postgresql@pg:5432 fails: 1 of 1 steps can break" in rp
    assert "If postgresql@pg:5432 fails: no step of this route reaches postgresql@pg:5432 — expected to keep working" in rp
    assert any(t.endswith("expected to keep working, except 1 step whose footprint could not be read") for t in rp)
    assert not any("cannot tell" in t or "in its footprint" in t for t in rp)
    outlined = pg.eval_on_selector_all("#view-routes .step.p-can", "els => els.map(e => getComputedStyle(e).outlineStyle)")
    assert outlined and set(outlined) == {"dashed"}


def test_a_step_panel_and_a_route_panel_repeat_the_prediction_in_words(fpage):
    pg, errors, data, out = fpage
    fresh(pg, out)
    simulate(pg, "db:postgresql@pg:5432")
    pg.click(".tab[data-tab=routes]")
    click(pg, '#view-routes .step[data-step="s1"]')
    panel = pg.inner_text("#panel-routes")
    assert "If postgresql@pg:5432 fails (a prediction)" in panel and "can break: its footprint holds the failed component" in panel
    assert "via product-catalog → postgresql@pg:5432." in panel
    click(pg, '#view-routes .route[data-route="r8"] .rt')
    assert "1 of 1 steps can break" in pg.inner_text("#panel-routes")


def test_clearing_the_failure_restores_both_views_exactly(fpage):
    pg, errors, data, out = fpage
    fresh(pg, out)
    before = pg.evaluate("() => [document.getElementById('view-routes').innerHTML, document.getElementById('view-arch').innerHTML]")
    simulate(pg, "service:cart")
    during = pg.evaluate("() => document.getElementById('view-arch').innerHTML")
    assert during != before[1]
    click(pg, "#clearfail")
    click(pg, '#view-arch .comp[data-comp="service:cart"]')                          # the selection of the component is cleared too
    after = pg.evaluate("() => [document.getElementById('view-routes').innerHTML, document.getElementById('view-arch').innerHTML]")
    assert after == before
    assert pg.evaluate("() => document.getElementById('failbar').className") == "" and not pg.evaluate("() => location.hash.includes('fail=')")


def test_one_failure_at_a_time_the_second_replaces_the_first(fpage):
    pg, errors, data, out = fpage
    fresh(pg, out)
    simulate(pg, "service:cart")
    simulate(pg, "db:postgresql@pg:5432")
    assert pg.eval_on_selector_all("#view-arch .comp.failed", "els => els.map(e => e.getAttribute('data-comp'))") == ["db:postgresql@pg:5432"]
    assert pg.eval_on_selector_all("#view-arch text.ptag", "els => els.length") == 4              # the second failure's tags only: itself and its three dependents


def test_the_failure_survives_a_reload_in_the_address(fpage):
    pg, errors, data, out = fpage
    fresh(pg, out)
    simulate(pg, "service:cart")
    assert "fail=service:cart" in pg.evaluate("() => location.hash")
    pg.reload()
    assert pg.eval_on_selector_all("#view-arch .comp.failed", "els => els.map(e => e.getAttribute('data-comp'))") == ["service:cart"]
    assert "If cart fails" in pg.inner_text("#failbar")
    pg.goto(out.as_uri())
    pg.goto(out.as_uri() + "#arch&fail=service:nothing")                                          # an id that is not in this file is ignored
    pg.reload()
    assert pg.evaluate("() => document.getElementById('failbar').className") == ""


def test_a_selection_made_while_a_failure_is_simulated_does_not_hide_the_failure(fpage):
    pg, errors, data, out = fpage
    fresh(pg, out)
    simulate(pg, "service:cart")
    click(pg, '#view-arch .comp[data-comp="service:ad"]')
    dimmed = {c for c in pg.eval_on_selector_all("#view-arch .comp.dim", "els => els.map(e => e.getAttribute('data-comp'))")}
    pr = set(pg.eval_on_selector_all("#view-arch .comp.pr, #view-arch .comp.failed", "els => els.map(e => e.getAttribute('data-comp'))"))
    assert pr and not (dimmed & pr)


def test_the_tag_of_a_box_does_not_cover_any_text_of_it(fpage):
    pg, errors, data, out = fpage
    fresh(pg, out)
    simulate(pg, "service:cart")
    clash = pg.evaluate("""() => {
      const bad = [];
      document.querySelectorAll('#view-arch .comp').forEach(g => {
        const tag = g.querySelector('rect.ptag'); if (!tag) return;
        const a = tag.getBBox();
        g.querySelectorAll('text:not(.ptag)').forEach(t => {
          const b = t.getBBox();
          if (b.x < a.x + a.width && b.x + b.width > a.x && b.y < a.y + a.height && b.y + b.height > a.y) bad.push(g.dataset.comp + ': ' + t.textContent);
        });
      });
      return bad;
    }""")
    assert clash == []


def test_the_component_panel_lists_the_prediction_against_its_test_in_four_sets(fpage):
    pg, errors, data, out = fpage
    fresh(pg, out)
    click(pg, '#view-arch .comp[data-comp="service:cart"]')
    panel = pg.inner_text("#panel-arch")
    assert "Prediction against the fault test" in panel and "Tested on 2026-12-10" in panel
    for head in ("Predicted and confirmed", "Predicted, not affected", "Affected, not predicted", "Predicted, not testable"):
        assert head in panel
    assert "Simulate failure of cart" in panel
    click(pg, '#view-arch .comp[data-comp="db:redis@v:6379"]')
    assert "Prediction against the fault test" not in pg.inner_text("#panel-arch")           # an untested component has none


def test_a_component_seen_only_in_traffic_can_be_simulated_too(fpage):
    pg, errors, data, out = fpage
    fresh(pg, out)
    simulate(pg, "service:accounting")
    assert "If accounting fails" in pg.inner_text("#failbar")
    assert "nothing in the graph depends on it" in pg.inner_text("#failbar")


# ----------------------------------------------------------------------------------------------- more of the comparison
def synthetic():
    steps = [{"id": f"s{i}", "status": "observed", "components": {"service:x"}} for i in range(4)]
    routes = [{"id": "r0", "steps": ["s0", "s1"]}, {"id": "r1", "steps": ["s2"]}, {"id": "r2", "steps": ["s3"]}]
    return {"steps": steps, "routes": routes, "critical": {}}


def test_a_step_the_test_could_not_judge_is_not_testable_and_not_confirmed_and_a_route_takes_the_worst_verdict_of_its_steps():
    data = synthetic()
    pred = cascade.predict(data, [], "service:x")
    x = {"component": "service:x", "name": "x", "dates": ["d"], "kind": "stopped",
         "states": {"s0": "no_change", "s1": "broken", "s2": "unknown", "s3": "consistent"}}
    c = cascade.compare(data, pred, x)
    assert c["steps"] == {"confirmed": ["s1"], "not_affected": ["s0", "s3"], "not_predicted": [], "not_testable": ["s2"], "not_reached": []}
    assert c["routes"] == {"confirmed": ["r0"], "not_affected": ["r2"], "not_predicted": [], "not_testable": ["r1"]}   # r0: the worst of no change and broken


def test_an_effect_on_a_step_that_was_not_predicted_is_named_as_a_gap():
    data = synthetic()
    pred = cascade.predict(data, [], "service:y")                                       # nothing has y in its footprint
    x = {"component": "service:y", "name": "y", "dates": ["d"], "kind": "stopped", "states": {"s2": "degraded", "s0": "no_change"}}
    c = cascade.compare(data, pred, x)
    assert c["steps"]["not_predicted"] == ["s2"] and c["steps"]["confirmed"] == [] and c["routes"]["not_predicted"] == ["r1"]
    assert c["steps"]["not_affected"] == [] and c["tested"] == {"degraded": 1, "no_change": 1}


def test_a_database_or_a_queue_is_never_a_dependent_only_services_are_counted():
    p = cascade.predict(synthetic(), [e("a", "db:x", STORE), e("a", QUEUE, STORE)], "db:x")
    assert list(p["levels"]) == ["service:a"] and p["counts"]["services"] == 1


# ----------------------------------------------------------------------------------------------- more of the page
def test_the_panel_of_the_component_turns_into_a_clear_button_when_its_failure_is_simulated(fpage):
    pg, errors, data, out = fpage
    fresh(pg, out)
    simulate(pg, "service:cart")
    assert "Clear the simulated failure" in pg.inner_text("#panel-arch") and "Simulate failure of cart" not in pg.inner_text("#panel-arch")
    click(pg, '[data-clearfail]')
    assert "Simulate failure of cart" in pg.inner_text("#panel-arch") and pg.evaluate("() => document.getElementById('failbar').className") == ""


def test_the_lines_that_carry_the_failure_stay_drawn_when_another_component_is_selected(fpage):
    pg, errors, data, out = fpage
    fresh(pg, out)
    simulate(pg, "service:cart")
    click(pg, '#view-arch .comp[data-comp="service:ad"]')
    shown = pg.eval_on_selector_all("#view-arch .eg.pc", "els => els.map(e => [getComputedStyle(e).display, e.className.baseVal])")
    assert shown and "none" not in {d for d, _ in shown} and not any("dim" in c.split() for _, c in shown)
    assert not pg.eval_on_selector_all("#view-arch .comp.dim", "els => els.map(e => 1)")     # selecting another box dims nothing while failing
    assert "sel" in pg.get_attribute('#view-arch .comp[data-comp="service:ad"]', "class").split()


def test_a_failure_of_a_component_on_every_request_says_so_and_another_does_not(fpage):
    pg, errors, data, out = fpage
    fresh(pg, out)
    simulate(pg, "service:frontend")
    assert "on the path of every request" in pg.inner_text("#failbar")
    simulate(pg, "service:cart")
    assert "on the path of every request" not in pg.inner_text("#failbar")


def test_a_component_on_a_cycle_with_the_failed_one_is_named(fpage, tmp_path):
    pg, errors, data, out = fpage
    html = out.read_text(encoding="utf-8")
    m = re.search(r'<script id="data" type="application/json">(.*?)</script>', html, re.S)
    d = json.loads(m.group(1))
    d["cascade"]["service:cart"]["cycle"] = ["service:frontend"]
    cyc = tmp_path / "cyc.html"
    cyc.write_text(html.replace(m.group(1), json.dumps(d, sort_keys=True)), encoding="utf-8")
    pg.goto(cyc.as_uri())
    pg.goto(cyc.as_uri() + "#arch&fail=service:cart")
    pg.reload()
    assert "On a cycle with it (it depends on them too): frontend." in pg.inner_text("#failbar")
    pg.goto(out.as_uri())


def sets_of(panel):
    heads = ["Predicted and confirmed", "Predicted, not affected", "Affected, not predicted", "Predicted, not testable", "Not reached"]
    cuts = [panel.index(h) for h in heads] + [len(panel)]
    assert cuts == sorted(cuts)
    return {h: panel[cuts[i] + len(h):cuts[i + 1]].split("\nroutes")[0] for i, h in enumerate(heads)}


def test_the_four_sets_of_the_panel_hold_the_right_steps_and_counts(fpage):
    pg, errors, data, out = fpage
    fresh(pg, out)
    click(pg, '#view-arch .comp[data-comp="service:frontend"]')
    got = list(sets_of(pg.inner_text("#panel-arch")).values())
    assert got[0].startswith(" — 1 steps, 1 routes") and "Open cart" in got[0]
    assert got[1].startswith(" — 2 steps, 2 routes") and "Place order" in got[1] and "Open B" in got[1] and "Open cart" not in got[1]
    assert got[2].startswith(" — 0 steps, 0 routes")
    assert got[3].startswith(" — 3 steps, 3 routes") and "Open A" in got[3] and "Place order" not in got[3] and "Open B" not in got[3]
    assert got[4].startswith(" — 0 steps")


def test_the_bar_repeats_the_tested_line_of_the_failed_component(fpage):
    pg, errors, data, out = fpage
    fresh(pg, out)
    simulate(pg, "service:cart")
    assert "Tested on 2026-12-10 (cart stopped), steps: 1 broken, 1 degraded, 0 not affected." in pg.inner_text("#failbar")
    simulate(pg, "service:ad")
    assert "Tested on" not in pg.inner_text("#failbar")


def test_a_step_that_never_ran_because_an_earlier_step_broke_is_listed_apart_and_does_not_confirm_a_prediction():
    data = synthetic()
    pred = cascade.predict(data, [], "service:x")                                          # every step can break
    x = {"component": "service:x", "name": "x", "dates": ["d"], "kind": "stopped",
         "states": {"s0": "broken", "s1": "not_reached", "s2": "not_reached", "s3": "no_change"}}
    c = cascade.compare(data, pred, x)
    assert c["steps"]["confirmed"] == ["s0"] and c["steps"]["not_reached"] == ["s1", "s2"] and c["steps"]["not_affected"] == ["s3"]
    assert c["routes"]["confirmed"] == ["r0"] and c["routes"]["not_testable"] == ["r1"] and c["routes"]["not_affected"] == ["r2"]
    y = {**x, "component": "service:y", "name": "y"}
    other = cascade.compare(data, cascade.predict(data, [], "service:y"), y)                # nothing predicted: not_reached is no gap either
    assert other["steps"]["not_reached"] == ["s1", "s2"] and other["steps"]["not_predicted"] == ["s0"]
    assert "not reached" in cascade.tested_line(c)


def test_a_route_with_a_step_that_never_ran_is_judged_by_the_steps_that_did():
    data = {"steps": [{"id": "s0", "status": "observed", "components": {"service:x"}}, {"id": "s1", "status": "observed", "components": {"service:x"}}],
            "routes": [{"id": "r0", "steps": ["s0", "s1"]}], "critical": {}}
    x = {"component": "service:x", "name": "x", "dates": ["d"], "kind": "stopped", "states": {"s0": "no_change", "s1": "not_reached"}}
    c = cascade.compare(data, cascade.predict(data, [], "service:x"), x)
    assert c["routes"]["not_affected"] == ["r0"] and c["routes"]["not_testable"] == []          # the step that never ran says nothing


def test_the_panel_lists_the_steps_that_never_ran_apart_from_the_ones_the_test_could_not_judge(fpage, tmp_path):
    pg, errors, data, out = fpage
    html = out.read_text(encoding="utf-8")
    m = re.search(r'<script id="data" type="application/json">(.*?)</script>', html, re.S)
    d = json.loads(m.group(1))
    c = d["compare"]["service:cart"][0]
    c["steps"]["not_reached"], c["steps"]["not_testable"] = ["s2"], ["s3"]
    patched = tmp_path / "nr.html"
    patched.write_text(html.replace(m.group(1), json.dumps(d, sort_keys=True)), encoding="utf-8")
    pg.goto(patched.as_uri())
    pg.click(".tab[data-tab=arch]")
    click(pg, '#view-arch .comp[data-comp="service:cart"]')
    got = sets_of(pg.inner_text("#panel-arch"))
    assert got["Predicted, not testable"].startswith(" — 1 steps") and "Open B" in got["Predicted, not testable"] and "Open A" not in got["Predicted, not testable"]
    assert got["Not reached"].startswith(" — 1 steps") and "Open A" in got["Not reached"] and "Open B" not in got["Not reached"]
    pg.goto(out.as_uri())


def test_the_failed_box_is_scrolled_into_view_when_the_map_is_wider_than_the_window(fpage):
    pg, errors, data, out = fpage
    pg.set_viewport_size({"width": 950, "height": 900})
    try:
        fresh(pg, out)
        simulate(pg, "db:postgresql@pg:5432")
        inside = pg.evaluate("""() => {
          const b = document.querySelector('#view-arch .comp.failed rect.b').getBoundingClientRect(), s = document.querySelector('#view-arch .scroll').getBoundingClientRect();
          return [b.left >= s.left - 1, b.right <= s.right + 1, document.querySelector('#view-arch .scroll').scrollLeft];
        }""")
        assert inside[0] and inside[1] and inside[2] > 0
        pg.goto(out.as_uri())
        pg.goto(out.as_uri() + "#routes&fail=db:postgresql@pg:5432")                # opened on Routes: Architecture is hidden, nothing can be scrolled yet
        pg.reload()
        assert pg.evaluate("() => document.querySelector('#view-arch .scroll').scrollLeft") == 0
        pg.click(".tab[data-tab=arch]")
        assert pg.evaluate("() => document.querySelector('#view-arch .scroll').scrollLeft") > 0
    finally:
        pg.set_viewport_size({"width": 1500, "height": 900})


# ----------------------------------------------------------------------------------------------- "via page data" and the path
def paged():
    """Two steps on the page /p: s0 records the page's own call GET /api/recs, whose footprint holds the database; s1
    records nothing; s2 is on another page; s3 on /p made no backend request."""
    recs = {"service:front", "service:cat", "service:rec", "db:pg"}
    steps = [
        {"id": "s0", "page": "/p", "status": "observed", "components": set(recs), "page_calls": ["GET /api/recs"], "split": {"GET /api/recs": recs}},
        {"id": "s1", "page": "/p", "status": "observed", "components": {"service:front"}, "page_calls": [], "split": None},
        {"id": "s2", "page": "/q", "status": "observed", "components": {"service:front"}, "page_calls": [], "split": None},
        {"id": "s3", "page": "/p", "status": "no_requests", "components": set(), "page_calls": [], "split": None},
        {"id": "s4", "page": "/p", "status": "untraced", "components": set(), "page_calls": [], "split": None},
        {"id": "s5", "page": "/q", "status": "observed", "components": {"service:front", "service:cat", "db:pg"}, "page_calls": [],
         "split": {"GET /api/products/{id}": {"service:front", "service:cat", "db:pg"}, "GET /api/data": {"service:front", "service:ad"}}},
    ]
    routes = [{"id": "r0", "steps": ["s1"]}, {"id": "r1", "steps": ["s2"]}, {"id": "r2", "steps": ["s3", "s4"]}]
    return {"steps": steps, "routes": routes, "critical": {"every": ["service:front"]}}


PAGE_EDGES = [e("front", "cat"), e("cat", "db:pg", STORE), e("front", "rec"), e("rec", "cat"), e("rec", "db:pg", STORE)]


def test_a_step_can_break_via_page_data_when_a_call_its_page_recorded_leads_to_the_failed_component():
    data = paged()
    pages = cascade.page_data(data)
    assert pages == {"/p": {"GET /api/recs": {"service:front", "service:cat", "service:rec", "db:pg"}}}
    got = {s["id"]: cascade.step_state(s, "db:pg", pages) for s in data["steps"]}
    assert got == {"s0": "can", "s1": "page", "s2": "absent", "s3": "none", "s4": "page", "s5": "can"}
    assert cascade.step_state(data["steps"][1], "db:pg") == "absent"                         # without the page data it is not marked


def test_a_step_that_made_no_backend_request_is_not_marked_via_page_data_even_on_a_page_that_has_some():
    data = paged()
    assert cascade.step_state(data["steps"][3], "db:pg", cascade.page_data(data)) == "none"


def test_the_page_data_of_another_page_does_not_count():
    data = paged()
    assert cascade.step_state(data["steps"][2], "db:pg", cascade.page_data(data)) == "absent"
    assert cascade.page_data({"steps": [{"id": "x", "page": "/p", "page_calls": ["GET /a"], "split": {}}]}) == {}      # a call with no footprint says nothing


def test_the_chain_follows_the_real_request_path_of_each_call_and_leaves_out_what_every_page_uses():
    data = paged()
    p = cascade.predict(data, PAGE_EDGES, "db:pg")
    assert p["step_chain"]["s0"] == "via rec → pg (GET /api/recs)."
    assert p["step_chain"]["s5"] == "via cat → pg (GET /api/products/{id})."                     # only the call that holds the database; front is "every page"
    assert p["step_chain"]["s1"] == "via page data: rec → pg (GET /api/recs)." == p["step_chain"]["s4"]
    assert "s2" not in p["step_chain"] and "s3" not in p["step_chain"]


def test_a_step_without_a_per_call_footprint_gets_the_path_through_its_whole_footprint():
    data = {"steps": [{"id": "s0", "page": "/p", "status": "observed", "components": {"service:front", "service:cat", "db:pg"}, "page_calls": [], "split": None}],
            "routes": [{"id": "r0", "steps": ["s0"]}], "critical": {"every": ["service:front"]}}
    assert cascade.predict(data, PAGE_EDGES, "db:pg")["step_chain"] == {"s0": "via cat → pg."}


def test_the_findings_count_the_page_steps_apart_and_a_route_counts_them_as_able_to_break():
    p = cascade.predict(paged(), PAGE_EDGES, "db:pg")
    assert p["counts"] == {"services": 3, "steps": 4, "page": 2, "routes": 2}
    assert p["find"] == "If pg fails: 3 services, 4 steps (2 via page data), 2 routes can be affected."
    assert p["routes"] == {"r0": ["can", 1, 1, 0, 1], "r1": ["none", 0, 1, 0, 0], "r2": ["can", 1, 2, 0, 1]}


# ----------------------------------------------------------------------------------------------- the review: nothing by default, the test only with its component
def _step_classes(pg):
    return dict(pg.eval_on_selector_all("#view-routes .step", "els => els.map(e => [e.getAttribute('data-step'), e.getAttribute('class')])"))


def test_the_map_opens_with_no_failure_and_no_fault_colour_anywhere(fpage):
    pg, errors, data, out = fpage
    fresh(pg, out)
    assert pg.evaluate("() => document.getElementById('failbar').className") == ""
    assert not any(re.search(r"\bf-|\bp-", k) for k in _step_classes(pg).values())
    assert pg.eval_on_selector_all("#view-routes .cons", "els => els.map(e => e.textContent).filter(Boolean)") == []
    assert pg.eval_on_selector_all("#view-routes .fx, #view-routes .pw", "els => els.length") == 0
    assert pg.eval_on_selector_all("#view-arch .comp", "els => els.filter(e => /tested|pr|failed|dim/.test(e.getAttribute('class'))).length") == 0
    assert pg.eval_on_selector_all("#view-arch text.fault", "els => els.length") == 0
    assert "Fault tests exist for: cart, frontend" in pg.inner_text(".findings")
    assert errors == []


def test_the_fault_test_shows_only_with_the_component_it_tested(fpage):
    pg, errors, data, out = fpage
    fresh(pg, out)
    simulate(pg, "service:cart")
    pg.click(".tab[data-tab=routes]")
    x = data["experiments"][0] if data["experiments"][0]["component"] == "service:cart" else data["experiments"][1]
    coloured = {sid for sid, k in _step_classes(pg).items() if re.search(r"\bf-", k)}
    changed = {sid for sid, st in x["states"].items() if st in ("broken", "degraded", "backend_only", "consistent", "not_reached")}
    assert coloured and coloured == changed
    notes = pg.eval_on_selector_all("#view-routes .pe", "els => els.map(e => e.textContent)")
    assert notes and all(n.startswith("test: ") for n in notes)
    assert any("predicted and confirmed" in n or "affected, not predicted" in n for n in notes)
    rp = " ".join(pg.eval_on_selector_all("#view-routes .rp", "els => els.map(e => e.textContent)"))
    assert "test: " in rp
    assert "predicted and confirmed" in pg.inner_text("#failbar") and "the five sets, with names" in pg.inner_text("#failbar")
    simulate(pg, "service:ad")                                                              # no test of ad: the colours of cart are gone
    pg.click(".tab[data-tab=routes]")
    assert not any(re.search(r"\bf-", k) for k in _step_classes(pg).values())
    assert pg.eval_on_selector_all("#view-routes .pe", "els => els.length") == 0
    click(pg, "#clearfail")
    assert not any(re.search(r"\bf-|\bp-", k) for k in _step_classes(pg).values())
    assert errors == []


def test_a_selected_route_or_step_does_not_bring_back_a_test_colour(fpage):
    pg, errors, data, out = fpage
    fresh(pg, out)
    pg.click(".tab[data-tab=routes]")
    click(pg, '#view-routes .route[data-route="r8"] .rt')
    assert not any(re.search(r"\bf-", k) for k in _step_classes(pg).values())
    assert "Fault test" not in pg.inner_text("#panel-routes")
    simulate(pg, "service:cart")
    pg.click(".tab[data-tab=routes]")
    if "The test:" not in pg.inner_text("#panel-routes"):
        click(pg, '#view-routes .route[data-route="r8"] .rt')
    assert "The test:" in pg.inner_text("#panel-routes")
    assert any(re.search(r"\bf-", k) for k in _step_classes(pg).values())                   # the overlay survives selecting and clearing a selection
    click(pg, '#view-routes .route[data-route="r8"] .rt')
    assert any(re.search(r"\bf-", k) for k in _step_classes(pg).values())


def test_calm_findings_drop_the_fault_sentences_and_name_what_was_tested():
    data = {"experiments": [{"component": "service:cart"}, {"component": "db:pg"}]}
    items = ["Fault test, 2026-12-10: x", "No fault test was run.", "Most affected by fault tests: a (1 test changed it).", "keep me",
             "Every step with backend data touches: a, b. Fault-tested: a (below). Not tested: b. Only a fault test shows what breaks without them.",
             "Every step with backend data touches: a. None of them was fault-tested. Only a fault test shows what breaks without them."]
    got = map_views.calm_findings(data, items)
    assert got[0] == "keep me" and got[1] == "Every step with backend data touches: a, b." and got[2] == "Every step with backend data touches: a."
    assert got[3].startswith("Fault tests exist for: cart, pg.") and len(got) == 4
    assert map_views.calm_findings({"experiments": []}, ["No fault test was run.", "x"]) == ["x"]


def test_the_step_panel_repeats_the_test_of_the_simulated_component_with_its_set(fpage):
    pg, errors, data, out = fpage
    fresh(pg, out)
    simulate(pg, "service:cart")
    pg.click(".tab[data-tab=routes]")
    x = next(e for e in data["experiments"] if e["component"] == "service:cart")
    sid = next(s for s, st in x["states"].items() if st == "broken")
    click(pg, f'#view-routes .step[data-step="{sid}"]')
    panel = pg.inner_text("#panel-routes")
    assert "The test: broke — " in panel and ("predicted and confirmed" in panel or "affected, not predicted" in panel)
    assert any(re.search(r"\bf-broken\b", k) for k in _step_classes(pg).values())           # selecting a step leaves the overlay


def test_a_step_that_can_break_via_page_data_is_drawn_dotted_and_says_so_with_its_chain(fpage, tmp_path):
    pg, errors, data, out = fpage
    d = page_data(out.read_text(encoding="utf-8"))
    pgid = "db:postgresql@pg:5432"
    sid = next(s for s, c in d["cascade"][pgid]["steps"].items() if c == "absent")
    rid = next(r for r, v in d["cascade"][pgid]["routes"].items() if v[0] == "none")
    d["cascade"][pgid]["steps"][sid] = "page"
    d["cascade"][pgid]["step_chain"][sid] = "via page data: rec → pg (GET /api/recs)."
    d["cascade"][pgid]["routes"][rid] = ["can", 1, 1, 0, 1]
    html = re.sub(r'(<script id="data" type="application/json">).*?(</script>)', lambda m: m.group(1) + json.dumps(d).replace("</", "<\\/") + m.group(2),
                  out.read_text(encoding="utf-8"), flags=re.S)
    alt = tmp_path / "alt.html"
    alt.write_text(html, encoding="utf-8")
    pg.goto(alt.as_uri())
    pg.evaluate("() => { try { localStorage.clear() } catch (e) {} }")
    pg.goto(alt.as_uri())
    pg.click(".tab[data-tab=arch]")
    simulate(pg, pgid)
    pg.click(".tab[data-tab=routes]")
    step = f'#view-routes .step[data-step="{sid}"]'
    assert "p-page" in pg.get_attribute(step, "class").split()
    assert pg.eval_on_selector(step, "e => getComputedStyle(e).outlineStyle") == "dotted"
    assert pg.inner_text(step + " .pw") == "can break via page data: rec → pg (GET /api/recs)."
    assert "(1 via page data)" in pg.inner_text(f'#view-routes .route[data-route="{rid}"] .rp')
    click(pg, "#clearfail")
    assert "p-page" not in pg.get_attribute(step, "class").split() and pg.eval_on_selector_all(step + " .pw", "els => els.length") == 0
    assert errors == []


def test_a_step_predicted_via_page_data_is_confirmed_when_the_test_broke_it_and_refuted_when_it_did_not():
    data = paged()
    data["experiments"] = []
    pred = cascade.predict(data, PAGE_EDGES, "db:pg")
    x = {"component": "db:pg", "name": "pg", "dates": ["2026-12-20"], "kind": "stopped",
         "states": {"s1": "broken", "s4": "no_change", "s2": "degraded"}}
    c = cascade.compare(data, pred, x)
    assert c["steps"]["confirmed"] == ["s1"] and c["steps"]["not_affected"] == ["s4"] and c["steps"]["not_predicted"] == ["s2"]
    assert c["steps"]["not_testable"] == ["s0", "s5"]


def test_the_prediction_names_the_failed_components_own_dependencies_as_not_affected():
    edges = [e("a", "b"), e("b", "c"), e("b", "db:x", STORE)]
    p = cascade.predict(synthetic(), edges, "service:b")
    assert list(p["levels"]) == ["service:a"] and p["deps"] == ["db:x", "service:c"]
    assert p["explain"] == ("Can be affected: those who call b, directly or through others. b's own dependencies (x, c) are not affected: "
                            "b depends on them, not the other way round.")
    leaf = cascade.predict(synthetic(), [e("a", "b")], "service:b")
    assert leaf["deps"] == [] and leaf["explain"] == "Can be affected: those who call b, directly or through others."
    cyc = cascade.predict(synthetic(), [e("a", "b"), e("b", "a")], "service:b")
    assert cyc["deps"] == []                                                      # a depends on b and b on a: a can be affected


def test_the_failure_panel_says_who_can_be_affected_and_marks_the_dependencies_not_affected(fpage):
    pg, errors, data, out = fpage
    fresh(pg, out)
    simulate(pg, "service:frontend")
    p = [x for x in [page_data(out.read_text(encoding="utf-8"))["cascade"]["service:frontend"]]][0]
    assert p["deps"]
    bar = pg.inner_text("#failbar")
    assert "Can be affected: those who call frontend, directly or through others." in bar and "are not affected" in bar
    tags = pg.eval_on_selector_all("#view-arch text.ptag.nd", "els => els.map(e => e.textContent)")
    assert tags and set(tags) == {"frontend depends on it — not affected"}
    boxes = pg.eval_on_selector_all("#view-arch .comp.pn", "els => els.map(e => e.getAttribute('data-comp'))")
    assert sorted(boxes) == p["deps"] and not set(boxes) & set(p["levels"])
    click(pg, "#clearfail")
    assert pg.eval_on_selector_all("#view-arch .comp.pn, #view-arch .ptag", "els => els.length") == 0
