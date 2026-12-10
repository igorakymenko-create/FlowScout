"""`flowscout map` (version 2): which application, where the heat is, what breaks when a component fails, which steps
have no data and why. Every claim of the page is read back from the data model here, not from pixels."""
import json
import re

import pytest

from flowscout import blast, flow_map
from flowscout.cli import main
from tests.test_blast import fp, make_run, step

KAFKA = [{"system": "kafka", "destination": "orders"}]
COMMON = ["frontend", "flagd"]                                       # in every step with a footprint: "used by every page"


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


def test_components_every_observed_step_touches_are_critical_and_drawn_without_lines_from_the_steps():
    data = build()
    assert data["critical"] == {"entry": [], "business": [], "every": ["service:flagd", "service:frontend"]}     # no by_call: one group
    html = flow_map.render(data)
    assert "used by every page" in html and "touched by every observed step" in html and "affects" not in html.split("<svg")[1].split("</svg>")[0]
    assert not re.search(r'<path class="edge[^"]*" data-a="s\d+" data-b="service:(frontend|flagd)"', html)


def test_a_run_with_fewer_than_five_observed_steps_has_no_critical_block():
    run = make_run([step("Open cart", with_pairs(fp(COMMON + ["cart"], instances=[]), []), [{"method": "GET", "path": "/c", "status": 200, "count": 1}])])
    data = flow_map.build([("r", run, "d")])
    assert data["critical"] == {"entry": [], "business": [], "every": []}
    assert "used by every page" not in flow_map.render(data)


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
    assert "prod 152" not in html and "page calls only, no number" in html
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
    assert "this click sent no request to the backend;" in html
    assert "the page was shown from the app&#x27;s cache or without new data" in html
    assert "prefetch" not in html.lower()                                  # the A1 probe found none: the page must not name it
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
    rows = data["panel"]["service:flagd"]["rows"]                        # a critical component: every step with a footprint
    labels = [r["label"] for r in rows]
    assert labels[:2] == ["Open cart", "Place order"] and set(labels[2:]) == {"Open A", "Open B", "Open C", "Open shop"}
    assert data["panel"]["service:flagd"]["critical"] is True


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


def test_in_the_browser_a_critical_component_dims_every_other_component_and_its_panel_says_what_it_is(page):
    pg, _ = page
    pg.click('.entry-n[data-comp="service:flagd"]')
    assert "service:cart" in dimmed(pg, ".comp") and "db:redis@v:6379" in dimmed(pg, ".comp")
    text = pg.inner_text("#panel")
    assert text.splitlines()[1].startswith("touched by all 5 observed steps") and "not tested" in text
    assert "show all 6 steps" in text                                      # the sixth is the partial one: it touches it too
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


# =============================================================================== version 3: critical components and routes
def piece(services, db=False):
    return fp(services, dbs=["postgresql"] if db else [], instances=["postgresql@pg:5432"] if db else [])


def split_run(project="split-project"):
    """6 observed steps, three named calls each (A, B, C). frontend-proxy and frontend are on every piece (18 of 18);
    gateway on A and B (12 of 18: exactly two thirds); search on A and on B in five steps (11 of 18); product-catalog
    and its database on A only (6 of 18). Every one of them is in every step."""
    flows = []
    for n in range(6):
        a = ["frontend-proxy", "frontend", "product-catalog", "gateway", "search"]
        b = ["frontend-proxy", "frontend", "gateway"] + (["search"] if n < 5 else [])
        c = ["frontend-proxy", "frontend"]
        footprint = with_pairs(fp(sorted(set(a + b + c + ["image-provider"])), dbs=["postgresql"], instances=["postgresql@pg:5432"]),
                               [("product-catalog", "db:postgresql@pg:5432")])
        footprint["by_call"] = {"calls": {"GET /api/a": piece(a, True), "GET /api/b": piece(b), "GET /api/c": piece(c)},
                                "unattributed": piece(["image-provider"])}        # the page's own asset requests
        calls = [{"method": "GET", "path": p, "status": 200, "count": 1} for p in ("/api/a", "/api/b", "/api/c")]
        flows.append([step(f"Step {n}", footprint, calls, sig=f"step-{n}")])
    run = make_run(*flows)
    run.project = project
    return run


