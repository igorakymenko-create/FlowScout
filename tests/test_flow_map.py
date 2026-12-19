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
    assert "used by every page" in html and "these serve every step; their lines" in html and "affects" not in html.split("<svg")[1].split("</svg>")[0]
    assert not re.search(r'<path class="edge(?! every)[^"]*" data-a="s\d+" data-b="service:(frontend|flagd)"', html)
    assert re.search(r'<path class="edge every" data-a="s\d+" data-b="service:flagd"', html)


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
    assert "called 152 times in" not in html.split("<svg")[1].split("</svg>")[0] and "page reads: no count of its own" in html
    assert len(re.findall(r'"call": "GET /api/recommendations"', flow_map._data_json(data, flow_map._layout(data)))) >= 1


def test_a_step_says_in_words_how_often_it_is_called_and_nothing_is_ranked():
    data = build()
    s = by_label(data)
    assert s["Open cart"]["number"] == "called 900 times in 60 min" and s["Place order"]["number"] == "called 40 times in 60 min"
    html = flow_map.render(data)
    assert ">called 900 times in 60 min</text>" in html and ">called 40 times in 60 min</text>" in html
    assert not re.search(r"\bprod\b|\brank(ed|s)?\b", html, re.I)                        # "production" and "product-catalog" stay


def test_a_step_with_no_number_says_which_kind_of_no_number_it_is_never_zero():
    html = flow_map.render(build())
    assert "page reads: no count of its own" in html and "no production data for its own action" not in html
    assert not re.search(r"called 0 times", html)


def test_without_a_heat_file_the_page_says_so_and_draws_no_heat():
    run = fixture_run()
    run.production_heat = None
    html = flow_map.render(build(run))
    assert "no heat file" in html and "times in" not in html and "loads page data only" not in html
    assert "No production numbers were given" in html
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
    assert "No backend data for 3 of 9 steps" in flow_map.render(data)


# ------------------------------------------------------------------------------- names
def test_the_header_names_the_application_not_the_project_and_the_run_by_what_it_is():
    run = fixture_run()
    for st in run.states.values():
        st.title = "Otel Demo - Home"
    run.states["s2"] = type(run.states["s1"])(fingerprint="s2", url_pattern="https://app.test/cart", raw_url="x", title="Otel Demo - Cart", candidates=[])
    html = flow_map.render(build(run))
    assert "<h1>Otel Demo</h1>" in html and "autonomous crawl" in html
    assert "<td>secret-project-1208</td>" in html                  # the project is a column of the run details, never the title
    assert "secret-project-1208" not in html.split("<h1>")[1].split("</h1>")[0] and "<title>Otel Demo" in html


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
def broke(fid, at=0, impact="broken", cascade=()):
    """A flow of a verify file that changed: the evidence is on step `at` (0-based)."""
    return {"flow_id": fid, "verdict": "confirmed", "impact": impact, "fact": "changed", "cascade_steps": list(cascade),
            "evidence": [{"step": at, "signal": "x", "impact": impact}], "unobserved": []}


def same(fid, verdict="consistent"):
    return {"flow_id": fid, "verdict": verdict, "impact": None, "fact": "unchanged", "cascade_steps": [], "evidence": [], "unobserved": []}


def verify_file(tmp_path, component, flows, run="dirA", kind="errors", date="2026-12-10", name=""):
    path = tmp_path / ("verify-" + re.sub(r"[^a-z0-9]", "_", component.lower()) + name + ".json")
    inputs = {"reference": {"run": run}, "fault_condition": {"kind": kind}, "fault_started_at": date and date + "T10:00:00Z"}
    path.write_text(json.dumps({"format": "flowscout-verify/1", "component": component, "inputs": inputs,
                                "summary": {"verdicts": {"confirmed": 1}}, "flows": flows}), encoding="utf-8")
    return path


def test_the_panel_of_a_component_lists_the_steps_with_their_count_and_what_the_fault_test_did(tmp_path):
    v = verify_file(tmp_path, "service:payment", [broke(2)])
    data = build(verifies=[v])
    panel = data["panel"]["service:payment"]
    assert [r["label"] for r in panel["rows"]] == ["Place order"]
    row = panel["rows"][0]
    assert (row["count"], row["number"], row["states"]) == (40, "called 40 times in 60 min", ["broke"])
    assert panel["tests"] == ["Fault test, 2026-12-10: payment returned errors → Place order broke (1 of 1 replayed flows changed)."]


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
    data = build(verifies=[verify_file(tmp_path, "service:cart", [same(1, "silent")], run="elsewhere")])
    assert not data["verify"][0]["matched"] and data["panel"]["service:cart"]["tests"] == [] and data["experiments"] == []
    assert "no run on this map matches it: not shown" in flow_map.render(data)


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
    v = verify_file(tmp_path, "service:cart", [same(1, "silent")], run=str(tmp_path / "dirA"))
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
    v = verify_file(tmp, "service:payment", [broke(2)])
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
    hidden = pg.eval_on_selector_all(".edge.dim", "els => els.map(e => getComputedStyle(e).display)")
    assert hidden and set(hidden) == {"none"}                                              # unrelated lines are hidden, not dimmed
    pg.click('.comp[data-comp="db:postgresql@pg:5432"]')                                    # a second click clears it
    assert dimmed(pg, ".comp") == [] and dimmed(pg, ".step") == []
    assert [r for r in requests if not r.startswith("file:")] == []                          # nothing left the page


