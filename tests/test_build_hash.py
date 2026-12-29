"""`built_by` compares the CODE, not the commit (Dec 2026).

A commit that touches only ROADMAP.md is another commit with the same code: the warning "the baseline was made by
another FlowScout" fired on it (the private site control run, 4b8038c vs 44dc753) and would have fired on every docs commit.
What decides "another build" is now the hash of the package's source files; the browser stack is a difference of its
own; the commit stays as information. The baseline's build and the previous run's build are kept apart."""
import json
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from flowscout import build_info, change_detection, project_state, rerun
from flowscout import verify as V
from flowscout.models import ChangeReport, FlowStatus, RunResult


@pytest.fixture(autouse=True)
def _isolated_projects(tmp_path, monkeypatch):
    """Fake runs (identity and content hash stubbed), as in test_change_detection: what is tested is the build."""
    monkeypatch.setattr(project_state, "PROJECTS_DIR", tmp_path / "projects")
    for mod in (project_state,):
        monkeypatch.setattr(mod, "flow_identity", lambda flow, states, masker=None: f"id-{flow.id}")
        monkeypatch.setattr(mod, "content_hash", lambda flow, masker=None: f"hash-{flow.id}")
    monkeypatch.setattr(project_state, "mutating_signature_set", lambda flow: frozenset())


def make_run(flow_ids=(1, 2)):
    flows = [SimpleNamespace(id=i, status=FlowStatus.UNIQUE, persona="default", end_state_fp="s", stopped_at_depth=False, by_shorter_path=False,
                             transitions=[SimpleNamespace(action_label=f"step {i}", from_fp="s", to_fp="s")]) for i in flow_ids]
    return SimpleNamespace(project="p", config={}, start_url="http://x.test/", testable_flows=lambda: flows,
                           states={"s": SimpleNamespace(url_pattern="/")}, flows=flows, budget_stops=lambda: [])


def as_built_by(monkeypatch, **fields):
    info = {"version": "1.0", "commit": "aaa1111", "dirty": False, "code_hash": "c" * 64,
            "playwright_version": "1.62.0", "browser_version": "136.0.1", **fields}
    monkeypatch.setattr(build_info, "describe", lambda browser_version="": dict(info))


def make_package(root: Path, files: dict[str, bytes]) -> Path:
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return root


BASE = {"__init__.py": b"", "crawler.py": b"x = 1\ny = 2\n", "web/app.py": b"app = 1\n", "web/runs.py": b"runs = 1\n",
        "web/__main__.py": b"run()\n", "web/static/index.html": b"<p>ui</p>\n"}


# ------------------------------------------------------------------------------------------- the hash itself
def test_one_line_changed_in_a_python_file_changes_the_hash(tmp_path):
    a = make_package(tmp_path / "a", BASE)
    b = make_package(tmp_path / "b", {**BASE, "crawler.py": b"x = 1\ny = 3\n"})
    assert build_info.hash_code(a) != build_info.hash_code(b)


def test_crlf_and_lf_checkouts_of_the_same_code_give_the_same_hash(tmp_path):
    lf = make_package(tmp_path / "lf", BASE)
    crlf = make_package(tmp_path / "crlf", {k: v.replace(b"\n", b"\r\n") for k, v in BASE.items()})
    assert build_info.hash_code(lf) == build_info.hash_code(crlf)


def test_pycache_and_compiled_files_are_not_part_of_the_hash(tmp_path):
    a = make_package(tmp_path / "a", BASE)
    h = build_info.hash_code(a)
    make_package(a, {"__pycache__/crawler.cpython-312.pyc": b"\x00\x01", "crawler.pyc": b"zz"})
    assert build_info.hash_code(a) == h
    (a / "__pycache__" / "crawler.cpython-312.pyc").write_bytes(b"changed")
    assert build_info.hash_code(a) == h


