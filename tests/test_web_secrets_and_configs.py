"""The web UI keeps what its form does not show, never carries a password, can check without moving the baseline, and
answers only its own page."""
import json
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

from flowscout import dotenv, project_state
from flowscout.web import app, assemble, credentials, runs

ROOT = Path(__file__).parent.parent
SECRET = "Pa55-only-in-the-file"

# Keys the form has no field for, at every depth it could lose them, and a plain password as an older config holds it.
OLD = {
    "project": "shop", "start_url": "http://shop.test/", "allowed_domains": ["shop.test"], "allow_mutating": False,
    "credentials": {"user-name": "standard", "password": SECRET},
    "limits": {"max_depth": 3, "max_breadth_per_state": 5, "max_states": 7, "max_flows": 9, "second_pass": True},
    "locales": {"primary": "en", "patterns": ["/{locale}"]},
    "data_regions": ["#feed"], "no_click_regions": ["#chat"],
    "network_guard": {"allow": [{"method": "POST", "host": "shop.test", "path": "/sign-in"}]},
    "scenarios": {"enabled": True, "provider": "gemini"},
    "semantic_dedup": {"enabled": False, "note": "kept"},
}


# ---------------------------------------------------------------------------------------------------------- the module

def test_a_value_an_older_config_holds_stays_behind():
    page, kept = credentials.for_page(OLD)
    assert SECRET not in json.dumps(page) and page["credentials"] == {"user-name": "standard",
                                                                     "password": credentials.KEPT}
    assert kept == ["password"] and credentials.from_page(page, OLD) == OLD


@pytest.mark.parametrize("field, secret", [("password", True), ("user_password", True), ("pw", True), ("cvv", True),
                                           ("api-token", True), ("Kennwort", True), ("user-name", False),
                                           ("Email", False), ("login", False)])
def test_only_a_field_that_names_a_person_is_plain(field, secret):
    assert credentials.is_secret(field) is secret


@pytest.mark.parametrize("value, taken", [("${SITE_PASSWORD}", True), ("", True), ("hunter2", False),
                                          ("${hunter2}", False), ("x${SITE_PASSWORD}", False),
                                          ("${GEMINI_API_KEY}", False)])
def test_the_page_gives_a_name_never_a_value(value, taken):
    config = {"credentials": {"password": value}}
    if taken:
        assert credentials.from_page(config) == config
    else:
        with pytest.raises(ValueError):
            credentials.from_page(config)


def test_a_model_key_is_refused_in_a_plain_field_too():
    with pytest.raises(ValueError, match="AI provider"):
        credentials.from_page({"credentials": {"user-name": "a-${OPENAI_API_KEY}"}})


def test_a_reference_the_file_already_has_stays_as_it_is():
    old = {"credentials": {"password": "${site_password}"}}
    assert credentials.from_page(old, old) == old


def test_cards_and_sessions_stay_behind_too():
    config = {"payment_sandbox": {"fields": {"name": "4111"}}, "storage_state": {"cookies": [{"value": "s3ss"}]},
              "personas": [{"name": "a", "credentials": {"password": "one"}},
                           {"name": "b", "credentials": {"password": "two"}}],
              "handoff": {"steps": [{"storage_state": {"cookies": []}}, {"storage_state": "{earlier}"}]}}
    page, kept = credentials.for_page(config)
    text = json.dumps(page)
    assert not any(v in text for v in ('"4111"', "s3ss", '"one"', '"two"')) and len(kept) == 5
    assert "{earlier}" in text and credentials.from_page(page, config) == config


def test_the_first_persona_is_the_credentials_block_it_was():
    page = {"personas": [{"name": "default", "credentials": {"password": credentials.KEPT}}]}
    assert credentials.from_page(page, OLD)["personas"][0]["credentials"]["password"] == SECRET


def test_a_kept_value_is_not_carried_into_another_file():
    with pytest.raises(ValueError, match="another config file"):
        credentials.from_page(credentials.for_page(OLD)[0], None)


# ------------------------------------------------------------------------------------------------------------- the API

