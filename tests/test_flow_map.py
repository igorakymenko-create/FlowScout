"""`flowscout map`: every component of the footprints is on the page and nothing else, heat numbers are the heat
file's, what was not observed is drawn and says so, the same input gives the same bytes, nothing leaves the page."""
import json
import re

import pytest

from flowscout import blast, flow_map
from flowscout.cli import main
from flowscout.models import Flow, FlowStatus, Risk, RunResult, StateNode, Transition

from tests.test_blast import fp, make_run, step

KAFKA = [{"system": "kafka", "destination": "orders"}]


def fixture_run():
    """flow 1: a page open + a complete step; flow 2: a partial step and a step with no trace ids."""
    complete = fp(["frontend", "cart", "checkout"], instances=["postgresql@db:5432"], dbs=["postgresql"], messaging=KAFKA)
    complete["client_services"] = ["frontend-web"]
    partial = fp(["frontend", "recommendation"], status="partial", instances=[], found=1, total=2)
    run = make_run([step("Open cart", complete), step("Place order", complete, sig="place-order")],
                   [step("Open shop", partial, sig="open-shop"), step("Click about", None, ids=None, sig="click-about")])
    return run


def comps_on_page(html):
    return {m for m in re.findall(r'<g class="comp [a-z]+" data-comp="([^"]+)"', html)}


def test_every_component_of_the_footprints_is_on_the_map_and_no_other():
    run = fixture_run()
    expected = set()
    for f in run.flows:
        for t in f.transitions:
            if t.backend_footprint:
                expected |= blast.footprint_components(t.backend_footprint)
    html = flow_map.render(flow_map.build([("r", run)]))
    assert comps_on_page(html) == expected
    assert "service:frontend-web" not in html and "frontend-web" in html           # client telemetry apart, not a component
    assert "client" in html and 'id="client"' in html


def test_not_observed_steps_are_drawn_grey_and_say_why():
    data = flow_map.build([("r", fixture_run())])
    html = flow_map.render(data)
    by = {s["label"]: s for s in data["steps"]}
    assert by["Open cart"]["observed"] and not by["Open shop"]["observed"] and not by["Click about"]["observed"]
    assert html.count('class="step grey"') == 2
    assert "not observed: no trace ids" in html          # nothing seen
    assert "partial: " in html                            # something seen, not everything
    # a partial reading keeps its positive sightings (dashed edges), the no-trace step has none
    assert re.search(r'class="edge partial" data-step="%s" data-comp="service:recommendation"' % by["Open shop"]["id"], html)
    assert not re.search(r'data-step="%s" data-comp' % by["Click about"]["id"], html)


def test_a_queue_carries_the_blind_spot_note_and_the_page_says_what_it_does_not_show():
    html = flow_map.render(flow_map.build([("r", fixture_run())]))
    assert "consumers in separate traces, not in the footprint" in html
    assert "What this map does not show" in html and "TOUCHES" in html


def heat_run(counts):
    """two observed steps; production_heat as heat.analyze writes it (only the keys the map reads)."""
    run = fixture_run()
    rows = []
    for label, flow_id, count, conf in counts:
        rows.append({"label": label, "flows": [flow_id], "call": "GET /x", "count": count, "confidence": conf,
                     "route": "/x", "shared_by": 0, "note": ""})
    run.production_heat = {"source": "tempo test", "period": {"from": "2026-01-01T00:00:00Z", "to": "2026-01-01T01:00:00Z"},
                           "sampled": False, "warnings": [], "steps": rows}
    return run


def test_edge_weights_are_the_heat_numbers_and_an_unmatched_step_is_dotted_not_zero():
    run = heat_run([("Open cart", 1, 900, "high"), ("Open shop", 2, 40, "medium")])      # "Place order": no row
    data = flow_map.build([("r", run)])
    html = flow_map.render(data)
    by = {s["label"]: s["id"] for s in data["steps"]}
    counts = {sid: set(re.findall(r'data-step="%s" data-comp="[^"]+" data-count="(\d*)" data-rank="(\d*)"' % sid, html))
              for sid in by.values()}
    assert counts[by["Open cart"]] == {("900", "1")}
    assert counts[by["Open shop"]] == {("40", "2")}
    assert counts[by["Place order"]] == {("", "")}                              # unmatched: empty, never "0"
    assert 'data-count="0"' not in html
    assert re.search(r'class="edge nomatch" data-step="%s"' % by["Place order"], html)
    assert "no production match" in html
    w = lambda sid: float(re.search(r'data-step="%s"[^>]*stroke-width="([\d.]+)"' % sid, html).group(1))   # noqa: E731
    assert w(by["Open cart"]) > w(by["Open shop"]) > w(by["Place order"]) > 0


def test_without_a_heat_file_the_page_says_so_and_draws_no_heat():
    html = flow_map.render(flow_map.build([("r", fixture_run())]))
    assert "no heat file" in html and "wider = higher production rank" not in html and "nomatch" not in html.split("</style>")[1]


def test_the_same_input_gives_the_same_bytes():
    a = flow_map.render(flow_map.build([("r", fixture_run())]))
    b = flow_map.render(flow_map.build([("r", fixture_run())]))
    assert a == b and a.encode() == b.encode()


