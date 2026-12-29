"""The crawler side of the code hash (step 0 of the integration plan, Dec 2026).

`build_info.code_hash()` is the whole package; `crawl_hash()` leaves out the VIEW modules (map, report, generated tests),
which turn a finished run into something to read and decide nothing a crawl records. A map-only PR then does not make a
baseline "another FlowScout". The rule errs to the safe side: whatever is not named a view is crawler, data files
included. Without the guards below the list could drift: a decision module that starts to import a view would be
verified by nothing."""
import ast
import importlib.util
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from flowscout import build_info, change_detection, project_state
from flowscout.models import FlowStatus

PKG = Path(build_info.__file__).parent
ROOT = PKG.parent


def make_package(root: Path, files: dict[str, bytes]) -> Path:
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return root


BASE = {"__init__.py": b"", "crawler.py": b"x = 1\n", "heat.py": b"h = 1\n", "web/assemble.py": b"a = 1\n",
        "web/static/index.html": b"<p>ui</p>\n", **{m: b"v = 1\n" for m in sorted(build_info.VIEW_MODULES)}}


# --------------------------------------------------------------------------------------- what is in which hash
@pytest.mark.parametrize("view", sorted(build_info.VIEW_MODULES))
def test_editing_a_view_module_moves_the_whole_hash_and_not_the_crawl_hash(tmp_path, view):
    a = make_package(tmp_path / "a", BASE)
    whole, crawl = build_info.hash_code(a), build_info.hash_code(a, crawl=True)
    (a / view).write_bytes(b"v = 2\n")
    assert build_info.hash_code(a) != whole
    assert build_info.hash_code(a, crawl=True) == crawl


@pytest.mark.parametrize("rel", ["crawler.py", "heat.py", "web/assemble.py", "__init__.py"])
def test_editing_a_crawler_module_moves_both_hashes(tmp_path, rel):
    a = make_package(tmp_path / "a", BASE)
    whole, crawl = build_info.hash_code(a), build_info.hash_code(a, crawl=True)
    (a / rel).write_bytes(b"changed = 1\n")
    assert build_info.hash_code(a) != whole and build_info.hash_code(a, crawl=True) != crawl


def test_a_new_module_counts_as_crawler_until_someone_names_it_a_view(tmp_path):
    a = make_package(tmp_path / "a", BASE)
    crawl = build_info.hash_code(a, crawl=True)
    (a / "brand_new.py").write_bytes(b"z = 1\n")
    assert build_info.hash_code(a, crawl=True) != crawl


@pytest.mark.parametrize("rel", ["helpers.js", "templates/page.html", "data/rules.json", "web/helper.js"])
def test_a_data_file_the_crawler_may_read_is_in_the_crawl_hash(tmp_path, rel):
    """Not only .py: a JS helper, a template or a data file beside the code can change what a crawl records."""
    a = make_package(tmp_path / "a", {**BASE, rel: b"one\n"})
    crawl = build_info.hash_code(a, crawl=True)
    (a / rel).write_bytes(b"two\n")
    assert build_info.hash_code(a, crawl=True) != crawl and rel in [n for n, _ in build_info._code_files(a, True)]


def test_a_view_name_in_another_folder_is_not_a_view(tmp_path):
    """The list names files at the package's top: `web/report.py` is not `report.py`."""
    a = make_package(tmp_path / "a", {**BASE, "web/report.py": b"r = 1\n"})
    crawl = build_info.hash_code(a, crawl=True)
    (a / "web/report.py").write_bytes(b"r = 2\n")
    assert build_info.hash_code(a, crawl=True) != crawl


def test_the_default_of_hash_code_is_still_the_whole_package(tmp_path):
    a = make_package(tmp_path / "a", BASE)
    assert build_info.hash_code(a) != build_info.hash_code(a, crawl=True)
    assert [n for n, _ in build_info._code_files(a)] == [n for n, _ in build_info._code_files(a, False)]