def test_in_the_browser_a_fault_marker_dims_together_with_its_component(page):
    pg, _ = page
    opacity = lambda: pg.eval_on_selector('.fault[data-fault="service:payment"]', "e => getComputedStyle(e).opacity")   # noqa: E731
    assert opacity() == "1"
    pg.click('.comp[data-comp="db:postgresql@pg:5432"]')                      # payment is not behind this database
    assert opacity() == "0.12"
    pg.click('.comp[data-comp="db:postgresql@pg:5432"]')
    assert opacity() == "1"


def test_in_the_browser_the_payment_panel_and_its_step_say_what_the_fault_did(page):
    pg, _ = page
    broken = lambda: pg.eval_on_selector('.step[data-step="s1"]', "e => e.classList.contains('f-broken')")          # noqa: E731
    words = lambda: pg.eval_on_selector('.step[data-step="s1"] text.cons', "e => e.textContent")                    # noqa: E731
    assert broken() and words() == "⚡ payment test: broke"                    # visible with nothing selected
    pg.click('.comp[data-comp="service:payment"]')
    text = pg.inner_text("#panel")
    assert "Place order" in text and "called 40 times in 60 min" in text and "payment returned errors" in text
    assert broken() and words() == "⚡ payment test: broke"
    assert pg.eval_on_selector_all(".fault", "els => els.filter(e => e.closest('.dim')).length") == 0
    pg.click('.comp[data-comp="service:cart"]')                               # another component: not payment's colours
    assert not broken() and words() == "" and pg.eval_on_selector_all(".fault", "els => els.length") == 1
    pg.click('.comp[data-comp="service:cart"]')
    assert broken() and words() == "⚡ payment test: broke"
    assert pg.eval_on_selector_all(".edge.dim", "els => els.length") == 0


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
    assert "entry: on the path of most requests" in html and "business: every page needs it" in html
    assert not re.search(r'<path class="edge(?! every)[^"]*" data-a="s\d+" data-b="service:(frontend|product-catalog|gateway)"', html)


def test_the_line_to_a_database_starts_at_the_row_of_its_critical_service():
    html = flow_map.render(flow_map.build([("r", split_run(), "d")]))
    edge = re.search(r'data-a="service:product-catalog" data-b="db:postgresql@pg:5432" d="M(\d+),(\d+(?:\.\d+)?) ', html)
    row = re.search(r'data-comp="service:product-catalog" x="\d+" y="(\d+)"', html)
    assert edge and row and int(edge.group(1)) == flow_map.SVC_X + flow_map.SVC_W - 4 and float(edge.group(2)) == int(row.group(1)) - 4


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
    assert p["uses"] == ["db:postgresql@pg:5432"] and p["tests"] == []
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
    assert [r["text"] for r in data["routes"]] == ["Home → Click Cart icon → Click Go to Shopping Cart → Click Place Order", "Open page /cart → Click Place Order"]
    long = data["routes"][0]
    assert long["ends_also"] == [{"after": 1, "label": "Click Cart icon"}, {"after": 2, "label": "Click Go to Shopping Cart"}]
    assert data["route_counts"] == {"total": 2, "crawler": 2, "scenario": 0, "folded": 2, "blocked_flows": 0}
    assert long["origin"] == "found by the crawler" and len(long["steps"]) == 3


def test_the_flows_of_a_handoff_scenario_are_one_route_in_order():
    run = make_run([step("Click \"Add To Cart\"", fp(COMMON, instances=[]), [{"method": "POST", "path": "/api/cart", "status": 200, "count": 1}], sig="add")],
                   [step("Click \"Place Order\"", fp(COMMON, instances=[]), [{"method": "POST", "path": "/api/checkout", "status": 200, "count": 1}], sig="order")])
    run.config["handoff"] = {"steps": [{"action": "Add To Cart"}, {"action": "Place Order"}]}
    data = flow_map.build([("scenario: Add To Cart → Place Order", run, "d")])
    assert len(data["routes"]) == 1 and data["routes"][0]["kind"] == "scenario"
    assert data["routes"][0]["text"] == "Home → Click Add To Cart → Click Place Order" and data["routes"][0]["flows"] == {"scenario: Add To Cart → Place Order": [1, 2]}
    assert data["routes"][0]["origin"] == "from scenario: Add To Cart → Place Order"
    assert data["route_counts"]["scenario"] == 1 and data["route_counts"]["crawler"] == 0
    assert "routes: 1 (0 found by the crawler, 1 from scenarios)" in flow_map.render(data)


def test_the_same_sequence_found_in_two_runs_is_one_route_and_says_where_it_came_from():
    a, b = routes_run(), routes_run()
    data = flow_map.build([("run one", a, "d1"), ("run two", b, "d2")])
    assert len(data["routes"]) == 2 and set(data["routes"][1]["flows"]) == {"run one", "run two"}


def trusted(*rows):
    return {"source": "t", "period": {}, "sampled": False, "shared_calls": [], "steps": [
        {"label": label, "flows": flows, "call": call, "count": n, "confidence": "high", "route": call.split()[1], "shared_by": 1}
        for label, flows, call, n in rows]}


