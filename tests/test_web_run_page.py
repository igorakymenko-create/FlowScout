"""The Run, What was found and Changes tabs (part b), in a real browser against a real server and a local site."""
import json
import re
import urllib.error
import urllib.request

import pytest
from playwright.sync_api import sync_playwright

from flowscout import progress
from flowscout.web import runs as runs_module

from tests.test_run_stop import _call, _config, _serve, _state_bytes, _until, site  # noqa: F401 (site is a fixture)
from tests.test_web_new_page import FORM

TEXTS = FORM["texts"]
STAGES = (progress.STARTING, progress.WALKING, progress.SECOND_LOOK, progress.LANGUAGES, progress.COMPARING,
          progress.REPORT)
GROUPS = ("max_breadth_per_state", "max_depth", "max_states", "max_flows", "max_action_repeat", "excursion_max_depth",
          "choice_group_limit", "mutating", "destructive", "covered", "no_credentials", "other")


def test_every_name_the_server_can_send_has_its_words():
    missing = [f"stage_{s.replace(' ', '_')}" for s in STAGES] + [f"grp_{g}" for g in GROUPS] + [f"fix_{g}" for g in GROUPS]
    missing += [f"why_{w}" for w in ("stopped", "interrupted", "browser", "start_page", "sign_in_value", "no_browser",
                                     "other", "elsewhere", "setting")]
    missing += [f"kind_{k}" for k in ("resume", "resume_all", "combination", "pairwise")]
    missing += [f"out_{o}" for o in ("running", "done", "stopped", "interrupted", "browser", "failed")]
    missing += [f"{p}_{k}" for p in ("n", "h") for k in ("new", "changed", "missing", "failed", "not_reached")]
    assert not [k for k in missing if k not in TEXTS]


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


@pytest.fixture
def web(site, browser, tmp_path):
    (tmp_path / "configs").mkdir()
    proc, base = _serve(tmp_path)
    contexts, errors = [], []

    def page(**context):
        c = browser.new_context(viewport={"width": 1366, "height": 768}, **context)
        contexts.append(c)
        pg = c.new_page()
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.on("dialog", lambda d: d.accept())
        pg.goto(base)
        pg.wait_for_selector("#new")
        return pg

    def put(name, config):
        (tmp_path / "configs" / f"{name}.json").write_text(json.dumps(config, indent=2), encoding="utf-8")

    yield {"page": page, "put": put, "base": base, "work": tmp_path}
    site["slow"]["s"] = 0.0
    for operation in _call(base + "/api/active")[1]:
        _call(base + f"/api/runs/{operation['run_id']}/stop", {})
    _until(lambda: not _call(base + "/api/active")[1])
    for c in contexts:
        c.close()
    proc.terminate()
    proc.wait(10)
    assert errors == []


def open_run_tab(pg, name):
    pg.locator(f'button.open[data-file="{name}"]').click()
    pg.wait_for_selector("#save")
    pg.locator('[data-step="run"]').click()
    pg.wait_for_selector("#run")


def text(pg, selector="main"):
    shown = pg.locator(selector).inner_text()
    assert not re.search(r"\b(null|undefined|NaN)\b", shown), shown      # a part that was not there
    return shown


