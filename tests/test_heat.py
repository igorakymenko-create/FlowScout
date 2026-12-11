"""Stage 4: production heat. Reading the traffic file, matching routes to the
calls FlowScout recorded, ranking and confidence, the own-traffic warning, and
-- as important -- that heat stays context: no identity, fingerprint or
change-detection input ever sees it."""
import json
from datetime import datetime, timezone

import pytest

from flowscout import heat
from flowscout.cli import main
from flowscout.identity import flow_identity
from flowscout.models import Flow, FlowStatus, Risk, RunResult, StateNode, Transition
from flowscout.report import render_html

HEADER = {"format": heat.FORMAT, "source": "test", "query": "q", "sampled": False, "count_unit": "requests",
          "period": {"from": "2026-12-01T00:00:00Z", "to": "2026-12-02T00:00:00Z"}}
ROUTES = [
    {"method": "GET", "route": "/api/products/{productId}", "count": 1000},
    {"method": "GET", "route": "/api/products/featured", "count": 70},
    {"method": "GET", "route": "/api/cart", "count": 600},
    {"method": "POST", "route": "/api/cart", "count": 200},
    {"method": "POST", "route": "/api/checkout", "count": 100},
    {"method": "GET", "route": "/api/recommendations", "count": 50},
    {"method": "GET", "route": "/healthz", "count": 9000},
    {"method": "GET", "route": "nil", "count": 459},
]


def write(tmp_path, routes=ROUTES, **header):
    p = tmp_path / "heat.json"
    p.write_text(json.dumps({**HEADER, **header, "routes": routes}), encoding="utf-8")
    return p


def step(label, sig, calls, to_fp="s2", frm="s1"):
    return Transition(from_fp=frm, to_fp=to_fp, action_label=label, action_norm_signature=sig,
                      risk=Risk.MUTATING, api_calls=calls)


def call(method, path):
    return {"method": method, "path": path, "status": 200, "count": 1}


def make_run():
    run = RunResult(project="p", start_url="https://app.test/", config={"allowed_domains": ["app.test"], "limits": {}})
    run.started_at, run.finished_at = "2026-12-01T10:00:00Z", "2026-12-01T10:30:00Z"
    for fp, url in (("s1", "https://app.test/"), ("s2", "https://app.test/cart"), ("s3", "https://app.test/products/*")):
        run.states[fp] = StateNode(fingerprint=fp, url_pattern=url, raw_url=url, title=fp, candidates=[])
    view = step("View product", "view-product", [call("GET", "/api/products/{id}"), call("GET", "/api/cart")])
    add = step("Add to cart", "add-to-cart", [call("POST", "/api/cart"), call("GET", "/api/cart")])
    pay = step("Place order", "place-order", [call("POST", "/api/checkout"), call("GET", "/api/cart")])
    page = step("Open products", "open-products", [], to_fp="s3")
    run.flows = [
        Flow(id=1, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=[view]),
        Flow(id=2, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=[add]),
        Flow(id=3, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=[view, pay]),
        Flow(id=4, status=FlowStatus.DUPLICATE, duplicate_of=1, dedup_reason="", transitions=[view]),
        Flow(id=5, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=[page]),
    ]
    return run


def analyze(tmp_path, run=None, routes=ROUTES, **kw):
    run = run or make_run()
    return run, heat.analyze(run, heat.load_heat_file(write(tmp_path, routes)), **kw)


def flow_row(ph, flow_id):
    return next(f for f in ph["flows"] if f["flow_id"] == flow_id)


# ------------------------------------------------------------ the file

def test_json_and_csv_read_to_the_same_rows(tmp_path):
    h1 = heat.load_heat_file(write(tmp_path))
    csv = tmp_path / "heat.csv"
    csv.write_text("# source: test\n# query: q\n# period_from: 2026-12-01T00:00:00Z\n# period_to: 2026-12-02T00:00:00Z\n"
                   "# sampled: false\nmethod,route,count\nGET,/api/cart,600\nPOST,/api/cart,200\n", encoding="utf-8")
    h2 = heat.load_heat_file(csv)
    assert {(r.method, r.route, r.count) for r in h2.rows} <= {(r.method, r.route, r.count) for r in h1.rows}
    assert len(h2.rows) == 2 and h2.sampled is False and h2.period_to == "2026-12-02T00:00:00Z"


@pytest.mark.parametrize("bad", [-1, 1.5, "many", True, None])
def test_a_count_that_is_not_a_whole_number_of_requests_is_refused(tmp_path, bad):
    with pytest.raises(heat.HeatFileError, match="count"):
        heat.load_heat_file(write(tmp_path, [{"method": "GET", "route": "/a", "count": bad}]))