def test_nothing_is_fetched_and_no_request_data_or_query_value_is_on_the_page():
    run = fixture_run()
    run.flows[0].transitions[0].api_calls = [{"method": "POST", "path": "/api/x?token=SECRET123", "status": 200,
                                              "request_body": "password=hunter2"}]
    run.flows[0].transitions[0].action_label = 'Open cart "?session=SECRET456"'
    html = flow_map.render(flow_map.build([("r", run)]))
    for banned in ("SECRET123", "hunter2", "request_body"):
        assert banned not in html
    assert not re.search(r'(src|href)\s*=|url\(|<link|@import|fetch\(|XMLHttpRequest|import\(', html)
    assert "http://" not in html.replace("http://www.w3.org/2000/svg", "")        # only the SVG namespace string


def verify_file(tmp_path, component, run_dir, flows):
    path = tmp_path / ("verify-" + component.replace(":", "_") + ".json")
    path.write_text(json.dumps({"format": "flowscout-verify/1", "component": component,
                                "inputs": {"reference": {"run": str(run_dir)}},
                                "summary": {"verdicts": {"confirmed": 1}}, "flows": flows}), encoding="utf-8")
    return path


def test_a_verify_file_colours_only_steps_that_touch_the_component(tmp_path):
    run = fixture_run()
    path = verify_file(tmp_path, "service:checkout", "dirA",
                       [{"flow_id": 1, "verdict": "confirmed", "impact": "broken"},
                        {"flow_id": 2, "verdict": "consistent", "impact": ""}])
    data = flow_map.build([("dirA", run)], verifies=[path])
    v = data["verify"][0]
    assert v["matched"] and v["component"] == "service:checkout"
    by = {s["label"]: s["id"] for s in data["steps"]}
    assert v["steps"][by["Place order"]]["verdict"] == "confirmed" and v["steps"][by["Open cart"]]["impact"] == "broken"
    assert v["steps"][by["Open shop"]]["verdict"] == "consistent"                # the flow's verdict, drawn only where touched (script)
    html = flow_map.render(data)
    assert "service:checkout" in html and "Failure layer" in html


def test_a_verify_file_of_another_run_is_said_not_drawn(tmp_path):
    data = flow_map.build([("dirA", fixture_run())],
                          verifies=[verify_file(tmp_path, "service:cart", "elsewhere", [{"flow_id": 1, "verdict": "silent", "impact": ""}])])
    assert not data["verify"][0]["matched"]
    assert "no run given matches" in flow_map.render(data)


def test_two_runs_on_one_map_merge_the_same_step_and_keep_both(tmp_path):
    a, b = fixture_run(), make_run([step("Open cart", fp(["payment"], instances=[], dbs=[]))])
    data = flow_map.build([("a", a), ("b", b)])
    cart = [s for s in data["steps"] if s["label"] == "Open cart"]
    assert len(cart) == 1 and {"service:payment", "service:cart"} <= cart[0]["components"]
    assert sorted(cart[0]["flows"]) == ["a", "b"]


def test_the_command_writes_the_page_from_flows_json(tmp_path, capsys):
    d = tmp_path / "run"
    d.mkdir()
    (d / "flows.json").write_text(json.dumps(fixture_run().to_json()), encoding="utf-8")
    out = tmp_path / "map.html"
    main(["map", "--run", str(d), "--out", str(out)])
    assert out.read_text(encoding="utf-8").startswith("<!DOCTYPE html>")
    assert "step(s)" in capsys.readouterr().err
    with pytest.raises(SystemExit) as e:
        main(["map", "--run", str(tmp_path / "nope"), "--out", str(out)])
    assert e.value.code == 2


def test_a_duplicate_flow_is_not_drawn():
    run = make_run([step("Open cart", fp(["cart"], instances=[], dbs=[]))],
                   dup=[[step("Only in the duplicate", fp(["ghost"], instances=[], dbs=[]), sig="dup")]])
    html = flow_map.render(flow_map.build([("r", run)]))
    assert "ghost" not in html and "Only in the duplicate" not in html


def test_verify_layers_are_listed_by_component_and_a_closing_tag_cannot_leave_the_data(tmp_path):
    p1 = verify_file(tmp_path, "service:b", "d", [])
    (tmp_path / "v2.json").write_text(json.dumps({"component": "</script><b>", "inputs": {"reference": {"run": "d"}},
                                                  "summary": {"verdicts": {}}, "flows": []}), encoding="utf-8")
    data = flow_map.build([("d", fixture_run())], verifies=[tmp_path / "v2.json", p1, verify_file(tmp_path, "service:a", "d", [])])
    assert [v["component"] for v in data["verify"]] == ["</script><b>", "service:a", "service:b"]
    assert flow_map.render(data).count("</script>") == 2          # the data block's and the page script's own


def test_the_bytes_do_not_depend_on_the_hash_seed(tmp_path):
    import subprocess, sys, pathlib
    d = tmp_path / "run"
    d.mkdir()
    (d / "flows.json").write_text(json.dumps(fixture_run().to_json()), encoding="utf-8")
    root = pathlib.Path(__file__).resolve().parents[1]
    outs = []
    for seed in ("1", "2", "3"):
        out = tmp_path / f"m{seed}.html"
        subprocess.run([sys.executable, "-m", "flowscout.cli", "map", "--run", str(d), "--out", str(out)],
                       check=True, cwd=root, env={**__import__("os").environ, "PYTHONHASHSEED": seed}, capture_output=True)
        outs.append(out.read_bytes())
    assert outs[0] == outs[1] == outs[2]
