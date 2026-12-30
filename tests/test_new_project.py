"""A new project has a name and an address and nothing else. Every config the project had was written by hand and had
the rest filled in, so no test saw what a new user got: a walk of one page (the site's own address was not allowed), and
from the command line a crash (no "limits")."""
import copy
import json
import os
import subprocess
import sys

import pytest

from flowscout import actions, cli, crawler, locales, network_guard, progress, redaction
from flowscout.web import assemble
from flowscout.web import runs as runs_module

from tests.test_run_stop import (ROOT, _config, _finished_run, _state_bytes, _wait, browsers, site,  # noqa: F401
                                 work)


def _bare(site, path="/", host="127.0.0.1"):
    return {"project": "new", "start_url": f"http://{host}:{site['host'].split(':')[1]}{path}"}


def _cli(tmp_path, config, *more):
    (tmp_path / "c.json").write_text(json.dumps(config), encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run([sys.executable, "-m", "flowscout.cli", *more, "crawl", "--config", "c.json", "--out", "out",
                           "--no-state"], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=300)


def test_two_fields_are_enough_from_the_command_line(site, tmp_path):
    done = _cli(tmp_path, _bare(site))
    assert (tmp_path / "out" / "flows.json").exists(), done.stderr[-2000:]
    run = json.loads((tmp_path / "out" / "flows.json").read_text(encoding="utf-8"))
    assert run["summary"]["states_discovered"] > 1 and run["summary"]["flows_total"] > 1
    assert run["config"]["allowed_domains"] == [f"127.0.0.1:{site['host'].split(':')[1]}"]      # recorded as used
    assert json.loads((tmp_path / "c.json").read_text(encoding="utf-8")) == _bare(site)


def test_what_is_added_to_a_config_and_what_is_left_alone():
    done = lambda config: crawler._completed(copy.deepcopy(config))["allowed_domains"]
    assert done({"start_url": "https://Shop.Example.com/x"}) == ["shop.example.com"]
    assert done({"start_url": "https://shop.example.com:443/", "allowed_domains": []}) == ["shop.example.com"]
    assert done({"start_url": "http://localhost:8080/"}) == ["localhost:8080"]
    assert done({"start_url": "http://[::1]:5000/"}) == ["[::1]:5000"]
    assert done({"start_url": "http://someone:pw@x.test/"}) == ["x.test"]
    assert done({"start_url": "http://x.test/", "allowed_domains": ["pay.test"]}) == ["pay.test", "x.test"]
    assert done({"start_url": "http://localhost:8080/", "allowed_domains": ["localhost"]}) == ["localhost"]
    theirs = ["pay.test"]
    config = {"start_url": "http://x.test/", "allowed_domains": theirs, "limits": {"max_depth": 2}}
    assert crawler._completed(config)["limits"] == {"max_depth": 2} and theirs == ["pay.test"]
    assert crawler._completed({"start_url": "http://x.test/"})["limits"] == {}


def test_a_redirect_to_the_www_form_allows_both(site):
    port = site["host"].split(":")[1]
    run = crawler.crawl(_bare(site, "/to-www", host="localhost"))
    assert run.config["allowed_domains"] == [f"localhost:{port}", f"www.localhost:{port}"]
    assert len(run.states) > 1 and not any(s.external_domain for s in run.states.values()), (
        [(s.url_pattern, s.external_domain) for s in run.states.values()], [c.detail for c in run.checkpoints])


def test_a_redirect_to_another_site_ends_the_run_and_names_it(site, browsers):
    port = site["host"].split(":")[1]
    with pytest.raises(crawler.StartElsewhere) as said:
        crawler.crawl(_bare(site, "/to-other"))
    assert str(said.value) == (f"The address opens another site: localhost:{port}. If it is yours, add it under "
                               "Other addresses it may visit")
    assert browsers and not any(b.is_connected() for b in browsers)


def test_a_named_other_site_is_followed(site):
    port = site["host"].split(":")[1]
    for named in ({"allowed_domains": [f"localhost:{port}"]}, {"excursion_domains": ["localhost*"]}):
        run = crawler.crawl({**_bare(site, "/to-other"), **named, "limits": {"max_depth": 1}})
        assert run.states


def test_the_command_line_and_a_scripted_scenario_stop_there_too(site, tmp_path):
    done = _cli(tmp_path, _bare(site, "/to-other"))
    assert done.returncode != 0 and "opens another site" in done.stderr and "Traceback" not in done.stderr
    assert not (tmp_path / "out" / "flows.json").exists()
    config = {**_bare(site, "/to-other"), "handoff": {"steps": [{"seed_url": _bare(site, "/a")["start_url"]}]}}
    with pytest.raises(crawler.StartElsewhere):
        crawler.run_handoff_scenario(config)


def test_the_handoff_command_says_it_without_a_traceback(site, tmp_path):
    config = {**_bare(site, "/to-other"), "handoff": {"steps": [{"seed_url": _bare(site, "/a")["start_url"]}]}}
    (tmp_path / "c.json").write_text(json.dumps(config), encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
    done = subprocess.run([sys.executable, "-m", "flowscout.cli", "handoff", "--config", "c.json", "--out", "out",
                           "--no-state"], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=300)
    assert done.returncode == cli.COULD_NOT_RUN and "opens another site" in done.stderr and "Traceback" not in done.stderr


def _message(call):
    with pytest.raises(Exception) as said:
        call()
    return f"{said.value}\n\nTraceback (most recent call last):\n  File network_guard.py, locales.py"


def test_a_wrong_setting_names_its_field_from_the_words_really_raised():
    said = lambda call: (lambda r: (r["why"], r["field"]))(runs_module.reason(None, _message(call)))
    unset = {"credentials": {"password": "${NOT_SET_ANYWHERE}"}}
    assert said(lambda: redaction.resolve_env(unset, env={})) == ("sign_in_value", "users")
    card = {"payment_sandbox": {"fields": {"cardNumber": "${NOT_SET_ANYWHERE}"}}}
    assert said(lambda: redaction.resolve_env(card, env={})) == ("sign_in_value", "sandbox")
    assert said(lambda: network_guard.parse_allow({"network_guard": {"allow": [{"method": "GET"}]}})) == ("setting", "guard_allow")
    both = {"locales": {"patterns": {"en": "/en", "uk": "/en"}}}
    assert said(lambda: locales.Locales.from_config(both)) == ("setting", "locales")
    assert said(lambda: actions.api_wait_ms_from({"limits": {"api_wait_ms": -1}})) == ("setting", "api_wait")
    assert said(lambda: actions.stable_quiet_ms_from({"limits": {"stable_quiet_ms": -1}})) == ("setting", "stable_quiet")
    assert said(lambda: crawler.second_pass_from({"limits": {"second_pass": "yes"}})) == ("setting", "second_pass")
    assert said(lambda: crawler.cluster_options({"collapse_link_clusters": "yes"})) == ("setting", "collapse_link_clusters")
    # a traceback that only mentions a file of that name is not that setting
    assert runs_module.reason(None, "boom\n\nFile network_guard.py, locales.py")["field"] is None


def test_every_named_field_is_on_the_page():
    form = json.loads((ROOT / "flowscout" / "web" / "static" / "form.json").read_text(encoding="utf-8"))
    ids = {f["id"] for g in form["groups"] for f in g["fields"]}
    assert {field for _w, _y, field in runs_module._SETTINGS} | {"users", "sandbox"} <= ids


def test_an_unset_variable_refused_at_the_start_names_its_field(site, work, monkeypatch):
    from fastapi.testclient import TestClient
    from flowscout.web import app
    monkeypatch.delenv("NOT_SET_ANYWHERE", raising=False)
    answer = TestClient(app.app).post("/api/runs", json={**_bare(site), "credentials": {"password": "${NOT_SET_ANYWHERE}"}})
    assert answer.status_code == 400 and answer.json()["field"] == "users" and "NOT_SET" in answer.json()["detail"]


def test_compare_only_saves_no_first_baseline_until_asked(site, work):
    config = _config(site)
    run_id = assemble.create_run(dict(config), baseline="compare")
    assert _wait(run_id).status == "done"
    assert not _state_bytes(work)
    found = runs_module.found(run_id)["changes"]
    assert found["baseline"] and not found["recorded"]
    assemble.save_as_baseline(run_id)
    saved = _state_bytes(work)
    assert saved and runs_module.found(run_id)["changes"]["recorded"] and not assemble._active
    with pytest.raises(ValueError, match="has a baseline already"):
        assemble.save_as_baseline(run_id)
    assert _state_bytes(work) == saved
    # what was saved later is what would have been saved at once: the next run finds nothing new, changed or missing
    again = assemble.create_run(dict(config), baseline="compare")
    assert _wait(again).status == "done"
    assert runs_module.found(again)["changes"]["events"] == [] and _state_bytes(work) == saved
    # and with a baseline there, "compare only" leaves it as it is while "check" of a new project still takes it
    assert _wait(assemble.create_run(_config(site, project="scripted"), baseline="check")).status == "done"
    assert len(_state_bytes(work)) > len(saved)


def test_only_a_finished_run_can_become_a_baseline(site, work, monkeypatch):
    class Stopping(progress.Progress):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.on_step = lambda watch: watch.pressed == 1 and watch.request_stop()
    monkeypatch.setattr(assemble.progress, "Progress", Stopping)
    run_id = assemble.create_run(_config(site), baseline="compare")
    _wait(run_id)
    monkeypatch.undo()
    os.chdir(work)
    with pytest.raises(ValueError, match="did not finish"):
        assemble.save_as_baseline(run_id)
    assert not _state_bytes(work)


@pytest.mark.parametrize("operation", ["resume", "resume all", "combination", "pairwise"])
def test_a_stop_after_a_continuation_has_walked_writes_nothing(site, work, monkeypatch, operation):
    run_id, flows = _finished_run(site, limits={"max_depth": 1} if operation.startswith("resume") else {})
    run = assemble._load_run(run_id)
    before = flows.read_bytes()
    name = {"resume": "resume_flow", "resume all": "resume_flow", "combination": "explore_combination",
            "pairwise": "explore_combinations_pairwise"}[operation]
    real = getattr(assemble, name)

    def walk_then_stop(*args, **kwargs):
        answer = real(*args, **kwargs)
        assert assemble.request_stop(run_id) is True
        return answer
    monkeypatch.setattr(assemble, name, walk_then_stop)
    if operation == "resume":
        result = assemble.resume_flow_in_run(run_id, next(f.id for f in run.flows if f.resumable), {"max_depth": 3})
    elif operation == "resume all":
        result = assemble.resume_all_blocked_in_run(run_id, depth_increment=2)
        assert result["results"] == []
    else:
        fp, picked = next((fp, [i for i, c in enumerate(n.candidates) if c.is_choice]) for fp, n in run.states.items()
                          if any(c.is_choice for c in n.candidates))
        result = (assemble.explore_combination_in_run(run_id, fp, picked[:1], {}) if operation == "combination"
                  else assemble.explore_combinations_pairwise_in_run(run_id, fp, {}))
    assert result["stopped"] and result["delta"]["new_flows"] == 0
    assert flows.read_bytes() == before and not assemble._active


def test_a_continuation_that_is_writing_refuses_a_stop(site, work, monkeypatch):
    run_id, _flows = _finished_run(site, limits={"max_depth": 1})
    target = next(f for f in assemble._load_run(run_id).flows if f.resumable)
    asked, real = [], assemble.render_html

    def report(*args, **kwargs):
        asked.append(assemble.request_stop(run_id))
        return real(*args, **kwargs)
    monkeypatch.setattr(assemble, "render_html", report)
    writes = assemble._flow_delta

    def delta(before, after):
        if assemble._active:
            asked.append(assemble.request_stop(run_id))
        return writes(before, after)
    monkeypatch.setattr(assemble, "_flow_delta", delta)
    result = assemble.resume_flow_in_run(run_id, target.id, {"max_depth": 2})
    assert not result.get("stopped") and asked and asked[0] is False
