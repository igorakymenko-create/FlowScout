"""The map builds that the step 2a refactor (the route builder moves out of flow_map) must not change. Shared by the
script that wrote the goldens (run on the code of `main`) and by the test that compares them: tests/test_routes.py."""
import json
import tempfile
from pathlib import Path

from flowscout import flow_map
from tests import test_cascade as tc
from tests import test_flow_map as tf


def _jsonable(o):
    if isinstance(o, (set, frozenset)):
        return sorted(o, key=str)
    if isinstance(o, tuple):
        return list(o)
    return str(o)


def _plain(o):
    """Tuple keys of a dict (a flow is (run label, id)) are not JSON: written as text; sets as sorted lists."""
    if isinstance(o, dict):
        return {(k if isinstance(k, str) else repr(k)): _plain(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_plain(v) for v in o]
    if isinstance(o, (set, frozenset)):
        return [_plain(v) for v in sorted(o, key=str)]
    return o


def dump(data) -> str:
    return json.dumps(_plain(data), indent=1, sort_keys=True, default=str, ensure_ascii=False)


def back_click_variants():
    """Home -> Cart icon (opens a panel) -> Cart icon again (back to Home) -> Go to cart, and the same without the back
    click: two sequences of steps, one shown route, so ONE card of two variants."""
    f = lambda: tf.with_pairs(tf.fp(tf.COMMON + ["cart"], dbs=["redis"], instances=["redis@v:6379"]), [("cart", "db:redis@v:6379")])   # noqa: E731
    call = [{"method": "GET", "path": "/api/cart", "status": 200, "count": 1}]

    def icon(frm, to, outcome="ok"):
        t = tf.step('Open "Cart icon"', f(), call, sig="icon")
        t.from_fp, t.to_fp, t.outcome = frm, to, outcome
        return t
    go = lambda: tf.step('Open "Go to Shopping Cart"', f(), call, sig="cart")        # noqa: E731
    run = tf.make_run([icon("s1", "s2"), icon("s2", "s1", "revisit"), go()], [icon("s1", "s2"), go()])
    from flowscout.models import StateNode
    run.states["s2"] = StateNode(fingerprint="s2", url_pattern="https://app.test/", raw_url="https://app.test/", title="h", candidates=[])
    return run


def same_text_other_page():
    """Two routes that read the same in words ("Click Cart icon") but start on two other pages: two steps, two routes."""
    f = lambda: tf.with_pairs(tf.fp(tf.COMMON + ["cart"], dbs=["redis"], instances=["redis@v:6379"]), [("cart", "db:redis@v:6379")])   # noqa: E731
    call = [{"method": "GET", "path": "/api/cart", "status": 200, "count": 1}]
    a, b = tf.step('Open "Cart icon"', f(), call, sig="icon"), tf.step('Open "Cart icon"', f(), call, sig="icon")
    a.from_fp, b.from_fp = "s8", "s9"
    run = tf.make_run([a], [b])
    from flowscout.models import StateNode
    for fp, name in (("s8", "a"), ("s9", "b")):
        run.states[fp] = StateNode(fingerprint=fp, url_pattern=f"https://app.test/{name}", raw_url=f"https://app.test/{name}", title=name, candidates=[])
    return run


def inputs():
    """name -> (runs, build keywords). Fresh runs each call (build writes the heat file's analysis into the run)."""
    def tmp(name):                           # one folder per case: each writes its own heat.json
        d = Path(tempfile.mkdtemp()) / name
        d.mkdir()
        return d
    scn = tf.as_scenario(tf.fixture_run(), [{"action": "Open cart"}, {"action": "Place order"}])
    return {
        "fixture": ([("autonomous crawl", tf.fixture_run(), "dirA")], {}),
        "fixture_plain_heat_free": ([("autonomous crawl", _no_heat(tf.fixture_run()), "dirA")], {}),
        "shop_heat_file": ([("r", tf.shop_run(), "d")], {"heat_file": tf.heat_file(tmp("shop"))}),
        "shop_no_file": ([("r", tf.shop_run(), "d")], {}),
        "routes_run": ([("autonomous crawl", tf.routes_run(), "d")], {}),
        "cascade_fixture": ([("r", tc.fixture_run(), "dirA")], {"heat_file": tc.heat_file(tmp("cascade"), sections=tc.WITH_PAIRS)}),
        "scenario": ([("scenario: Open cart", scn, "dirS")], {}),
        "crawl_and_scenario": ([("autonomous crawl", tf.fixture_run(), "dirA"),
                                ("scenario", tf.as_scenario(tf.fixture_run(), [{"action": "Open cart"}]), "dirS")], {}),
        "back_click_variants": ([("autonomous crawl", back_click_variants(), "d")], {}),
        "same_text_other_page": ([("autonomous crawl", same_text_other_page(), "d")], {}),
        "two_crawls_shop": ([("a", tf.shop_run(), "d1"), ("b", tf.routes_run(), "d2")], {"heat_file": tf.heat_file(tmp("two"))}),
    }


def cases():
    """name -> (map data, route patterns of the map)."""
    out = {}
    for name, (runs, kw) in inputs().items():
        data = flow_map.build(runs, **kw)
        out[name] = (data, flow_map.route_patterns(data))
    return out


def _no_heat(run):
    run.production_heat = None
    return run
