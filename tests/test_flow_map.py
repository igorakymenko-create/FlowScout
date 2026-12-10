"""`flowscout map` (version 2): which application, where the heat is, what breaks when a component fails, which steps
have no data and why. Every claim of the page is read back from the data model here, not from pixels."""
import json
import re

import pytest

from flowscout import blast, flow_map
from flowscout.cli import main
from tests.test_blast import fp, make_run, step

KAFKA = [{"system": "kafka", "destination": "orders"}]
COMMON = ["frontend", "flagd"]                                       # in every step with a footprint: the entry layer


def with_pairs(footprint, pairs):
    footprint["service_calls"] = [list(p) for p in pairs]
    return footprint


def fixture_run(project="secret-project-1208"):
    """flow 1 Open cart (cart -> redis), 2 Place order (checkout -> kafka, catalog -> postgres), 3-5 Open A/B/C
    (observed, recommendation only), 6 partial, 7 no backend request, 8 requests but no trace, 9 calls not recorded."""
    cart = with_pairs(fp(COMMON + ["cart"], dbs=["redis"], instances=["redis@v:6379"], unaddressed=[]), [("cart", "db:redis@v:6379")])
    order = with_pairs(fp(COMMON + ["checkout", "payment", "product-catalog"], dbs=["postgresql"], instances=["postgresql@pg:5432"],
                          messaging=KAFKA), [("checkout", "queue:kafka:orders"), ("product-catalog", "db:postgresql@pg:5432")])
    rec = with_pairs(fp(COMMON + ["recommendation"], instances=[]), [])
    partial = with_pairs(fp(COMMON + ["ad"], status="partial", instances=[], found=1, total=2), [])
    call = lambda m, p: {"method": m, "path": p, "status": 200, "count": 1}                       # noqa: E731
    flows = [
        [step("Open cart", cart, [call("GET", "/api/cart")], sig="open-cart")],
        [step("Place order", order, [call("POST", "/api/checkout")], sig="place-order")],
        [step("Open A", rec, [call("GET", "/api/recommendations")], sig="a")],
        [step("Open B", rec, [call("GET", "/api/recommendations")], sig="b")],
        [step("Open C", rec, [call("GET", "/api/recommendations")], sig="c")],
        [step("Open shop", partial, [call("GET", "/api/ads")], sig="shop")],
        [step("Click about", None, [], ids=None, sig="about")],
        [step("Click login", None, [call("POST", "/login")], ids=None, sig="login")],
        [step("Click legacy", None, None, ids=None, sig="legacy")],
    ]
    run = make_run(*flows)
    run.project = project
    run.production_heat = {
        "source": "tempo test", "period": {"from": "2026-01-01T00:00:00Z", "to": "2026-01-01T01:00:00Z"}, "sampled": False,
        "steps": [
            {"label": "Place order", "flows": [2], "call": "POST /api/checkout", "count": 40, "confidence": "high", "route": "/api/checkout", "shared_by": 1},
            {"label": "Open cart", "flows": [1], "call": "GET /api/cart", "count": 900, "confidence": "medium", "route": "/api/cart", "shared_by": 1},
            {"label": "Click about", "flows": [7], "call": "GET /about", "count": 5000, "confidence": "high", "route": "/about", "shared_by": 1},
        ],
        "shared_calls": [{"call": "GET /api/recommendations", "count": 152, "route": "/api/recommendations", "shared_by": 3,
                          "steps": ["Open A", "Open B", "Open C"], "flows": [3, 4, 5]}],
    }
    return run


def build(run=None, **kw):
    return flow_map.build([("autonomous crawl", run or fixture_run(), "dirA")], **kw)


def by_label(data):
    return {s["label"]: s for s in data["steps"]}


def comps_on_page(html):
    return set(re.findall(r'<g class="comp [a-z]+" data-comp="([^"]+)"', html)) | set(re.findall(r'class="entry-n" data-comp="([^"]+)"', html))