def test_a_route_carries_no_number_only_its_actions_do():
    run = routes_run()
    run.production_heat = trusted(('Open "Cart icon"', [3], "GET /a", 900), ('Click "Place Order"', [3, 4], "POST /checkout", 40))
    data = flow_map.build([("r", run, "d")])
    long = next(r for r in data["routes"] if r["text"].startswith("Home"))
    assert long["actions"] == [{"label": "Click Cart icon", "number": "called 900 times in the period"},
                               {"label": "Click Go to Shopping Cart", "number": "page reads: no count of its own"},
                               {"label": "Click Place Order", "number": "called 40 times in the period"}]
    html = flow_map.render(data)
    assert "≤" not in html and "bounded by" not in html and "only one action" not in html
    assert "<li>Click Cart icon — called 900 times in the period</li>" in html
    assert flow_map.ORDER_RULE in html and flow_map.ROUTES_NOTE in html


def test_routes_that_change_something_come_before_the_rest_which_are_alphabetical():
    run = routes_run()
    assert [r["text"][:5] for r in flow_map.build([("r", run, "d")])["routes"]] == ["Home ", "Open "]
    run.production_heat = trusted(('Click "Place Order"', [3], "POST /checkout", 40))       # only on the long route
    run.production_heat["steps"][0]["flows"] = [3]
    data = flow_map.build([("r", run, "d")])
    assert [r["changes"] for r in data["routes"]] == [True, True]                            # the same step is on both
    run.production_heat = trusted(('Open "Cart icon"', [3], "POST /icon", 5))
    data = flow_map.build([("r", run, "d")])
    assert [(r["text"][:5], r["changes"]) for r in data["routes"]] == [("Home ", True), ("Open ", False)]
    run.production_heat = trusted(('Open "Cart icon"', [3], "GET /icon/{id}", 5))           # a read changes nothing
    assert [r["changes"] for r in flow_map.build([("r", run, "d")])["routes"]] == [False, False]


def test_a_route_a_fault_broke_comes_first_and_names_its_step(tmp_path):
    run = routes_run()                                               # flow 4: /cart -> Place Order
    run.production_heat = trusted(('Open "Cart icon"', [3], "POST /icon", 5))
    v = verify_file(tmp_path, "service:cart", [broke(3, at=2)])
    data = flow_map.build([("r", run, "dirA")], verifies=[v])
    first = data["routes"][0]
    assert first["text"].startswith("Home")
    assert first["effects"] == [{"component": "service:cart", "state": "broken", "position": 3,
                                 "text": "Fault test: cart returned errors → step 3 (Click Place Order) broke"}]
    assert '<div class="fx fx-broken">Fault test: cart returned errors → step 3 (Click Place Order) broke</div>' in flow_map.render(data)
    quiet = verify_file(tmp_path, "service:cart", [broke(4, at=1, impact="backend_only")], name="q")
    worse = verify_file(tmp_path, "service:ad", [broke(3, at=0, impact="degraded")])
    data = flow_map.build([("r", run, "dirA")], verifies=[quiet, worse])
    assert [r["effects"][0]["state"] for r in data["routes"]] == ["degraded", "backend_only"]      # degraded before quiet


def test_only_the_step_that_broke_is_coloured_not_the_whole_flow(tmp_path):
    """Found on the demo: a flow of two steps, one broke, and the map painted both."""
    run = routes_run()
    v = verify_file(tmp_path, "service:cart", [broke(4, at=1)])                              # /cart (fine) -> Place Order (broke)
    data = flow_map.build([("r", run, "dirA")], verifies=[v])
    s = by_label(data)
    assert s['Click "Place Order"']["tests"] == [("service:cart", "broken")]
    assert s['Open URL directly: "/cart"']["tests"] == [("service:cart", "no_change")]
    assert s['Open "Cart icon"']["tests"] == []
    html = flow_map.render(data)
    assert html.count('data-f="f-broken"') == 1


def test_the_steps_after_a_failed_one_are_not_reached_and_an_unjudged_flow_says_so(tmp_path):
    v = verify_file(tmp_path, "service:cart", [broke(3, at=0, cascade=[1, 2])])
    s = by_label(flow_map.build([("r", routes_run(), "dirA")], verifies=[v]))
    assert [s[n]["tests"][0][1] for n in ('Open "Cart icon"', 'Open "Go to Shopping Cart"', 'Click "Place Order"')] == [
        "broken", "not_reached", "not_reached"]
    unjudged = {"flow_id": 3, "verdict": "unknown", "fact": "undetermined", "evidence": []}
    data = flow_map.build([("r", routes_run(), "dirA")], verifies=[verify_file(tmp_path, "service:cart", [unjudged], name="u")])
    assert by_label(data)['Click "Place Order"']["tests"] == [("service:cart", "unknown")]
    assert "no change seen (0 of 1 replayed flows changed, 1 could not be judged)" in data["findings"][-1]
    partly = broke(3, at=0)
    partly["unobserved"] = [{"step": 1}]
    s = by_label(flow_map.build([("r", routes_run(), "dirA")], verifies=[verify_file(tmp_path, "service:cart", [partly], name="p")]))
    assert s['Open "Go to Shopping Cart"']["tests"][0][1] == "unknown" and s['Click "Place Order"']["tests"][0][1] == "no_change"