def test_only_what_cannot_change_a_crawl_is_left_out_of_the_hash(tmp_path):
    """Not "the web folder": the static page and the server's launcher are out; the app's config defaults and the
    way a run from the UI is assembled (web/runs.py) are in."""
    a = make_package(tmp_path / "a", BASE)
    h = build_info.hash_code(a)
    (a / "web/static/index.html").write_bytes(b"<p>another ui</p>\n")
    (a / "web/__main__.py").write_bytes(b"other()\n")
    assert build_info.hash_code(a) == h
    for rel in ("web/runs.py", "web/app.py"):
        (a / rel).write_bytes(b"changed = 1\n")
        assert build_info.hash_code(a) != h, rel
        (a / rel).write_bytes(BASE[rel])
    assert build_info.hash_code(a) == h


def test_the_path_is_part_of_the_hash_and_is_written_with_forward_slashes(tmp_path):
    a = make_package(tmp_path / "a", BASE)
    moved = make_package(tmp_path / "b", {("other.py" if k == "crawler.py" else k): v for k, v in BASE.items()})
    assert build_info.hash_code(a) != build_info.hash_code(moved)
    assert "web/app.py" in [name for name, _ in build_info._code_files(a)]       # "/" on Windows too


def test_the_real_package_has_a_hash_and_the_default_is_stable():
    h = build_info.code_hash()
    assert len(h) == 64 and h == build_info.code_hash() == build_info.hash_code(Path(build_info.__file__).parent)


