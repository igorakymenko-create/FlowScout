"""Step 2a of the integration plan: the route builder lives in `routes.py`, not in the map, and steps, routes and flows
have keys.

The refactor must change nothing the map says: the goldens in tests/golden/step2a were written by the code of `main`
before the move (nine builds: with and without a heat file, a scenario, two runs, two kinds of run together) and the
only difference allowed is the new `key` on each step and route. The keys are pure functions of what a step, a route
and a flow ARE, not of where they sit in a list."""
import re
from pathlib import Path

import pytest

from flowscout import flow_map, routes, traffic_sessions
from flowscout.identity import flow_identity
from flowscout.models import Flow, FlowStatus, Risk, Transition
from tests import step2a_cases as cases_mod
from tests import test_flow_map as tf

GOLDEN = Path(__file__).parent / "golden" / "step2a"
NAMES = sorted(cases_mod.inputs())


def without_keys(data: dict) -> dict:
    """The map data as `main` wrote it: the new `key` of each step and route left out (the groups' own `key` stays)."""
    out = dict(data)
    out["steps"] = [{k: v for k, v in s.items() if k != "key"} for s in data["steps"]]
    out["routes"] = [{k: v for k, v in r.items() if k != "key"} for r in data["routes"]]
    return out


# ------------------------------------------------------------------------- nothing the map says has changed
@pytest.mark.parametrize("name", NAMES)
def test_the_map_data_and_its_route_patterns_are_what_main_wrote(name):
    runs, kw = cases_mod.inputs()[name]
    data = flow_map.build(runs, **kw)
    assert cases_mod.dump(without_keys(data)) == (GOLDEN / f"{name}.map.json.golden").read_text(encoding="utf-8"), name
    assert cases_mod.dump(flow_map.route_patterns(data)) == (GOLDEN / f"{name}.patterns.json.golden").read_text(encoding="utf-8"), name


@pytest.mark.parametrize("name", NAMES)
def test_the_traffic_reader_gets_the_same_patterns_without_building_a_map(name):
    runs, kw = cases_mod.inputs()[name]
    expected = flow_map.route_patterns(flow_map.build(runs, **kw))
    runs, kw = cases_mod.inputs()[name]
    assert routes.patterns(runs, **kw) == expected, name


def test_patterns_of_no_run_is_the_maps_error():
    with pytest.raises(routes.MapError):
        routes.patterns([])
    assert flow_map.MapError is routes.MapError and flow_map.load_run is routes.load_run


def test_the_traffic_reader_no_longer_depends_on_a_view_module():
    """It used to call `flow_map.build` for the patterns, so a change of the map could change a traffic file while the
    crawl hash stayed put (the guard of tests/test_crawl_hash.py now lists it, and this says why)."""
    from tests.test_crawl_hash import _closure
    reached = _closure("traffic_sessions")
    assert "routes" in reached and not {"flow_map", "map_views", "map_load", "cascade", "report"} & reached


# -------------------------------------------------------------------------------------------- the keys of steps
def test_a_step_key_is_a_pure_function_of_its_page_and_signature():
    k = routes.step_key("https://app.test/cart", "place-order")
    assert k == routes.step_key("https://app.test/cart", "place-order") and re.fullmatch(r"[0-9a-f]{10}", k)
    assert k != routes.step_key("https://app.test/cart", "add-to-cart")
    assert k != routes.step_key("https://app.test/checkout", "place-order")
    assert routes.step_key("a", "bc") != routes.step_key("ab", "c")                 # the parts are not run together


@pytest.mark.parametrize("name", NAMES)
def test_every_step_and_route_of_a_map_has_a_unique_key_built_from_its_parts(name):
    runs, kw = cases_mod.inputs()[name]
    data = flow_map.build(runs, **kw)
    by_id = {s["id"]: s for s in data["steps"]}
    assert all(re.fullmatch(r"[0-9a-f]{10}", s["key"]) for s in data["steps"])
    assert len({s["key"] for s in data["steps"]}) == len(data["steps"])
    assert len({r["key"] for r in data["routes"]}) == len(data["routes"])
    for r in data["routes"]:
        assert r["key"] == routes.route_key([by_id[sid]["key"] for sid in r["steps"]])


def test_a_route_key_depends_on_the_order_of_its_steps():
    a, b = routes.step_key("/p", "one"), routes.step_key("/p", "two")
    assert routes.route_key([a, b]) != routes.route_key([b, a]) and routes.route_key([a]) != routes.route_key([a, b])


