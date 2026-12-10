"""Stage 5a: blast radius as an UPPER estimate. Touched / not touched /
unknown, the units an operator can stop, and the wording that keeps "depends"
for the verdict of a run with the component broken."""
import json

import pytest

from flowscout import blast
from flowscout.cli import main
from flowscout.identity import flow_identity
from flowscout.models import Flow, FlowStatus, Risk, RunResult, StateNode, Transition
from flowscout.report import render_html


def fp(services=(), status="complete", dbs=(), instances=None, unaddressed=(), messaging=(), found=1, total=1):
    out = {"status": status, "services": list(services), "db_systems": list(dbs), "messaging": list(messaging),
           "span_count": 10, "error_spans": 0, "traces_found": found, "traces_total": total}
    if instances is not None:
        out["db_instances"], out["db_unaddressed"] = list(instances), list(unaddressed)
        out["client_services"], out["client_span_count"] = [], 0         # a footprint read by the current reader
    return out


def step(label, footprint, calls=None, ids=("t1",), outcome="ok", sig=None):
    t = Transition(from_fp="s1", to_fp="s2", action_label=label, action_norm_signature=sig or label.lower().replace(" ", "-"),
                   risk=Risk.MUTATING, trace_ids=list(ids) if ids is not None else None, outcome=outcome,
                   backend_footprint=footprint, api_calls=calls)
    return t


def make_run(*flows_steps, dup=()):
    run = RunResult(project="p", start_url="https://app.test/", config={"allowed_domains": ["app.test"], "limits": {}})
    run.states["s1"] = StateNode(fingerprint="s1", url_pattern="https://app.test/", raw_url="https://app.test/", title="h", candidates=[])
    for i, steps in enumerate(flows_steps, 1):
        run.flows.append(Flow(id=i, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=list(steps)))
    for j, steps in enumerate(dup, len(flows_steps) + 1):
        run.flows.append(Flow(id=j, status=FlowStatus.DUPLICATE, duplicate_of=1, dedup_reason="", transitions=list(steps)))
    return run


def comp(b, cid):
    return next(c for c in b["components"] if c["id"] == cid)


def three_flow_run():
    browse = step("Browse", fp(["frontend", "ad", "cart"]), ids=("a",))
    pay = step("Place order", fp(["frontend", "payment", "checkout"]), ids=("b",))
    flaky = step("Open cart", fp(["frontend"], status="partial", found=1, total=2), ids=("c",))
    return make_run([browse], [pay], [flaky])


# ------------------------------------------------------- the three groups

def test_touched_not_touched_and_unknown_are_kept_apart():
    c = comp(blast.analyze(three_flow_run()), "service:payment")
    assert c["touched"] == [2] and c["untouched"] == [1] and c["unknown"] == [3]
    assert (c["touched_total"], c["untouched_total"], c["unknown_total"]) == (1, 1, 1)


def test_absence_in_a_partial_reading_is_not_evidence_but_a_sighting_in_one_is():
    partial = step("Open cart", fp(["frontend", "payment"], status="partial", found=1, total=2), ids=("c",))
    b = blast.analyze(make_run([step("Browse", fp(["frontend"]), ids=("a",))], [partial]))
    assert comp(b, "service:payment")["touched"] == [2]
    assert comp(b, "service:frontend")["touched"] == [1, 2]


@pytest.mark.parametrize("t,why", [
    (step("X", None, ids=None), "no trace ids"),
    (step("X", None, ids=("t",)), "footprint not read"),
    (step("X", {"status": "not_found", "traces_found": 0, "traces_total": 1}), "no trace found"),
    (step("X", None, ids=None, outcome="skipped"), "not executed"),
    (step("X", fp(["frontend"], found=1, total=2)), "partial reading"),
])
def test_a_step_that_cannot_prove_absence_makes_the_flow_unknown(t, why):
    run = make_run([step("Browse", fp(["frontend", "ad"]), ids=("a",))], [t, step("Y", fp(["frontend"]), ids=("z",))])
    b = blast.analyze(run)
    assert comp(b, "service:ad")["unknown"] == [2] and comp(b, "service:ad")["touched"] == [1]
    assert why in " ".join(comp(b, "service:ad")["unknown_because"]) + " " + " ".join(b["steps_unreliable_because"])