def test_a_run_from_the_page_to_its_result_and_its_changes(web, site):
    web["put"]("t", _config(site, limits={"max_breadth_per_state": 2}))
    pg = web["page"]()
    open_run_tab(pg, "t")
    pg.locator("#run").click()
    pg.wait_for_selector("#live-block")
    pg.wait_for_function("document.title.includes('paths - FlowScout')")
    pg.wait_for_selector("#see-found", timeout=90000)
    assert pg.title() == "Done - FlowScout" and "Done" in text(pg, "#live-chip")
    assert "ended: Done" in pg.locator("#announce").inner_text()
    pg.locator("#see-found").click()
    pg.wait_for_selector("#headline")
    assert re.match(r"Found \d+ pages and \d+ paths", text(pg, "#headline"))
    assert pg.title() == "FlowScout"                                      # the result has been looked at
    assert TEXTS["not_opened"] in text(pg)
    group = pg.locator('details[data-why="max_breadth_per_state"]')
    assert "Buttons and links tried per page" in group.inner_text()
    pg.locator("#report").click()
    pg.frame_locator("iframe.report").locator("h1").first.wait_for()
    pg.locator('[data-step="changes"]').click()
    pg.wait_for_selector("#save-baseline")                  # "compare only", and there was nothing to compare with
    assert TEXTS["first_not_saved"] in text(pg) and not _state_bytes(web["work"])
    pg.locator("#save-baseline").click()
    pg.wait_for_function(f"document.querySelector('#headline')?.textContent === {json.dumps(TEXTS['first_saved'])}")
    assert TEXTS["added_to_saved"] not in text(pg) and _state_bytes(web["work"])
    # the second run compares only: the saved result stays as it was
    before = _state_bytes(web["work"])
    pg.locator('[data-step="run"]').click()
    pg.locator("#run").click()
    pg.wait_for_selector("#see-found", timeout=90000)
    pg.locator('[data-step="changes"]').click()
    pg.wait_for_function(f"document.querySelector('#headline')?.textContent === {json.dumps(TEXTS['nothing_changed'])}")
    assert TEXTS["compared_only"] in text(pg) and _state_bytes(web["work"]) == before


def test_the_running_block_leaving_coming_back_a_second_run_and_stop(web, site):
    web["put"]("t", _config(site))
    pg, other = web["page"](), web["page"]()
    open_run_tab(other, "t")                                # this tab was opened before anything ran
    site["slow"]["s"] = 1.0
    open_run_tab(pg, "t")
    pg.locator("#run").click()
    pg.wait_for_selector("#live-block")
    pg.wait_for_function("/buttons pressed: [1-9]/.test(document.querySelector('#live-counts')?.textContent)")
    block = text(pg, "#live-block")
    assert "of at most 30 paths" in block and "of at most 21 pages" in block and TEXTS["may_end_early"] in block
    assert "First walk" in block and "Now: on" in block and "%" not in block
    assert pg.locator("#live-block.moving").count() == 1 and pg.locator("#live-stuck").is_hidden()
    # leaving the tab and the page: the header says it on every tab, and a reload finds the same run
    pg.locator('[data-step="project"]').click()
    assert "t: " in text(pg, "#live-chip")
    pg.reload()
    pg.wait_for_selector("#live-chip:not([hidden])")
    pg.locator("#live-chip").click()
    pg.wait_for_selector("#live-block")
    # the other tab shows it too by now; a run asked for before it did would be refused with a link
    other.wait_for_selector("#live-block")
    status, refused = _call(web["base"] + "/api/runs?saved=t&baseline=check", _config(site))
    assert status == 409 and refused["run_id"] == pg.locator("#live-block").get_attribute("data-run")
    pg.locator("#stop").click()
    pg.wait_for_selector("#see-found", timeout=60000)
    assert "Stopped. You stopped this run." in text(pg, ".result") and pg.title() == "Stopped - FlowScout"
    pg.locator("#see-found").click()
    pg.wait_for_selector("#why")
    assert TEXTS["why_stopped"] in text(pg, "#why") and TEXTS["data_stays"] not in text(pg)
    pg.locator('[data-step="changes"]').click()
    pg.wait_for_function(f"document.querySelector('#headline')?.textContent === "
                         f"{json.dumps(TEXTS['not_compared_unfinished'])}")


def test_a_start_that_is_refused_offers_the_running_one(web, site):
    web["put"]("t", _config(site))
    pg = web["page"]()
    open_run_tab(pg, "t")
    pg.route("**/api/active", lambda route: route.fulfill(json=[]))        # this tab has not heard of it yet
    site["slow"]["s"] = 1.0
    assert _call(web["base"] + "/api/runs?saved=t&baseline=check", _config(site))[0] == 200
    pg.locator("#run").click()
    pg.wait_for_selector("#show-running")
    assert TEXTS["already_running"] in text(pg)
    pg.unroute("**/api/active")
    pg.wait_for_selector("#live-block")