def test_the_real_package_has_both_hashes_and_describe_records_both():
    whole, crawl = build_info.code_hash(), build_info.crawl_hash()
    assert len(whole) == len(crawl) == 64 and whole != crawl
    assert crawl == build_info.hash_code(PKG, crawl=True) == build_info.crawl_hash()
    info = build_info.describe()
    assert info["code_hash"] == whole and info["crawl_hash"] == crawl


def test_label_names_the_crawler_hash_when_there_is_one():
    full = {"version": "0.1.0", "commit": "4b8038c", "code_hash": "a1b2c3d4e5f6" + "0" * 52, "crawl_hash": "9f" * 32}
    assert build_info.label(full) == "0.1.0 @ 4b8038c (code a1b2c3d4e5f6, crawler 9f9f9f9f9f9f)"
    assert build_info.label({"code_hash": "a1b2c3d4e5f6" + "0" * 52, "crawl_hash": "9f" * 32}) == \
        "code a1b2c3d4e5f6, crawler 9f9f9f9f9f9f, commit unknown"


# --------------------------------------------------------------------------------------------------- the guards
def test_the_view_list_is_the_approved_one():
    """Pinned on purpose: moving a module in or out of the list is a decision (reviewed 2026-12-20; draft_text.py added 2026-12-21, step 2c; observed.py, step 2e; scenarios.py and scenario_model.py, 2026-12-26, the
    "what has no test" table, step 1 of the approved design; web/app.py and web/runs.py, 2026-12-29, after what they
    assembled moved to web/assemble.py), not a refactor."""
    assert build_info.VIEW_MODULES == {"flow_map.py", "map_views.py", "map_load.py", "cascade.py", "report.py",
                                       "codegen.py", "testcase_draft.py", "playwright_codegen.py", "draft_text.py", "observed.py",
                                       "scenarios.py", "scenario_model.py", "ways.py",
                                       "web/app.py", "web/runs.py"}


def test_every_name_in_the_view_list_is_a_real_module():
    """A typo would silently leave a module in the crawl hash (safe, but then the list says something untrue)."""
    for name in build_info.VIEW_MODULES:
        assert name.endswith(".py") and (PKG / name).is_file(), name


def test_every_non_python_file_of_the_package_is_excluded_on_purpose():
    """A data file added beside the code lands in the crawl hash by default; this makes the author notice, and either
    keep it in (and say what reads it) or exclude it deliberately in build_info."""
    stray = [p.relative_to(PKG).as_posix() for p in PKG.rglob("*")
             if p.is_file() and p.suffix not in {".py", ".pyc", ".pyo"} and "__pycache__" not in p.parts
             and p.relative_to(PKG).as_posix() not in build_info._EXCLUDED_PATHS
             and not p.relative_to(PKG).as_posix().startswith(build_info._EXCLUDED_PREFIXES)]
    assert stray == [], f"data files inside the hashed package: {stray}"


def _imports_of(path: Path) -> set[str]:
    """The FlowScout modules (top level of the package) a file imports, anywhere in it (also inside functions)."""
    found = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.level == 1:
            if node.module:
                found.add(node.module.split(".")[0])
            else:
                found.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module and node.module.startswith("flowscout"):
            parts = node.module.split(".")
            found.update([parts[1]] if len(parts) > 1 else [a.name for a in node.names])
        elif isinstance(node, ast.Import):
            found.update(a.name.split(".")[1] for a in node.names if a.name.startswith("flowscout."))
    return found


def _closure(start: str) -> set[str]:
    seen, todo = set(), [start]
    while todo:
        name = todo.pop()
        path = PKG / f"{name}.py"
        if name in seen or not path.is_file():
            continue
        seen.add(name)
        todo.extend(_imports_of(path))
    return seen


DECISION_MODULES = ["crawler", "actions", "change_detection", "project_state", "identity", "fingerprint",
                    "state_rebase", "gap_analysis", "run_loading", "rerun", "verify", "blast", "heat", "routes",
                    "traffic_sessions", "traffic"]
VIEWS = {m[:-3] for m in build_info.VIEW_MODULES if "/" not in m}
WEB_VIEWS = sorted(m for m in build_info.VIEW_MODULES if m.startswith("web/"))