# ------------------------------------------------------------------------------- components, entry layer
def test_every_component_of_the_footprints_is_on_the_page_and_no_other():
    run = fixture_run()
    expected = set()
    for f in run.flows:
        for t in f.transitions:
            if t.backend_footprint:
                expected |= blast.footprint_components(t.backend_footprint)
    html = flow_map.render(build(run))
    assert comps_on_page(html) == expected
    assert "frontend-web" not in html                                       # browser telemetry is not a component and not drawn


def test_browser_telemetry_is_not_drawn_at_all_and_the_page_says_so():
    run = fixture_run()
    run.flows[0].transitions[0].backend_footprint["client_services"] = ["frontend-web"]
    html = flow_map.render(build(run))
    assert "frontend-web" not in html and "Browser telemetry" in html


def test_components_every_step_with_a_footprint_touches_are_the_entry_layer_without_lines():
    data = build()
    assert data["entry"] == ["service:flagd", "service:frontend"]
    html = flow_map.render(data)
    assert "touched by every observed step" in html
    assert not re.search(r'<path class="edge[^"]*" data-a="s\d+" data-b="service:(frontend|flagd)"', html)


def test_a_run_with_fewer_than_five_steps_with_a_footprint_has_no_entry_layer():
    run = make_run([step("Open cart", with_pairs(fp(COMMON + ["cart"], instances=[]), []), [{"method": "GET", "path": "/c", "status": 200, "count": 1}])])
    assert flow_map.build([("r", run, "d")])["entry"] == []


# ------------------------------------------------------------------------------- pairs
def test_with_pairs_a_step_draws_to_the_service_and_the_service_to_its_store_never_the_step_to_the_store():
    html = flow_map.render(build())
    assert re.search(r'class="edge pair" data-a="service:cart" data-b="db:redis@v:6379"', html)
    assert re.search(r'class="edge pair" data-a="service:product-catalog" data-b="db:postgresql@pg:5432"', html)
    assert not re.search(r'data-a="s\d+" data-b="db:', html) and not re.search(r'data-a="s\d+" data-b="queue:', html)


def test_a_footprint_without_pairs_falls_back_to_dotted_step_to_store_lines_and_says_so():
    run = fixture_run()
    for f in run.flows:
        for t in f.transitions:
            if t.backend_footprint:
                t.backend_footprint.pop("service_calls", None)
    data = build(run)
    html = flow_map.render(data)
    assert re.search(r'class="edge direct" data-a="s\d+" data-b="db:redis@v:6379"', html)
    assert data["pairs"] == [] and "pairs unknown" in html


# ------------------------------------------------------------------------------- heat only where it is true
def test_no_step_that_was_not_observed_carries_heat_not_even_one_the_file_matched():
    data = build()
    s = by_label(data)
    assert s["Click about"]["status"] == "no_requests" and s["Click about"]["heat"] is None            # the file had 5000 for it
    assert all(x["heat"] is None for x in data["steps"] if x["status"] != "observed")
    assert "5000" not in flow_map.render(data)


def test_a_call_several_steps_make_is_not_attributed_to_any_one_step_and_is_listed_once():
    data = build()
    s = by_label(data)
    assert all(s[n]["heat"] is None for n in ("Open A", "Open B", "Open C"))
    assert [e["call"] for e in data["shared_calls"]] == ["GET /api/recommendations"]
    assert data["shared_calls"][0]["count"] == 152 and data["shared_calls"][0]["shared_by"] == 3
    html = flow_map.render(data)
    assert "prod 152" not in html and "shared call, no step match" in html
    assert len(re.findall(r'"call": "GET /api/recommendations"', flow_map._data_json(data, flow_map._layout(data)))) >= 1


def test_the_heat_of_a_step_is_its_count_and_rank_in_text_and_the_ranks_follow_the_counts():
    data = build()
    s = by_label(data)
    assert (s["Open cart"]["heat"]["count"], s["Open cart"]["heat"]["rank"]) == (900, 1)
    assert (s["Place order"]["heat"]["count"], s["Place order"]["heat"]["rank"]) == (40, 2)
    html = flow_map.render(data)
    assert "prod 900 · rank 1" in html and "prod 40 · rank 2" in html