# --------------------------------------------------------------------------------------------- commit, as information
def _git(path, *args):
    return subprocess.run(["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          capture_output=True, text=True, check=True)


def test_a_copy_without_git_records_the_hash_and_an_unknown_commit(tmp_path, monkeypatch):
    for name in [n for n in os.environ if n.startswith("GIT_")]:     # a hook run from a linked worktree sets GIT_DIR
        monkeypatch.delenv(name)
    pkg = make_package(tmp_path / "copy" / "flowscout", BASE)
    assert build_info.git_commit(tmp_path / "copy") == {"commit": "", "dirty": None}
    assert len(build_info.hash_code(pkg)) == 64
    assert "commit unknown" in build_info.label({"version": "1.0", "code_hash": "ab" * 32})


def test_a_package_inside_someone_elses_repository_does_not_take_that_repositorys_commit(tmp_path, monkeypatch):
    if not shutil.which("git"):
        pytest.skip("git is not available")
    # Run from a git hook, GIT_INDEX_FILE / GIT_DIR of the OUTER commit are in the environment and every git call here
    # (the test's and build_info's) would act on that repository instead of the temporary one.
    for name in [n for n in os.environ if n.startswith("GIT_")]:
        monkeypatch.delenv(name)
    _git(tmp_path, "init", "-q")
    (tmp_path / "f.txt").write_text("x")
    _git(tmp_path, "add", "f.txt")
    _git(tmp_path, "commit", "-q", "-m", "c")
    inner = tmp_path / "venv" / "site-packages"
    inner.mkdir(parents=True)
    assert build_info.git_commit(tmp_path)["commit"]                              # the repository itself: its commit
    assert build_info.git_commit(inner) == {"commit": "", "dirty": None}          # a folder inside it: not its commit


# ------------------------------------------------------------------------------------------------ the comparison
SAME = {"version": "1.0", "commit": "aaa1111", "code_hash": "a" * 64, "playwright_version": "1.62.0", "browser_version": "136"}


def test_same_code_in_another_commit_is_not_another_build():
    other = dict(SAME, commit="bbb2222", dirty=True)
    assert not build_info.compare(SAME, other).any and not build_info.differs(SAME, other)


def test_other_code_is_another_build_whatever_the_commit_says():
    assert build_info.compare(SAME, dict(SAME, code_hash="b" * 64)) == (True, False, False)
    assert build_info.compare(SAME, dict(SAME, code_hash="b" * 64, commit="aaa1111")).code


def test_a_record_without_a_hash_is_compared_by_commit_and_says_so():
    old = {"version": "1.0", "commit": "aaa1111"}
    assert build_info.compare(old, SAME) == (False, False, True)
    assert build_info.compare(old, dict(SAME, commit="zzz")) == (True, False, True)
    assert build_info.compare({}, SAME) == (True, False, True) and build_info.compare(None, SAME).code


def test_the_browser_stack_is_a_difference_of_its_own_and_only_where_both_recorded_it():
    assert build_info.compare(SAME, dict(SAME, playwright_version="1.65.0")) == (False, True, False)
    assert build_info.compare(SAME, dict(SAME, browser_version="137")) == (False, True, False)
    no_browser = {k: v for k, v in SAME.items() if k not in ("playwright_version", "browser_version")}
    assert not build_info.compare(no_browser, SAME).any                        # an older record: nothing to compare


def test_label_shows_the_start_of_the_hash_next_to_the_commit():
    assert build_info.label({"version": "0.1.0", "commit": "4b8038c", "code_hash": "a1b2c3d4e5f6" + "0" * 52}) == \
        "0.1.0 @ 4b8038c (code a1b2c3d4e5f6)"


# --------------------------------------------------------------------------------------------- change detection
def test_a_docs_only_commit_raises_no_note(monkeypatch):
    as_built_by(monkeypatch, commit="4b8038c")
    project_state.record_run(make_run(), "r1")
    as_built_by(monkeypatch, commit="44dc753")                                  # ROADMAP.md only: same code hash
    report = change_detection.detect_changes(make_run())
    assert report.builder_note is None and report.baseline_build_note is None


def test_changed_code_raises_the_note_naming_both_builds(monkeypatch):
    as_built_by(monkeypatch)
    project_state.record_run(make_run(), "r1")
    as_built_by(monkeypatch, code_hash="d" * 64)
    note = change_detection.detect_changes(make_run()).builder_note
    assert "the previous recorded run was made by" in note and "code cccccccccccc" in note and "code dddddddddddd" in note
    assert "browser differs" not in note and "older record" not in note


def test_another_browser_with_the_same_code_says_the_browser_differs_not_the_crawler(monkeypatch):
    as_built_by(monkeypatch)
    project_state.record_run(make_run(), "r1")
    as_built_by(monkeypatch, playwright_version="1.65.0", browser_version="140.0.1")
    note = change_detection.detect_changes(make_run()).builder_note
    assert "the browser differs" in note and "Playwright 1.62.0" in note and "Playwright 1.65.0" in note
    assert "the crawler itself may have changed" not in note


def test_both_differences_give_both_sentences(monkeypatch):
    as_built_by(monkeypatch)
    project_state.record_run(make_run(), "r1")
    as_built_by(monkeypatch, code_hash="d" * 64, playwright_version="1.65.0")
    note = change_detection.detect_changes(make_run()).builder_note
    assert "the crawler itself may have changed" in note and "the browser differs" in note


def test_an_older_record_is_compared_by_commit_with_that_wording(monkeypatch):
    as_built_by(monkeypatch, code_hash="", playwright_version="", browser_version="")     # written before the hash
    project_state.record_run(make_run(), "r1")
    as_built_by(monkeypatch, commit="bbb2222")
    report = change_detection.detect_changes(make_run())
    assert "an older record, compared by commit" in report.builder_note
    assert "an older record, compared by commit" in report.baseline_build_note
    as_built_by(monkeypatch, code_hash="", playwright_version="", browser_version="")
    project_state.record_run(make_run(), "r2")
    as_built_by(monkeypatch, code_hash="", commit="aaa1111", playwright_version="", browser_version="")
    assert change_detection.detect_changes(make_run()).builder_note is None             # the same commit: no silent change of rule


def test_the_first_run_after_this_change_is_the_only_one_that_compares_by_commit(monkeypatch):
    """Every existing baseline has no hash: its first run gets the older-record note once and records the hash,
    after which the comparison is by code."""
    as_built_by(monkeypatch, code_hash="", playwright_version="", browser_version="", commit="4b8038c")
    project_state.record_run(make_run(), "r1")
    as_built_by(monkeypatch, commit="44dc753")
    assert change_detection.detect_changes(make_run()).builder_note
    project_state.record_run(make_run(), "r2")
    as_built_by(monkeypatch, commit="55ee864")                                  # a docs-only commit later
    assert change_detection.detect_changes(make_run()).builder_note is None


# ------------------------------------------------------------------------ the baseline's build and the last run's
def test_the_baseline_build_is_set_by_the_first_run_and_not_moved_by_later_ones(monkeypatch):
    as_built_by(monkeypatch, commit="aaa1111", code_hash="1" * 64)
    project_state.record_run(make_run(), "r1")
    as_built_by(monkeypatch, commit="bbb2222", code_hash="2" * 64)
    project_state.record_run(make_run(), "r2")
    st = project_state.load("p")
    assert st.baseline_built_by["code_hash"] == "1" * 64 and st.last_built_by["code_hash"] == "2" * 64


def test_the_note_compares_with_the_previous_run_and_the_baseline_gets_its_own_information_line(monkeypatch):
    as_built_by(monkeypatch, code_hash="1" * 64)
    project_state.record_run(make_run(), "r1")                                   # the baseline
    as_built_by(monkeypatch, code_hash="2" * 64)
    project_state.record_run(make_run(), "r2")                                   # the previous run: a later code
    report = change_detection.detect_changes(make_run())                         # this run: the same code as r2
    assert report.builder_note is None                                           # same as the previous run: no warning
    assert "the baseline was taken by" in report.baseline_build_note and "code 111111111111" in report.baseline_build_note
    as_built_by(monkeypatch, code_hash="3" * 64)
    note = change_detection.detect_changes(make_run()).builder_note
    assert "the previous recorded run" in note and "code 222222222222" in note and "code 111111111111" not in note


def test_a_state_with_only_the_old_built_by_reads_it_as_both(monkeypatch):
    as_built_by(monkeypatch)
    project_state.record_run(make_run(), "r1")
    path = project_state.state_path("p")
    data = json.loads(path.read_text(encoding="utf-8"))
    legacy = {"version": "1.0", "commit": "old1111", "dirty": False}
    del data["baseline_built_by"], data["last_built_by"]
    data["built_by"] = legacy
    path.write_text(json.dumps(data), encoding="utf-8")
    st = project_state.load("p")
    assert st.baseline_built_by == legacy and st.last_built_by == legacy
    project_state.record_run(make_run(), "r2")
    st = project_state.load("p")
    assert st.baseline_built_by == legacy and st.last_built_by["code_hash"] == "c" * 64


def test_the_saved_report_carries_the_baseline_line_and_old_files_without_it_load(monkeypatch):
    as_built_by(monkeypatch, code_hash="1" * 64)
    project_state.record_run(make_run(), "r1")
    as_built_by(monkeypatch, code_hash="2" * 64)
    report = change_detection.detect_changes(make_run())
    again = ChangeReport.from_json(json.loads(json.dumps(report.to_json())))
    assert again.baseline_build_note == report.baseline_build_note and again.baseline_build_note
    old = report.to_json()
    del old["baseline_build_note"]
    assert ChangeReport.from_json(old).baseline_build_note is None


# ----------------------------------------------------------------------------------------------- the browser version
def test_the_browser_version_goes_from_the_run_into_the_build_it_is_stamped_with(monkeypatch, tmp_path):
    import argparse
    from flowscout import cli
    seen = {}
    monkeypatch.setattr(build_info, "describe", lambda browser_version="": seen.setdefault("v", browser_version) and {"browser_version": browser_version, "version": "1"})
    monkeypatch.setattr(cli, "_write_outputs", lambda *a, **k: None)
    run = RunResult(project="p", start_url="http://x.test/", config={})
    run.browser_version = "136.0.7103.25"
    with pytest.raises(SystemExit):
        cli._finish_run(run, argparse.Namespace(out=str(tmp_path / "out"), tcms=None, gap_threshold=0.5, no_state=False, state_readonly=False))
    assert run.built_by["browser_version"] == "136.0.7103.25" and seen["v"] == "136.0.7103.25"


def test_the_browser_version_survives_the_run_file():
    run = RunResult(project="p", start_url="http://x", config={})
    assert "browser_version" not in run.to_json()
    run.browser_version = "136"
    assert RunResult.from_json(json.loads(json.dumps(run.to_json()))).browser_version == "136"


def test_a_crawl_records_the_version_of_the_browser_it_launched():
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright
    try:
        with sync_playwright() as pw:
            real = pw.chromium.launch()
            version = real.version
            real.close()
    except Exception:
        pytest.skip("Playwright Chromium is not available")

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<!doctype html><title>t</title><a href='/x'>x</a>")
    server = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        from flowscout.crawler import crawl
        run = crawl({"project": "bv", "start_url": f"http://127.0.0.1:{server.server_address[1]}/", "allow_mutating": False,
                     "limits": {"max_depth": 1, "max_breadth_per_state": 2, "max_states": 3, "max_flows": 3},
                     "allowed_domains": ["127.0.0.1"], "semantic_dedup": {"enabled": False}})
    finally:
        server.shutdown()
    assert run.browser_version == version and version


def test_a_rerun_header_records_the_code_hash_and_the_browser_it_was_given():
    out = rerun.flowscout_build("136.0.1")
    assert out["browser_version"] == "136.0.1" and out["code_hash"] == build_info.code_hash()
    assert out["playwright_version"] == build_info.playwright_version()


# ---------------------------------------------------------------------------------------------------- verify
def doc(name, flowscout, label="control"):
    return {"_path": f"{name}/rerun.json", "label": label, "run_status": "complete",
            "reference": {"structure_sha256": "s", "run_id": "r"}, "blast": {"sha256": "b"},
            "params": {"wait_ms": 1000, "include_mutating": False, "flowscout": flowscout},
            "flows": [], "reference_notes": {"flags": {"active": []}}, "flags_at_run": {"active": []}, "condition": "x"}


def test_verify_accepts_commits_that_differ_with_the_same_code_and_says_so():
    warnings = V.check_comparable([doc("c1", SAME)], doc("f", dict(SAME, commit="bbb2222"), "fault"))
    assert any("different commits" in w and "same code" in w for w in warnings)


def test_verify_refuses_other_code_even_on_the_same_commit():
    with pytest.raises(V.VerifyError, match="FlowScout code"):
        V.check_comparable([doc("c1", SAME)], doc("f", dict(SAME, code_hash="b" * 64), "fault"))


def test_verify_refuses_another_playwright_or_browser_with_the_same_code():
    for field, value in (("playwright_version", "1.65.0"), ("browser_version", "140")):
        with pytest.raises(V.VerifyError, match="the browser"):
            V.check_comparable([doc("c1", SAME)], doc("f", dict(SAME, **{field: value}), "fault"))


def test_verify_compares_a_record_without_a_hash_by_commit_strictly():
    old = {"commit": "c0", "dirty": False}
    V.check_comparable([doc("c1", old)], doc("f", old, "fault"))
    with pytest.raises(V.VerifyError, match="commit"):
        V.check_comparable([doc("c1", old)], doc("f", dict(old, commit="c1"), "fault"))
    with pytest.raises(V.VerifyError, match="commit"):                              # old record against a new one
        V.check_comparable([doc("c1", old)], doc("f", dict(SAME, commit="c1"), "fault"))


def test_verify_still_warns_about_uncommitted_changes_only_where_the_hash_does_not_cover_them():
    dirty_old = {"commit": "c0", "dirty": True}
    assert any("uncommitted" in w for w in V.check_comparable([doc("c1", dirty_old)], doc("f", dirty_old, "fault")))
    dirty_new = dict(SAME, dirty=True)
    assert not any("uncommitted" in w for w in V.check_comparable([doc("c1", dirty_new)], doc("f", dirty_new, "fault")))


def test_a_project_with_no_run_is_said_as_not_checked_never_as_checked():
    from flowscout import build_info
    entry = {"crawl_hash": "a" * 64, "commit": "c", "date": "d", "projects": {"one": {}},
             "not_checked": {"shop": "the demo was not running"}}
    ok, text = build_info.check_verified("a" * 64, [entry])
    assert ok and "not checked: shop (the demo was not running)" in text and "verified for: one (" in text
    ok, text = build_info.check_verified("a" * 64, [entry], ["shop"])
    assert not ok and "not checked: shop" in text
    ok, text = build_info.check_verified("a" * 64, [{**entry, "projects": {"one": {}, "shop": {}}}])
    assert ok and "not checked" not in text                      # a run since then covers it