def test_change_data_says_the_data_stays_and_a_failed_run_says_why(web, site):
    web["put"]("t", _config(site, allow_mutating=True))
    web["put"]("gone", {**_config(site, project="gone"), "start_url": "http://127.0.0.1:1/",
                        "allowed_domains": ["127.0.0.1:1"]})
    pg = web["page"]()
    site["slow"]["s"] = 1.0
    open_run_tab(pg, "t")
    pg.locator("#run").click()
    pg.wait_for_selector("#live-block")
    assert TEXTS["data_stays"] in text(pg, "#live-block")
    pg.locator("#stop").click()
    pg.wait_for_selector("#see-found", timeout=60000)
    pg.locator("#see-found").click()
    pg.wait_for_selector("#why")
    assert TEXTS["data_stays"] in text(pg, "#why")
    site["slow"]["s"] = 0.0
    pg.reload()
    pg.wait_for_selector("#new")
    open_run_tab(pg, "gone")
    pg.locator("#run").click()
    pg.wait_for_selector(".result button.to-field", timeout=60000)
    assert TEXTS["why_start_page"] in text(pg, ".result") and pg.locator("#see-found").count() == 0
    pg.locator('[data-step="found"]').click()               # a run that a setting stopped is not a result
    pg.wait_for_selector("#setting-note")
    assert pg.locator("#headline").count() == 0 and pg.locator("#run-pick").count() == 0
    pg.locator("#setting-note button.to-field").click()
    pg.wait_for_selector("#f-start_url")
    assert pg.evaluate("document.activeElement.id") == "f-start_url"


def test_an_address_that_opens_another_site_says_so_and_leads_to_the_field(web, site):
    port = site["host"].split(":")[1]
    web["put"]("t", {"project": "t", "start_url": f"http://127.0.0.1:{port}/to-other"})
    pg = web["page"]()
    open_run_tab(pg, "t")
    pg.locator("#run").click()
    pg.wait_for_selector(".result button.to-field", timeout=60000)
    said = text(pg, ".result")
    assert f"The address opens another site: localhost:{port}. If it is yours, add it under Other addresses it may visit." in said
    assert "allowed_domains" not in text(pg) and "start_url" not in text(pg)
    assert pg.title() == "Not run - FlowScout"
    pg.locator(".result button.to-field").click()
    pg.wait_for_selector("#f-allowed_domains")
    assert pg.evaluate("document.activeElement.id") == "f-allowed_domains"


def test_a_new_project_with_only_its_name_and_address_is_walked(web, site):
    pg = web["page"]()
    pg.locator("#new").click()
    pg.locator("#f-project").fill("new-one")
    pg.locator("#f-start_url").fill(f"http://{site['host']}/")
    pg.locator("#continue").click()
    pg.wait_for_selector("#run")
    pg.locator("#run").click()
    pg.wait_for_selector("#see-found", timeout=90000)
    (run,) = _call(web["base"] + "/api/runs")[1]
    assert run["summary"]["states_discovered"] > 1 and run["summary"]["flows_total"] > 1, run["summary"]
    saved = json.loads((web["work"] / "configs" / "new-one.json").read_text(encoding="utf-8"))
    assert not saved.get("allowed_domains")                        # the file says what the user said, no more


def _fake_op(**more):
    return {"run_id": "x", "project": "t", "kind": "run", "stage": "walking", "pages": 3, "paths": 4, "pressed": 9,
            "errors": 0, "now_page": "Home", "now_button": "Go", "elapsed_s": 100, "idle_s": 0, "long_wait_s": 8,
            "stopping": False, "max_paths": 50, "max_pages": 20, "last_run_s": None, **more}


