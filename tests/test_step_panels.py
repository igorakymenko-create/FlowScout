"""Step panels (every step click opens one) and what a step that only reads the page says about itself."""
import json

from flowscout import flow_map
from tests.test_blast import fp, make_run, step
from tests.test_flow_map import (COMMON, broke, build, by_label, fixture_run, heat_file, page, shop, shop_run, verify_file, with_pairs)  # noqa: F401


def call(m, path, **extra):
    return {"method": m, "path": path, "status": 200, "count": 1, **extra}


def currency_run(flag=True):
    """Open the cart, and two options of one currency control: each re-reads the cart (carrying the chosen value, if `flag`) and the recommendations."""
    f = lambda: with_pairs(fp(COMMON + ["cart", "recommendation"], instances=[]), [])          # noqa: E731
    cart, recs = call("GET", "/api/cart"), call("GET", "/api/recommendations")
    picks = []
    for value in ("ZAR", "ISK"):
        t = step(f'Select "{value}" in "dropdown"', f(), [{**cart, **({"carries_choice": True} if flag else {})}, recs], sig=f"pick-{value}")
        t.is_choice = True
        t.replay_meta = json.dumps({"tag": "select", "type": "select-option", "selectName": "currency_code", "selectValue": value})
        picks.append(t)
    return make_run([step("Open cart", f(), [cart], sig="cart")], [picks[0]], [picks[1]])


def test_a_step_whose_requests_carry_the_chosen_value_says_so_and_has_no_count_of_its_own(tmp_path):
    data = shop(tmp_path, run=currency_run())
    s = by_label(data)["Select \"ZAR\" in \"dropdown\""]
    assert s["heat"] is None and s["carries"] == {"GET /api/cart"}
    assert s["number"] == "reloads page data with the chosen value"
    assert s["what"].startswith("Reloads cart with the chosen value. It also reads recommendations. This request is made 4,100 times in ")
    assert s["what"].endswith(" across all pages; how many come from this step is not known, so the step has no count of its own.")
    assert "called 4,100" not in s["what"] and "4100 calls" not in s["what"]               # never a count of the step itself
    html = flow_map.render(data)
    assert "no own action" not in html and ">reloads page data with the chosen value</text>" in html
    assert s["what"] in html                                                          # the tooltip of the card says it in full


def test_without_the_flag_it_says_what_it_knows_and_not_that_the_value_is_carried(tmp_path):
    data = shop(tmp_path, run=currency_run(flag=False))
    s = by_label(data)["Select \"ZAR\" in \"dropdown\""]
    assert s["number"] == "page reads: no count of its own"
    assert s["what"].startswith("Reads cart and recommendations (page data). This request is made 4,100 times in ")
    assert "chosen value" not in s["what"]


def test_two_counted_reads_are_given_as_counts_across_all_pages_each_with_its_name(tmp_path):
    from tests.test_flow_map import FILE_ROUTES
    routes = FILE_ROUTES + [{"method": "GET", "route": "/api/recommendations", "count": 661}]
    data = flow_map.build([("r", currency_run(), "d")], heat_file=heat_file(tmp_path, routes=routes))
    s = by_label(data)["Select \"ZAR\" in \"dropdown\""]
    assert s["what"].startswith("Reloads cart with the chosen value. It also reads recommendations. These requests are made 4,100 (cart) and 661 (recommendations) times in ")
    assert "how many come from this step is not known" in s["what"]


def test_a_service_used_by_every_page_is_marked_in_the_panel_with_why_its_line_is_missing(page, tmp_path):
    out = tmp_path / "m.html"
    flow_map.write(out, [("r", shop_run(), "d")], heat_file=heat_file(tmp_path))
    pg = page[0].context.browser.new_page(viewport={"width": 1700, "height": 900})
    pg.goto(out.as_uri())
    pg.click(".step >> nth=1", force=True)
    text = pg.inner_text("#panel")
    hidden = pg.eval_on_selector_all("path.edge.every", "els => els.filter(e => getComputedStyle(e).display === 'none').length")
    assert hidden > 0 and "used by every page (its lines are hidden; turn them on with the toggle" in text
    pg.click("#everylinks")
    pg.click(".step >> nth=1", force=True)
    pg.click(".step >> nth=1", force=True)
    assert "its lines are shown" in pg.inner_text("#panel")
    pg.close()


def test_no_step_number_changes_because_of_the_flag(tmp_path):
    with_flag, without = shop(tmp_path, run=currency_run()), shop(tmp_path, run=currency_run(flag=False))
    assert [(x["label"], x["heat"]) for x in with_flag["steps"]] == [(x["label"], x["heat"]) for x in without["steps"]]
    assert with_flag["findings"] == without["findings"]
    assert all(x["heat"] is None for x in with_flag["steps"])