def test_unchanged_is_consistent_only_where_no_change_was_expected(tmp_path):
    v = verify_file(tmp_path, "service:cart", [same(3, "silent"), same(4, "consistent")])
    data = flow_map.build([("r", routes_run(), "dirA")], verifies=[v])
    s = by_label(data)
    assert s['Open "Cart icon"']["tests"][0][1] == "no_change"
    assert s['Open URL directly: "/cart"']["tests"][0][1] == "consistent"
    assert s['Click "Place Order"']["tests"][0][1] == "no_change"                           # the less assertive of the two
    html = flow_map.render(data)
    assert 'data-f="f-' not in html and "Fault test: cart returned errors: no change on this route" in html      # no colour by default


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
    assert "> fault test: returned errors</tspan>" in flow_map.render(data) and ">2026-12-11 (+1)</tspan>" in flow_map.render(data)


def test_the_tested_component_carries_a_marker_with_the_kind_and_date(tmp_path):
    for kind, words in (("stopped", "stopped"), ("errors", "returned errors"), ("", "type not recorded")):
        v = verify_file(tmp_path, "service:cart", [broke(1)], kind=kind, name=kind or "none")
        html = flow_map.render(build(verifies=[v]))
        assert f'<g class="fault" data-fault="service:cart">' in html and f"> fault test: {words}</tspan>" in html and ">2026-12-10</tspan>" in html
    old = verify_file(tmp_path, "service:cart", [broke(1)], kind="", date="", name="old")
    html = flow_map.render(build(verifies=[old]))
    assert "⚡ fault test: type not recorded, date not recorded" in html and ">date not recorded</tspan>" in html and "broken in a test (type not recorded)" in html
    assert "data-fault=" not in flow_map.render(build()) and flow_map.FAULT_NOTE in html.replace("&#x27;", "'")


def test_a_critical_component_is_marked_in_its_block_or_on_its_box(tmp_path):
    flows = [broke(1)]
    data = flow_map.build([("r", split_run(), "dirA")], verifies=[
        verify_file(tmp_path, "service:search", flows), verify_file(tmp_path, "db:postgresql@pg:5432", flows)])
    html = flow_map.render(data)
    assert html.count('<g class="fault"') == 2 and 'data-fault="service:search"' in html and 'data-fault="db:postgresql@pg:5432"' in html


# ------------------------------------------------------------------------------- the findings on top
def test_the_findings_answer_in_words_on_top_of_the_page(tmp_path):
    data = flow_map.build([("r", split_run(), "dirA")],
                          verifies=[verify_file(tmp_path, "service:search", [broke(1, impact="backend_only")], kind="stopped")])
    assert data["findings"] == [
        "No production numbers were given: which action is the most frequent is unknown.",
        "Every step with backend data touches: postgresql@pg:5432, frontend, frontend-proxy, gateway, image-provider, "
        "product-catalog, search. Fault-tested: search (below). Not tested: postgresql@pg:5432, frontend, frontend-proxy, "
        "gateway, image-provider, product-catalog. Only a fault test shows what breaks without them.",
        "Fault test, 2026-12-10: search stopped → Step 0 failed quietly (the page looks the same, the backend did not do its job) "
        "(1 of 1 replayed flows changed)."]
    html = flow_map.render(data)
    assert html.index("Key findings") < html.index('class="routesline"') < html.index("<svg")
    assert "No fault test was run." in flow_map.render(build())
    assert "None of them was fault-tested." in flow_map.render(flow_map.build([("r", split_run(), "d")]))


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
    assert "Home → Click Cart icon → Click Go to Shopping Cart → Click Place Order" in pg.inner_text("#panel")
    assert "Place Order — called 40 times in the period" in pg.inner_text("#panel")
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
    assert {(s[n]["heat"]["of"], s[n]["number"], s[n]["same_api"]) for n in (COMET, SOLAR, ECLIPSE)} == {
        ("GET /api/products/[productId]", "called 1985 times in 32 min", 2)}
    html = flow_map.render(data)
    assert html.count(">called 1985 times in 32 min</text>") == 3 and html.count(">same API as 2 other steps</text>") == 3
    assert "1985 calls of GET /api/products/[productId] in the period of the traffic file" in html
    assert "the same count on 3 steps: the total of that call, not this step" in html
    assert data["findings"][0] == ("Most frequent action among the steps on this map: GET /api/products/[productId], "
                                   "called 1985 times in 32 min, made by 3 steps: Click Eclipsmart, Click The Comet Book, Click Solar System Color Imager.")


def test_a_step_that_only_reads_the_page_has_no_number_and_the_call_is_counted_once_per_step(tmp_path):
    data = shop(tmp_path)
    s = by_label(data)
    assert s['Open "Cart icon"']["heat"] is None and s['Open "Cart icon"']["page_calls"] == ["GET /api/cart"]
    assert s['Open "Cart icon"']["number"] == "page reads: no count of its own" and s['Open "Cart icon"']["same_api"] == 0
    [entry] = [e for e in data["shared_calls"] if e["call"] == "GET /api/cart"]
    assert entry["shared_by"] == 6 and entry["count"] == 4100
    assert "4100 times in 32 min</text>" not in flow_map.render(data)