def test_silence_long_waits_and_the_last_duration(web, site):
    web["put"]("t", _config(site))
    pg = web["page"](reduced_motion="reduce")
    op = [_fake_op(last_run_s=840)]
    pg.route("**/api/active", lambda route: route.fulfill(json=op))
    pg.reload()
    pg.wait_for_selector("#new")
    pg.locator('button.open[data-file="t"]').click()
    pg.wait_for_selector("#save")
    pg.locator('[data-step="run"]').click()
    pg.wait_for_selector("#live-block")
    assert "The last run took 14 min." in text(pg, "#live-block")
    assert pg.locator(".moving .spin").evaluate("n => getComputedStyle(n).animationName") == "none"
    assert pg.title() == "4 paths - FlowScout"
    op[0] = _fake_op(idle_s=80)
    pg.wait_for_selector("#live-stuck:not([hidden])")
    assert text(pg, "#live-stuck") == "No new step for 1 min 20 s. The site may be slow."
    assert pg.locator("#live-block.moving").count() == 0 and pg.locator("#stop").is_visible()
    assert pg.locator("#announce").text_content() == "No new step for 1 min 20 s. The site may be slow."
    assert text(pg, "#live-last") == ""
    op[0] = _fake_op(idle_s=80, long_wait_s=120)
    pg.wait_for_function("document.querySelector('#live-stuck').textContent.includes('allow a wait of up to 2 min')")
    op[0] = _fake_op(idle_s=200, long_wait_s=120)          # longer than the settings allow: not expected any more
    pg.wait_for_function("document.querySelector('#live-stuck').textContent.includes('may be slow')")
    op[0] = _fake_op(idle_s=80, stage="comparing", max_paths=None, max_pages=None, kind="resume all")
    pg.wait_for_function("document.querySelector('#live-stage').textContent.startsWith('Continuing the blocked')")
    assert pg.locator("#live-stuck").is_hidden() and pg.locator("progress").count() == 0


def test_an_open_report_is_not_drawn_again_under_its_own_buttons(web, site):
    status, answer = _call(web["base"] + "/api/runs?baseline=check", _config(site))
    assert status == 200
    _until(lambda: _call(web["base"] + f"/api/runs/{answer['run_id']}")[1].get("status") == "done")
    web["put"]("t", _config(site))
    pg = web["page"]()
    op = []
    pg.route("**/api/active", lambda route: route.fulfill(json=op))
    open_run_tab(pg, "t")
    pg.locator('[data-step="found"]').click()
    pg.locator("#report").click()
    pg.locator("iframe.report").evaluate("n => n.dataset.same = 'yes'")
    op.append(_fake_op(run_id=answer["run_id"], kind="resume", max_paths=None, max_pages=None))   # its button
    pg.wait_for_selector("#live-chip:not([hidden])")
    op.clear()
    pg.wait_for_function("document.title.startsWith('Done')")
    assert pg.locator("iframe.report").get_attribute("data-same") == "yes"


def test_runs_no_settings_file_names_stay_listed_and_can_be_deleted(web, site):
    status, answer = _call(web["base"] + "/api/runs?baseline=check", _config(site, project="script-only"))
    assert status == 200
    _until(lambda: _call(web["base"] + f"/api/runs/{answer['run_id']}")[1].get("status") == "done")
    pg = web["page"]()
    row = pg.locator(f'tr[data-run="{answer["run_id"]}"]')
    assert "script-only" in row.inner_text() and "Done" in row.inner_text()
    row.locator("button.del").click()
    pg.wait_for_function(f"!document.querySelector('tr[data-run=\"{answer['run_id']}\"]')")
    assert _call(web["base"] + "/api/runs")[1] == []


# ---- what each tab holds ---------------------------------------------------------------------------------------------
TABS = ("found", "table", "map", "changes")


def tab(pg, name, state):
    pg.locator(f'[data-step="{name}"]').click()
    pg.wait_for_selector(f'main .card[data-state="{state}"]')
    return text(pg)


def states(pg, built):
    for name in TABS:
        tab(pg, name, "not_built" if name in ("table", "map") else built)