def test_a_complete_trace_of_a_request_that_had_not_finished_proves_no_absence_but_keeps_its_sightings():
    pending = [{"method": "POST", "path": "/api/checkout", "status": None, "count": 1, "pending": True}]
    t = step("Place order", fp(["frontend", "frontend-proxy"]), calls=pending, ids=("p",))
    b = blast.analyze(make_run([step("Browse", fp(["frontend", "payment"]), ids=("a",))], [t]))
    assert comp(b, "service:payment")["unknown"] == [2]          # the checkout may well have reached payment
    assert "request had not finished" in b["steps_unreliable_because"]
    assert comp(b, "service:frontend")["touched"] == [1, 2]


def test_duplicate_flows_are_not_counted():
    b = blast.analyze(make_run([step("A", fp(["frontend"]), ids=("a",))], dup=[[step("B", fp(["frontend", "ad"]), ids=("b",))]]))
    assert b["flows"] == 1 and all(c["id"] != "service:ad" for c in b["components"])


def test_no_footprint_at_all_is_an_error_that_says_what_to_do():
    with pytest.raises(blast.BlastError, match="otel_backend"):
        blast.analyze(make_run([step("A", None, ids=None)]))


# --------------------------------------------------------- the units

def test_a_database_with_an_address_is_the_unit_and_the_kind_alone_is_not():
    t = step("Add", fp(["cart"], dbs=["redis"], instances=["redis@valkey-cart:6379"], unaddressed=[]), ids=("a",))
    ids = {c["id"] for c in blast.analyze(make_run([t]))["components"]}
    assert "db:redis@valkey-cart:6379" in ids and "db:redis" not in ids


def test_a_database_without_an_address_stays_coarse_and_is_marked():
    old = step("Add", fp(["cart"], dbs=["redis"]), ids=("a",))                 # a footprint read before addresses existed
    b = blast.analyze(make_run([old]))
    assert comp(b, "db:redis")["coarse"] is True
    mixed = step("Add", fp(["cart"], dbs=["redis"], instances=["redis@h:6379"], unaddressed=["redis"]), ids=("b",))
    ids = {c["id"] for c in blast.analyze(make_run([mixed]))["components"]}
    assert {"db:redis@h:6379", "db:redis"} <= ids


def test_a_queue_is_system_and_destination_and_a_missing_destination_is_a_question_mark():
    t = step("Order", fp(["checkout"], messaging=[{"system": "kafka", "destination": "orders"}, {"system": "kafka", "destination": ""}]), ids=("a",))
    ids = {c["id"] for c in blast.analyze(make_run([t]))["components"]}
    assert {"queue:kafka:orders", "queue:kafka:?"} <= ids


# --------------------------------------------------------- the weights

def heat_for(run, rows):
    run.production_heat = {"flows": rows}
    return run


def test_weight_counts_each_production_route_once_and_only_trusted_matches():
    run = make_run([step("A", fp(["frontend", "payment"]), ids=("a",))], [step("B", fp(["frontend", "payment"]), ids=("b",))],
                   [step("C", fp(["frontend", "payment"]), ids=("c",))])
    row = lambda i, count, conf, route="/api/x": {"flow_id": i, "count": count, "confidence": conf, "call": "GET /api/x", "route": route}
    heat_for(run, [row(1, 100, "high"), row(2, 100, "medium"), row(3, 5000, "low", route="/page")])
    c = comp(blast.analyze(run), "service:payment")
    assert c["weight"] == 100 and c["weighted_flows"] == 2          # shared route once; the low match carries no weight