def test_counts_of_spans_and_urls_instead_of_routes_are_refused(tmp_path):
    with pytest.raises(heat.HeatFileError, match="requests"):
        heat.load_heat_file(write(tmp_path, count_unit="spans"))
    with pytest.raises(heat.HeatFileError, match="start with"):
        heat.load_heat_file(write(tmp_path, [{"method": "GET", "route": "https://x/a", "count": 1}]))
    with pytest.raises(heat.HeatFileError, match="no usable"):
        heat.load_heat_file(write(tmp_path, [{"method": "GET", "route": "nil", "count": 5}]))


def test_whole_valued_floats_and_digit_strings_are_accepted(tmp_path):
    h = heat.load_heat_file(write(tmp_path, [{"method": "get", "route": "/a", "count": 12.0},
                                              {"method": "GET", "route": "/b", "count": "1_300"}]))
    assert [(r.method, r.count) for r in h.rows] == [("GET", 12), ("GET", 1300)]


def test_routes_without_a_route_are_counted_but_not_kept(tmp_path):
    h = heat.load_heat_file(write(tmp_path))
    assert h.rows_without_route == 1 and h.requests_without_route == 459
    assert all(r.route != "nil" for r in h.rows)


def test_repeated_rows_are_added_and_said_so(tmp_path):
    h = heat.load_heat_file(write(tmp_path, [{"method": "GET", "route": "/a", "count": 2},
                                              {"method": "GET", "route": "/a", "count": 3}]))
    assert h.rows[0].count == 5 and any("added together" in w for w in h.warnings)


def test_a_header_without_source_query_period_or_sampling_says_so(tmp_path):
    p = tmp_path / "h.json"
    p.write_text(json.dumps({"routes": [{"method": "GET", "route": "/a", "count": 1}]}), encoding="utf-8")
    text = " ".join(heat.load_heat_file(p).warnings)
    assert "sampled" in text and "source and/or the query" in text and "period" in text


# ----------------------------------------------------------- matching

@pytest.mark.parametrize("route", ["/api/p/{id}", "/api/p/[id]", "/api/p/:id", "/api/p/<id>", "/api/p/*"])
def test_every_common_parameter_style_matches_a_placeholder(route):
    assert heat.match_literals("/api/p/{id}", heat._template_segments(route)) == 2
    assert heat.match_literals("/api/p/OLJCESPC7Z", heat._template_segments(route)) == 2


def test_a_placeholder_cannot_claim_a_literal_route_but_a_literal_can_match_it():
    featured = heat._template_segments("/api/products/featured")
    assert heat.match_literals("/api/products/{id}", featured) is None
    assert heat.match_literals("/api/products/featured", featured) == 3
    assert heat.match_literals("/api/products/other", featured) is None


def test_lengths_must_agree():
    assert heat.match_literals("/api/p", heat._template_segments("/api/p/{id}")) is None
    assert heat.match_literals("/api/p/1/x", heat._template_segments("/api/p/{id}")) is None


def test_the_route_with_most_literal_segments_wins_and_a_tie_is_reported():
    m = heat._Matcher([heat.HeatRow("GET", "/api/products/{id}", 10), heat.HeatRow("GET", "/api/products/featured", 3)])
    assert m.match("GET", "/api/products/featured")["route"] == "/api/products/featured"
    tie = heat._Matcher([heat.HeatRow("GET", "/api/{a}/x", 10), heat.HeatRow("GET", "/api/{b}/x", 3)])
    got = tie.match("GET", "/api/q/x")
    assert got["tied"] and got["tied_routes"] == ["/api/{a}/x", "/api/{b}/x"]


def test_method_must_agree_unless_the_file_has_none():
    m = heat._Matcher([heat.HeatRow("POST", "/api/cart", 5)])
    assert m.match("GET", "/api/cart") is None
    assert heat._Matcher([heat.HeatRow("", "/api/cart", 5)]).match("GET", "/api/cart")["method_known"] is False


def test_concrete_paths_in_the_file_match_a_placeholder_call():
    m = heat._Matcher([heat.HeatRow("GET", "/api/orders/48151623", 5)])
    assert m.match("GET", "/api/orders/{id}")["count"] == 5


# --------------------------------------------------------- the analysis

def test_flow_heat_is_the_count_of_the_last_steps_most_specific_call(tmp_path):
    _, ph = analyze(tmp_path)
    assert flow_row(ph, 2)["call"] == "POST /api/cart" and flow_row(ph, 2)["count"] == 200
    assert flow_row(ph, 3)["call"] == "POST /api/checkout" and flow_row(ph, 3)["count"] == 100


def test_a_mutating_call_beats_a_read_and_a_call_few_steps_share_beats_a_shared_one(tmp_path):
    _, ph = analyze(tmp_path)
    assert flow_row(ph, 1)["call"] == "GET /api/products/{id}"          # the cart read is made by all three steps
    assert flow_row(ph, 1)["count"] == 1000 and flow_row(ph, 1)["confidence"] == "high"