def test_a_step_with_no_step_specific_match_says_no_production_match_not_zero():
    html = flow_map.render(build())
    assert "no production match" in html and not re.search(r"prod 0\b", html)


def test_without_a_heat_file_the_page_says_so_and_draws_no_heat():
    run = fixture_run()
    run.production_heat = None
    html = flow_map.render(build(run))
    assert "no heat file" in html and "prod " not in html.split("</style>")[1].split("<script")[0].replace("production", "")
    assert "darker blue" not in html


def test_the_sort_by_heat_order_puts_the_hottest_first_and_unmatched_last():
    data = build()
    lay = flow_map._layout(data)
    s = by_label(data)
    pos = lay["heat_pos"]
    assert pos[s["Open cart"]["id"]] < pos[s["Place order"]["id"]] < min(pos[s[n]["id"]] for n in ("Open A", "Open shop", "Click about"))


# ------------------------------------------------------------------------------- the kinds of grey
def test_each_kind_of_grey_is_said_in_words_on_the_step():
    data = build()
    s = by_label(data)
    assert [s[n]["status"] for n in ("Open shop", "Click about", "Click login", "Click legacy")] == ["partial", "no_requests", "untraced", "unrecorded"]
    html = flow_map.render(data)
    assert "partial: a request had not finished" in html
    assert "no data — the page may have been loaded earlier (prefetch / cache)" in html
    assert "requests made, not traced" in html and "calls not recorded" in html


def test_a_partial_step_keeps_its_dashed_lines_a_no_data_step_has_none():
    data = build()
    html = flow_map.render(data)
    s = by_label(data)
    assert re.search(r'class="edge partial" data-a="%s" data-b="service:ad"' % s["Open shop"]["id"], html)
    for name in ("Click about", "Click login", "Click legacy"):
        assert not re.search(r'data-a="%s" data-b=' % s[name]["id"], html)


def test_the_header_counts_the_steps_with_no_backend_data():
    data = build()
    assert data["no_backend_data"] == 3 and len(data["steps"]) == 9
    assert "no backend data for 3 of 9 steps" in flow_map.render(data)


# ------------------------------------------------------------------------------- names
def test_the_header_names_the_application_not_the_project_and_the_run_by_what_it_is():
    run = fixture_run()
    for st in run.states.values():
        st.title = "Otel Demo - Home"
    run.states["s2"] = type(run.states["s1"])(fingerprint="s2", url_pattern="https://app.test/cart", raw_url="x", title="Otel Demo - Cart", candidates=[])
    html = flow_map.render(build(run))
    assert "<h1>Otel Demo</h1>" in html and "autonomous crawl" in html
    assert "secret-project-1208" in html and 'title="project: secret-project-1208"' in html               # only as a tooltip


def test_the_name_falls_back_to_the_host_and_an_explicit_name_wins():
    run = fixture_run()
    assert flow_map.app_name([("r", run, "d")]) == "app.test"
    assert flow_map.app_name([("r", run, "d")], explicit="My Shop") == "My Shop"


def test_a_scenario_run_is_labelled_by_its_actions():
    run = fixture_run()
    run.config["handoff"] = {"steps": [{"action": "Add To Cart"}, {"action": "Place Order"}]}
    assert flow_map.default_label(run) == "scenario: Add To Cart → Place Order"
    assert flow_map.default_label(fixture_run()) == "autonomous crawl"


# ------------------------------------------------------------------------------- highlighting
def test_selecting_an_entry_layer_component_dims_every_other_component():
    data = build()
    lit = data["lit"]["service:flagd"]
    assert lit["comps"] == ["service:flagd"]
    assert {c["id"] for c in data["components"]} - set(lit["comps"])                            # something is dimmed
    assert set(lit["steps"]) == {s["id"] for s in data["steps"] if s["components"]}