def test_the_shop_routes_list_actions_with_counts_and_put_the_changes_first(tmp_path):
    data = shop(tmp_path)
    assert [r["changes"] for r in data["routes"]] == [True, False, False]
    buy = data["routes"][0]
    assert [a["number"] for a in buy["actions"]] == ["called 1985 times in 32 min", "called 1075 times in 32 min", "called 180 times in 32 min"]


def test_the_header_says_whose_traffic_the_numbers_are_from_the_heat_file(tmp_path):
    head = lambda h: h.split('<details class="runs">')[0]                                          # noqa: E731
    html = head(flow_map.render(shop(tmp_path)))
    assert "production numbers: demo load generator, 32 min (2026-12-10 03:20–03:53 UTC), sampled: no · source: tempo test (shop)" in html
    assert "no time was excluded (a FlowScout run inside the period would be counted)" in html and "earlier rule" not in html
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
    assert "all calls of GET /api/products/[productId] (same API as 2 other steps)" in text
    assert "Calls of the page" in text and "used by 6 steps, called 4100 times in 32 min" in text
    pg.click('.route[data-route="r0"]')
    assert "called 1075 times in 32 min" in pg.inner_text("#panel")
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
                   [step("Open cart", f(), [call("GET", "/api/cart")], sig="c")],
                   [step("Direct product", f(), [call("POST", "/flags/Resolve"), call("GET", "/api/products/{id}")], sig="d")])
    data = shop(tmp_path, run=run)
    s = by_label(data)
    assert s["Open a product"]["own_unmatched"] == ["POST /flags/Resolve"] and s["Open cart"]["own_unmatched"] == []
    assert s["Open a product"]["number"] == "no production data for its own action"
    assert s["Open cart"]["number"] == "page reads: no count of its own"
    assert s["Direct product"]["number"] == "called 1985 times in 32 min"            # its own call that the file HAS
    assert "no number: the traffic file has no route for its own call POST /flags/Resolve" in flow_map.render(data)
    [entry] = [e for e in data["shared_calls"] if e["call"] == "GET /api/cart"]
    assert entry["shared_by"] == 2 and set(entry["steps"]) == {"Open a product", "Open cart"}


# ------------------------------------------------------------------------------- what the findings leave unsaid
def test_the_most_frequent_action_is_not_guessed_when_no_step_has_a_number_of_its_own(tmp_path):
    run = make_run([step("Open cart", with_pairs(fp(COMMON, instances=[]), []),
                         [{"method": "GET", "path": "/api/cart", "status": 200, "count": 1}], sig="c")])
    data = shop(tmp_path, run=run)
    assert data["findings"][0].startswith("No step on this map has a production number of its own")


def test_two_calls_tied_for_most_frequent_are_both_said(tmp_path):
    data = shop(tmp_path, routes=[{"method": "POST", "route": "/api/cart", "count": 500},
                                  {"method": "POST", "route": "/api/checkout", "count": 500}])
    top = [f for f in data["findings"] if f.startswith("Most frequent")]
    assert len(top) == 2 and "POST /api/cart" in top[0] and "POST /api/checkout" in top[1] and "made by 1 step:" in top[0]


def test_a_step_in_several_experiments_shows_the_worst_and_says_there_are_more(tmp_path):
    a = verify_file(tmp_path, "service:cart", [broke(3, at=0, impact="backend_only")])
    b = verify_file(tmp_path, "service:ad", [broke(3, at=0, impact="degraded")])
    c = verify_file(tmp_path, "service:flagd", [same(3, "silent")])
    data = flow_map.build([("r", routes_run(), "dirA")], verifies=[a, b, c])
    icon = by_label(data)['Open "Cart icon"']
    assert [t[1] for t in icon["tests"]] == ["degraded", "backend_only", "no_change"]
    html = flow_map.render(data)
    assert ">⚡ ad test: degraded (+1 more test)</text>" in html


def test_in_the_browser_selecting_shows_only_that_test_and_green_only_when_selected(page, tmp_path):
    out = tmp_path / "m.html"
    flow_map.write(out, [("r", routes_run(), "dirA")], verifies=[
        verify_file(tmp_path, "service:cart", [broke(3, at=2), same(4, "consistent")])])
    pg = page[0].context.browser.new_page()
    pg.goto(out.as_uri())
    classes = lambda: pg.eval_on_selector_all(".step", "els => els.map(e => (e.getAttribute('class').match(/f-\\S+/)||[''])[0]).sort()")   # noqa: E731
    default = classes()
    assert default == ["", "", "", "f-broken"]
    pg.click('.comp[data-comp="db:redis@v:6379"]')                                   # never tested: no colour of anyone's
    assert classes() == ["", "", "", ""]
    pg.click('.comp[data-comp="db:redis@v:6379"]')
    assert classes() == default
    pg.click('.entry-n[data-comp="service:cart"]' if pg.query_selector('.entry-n[data-comp="service:cart"]')
             else '.comp[data-comp="service:cart"]')
    assert classes() == ["f-broken", "f-consistent", "f-no_change", "f-no_change"]
    direct = pg.eval_on_selector_all(".route", "els => els.filter(e => e.innerText.startsWith('Open page /cart')).map(e => e.getAttribute('data-route'))")[0]
    pg.click(f'.route[data-route="{direct}"]')                                       # this route's own flows only
    assert classes().count("f-consistent") >= 1 and "f-broken" not in classes()
    pg.close()