def test_a_shared_call_carries_no_weight_a_step_specific_one_does():
    run = make_run([step("A", fp(["frontend", "payment"]), ids=("a",))], [step("B", fp(["frontend", "ad"]), ids=("b",))])
    row = lambda i, count, conf: {"flow_id": i, "count": count, "confidence": conf, "call": "GET /api/x", "route": f"/api/{i}"}
    heat_for(run, [row(1, 152, "shared"), row(2, 43, "high")])
    b = blast.analyze(run)
    assert comp(b, "service:payment")["weight"] is None and comp(b, "service:ad")["weight"] == 43


def test_components_are_ranked_by_weight_unweighted_last():
    run = make_run([step("A", fp(["frontend", "payment"]), ids=("a",))], [step("B", fp(["frontend", "ad"]), ids=("b",))])
    heat_for(run, [{"flow_id": 1, "count": 7, "confidence": "high", "call": "POST /api/pay", "route": "/api/pay"}])
    b = blast.analyze(run)
    assert [c["id"] for c in b["components"] if c["weight"] is not None] == ["service:frontend", "service:payment"]
    assert [comp(b, "service:frontend")["rank"], comp(b, "service:payment")["rank"]] == [1, 2]
    assert comp(b, "service:ad")["weight"] is None and comp(b, "service:ad")["rank"] is None
    assert b["components"][-1]["weight"] is None


def test_without_heat_nothing_is_weighted_and_the_report_says_so():
    run = three_flow_run()
    run.blast = blast.analyze(run)
    assert all(c["weight"] is None for c in run.blast["components"])
    assert "No production heat was imported" in render_html(run)


def test_a_component_nearly_every_flow_touches_is_flagged():
    flows = [[step(f"S{i}", fp(["frontend", "payment"] if i == 0 else ["frontend"]), ids=(f"i{i}",))] for i in range(5)]
    b = blast.analyze(make_run(*flows))
    assert comp(b, "service:frontend")["ubiquitous"] is True and comp(b, "service:payment")["ubiquitous"] is False


# ------------------------------------------------- context only, careful words

def test_blast_changes_nothing_a_fingerprint_or_identity_reads():
    run = three_flow_run()
    before_ids = [flow_identity(f, run.states) for f in run.flows]
    before = run.to_json()
    run.blast = blast.analyze(run)
    after = run.to_json()
    assert after.pop("blast")
    assert after == before and [flow_identity(f, run.states) for f in run.flows] == before_ids


def test_nothing_that_decides_identity_imports_blast():
    import pathlib
    root = pathlib.Path(blast.__file__).parent
    for name in ("fingerprint", "identity", "change_detection", "semantic_dedup", "project_state", "crawler", "actions"):
        text = (root / (name + ".py")).read_text(encoding="utf-8")
        assert "blast" not in text, name


def test_the_report_says_touched_and_never_depends():
    run = three_flow_run()
    run.blast = blast.analyze(run)
    html = render_html(run)
    section = html[html.index("Blast radius"):]
    section = section[:section.index("</table>")]
    assert "Touched is not needed" in section and "upper estimate" in section.lower()
    assert "depend" not in section.lower()


def test_a_component_name_is_escaped_in_the_report():
    run = make_run([step("A", fp(["<script>alert(1)</script>"]), ids=("a",))])
    run.blast = blast.analyze(run)
    assert "<script>alert(1)</script>" not in render_html(run)


def test_blast_survives_a_round_trip_and_a_reload_gives_the_same_answer():
    run = three_flow_run()
    run.blast = blast.analyze(run)
    back = RunResult.from_json(json.loads(json.dumps(run.to_json())))
    assert back.blast == run.blast and blast.analyze(back) == run.blast


def test_an_unknown_component_names_the_known_ones_and_the_unreliable_steps():
    b = blast.analyze(three_flow_run())
    with pytest.raises(blast.BlastError) as exc:
        blast.component_detail(b, "service:nope")
    assert "service:payment" in str(exc.value) and "not read completely" in str(exc.value)