def test_with_by_call_the_every_page_components_split_at_two_thirds_of_the_named_requests():
    data = flow_map.build([("r", split_run(), "d")])
    assert data["critical"]["entry"] == ["service:frontend", "service:frontend-proxy", "service:gateway"]
    assert data["critical"]["business"] == ["db:postgresql@pg:5432", "service:image-provider", "service:product-catalog", "service:search"]
    assert data["critical"]["every"] == []
    assert data["shares"]["service:gateway"] == [12, 18, 0, 6]           # exactly two thirds of the named requests: entry
    assert data["shares"]["service:search"] == [11, 18, 0, 6]            # just below: business
    assert data["shares"]["service:frontend-proxy"] == [18, 18, 0, 6] and data["shares"]["service:product-catalog"] == [6, 18, 0, 6]
    assert data["shares"]["service:image-provider"] == [0, 18, 6, 6]     # no named request, the page's own requests in every step


def test_a_partial_step_does_not_take_a_component_out_of_the_every_page_set():
    run = split_run()
    partial = run.flows[0].transitions[0]
    partial.backend_footprint = with_pairs(fp(["frontend"], status="partial", instances=[], found=1, total=2), [])        # lacks everything else
    partial.backend_footprint["by_call"] = {"calls": {"GET /api/a": piece(["frontend"])}, "unattributed": piece([])}
    data = flow_map.build([("r", run, "d")])
    assert [s for s in data["steps"] if s["label"] == "Step 0"][0]["status"] == "partial"
    assert data["observed_steps"] == 5 and "service:gateway" in data["critical"]["entry"] and "service:product-catalog" in data["critical"]["business"]


def test_a_database_with_a_high_share_is_still_business_only_a_service_can_be_entry():
    run = split_run()
    for flow in run.flows:                                               # the database on every named request
        for call, p in flow.transitions[0].backend_footprint["by_call"]["calls"].items():
            p["db_systems"], p["db_instances"] = ["postgresql"], ["postgresql@pg:5432"]
    data = flow_map.build([("r", run, "d")])
    assert data["shares"]["db:postgresql@pg:5432"] == [18, 18, 0, 6]
    assert "db:postgresql@pg:5432" in data["critical"]["business"]


def test_a_critical_component_is_drawn_once_and_the_database_is_marked_in_its_column():
    html = flow_map.render(flow_map.build([("r", split_run(), "d")]))
    assert html.count('data-comp="db:postgresql@pg:5432"') == 1          # the box, in the databases column
    assert re.search(r'<g class="comp db crit" data-comp="db:postgresql@pg:5432">', html)
    assert html.count('data-ref="db:postgresql@pg:5432"') == 1           # the block names it, without a second box
    assert "critical: every page needs it" in html
    assert ">page assets</text>" in html and ">0/18</text>" not in html          # image-provider: reached by the page's own requests, not "0 of 18"
    assert html.count('data-comp="service:product-catalog"') == 1        # a critical service: the block row, no box in the column
    assert "entry: every request passes through" in html and "business: every page needs it" in html
    assert not re.search(r'<path class="edge[^"]*" data-a="s\d+" data-b="service:(frontend|product-catalog|gateway)"', html)


def test_the_line_to_a_database_starts_at_the_row_of_its_critical_service():
    html = flow_map.render(flow_map.build([("r", split_run(), "d")]))
    edge = re.search(r'data-a="service:product-catalog" data-b="db:postgresql@pg:5432" d="M(\d+),(\d+(?:\.\d+)?) ', html)
    row = re.search(r'data-comp="service:product-catalog" x="\d+" y="(\d+)"', html)
    assert edge and row and int(edge.group(1)) == flow_map.SVC_X + flow_map.SVC_W and float(edge.group(2)) == int(row.group(1)) - 4