def shared_cart_run():
    run = make_run()
    run.flows[0].transitions = [step("View cart", "view-cart", [call("GET", "/api/cart")])]
    run.flows[1].transitions = [step("Cart again", "cart-again", [call("GET", "/api/cart")])]
    return run


def test_a_call_shared_by_several_steps_is_shared_says_so_and_is_not_attributed(tmp_path):
    _, ph = analyze(tmp_path, shared_cart_run())
    row = flow_row(ph, 1)
    assert row["confidence"] == "shared" and "shared: 4 UI steps" in row["note"]  # view-cart, cart-again and the two steps of flow 3
    assert row["count"] is not None and row["shared_by"] == 4                    # the number stays visible: "used by 4 steps"
    assert row["rank"] is None and row["hot"] is False                          # but it is not a rank


def test_a_shared_call_is_not_in_the_ranked_steps(tmp_path):
    _, ph = analyze(tmp_path, shared_cart_run())
    assert all(s["confidence"] != "shared" for s in ph["steps"])


def test_a_step_specific_call_still_ranks_next_to_shared_ones(tmp_path):
    _, ph = analyze(tmp_path)                                     # flow 2 posts to /api/cart: only its own step makes it
    assert flow_row(ph, 2)["confidence"] in ("high", "medium") and flow_row(ph, 2)["rank"] is not None


def test_duplicate_flows_get_no_row_and_ranks_follow_counts(tmp_path):
    _, ph = analyze(tmp_path)
    assert 4 not in {f["flow_id"] for f in ph["flows"]}
    ranked = [(f["flow_id"], f["rank"]) for f in ph["flows"] if f["rank"]]
    assert ranked == [(1, 1), (2, 2), (3, 3)]


def test_equal_counts_share_a_rank(tmp_path):
    routes = [{"method": "POST", "route": "/api/cart", "count": 7}, {"method": "POST", "route": "/api/checkout", "count": 7},
              {"method": "GET", "route": "/api/products/{p}", "count": 1}]
    _, ph = analyze(tmp_path, routes=routes)
    assert flow_row(ph, 2)["rank"] == flow_row(ph, 3)["rank"] == 1


def test_a_call_not_in_the_file_is_unranked_not_zero(tmp_path):
    _, ph = analyze(tmp_path, routes=[ROUTES[0], ROUTES[2]])
    row = flow_row(ph, 3)
    assert row["count"] is None and row["rank"] is None and row["confidence"] == "none" and not row["hot"]


def test_a_step_without_an_api_call_matches_by_page_route_at_low_confidence_and_is_not_ranked(tmp_path):
    routes = ROUTES + [{"method": "GET", "route": "/products/{id}", "count": 99999}]
    _, ph = analyze(tmp_path, routes=routes)
    row = flow_row(ph, 5)
    assert row["confidence"] == "low" and row["count"] == 99999 and row["rank"] is None and not row["hot"]


def test_the_hot_threshold_ignores_probes_and_routes_without_a_template(tmp_path):
    _, ph = analyze(tmp_path)
    # kept: 1000, 70, 600, 200, 100, 50 -> 75% quantile of the six counts; the 9000 probe and 459 nil row are out
    assert ph["settings"]["hot_threshold"] == pytest.approx(heat.hot_threshold([1000, 70, 600, 200, 100, 50], 0.75))
    assert ph["rows"]["ignored"] == 1 and ph["rows"]["without_route"] == 1
    assert [f["flow_id"] for f in ph["flows"] if f["hot"]] == [1]


def test_hot_threshold_interpolates_and_handles_small_inputs():
    assert heat.hot_threshold([], 0.75) is None
    assert heat.hot_threshold([5], 0.75) == 5
    assert heat.hot_threshold([1, 2, 3, 4], 0.75) == pytest.approx(3.25)


def test_extra_ignore_patterns_apply(tmp_path):
    _, ph = analyze(tmp_path, ignore_routes=["/api/recommendations"])
    assert ph["rows"]["ignored"] == 2
    assert [u["route"] for u in ph["unseen"]] == ["/api/products/featured"]


def test_everything_ignored_is_an_error(tmp_path):
    with pytest.raises(heat.HeatFileError, match="ignore list"):
        analyze(tmp_path, routes=[{"method": "GET", "route": "/healthz", "count": 3}])


def test_production_routes_no_call_matches_are_listed_by_count_with_a_floor(tmp_path):
    _, ph = analyze(tmp_path)
    assert ph["unseen"] == [{"method": "GET", "route": "/api/products/featured", "count": 70},
                            {"method": "GET", "route": "/api/recommendations", "count": 50}]
    _, ph = analyze(tmp_path, min_count=60)
    assert [u["route"] for u in ph["unseen"]] == ["/api/products/featured"]