# What a view of the web UI may not do itself; it asks web/assemble.py, which is in the crawl hash.
STARTS_A_CRAWL = {"crawl", "resume_flow", "explore_combination", "explore_combinations_pairwise", "run_handoff_scenario",
                  "apply_semantic_dedup", "analyze_gaps"}
WRITES_STATE = {"record_run", "save", "confirm_tcms_link", "set_approved", "apply_plan"}
WRITES_FILES = {"write_text", "write_bytes", "unlink", "mkdir"}


def forbidden_in_a_view(source: str) -> list[str]:
    """What a web view does that only the assembling module may: start a crawl, change a config, write the state."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.split(".")[-1] == "crawler":
            found.append("imports the crawler")
        if isinstance(node, (ast.Assign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            found += [f"writes into config" for t in targets if isinstance(t, ast.Subscript)
                      and isinstance(t.value, ast.Name) and t.value.id == "config"]
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
        owner = f.value.id if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) else ""
        if owner == "assemble":
            continue
        if name in STARTS_A_CRAWL | WRITES_STATE:
            found.append(f"calls {name}")
        if owner == "config" and name in {"setdefault", "update", "pop"}:
            found.append(f"config.{name}")
        if name in WRITES_FILES and not (name == "unlink" and "tmp_path" in ast.unparse(node) or "tcms_path" in ast.unparse(node)):
            found.append(f"calls {ast.unparse(f)}")
    return found


@pytest.mark.parametrize("view", WEB_VIEWS)
def test_a_web_view_starts_no_crawl_changes_no_config_and_writes_no_state(view):
    assert forbidden_in_a_view((PKG / view).read_text(encoding="utf-8")) == []


@pytest.mark.parametrize("planted", [
    "from ..crawler import crawl", "crawl(config)", "crawler.resume_flow(run, flow)", "config['limits'] = {}",
    "config.setdefault('project', 'run')", "project_state.record_run(run, 'r')", "state.confirm_tcms_link('a', 'b')",
    "path.write_text('x')", "path.unlink()"])
def test_the_view_guard_sees_what_it_forbids(planted):
    assert forbidden_in_a_view(planted)


def test_the_assembling_module_does_not_reach_back_into_the_web_views():
    source = (PKG / "web" / "assemble.py").read_text(encoding="utf-8")
    assert not re.search(r"from \. import [^\n]*\b(app|runs)\b|from \.(app|runs) import", source)


@pytest.mark.parametrize("module", DECISION_MODULES)
def test_no_decision_module_reaches_a_view_module_through_its_imports(module):
    assert (PKG / f"{module}.py").is_file(), module
    reached = _closure(module) & VIEWS
    assert not reached, f"{module} imports {sorted(reached)}: a view module that decides something is not a view"


def test_the_import_reader_sees_every_form_of_import(tmp_path):
    f = tmp_path / "m.py"
    f.write_text("from . import flow_map, cascade as c\nfrom .report import x\nimport flowscout.codegen\n"
                 "from flowscout.map_views import y\nfrom flowscout import map_load\n"
                 "def g():\n    from . import testcase_draft\n", encoding="utf-8")
    assert _imports_of(f) == {"flow_map", "cascade", "report", "codegen", "map_views", "map_load", "testcase_draft"}


def test_the_closure_guard_would_catch_a_planted_view_import(tmp_path, monkeypatch):
    pkg = make_package(tmp_path / "flowscout", {"a.py": b"from . import b\n", "b.py": b"def f():\n    from . import flow_map\n",
                                                "flow_map.py": b"x = 1\n"})
    monkeypatch.setitem(globals(), "PKG", pkg)
    assert "flow_map" in _closure("a")


# ------------------------------------------------------------------------------------------------------ compare
A = {"version": "1.0", "commit": "aaa1111", "code_hash": "a" * 64, "crawl_hash": "c" * 64}


def test_two_new_records_with_one_crawler_hash_are_the_same_build_whatever_the_views_say():
    other = dict(A, code_hash="b" * 64, commit="bbb2222")                  # a map-only change
    assert build_info.compare(A, other) == (False, False, False) and not build_info.differs(A, other)
    assert build_info.compared_by(A, other) == "crawl" and not build_info.older_record(A, other)


def test_a_different_crawler_hash_is_another_build():
    other = dict(A, crawl_hash="d" * 64)
    assert build_info.compare(A, other) == (True, False, False) and build_info.compared_by(A, other) == "crawl"
    assert build_info.compare(A, dict(other, code_hash=A["code_hash"])).code                   # the whole hash same: still decided by the crawler


def test_one_old_record_falls_back_to_the_whole_hash_and_says_so():
    old = {k: v for k, v in A.items() if k != "crawl_hash"}
    assert build_info.compare(old, A) == (False, False, False) and build_info.compare(A, old).any is False
    assert build_info.compare(old, dict(A, code_hash="b" * 64)) == (True, False, False)
    assert build_info.compared_by(old, A) == "code" and build_info.older_record(old, A) and build_info.older_record(A, old)


def test_two_old_records_are_compared_as_before_with_no_new_wording():
    o1 = {k: v for k, v in A.items() if k != "crawl_hash"}
    o2 = dict(o1, code_hash="b" * 64)
    assert build_info.compare(o1, o2).code and not build_info.older_record(o1, o2) and build_info.compared_by(o1, o2) == "code"
    assert build_info.compared_by(None, A) == "unknown" and build_info.compared_by({"version": "1"}, {"version": "1"}) == "commit"


# ----------------------------------------------------------------------------------------------- change detection
@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(project_state, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(project_state, "flow_identity", lambda flow, states, masker=None: f"id-{flow.id}")
    monkeypatch.setattr(project_state, "content_hash", lambda flow, masker=None: f"hash-{flow.id}")
    monkeypatch.setattr(project_state, "mutating_signature_set", lambda flow: frozenset())

    def run():
        flows = [SimpleNamespace(id=1, status=FlowStatus.UNIQUE, persona="default", end_state_fp="s", stopped_at_depth=False, by_shorter_path=False,
                                 transitions=[SimpleNamespace(action_label="step", from_fp="s", to_fp="s")])]
        return SimpleNamespace(project="p", config={}, start_url="http://x.test/", testable_flows=lambda: flows, states={"s": SimpleNamespace(url_pattern="/")},
                               flows=flows, budget_stops=lambda: [])

    def built(monkeypatch, **f):
        info = {**A, "dirty": False, "playwright_version": "1.62.0", "browser_version": "136", **f}
        monkeypatch.setattr(build_info, "describe", lambda browser_version="": dict(info))
    return run, built


def test_a_view_only_change_raises_no_note_between_two_new_records(state, monkeypatch):
    run, built = state
    built(monkeypatch)
    project_state.record_run(run(), "r1")
    built(monkeypatch, code_hash="b" * 64, commit="bbb2222")
    report = change_detection.detect_changes(run())
    assert report.builder_note is None and report.baseline_build_note is None


def test_a_crawler_change_raises_the_note_with_both_hashes(state, monkeypatch):
    run, built = state
    built(monkeypatch)
    project_state.record_run(run(), "r1")
    built(monkeypatch, crawl_hash="d" * 64, code_hash="b" * 64)
    note = change_detection.detect_changes(run()).builder_note
    assert "crawler cccccccccccc" in note and "crawler dddddddddddd" in note and "older record" not in note


def test_a_baseline_from_before_the_crawler_hash_says_it_was_compared_by_the_whole_code(state, monkeypatch):
    run, built = state
    built(monkeypatch, crawl_hash="")                                        # the baseline: written before this change
    project_state.record_run(run(), "r1")
    built(monkeypatch, code_hash="b" * 64)                                   # a view-only change, which the whole hash sees
    report = change_detection.detect_changes(run())
    assert "an older record, compared by the whole code" in report.builder_note
    assert "an older record, compared by the whole code" in report.baseline_build_note
    built(monkeypatch)                                                       # the same whole code: nothing to say
    assert change_detection.detect_changes(run()).builder_note is None


# ------------------------------------------------------------------------------------------ verified_builds.json
def entry(h="c" * 64, **projects):
    return {"crawl_hash": h, "commit": "21b1b40", "date": "2026-12-20", "projects": projects or {"a": {}, "b": {}}}


def test_the_committed_file_parses_and_names_full_hashes_and_projects():
    entries = build_info.load_verified(ROOT / build_info.VERIFIED_FILE)
    assert entries, "verified_builds.json has no entries"
    for e in entries:
        assert len(e["crawl_hash"]) == 64 and e["commit"] and e["date"] and e["projects"]
        for name, counts in e["projects"].items():
            assert {"new", "changed", "missing"} <= set(counts), name


def test_the_hash_that_the_file_records_is_the_crawl_hash_of_the_commit_it_names():
    """Not the hash of the working tree (it moves with every crawler change): the commit named in the entry, taken from
    git. Skipped where the commit is not in the checkout."""
    import subprocess
    import tempfile
    first = build_info.load_verified(ROOT / build_info.VERIFIED_FILE)[-1]     # the newest: an old commit has no crawl hash of its own
    ok = subprocess.run(["git", "-C", str(ROOT), "cat-file", "-e", first["commit"] + "^{commit}"], capture_output=True)
    if ok.returncode:
        pytest.skip("the commit is not in this checkout")
    with tempfile.TemporaryDirectory() as tmp:
        tar = Path(tmp) / "a.tar"
        subprocess.run(["git", "-C", str(ROOT), "archive", "-o", str(tar), first["commit"], "flowscout"], check=True)
        import tarfile
        with tarfile.open(tar) as t:
            t.extractall(tmp, filter="data")
        # with that commit's own list of views: which modules are views is part of what a commit is
        spec = importlib.util.spec_from_file_location("build_info_then", Path(tmp) / "flowscout" / "build_info.py")
        then = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(then)
        assert then.hash_code(Path(tmp) / "flowscout", crawl=True) == first["crawl_hash"]


def test_check_says_verified_for_the_projects_of_a_matching_entry():
    ok, text = build_info.check_verified("c" * 64, [entry()])
    assert ok and "verified for: a, b" in text and "no run needed" in text and "21b1b40" in text


def test_check_says_differs_and_what_to_do_for_another_hash():
    ok, text = build_info.check_verified("d" * 64, [entry()])
    assert not ok and "differs" in text and "cccccccccccc" in text and "--state-readonly" in text


def test_check_names_a_project_the_entry_does_not_cover():
    ok, text = build_info.check_verified("c" * 64, [entry()], ["a", "zzz"])
    assert not ok and "zzz" in text and "not for" in text
    assert build_info.check_verified("c" * 64, [entry()], ["a", "b"])[0]


def test_check_with_no_entries_or_no_hash_is_not_ok():
    assert not build_info.check_verified("c" * 64, [])[0]
    assert not build_info.check_verified("", [entry()])[0]


def test_a_missing_or_broken_file_has_no_entries(tmp_path):
    assert build_info.load_verified(tmp_path / "nope.json") == []
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert build_info.load_verified(bad) == []
    bad.write_text(json.dumps({"entries": [{"commit": "x"}, "y", {"crawl_hash": "h"}]}), encoding="utf-8")
    assert [e["crawl_hash"] for e in build_info.load_verified(bad)] == ["h"]


def test_the_command_exit_code_follows_the_check(tmp_path, capsys):
    f = tmp_path / "v.json"
    f.write_text(json.dumps({"entries": [entry(build_info.crawl_hash(), x={})]}), encoding="utf-8")
    assert build_info.main(["--check", "--file", str(f)]) == 0 and "no run needed" in capsys.readouterr().out
    assert build_info.main(["--check", "--file", str(f), "--project", "y"]) == 1
    f.write_text(json.dumps({"entries": [entry("e" * 64)]}), encoding="utf-8")
    assert build_info.main(["--check", "--file", str(f)]) == 1
    assert build_info.main([]) == 0 and "crawler" in capsys.readouterr().out