def test_selecting_follows_the_pairs_wherever_the_service_is_drawn():
    data = flow_map.build([("r", split_run(), "d")])
    lit = data["lit"]["db:postgresql@pg:5432"]                           # postgres -> product-catalog, in the critical block
    assert "service:product-catalog" in lit["comps"] and len(lit["steps"]) == 6
    assert "db:postgresql@pg:5432" in data["lit"]["service:product-catalog"]["comps"]
    assert data["lit"]["service:frontend"]["comps"] == ["service:frontend"]          # no store: nothing else lights
    other = build()                                                      # redis -> cart, a service in the column
    assert "service:cart" in other["lit"]["db:redis@v:6379"]["comps"] and "db:redis@v:6379" in other["lit"]["service:cart"]["comps"]


def test_the_panel_of_a_critical_component_has_the_facts_a_person_acts_on():
    data = flow_map.build([("r", split_run(), "d")])
    p = data["panel"]["service:product-catalog"]
    assert p["critical"] and p["tier"] == "business" and p["observed"] == 6 and p["no_data"] == 0 and p["share"] == [6, 18, 0, 6]
    assert p["uses"] == ["db:postgresql@pg:5432"] and p["verify"] is None
    assert p["via"] == [{"call": "GET /api/a", "steps": 6}] and len(p["rows"]) == 6
    q = data["panel"]["db:postgresql@pg:5432"]
    assert q["used_by"] == ["service:product-catalog"] and q["critical"]
    assert data["panel"]["service:frontend"]["tier"] == "entry"


# ------------------------------------------------------------------------------- routes
def routes_run():
    """flow 1: Cart icon -> Go to Shopping Cart; 2: Cart icon (a beginning of both); 3: Cart icon -> Go to Shopping Cart -> Place Order;
    4: /cart (a direct URL) -> Place Order. 1 and 2 end inside 3, so two routes are listed."""
    f = lambda: with_pairs(fp(COMMON + ["cart"], dbs=["redis"], instances=["redis@v:6379"]), [("cart", "db:redis@v:6379")])   # noqa: E731
    call = [{"method": "GET", "path": "/api/cart", "status": 200, "count": 1}]
    icon, cart, order = ('Open "Cart icon"', "icon"), ('Open "Go to Shopping Cart"', "cart"), ('Click "Place Order"', "order")
    direct = step('Open URL directly: "/cart"', f(), call, sig="direct")
    direct.from_fp = "elsewhere"                                         # not a known state: the entry is a direct URL
    run = make_run([step(*icon[:1], f(), call, sig=icon[1]), step(cart[0], f(), call, sig=cart[1])],
                   [step(icon[0], f(), call, sig=icon[1])],
                   [step(icon[0], f(), call, sig=icon[1]), step(cart[0], f(), call, sig=cart[1]), step(order[0], f(), call, sig=order[1])],
                   [direct, step(order[0], f(), call, sig=order[1])])
    return run


def test_a_route_is_its_steps_in_words_and_a_beginning_of_a_longer_route_is_folded_into_it():
    data = flow_map.build([("autonomous crawl", routes_run(), "d")])
    assert [r["text"] for r in data["routes"]] == ["/cart → Place Order", "Home → Cart icon → Go to Shopping Cart → Place Order"]
    long = data["routes"][1]
    assert long["ends_also"] == [{"after": 1, "label": "Cart icon"}, {"after": 2, "label": "Go to Shopping Cart"}]
    assert data["route_counts"] == {"total": 2, "crawler": 2, "scenario": 0, "folded": 2, "blocked_flows": 0}
    assert long["origin"] == "found by the crawler" and len(long["steps"]) == 3