def test_bad_settings_are_refused(tmp_path):
    for kw in ({"hot_quantile": 1.0}, {"hot_quantile": 0}, {"min_count": -1}, {"min_count": 1.5}):
        with pytest.raises(heat.HeatFileError):
            analyze(tmp_path, **kw)


def test_api_calls_are_mapped_to_their_production_route(tmp_path):
    _, ph = analyze(tmp_path)
    assert ph["calls"]["GET /api/products/{id}"]["route"] == "/api/products/{productId}"


# ------------------------------------------------------ own traffic

def window(frm, to, reason="crawl"):
    return {"from": frm, "to": to, "reason": reason}


def test_a_period_that_covers_the_run_without_excluding_it_warns(tmp_path):
    _, ph = analyze(tmp_path)
    assert any("overlaps this run" in w for w in ph["warnings"])


def test_an_exclusion_that_covers_the_run_silences_the_warning(tmp_path):
    p = write(tmp_path, excluded_windows=[window("2026-12-01T09:59:00Z", "2026-12-01T10:31:00Z")])
    ph = heat.analyze(make_run(), heat.load_heat_file(p))
    assert not any("overlaps" in w for w in ph["warnings"])


def test_an_exclusion_that_covers_only_part_of_the_run_still_warns(tmp_path):
    p = write(tmp_path, excluded_windows=[window("2026-12-01T10:00:00Z", "2026-12-01T10:10:00Z")])
    assert any("overlaps" in w for w in heat.analyze(make_run(), heat.load_heat_file(p))["warnings"])


def test_two_exclusions_that_together_cover_the_run_do_not_warn(tmp_path):
    p = write(tmp_path, excluded_windows=[window("2026-12-01T10:00:00Z", "2026-12-01T10:15:00Z"),
                                           window("2026-12-01T10:14:00Z", "2026-12-01T10:30:00Z")])
    assert not any("overlaps" in w for w in heat.analyze(make_run(), heat.load_heat_file(p))["warnings"])


def test_a_period_outside_the_run_does_not_warn(tmp_path):
    p = write(tmp_path, period={"from": "2026-11-01T00:00:00Z", "to": "2026-11-02T00:00:00Z"})
    assert not any("overlaps" in w for w in heat.analyze(make_run(), heat.load_heat_file(p))["warnings"])


def test_other_known_runs_are_checked_too(tmp_path):
    known = [("the run in elsewhere", [(datetime(2026, 12, 1, 12, tzinfo=timezone.utc),
                                        datetime(2026, 12, 1, 13, tzinfo=timezone.utc))])]
    p = write(tmp_path, excluded_windows=[window("2026-12-01T09:00:00Z", "2026-12-01T11:00:00Z")])
    ph = heat.analyze(make_run(), heat.load_heat_file(p), known_runs=known)
    assert [w for w in ph["warnings"] if "elsewhere" in w]


def test_a_malformed_window_or_period_is_refused(tmp_path):
    with pytest.raises(heat.HeatFileError, match="from"):
        heat.load_heat_file(write(tmp_path, excluded_windows=[{"from": "yesterday", "to": "now"}]))
    with pytest.raises(heat.HeatFileError, match="ISO"):
        heat.load_heat_file(write(tmp_path, period={"from": "soon", "to": "later"}))


# ------------------------------------------------- heat stays context

def test_heat_changes_nothing_a_fingerprint_identity_or_flow_list_reads(tmp_path):
    run = make_run()
    before_ids = [flow_identity(f, run.states) for f in run.flows]
    before = run.to_json()
    run.production_heat = heat.analyze(run, heat.load_heat_file(write(tmp_path)))
    after = run.to_json()
    assert after.pop("production_heat")
    assert after == before
    assert [flow_identity(f, run.states) for f in run.flows] == before_ids


def test_nothing_that_decides_identity_imports_heat():
    import pathlib
    for name in ("fingerprint", "identity", "change_detection", "semantic_dedup", "project_state", "crawler", "actions"):
        text = pathlib.Path(heat.__file__).with_name(name + ".py").read_text(encoding="utf-8")
        assert "production_heat" not in text and "import heat" not in text and "from .heat" not in text, name


def test_heat_survives_a_flows_json_round_trip(tmp_path):
    run = make_run()
    run.production_heat = heat.analyze(run, heat.load_heat_file(write(tmp_path)))
    back = RunResult.from_json(json.loads(json.dumps(run.to_json())))
    assert back.production_heat == run.production_heat
    assert RunResult.from_json(json.loads(json.dumps(make_run().to_json()))).production_heat is None


# ------------------------------------------------------------ report

def test_the_report_shows_flows_steps_and_what_the_crawl_missed(tmp_path):
    run = make_run()
    run.production_heat = heat.analyze(run, heat.load_heat_file(write(tmp_path)))
    html = render_html(run)
    assert "Production heat" in html and "POST /api/checkout" in html and "Steps by heat" in html
    assert "/api/recommendations" in html and "<b class=\"api-err\">hot</b>" in html
    assert "production route /api/products/{productId}" in html