def test_a_step_with_evidence_of_several_kinds_is_the_worst_of_them(tmp_path):
    flow = broke(3, at=0, impact="backend_only")
    flow["evidence"] += [{"step": 0, "signal": "y", "impact": "broken"}, {"step": 0, "signal": "z", "impact": "degraded"}]
    data = flow_map.build([("r", routes_run(), "dirA")], verifies=[verify_file(tmp_path, "service:cart", [flow])])
    assert by_label(data)['Open "Cart icon"']["tests"] == [("service:cart", "broken")]


def test_the_step_a_route_names_is_counted_across_the_flows_of_a_scenario(tmp_path):
    run = make_run([step('Click "Add"', fp(COMMON, instances=[]), [{"method": "POST", "path": "/a", "status": 200, "count": 1}], sig="add")],
                   [step('Open "Basket"', fp(COMMON, instances=[]), [{"method": "GET", "path": "/b", "status": 200, "count": 1}], sig="b"),
                    step('Click "Order"', fp(COMMON, instances=[]), [{"method": "POST", "path": "/c", "status": 200, "count": 1}], sig="o")])
    run.config["handoff"] = {"steps": [{"action": "Add"}, {"action": "Order"}]}
    v = verify_file(tmp_path, "service:flagd", [same(1), broke(2, at=1)])
    [route] = flow_map.build([("s", run, "dirA")], verifies=[v])["routes"]
    assert route["effects"][0]["position"] == 3 and route["effects"][0]["text"].endswith("step 3 (Click Order) broke")
    assert [route["states"][sid][0] for sid in route["steps"]] == ["consistent", "no_change", "broken"]


def test_a_route_names_the_first_of_its_worst_steps(tmp_path):
    flow = broke(3, at=1)
    flow["evidence"].append({"step": 2, "signal": "y", "impact": "broken"})
    flow["evidence"].append({"step": 0, "signal": "y", "impact": "degraded"})
    data = flow_map.build([("r", routes_run(), "dirA")], verifies=[verify_file(tmp_path, "service:cart", [flow])])
    home = next(r for r in data["routes"] if r["text"].startswith("Home"))
    assert home["effects"][0]["position"] == 2


def test_a_broken_route_comes_before_one_that_only_changes_something_and_its_worst_fault_is_first(tmp_path):
    run = routes_run()
    run.production_heat = trusted(('Open "Cart icon"', [3], "POST /icon", 5))                   # the Home route changes something
    a = verify_file(tmp_path, "service:ad", [broke(4, at=0, impact="degraded")])
    c = verify_file(tmp_path, "service:cart", [broke(4, at=1)])
    data = flow_map.build([("r", run, "dirA")], verifies=[a, c])
    assert [(r["text"][:5], r["changes"], len(r["effects"])) for r in data["routes"]] == [("Open ", False, 2), ("Home ", True, 0)]
    assert [(e["component"], e["state"]) for e in data["routes"][0]["effects"]] == [("service:cart", "broken"), ("service:ad", "degraded")]


def test_a_route_found_in_two_runs_takes_the_worst_of_them(tmp_path):
    one = verify_file(tmp_path, "service:cart", [same(3, "silent")], run="d1", name="1")
    two = verify_file(tmp_path, "service:cart", [broke(3, at=1)], run="d2", name="2")
    data = flow_map.build([("a", routes_run(), "d1"), ("b", routes_run(), "d2")], verifies=[one, two])
    home = next(r for r in data["routes"] if r["text"].startswith("Home"))
    assert [(e["state"], e["position"]) for e in home["effects"]] == [("broken", 2)] and home["quiet"] == []


def test_in_the_browser_component_blocks_do_not_touch_and_a_fault_label_stays_inside_its_block(page, tmp_path):
    out = tmp_path / "m.html"
    flows = [broke(1)]
    flow_map.write(out, [("r", split_run(), "dirA")], verifies=[
        verify_file(tmp_path, "service:search", flows), verify_file(tmp_path, "service:ad", flows, kind="", date=""),
        verify_file(tmp_path, "service:ad", flows, name="2"), verify_file(tmp_path, "db:postgresql@pg:5432", flows)])
    run = fixture_run()
    other = tmp_path / "o.html"
    flow_map.write(other, [("r", run, "dirA")], verifies=[verify_file(tmp_path, "service:cart", flows, name="c"),
                                                          verify_file(tmp_path, "service:payment", flows, name="p")])
    pg = page[0].context.browser.new_page()
    for path in (out, other):
        pg.goto(path.as_uri())
        box = "e => { const b = e.getBBox(); return [b.x, b.y, b.x + b.width, b.y + b.height] }"
        for column in ("service", "db", "queue"):
            rects = sorted(pg.eval_on_selector_all(f".comp.{column} rect", f"els => els.map({box})"), key=lambda r: r[1])
            assert all(b[1] - a[3] >= flow_map.GAP for a, b in zip(rects, rects[1:])), (column, rects)
        for mark in pg.query_selector_all(".fault"):
            r, t = mark.query_selector("rect").evaluate(box), mark.query_selector("text").evaluate(box)
            assert r[0] <= t[0] and t[2] <= r[2] and r[1] <= t[1] and t[3] <= r[3] + 1, (r, t)
            comp = pg.query_selector(f'.comp[data-comp="{mark.get_attribute("data-fault")}"] rect')
            if comp:                                      # a box: the outline is its own edge, so the line is inside the block
                assert comp.evaluate(box) == r
        rows = sorted(pg.eval_on_selector_all(".entry-n", f"els => els.map({box})"), key=lambda r: r[1])
        marks = pg.eval_on_selector_all(".fault rect", f"els => els.map({box})")
        heads = pg.eval_on_selector_all("text.crit-h", f"els => els.map({box})")
        for m in marks:                                                  # an outline holds one row's name and no other's
            if m[0] < flow_map.ENTRY_X or not rows:
                continue
            near = [r for r in rows + heads if r[0] < m[2] and r[2] > m[0] and r[1] < m[3] + 2 and r[3] > m[1] - 2]
            assert len(near) <= 1, (m, near)
    pg.close()


