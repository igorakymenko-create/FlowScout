"""`.githooks/pre-commit`, run by a real git in a temporary repository: nothing is committed on main, and a test run
leaves its whole output in a log. The temporary repository has its own tiny suite, so the test does not run itself."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parent.parent / ".githooks"


@pytest.fixture()
def repo(tmp_path, monkeypatch):
    if not shutil.which("git"):
        pytest.skip("git is not available")
    for name in [n for n in os.environ if n.startswith("GIT_")]:  # a commit from a hook must not reach outside
        monkeypatch.delenv(name)

    def git(*args):
        return subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t",
                               "-c", f"core.hooksPath={HOOKS.as_posix()}", *args], capture_output=True, text=True)

    assert git("init", "-q").returncode == 0
    assert git("symbolic-ref", "HEAD", "refs/heads/main").returncode == 0
    (tmp_path / "note.md").write_text("x")
    assert git("add", "note.md").returncode == 0
    return git


def test_a_commit_on_main_is_refused_even_of_documentation_alone(repo):
    done = repo("commit", "-q", "-m", "c")
    assert done.returncode != 0 and "no commits on main" in done.stderr
    assert repo("rev-parse", "--verify", "-q", "HEAD").returncode != 0          # nothing was committed


@pytest.mark.parametrize("branch", ["work", "main-fix"])
def test_a_commit_on_another_branch_passes(repo, branch):
    assert repo("checkout", "-q", "-b", branch).returncode == 0
    done = repo("commit", "-q", "-m", "c")
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("passes", [True, False])
def test_a_test_run_leaves_a_log_and_names_the_failed_test_last(repo, tmp_path, monkeypatch, passes):
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    assert repo("checkout", "-q", "-b", "work").returncode == 0
    (tmp_path / "test_tiny.py").write_text(f"def test_tiny_one():\n    print('seen in the log')\n    assert {passes}\n")
    assert repo("add", "test_tiny.py").returncode == 0
    done = repo("commit", "-q", "-m", "c")
    assert (done.returncode == 0) is passes, done.stdout + done.stderr
    (log,) = (tmp_path / ".hook-logs").iterdir()                                 # the status file is gone
    text = log.read_text(encoding="utf-8", errors="replace")
    assert ("1 passed" if passes else "1 failed") in text
    if not passes:
        assert "seen in the log" in text
        last = done.stderr.strip().splitlines()[-2:]
        assert last[0].startswith("FAILED test_tiny.py::test_tiny_one") and log.name in last[1]