@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "configs").mkdir()
    (tmp_path / "configs" / "old.json").write_text(json.dumps(OLD), encoding="utf-8")
    started = []
    monkeypatch.setattr(assemble, "start_run", lambda config, **kw: started.append((config, kw)) or "r1")
    monkeypatch.setattr(runs, "list_runs", lambda: [])
    monkeypatch.setattr(dotenv, "_from_files", {})
    monkeypatch.delenv("SITE_PASSWORD", raising=False)
    yield started
    dotenv.reload_dotenv(".env.local", base_dir=tmp_path / "nowhere")      # what a test's file set does not stay


def client(**kw):
    from fastapi.testclient import TestClient
    return TestClient(app.app, **kw)


def test_the_configs_reach_the_page_without_the_password(server):
    answer = client().get("/api/configs")
    assert SECRET not in answer.text and answer.json()[0]["kept"] == ["password"]


def test_save_writes_the_same_file_and_refuses_a_copy(server, tmp_path):
    page = client().get("/api/configs").json()[0]["config"]
    assert client().put("/api/configs/old", json=page).status_code == 200
    assert json.loads((tmp_path / "configs" / "old.json").read_text(encoding="utf-8")) == OLD
    answer = client().put("/api/configs/copy", json=page)
    assert answer.status_code == 400 and not (tmp_path / "configs" / "copy.json").exists()


def test_a_run_takes_the_kept_value_from_the_saved_file(server):
    page = client().get("/api/configs").json()[0]["config"]
    assert client().post("/api/runs?saved=old&baseline=check", json=page).status_code == 200
    config, kw = server[0]
    assert config["credentials"]["password"] == SECRET and kw["check"] is True
    assert client().post("/api/runs", json=page).status_code == 400 and len(server) == 1
    assert client().post("/api/runs?saved=old&baseline=maybe", json=page).status_code == 400


def test_a_variable_added_while_the_server_runs_counts_at_once(server, tmp_path):
    config = {"start_url": "http://shop.test/", "credentials": {"password": "${SITE_PASSWORD}"}}
    assert client().get("/api/env?name=SITE_PASSWORD").json() == {"set": False}
    answer = client().post("/api/runs", json=config)
    assert answer.status_code == 400 and "SITE_PASSWORD" in answer.json()["detail"] and not server
    (tmp_path / ".env.local").write_text("SITE_PASSWORD=first\n", encoding="utf-8")
    assert client().get("/api/env?name=SITE_PASSWORD").json() == {"set": True}
    assert client().post("/api/runs", json=config).status_code == 200
    assert client().get("/api/env?name=a-b").status_code == 400


def test_a_changed_and_a_removed_line_count_and_the_shell_wins(tmp_path, monkeypatch):
    import os
    monkeypatch.setattr(dotenv, "_from_files", {})
    monkeypatch.setenv("FROM_SHELL", "shell")
    monkeypatch.delenv("FROM_FILE", raising=False)
    env = tmp_path / ".env.local"
    env.write_text("FROM_FILE=1\nFROM_SHELL=file\n", encoding="utf-8")
    dotenv.load_dotenv(".env.local", base_dir=tmp_path)
    assert os.environ["FROM_FILE"] == "1" and os.environ["FROM_SHELL"] == "shell"
    env.write_text("FROM_FILE=2\nFROM_SHELL=file\n", encoding="utf-8")
    dotenv.reload_dotenv(".env.local", base_dir=tmp_path)
    assert os.environ["FROM_FILE"] == "2" and os.environ["FROM_SHELL"] == "shell"
    env.write_text("", encoding="utf-8")
    dotenv.reload_dotenv(".env.local", base_dir=tmp_path)
    assert "FROM_FILE" not in os.environ and os.environ["FROM_SHELL"] == "shell"


@pytest.mark.parametrize("headers, code", [
    ({}, 200),
    ({"origin": "http://testserver"}, 200),
    ({"origin": "http://evil.example"}, 403),
    ({"origin": "null"}, 403),
    ({"host": "evil.example:8787"}, 403),
    ({"host": "127.0.0.1:8787"}, 200),
    ({"host": "localhost:8787"}, 200),
])
def test_only_its_own_page_is_answered(server, headers, code):
    assert client().get("/api/configs", headers=headers).status_code == code


def test_serve_with_another_address_is_answered_by_that_name(server, monkeypatch):
    monkeypatch.setenv("FLOWSCOUT_ANY_HOST", "1")
    assert client().get("/api/configs", headers={"host": "box.lan:8787"}).status_code == 200


