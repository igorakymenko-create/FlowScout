"""The web UI must not show a run that was cut short as plain "done"."""
import json

from flowscout.web import assemble, runs


def _write(tmp_path, run_id, **extra):
    d = tmp_path / run_id
    d.mkdir()
    (d / "flows.json").write_text(json.dumps({"project": "p", "summary": {}, **extra}), encoding="utf-8")
    (d / "report.html").write_text("<html></html>", encoding="utf-8")
    return d


def test_an_interrupted_run_stays_done_for_scripts_and_carries_its_run_status(tmp_path, monkeypatch):
    monkeypatch.setattr(assemble, "RUNS_DIR", tmp_path)
    _write(tmp_path, "ok")
    _write(tmp_path, "cut", run_status="stopped: the browser closed unexpectedly while replaying 'x'; 3 flow(s) were recorded before that and the rest of the run did not happen")
    ok, cut = runs.get_run_status("ok"), runs.get_run_status("cut")
    assert ok["status"] == "done" and ok["run_status"] is None
    # still "done": a script waiting for done/error must end; run_status says it was cut short
    assert cut["status"] == "done" and "browser closed" in cut["run_status"]
    by_id = {r["run_id"]: (r["status"], bool(r["run_status"])) for r in runs.list_runs()}
    assert by_id == {"ok": ("done", False), "cut": ("done", True)}


def test_the_page_has_a_style_and_a_hint_for_the_stopped_status():
    html = (__import__("pathlib").Path(runs.__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
    assert ".status-stopped" in html and "'stopped'" in html and "did not finish" in html
    assert "statusPillHtml(r.status, r.run_status)" in html