def test_the_flows_of_a_handoff_scenario_are_one_route_in_order():
    run = make_run([step("Click \"Add To Cart\"", fp(COMMON, instances=[]), [{"method": "POST", "path": "/api/cart", "status": 200, "count": 1}], sig="add")],
                   [step("Click \"Place Order\"", fp(COMMON, instances=[]), [{"method": "POST", "path": "/api/checkout", "status": 200, "count": 1}], sig="order")])
    run.config["handoff"] = {"steps": [{"action": "Add To Cart"}, {"action": "Place Order"}]}
    data = flow_map.build([("scenario: Add To Cart → Place Order", run, "d")])
    assert len(data["routes"]) == 1 and data["routes"][0]["kind"] == "scenario"
    assert data["routes"][0]["text"] == "Home → Add To Cart → Place Order" and data["routes"][0]["flows"] == {"scenario: Add To Cart → Place Order": [1, 2]}
    assert data["routes"][0]["origin"] == "from scenario: Add To Cart → Place Order"
    assert data["route_counts"]["scenario"] == 1 and data["route_counts"]["crawler"] == 0
    assert "routes: 1 (0 found by the crawler, 1 from scenarios)" in flow_map.render(data)


def test_the_same_sequence_found_in_two_runs_is_one_route_and_says_where_it_came_from():
    a, b = routes_run(), routes_run()
    data = flow_map.build([("run one", a, "d1"), ("run two", b, "d2")])
    assert len(data["routes"]) == 2 and set(data["routes"][1]["flows"]) == {"run one", "run two"}


def test_the_heat_of_a_route_is_an_upper_bound_the_lowest_count_of_its_trusted_steps():
    run = routes_run()
    run.production_heat = {"source": "t", "period": {}, "sampled": False, "shared_calls": [], "steps": [
        {"label": 'Open "Cart icon"', "flows": [3], "call": "GET /a", "count": 900, "confidence": "medium", "route": "/a", "shared_by": 1},
        {"label": 'Click "Place Order"', "flows": [3, 4], "call": "POST /checkout", "count": 40, "confidence": "high", "route": "/checkout", "shared_by": 1},
        {"label": 'Open "Go to Shopping Cart"', "flows": [3], "call": "GET /c", "count": 5, "confidence": "shared", "route": "/c", "shared_by": 3}]}
    data = flow_map.build([("r", run, "d")])
    long = next(r for r in data["routes"] if r["text"].startswith("Home"))
    assert long["heat"] == {"bound": 40, "via": 'Click "Place Order"', "call": "POST /checkout", "calls": 2, "ranked": True}   # not 900, and the shared 5 is no bound
    html = flow_map.render(data)
    assert "≤ 40 in production" in html and "bounded by Click &quot;Place Order&quot;" in html
    assert [r["heat"] is not None for r in data["routes"]] == [True, True]
    assert data["routes"][0]["heat"]["bound"] >= data["routes"][1]["heat"]["bound"]        # hottest first


def test_routes_with_different_heat_come_hottest_first():
    run = routes_run()
    run.production_heat = {"source": "t", "period": {}, "sampled": False, "shared_calls": [], "steps": [
        {"label": 'Open URL directly: "/cart"', "flows": [4], "call": "GET /cart", "count": 7, "confidence": "high", "route": "/cart", "shared_by": 1},
        {"label": 'Open "Cart icon"', "flows": [3], "call": "GET /a", "count": 900, "confidence": "high", "route": "/a", "shared_by": 1},
        {"label": 'Click "Place Order"', "flows": [3, 4], "call": "POST /checkout", "count": 40, "confidence": "high", "route": "/checkout", "shared_by": 1}]}
    data = flow_map.build([("r", run, "d")])
    assert [(r["text"].split(" → ")[0], r["heat"]["bound"]) for r in data["routes"]] == [("Home", 40), ("/cart", 7)]