def test_selecting_a_database_lights_the_services_that_use_it_and_the_steps_behind_them():
    data = build()
    s = by_label(data)
    lit = data["lit"]["db:postgresql@pg:5432"]
    assert lit["comps"] == ["db:postgresql@pg:5432", "service:product-catalog"]
    assert lit["steps"] == [s["Place order"]["id"]]
    assert "service:cart" not in lit["comps"] and s["Open cart"]["id"] not in lit["steps"]


def test_selecting_a_service_lights_its_stores_and_its_steps_and_nothing_else():
    data = build()
    lit = data["lit"]["service:cart"]
    assert lit["comps"] == ["db:redis@v:6379", "service:cart"] and lit["steps"] == [by_label(data)["Open cart"]["id"]]


def test_without_pairs_selecting_a_database_lights_the_steps_that_touch_it_directly():
    run = fixture_run()
    for f in run.flows:
        for t in f.transitions:
            if t.backend_footprint:
                t.backend_footprint.pop("service_calls", None)
    data = build(run)
    assert data["lit"]["db:redis@v:6379"]["steps"] == [by_label(data)["Open cart"]["id"]]


# ------------------------------------------------------------------------------- the panel, verify
def verify_file(tmp_path, component, flows, run="dirA"):
    path = tmp_path / ("verify-" + re.sub(r"[^a-z0-9]", "_", component.lower()) + ".json")
    path.write_text(json.dumps({"format": "flowscout-verify/1", "component": component, "inputs": {"reference": {"run": run}},
                                "summary": {"verdicts": {"confirmed": 1}}, "flows": flows}), encoding="utf-8")
    return path


def test_the_panel_of_a_component_lists_the_hottest_step_first_with_count_rank_and_verdict(tmp_path):
    v = verify_file(tmp_path, "service:payment", [{"flow_id": 2, "verdict": "confirmed", "impact": "broken"}])
    data = build(verifies=[v])
    panel = data["panel"]["service:payment"]
    assert [r["label"] for r in panel["rows"]] == ["Place order"]
    row = panel["rows"][0]
    assert (row["count"], row["rank"], row["verdict"], row["impact"]) == (40, 2, "confirmed", "broken")
    assert panel["verify"]["summary"] == {"confirmed": 1}


def test_a_panel_is_sorted_by_heat_then_the_steps_without_a_match(tmp_path):
    run = fixture_run()
    data = build(run)
    rows = data["panel"]["service:flagd"]["rows"]                        # the entry layer: every step with a footprint
    labels = [r["label"] for r in rows]
    assert labels[:2] == ["Open cart", "Place order"] and set(labels[2:]) == {"Open A", "Open B", "Open C", "Open shop"}
    assert data["panel"]["service:flagd"]["entry"] is True


def test_the_calls_shared_with_other_steps_are_listed_once_on_top_of_the_panel():
    data = build()
    panel = data["panel"]["service:recommendation"]
    assert panel["shared"] == [{"call": "GET /api/recommendations", "count": 152, "used_by": 3}]
    assert len(panel["rows"]) == 3 and all(r["count"] is None for r in panel["rows"])


def test_a_verify_file_of_another_run_is_said_not_drawn(tmp_path):
    data = build(verifies=[verify_file(tmp_path, "service:cart", [{"flow_id": 1, "verdict": "silent", "impact": ""}], run="elsewhere")])
    assert not data["verify"][0]["matched"] and data["panel"]["service:cart"]["verify"] is None
    assert "no run given matches" in flow_map.render(data)


