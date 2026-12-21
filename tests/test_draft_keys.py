"""Step 2b: a draft is named by its flow key, in all three files; nothing is numbered, and nothing reads the key back."""
from __future__ import annotations

import csv
import io
import keyword
import re

import pytest

from flowscout import codegen, keys, playwright_codegen, tcms
from flowscout.cli import main
from flowscout.identity import flow_identity
from flowscout.models import Flow, FlowStatus, Risk
from tests.test_heat_order import ROWS, build_run, heat_doc, tx


def generate(tmp_path, run, name="out", **kw):
    out = tmp_path / name
    codegen.generate(run, run.flows, out, **kw)
    return {f: (out / f).read_text(encoding="utf-8") for f in ("drafts.md", "drafts.csv", "test_flowscout_drafts.py")}, out


def csv_rows(text):
    return [r for r in csv.reader(io.StringIO(text)) if r]


def md_keys(text):
    return re.findall(r"^\*\*Flow key:\*\* `([^`]+)`", text, re.M)


def py_names(text):
    return re.findall(r"^def (test_\w+)\(", text, re.M)


def run_with(labels):
    run = build_run()
    run.flows = [Flow(id=i, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="",
                      transitions=[tx(label, f"sig-{i}")]) for i, label in enumerate(labels, start=1)]
    return run


@pytest.mark.parametrize("heat", [False, True])
def test_one_flow_has_one_key_in_the_markdown_the_csv_and_the_pytest_file(tmp_path, heat):
    run = build_run(heat_doc(ROWS) if heat else None)
    files, _ = generate(tmp_path, run)
    by_title = {f"Do thing {f.id}": keys.flow_key(f, run.states, run.masker) for f in run.flows if f.id != 9}
    md_titles = re.findall(r"^## (Do thing \d)$", files["drafts.md"], re.M)
    assert dict(zip(md_titles, md_keys(files["drafts.md"]))) == by_title
    rows = csv_rows(files["drafts.csv"])
    assert {r[0]: r[2] for r in rows[1:]} == by_title
    py = files["test_flowscout_drafts.py"]
    for title, key in by_title.items():
        assert f"def test_{key.replace('.', '_')}_do_thing_{title[-1]}(page: Page):" in py
        assert f"Flow key: {key}" in py
    for f in run.flows:
        if f.id != 9:
            assert by_title[f"Do thing {f.id}"].startswith(flow_identity(f, run.states, None) + ".")


@pytest.mark.parametrize("heat", [False, True])
def test_nothing_is_numbered_in_any_output(tmp_path, heat):
    files, _ = generate(tmp_path, build_run(heat_doc(ROWS) if heat else None))
    for name, text in files.items():
        assert "TC-DRAFT" not in text and "tc_draft" not in text.lower() and "Draft numbers" not in text, name


def test_the_csv_has_no_id_column_and_the_key_column_is_named_flowscout_flow(tmp_path):
    files, _ = generate(tmp_path, build_run())
    assert csv_rows(files["drafts.csv"])[0] == ["title", "steps", "FlowScout flow"]
    files, _ = generate(tmp_path, build_run(heat_doc(ROWS)), "b")
    assert csv_rows(files["drafts.csv"])[0] == ["title", "steps", "FlowScout flow", "prod_count", "prod_rank"]


def test_pytest_names_are_valid_unique_identifiers_whatever_the_titles(tmp_path):
    labels = ['Fill "a" & <b>', "Same title", "Same title", "ÄÖ ✓", "x" * 200, "!!!"]
    run = run_with(labels)
    files, _ = generate(tmp_path, run)
    py = files["test_flowscout_drafts.py"]
    names = py_names(py)
    assert len(names) == len(labels) == len(set(names))
    assert all(n.isidentifier() and not keyword.iskeyword(n) and n == n.lower() for n in names)
    compile(py, "drafts", "exec")
    assert names[1] != names[2]                                       # one title, two flows: the key tells them apart
    assert names[5].endswith("_flow")                                 # "!!!": nothing left of the title after the slug
    assert max(len(n) for n in names) <= len("test_") + 16 + 1 + 6 + 1 + 40


def test_the_slug_is_cut_and_has_a_fallback():
    assert playwright_codegen.pytest_name("abc.123456", "Add to cart -> Pay") == "test_abc_123456_add_to_cart_pay"
    assert playwright_codegen.pytest_name("abc.123456", "!!!") == "test_abc_123456_flow"
    long = playwright_codegen.pytest_name("abc.123456", "word " * 30)
    assert len(long) <= len("test_abc_123456_") + 40 and not long.endswith("_")


def test_a_repeated_name_gets_a_number_instead_of_overwriting(tmp_path, monkeypatch):
    monkeypatch.setattr(codegen, "pytest_name", lambda key, title: "test_same")
    files, _ = generate(tmp_path, build_run())
    assert py_names(files["test_flowscout_drafts.py"]) == ["test_same"] + [f"test_same_{i}" for i in (2, 3, 4, 5)]


def test_the_docstring_names_the_key_and_the_identity(tmp_path):
    run = build_run()
    files, _ = generate(tmp_path, run)
    f = next(f for f in run.flows if f.id == 3)
    key = keys.flow_key(f, run.states, run.masker)
    assert f"Flow key: {key}\n    Flow identity: {key.split('.')[0]}\n" in files["test_flowscout_drafts.py"]


def test_the_markdown_tells_how_to_pin_a_case_by_the_identity_part(tmp_path):
    files, _ = generate(tmp_path, build_run())
    for key in md_keys(files["drafts.md"]):
        assert f"`{key}` — the part before the dot is the identity: `flowscout confirm --identity {key.split('.')[0]} --tcms-id ...`" in files["drafts.md"]


def test_the_cli_no_longer_knows_id_prefix(tmp_path, capsys):
    with pytest.raises(SystemExit):
        main(["codegen", "--run", str(tmp_path), "--out", str(tmp_path / "o"), "--id-prefix", "X"])
    assert "--id-prefix" in capsys.readouterr().err


def test_a_csv_with_the_key_column_reads_back_as_one_without_it(tmp_path):
    """The key is informational: tcms.load_tcms_csv does not know the column and ignores it."""
    files, _ = generate(tmp_path, build_run())
    with_key = tmp_path / "with.csv"
    with_key.write_text(files["drafts.csv"], encoding="utf-8")
    rows = csv_rows(files["drafts.csv"])
    without = tmp_path / "without.csv"
    buf = io.StringIO()
    w = csv.writer(buf)
    for r in rows:
        w.writerow(r[:2])
    without.write_text(buf.getvalue(), encoding="utf-8")
    by_key = [r[2] for r in rows[1:]]
    a, b = tcms.load_tcms_csv(str(with_key)), tcms.load_tcms_csv(str(without))
    assert a == b and len(a) == 5 and [i.id for i in a] == [f"row-{n}" for n in range(1, 6)]
    assert not any(by in i.title + i.steps for i in a for by in by_key)


def test_an_old_csv_with_ids_reads_as_it_always_did(tmp_path):
    p = tmp_path / "old.csv"
    p.write_text('id,title,steps\nTC-DRAFT-2,Do thing 1,"1. Do thing 1"\n', encoding="utf-8")
    items = tcms.load_tcms_csv(str(p))
    assert [(i.id, i.title) for i in items] == [("TC-DRAFT-2", "Do thing 1")]
