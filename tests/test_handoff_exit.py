"""A plain `handoff` whose scenario did not reach its last step never exits 0. A step that errored exits 6, whichever
way it errored; the judged outcomes (1, 4, 5) are covered in test_step_effect.py and test_no_values.py. Code 1
means "a step was rejected" only: whatever keeps the command from doing its work exits 2."""
import json

import pytest

from flowscout import cli, crawler
from tests.test_step_effect import _config, url  # noqa: F401  (url is a fixture)


def _exit(tmp_path, monkeypatch, *steps, **config):
    monkeypatch.chdir(tmp_path)
    cfg = _config(config.pop("url"), allow_mutating=True, handoff={"steps": list(steps)}, **config)
    (tmp_path / "c.json").write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["flowscout", "handoff", "--config", "c.json", "--out", "out", "--no-state"])
    try:
        cli.main()
    except SystemExit as exc:
        return exc.code, (tmp_path / "out" / "report.html").exists()
    return 0, (tmp_path / "out" / "report.html").exists()


@pytest.mark.parametrize("broken", [
    {"persona": "nobody", "seed_url": "{url}/ok"},
    {"seed_url": "{url}/ok", "storage_state": "{{never}}"},
    {"seed_url": "{url}/ok", "action": "No such button"},
    {"seed_url": "{url}/ok", "capture": {"pattern": "/requests/(\\d+)", "as": "id"}},
    {"seed_url": "{url}/{{never_captured}}"},
    {"neither": "seed_url nor find"},
], ids=["persona", "session", "action", "capture", "placeholder", "no-kind"])
def test_an_errored_step_exits_6_and_the_report_is_written(url, tmp_path, monkeypatch, broken):
    step = {k: v.replace("{url}", url).replace("{{", "{").replace("}}", "}") if isinstance(v, str) else v
            for k, v in broken.items()}
    assert _exit(tmp_path, monkeypatch, {"seed_url": url + "/ok", "action": "Send"}, step, url=url) == (6, True)


def test_a_session_that_cannot_be_captured_exits_6(url, tmp_path, monkeypatch):
    real, calls = crawler.guarded_context, []

    class Broken:                          # the context that replays the step once more, to save its session
        def new_page(self):
            return self

        def goto(self, *a, **kw):
            raise RuntimeError("no session today")

        def close(self):
            pass

    def third_is_broken(*a, **kw):     # one context finds the button, one presses it, the third saves the session
        calls.append(1)
        return Broken() if len(calls) == 3 else real(*a, **kw)

    monkeypatch.setattr(crawler, "guarded_context", third_is_broken)
    step = {"seed_url": url + "/ok", "action": "Send", "capture_session": "s"}
    assert _exit(tmp_path, monkeypatch, step, url=url) == (6, True)
    assert "could not capture session" in (tmp_path / "out" / "report.html").read_text(encoding="utf-8")


def test_a_step_that_raises_exits_6_not_1(url, tmp_path, monkeypatch):
    def crash(*a, **kw):
        raise ValueError("boom")
    monkeypatch.setattr(crawler, "_handoff_direct_step", crash)
    assert _exit(tmp_path, monkeypatch, {"seed_url": url + "/ok", "action": "Send"}, url=url) == (6, True)
    assert "ValueError: boom" in (tmp_path / "out" / "report.html").read_text(encoding="utf-8")


def test_a_scenario_that_finishes_exits_0(url, tmp_path, monkeypatch):
    step = {"seed_url": url + "/ok", "action": "Send"}
    assert _exit(tmp_path, monkeypatch, step, step, url=url) == (0, True)


def _command(monkeypatch, *args):
    monkeypatch.setattr("sys.argv", ["flowscout", "handoff", "--out", "out", *args])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    return stopped.value.code


GOOD = {"project": "it", "start_url": "http://127.0.0.1:9/", "allowed_domains": ["127.0.0.1"],
        "handoff": {"steps": [{"seed_url": "http://127.0.0.1:9/"}]}}


@pytest.mark.parametrize("text", [
    None, "{not json", "[]", json.dumps({"project": "it"}), json.dumps({**GOOD, "handoff": {"steps": []}}),
    json.dumps({**GOOD, "network_guard": {"allow": "everything"}}),
], ids=["missing", "not-json", "not-an-object", "no-handoff", "no-steps", "bad-guard"])
def test_an_error_before_the_scenario_starts_exits_2(tmp_path, monkeypatch, text):
    monkeypatch.chdir(tmp_path)
    if text is not None:
        (tmp_path / "c.json").write_text(text, encoding="utf-8")
    assert _command(monkeypatch, "--config", "c.json", "--no-state") == 2


def test_contradicting_flags_exit_2(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert _command(monkeypatch, "--config", "c.json", "--no-state", "--state-readonly") == 2
    assert "use one of them" in capsys.readouterr().err


def test_an_unreadable_env_file_exits_2(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env.local").write_bytes(b"A=\xff\xfe\x00")
    assert _command(monkeypatch, "--config", "c.json", "--no-state") == 2


def test_a_crash_while_writing_the_reports_exits_2(url, tmp_path, monkeypatch, capsys):
    def full_disk(*a, **kw):
        raise OSError("no space left")
    monkeypatch.setattr(cli, "_write_outputs", full_disk)
    step = {"seed_url": url + "/422", "action": "Send"}          # rejected, but the command did not do its work
    assert _exit(tmp_path, monkeypatch, step, url=url)[0] == 2
    assert "OSError: no space left" in capsys.readouterr().err