# ------------------------------------------------------------------------------- choice groups, runs
def test_options_of_one_control_on_one_page_are_one_group_listed_in_the_panel():
    run = fixture_run()
    for n, label in ((3, "Select AUD in dropdown"), (4, "Select ISK in dropdown"), (5, "Select ZAR in dropdown")):
        t = run.flows[n - 1].transitions[0]
        t.action_label, t.is_choice = label, True
        t.replay_meta = json.dumps({"tag": "select", "type": "select-option", "selectName": "currency_code"})
    data = build(run)
    assert len(data["groups"]) == 1 and data["groups"][0]["label"] == "Select currency_code (3 options)"
    assert len(data["groups"][0]["members"]) == 3
    html = flow_map.render(data)
    assert "Select currency_code (3 options)" in html


def test_two_runs_on_one_map_merge_the_same_step_and_keep_both():
    a = fixture_run()
    b = make_run([step("Open cart", with_pairs(fp(["payment"], instances=[]), []), [{"method": "GET", "path": "/api/cart", "status": 200, "count": 1}], sig="open-cart")])
    data = flow_map.build([("autonomous crawl", a, "a"), ("scenario", b, "b")])
    cart = [s for s in data["steps"] if s["label"] == "Open cart"]
    assert len(cart) == 1 and {"service:payment", "service:cart"} <= cart[0]["components"] and sorted(cart[0]["flows"]) == ["autonomous crawl", "scenario"]


# ------------------------------------------------------------------------------- bytes, offline, secrets, paths
def test_the_same_input_gives_the_same_bytes():
    a = flow_map.render(build())
    assert a == flow_map.render(build()) and a.encode() == flow_map.render(build()).encode()


def test_the_bytes_do_not_depend_on_the_hash_seed(tmp_path):
    import os, pathlib, subprocess, sys
    d = tmp_path / "run"
    d.mkdir()
    (d / "flows.json").write_text(json.dumps(fixture_run().to_json()), encoding="utf-8")
    root = pathlib.Path(__file__).resolve().parents[1]
    outs = []
    for seed in ("1", "2", "3"):
        out = tmp_path / f"m{seed}.html"
        subprocess.run([sys.executable, "-m", "flowscout.cli", "map", "--run", str(d), "--out", str(out)], check=True, cwd=root,
                       env={**os.environ, "PYTHONHASHSEED": seed}, capture_output=True)
        outs.append(out.read_bytes())
    assert outs[0] == outs[1] == outs[2]


def test_a_panel_with_several_shared_calls_gives_the_same_bytes_in_every_process(tmp_path):
    """Found on the real demo data: a panel lists the calls of a step, which are a set; with ONE shared call per panel
    (the fixture above) the order cannot differ, with several it did, from one process to the next."""
    import os, pathlib, subprocess, sys
    run = fixture_run()
    extra = [("GET /api/currency", 300), ("GET /api/data", 80), ("GET /api/shipping", 40)]
    for flow in run.flows[2:5]:                                    # Open A, B, C
        for c, _ in extra:
            flow.transitions[0].api_calls.append({"method": c.split()[0], "path": c.split()[1], "status": 200, "count": 1})
    for c, n in extra:
        run.production_heat["shared_calls"].append({"call": c, "count": n, "route": c.split()[1], "shared_by": 3,
                                                    "steps": ["Open A", "Open B", "Open C"], "flows": [3, 4, 5]})
    d = tmp_path / "run"
    d.mkdir()
    (d / "flows.json").write_text(json.dumps(run.to_json()), encoding="utf-8")
    root = pathlib.Path(__file__).resolve().parents[1]
    outs = set()
    for seed in ("1", "2", "3", "4", "5", "6"):
        out = tmp_path / f"s{seed}.html"
        subprocess.run([sys.executable, "-m", "flowscout.cli", "map", "--run", str(d), "--out", str(out)], check=True, cwd=root,
                       env={**os.environ, "PYTHONHASHSEED": seed}, capture_output=True)
        outs.add(out.read_bytes())
    assert len(outs) == 1
    panel = flow_map._panel({**build(run)}, "service:recommendation")
    counts = [s["count"] for s in panel["shared"]]
    assert len(counts) == 4 and counts == sorted(counts, reverse=True)       # by count, the busiest first