def test_a_route_name_is_escaped_in_the_report(tmp_path):
    run = make_run()
    evil = [{"method": "POST", "route": "/api/<script>alert(1)</script>", "count": 5}] + ROUTES[:5]
    run.production_heat = heat.analyze(run, heat.load_heat_file(write(tmp_path, evil)))
    assert "<script>alert(1)</script>" not in render_html(run)


def test_a_report_without_heat_has_no_heat_section():
    assert "Production heat" not in render_html(make_run())


# --------------------------------------------------------------- the CLI

def test_cli_adds_heat_to_an_existing_run(tmp_path, capsys):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "flows.json").write_text(json.dumps(make_run().to_json()), encoding="utf-8")
    main(["heat", "--run", str(run_dir), "--file", str(write(tmp_path)), "--ignore", "/api/recommendations"])
    err = capsys.readouterr().err
    assert "heat: 4 flow(s) matched" in err and "heat warning" in err
    stored = json.loads((run_dir / "flows.json").read_text(encoding="utf-8"))
    assert stored["production_heat"]["flows"] and "Production heat" in (run_dir / "report.html").read_text(encoding="utf-8")


def test_cli_stops_on_a_bad_file_and_leaves_the_run_alone(tmp_path, capsys):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    original = json.dumps(make_run().to_json())
    (run_dir / "flows.json").write_text(original, encoding="utf-8")
    bad = write(tmp_path, [{"method": "GET", "route": "/a", "count": -3}])
    with pytest.raises(SystemExit) as exc:
        main(["heat", "--run", str(run_dir), "--file", str(bad)])
    assert exc.value.code == 2 and "count" in capsys.readouterr().err
    assert (run_dir / "flows.json").read_text(encoding="utf-8") == original


# ---------------------------------------- priorities and boundaries (added after mutation testing)

def single_step_run(*calls_):
    run = make_run()
    run.flows = [Flow(id=1, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="",
                      transitions=[step("Do it", "do-it", list(calls_))])]
    return run


def test_with_equal_sharing_a_mutating_call_is_the_one_chosen(tmp_path):
    run = single_step_run(call("GET", "/api/a"), call("POST", "/api/b"))
    routes = [{"method": "GET", "route": "/api/a", "count": 900}, {"method": "POST", "route": "/api/b", "count": 4}]
    _, ph = analyze(tmp_path, run, routes)
    assert flow_row(ph, 1)["call"] == "POST /api/b" and flow_row(ph, 1)["count"] == 4


def test_a_tie_between_routes_is_medium_and_names_both(tmp_path):
    run = single_step_run(call("GET", "/api/q/x"))
    routes = [{"method": "GET", "route": "/api/{a}/x", "count": 9}, {"method": "GET", "route": "/api/{b}/x", "count": 3}]
    _, ph = analyze(tmp_path, run, routes)
    row = flow_row(ph, 1)
    assert row["confidence"] == "medium" and "/api/{a}/x, /api/{b}/x" in row["note"] and row["count"] == 9


def test_a_route_without_a_method_is_medium(tmp_path):
    run = single_step_run(call("POST", "/api/a"))
    _, ph = analyze(tmp_path, run, [{"method": "", "route": "/api/a", "count": 9}, {"method": "GET", "route": "/api/z", "count": 1}])
    row = flow_row(ph, 1)
    assert row["confidence"] == "medium" and "no method" in row["note"]


def test_a_flow_exactly_at_the_hot_threshold_is_hot(tmp_path):
    run = single_step_run(call("POST", "/api/a"))
    routes = [{"method": "POST", "route": "/api/a", "count": 20}, {"method": "GET", "route": "/api/b", "count": 10},
              {"method": "GET", "route": "/api/c", "count": 30}]
    _, ph = analyze(tmp_path, run, routes, hot_quantile=0.5)
    assert ph["settings"]["hot_threshold"] == 20 and flow_row(ph, 1)["hot"] is True


def test_a_methodless_row_does_not_make_a_tie_with_a_row_that_has_a_method(tmp_path):
    run = single_step_run(call("GET", "/api/q/x"))
    routes = [{"method": "GET", "route": "/api/{a}/x", "count": 9}, {"method": "", "route": "/api/{b}/x", "count": 3}]
    _, ph = analyze(tmp_path, run, routes)
    assert flow_row(ph, 1)["confidence"] == "high" and flow_row(ph, 1)["route"] == "/api/{a}/x"


def test_a_production_route_with_another_method_than_every_call_is_not_seen(tmp_path):
    run = single_step_run(call("GET", "/api/cart"))
    routes = [{"method": "GET", "route": "/api/cart", "count": 5}, {"method": "POST", "route": "/api/cart", "count": 8}]
    _, ph = analyze(tmp_path, run, routes)
    assert ph["unseen"] == [{"method": "POST", "route": "/api/cart", "count": 8}]