def test_the_tabs_before_a_run_and_while_it_goes_on(web, site):
    web["put"]("t", _config(site))
    pg = web["page"]()
    open_run_tab(pg, "t")
    states(pg, "no_run")
    said = tab(pg, "map", "not_built")
    assert TEXTS["not_built"] in said and TEXTS["not_run"] not in said
    assert pg.locator("#exists-old").count() == 1 and pg.locator("#exists-map").count() == 0
    site["slow"]["s"] = 1.0
    pg.locator('[data-step="run"]').click()
    pg.locator("#run").click()
    pg.wait_for_selector("#live-block")
    states(pg, "running")
    assert TEXTS["after_this_run"] in tab(pg, "map", "not_built")
    assert pg.locator("#exists-map").count() == 0


def test_after_a_run_the_tabs_hold_it_and_the_report_is_one_file_to_keep(web, site):
    web["put"]("t", _config(site))
    status, answer = _call(web["base"] + "/api/runs?baseline=check", _config(site))
    assert status == 200
    _until(lambda: _call(web["base"] + f"/api/runs/{answer['run_id']}")[1].get("status") == "done")
    pg = web["page"]()
    open_run_tab(pg, "t")
    states(pg, "done")
    for name, link in (("table", "#exists-report"), ("map", "#exists-map")):
        said = tab(pg, name, "not_built")
        assert TEXTS["not_built"] in said and TEXTS["not_run"] not in said
        href = pg.locator(link).get_attribute("href")
        with urllib.request.urlopen(web["base"] + href, timeout=20) as there:
            assert there.status == 200 and b"<html" in there.read()[:200].lower()
    said = tab(pg, "found", "done")
    assert TEXTS["download_note"] in said and pg.locator(".incomplete").count() == 0
    with pg.expect_download() as got:
        pg.locator("#download").click()
    assert re.fullmatch(r"t-\d{4}-\d{2}-\d{2}-report\.html", got.value.suggested_filename)
    saved = open(got.value.path(), encoding="utf-8").read()
    assert "<h1>t</h1>" in saved and "<button" not in saved and "<script" not in saved
    assert not re.search(r'<link|<img|@import|\ssrc=', saved)
    pg.locator('[data-step="run"]').click()                       # a run in progress over an earlier result
    site["slow"]["s"] = 1.0
    pg.locator("#run").click()
    pg.wait_for_selector("#live-block")
    states(pg, "running")
    assert TEXTS["running_shows_earlier"] in tab(pg, "found", "running") and pg.locator("#headline").count() == 1
    pg.locator('[data-step="run"]').click()
    pg.locator("#stop").click()
    pg.wait_for_selector("#see-found", timeout=60000)
    states(pg, "stopped")


@pytest.mark.parametrize("field,limit,line", [
    ("max_flows", 2, "Not everything was opened: 2 of at most 2 paths were used."),
    ("max_states", 2, "Not everything was opened: 2 of at most 2 pages were used."),
])
def test_an_incomplete_run_shows_its_results_and_the_limit_that_cut_it(web, site, field, limit, line):
    config = _config(site, limits={field: limit})
    web["put"]("t", config)
    status, answer = _call(web["base"] + "/api/runs?baseline=check", config)
    assert status == 200
    _until(lambda: _call(web["base"] + f"/api/runs/{answer['run_id']}")[1].get("status") == "done")
    pg = web["page"]()
    open_run_tab(pg, "t")
    for name in ("found", "changes"):
        pg.locator(f'[data-step="{name}"]').click()
        pg.wait_for_selector(".incomplete")
        assert pg.locator('main .card[data-state="stopped"]').count() == 1
        assert line in text(pg, ".incomplete") and pg.locator(".incomplete").count() == 1
    assert pg.locator("#headline").count() == 1
    pg.locator(".incomplete button.to-field").click()
    pg.wait_for_selector(f"#f-{field}")
    assert pg.evaluate("document.activeElement.id") == f"f-{field}"


def test_a_download_of_a_run_that_is_not_there_is_refused(web):
    for path in ("/api/runs/nothing/report/download", "/api/runs/nothing/map"):
        with pytest.raises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(web["base"] + path, timeout=20)
        assert refused.value.code == 404