def test_a_steps_own_call_and_a_step_without_requests_keep_their_words(tmp_path):
    data = shop(tmp_path)
    s = by_label(data)
    assert s['Click "Place Order"']["what"].startswith("Makes its own call, POST /api/checkout: 3") or "POST /api/checkout" in s['Click "Place Order"']["what"]
    assert by_label(build())["Open cart"]["what"] and by_label(build())["Open cart"]["status"] == "observed"
    quiet = [x for x in build()["steps"] if x["status"] == "no_requests"]
    assert quiet and all(x["what"].startswith("This click sent no request to the backend;") for x in quiet)


def test_the_panel_data_of_a_step_has_what_happened_first_then_services_requests_number_faults_and_where_seen(tmp_path):
    v = verify_file(tmp_path, "service:cart", [broke(1)])
    data = flow_map.build([("r", currency_run(), "d")], heat_file=heat_file(tmp_path), verifies=[v])
    panels = flow_map._step_panels(data)
    assert list(panels[next(iter(panels))]) == ["label", "page", "what", "comps", "crit", "crit_note", "requests", "number", "faults", "seen", "group"]
    zar = panels[by_label(data)["Select \"ZAR\" in \"dropdown\""]["id"]]
    assert [(r["call"], r["carries"], r["own"], r["number"]) for r in zar["requests"]] == [("GET /api/cart", True, False, False),
                                                                                           ("GET /api/recommendations", False, False, False)]
    assert "service:cart" in zar["comps"] and zar["group"]["label"] == "Select currency_code (2 options)"
    assert zar["group"]["members"] == ['Select "ZAR" in "dropdown"', 'Select "ISK" in "dropdown"']
    assert zar["number"] == ["no number: its calls are reads of the page, not of one object, so not this step's own: GET /api/cart"]   # recommendations is not in the file's routes
    assert zar["seen"] == [{"run": "r", "flows": [2]}]


def test_a_request_is_never_shown_with_a_query_string(tmp_path):
    run = currency_run()
    run.flows[0].transitions[0].api_calls = [call("GET", "/api/cart?token=SECRET-Q-1"), call("POST", "/api/x?pw=SECRET-Q-2")]
    data = shop(tmp_path, run=run)
    html = flow_map.render(data)
    assert "SECRET-Q-1" not in html and "SECRET-Q-2" not in html


def test_in_the_browser_every_step_opens_a_panel_a_second_click_closes_it_and_a_service_click_replaces_it(page, tmp_path):
    v = verify_file(tmp_path, "service:cart", [broke(1)], name="x")
    out = tmp_path / "m.html"
    flow_map.write(out, [("r", currency_run(), "d")], verifies=[v])
    pg = page[0].context.browser.new_page(viewport={"width": 1700, "height": 900})
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.goto(out.as_uri())
    ids = pg.eval_on_selector_all(".step", "els => els.map(e => e.getAttribute('data-step'))")
    assert len(ids) == 3
    for sid in ids:
        pg.click(f'.step[data-step="{sid}"]', force=True)
        text = pg.inner_text("#panel")
        assert pg.eval_on_selector(f'.step[data-step="{sid}"]', "e => e.classList.contains('sel')")
        assert pg.eval_on_selector_all(".step.sel", "els => els.length") == 1
        order = [text.index(x) for x in ("Services touched", "Requests", "The number", "Fault verdicts", "Where it was seen")]
        assert order == sorted(order) and text.index("Services touched") > text.index(pg.inner_text("#panel p:nth-of-type(2)")[:20])
        pg.click(f'.step[data-step="{sid}"]', force=True)                                  # the same step again: closed
        assert "Services touched" not in pg.inner_text("#panel") and pg.eval_on_selector_all(".step.sel", "els => els.length") == 0
        assert pg.eval_on_selector_all(".dim", "els => els.length") == 0
    zar = pg.eval_on_selector(".step:has(text.lbl:text-is('▸ Select \"ZAR\" in \"dropdown\"'))", "e => e.getAttribute('data-step')")
    pg.click(f'.step[data-step="{zar}"]', force=True)
    text = pg.inner_text("#panel")
    assert text.index("Reloads cart with the chosen value") < text.index("Services touched") and "Group" in text and 'Select "ISK" in "dropdown"' in text
    assert pg.eval_on_selector_all(".step.dim", "els => els.length") == len(ids) - 1          # the other steps step back
    assert pg.eval_on_selector(f'.step[data-step="{zar}"]', "e => e.classList.contains('dim')") is False
    other = [i for i in ids if i != zar][0]
    pg.click(f'.step[data-step="{other}"]', force=True)                                   # another step: the selection moves
    assert pg.eval_on_selector_all(".step.sel", "els => els.length") == 1 and not pg.eval_on_selector(f'.step[data-step="{zar}"]', "e => e.classList.contains('sel')")
    pg.click(f'.step[data-step="{zar}"]', force=True)
    pg.click("#panel .cl >> nth=0", force=True)                                           # a service named in the panel: that service's panel
    assert pg.eval_on_selector_all(".step.sel", "els => els.length") == 0 and "Component" not in pg.inner_text("#panel h2")
    assert pg.eval_on_selector_all(".comp.sel, .cbox.sel", "els => els.length") + pg.eval_on_selector_all(".dim", "els => els.length") > 0
    assert not errors
    pg.close()