def test_nothing_is_fetched_no_request_data_query_value_or_local_path_is_on_the_page(tmp_path):
    run = fixture_run()
    t = run.flows[0].transitions[0]
    t.api_calls = [{"method": "POST", "path": "/api/x?token=SECRET123", "status": 200, "request_body": "password=hunter2"}]
    t.action_label = 'Open cart "?session=SECRET456"'
    v = verify_file(tmp_path, "service:cart", [{"flow_id": 1, "verdict": "silent", "impact": ""}], run=str(tmp_path / "dirA"))
    html = flow_map.render(flow_map.build([("autonomous crawl", run, str(tmp_path / "dirA"))], verifies=[v]))
    for banned in ("SECRET123", "hunter2", "request_body", str(tmp_path).replace("\\", "/"), str(tmp_path), "AppData", "C:/Users"):
        assert banned not in html
    assert not re.search(r'(src|href)\s*=|url\(|<link|@import|fetch\(|XMLHttpRequest|import\(', html)
    assert "http://" not in html.replace("http://www.w3.org/2000/svg", "").replace("https://app.test/", "")


def test_a_closing_tag_in_a_name_cannot_leave_the_data_block(tmp_path):
    v = verify_file(tmp_path, "</script><b>", [])
    html = flow_map.render(build(verifies=[v]))
    assert html.count("</script>") == 2                                     # the data block's and the page script's own


def test_the_command_writes_the_page_names_runs_by_label_and_fails_cleanly(tmp_path, capsys):
    d = tmp_path / "run"
    d.mkdir()
    (d / "flows.json").write_text(json.dumps(fixture_run().to_json()), encoding="utf-8")
    out = tmp_path / "map.html"
    main(["map", "--run", f"{d}=my crawl", "--run", str(d), "--run", str(d), "--out", str(out), "--name", "Shop"])
    html = out.read_text(encoding="utf-8")
    assert "<h1>Shop</h1>" in html and "my crawl" in html and "autonomous crawl</td>" in html and "autonomous crawl 2" in html
    assert str(tmp_path) not in html and "no backend data for" in capsys.readouterr().err
    with pytest.raises(SystemExit) as e:
        main(["map", "--run", str(tmp_path / "nope"), "--out", str(out)])
    assert e.value.code == 2


def test_a_heat_row_that_is_not_a_trusted_step_match_gives_no_heat_even_in_an_older_heat_section():
    run = fixture_run()
    run.production_heat["steps"][0]["confidence"] = "shared"          # a heat section written before `shared` existed lists such rows
    run.production_heat["steps"][1]["confidence"] = "low"
    s = by_label(build(run))
    assert s["Place order"]["heat"] is None and s["Open cart"]["heat"] is None


def test_the_pairs_of_a_step_seen_in_two_runs_are_both_kept():
    a = make_run([step("Open cart", with_pairs(fp(["cart"], instances=["redis@v:1"]), [("cart", "db:redis@v:1")]),
                       [{"method": "GET", "path": "/c", "status": 200, "count": 1}], sig="open-cart")])
    b = make_run([step("Open cart", with_pairs(fp(["cart"], instances=["postgresql@p:2"]), [("cart", "db:postgresql@p:2")]),
                       [{"method": "GET", "path": "/c", "status": 200, "count": 1}], sig="open-cart")])
    data = flow_map.build([("a", a, "a"), ("b", b, "b")])
    assert data["pairs"] == [["service:cart", "db:postgresql@p:2"], ["service:cart", "db:redis@v:1"]]


def test_the_sort_by_heat_follows_the_counts_not_the_page_order():
    run = fixture_run()
    run.production_heat["steps"][1]["count"] = 30                      # Open cart is now cooler than Place order
    data = build(run)
    lay = flow_map._layout(data)
    s = by_label(data)
    pos = lay["heat_pos"]
    assert pos[s["Place order"]["id"]] < pos[s["Open cart"]["id"]] < pos[s["Open A"]["id"]]              # by position, not by dict order
    assert len(set(pos.values())) == len(pos)