# -------------------------------------------------------------------------------------------- check or new baseline

@pytest.mark.parametrize("check, had_baseline, recorded", [(True, True, False), (True, False, True),
                                                           (False, True, True)])
def test_a_check_run_leaves_the_baseline_alone(tmp_path, monkeypatch, check, had_baseline, recorded):
    from tests.test_scenarios import make_run
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(assemble, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(assemble, "crawl", lambda config: make_run())
    if had_baseline:
        project_state.record_run(make_run(), run_id="earlier")
    path = project_state.state_path(make_run().project, project_state.variant_of(make_run().config))
    before = path.read_bytes() if path.exists() else None
    assemble._runs["x"] = assemble.RunHandle(run_id="x", config={})
    assemble._execute("x", {}, check=check)
    assert assemble._runs["x"].status == "done", assemble._runs["x"].error
    assert (path.read_bytes() != before) is recorded


# ------------------------------------------------------------------------------------------------------------ the page

def test_load_save_compare_in_the_browser(server, tmp_path, monkeypatch):
    import uvicorn
    from playwright.sync_api import sync_playwright
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    web = uvicorn.Server(uvicorn.Config(app.app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=web.run, daemon=True)
    thread.start()
    saved = lambda name="old": json.loads((tmp_path / "configs" / f"{name}.json").read_text(encoding="utf-8"))
    try:
        for _ in range(200):
            if web.started:
                break
            time.sleep(0.05)
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page()
            seen, errors = [], []
            page.on("response", lambda r: seen.append(r.text()) if "/api/configs" in r.url and r.request.method == "GET" else None)
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("dialog", lambda d: d.accept("old") if d.type == "prompt" else d.accept())
            page.goto(f"http://127.0.0.1:{port}/old")
            page.wait_for_selector("#f-load option[value=old]", state="attached")
            page.select_option("#f-load", "old")
            assert "plain text" in page.inner_text("#f-creds") and SECRET not in page.content()
            assert SECRET not in page.eval_on_selector_all("input", "els => els.map(e => e.value).join()")

            def save():
                with page.expect_response(lambda r: r.request.method == "PUT"):
                    page.click("#f-save-as")
                page.wait_for_load_state("networkidle")

            save()
            assert saved() == OLD                                       # load, save, compare

            page.fill("#f-depth", "4")
            save()
            assert saved() == {**OLD, "limits": {**OLD["limits"], "max_depth": 4}}

            with page.expect_response(lambda r: "/api/runs" in r.url and r.request.method == "POST"):
                page.click("#f-submit")
            config, kw = server[0]
            assert config == {**saved(), "embeddings_provider": "gemini"}           # the server's own default
            assert kw["check"] is True                                              # a check is the default

            # a second user: the first one's block moves into "personas", its kept value with it
            page.eval_on_selector("#f-group-personas", "d => d.open = true")
            page.click("#f-persona-add")
            save()
            assert saved()["personas"][0]["credentials"] == OLD["credentials"] and "credentials" not in saved()
            page.click("#f-personas .persona-header button")
            save()
            assert saved()["credentials"] == OLD["credentials"] and "personas" not in saved()

            row = page.locator("#f-creds .kv-row").nth(1)
            row.locator("input").nth(1).fill("SITE_PASSWORD")
            save()
            assert saved()["credentials"] == {"user-name": "standard", "password": "${SITE_PASSWORD}"}
            assert saved()["locales"] == OLD["locales"] and SECRET not in (tmp_path / "configs" / "old.json").read_text()
            page.wait_for_selector("text=SITE_PASSWORD: not set")
            assert not errors and not any(SECRET in text for text in seen)
            browser.close()
    finally:
        web.should_exit = True
        thread.join(10)


# ----------------------------------------------------------------------------------------------------------- the repo

@pytest.mark.parametrize("path, ignored", [("configs/mine.json", True), ("configs/private-site.json", True),
                                           ("configs/saucedemo.json", False), ("configs/the-internet.json", False),
                                           ("configs/otel-demo-shop.json", False)])
def test_only_the_demo_configs_can_be_committed(path, ignored):
    done = subprocess.run(["git", "check-ignore", "-q", "--no-index", path], cwd=ROOT)
    assert (done.returncode == 0) is ignored