# ------------------------------------------ found by the code review

def test_a_flow_with_no_call_shows_a_dash_not_an_escaped_entity(tmp_path):
    run = make_run()
    run.flows[4].transitions = [step("Nothing", "nothing", [], to_fp=None)]
    run.production_heat = heat.analyze(run, heat.load_heat_file(write(tmp_path)))
    html = render_html(run)
    assert "&amp;ndash;" not in html and "&ndash;" in html


@pytest.mark.parametrize("bad", ["Infinity", "-Infinity", "NaN"])
def test_a_non_finite_count_is_a_file_error_not_a_crash(tmp_path, bad):
    p = tmp_path / "h.json"
    p.write_text('{"routes": [{"method": "GET", "route": "/a", "count": %s}]}' % bad, encoding="utf-8")
    with pytest.raises(heat.HeatFileError, match="count"):
        heat.load_heat_file(p)


def test_cli_reports_a_missing_run_directory_cleanly(tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        main(["heat", "--run", str(tmp_path / "nope"), "--file", str(write(tmp_path))])
    assert exc.value.code == 2 and "heat:" in capsys.readouterr().err


# ------------------------------------ rows with a request path instead of a route (no http.route)

def path_row(method, path, count):
    return {"method": method, "path": path, "count": count}


def test_a_row_with_only_a_path_is_kept_as_a_concrete_row_not_dropped(tmp_path):
    h = heat.load_heat_file(write(tmp_path, [{"method": "POST", "route": "nil", "count": 7}, path_row("POST", "/api/checkout?x=1", 31)]))
    assert [(r.method, r.route, r.count, r.concrete) for r in h.rows] == [("POST", "/api/checkout", 31, True)]
    assert h.rows_without_route == 1 and h.requests_without_route == 7        # the path-less row stays counted as without route


def test_paths_that_differ_only_by_an_id_fold_together_without_a_repeated_row_warning(tmp_path):
    h = heat.load_heat_file(write(tmp_path, [path_row("GET", "/api/orders/48151623", 4), path_row("GET", "/api/orders/16234200", 6)]))
    assert [(r.route, r.count) for r in h.rows] == [("/api/orders/{id}", 10)]
    assert not any("added together" in w for w in h.warnings)


def test_a_path_must_be_a_path(tmp_path):
    with pytest.raises(heat.HeatFileError, match="path"):
        heat.load_heat_file(write(tmp_path, [path_row("GET", "https://x/a", 1)]))


def test_the_route_wins_when_a_row_has_both(tmp_path):
    h = heat.load_heat_file(write(tmp_path, [{"method": "GET", "route": "/api/a/{x}", "path": "/api/a/5", "count": 3}]))
    assert h.rows[0].route == "/api/a/{x}" and not h.rows[0].concrete


def test_a_call_matched_only_by_a_path_is_medium_with_the_reason_never_high(tmp_path):
    _, ph = analyze(tmp_path, routes=[r for r in ROUTES[:6] if r["route"] != "/api/checkout"] + [path_row("POST", "/api/checkout", 31)])
    row = flow_row(ph, 3)
    assert row["call"] == "POST /api/checkout" and row["count"] == 31
    assert row["confidence"] == "medium" and "request path" in row["note"] and row["rank"] is not None


def test_a_route_row_and_a_path_row_for_one_call_are_added_and_medium_with_the_warning(tmp_path):
    routes = [{"method": "POST", "route": "/api/checkout", "count": 5}, path_row("POST", "/api/checkout", 99), ROUTES[2]]
    _, ph = analyze(tmp_path, routes=routes)
    row = flow_row(ph, 3)
    assert row["count"] == 104 and row["confidence"] == "medium" and "overcount" in row["note"]


def test_a_more_specific_path_beats_a_template_that_also_fits(tmp_path):
    run = single_step_run(call("POST", "/api/q/x"))
    routes = [{"method": "POST", "route": "/api/{a}/x", "count": 3}, path_row("POST", "/api/q/x", 99)]
    _, ph = analyze(tmp_path, run, routes)
    row = flow_row(ph, 1)
    assert row["count"] == 99 and row["confidence"] == "medium"         # three literal segments against two


def test_an_unmatched_path_row_is_listed_as_not_called_and_marked(tmp_path):
    _, ph = analyze(tmp_path, routes=ROUTES[:6] + [path_row("POST", "/api/refund", 12)])
    assert {"method": "POST", "route": "/api/refund", "count": 12, "concrete": True} in ph["unseen"]


def test_a_csv_with_a_path_column_works(tmp_path):
    csv = tmp_path / "h.csv"
    csv.write_text("method,path,count\nPOST,/api/checkout,31\n", encoding="utf-8")
    assert heat.load_heat_file(csv).rows[0].concrete is True


def test_a_reloaded_run_gives_the_same_heat_as_the_one_in_memory(tmp_path):
    in_memory = make_run()
    reloaded = RunResult.from_json(json.loads(json.dumps(in_memory.to_json())))
    a = heat.analyze(in_memory, heat.load_heat_file(write(tmp_path)))
    b = heat.analyze(reloaded, heat.load_heat_file(write(tmp_path)))
    assert a["flows"] == b["flows"] and a["steps"] == b["steps"]


def test_in_a_tie_of_two_routes_the_template_is_preferred_over_a_bare_path(tmp_path):
    run = single_step_run(call("GET", "/api/{id}/x"))
    routes = [{"method": "GET", "route": "/api/{a}/x", "count": 3}, path_row("GET", "/api/48151623/x", 99)]
    _, ph = analyze(tmp_path, run, routes)
    row = flow_row(ph, 1)
    assert row["count"] == 3 and row["confidence"] == "medium" and "fits several routes" in row["note"]


def test_the_same_path_listed_twice_is_a_repeated_row_but_different_ids_are_not(tmp_path):
    twice = heat.load_heat_file(write(tmp_path, [path_row("POST", "/api/checkout", 31), path_row("POST", "/api/checkout", 31)]))
    assert twice.rows[0].count == 62 and any("added together" in w for w in twice.warnings)


def test_a_path_derived_unseen_row_is_marked_in_the_report(tmp_path):
    run = make_run()
    run.production_heat = heat.analyze(run, heat.load_heat_file(write(tmp_path, ROUTES[:6] + [path_row("POST", "/api/refund", 12)])))
    assert "request path, not a route template" in render_html(run)


def test_parse_time_tolerates_any_fraction_length():
    from flowscout.heat import parse_time
    a = parse_time("2026-01-01T00:00:00.123456789Z")
    assert a is not None and a.microsecond == 123456
    assert parse_time("2026-01-01T00:00:00.1Z").microsecond == 100000
    assert parse_time("2026-01-01T00:00:00.5+02:00").microsecond == 500000


def test_two_steps_are_enough_to_make_a_call_shared_and_one_is_not(tmp_path):
    run = make_run()
    run.flows[0].transitions = [step("View cart", "view-cart", [call("GET", "/api/cart")])]
    run.flows[1].transitions = [step("Cart again", "cart-again", [call("GET", "/api/cart")])]
    run.flows[2].transitions = [step("Pay", "pay", [call("POST", "/api/checkout")])]
    for extra in run.flows[3:]:
        extra.transitions = []
    _, ph = analyze(tmp_path, run)
    assert flow_row(ph, 1)["shared_by"] == 2 and flow_row(ph, 1)["confidence"] == "shared"
    assert flow_row(ph, 3)["shared_by"] == 1 and flow_row(ph, 3)["confidence"] != "shared"


def test_a_shared_call_is_listed_once_with_the_steps_that_make_it(tmp_path):
    _, ph = analyze(tmp_path, shared_cart_run())
    [entry] = [e for e in ph["shared_calls"] if e["call"] == "GET /api/cart"]
    assert entry["shared_by"] == 4 and entry["count"] is not None and entry["route"]
    assert {"View cart", "Cart again"} <= set(entry["steps"]) and {1, 2} <= set(entry["flows"])
    assert len([e for e in ph["shared_calls"] if e["call"] == "GET /api/cart"]) == 1
    assert all(e["call"] != "POST /api/checkout" for e in ph["shared_calls"])            # a step's own call is not listed here


def test_shared_calls_are_listed_by_count_highest_first(tmp_path):
    run = make_run()
    run.flows[0].transitions = [step("Recs", "recs", [call("GET", "/api/recommendations")])]
    run.flows[1].transitions = [step("Recs again", "recs-again", [call("GET", "/api/recommendations")])]
    run.flows[2].transitions = [step("Cart", "cart", [call("GET", "/api/cart")]), step("Cart again", "cart-again", [call("GET", "/api/cart")])]
    for extra in run.flows[3:]:
        extra.transitions = []
    _, ph = analyze(tmp_path, run)
    assert [(e["call"], e["count"]) for e in ph["shared_calls"]] == [("GET /api/cart", 600), ("GET /api/recommendations", 50)]


# ------------------------------------------------------------ whose call it is

PRODUCTS = [{"method": "GET", "route": "/api/products/[productId]", "count": 1985},
            {"method": "GET", "route": "/api/products", "count": 1355},
            {"method": "GET", "route": "/api/recommendations", "count": 3520},
            {"method": "POST", "route": "/api/cart", "count": 1075},
            {"method": "POST", "route": "/graphql", "count": 900}]


def product_run(*steps_):
    run = make_run()
    run.flows = [Flow(id=n, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=[s])
                 for n, s in enumerate(steps_, 1)]
    return run


def test_three_product_opens_are_treated_alike_whatever_their_ids_look_like(tmp_path):
    """The demo's three: one id has one digit and stays raw, two are folded to {id} by the crawler."""
    recs = call("GET", "/api/recommendations")
    run = product_run(step("Comet", "comet", [call("GET", "/api/products/HQTGWGPNH4"), recs]),
                      step("Solar", "solar", [call("GET", "/api/products/{id}"), recs]),
                      step("Eclipse", "eclipse", [call("GET", "/api/products/{id}"), recs]))
    _, ph = analyze(tmp_path, run, PRODUCTS)
    rows = [flow_row(ph, n) for n in (1, 2, 3)]
    assert {(r["of"], r["count"], r["confidence"], r["shared_by"], r["rank"]) for r in rows} == {
        ("GET /api/products/[productId]", 1985, "high", 3, 1)}
    assert all("not this step's share" in r["note"] for r in rows)
    assert [e["of"] for e in ph["shared_calls"]] == []                        # the recommendations are not the chosen call
    assert len(ph["steps"]) == 3


def test_a_read_of_no_one_object_is_the_pages_even_when_one_step_makes_it(tmp_path):
    run = product_run(step("List", "list", [call("GET", "/api/products")]), step("Add", "add", [call("POST", "/api/cart")]))
    _, ph = analyze(tmp_path, run, PRODUCTS)
    row = flow_row(ph, 1)
    assert (row["confidence"], row["rank"], row["count"], row["hot"]) == ("page", None, 1355, False)
    assert [s["label"] for s in ph["steps"]] == ["Add"] and "page read" in render_html(_with_heat(run, ph))


def _with_heat(run, ph):
    run.production_heat = ph
    return run


def test_an_own_call_is_chosen_over_a_page_read_that_fewer_steps_make(tmp_path):
    recs = call("GET", "/api/recommendations")
    run = product_run(step("A", "a", [call("GET", "/api/products/{id}"), call("GET", "/api/products")]),
                      step("B", "b", [call("GET", "/api/products/{id}"), recs]), step("C", "c", [recs]))
    _, ph = analyze(tmp_path, run, PRODUCTS)
    assert flow_row(ph, 1)["of"] == "GET /api/products/[productId]"


def test_a_graphql_operation_is_a_steps_own_only_when_one_step_makes_it(tmp_path):
    gql = lambda op: {**call("POST", "/graphql"), "operation": op}                          # noqa: E731
    run = product_run(step("A", "a", [gql("menu")]), step("B", "b", [gql("menu")]))
    _, ph = analyze(tmp_path, run, PRODUCTS)
    assert [flow_row(ph, n)["confidence"] for n in (1, 2)] == ["shared", "shared"] and ph["steps"] == []
    _, ph = analyze(tmp_path, product_run(step("A", "a", [gql("pay")])), PRODUCTS)
    assert flow_row(ph, 1)["confidence"] == "high"


def test_the_traffic_description_of_the_header_is_carried_over(tmp_path):
    p = tmp_path / "t.json"
    p.write_text(json.dumps({"traffic": "a load generator", "routes": PRODUCTS}), encoding="utf-8")
    ph = heat.analyze(product_run(step("Add", "add", [call("POST", "/api/cart")])), heat.load_heat_file(p))
    assert ph["traffic"] == "a load generator" and ph["rule"] == "own-call-in-file"
    csv = tmp_path / "t.csv"
    csv.write_text("# traffic: real users\nmethod,route,count\nGET,/a,1\n", encoding="utf-8")
    assert heat.load_heat_file(csv).traffic == "real users"


def test_among_a_steps_own_calls_one_the_file_has_is_preferred(tmp_path):
    """Found on the demo: a direct product URL also POSTs to a flag service the file has no route for."""
    run = product_run(step("A", "a", [call("POST", "/flags/Resolve"), call("GET", "/api/products/{id}")]))
    _, ph = analyze(tmp_path, run, PRODUCTS)
    assert (flow_row(ph, 1)["of"], flow_row(ph, 1)["count"]) == ("GET /api/products/[productId]", 1985)
    # only OWN calls are candidates: a page read the file has does not stand in for an own call it lacks
    run = product_run(step("A", "a", [call("POST", "/flags/Resolve"), call("GET", "/api/products")]))
    _, ph = analyze(tmp_path, run, PRODUCTS)
    assert (flow_row(ph, 1)["call"], flow_row(ph, 1)["count"]) == ("POST /flags/Resolve", None)
    # two own calls in the file: the mutating one, as before
    run = product_run(step("A", "a", [call("POST", "/api/cart"), call("GET", "/api/products/{id}")]))
    _, ph = analyze(tmp_path, run, PRODUCTS)
    assert flow_row(ph, 1)["of"] == "POST /api/cart"