# --------------------------------------------------------------- the CLI

def run_dir(tmp_path, run):
    d = tmp_path / "run"
    d.mkdir()
    (d / "flows.json").write_text(json.dumps(run.to_json()), encoding="utf-8")
    return d


def test_cli_detail_selects_a_component_and_writes_blast_json(tmp_path, capsys):
    d = run_dir(tmp_path, three_flow_run())
    main(["blast", "--run", str(d), "--component", "service:payment"])
    err = capsys.readouterr().err
    assert "UPPER estimate" in err and "touched 1, unknown 1, negatives 1 of 5 asked (seed 0, 1 eligible)" in err
    sel = json.loads((d / "blast.json").read_text(encoding="utf-8"))
    assert sel["component"]["id"] == "service:payment" and sel["component"]["touched"] == [2]
    assert json.loads((d / "flows.json").read_text(encoding="utf-8"))["blast"]["components"]


def test_cli_stops_cleanly_without_footprints_or_with_a_wrong_component(tmp_path, capsys):
    d = run_dir(tmp_path, make_run([step("A", None, ids=None)]))
    with pytest.raises(SystemExit) as exc:
        main(["blast", "--run", str(d)])
    assert exc.value.code == 2 and "blast:" in capsys.readouterr().err
    d2 = tmp_path / "run2"
    d2.mkdir()
    (d2 / "flows.json").write_text(json.dumps(three_flow_run().to_json()), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        main(["blast", "--run", str(d2), "--component", "service:nope"])
    assert exc.value.code == 2
    assert not (d2 / "blast.json").exists()


def test_copies_of_one_step_that_were_read_differently_keep_the_better_reading_either_way():
    for first, second in ((None, fp(["frontend", "payment"])), (fp(["frontend", "payment"]), None)):
        a, b = step("Pay", first, ids=("x",)), step("Pay", second, ids=("x",))
        res = blast.analyze(make_run([a], [b]))
        assert res["steps"] == 1 and res["steps_reliable"] == 1
        assert comp(res, "service:payment")["touched"] == [1, 2]


def test_a_component_name_must_match_exactly():
    b = blast.analyze(three_flow_run())
    for partial in ("service:pay", "payment", "service:"):
        with pytest.raises(blast.BlastError):
            blast.component_detail(b, partial)


# ------------------------------------------------ found by the code review of 5a

def test_a_request_the_browser_cancelled_still_counts_as_unfinished_so_it_cannot_prove_absence():
    from flowscout.otel import unfinished_calls
    cancelled = step("Go", fp(["frontend"]), calls=[{"method": "POST", "path": "/api/checkout", "status": None, "count": 1,
                                                       "failed": True, "aborted": True}], ids=("a",))
    assert unfinished_calls(cancelled) == ["POST /api/checkout (cancelled by the browser)"]
    b = blast.analyze(make_run([step("Browse", fp(["frontend", "ad"]), ids=("z",))], [cancelled]))
    assert comp(b, "service:ad")["unknown"] == [2] and comp(b, "service:ad")["untouched"] == []     # the server may still have been working


def test_a_coarse_database_unit_is_touched_by_a_flow_whose_spans_carried_an_address():
    coarse = step("A", fp(["cart"], dbs=["redis"]), ids=("a",))                                   # no address on these spans
    addressed = step("B", fp(["cart"], dbs=["redis"], instances=["redis@valkey-cart:6379"], unaddressed=[]), ids=("b",))
    b = blast.analyze(make_run([coarse], [addressed]))
    assert comp(b, "db:redis")["touched"] == [1, 2] and comp(b, "db:redis")["untouched"] == []
    assert comp(b, "db:redis@valkey-cart:6379")["touched"] == [2]


def test_weight_counts_a_route_once_whatever_the_wording_of_the_call_and_twice_for_two_methods():
    run = make_run([step("A", fp(["frontend", "payment"]), ids=("a",))], [step("B", fp(["frontend", "payment"]), ids=("b",))],
                   [step("C", fp(["frontend", "payment"]), ids=("c",))])
    heat_for(run, [{"flow_id": 1, "count": 5000, "confidence": "medium", "call": "GET /cart", "route": "/cart"},
                   {"flow_id": 2, "count": 5000, "confidence": "high", "call": "page /cart", "route": "/cart"},
                   {"flow_id": 3, "count": 200, "confidence": "high", "call": "POST /cart", "route": "/cart"}])
    assert comp(blast.analyze(run), "service:payment")["weight"] == 5200


def test_ubiquitous_needs_a_run_big_enough_to_mean_something():
    assert comp(blast.analyze(three_flow_run()), "service:frontend")["ubiquitous"] is False
    flows = [[step(f"S{i}", fp(["frontend"]), ids=(f"i{i}",))] for i in range(5)]
    assert comp(blast.analyze(make_run(*flows)), "service:frontend")["ubiquitous"] is True


def test_a_report_rewritten_after_the_heat_or_footprints_changed_does_not_keep_an_old_blast(tmp_path, capsys):
    run = three_flow_run()
    run.blast = blast.analyze(run)
    d = run_dir(tmp_path, run)
    heat_file = tmp_path / "h.json"
    heat_file.write_text(json.dumps({"routes": [{"method": "POST", "route": "/api/x", "count": 5}]}), encoding="utf-8")
    main(["heat", "--run", str(d), "--file", str(heat_file)])
    stored = json.loads((d / "flows.json").read_text(encoding="utf-8"))
    assert stored["blast"]["heat"] is True
    assert "No production heat was imported" not in (d / "report.html").read_text(encoding="utf-8")


def test_a_broken_heat_block_does_not_hide_behind_a_usage_style_message(tmp_path):
    run = three_flow_run()
    d = run_dir(tmp_path, run)
    data = json.loads((d / "flows.json").read_text(encoding="utf-8"))
    data["production_heat"] = {"flows": [{"flow_id": 1, "confidence": "high", "count": 3}]}          # no call / route
    (d / "flows.json").write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(KeyError):
        main(["blast", "--run", str(d)])


def test_two_spellings_of_one_database_server_are_one_unit():
    from flowscout.otel import parse_spans, reduce_footprint
    spans = parse_spans(json.dumps({"batches": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "cart"}}]},
        "scopeSpans": [{"spans": [
            {"traceId": "a" * 32, "spanId": "1" * 16, "name": "x", "kind": 3, "attributes": [
                {"key": "db.system", "value": {"stringValue": "redis"}}, {"key": "server.address", "value": {"stringValue": "valkey-cart"}},
                {"key": "server.port", "value": {"intValue": "6379"}}]},
            {"traceId": "a" * 32, "spanId": "2" * 16, "name": "y", "kind": 3, "attributes": [
                {"key": "db.system", "value": {"stringValue": "redis"}}, {"key": "server.address", "value": {"stringValue": "valkey-cart"}}]}]}]}]}))
    assert reduce_footprint(spans)["db_instances"] == ["redis@valkey-cart:6379"]