def test_a_route_without_a_trusted_step_has_no_heat_and_comes_last():
    run = routes_run()
    run.production_heat = {"source": "t", "period": {}, "sampled": False, "shared_calls": [], "steps": [
        {"label": 'Open URL directly: "/cart"', "flows": [4], "call": "GET /cart", "count": 7, "confidence": "high", "route": "/cart", "shared_by": 1}]}
    data = flow_map.build([("r", run, "d")])
    assert [r["heat"] and r["heat"]["bound"] for r in data["routes"]] == [7, None]
    assert "no production match" in flow_map.render(data)


def test_the_verdict_of_a_verify_file_is_on_the_route_that_has_the_step(tmp_path):
    v = verify_file(tmp_path, "service:cart", [{"flow_id": 3, "verdict": "confirmed", "impact": "broken"}])
    data = flow_map.build([("r", routes_run(), "dirA")], verifies=[v])
    long = next(r for r in data["routes"] if r["text"].startswith("Home"))
    assert long["verify"] == [{"component": "service:cart", "verdict": "confirmed", "impact": "broken"}]
    assert "cart: confirmed / broken" in flow_map.render(data)


def test_the_header_counts_routes_and_the_per_run_table_is_collapsed():
    html = flow_map.render(flow_map.build([("autonomous crawl", routes_run(), "d")]))
    assert "routes: 2 (2 found by the crawler, 0 from scenarios)" in html
    assert re.search(r"<details class=\"runs\"><summary>run details \(1 run\)</summary><table", html)
    head = html.split('<details class="runs">')[0]
    assert "<table" not in head and "flows</td>" not in head


def test_blocked_crawler_flows_are_counted_and_not_drawn():
    from flowscout.models import FlowStatus
    run = routes_run()
    run.flows[1].status = FlowStatus.BLOCKED
    data = flow_map.build([("r", run, "d")])
    assert data["route_counts"]["blocked_flows"] == 1 and "1 crawler flow(s) were blocked and are not drawn" in flow_map.render(data)


def test_a_step_names_how_many_routes_it_is_on_instead_of_raw_flow_numbers():
    data = flow_map.build([("r", routes_run(), "d")])
    order = next(s for s in data["steps"] if s["label"] == 'Click "Place Order"')
    assert order["routes"] == 2
    html = flow_map.render(data)
    assert "on 2 route(s)" in html and "flows: " not in html


# ------------------------------------------------------------------------------- wording and the queue note
def test_the_blind_spot_note_of_a_queue_is_inside_its_block_so_it_dims_with_it():
    html = flow_map.render(build())
    block = re.search(r'<g class="comp queue" data-comp="queue:kafka:orders">.*?</g>', html, re.S)
    assert block and "consumers in separate traces, not in the footprint" in block.group(0)


@pytest.fixture(scope="module")
def routes_page(page, tmp_path_factory):
    """A second page in the browser the `page` fixture already opened (two sync Playwright sessions cannot coexist)."""
    out = tmp_path_factory.mktemp("routes") / "map.html"
    run = routes_run()
    run.production_heat = {"source": "t", "period": {}, "sampled": False, "shared_calls": [], "steps": [
        {"label": 'Click "Place Order"', "flows": [3, 4], "call": "POST /checkout", "count": 40, "confidence": "high", "route": "/checkout", "shared_by": 1}]}
    flow_map.write(out, [("autonomous crawl", run, "dirA")])
    pg = page[0].context.browser.new_page()
    pg.goto(out.as_uri())
    yield pg
    pg.close()