# ------------------------------------------------------------------------------- inputs of the map
OPTIONS = {"service": "frontend", "gateway": "frontend-proxy", "gateway_how": "named (--check-against)", "tolerance": 0.02,
           "settle_s": 120, "allow_idle": False, "pad_s": 5, "kinds": ["services", "databases"], "excluded_windows_given": 0}


def _details(html):
    return html.split('<details class="runs">')[1].split("</details>")[0]


def test_the_run_details_name_each_run_by_kind_project_and_id_and_count_the_steps(tmp_path):
    run = shop_run()
    run.run_id = "abc123def4567890"
    html = flow_map.render(shop(tmp_path, run=run))
    box = _details(html)
    assert "<th>kind</th>" in box and "<th>project</th>" in box and "<th>run id</th>" in box
    assert "<td>autonomous crawl</td>" in box and f"<td>{run.project}</td>" in box and "<td>abc123def4567890</td>" in box
    data = shop(tmp_path, run=run)
    assert f'inputs: 1 run, {len(data["steps"])} steps drawn' in box
    shop_run_ = shop_run()
    shop_run_.run_id = ""
    assert "<td>not recorded</td>" in _details(flow_map.render(shop(tmp_path, run=shop_run_)))


def test_a_handoff_run_is_said_to_be_a_scenario(tmp_path):
    run = shop_run()
    run.config = {**(run.config or {}), "handoff": {"name": "x"}}
    assert "<td>handoff scenario</td>" in _details(flow_map.render(shop(tmp_path, run=run)))


def test_the_traffic_file_is_named_by_file_name_and_hash_with_the_options_it_was_read_with(tmp_path):
    import hashlib
    path = heat_file(tmp_path, read_options=OPTIONS, flowscout_build={"version": "0.9.9", "commit": "abc1234", "code_hash": "0123456789abcdef"})
    data = flow_map.build([("r", shop_run(), "d")], heat_file=path)
    box = _details(flow_map.render(data))
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    assert f"traffic file: heat.json (sha256 {sha[:12]})" in box and str(tmp_path) not in box
    assert "demo load generator" in box and "tempo test (shop)" in box and "written by 0.9.9 @ abc1234" in box
    assert ("service frontend; gateway frontend-proxy (named (--check-against)); tolerance 2%; settle 120 s; "
            "kinds services,databases") in box
    assert data["inputs"]["traffic_files"][0]["read_options"] == OPTIONS and data["inputs"]["traffic_files"][0]["sha256"] == sha
    assert data["inputs"]["runs"][0]["run_id"] == shop_run().run_id and data["inputs"]["steps"] == len(data["steps"])


def test_a_file_without_read_options_says_so_and_a_map_without_a_file_says_none(tmp_path):
    box = _details(flow_map.render(shop(tmp_path)))
    assert "read options not recorded (a file written before they were)" in box and "a FlowScout that did not record its build" in box
    bare = fixture_run()
    bare.production_heat = None
    none = _details(flow_map.render(build(bare)))
    assert "traffic file: none" in none


def test_the_inputs_are_in_the_maps_own_json_and_carry_only_plain_values(tmp_path):
    path = heat_file(tmp_path, read_options={**OPTIONS, "token": {"nested": "x"}, "kinds": ["a", {"b": 1}]})
    out = tmp_path / "m.html"
    flow_map.write(out, [("r", shop_run(), "d")], heat_file=path)
    html = out.read_text(encoding="utf-8")
    blob = json.loads(re.search(r'<script id="data" type="application/json">(.*?)</script>', html, re.S).group(1).replace("<\\/", "</"))
    [file] = blob["inputs"]["traffic_files"]
    assert "token" not in file["read_options"] and "kinds" not in file["read_options"] and file["read_options"]["service"] == "frontend"
    assert blob["inputs"]["runs"][0]["label"] == "r" and blob["inputs"]["steps"] > 0


def _without_inputs(html):
    """The page with the run-details block and the `inputs` key of its data taken out."""
    html = re.sub(r'<details class="runs">.*?</details>', "", html, flags=re.S)
    m = re.search(r'(<script id="data" type="application/json">)(.*?)(</script>)', html, re.S)
    blob = json.loads(m.group(2).replace("<\\/", "</"))
    blob.pop("inputs")
    return html[:m.start(2)] + json.dumps(blob, sort_keys=True) + html[m.end(2):]