def test_a_footprint_from_before_addresses_is_named_as_such_not_as_spans_without_one():
    run = make_run([step("A", fp(["cart"], dbs=["redis"]), ids=("a",))])
    run.blast = blast.analyze(run)
    assert run.blast["legacy_footprints"] == 1
    assert "read before addresses were captured" in render_html(run)
    current = make_run([step("A", fp(["cart"], dbs=["redis"], instances=[], unaddressed=["redis"]), ids=("a",))])
    current.blast = blast.analyze(current)
    assert current.blast["legacy_footprints"] == 0 and "no address in the spans" in render_html(current)


def test_a_stored_estimate_that_cannot_be_recomputed_is_dropped_loudly_not_with_a_crash(tmp_path, capsys, monkeypatch):
    run = three_flow_run()
    run.blast = blast.analyze(run)
    d = run_dir(tmp_path, run)

    def broken(_run):
        raise TypeError("an unexpected shape")
    monkeypatch.setattr(blast, "analyze", broken)
    from flowscout.cli import _write_outputs
    loaded = RunResult.from_json(json.loads((d / "flows.json").read_text(encoding="utf-8")))
    _write_outputs(loaded, d, None)
    assert "blast radius dropped" in capsys.readouterr().err and "TypeError" not in (d / "report.html").read_text(encoding="utf-8")
    assert "blast" not in json.loads((d / "flows.json").read_text(encoding="utf-8"))