def test_in_the_browser_selecting_a_route_numbers_its_steps_and_dims_the_rest(routes_page):
    pg = routes_page
    long_id = pg.eval_on_selector_all(".route", "els => els.filter(e => e.innerText.startsWith('Home')).map(e => e.getAttribute('data-route'))")[0]
    pg.click(f'.route[data-route="{long_id}"]')
    assert pg.eval_on_selector_all(".num", "els => els.map(e => e.textContent)") == ["1", "2", "3"]
    assert pg.eval_on_selector_all(".num", "els => els.map(e => +e.getAttribute('x'))") == [flow_map.STEP_X - 6] * 3     # in the gutter left of the boxes
    assert "Home → Cart icon → Go to Shopping Cart → Place Order" in pg.inner_text("#panel") and "all calls of POST /checkout, 40" in pg.inner_text("#panel")
    assert "Also ends here" in pg.inner_text("#panel")
    lit_steps = pg.eval_on_selector_all(".step:not(.dim)", "els => els.length")
    assert lit_steps == 3 and pg.eval_on_selector_all(".step.dim", "els => els.length") == 1            # the direct URL step is not on it
    pg.click(f'.route[data-route="{long_id}"]')                                                           # a second click clears it
    assert pg.eval_on_selector_all(".num", "els => els.length") == 0 and pg.eval_on_selector_all(".dim", "els => els.length") == 0


def test_in_the_browser_a_not_lit_queue_dims_together_with_its_note(page):
    pg, _ = page
    pg.click('.comp[data-comp="service:cart"]')
    assert pg.eval_on_selector("text.blind", "e => !!e.closest('.dim')")
    pg.click('.comp[data-comp="service:cart"]')


def test_in_the_browser_the_script_raises_no_error_on_any_component_or_route(page, tmp_path):
    out = tmp_path / "m.html"
    flow_map.write(out, [("autonomous crawl", split_run(), "d")])
    pg = page[0].context.browser.new_page()
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.goto(out.as_uri())
    for sel in ('.entry-n[data-comp="service:image-provider"]', '.entry-n[data-comp="service:gateway"]', '.entry-n[data-ref="db:postgresql@pg:5432"]',
                '.comp[data-comp="db:postgresql@pg:5432"]', '.route'):
        pg.click(sel)
        if "image-provider" in sel:
            assert "no named request" in pg.inner_text("#panel") and "6 of 6 steps" in pg.inner_text("#panel")
        pg.click(sel)
    pg.close()
    assert errors == []


# ------------------------------------------------------------------------------- whose number it is (the heat file)
FILE_ROUTES = [{"method": "GET", "route": "/api/products/[productId]", "count": 1985},
               {"method": "GET", "route": "/api/cart", "count": 4100},
               {"method": "POST", "route": "/api/cart", "count": 1075},
               {"method": "POST", "route": "/api/checkout", "count": 180}]
COMET, SOLAR, ECLIPSE = 'Open "The Comet Book"', 'Open "Solar System Color Imager"', 'Open "Eclipsmart"'


def shop_run():
    """The demo in small: three product opens (one id stays raw, two are folded), a header cart read by every step,
    add to cart, place order, and a step that only reads the cart."""
    f = lambda extra=("catalog",): with_pairs(fp(COMMON + ["cart", *extra], instances=[]), [])        # noqa: E731
    call = lambda m, path: {"method": m, "path": path, "status": 200, "count": 1}                    # noqa: E731
    cart = call("GET", "/api/cart")
    comet = lambda: step(COMET, f(), [call("GET", "/api/products/HQTGWGPNH4"), cart], sig="comet")    # noqa: E731
    solar = step(SOLAR, f(), [call("GET", "/api/products/{id}"), cart], sig="solar")
    eclipse = step(ECLIPSE, f(), [call("GET", "/api/products/{id}"), cart], sig="eclipse")
    add = step('Click "Add To Cart"', f(), [call("POST", "/api/cart"), cart], sig="add")
    order = step('Click "Place Order"', f(()), [call("POST", "/api/checkout"), cart], sig="order")
    look = step('Open "Cart icon"', f(), [cart], sig="icon")
    return make_run([eclipse, comet()], [solar, add, order], [look])


