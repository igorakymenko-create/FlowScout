"""A test plan export is read correctly or not at all: invented rows, as Excel saves them."""
from pathlib import Path

import pytest

from flowscout import cli
from flowscout.tcms import TcmsFileError, load_tcms_csv

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


def test_a_semicolon_file_is_read_as_it_was_written():
    items = load_tcms_csv(str(FIXTURES / "tcms_semicolon.csv"))
    assert [(i.id, i.title) for i in items] == [("T-1", "Оплата замовлення"), ("T-2", "Пошук товару"),
                                               ("T-3", "Зміна мови")]
    assert items[1].steps == 'Ввести назву; натиснути "Знайти".'            # a ";" inside a cell stays in it


def test_a_comma_file_with_semicolons_in_its_cells_stays_a_comma_file(tmp_path):
    f = tmp_path / "c.csv"
    f.write_text('id,title,steps\nA,One,"x; y; z; w"\n', encoding="utf-8")
    assert load_tcms_csv(str(f))[0].steps == "x; y; z; w"


@pytest.mark.parametrize("data", [(FIXTURES / "tcms_cp1251.csv").read_bytes(),
                                  "id,title\n1,Назва\n".encode("utf-16"),
                                  "id;title\n1;Назва\n".encode("cp1251")])
def test_another_encoding_is_refused_with_what_to_do(tmp_path, data):
    f = tmp_path / "x.csv"
    f.write_bytes(data)
    with pytest.raises(TcmsFileError, match="CSV UTF-8"):
        load_tcms_csv(str(f))


def test_an_id_on_two_rows_is_refused(tmp_path):
    f = tmp_path / "d.csv"
    f.write_text("id,title\nA,One\nA,Two\n", encoding="utf-8")
    with pytest.raises(TcmsFileError, match="two rows"):
        load_tcms_csv(str(f))


@pytest.mark.parametrize("command", [["gap", "--run", "nowhere"], ["crawl", "--config", "nowhere.json", "--out", "o"],
                                     ["codegen", "--run", "nowhere", "--out", "o"]])
@pytest.mark.parametrize("name", ["tcms_cp1251.csv", "no_such_file.csv"])
def test_the_command_says_it_before_it_does_anything(capsys, command, name):
    with pytest.raises(SystemExit) as stop:
        cli.main([*command, "--tcms", str(FIXTURES / name)])
    said = capsys.readouterr().err
    assert stop.value.code == 2 and name in said and "Traceback" not in said


def test_the_web_run_refuses_the_file_before_it_starts(monkeypatch):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from flowscout.web import app, assemble
    started = []
    monkeypatch.setattr(assemble, "start_run", lambda *a, **k: started.append(a) or "r1")
    answer = TestClient(app.app).post("/api/runs", data={"config": '{"start_url": "http://x/"}'},
                                      files={"tcms": ("plan.csv", (FIXTURES / "tcms_cp1251.csv").read_bytes())})
    assert answer.status_code == 400 and "plan.csv is not UTF-8" in answer.json()["detail"] and started == []


def test_a_tab_file_in_a_named_encoding_is_read(tmp_path):
    """Excel 2016 "Text (Tab delimited)": tabs and the system code page."""
    f = tmp_path / "t.csv"
    f.write_bytes("id\ttitle\tsteps\r\nA\tНазва\tкрок, ще; один\r\n".encode("cp1251"))
    assert [(i.id, i.title, i.steps) for i in load_tcms_csv(str(f), "cp1251")] == [("A", "Назва", "крок, ще; один")]
    with pytest.raises(TcmsFileError, match="--tcms-encoding"):
        load_tcms_csv(str(f))


@pytest.mark.parametrize("encoding, said", [("cp9999", "not an encoding"), ("utf-16", "is not utf-16")])
def test_a_wrong_encoding_name_is_said(tmp_path, encoding, said):
    f = tmp_path / "w.csv"
    f.write_text("id,title\nA,One\n\n", encoding="utf-8")
    with pytest.raises(TcmsFileError, match=said):
        load_tcms_csv(str(f), encoding)


def test_the_command_takes_the_encoding(capsys):
    with pytest.raises(FileNotFoundError):              # past the export: what is missing now is the run
        cli.main(["gap", "--run", "nowhere", "--tcms", str(FIXTURES / "tcms_cp1251.csv"),
                  "--tcms-encoding", "cp1251"])
    assert "is not UTF-8" not in capsys.readouterr().err