def test_a_store_used_by_an_entry_layer_service_still_gets_its_line_from_the_entry_block():
    run = fixture_run()
    for f in run.flows:
        t = f.transitions[0]
        if t.action_label == "Open cart":
            t.backend_footprint["service_calls"].append(["frontend", "db:redis@v:6379"])
    html = flow_map.render(build(run))
    assert re.search(r'class="edge pair" data-a="service:frontend" data-b="db:redis@v:6379"', html)


# ------------------------------------------------------------------------------- the page in a real browser
@pytest.fixture(scope="module")
def page(tmp_path_factory):
    sync_api = pytest.importorskip("playwright.sync_api")
    tmp = tmp_path_factory.mktemp("map")
    v = verify_file(tmp, "service:payment", [{"flow_id": 2, "verdict": "confirmed", "impact": "broken"}])
    out = tmp / "map.html"
    run = fixture_run()
    run.production_heat["steps"][1]["count"] = 30                   # Open cart cooler than Place order: the sort must move them
    flow_map.write(out, [("autonomous crawl", run, "dirA")], verifies=[v])
    with sync_api.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch()
        except Exception as exc:                                    # no browser here
            pytest.skip(f"no Chromium: {exc}")
        pg = browser.new_page()
        requests = []
        pg.on("request", lambda r: requests.append(r.url))
        pg.goto(out.as_uri())
        yield pg, requests
        browser.close()


def dimmed(pg, selector):
    return pg.eval_on_selector_all(selector, "els => els.filter(e => e.classList.contains('dim')).map(e => e.getAttribute('data-comp') || e.getAttribute('data-step'))")


def test_in_the_browser_selecting_a_database_dims_the_other_components_and_the_unrelated_steps(page):
    pg, requests = page
    pg.click('.comp[data-comp="db:postgresql@pg:5432"]')
    assert sorted(dimmed(pg, ".comp")) == sorted(["db:redis@v:6379", "queue:kafka:orders", "service:cart", "service:checkout",
                                                 "service:payment", "service:recommendation", "service:ad"])
    assert len(dimmed(pg, ".step")) == 8 and "Place order" in pg.inner_text("#panel")
    pg.click('.comp[data-comp="db:postgresql@pg:5432"]')                                    # a second click clears it
    assert dimmed(pg, ".comp") == [] and dimmed(pg, ".step") == []
    assert [r for r in requests if not r.startswith("file:")] == []                          # nothing left the page


def test_in_the_browser_the_payment_panel_lists_place_order_with_count_rank_and_verdict(page):
    pg, _ = page
    pg.click('.comp[data-comp="service:payment"]')
    text = pg.inner_text("#panel")
    assert "Place order" in text and "40 · rank 1" in text and "confirmed / broken" in text
    assert pg.eval_on_selector('.step[data-step="s1"]', "e => e.classList.contains('v-confirmed')")
    pg.click('.comp[data-comp="service:payment"]')


def test_in_the_browser_an_entry_layer_component_dims_every_other_component(page):
    pg, _ = page
    pg.click('.entry-n[data-comp="service:flagd"]')
    assert "service:cart" in dimmed(pg, ".comp") and "db:redis@v:6379" in dimmed(pg, ".comp")
    assert "Entry layer" in pg.inner_text("#panel")
    pg.click('.entry-n[data-comp="service:flagd"]')


def test_in_the_browser_the_sort_button_reorders_the_steps_by_heat_and_back(page):
    pg, _ = page
    y = lambda sid: pg.eval_on_selector(f'.step[data-step="{sid}"] rect', "e => e.getBoundingClientRect().top")   # noqa: E731
    cart, order = "s0", "s1"
    assert y(cart) < y(order)                                              # the page order: Open cart first
    pg.click("#sortheat")
    assert y(order) < y(cart)                                              # the heat order: Place order (40) before Open cart (30)
    pg.click("#sortheat")
    assert y(cart) < y(order)