def test_the_header_and_inputs_change_nothing_else_on_the_page(tmp_path):
    a = flow_map.render(shop(tmp_path, read_options=OPTIONS))
    b = flow_map.render(shop(tmp_path, read_options={**OPTIONS, "gateway": "other", "tolerance": 0.5}, traffic="other traffic"))
    assert a != b and _without_inputs(a) == _without_inputs(b).replace("other traffic", "demo load generator")


def test_two_runs_drawn_with_one_traffic_file_list_it_once_and_a_single_step_is_singular(tmp_path):
    data = flow_map.build([("a", shop_run(), "d"), ("b", shop_run(), "d")], heat_file=heat_file(tmp_path))
    assert len(data["inputs"]["traffic_files"]) == 1 and len(data["inputs"]["runs"]) == 2
    assert _details(flow_map.render(data)).count("traffic file: heat.json") == 1
    one = flow_map._inputs_html({"runs": [{}], "steps": 1, "traffic_files": []})
    assert "inputs: 1 run, 1 step drawn" in one
    assert "inputs: 2 runs, 3 steps drawn" in flow_map._inputs_html({"runs": [{}, {}], "steps": 3, "traffic_files": []})


# ------------------------------------------------------------------------------- uniform labels, toggles, link names
from flowscout import actions                                                       # noqa: E402
from flowscout.models import StateNode                                              # noqa: E402


@pytest.mark.parametrize("label,words", [
    ('Open URL directly: "/cart"', "Open page /cart"),
    ('Open "/cart"', "Open page /cart"),
    ('Open "/"', "Open page /"),
    ('Open "Go to Shopping Cart"', "Click Go to Shopping Cart"),
    ('Click "Add To Cart"', "Click Add To Cart"),
    ('Click "Menu" (menu)', "Click Menu (menu)"),
    ('Select "EUR" in "currency"', 'Select "EUR" in "currency"'),
])
def test_a_step_is_named_with_one_verb_form_and_never_a_bare_address(label, words):
    assert flow_map._human(label) == words


@pytest.mark.parametrize("meta,words", [
    ({"tag": "a", "text": "", "href": "/"}, 'Open "/"'),
    ({"tag": "a", "text": "Cart icon", "href": "/x"}, 'Open "Cart icon"'),
    ({"tag": "a", "text": "", "dataTest": "logo", "href": "/"}, 'Open "logo"'),
    ({"tag": "button", "text": "", "href": ""}, 'Click "button"'),
    ({"tag": "a", "text": "", "href": ""}, 'Open "a"'),
])
def test_a_link_with_no_name_is_named_by_where_it_goes_the_tag_is_the_last_resort(meta, words):
    assert actions.describe_action(meta, None) == words


def test_the_page_script_names_a_control_by_text_then_aria_label_then_title_then_image_alt():
    src = open(actions.__file__, encoding="utf-8").read()
    order = [src.index(f"['{k}'") for k in ("text", "aria-label", "title", "alt")]
    assert order == sorted(order)


def toggle_run(second_outcome="revisit", back_to="s1", same_url=True):
    """Home (s1) -> Cart icon opens a panel (s2) -> Cart icon again goes back to s1."""
    f = lambda: with_pairs(fp(COMMON + ["cart"], dbs=["redis"], instances=["redis@v:6379"]), [("cart", "db:redis@v:6379")])   # noqa: E731
    call = [{"method": "GET", "path": "/api/cart", "status": 200, "count": 1}]
    first = step('Open "Cart icon"', f(), call, sig="icon")
    second = step('Open "Cart icon"', f(), call, sig="icon")
    first.from_fp, first.to_fp = "s1", "s2"
    second.from_fp, second.to_fp, second.outcome = "s2", back_to, second_outcome
    run = make_run([first, second])
    run.states["s2"] = StateNode(fingerprint="s2", url_pattern="https://app.test/" if same_url else "https://app.test/other",
                                 raw_url="https://app.test/", title="h", candidates=[])
    return run


def test_a_click_that_only_goes_back_to_an_earlier_state_of_the_flow_is_not_a_step_of_the_route():
    [route] = flow_map.build([("r", toggle_run(), "d")])["routes"]
    assert route["text"] == "Home → Click Cart icon" and len(route["steps"]) == 1 and route["toggled_back"] == 1
    assert [a["label"] for a in route["actions"]] == ["Click Cart icon"]


@pytest.mark.parametrize("kwargs", [{"second_outcome": "ok"}, {"back_to": "s3"}, {"same_url": False}])
def test_only_a_revisit_of_a_state_the_flow_was_in_on_the_same_page_is_dropped(kwargs):
    run = toggle_run(**kwargs)
    if kwargs.get("back_to") == "s3":
        run.states["s3"] = StateNode(fingerprint="s3", url_pattern="https://app.test/", raw_url="https://app.test/", title="h", candidates=[])
    [route] = flow_map.build([("r", run, "d")])["routes"]
    assert route["text"] == "Home → Click Cart icon → Click Cart icon" and route["toggled_back"] == 0