def test_keys_do_not_move_when_a_step_is_added_but_the_map_ids_do():
    before = flow_map.build([("r", tf.routes_run(), "d")])
    run = tf.routes_run()
    extra = tf.make_run([tf.step('Open "Wishlist"', None, [], ids=None, sig="wish")])
    run.flows = extra.flows + run.flows                          # a new first flow: a new step appears before the others
    for i, f in enumerate(run.flows, 1):
        f.id = i
    after = flow_map.build([("r", run, "d")])
    key_of = lambda d: {s["full_label"]: (s["id"], s["key"]) for s in d["steps"]}               # noqa: E731
    b, a = key_of(before), key_of(after)
    moved = [lab for lab in b if b[lab][0] != a[lab][0]]
    assert moved and all(b[lab][1] == a[lab][1] for lab in b), "ids move with the order, keys stay"
    assert {r["key"] for r in before["routes"]} <= {r["key"] for r in after["routes"]}


def test_two_variants_of_a_route_that_differ_only_in_a_back_click_have_one_key():
    data = flow_map.build([("r", tf.routes_run(), "d")])
    assert len(data["routes"]) == len({r["key"] for r in data["routes"]})
    assert all(r["key"] for r in data["routes"])


# -------------------------------------------------------------------------------------------- the key of a flow
def flow(fid, sigs, persona="default", risks=None, end="s2"):
    ts = [Transition(from_fp="s1", to_fp=end, action_label=f"do {s}", action_norm_signature=s,
                     risk=(risks or {}).get(s, Risk.SAFE)) for s in sigs]
    return Flow(id=fid, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=ts, persona=persona)


@pytest.fixture
def states():
    from flowscout.models import StateNode
    return {fp: StateNode(fingerprint=fp, url_pattern=url, raw_url=url, title=fp, candidates=[])
            for fp, url in (("s1", "https://app.test/"), ("s2", "https://app.test/done"))}


def test_a_flow_key_is_its_identity_then_a_hash_of_its_path(states):
    f = flow(1, ["nav-a", "buy"], risks={"buy": Risk.MUTATING})
    key = routes.flow_key(f, states)
    assert re.fullmatch(r"[0-9a-f]{16}\.[0-9a-f]{6}", key) and key.split(".")[0] == flow_identity(f, states)
    assert key == routes.flow_key(flow(99, ["nav-a", "buy"], risks={"buy": Risk.MUTATING}), states)       # not the flow's number


def test_flows_that_share_an_identity_still_have_different_keys(states):
    """The measured collision: the same mutating action on the same end page reached by another path is one identity."""
    risks = {"buy": Risk.MUTATING}
    a, b = flow(1, ["nav-a", "buy"], risks=risks), flow(2, ["nav-b", "buy"], risks=risks)
    assert flow_identity(a, states) == flow_identity(b, states)
    ka, kb = routes.flow_key(a, states), routes.flow_key(b, states)
    assert ka != kb and ka.split(".")[0] == kb.split(".")[0]


def test_the_order_of_the_steps_and_the_persona_are_part_of_the_path_hash(states):
    risks = {"buy": Risk.MUTATING, "pay": Risk.MUTATING}
    ab, ba = flow(1, ["buy", "pay"], risks=risks), flow(2, ["pay", "buy"], risks=risks)
    assert flow_identity(ab, states) == flow_identity(ba, states) and routes.flow_key(ab, states) != routes.flow_key(ba, states)
    admin = flow(3, ["buy", "pay"], persona="admin", risks=risks)
    assert routes.flow_key(ab, states).split(".")[1] != routes.flow_key(admin, states).split(".")[1]
    assert routes.flow_key(ab, states).split(".")[0] != routes.flow_key(admin, states).split(".")[0]


# ------------------------------------------------------------------ one key for one step in the map and in the heat file
def test_a_step_has_the_same_key_in_the_map_and_in_the_heat_rows_that_count_it(tmp_path):
    run = tf.shop_run()
    data = flow_map.build([("r", run, "d")], heat_file=tf.heat_file(tmp_path))
    rows = run.production_heat["steps"]
    assert rows and all(re.fullmatch(r"[0-9a-f]{10}", r["step_key"]) for r in rows)
    by_label = {s["full_label"]: s for s in data["steps"]}
    counted = [s for s in data["steps"] if s["heat"]]
    assert counted
    for s in counted:
        row = next(r for r in rows if r["label"] == s["full_label"])
        assert row["step_key"] == s["key"], s["full_label"]
    assert by_label['Click "Place Order"']["key"] == next(r["step_key"] for r in rows if r["label"] == 'Click "Place Order"')


def test_heat_rows_name_the_step_by_its_page_and_signature_and_are_stable_between_analyses(tmp_path):
    from flowscout import heat
    f = tf.heat_file(tmp_path)
    one = heat.analyze(tf.shop_run(), heat.load_heat_file(f))["steps"]
    two = heat.analyze(tf.shop_run(), heat.load_heat_file(f))["steps"]
    assert [r["step_key"] for r in one] == [r["step_key"] for r in two]
    assert len({r["step_key"] for r in one}) == len(one)