def heat_file(tmp_path, **header):
    doc = {"format": "flowscout-heat/1", "source": "tempo test (shop)", "query": "q", "sampled": False,
           "traffic": "demo load generator", "period": {"from": "2026-12-10T03:20:31Z", "to": "2026-12-10T03:53:00Z"},
           "routes": FILE_ROUTES, **header}
    path = tmp_path / "heat.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def shop(tmp_path, run=None, **header):
    return flow_map.build([("r", run or shop_run(), "d")], heat_file=heat_file(tmp_path, **header))


def test_three_product_opens_carry_the_same_count_of_the_same_call(tmp_path):
    data = shop(tmp_path)
    s = by_label(data)
    assert {(s[n]["heat"]["of"], s[n]["heat"]["count"], s[n]["heat"]["rank"]) for n in (COMET, SOLAR, ECLIPSE)} == {
        ("GET /api/products/[productId]", 1985, 1)}
    assert data["same_count"]["GET /api/products/[productId]"] == 3
    html = flow_map.render(data)
    assert html.count("prod 1985 · rank 1") == 3
    assert "1985 calls of GET /api/products/[productId] in the period" in html
    assert "rank 1 (1 = the most called among steps with production data)" in html
    assert "the same count on 3 steps: the total of that call, not this step" in html


def test_a_step_that_only_reads_the_page_has_no_number_and_the_call_is_counted_once_per_step(tmp_path):
    data = shop(tmp_path)
    s = by_label(data)
    assert s['Open "Cart icon"']["heat"] is None and s['Open "Cart icon"']["page_calls"] == ["GET /api/cart"]
    [entry] = [e for e in data["shared_calls"] if e["call"] == "GET /api/cart"]
    assert entry["shared_by"] == 6 and entry["count"] == 4100
    html = flow_map.render(data)
    assert "page calls only, no number" in html and "prod 4100" not in html


def test_a_route_with_one_distinct_call_is_not_ranked_whatever_its_count(tmp_path):
    data = shop(tmp_path)
    buy, opens, look = data["routes"]                                   # ranked first, whatever the counts
    assert (buy["heat"]["bound"], buy["heat"]["calls"], buy["heat"]["ranked"]) == (180, 3, True)
    assert (opens["heat"]["bound"], opens["heat"]["calls"], opens["heat"]["ranked"]) == (1985, 1, False)   # two opens, ONE count
    assert look["heat"] is None
    assert opens["heat_text"] == ("only one action here has production data: all calls of GET /api/products/[productId], 1985; "
                                  "the route itself was taken at most that often")
    assert buy["heat_text"] == '≤ 180 in production · bounded by Click "Place Order": all calls of POST /api/checkout'
    html = flow_map.render(data)
    assert "≤ 1985" not in html
    assert html.index(flow_map.ROUTE_GROUPS[0]) < html.index(flow_map.ROUTE_GROUPS[1]) < html.index(flow_map.ROUTE_GROUPS[2])
    assert flow_map.LEGEND_ROUTES in html


def test_the_header_says_whose_traffic_the_numbers_are_from_the_heat_file(tmp_path):
    head = lambda h: h.split('<details class="runs">')[0]                                          # noqa: E731
    html = head(flow_map.render(shop(tmp_path)))
    assert "production numbers: demo load generator, 32 min (2026-12-10 03:20–03:53 UTC), sampled: no · source: tempo test (shop)" in html
    assert "excluded" not in html and "earlier rule" not in html
    other = head(flow_map.render(shop(tmp_path, traffic="", sampled=True, period={"from": "2026-01-01T23:00:00Z", "to": "2026-01-02T01:00:00Z"},
                                      excluded_windows=[{"from": "2026-01-01T23:10:00Z", "to": "2026-01-01T23:20:00Z"}])))
    assert ("the heat file does not say whose traffic, period 2026-01-01 23:00 – 2026-01-02 01:00 UTC, sampled: yes" in other
            and "1 window(s) excluded from the count" in other and "load generator" not in other)
    bare = fixture_run()
    bare.production_heat = None
    assert "production numbers: none (no heat file)" in flow_map.render(build(bare))


