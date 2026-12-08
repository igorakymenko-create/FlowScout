"""Links of one shape count once in a state's fingerprint (opt-in), and a
report points at unstable pages even when the option is off. Found on the
OpenTelemetry demo shop: a product page's recommendations changed on every
load, so one page was a new state every time."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout.link_clusters import (
    cluster_options, fingerprint_signatures, link_shape, unstable_link_pages,
)
from flowscout.models import ElementCandidate, Risk, RunResult, StateNode
from flowscout.report import render_html


def _link(href, text=None):
    meta = {"tag": "a", "href": href, "text": text or href}
    return ElementCandidate(signature=f"text:a:{text or href}", norm_signature=text or href, label=text or href,
                            selector=json.dumps(meta), risk=Risk.SAFE, risk_reason="", discovered_via="markup")


def _button(name):
    return ElementCandidate(signature=f"data-test:{name}", norm_signature=name, label=name,
                            selector=json.dumps({"tag": "button", "text": name}), risk=Risk.SAFE,
                            risk_reason="", discovered_via="markup")


ON = {"collapse_link_clusters": True}


@pytest.mark.parametrize("href,shape", [
    ("/product/OLJCESPC7Z", "/product/*"), ("/category/shoes", "/category/*"),
    ("/inventory-item.html?id=4", "/inventory-item.html?id"), ("/a/b/c", "/a/b/*"),
    ("https://shop.example/p/xyz", "shop.example/p/*"),
    ("/about", None), ("/", None), ("", None), ("#top", None), ("mailto:a@b.c", None), ("javascript:void(0)", None)])
def test_link_shape_is_read_from_the_href_alone(href, shape):
    assert link_shape(href) == shape


def test_off_by_default_the_signatures_are_exactly_what_they_were():
    cands = [_link(f"/product/P{i}") for i in range(5)] + [_button("buy")]
    assert fingerprint_signatures(cands, {}) == [c.signature for c in cands]


def test_five_links_of_one_shape_count_once_and_other_actions_stay():
    cands = [_link(f"/product/P{i}") for i in range(5)] + [_button("buy"), _link("/about")]
    sigs = fingerprint_signatures(cands, ON)
    assert sorted(sigs) == sorted(["data-test:buy", "text:a:/about", "link-cluster:/product/*"])


def test_the_candidates_themselves_are_never_changed():
    """Only the fingerprint collapses: a menu of /category/<x> links must
    still be explored one by one."""
    cands = [_link(f"/category/c{i}") for i in range(4)]
    before = [(c.signature, c.selector) for c in cands]
    fingerprint_signatures(cands, ON)
    assert [(c.signature, c.selector) for c in cands] == before and len(cands) == 4


def test_a_page_with_different_recommendations_gets_one_fingerprint():
    from flowscout.fingerprint import state_fingerprint
    a = fingerprint_signatures([_link(f"/product/{x}") for x in "ABCDE"] + [_button("buy")], ON)
    b = fingerprint_signatures([_link(f"/product/{x}") for x in "VWXYZ"] + [_button("buy")], ON)
    assert state_fingerprint("/product/Q", a) == state_fingerprint("/product/Q", b)
    off = (fingerprint_signatures([_link(f"/product/{x}") for x in "ABCDE"], {}),
           fingerprint_signatures([_link(f"/product/{x}") for x in "VWXYZ"], {}))
    assert state_fingerprint("/product/Q", off[0]) != state_fingerprint("/product/Q", off[1])


def test_fewer_links_than_the_minimum_stay_separate_and_the_minimum_is_configurable():
    cands = [_link("/product/A"), _link("/product/B")]
    assert fingerprint_signatures(cands, ON) == [c.signature for c in cands]
    assert fingerprint_signatures(cands, {**ON, "link_cluster_min_size": 2}) == ["link-cluster:/product/*"]


def test_the_same_link_repeated_is_not_a_family():
    cands = [_link("/product/A", f"copy {i}") for i in range(5)]
    assert fingerprint_signatures(cands, ON) == [c.signature for c in cands]


def test_two_shapes_collapse_separately():
    cands = [_link(f"/product/P{i}") for i in range(3)] + [_link(f"/category/C{i}") for i in range(3)]
    assert sorted(fingerprint_signatures(cands, ON)) == ["link-cluster:/category/*", "link-cluster:/product/*"]


@pytest.mark.parametrize("bad", [{"collapse_link_clusters": "yes"}, {"collapse_link_clusters": 1},
                                 {"link_cluster_min_size": 1}, {"link_cluster_min_size": "3"},
                                 {"link_cluster_min_size": True}])
def test_a_bad_setting_is_refused(bad):
    with pytest.raises(ValueError):
        cluster_options(bad)


def test_a_bad_setting_stops_a_crawl_before_a_browser_starts():
    from flowscout.crawler import crawl, run_handoff_scenario
    with pytest.raises(ValueError, match="collapse_link_clusters"):
        crawl({"collapse_link_clusters": "yes"})
    with pytest.raises(ValueError, match="link_cluster_min_size"):
        run_handoff_scenario({"link_cluster_min_size": 0})


def _run_with_variants(extra_config=None, variants=4, extra_difference=None):
    run = RunResult(project="t", start_url="http://x/", config=extra_config or {})
    for i in range(variants):
        cands = [_button("buy")] + [_link(f"/product/R{i}{j}") for j in range(5)]
        if extra_difference:
            cands.append(extra_difference(i))
        run.states[f"fp{i}"] = StateNode(fingerprint=f"fp{i}", url_pattern="http://x/product/P1", raw_url="", title="",
                                         candidates=cands)
    return run


def test_a_page_counted_as_several_states_that_differ_only_in_links_is_reported():
    found = unstable_link_pages(_run_with_variants())
    assert found == [{"url_pattern": "http://x/product/P1", "states": 4, "shapes": ["/product/*"]}]
    html = render_html(_run_with_variants())
    assert "Pages that look unstable" in html and "collapse_link_clusters" in html


def test_it_is_said_nothing_when_the_option_is_already_on_or_the_difference_is_not_links():
    assert "look unstable" not in render_html(_run_with_variants({"collapse_link_clusters": True}))
    assert unstable_link_pages(_run_with_variants(extra_difference=lambda i: _button(f"toast-{i}"))) == []
    assert unstable_link_pages(_run_with_variants(variants=2)) == []       # two states is not a pattern


def test_the_hint_does_not_fire_on_a_site_with_one_state_per_page():
    run = RunResult(project="t", start_url="http://x/", config={})
    for i in range(6):
        run.states[f"fp{i}"] = StateNode(fingerprint=f"fp{i}", url_pattern=f"http://x/page{i}", raw_url="", title="",
                                         candidates=[_link("/product/A"), _link("/product/B"), _link("/product/C")])
    assert unstable_link_pages(run) == []


# --- end to end: a category menu is still walked link by link with the option on -----------------

HOME = ("<!doctype html><title>Home</title><h1>Home</h1>" +
        "".join(f'<a href="/category/{c}">Category {c}</a> ' for c in "abcd")).encode()


@pytest.fixture(scope="module")
def shop():
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright
    try:
        with sync_playwright() as pw:
            pw.chromium.launch().close()
    except Exception:
        pytest.skip("Playwright Chromium is not available")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        loads = [0]

        def do_GET(self):
            if self.path == "/shop":
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b"<!doctype html><title>Shop</title><a href='/product/main#a'>Open A</a> <a href='/product/main#b'>Open B</a> <a href='/product/main#c'>Open C</a>")
                return
            if self.path == "/product/main":
                Handler.loads[0] += 1        # a different set of "recommended" links on every load
                links = "".join(f'<a href="/item/r{Handler.loads[0]}x{j}">Item r{Handler.loads[0]}x{j}</a> ' for j in range(5))
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(f"<!doctype html><title>Product</title><h1>Product</h1>{links}".encode())
                return
            body = HOME if self.path == "/" else (
                f"<!doctype html><title>{self.path}</title><h1>{self.path}</h1><a href='/'>Home</a>").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def test_with_the_option_on_every_category_link_is_still_visited(shop):
    from flowscout.crawler import crawl
    cfg = {"project": "t", "start_url": f"http://{shop}/", "allowed_domains": [shop], "collapse_link_clusters": True,
           "limits": {"max_depth": 2, "max_breadth_per_state": 6, "max_states": 20, "max_flows": 20},
           "semantic_dedup": {"enabled": False}, "record_api_calls": False}
    run = crawl(cfg)
    visited = {s.url_pattern.rsplit("/", 1)[-1] for s in run.states.values() if "/category/" in s.url_pattern}
    assert visited == {"a", "b", "c", "d"}
    home = next(s for s in run.states.values() if s.url_pattern.endswith(f"{shop}/"))
    assert sum(1 for c in home.candidates if "/category/" in json.loads(c.selector).get("href", "")) == 4


def _unstable_config(shop, **extra):
    return {"project": "t", "start_url": f"http://{shop}/shop", "allowed_domains": [shop],
            "limits": {"max_depth": 1, "max_breadth_per_state": 8, "max_states": 40, "max_flows": 40},
            "semantic_dedup": {"enabled": False}, "record_api_calls": False, **extra}


def _product_states(run):
    return [s for s in run.states.values() if s.url_pattern.endswith("/product/main")]


def test_a_page_whose_links_change_on_every_load_is_one_state_with_the_option_and_many_without(shop):
    from flowscout.crawler import crawl
    off = crawl(_unstable_config(shop))
    on = crawl(_unstable_config(shop, collapse_link_clusters=True))
    assert len(_product_states(off)) >= 3
    assert len(_product_states(on)) == 1
    assert "Pages that look unstable" in render_html(off) and "Pages that look unstable" not in render_html(on)


@pytest.mark.parametrize("href", ["//[oops", "http://[x", "http://[::1"])
def test_a_malformed_href_is_not_a_link_shape_and_breaks_nothing(href):
    assert link_shape(href) is None
    cands = [_link(href, "bad")] + [_link(f"/product/P{i}") for i in range(4)]
    assert "link-cluster:/product/*" in fingerprint_signatures(cands, ON)
    run = _run_with_variants(extra_difference=lambda i: _link(href, f"bad{i}"))
    assert unstable_link_pages(run) == []
    render_html(run)                                           # the report is still written


def test_the_hint_names_only_what_the_option_would_actually_merge():
    # differing links of TWO shapes: not one family, not flagged
    run = RunResult(project="t", start_url="http://x/", config={})
    for i in range(4):
        run.states[f"a{i}"] = StateNode(fingerprint=f"a{i}", url_pattern="http://x/p", raw_url="", title="",
                                        candidates=[_link(f"/item/{i}"), _link(f"/tag/{i}")])
    assert unstable_link_pages(run) == []
    # one family, but fewer links per state than link_cluster_min_size: the option would not merge them
    run = RunResult(project="t", start_url="http://x/", config={})
    for i in range(4):
        run.states[f"b{i}"] = StateNode(fingerprint=f"b{i}", url_pattern="http://x/p", raw_url="", title="",
                                        candidates=[_link(f"/item/{i}a"), _link(f"/item/{i}b")])
    assert unstable_link_pages(run) == []
    run.config["link_cluster_min_size"] = 2
    assert len(unstable_link_pages(run)) == 1


# --- exploration order: the later links of a cluster come after the page's other candidates -------

from flowscout.crawler import _order_for      # noqa: E402


def _page(extra_config=None):
    node = StateNode(fingerprint="cart", url_pattern="/cart", raw_url="", title="", candidates=(
        [_link("/", "logo"), _button("empty-cart")]
        + [_link(f"/product/P{i}", f"rec{i}") for i in range(5)]
        + [_link("/continue", "continue"), _button("place-order")]))
    return node, RunResult(project="t", start_url="http://x/", config=extra_config or {})


def _labels(node, idxs):
    return [node.candidates[i].label for i in idxs]


def test_off_by_default_the_order_is_exactly_what_it_was():
    node, run = _page()
    assert _labels(node, _order_for(node, 99, run, set())) == [c.label for c in node.candidates]


def test_with_the_option_the_first_two_links_stay_and_the_rest_wait_for_the_pages_own_actions():
    node, run = _page(ON)
    order = _labels(node, _order_for(node, 99, run, set()))
    assert order == ["logo", "empty-cart", "rec0", "rec1", "continue", "place-order", "rec2", "rec3", "rec4"]


def test_a_breadth_cut_now_keeps_the_primary_action_instead_of_the_fifth_recommendation():
    node, run = _page(ON)
    kept = _labels(node, _order_for(node, 6, run, set()))
    assert "place-order" in kept and "rec4" not in kept and "rec0" in kept
    node, run = _page()
    assert "place-order" not in _labels(node, _order_for(node, 6, run, set()))      # the problem this fixes


def test_nothing_is_dropped_only_reordered_and_the_count_is_configurable():
    node, run = _page(ON)
    assert sorted(_order_for(node, 99, run, set())) == list(range(len(node.candidates)))
    node, run = _page({**ON, "link_cluster_explore_first": 4})
    assert _labels(node, _order_for(node, 99, run, set()))[-1] == "rec4" and \
        _labels(node, _order_for(node, 99, run, set())).index("rec3") < _labels(node, _order_for(node, 99, run, set())).index("place-order")


def test_fewer_links_than_a_cluster_and_links_of_different_shapes_are_not_moved():
    node = StateNode(fingerprint="x", url_pattern="/", raw_url="", title="",
                     candidates=[_link("/product/A", "a"), _link("/product/B", "b"), _button("go")])
    assert _labels(node, _order_for(node, 99, RunResult(project="t", start_url="x", config=ON), set())) == ["a", "b", "go"]
    mixed = StateNode(fingerprint="y", url_pattern="/", raw_url="", title="", candidates=(
        [_link(f"/product/P{i}", f"p{i}") for i in range(2)] + [_link(f"/tag/T{i}", f"t{i}") for i in range(2)] + [_button("go")]))
    assert _labels(mixed, _order_for(mixed, 99, RunResult(project="t", start_url="x", config=ON), set()))[-1] == "go"


def test_the_same_link_repeated_counts_once_when_choosing_the_first_ones():
    node = StateNode(fingerprint="z", url_pattern="/", raw_url="", title="", candidates=[
        _link("/product/A", "a1"), _link("/product/A", "a2"), _link("/product/B", "b"),
        _link("/product/C", "c"), _button("go")])
    order = _labels(node, _order_for(node, 99, RunResult(project="t", start_url="x", config=ON), set()))
    assert order == ["a1", "a2", "b", "go", "c"]          # A twice is still one link: A and B first, C last


@pytest.mark.parametrize("bad", [0, -1, "2", True, 1.5])
def test_a_bad_explore_first_is_refused(bad):
    with pytest.raises(ValueError, match="link_cluster_explore_first"):
        cluster_options({"link_cluster_explore_first": bad})


def test_a_group_smaller_than_the_minimum_is_not_a_cluster_whatever_explore_first_says():
    node = StateNode(fingerprint="m", url_pattern="/", raw_url="", title="", candidates=[
        _link("/product/A", "a"), _link("/product/B", "b"), _button("go")])
    run = RunResult(project="t", start_url="x", config={**ON, "link_cluster_explore_first": 1})
    assert _labels(node, _order_for(node, 99, run, set())) == ["a", "b", "go"]       # 2 links < 3: nothing waits


def test_a_known_dead_end_still_sorts_behind_a_waiting_cluster_link():
    node, run = _page(ON)
    order = _labels(node, _order_for(node, 99, run, {"place-order", "continue"}))
    assert order[-2:] == ["continue", "place-order"] or order[-2:] == ["place-order", "continue"]
    assert order.index("rec4") < order.index("continue")          # revisit history is the stronger signal
