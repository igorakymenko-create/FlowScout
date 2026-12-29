"""The new page (part a1): every setting is reachable, a saved file is changed only where the operator changed it,
texts and defaults come from one place, and another tab is never overwritten unnoticed."""
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from flowscout import defaults
from flowscout.models import RunResult
from flowscout.report import _stopped_requests_html, render_html
from flowscout.web import app as web_app
from flowscout.web import credentials

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "flowscout" / "web" / "static"
FORM = json.loads((STATIC / "form.json").read_text(encoding="utf-8"))
PAGE = (STATIC / "index.html").read_text(encoding="utf-8") + (STATIC / "run.js").read_text(encoding="utf-8")
FIELDS = [f for g in FORM["groups"] for f in g["fields"]]

# every key the page can write, each away from its default
EVERYTHING = {
    "project": "all", "start_url": "http://127.0.0.1:1/", "variant": "eu", "allowed_domains": ["pay.example.com"],
    "seed_urls": ["http://127.0.0.1:1/promo"], "sitemap_url": "http://127.0.0.1:1/sitemap.xml", "max_seed_urls": 7,
    "personas": [
        {"name": "default", "credentials": {"user-name": "ann", "password": "${SITE_PASSWORD}", "tenant": "acme"}},
        {"name": "admin", "credentials": {"email": "root@example.com", "pass": "${ADMIN_PASSWORD}"}, "guest": False}],
    "storage_state": "sign-in.json",
    "handoff": {"steps": [
        {"persona": "default", "seed_url": "http://127.0.0.1:1/new", "action": "Send",
         "capture": {"from": "url", "pattern": "/r/(\\d+)", "as": "rid"}, "capture_session": "s1"},
        {"persona": "admin", "find": {"contains": "{rid}", "search_from": "http://127.0.0.1:1/admin"},
         "storage_state": "{s1}", "explore": True}]},
    "locales": {"patterns": {"en": "/en", "uk": "/uk"}, "primary": "en",
                "switcher_labels": {"uk": {"label": "UA", "role": "button", "selector": "header"}}},
    "allow_mutating": True, "exclude_patterns": ["*/terms*"], "no_click_regions": ["#chat"], "data_regions": ["#feed"],
    "limits": {"max_depth": 3, "max_states": 9, "max_flows": 11, "max_breadth_per_state": 4, "max_action_repeat": 3,
               "second_pass": True, "action_timeout_ms": 9000, "api_wait_ms": 2500, "stable_quiet_ms": 900},
    "collapse_link_clusters": True, "excursion_domains": ["checkout.stripe.com"], "excursion_max_depth": 2,
    "excursion_max_breadth": 3,
    "payment_sandbox": {"enabled": True, "domains": ["checkout.stripe.com"], "fields": {"cardNumber": "${TEST_CARD}"}},
    "mock_clock": {"start_at": "2027-01-01", "fast_forward": "00:30"},
    "network_guard": {"allow": [{"method": "POST", "host": "shop.example.com", "path": "/auth/sign-in"}]},
    "record_api_calls": False, "otel_propagation": True,
    "otel_backend": {"kind": "jaeger", "url": "http://localhost:16686"},
    "graphql_paths": ["/api/query"], "telemetry_paths": ["*/collect*"], "api_ignore_content_types": ["image/"],
    "embeddings": {"enabled": True}, "semantic_dedup": {"enabled": True, "threshold": 0.9},
}


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    work = tmp_path_factory.mktemp("page")
    (work / "configs").mkdir()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")}
    proc = subprocess.Popen([sys.executable, "-B", "-m", "uvicorn", "flowscout.web.app:app", "--port", str(port)],
                            cwd=work, env={**env, "PYTHONPATH": str(ROOT)},
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(base + "/api/status", timeout=1)
                break
            except OSError:
                time.sleep(0.1)
        yield base, work / "configs"
    finally:
        proc.terminate()
        proc.wait(10)


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


@pytest.fixture
def web(server, browser):
    base, configs = server
    for old in configs.glob("*.json"):
        old.unlink()
    contexts = []

    def page(width=1366):
        context = browser.new_context(viewport={"width": width, "height": 768})
        contexts.append(context)
        pg = context.new_page()
        pg.errors, pg.asked = [], []
        pg.on("pageerror", lambda e: pg.errors.append(str(e)))
        pg.on("dialog", lambda d: (pg.asked.append(d.message), d.accept(pg.answer)))
        pg.answer = ""
        pg.goto(base)
        pg.wait_for_selector("#new")
        return pg

    yield page, configs
    errors = [e for c in contexts for p in c.pages for e in p.errors]
    for c in contexts:
        c.close()
    assert errors == []


def put(configs, name, config):
    (configs / f"{name}.json").write_text(json.dumps(config, indent=2), encoding="utf-8")


def stored(configs, name):
    return json.loads((configs / f"{name}.json").read_text(encoding="utf-8"))


def open_project(pg, name):
    pg.reload()
    pg.wait_for_selector("#new")
    pg.locator(f'button.open[data-file="{name}"]').click()
    pg.wait_for_selector("#save")


def group(pg, name):
    pg.locator(f'[data-group="{[g["id"] for g in FORM["groups"]].index(name)}"]').click()


def save(pg):
    pg.locator("#save").click()
    pg.wait_for_selector(".status:has-text('Saved as'), .error")


# ---- texts and defaults -----------------------------------------------------------------------------------------------
def test_every_field_has_a_hint_and_one_place():
    assert len({f["id"] for f in FIELDS}) == len(FIELDS) == 45
    assert all(f["hint"].strip() and f["label"].strip() for f in FIELDS)
    assert [f["id"] for f in FIELDS if f.get("required")] == ["project", "start_url"]


def test_the_texts_are_in_the_texts_file_and_the_page_takes_them_there():
    used = set(re.findall(r"\bt\('([a-z_]+)'", PAGE))
    # these are completed with a name from the code
    assert used and used - set(FORM["texts"]) == {"step_", "will_", "kind_", "stage_", "why_", "out_", "grp_",
                                                  "fix_", "n_", "h_"}
    assert all(f"step_{s}" in FORM["texts"] for s in ("project", "run", "found", "table", "map", "changes"))
    assert not [f["hint"] for f in FIELDS if f["hint"][:40] in PAGE]
    assert not [v for v in FORM["texts"].values() if len(v) > 25 and v in PAGE]


def test_a_default_in_a_hint_is_the_codes(monkeypatch):
    shown = web_app.form_defaults()
    wanted = {f["id"] for f in FIELDS if "{default}" in f["hint"]}
    assert wanted <= set(shown)
    assert not [f["id"] for f in FIELDS if f["kind"] == "number" and "{default}" not in f["hint"]]
    monkeypatch.setattr(defaults, "MAX_DEPTH", 41)
    assert web_app.form_defaults()["max_depth"] == 41 and web_app.status()["defaults"]["max_depth"] == 41


def test_the_page_shows_the_default_and_one_word_for_the_saved_result(web):
    page, configs = web
    pg = page()
    pg.locator("#new").click()
    group(pg, "limits")
    assert f"Default: {defaults.MAX_DEPTH}." in pg.locator('[data-field="max_depth"] .hint').inner_text()
    assert pg.locator("#f-max_depth").input_value() == str(defaults.MAX_DEPTH)
    assert "{default}" not in pg.locator("main").inner_text()
    assert not [v for v in FORM["texts"].values() if "saved result" in v]


# ---- the form and the file ----------------------------------------------------------------------------------------------
def test_a_file_that_is_not_changed_is_written_as_it_was(web):
    page, configs = web
    tracked = [json.loads((ROOT / "configs" / f"{n}.json").read_text(encoding="utf-8"))
               for n in ("saucedemo", "saucedemo_wide", "the-internet", "otel-demo-shop", "orangehrm-demo")]
    own = {**EVERYTHING, "a_key_the_page_has_no_field_for": {"x": 1}, "link_cluster_min_size": 5}
    pg = page()
    for n, config in enumerate([*tracked, own]):
        put(configs, f"c{n}", config)
        open_project(pg, f"c{n}")
        assert pg.evaluate("collect()") == credentials.for_page(config)[0], n
        save(pg)
        assert stored(configs, f"c{n}") == config, n


def test_every_setting_is_written_from_the_page(web):
    """The fields are read from a file that holds every setting, and laid into an empty form: what comes out is the file."""
    page, configs = web
    pg = page()
    written = pg.evaluate("config => configOf(formOf(config))", EVERYTHING)
    expected = json.loads(json.dumps(EVERYTHING))
    del expected["personas"][1]["guest"]                                   # false is the default and is not written
    assert written == expected


def test_every_field_is_on_the_page_in_its_group(web):
    page, configs = web
    put(configs, "all", EVERYTHING)
    pg = page()
    open_project(pg, "all")
    seen = []
    for g in FORM["groups"]:
        group(pg, g["id"])
        seen += pg.eval_on_selector_all("[data-field]", "all => all.map(x => x.dataset.field)")
    assert seen == [f["id"] for f in FIELDS]


def test_what_is_typed_changes_that_setting_and_no_other(web):
    page, configs = web
    put(configs, "p", EVERYTHING)
    pg = page()
    open_project(pg, "p")
    group(pg, "limits")
    pg.locator("#f-max_states").fill("77")
    group(pg, "users")
    pg.locator("#f-login0").fill("bob")
    pg.locator("#f-pass1").fill("OTHER_PASSWORD")
    save(pg)
    expected = json.loads(json.dumps(EVERYTHING))
    expected["limits"]["max_states"] = 77
    expected["personas"][0]["credentials"]["user-name"] = "bob"
    expected["personas"][1]["credentials"]["pass"] = "${OTHER_PASSWORD}"
    assert stored(configs, "p") == expected


def test_a_change_in_a_file_that_names_one_user_stays_in_that_list(web):
    page, configs = web
    put(configs, "p", {"project": "p", "start_url": "http://127.0.0.1:1/",
                       "personas": [{"name": "clerk", "credentials": {"user": "a", "password": "${P}"}}]})
    pg = page()
    open_project(pg, "p")
    group(pg, "users")
    pg.locator("#f-login0").fill("b")
    save(pg)
    assert stored(configs, "p")["personas"] == [{"name": "clerk", "credentials": {"user": "b", "password": "${P}"}}]
    assert "credentials" not in stored(configs, "p")


def test_a_new_project_writes_only_what_was_said(web):
    page, configs = web
    pg = page()
    pg.locator("#new").click()
    pg.locator("#f-project").fill("my shop")
    pg.locator("#f-start_url").fill("http://127.0.0.1:1/")
    save(pg)
    assert stored(configs, "my-shop") == {"project": "my shop", "start_url": "http://127.0.0.1:1/", "limits": {},
                                          "allow_mutating": False, "credentials": {}, "embeddings": {"enabled": False}}


def test_a_password_in_the_file_never_reaches_the_page(web):
    page, configs = web
    config = {"project": "p", "start_url": "http://127.0.0.1:1/",
              "credentials": {"user": "ann", "password": "hunter2-in-the-file"}}
    put(configs, "p", config)
    pg = page()
    open_project(pg, "p")
    group(pg, "users")
    assert "written in the config file" in pg.locator(".user").inner_text()
    assert "hunter2" not in pg.content() + pg.evaluate("JSON.stringify([form, loaded])")
    save(pg)
    assert stored(configs, "p") == config


def test_a_variable_is_said_to_be_set_or_not(web):
    page, configs = web
    pg = page()
    pg.locator("#new").click()
    group(pg, "users")
    pg.locator("#add-user").click()
    pg.locator("#f-pass0").fill("NO_SUCH_ENTRY_HERE")
    pg.locator("#f-login0").click()
    pg.wait_for_selector(".user .env:has-text('not set')")
    pg.locator("#f-pass0").fill("PATH")
    pg.locator("#f-login0").click()
    pg.wait_for_selector(".user .env:has-text('PATH: set')")


# ---- required, marks, warnings ----------------------------------------------------------------------------------------
def test_an_empty_required_field_is_named_and_its_group_opens(web):
    page, configs = web
    pg = page()
    pg.locator("#new").click()
    group(pg, "users")
    pg.locator("#add-user").click()
    group(pg, "ai")
    pg.locator("#continue").click()
    said = pg.locator(".error").inner_text()
    assert all(x in said for x in ("Project name", "Address of the site", "User name of user 1", "Password entry of user 1"))
    assert pg.locator("h2").inner_text() == "Site" and "missing" in pg.locator("#f-project").get_attribute("class")
    assert not list(configs.glob("*.json"))
    assert pg.locator("[data-field=project] .req").is_visible()


def test_a_wrong_line_is_named_before_anything_is_written(web):
    page, configs = web
    pg = page()
    pg.locator("#new").click()
    pg.locator("#f-project").fill("p")
    pg.locator("#f-start_url").fill("http://127.0.0.1:1/")
    group(pg, "outside")
    pg.locator("#f-sandbox").fill("cardNumber=TEST_CARD")
    pg.locator("#save").click()
    assert "Outside services to walk through" in pg.locator(".error").inner_text()
    pg.locator("#f-excursion_domains").fill("checkout.stripe.com")
    group(pg, "safety")
    pg.locator("#f-guard_allow").fill("shop.example.com /auth")
    pg.locator("#save").click()
    assert "METHOD host /path" in pg.locator(".error").inner_text()
    assert not list(configs.glob("*.json"))


def test_a_setting_that_differs_is_marked_and_counted(web):
    page, configs = web
    pg = page()
    pg.locator("#new").click()
    group(pg, "limits")
    mark, count = pg.locator("[data-field=max_depth] .differs"), pg.locator('[aria-current="true"] .tag')
    assert not mark.is_visible() and not count.is_visible()
    pg.locator("#f-max_depth").fill("9")
    assert mark.is_visible() and count.inner_text() == "1 changed"
    pg.locator("#f-max_depth").fill(str(defaults.MAX_DEPTH))
    assert not mark.is_visible() and not count.is_visible()


def test_the_warning_when_buttons_that_change_data_are_on(web):
    page, configs = web
    pg = page()
    pg.locator("#new").click()
    group(pg, "press")
    assert pg.locator(".warn").count() == 0
    pg.locator("#f-allow_mutating").check()
    assert FORM["texts"]["mutating_warning"] in pg.locator(".warn").inner_text()


def test_the_test_cases_group_says_when_the_file_comes(web):
    page, configs = web
    pg = page()
    pg.locator("#new").click()
    group(pg, "cases")
    assert "with the functions table" in pg.locator(".note").inner_text()


# ---- saving, deleting, two tabs ---------------------------------------------------------------------------------------
def test_another_tab_is_never_overwritten_unnoticed(web):
    page, configs = web
    put(configs, "p", {"project": "p", "start_url": "http://127.0.0.1:1/"})
    one, two = page(), page()
    open_project(one, "p")
    open_project(two, "p")
    one.locator("#f-variant").fill("from-one")
    save(one)
    two.locator("#f-variant").fill("from-two")
    two.locator("#save").click()
    assert "changed elsewhere" in two.locator(".error").inner_text()
    assert stored(configs, "p")["variant"] == "from-one"
    two.locator("#reload").click()
    two.wait_for_function("document.querySelector('#f-variant').value === 'from-one'")
    two.locator("#f-variant").fill("from-two")
    save(two)
    assert stored(configs, "p")["variant"] == "from-two"


def test_a_name_that_exists_is_not_written_over(web):
    page, configs = web
    put(configs, "shop", {"project": "shop", "start_url": "http://127.0.0.1:1/"})
    pg = page()
    pg.locator("#new").click()
    pg.locator("#f-project").fill("shop")
    pg.locator("#f-start_url").fill("http://127.0.0.1:2/")
    pg.locator("#save").click()
    assert "already exists" in pg.locator(".error").inner_text()
    assert stored(configs, "shop")["start_url"] == "http://127.0.0.1:1/"
    pg.answer = "shop-two"
    pg.locator("#save-as").click()
    pg.wait_for_selector(".status:has-text('shop-two')")
    assert stored(configs, "shop-two")["start_url"] == "http://127.0.0.1:2/"
    pg.answer = "shop"
    pg.locator("#save-as").click()
    assert "already exists" in pg.locator(".error").inner_text()


def test_delete_asks_and_leaving_unsaved_changes_asks(web):
    page, configs = web
    put(configs, "p", {"project": "p", "start_url": "http://127.0.0.1:1/"})
    pg = page()
    open_project(pg, "p")
    pg.locator("#f-variant").fill("not saved")
    pg.locator("#pick").select_option("+")
    pg.wait_for_function("document.querySelector('#f-variant').value === ''")
    assert pg.asked == [FORM["texts"]["leave_ask"]]
    pg.locator("#pick").select_option("c:p")
    pg.wait_for_selector("#delete")
    pg.locator("#delete").click()
    pg.wait_for_selector("#new")
    assert "Its runs and the baseline stay" in pg.asked[-1] and not (configs / "p.json").exists()


def test_a_script_may_still_save_without_a_revision(server):
    base, configs = server
    body = json.dumps({"project": "s", "start_url": "http://127.0.0.1:1/"}).encode()
    for _ in range(2):
        request = urllib.request.Request(base + "/api/configs/script", data=body, method="PUT",
                                         headers={"Content-Type": "application/json"})
        assert urllib.request.urlopen(request, timeout=5).status == 200


# ---- the other steps and the previous page ----------------------------------------------------------------------------
def test_each_step_says_what_will_appear_and_where_to_go(web):
    page, configs = web
    put(configs, "p", {"project": "p", "start_url": "http://127.0.0.1:1/"})
    pg = page()
    pg.locator("#new").click()
    pg.locator('[data-step="map"]').click()
    assert "the routes through the site" in pg.locator("main").inner_text()
    pg.get_by_role("button", name="Fill in the project first").click()
    pg.locator("#pick").select_option("c:p")
    pg.wait_for_selector("#delete")
    for step in ("found", "table", "map", "changes"):
        pg.locator(f'[data-step="{step}"]').click()
        assert FORM["texts"]["will_" + step] in pg.locator("main").inner_text()
    pg.get_by_role("button", name="Go to Run").click()
    assert pg.locator("#run").inner_text() == "Run" and pg.locator("#mode-compare").is_checked()


def test_the_previous_page_is_one_click_away(web):
    page, configs = web
    pg = page()
    pg.locator("#old-link").click()
    pg.wait_for_selector("#f-submit")
    assert pg.url.endswith("/old")


def test_fields_are_found_on_the_page_and_taken(web, server):
    page, configs = web
    pg = page()
    pg.locator("#new").click()
    group(pg, "users")
    pg.locator("#find-fields").click()
    assert FORM["texts"]["no_address"] in pg.locator("main").inner_text()
    group(pg, "site")
    pg.locator("#f-start_url").fill(server[0] + "/old")          # any page with form fields
    group(pg, "users")
    pg.locator("#find-fields").click()
    pg.wait_for_selector(".found", timeout=30000)
    name = pg.locator(".found code").first.inner_text()
    pg.locator(".found").first.get_by_role("button", name="Use for the user name").click()
    assert pg.locator("#f-loginKey0").input_value() == name


def test_users_and_steps_are_added_and_removed(web):
    page, configs = web
    pg = page()
    pg.locator("#new").click()
    group(pg, "users")
    pg.locator("#add-user").click()
    pg.locator("#add-user").click()
    assert pg.locator(".user").count() == 2 and pg.locator("#f-name1").input_value() == "persona-2"
    pg.locator(".remove-user").last.click()
    pg.locator("#add-step").click()
    pg.locator("#f-h-mode0").select_option("find")
    assert pg.locator("#f-h-contains0").is_visible() and pg.locator("#f-h-url0").count() == 0
    pg.locator(".remove-step").click()
    assert pg.locator(".user").count() == 1 and pg.locator(".handoff").count() == 0


# ---- widths and keyboard ----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("width", [1366, 1920, 2560])
def test_the_page_uses_the_window_and_never_scrolls_sideways(web, width):
    page, configs = web
    put(configs, "all", EVERYTHING)
    pg = page(width)
    open_project(pg, "all")
    for g in FORM["groups"]:
        group(pg, g["id"])
        assert pg.evaluate("document.documentElement.scrollWidth <= innerWidth"), g["id"]
        card = pg.locator(".split > .card").nth(1).bounding_box()
        assert card["x"] + card["width"] >= width - 40, g["id"]
        hints = pg.eval_on_selector_all(".hint", "all => all.map(x => x.getBoundingClientRect().width)")
        assert max(hints, default=0) <= 800, g["id"]                       # long text keeps a readable line


def test_the_page_is_worked_by_keyboard(web):
    page, configs = web
    pg = page()

    def tab_to(selector):
        for _ in range(200):
            if pg.evaluate("s => document.activeElement.matches(s)", selector):
                return
            pg.keyboard.press("Tab")
        raise AssertionError(f"not reached by Tab: {selector}")

    tab_to("#new")
    pg.keyboard.press("Enter")
    tab_to("#f-project")
    pg.keyboard.type("keys")
    tab_to("#f-start_url")
    pg.keyboard.type("http://127.0.0.1:1/")
    pg.locator("#f-project").focus()
    pg.keyboard.press("Shift+Tab")
    for _ in range(3):
        pg.keyboard.press("Shift+Tab")
    tab_to('[data-group="4"]')
    pg.keyboard.press("Enter")
    tab_to("#f-allow_mutating")
    pg.keyboard.press("Space")
    assert pg.evaluate("document.activeElement.id") == "f-allow_mutating"     # drawn again, and still here
    tab_to("#save")
    pg.keyboard.press("Enter")
    pg.wait_for_selector(".status:has-text('Saved as')")
    assert stored(configs, "keys")["allow_mutating"] is True


# ---- the report -------------------------------------------------------------------------------------------------------
def test_the_report_lists_what_was_stopped_in_the_words_the_setting_takes():
    run = RunResult(project="p", start_url="http://x/", config={})
    assert _stopped_requests_html(run) == ""
    run.network_guard = {"blocked": [
        {"method": "POST", "host": "shop.example.com", "path": "/auth/sign-in", "count": 3, "first_step": "x"},
        {"method": "PUT", "host": "shop.example.com", "path": "/cart/{id}<", "count": 1, "first_step": "x"}]}
    html = _stopped_requests_html(run)
    assert "POST shop.example.com /auth/sign-in\nPUT shop.example.com /cart/{id}&lt;</pre>" in html
    assert "count" not in html


def test_the_section_is_in_the_report():
    run = RunResult(project="p", start_url="http://x/", config={})
    assert "Stopped requests" not in render_html(run)
    run.network_guard = {"blocked": [{"method": "POST", "host": "x", "path": "/a", "count": 1, "first_step": "s"}]}
    assert "POST x /a</pre>" in render_html(run)


def test_a_value_kept_in_the_file_survives_in_the_lists(web):
    page, configs = web
    config = {"project": "p", "start_url": "http://127.0.0.1:1/",
              "credentials": {"user": "a", "password": "${P}", "apiToken": "plain-token-in-file"},
              "payment_sandbox": {"enabled": True, "domains": ["pay.test"], "fields": {"cardNumber": "4242-in-file"}}}
    put(configs, "p", config)
    pg = page()
    open_project(pg, "p")
    group(pg, "users")
    assert pg.locator("#f-form_values").input_value() == "apiToken=(kept in the file)"
    pg.locator("#f-login0").fill("b")
    pg.locator("#f-form_values").fill("apiToken=(kept in the file)\npromoCode=PROMO_CODE")   # the list changes, the line not
    group(pg, "outside")
    assert pg.locator("#f-sandbox").input_value() == "cardNumber=(kept in the file)"
    pg.locator("#f-excursion_depth").fill("2")
    assert "plain-token" not in pg.content() and "4242" not in pg.content()
    save(pg)
    assert stored(configs, "p") == {**config, "excursion_max_depth": 2,
                                    "credentials": {**config["credentials"], "user": "b", "promoCode": "${PROMO_CODE}"}}


def test_a_second_user_does_not_lose_the_first_ones_kept_values(web):
    page, configs = web
    put(configs, "p", {"project": "p", "start_url": "http://127.0.0.1:1/",
                       "credentials": {"user": "a", "password": "first-in-file", "apiToken": "token-in-file"}})
    pg = page()
    open_project(pg, "p")
    group(pg, "users")
    pg.locator("#add-user").click()
    pg.locator("#f-login1").fill("root")
    pg.locator("#f-pass1").fill("ADMIN_PASSWORD")
    save(pg)
    people = stored(configs, "p")["personas"]
    assert people[0]["credentials"] == {"user": "a", "password": "first-in-file", "apiToken": "token-in-file"}
    assert people[1] == {"name": "persona-2", "credentials": {"user": "root", "password": "${ADMIN_PASSWORD}"}}
    assert "credentials" not in stored(configs, "p")


@pytest.mark.parametrize("option, code, said", [("--help", 0, "usage: python -m flowscout.web"),
                                                ("--nope", 2, "unrecognized arguments: --nope"),
                                                ("--hel", 2, "unrecognized arguments: --hel"),
                                                ("serve", 2, "unrecognized arguments: serve")])
def test_the_module_starts_no_server_when_asked_for_help_or_given_something_it_does_not_know(tmp_path, option, code, said):
    done = subprocess.run([sys.executable, "-B", "-m", "flowscout.web", option], cwd=tmp_path, capture_output=True,
                          text=True, timeout=30, env={**os.environ, "PYTHONPATH": str(ROOT)})   # a server would time out
    assert done.returncode == code and said in done.stdout + done.stderr


def test_users_have_a_star_only_when_one_is_there(web):
    page, configs = web
    pg = page()
    pg.locator("#new").click()
    group(pg, "users")
    tab = pg.locator('[aria-current="true"]')
    assert tab.locator(".req").count() == 0 and "* required" not in pg.locator("main").inner_text()
    pg.locator("#add-user").click()
    assert tab.locator(".req").count() == 1 and "* required" in pg.locator("main").inner_text()


def test_a_project_is_shown_by_its_name_and_the_file_where_it_differs(web):
    page, configs = web
    put(configs, "shop", {"project": "shop-regions", "start_url": "http://127.0.0.1:1/"})
    put(configs, "same", {"project": "same", "start_url": "http://127.0.0.1:1/"})
    pg = page()
    cells = pg.locator("tbody tr td:first-child").all_inner_texts()
    assert [" ".join(c.split()) for c in cells] == ["same", "shop-regions file shop"]
    assert pg.locator("#pick option").all_inner_texts()[2:] == ["same", "shop-regions (file shop)"]
    open_project(pg, "shop")
    pg.answer = ""
    pg.locator("#save-as").click()
    assert "FILE name" in pg.asked[-1] and '"shop-regions"' in pg.asked[-1]
    assert "Removes only the settings file shop. Runs and the baseline stay." in pg.locator(".danger").inner_text()