def test_the_blast_command_does_not_analyse_twice(tmp_path, monkeypatch):
    calls = []
    real = blast.analyze
    monkeypatch.setattr(blast, "analyze", lambda run: (calls.append(1), real(run))[1])
    d = run_dir(tmp_path, three_flow_run())
    main(["blast", "--run", str(d)])
    assert len(calls) == 1


# ------------------------------------------------------- the set a rerun replays (Stage 5b)

def big_run(n_plain=12):
    """One flow through payment, one that could not be read completely, n_plain complete ones without it."""
    pay = step("Place order", fp(["frontend", "payment"]), ids=("p",))
    flaky = step("Open cart", fp(["frontend"], status="partial", found=1, total=2), ids=("f",))
    plain = [[step(f"Browse {i}", fp(["frontend", "ad"]), ids=(f"t{i}",))] for i in range(n_plain)]
    return make_run([pay], [flaky], *plain)


def test_the_set_is_touched_unknown_and_a_sample_of_complete_not_touched():
    s = blast.flow_set(big_run(), "service:payment", negatives=4, seed=1)
    assert s["touched"] == [1] and s["unknown"] == [2]
    neg = s["negatives"]
    assert neg["requested"] == 4 and neg["seed"] == 1 and neg["available"] == 12 and len(neg["flows"]) == 4
    assert set(neg["flows"]) <= set(range(3, 15)), "negatives come only from flows read completely as not touching"
    assert 1 not in neg["flows"] and 2 not in neg["flows"]
    assert neg["flows"] == sorted(neg["flows"]), "listed in flow order, whatever order the draw came in"


def test_the_same_seed_gives_the_same_negatives_and_another_seed_can_differ():
    a = blast.flow_set(big_run(), "service:payment", negatives=4, seed=7)["negatives"]["flows"]
    b = blast.flow_set(big_run(), "service:payment", negatives=4, seed=7)["negatives"]["flows"]
    assert a == b
    others = {tuple(blast.flow_set(big_run(), "service:payment", negatives=4, seed=k)["negatives"]["flows"])
              for k in range(10)}
    assert len(others) > 1, "the seed must actually steer the draw"


def test_the_draw_does_not_depend_on_the_order_flows_are_listed_in():
    run = big_run()
    first = blast.flow_set(run, "service:payment", negatives=5, seed=3)["negatives"]["flows"]
    run.flows.reverse()
    assert blast.flow_set(run, "service:payment", negatives=5, seed=3)["negatives"]["flows"] == first


def test_fewer_eligible_flows_than_asked_uses_all_of_them_and_says_so():
    s = blast.flow_set(big_run(n_plain=2), "service:payment", negatives=5)
    assert s["negatives"]["flows"] == [3, 4] and "only 2" in s["negatives"]["note"]
    none = blast.flow_set(big_run(n_plain=0), "service:payment", negatives=5)
    assert none["negatives"]["flows"] == [] and none["negatives"]["note"]


def test_zero_negatives_is_allowed_and_a_negative_number_is_not():
    assert blast.flow_set(big_run(), "service:payment", negatives=0)["negatives"]["flows"] == []
    with pytest.raises(blast.BlastError, match="0 or more"):
        blast.flow_set(big_run(), "service:payment", negatives=-1)


