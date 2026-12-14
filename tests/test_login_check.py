"""checks/login_reached.py: passes only when the sign-in form was submitted, it left the sign-in page, and every
named page was reached after it (Dec 2026)."""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("login_reached", ROOT / "checks" / "login_reached.py")
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

BASE = "https://hr.example/web/auth/login"
EXPECTED = {"submit": "Login", "reached": ["/dashboard/index", "/pim/list"]}
STATES = {k: {"url_pattern": "https://hr.example/web" + v} for k, v in
          {"in": "/auth/login", "dash": "/dashboard/index", "pim": "/pim/list", "other": "/help"}.items()}
LOGIN = 'Fill form and submit "Login" (username, password)'


def step(label, to, outcome="ok"):
    return {"action_label": label, "to_fp": to, "outcome": outcome}


def run(*flows, states=STATES):
    return {"start_url": BASE, "states": states, "flows": [{"transitions": list(f)} for f in flows]}


GOOD = [step(LOGIN, "dash"), step('Open "PIM"', "pim")]


def test_signed_in_and_every_page_reached_passes():
    code, lines = check.judge(run(GOOD), EXPECTED)
    assert code == check.PASSED and lines[-1] == "PASS"


@pytest.mark.parametrize("first", [
    step('Click "Login"', "dash"),              # the heading took the click: the form was never filled
    step(LOGIN, "in"),                          # still on the sign-in page
    step(LOGIN, "dash", "rejected"),
    step(LOGIN, "dash", "error"),
    step(LOGIN, None),
], ids=["not submitted", "stayed", "rejected", "error", "nowhere"])
def test_without_a_sign_in_it_fails_whatever_else_was_reached(first):
    code, lines = check.judge(run([first, step('Open "PIM"', "pim")]), EXPECTED)
    assert code == check.FAILED and "left the sign-in page" in lines[0]


def test_one_page_not_reached_fails_and_is_named():
    code, lines = check.judge(run([step(LOGIN, "dash")]), EXPECTED)
    assert code == check.FAILED and lines[-1] == "FAIL"
    assert any(line.startswith("FAIL") and "/pim/list" in line for line in lines)


def test_a_page_reached_without_signing_in_does_not_count():
    code, _ = check.judge(run([step(LOGIN, "dash")], [step('Open "PIM"', "pim")]), EXPECTED)
    assert code == check.FAILED


def test_a_run_that_read_nothing_is_not_a_result():
    assert check.judge(run(GOOD, states={}), EXPECTED)[0] == check.NO_RESULT


def test_the_command_reads_the_run_and_the_config(tmp_path, capsys):
    (tmp_path / "flows.json").write_text(json.dumps(run(GOOD)), encoding="utf-8")
    config = tmp_path / "c.json"
    config.write_text(json.dumps({"login_check": EXPECTED}), encoding="utf-8")
    assert check.main([str(tmp_path), "--config", str(config)]) == check.PASSED
    assert "PASS" in capsys.readouterr().out
    for broken in ({}, {"login_check": {"submit": "Login", "reached": []}}):
        config.write_text(json.dumps(broken), encoding="utf-8")
        assert check.main([str(tmp_path), "--config", str(config)]) == check.NO_RESULT      # nothing expected is not a pass
    config.write_text(json.dumps({"login_check": EXPECTED}), encoding="utf-8")
    assert check.main([str(tmp_path / "absent"), "--config", str(config)]) == check.NO_RESULT


def test_the_orangehrm_config_names_what_its_check_expects():
    expected = json.loads((ROOT / "configs" / "orangehrm-demo.json").read_text(encoding="utf-8"))["login_check"]
    assert expected["submit"] == "Login" and "/web/index.php/dashboard/index" in expected["reached"]
    assert len(expected["reached"]) >= 4