def test_a_heat_file_given_to_the_map_wins_over_what_the_run_stored_and_an_old_section_is_said(tmp_path):
    run = shop_run()
    run.production_heat = {"source": "old", "period": {}, "sampled": False, "shared_calls": [], "steps": []}
    assert "read by an earlier rule" in flow_map.render(flow_map.build([("r", run, "d")]))
    data = shop(tmp_path, run=run)
    assert by_label(data)[COMET]["heat"]["count"] == 1985 and data["runs"][0]["heat"]["source"] == "tempo test (shop)"


def test_the_map_with_a_heat_file_gives_the_same_bytes(tmp_path):
    assert flow_map.render(shop(tmp_path)).encode() == flow_map.render(shop(tmp_path)).encode()


def test_in_the_browser_the_panel_says_what_a_number_counts(page, tmp_path):
    out = tmp_path / "shop.html"
    flow_map.write(out, [("r", shop_run(), "d")], heat_file=heat_file(tmp_path))
    pg = page[0].context.browser.new_page()
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.goto(out.as_uri())
    pg.click('.comp[data-comp="service:catalog"]')
    text = pg.inner_text("#panel")
    assert "all calls of GET /api/products/[productId] (same on 3 steps)" in text
    assert "Calls of the page" in text and "used by 6 steps, count 4100" in text
    pg.click('.route[data-route="r1"]')
    assert "only one action here has production data" in pg.inner_text("#panel")
    assert "1985 calls of GET /api/products/[productId] · rank 1" in pg.inner_text("#panel")
    assert not errors
    pg.close()


def test_graphql_operations_of_one_route_are_one_count_on_the_map_too(tmp_path):
    gql = lambda op: {"method": "POST", "path": "/graphql", "operation": op, "status": 200, "count": 1}          # noqa: E731
    f = lambda: with_pairs(fp(COMMON, instances=[]), [])                                                         # noqa: E731
    run = make_run([step("Open menu", f(), [gql("menu")], sig="menu")], [step("Open news", f(), [gql("news")], sig="news")])
    data = shop(tmp_path, run=run, routes=[{"method": "POST", "route": "/graphql", "count": 900}])
    assert all(s["heat"] is None and s["page_calls"] == ["POST /graphql"] for s in data["steps"])
    assert [(e["call"], e["shared_by"]) for e in data["shared_calls"]] == [("POST /graphql", 2)]


def test_a_step_whose_own_call_the_file_lacks_is_not_called_a_page_only_step(tmp_path):
    """Found on the demo: a direct product URL also POSTs to a flag service the file has no route for."""
    call = lambda m, path: {"method": m, "path": path, "status": 200, "count": 1}                    # noqa: E731
    f = lambda: with_pairs(fp(COMMON, instances=[]), [])                                             # noqa: E731
    run = make_run([step("Open a product", f(), [call("POST", "/flags/Resolve"), call("GET", "/api/cart")], sig="p")],
                   [step("Open cart", f(), [call("GET", "/api/cart")], sig="c")])
    data = shop(tmp_path, run=run)
    s = by_label(data)
    assert s["Open a product"]["own_unmatched"] == ["POST /flags/Resolve"] and s["Open cart"]["own_unmatched"] == []
    html = flow_map.render(data)
    assert "no number: the traffic file has no route for its own call POST /flags/Resolve" in html
    assert html.count(">page calls only, no number<") == 1 and html.count(">no production match<") == 1
    [entry] = [e for e in data["shared_calls"] if e["call"] == "GET /api/cart"]
    assert entry["shared_by"] == 2 and set(entry["steps"]) == {"Open a product", "Open cart"}