def test_an_unknown_component_is_refused_with_the_known_ones_named():
    with pytest.raises(blast.BlastError, match="service:payment"):
        blast.flow_set(big_run(), "service:nope")


def test_the_set_carries_the_reference_it_was_drawn_from():
    run = big_run()
    run.run_id = "abc123"
    ref = blast.flow_set(run, "service:payment")["reference"]
    assert ref == {"run_id": "abc123", "structure_sha256": blast.structure_hash(run)}


# --- the structural hash: it moves with the structure and with nothing a later pass adds

def test_the_structure_hash_ignores_what_later_passes_add():
    run = big_run()
    before = blast.structure_hash(run)
    for f in run.flows:
        for t in f.transitions:
            t.backend_footprint = {"status": "complete", "services": ["something-else"], "span_count": 99}
    run.production_heat = {"flows": [{"flow_id": 1, "count": 5}]}
    run.blast = {"components": []}
    assert blast.structure_hash(run) == before


@pytest.mark.parametrize("change", ["replay_meta", "label", "signature", "to_fp", "outcome", "persona", "extra_flow",
                                    "run_id", "status"])
def test_the_structure_hash_moves_with_the_structure(change):
    run = big_run()
    before = blast.structure_hash(run)
    t = run.flows[0].transitions[0]
    if change == "replay_meta":
        t.replay_meta = '{"x": 1}'
    elif change == "label":
        t.action_label = "Something else"
    elif change == "signature":
        t.action_norm_signature = "other-signature"
    elif change == "to_fp":
        t.to_fp = "s9"
    elif change == "outcome":
        t.outcome = "error"
    elif change == "persona":
        run.flows[0].persona = "admin"
    elif change == "extra_flow":
        run.flows.append(Flow(id=99, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=[t]))
    elif change == "run_id":
        run.run_id = "other"
    elif change == "status":
        run.flows[0].status = FlowStatus.DUPLICATE
    assert blast.structure_hash(run) != before


def test_the_structure_hash_does_not_depend_on_the_order_of_flows():
    run = big_run()
    before = blast.structure_hash(run)
    run.flows.reverse()
    assert blast.structure_hash(run) == before


def test_the_structure_hash_survives_a_round_trip_through_flows_json():
    run = big_run()
    run.run_id = "r1"
    back = RunResult.from_json(json.loads(json.dumps(run.to_json())))
    assert blast.structure_hash(back) == blast.structure_hash(run)


def test_cli_writes_the_set_with_the_negatives_and_the_seed_asked_for(tmp_path, capsys):
    d = run_dir(tmp_path, big_run())
    main(["blast", "--run", str(d), "--component", "service:payment", "--negatives", "3", "--seed", "9"])
    err = capsys.readouterr().err
    assert "negatives 3 of 3 asked (seed 9, 12 eligible)" in err
    sel = json.loads((d / "blast.json").read_text(encoding="utf-8"))
    assert sel["set"]["negatives"]["seed"] == 9 and len(sel["set"]["negatives"]["flows"]) == 3
    assert sel["set"]["touched"] == [1] and sel["set"]["unknown"] == [2]
    again = blast.flow_set(RunResult.from_json(json.loads((d / "flows.json").read_text(encoding="utf-8"))),
                           "service:payment", 3, 9)
    assert again == sel["set"], "the file records exactly what a later draw with the same seed gives"


def test_cli_reports_a_short_pool(tmp_path, capsys):
    d = run_dir(tmp_path, big_run(n_plain=1))
    main(["blast", "--run", str(d), "--component", "service:payment"])
    assert "only 1 flow(s) were read completely" in capsys.readouterr().err


def test_without_a_component_no_blast_json_and_no_set_are_written(tmp_path):
    d = run_dir(tmp_path, big_run())
    main(["blast", "--run", str(d)])
    assert not (d / "blast.json").exists()
