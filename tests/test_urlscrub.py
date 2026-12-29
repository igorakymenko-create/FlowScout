"""Query values are never written (Dec 2026): every value becomes `*`, but for the keys of an allow-list (built in:
tab, page, sort, lang, view; plus `query_allow`) and a value that is a path, which is normalized as a path. Short words are
not kept: ?name=ivan is a person. Needs Chromium for the crawl tests."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from flowscout import cli, project_state, urlscrub
from flowscout.crawler import crawl
from flowscout.fingerprint import normalize_url
from flowscout.report import render_html

UUID = "06826a5f-0795-40cf-a1c1-9fc28617329e"


@pytest.fixture
def page():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page()
        yield pg
        b.close()


@pytest.fixture(autouse=True)
def default_allow_list():
    urlscrub.configure(None)
    yield
    urlscrub.configure(None)


# -- the rule ----------------------------------------------------------------------------------------------------
def test_every_value_becomes_a_star_whatever_it_looks_like():
    assert normalize_url("https://h/p?name=ivan&user=olga&id=4&x=true&t=a1b2c3") == \
        "https://h/p?id=%2A&name=%2A&t=%2A&user=%2A&x=%2A"


def test_short_words_are_not_kept_by_default():
    assert normalize_url("https://h/p?name=ivan") == "https://h/p?name=%2A"


def test_the_built_in_allow_list_keeps_page_shaping_values():
    assert normalize_url("https://h/p?tab=billing&page=2&sort=price&lang=en&view=grid") == \
        "https://h/p?lang=en&page=2&sort=price&tab=billing&view=grid"
    assert normalize_url("https://h/p?TAB=billing") == "https://h/p?TAB=%2A" or "TAB=billing" in normalize_url("https://h/p?TAB=billing")


def test_the_config_adds_keys_to_the_allow_list():
    assert normalize_url("https://h/p?filter=open") == "https://h/p?filter=%2A"
    urlscrub.configure({"query_allow": ["Filter"]})
    assert normalize_url("https://h/p?filter=open") == "https://h/p?filter=open"
    urlscrub.configure(None)
    assert normalize_url("https://h/p?filter=open") == "https://h/p?filter=%2A"           # not left over from the last run


@pytest.mark.parametrize("bad", ["filter", [1], [""], {"a": 1}])
def test_a_wrong_query_allow_is_refused(bad):
    with pytest.raises(ValueError):
        urlscrub.configure({"query_allow": bad})


def test_a_value_that_is_a_path_is_normalized_as_a_path():
    assert normalize_url(f"https://h/login?next=%2Fcheckout%2F{UUID}") == "https://h/login?next=%2Fcheckout%2F%2A"
    assert normalize_url("https://h/login?next=/orders/12/items?token=abc") == "https://h/login?next=%2Forders%2F%2A%2Fitems%3Ftoken%3D%2A"
    assert normalize_url("https://h/login?next=//evil.example/x") == "https://h/login?next=%2A"      # not a path of this site


def test_the_four_login_states_of_a_private_site_become_one_pattern():
    seen = {normalize_url(f"https://h/uk/login?next=%2Fcheckout%2F{u}") for u in (UUID, "2702ff65-9316-49ed-bb3e-9045e96c53fa")}
    assert len(seen) == 1


def test_a_pattern_is_a_fixed_point_and_the_old_star_spelling_is_kept():
    for url in ("https://h/p?id=4", f"https://h/login?next=%2Fcheckout%2F{UUID}", "https://h/p?tab=a&name=b"):
        once = normalize_url(url)
        assert urlscrub.scrub_text(once) == once == normalize_url(once)
    assert normalize_url("https://s/inventory-item.html?id=4") == "https://s/inventory-item.html?id=%2A"      # as before


def test_text_with_urls_in_it_is_scrubbed_in_place():
    text = f'GET https://h/a?name=ivan&tab=x failed; see /b?user=olga#top and "http://h/c?token=abc&amp;page=2" and ?bare=1'
    out = urlscrub.scrub_text(text)
    assert "ivan" not in out and "olga" not in out and "abc" not in out
    assert "tab=x" in out and "page=2" in out and "&amp;" in out
    assert "?bare=1" in out                                                        # not after a path: not a URL's query
    assert urlscrub.scrub_text("no query here, why? because") == "no query here, why? because"


def test_the_operators_own_start_url_and_config_block_are_left_as_written():
    doc = {"start_url": "https://h/?lead=abc", "config": {"start_url": "https://h/?lead=abc"}, "raw_url": "https://h/?lead=abc",
           "nested": [{"reason": "went to https://h/?lead=abc"}]}
    out = urlscrub.scrub_doc(doc)
    assert out["start_url"] == out["config"]["start_url"] == "https://h/?lead=abc"
    assert "abc" not in json.dumps({k: v for k, v in out.items() if k not in ("start_url", "config")})


# -- what is written ---------------------------------------------------------------------------------------------
SECRETS = ("ivan", "olga", UUID, "s3cr3t-token")


class Site(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        links = {"/": [f"/p?name=ivan&tab=billing", f"/p?name=olga&tab=billing", f"/login?next=/checkout/{UUID}",
                       "/q?sess=s3cr3t-token&page=2"]}.get(path, [])
        body = f"<!doctype html><title>{path}</title><h1>{path}</h1>" + "".join(f"<a href='{u}'>go {i}</a> " for i, u in enumerate(links))
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def run():
    pytest.importorskip("playwright.sync_api")
    server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        return crawl({"project": "scrub", "start_url": f"http://127.0.0.1:{server.server_address[1]}/", "allowed_domains": ["127.0.0.1"],
                      "semantic_dedup": {"enabled": False},
                      "limits": {"max_depth": 2, "max_breadth_per_state": 8, "max_states": 20, "max_flows": 20}})
    finally:
        server.shutdown()


def test_the_run_really_visited_the_urls_with_values(run):
    raw = " ".join(s.raw_url for s in run.states.values())
    assert all(secret in raw for secret in ("ivan", UUID, "s3cr3t-token"))     # in memory the page is what it was (olga's is the same state)


def test_flows_json_has_no_value_outside_the_allow_list(run):
    text = json.dumps(run.to_json())
    assert not [s for s in SECRETS if s in text]
    assert "tab=billing" in text and "page=2" in text


def test_state_json_has_none(run, tmp_path, monkeypatch):
    monkeypatch.setattr(project_state, "PROJECTS_DIR", tmp_path / "projects")
    project_state.record_run(run, "r1")
    text = (tmp_path / "projects" / "scrub" / "state.json").read_text(encoding="utf-8")
    assert not [s for s in SECRETS if s in text]


def test_the_report_has_none(run):
    html = render_html(run)
    assert not [s for s in SECRETS if s in html]


def test_the_console_has_none(run, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_write_outputs", lambda *a, **k: None)
    args = SimpleNamespace(no_state=True, state_readonly=False, tcms=None, gap_threshold=0.5, out=str(tmp_path / "out"))
    real = cli.sys.stderr
    cli.sys.stderr = cli.MaskedStream(real)
    try:
        print("[flowscout] blocked: http://127.0.0.1/p?name=ivan&tab=billing", file=cli.sys.stderr)
        cli._finish_run(run, args)
    except SystemExit:
        pass
    finally:
        cli.sys.stderr = real
    err = capsys.readouterr().err
    assert "tab=billing" in err and not [s for s in SECRETS if s in err]


def test_every_file_a_run_command_writes_has_none(run, tmp_path):
    from flowscout import codegen, flow_map
    out = tmp_path / "out"
    out.mkdir()
    cli._write_outputs(run, out, None, None)
    codegen.generate(run, [f for f in run.flows], out / "drafts")
    for f in out.rglob("*"):
        if f.is_file():
            assert not [s for s in SECRETS if s in f.read_text(encoding="utf-8", errors="replace")], f.name


def test_the_four_login_like_states_collapse_in_a_crawl(run):
    patterns = [s.url_pattern for s in run.states.values()]
    assert len([p for p in patterns if "/p?" in p]) == len(set(p for p in patterns if "/p?" in p)) == 1


def test_a_summary_with_a_url_in_it_is_scrubbed_when_the_state_is_saved(tmp_path, monkeypatch):
    monkeypatch.setattr(project_state, "PROJECTS_DIR", tmp_path / "projects")
    state = project_state.ProjectState(project="p")
    state.record_seen("i1", "r1", "h", 'Open "http://h/a?name=ivan&tab=x"', steps=['Open "http://h/a?name=ivan&tab=x"'])
    project_state.save(state)
    text = (tmp_path / "projects" / "p" / "state.json").read_text(encoding="utf-8")
    assert "ivan" not in text and "tab=x" in text


def test_the_drafts_are_scrubbed(run, tmp_path, monkeypatch):
    from flowscout import codegen
    monkeypatch.setattr(codegen, "render_markdown", lambda *a, **k: "see http://h/a?name=ivan&tab=x")
    codegen.generate(run, [], tmp_path)
    text = (tmp_path / "drafts.md").read_text(encoding="utf-8")
    assert "ivan" not in text and "tab=x" in text


def test_query_allow_of_the_crawl_config_is_used_and_the_other_values_stay_out():
    pytest.importorskip("playwright.sync_api")
    server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        done = crawl({"project": "scrub2", "start_url": f"http://127.0.0.1:{server.server_address[1]}/", "allowed_domains": ["127.0.0.1"],
                      "semantic_dedup": {"enabled": False}, "query_allow": ["name"],
                      "limits": {"max_depth": 1, "max_breadth_per_state": 8, "max_states": 20, "max_flows": 20}})
    finally:
        server.shutdown()
    text = json.dumps(done.to_json())
    assert "name=ivan" in text and "s3cr3t-token" not in text and UUID not in text


def test_a_link_is_found_by_its_path_and_keys_when_its_values_were_never_written(page):
    page.set_content("<a href='/p?name=ivan&tab=billing'>go</a><a href='/p?name=olga&tab=other'>other</a><a href='/q'>q</a>")
    from flowscout.actions import locate
    loc, _ = locate(page, {"tag": "a", "href": "/p?name=%2A&tab=billing", "text": "go"})
    assert loc.count() == 1 and loc.text_content() == "go"
    loc, _ = locate(page, {"tag": "a", "href": "/q", "text": "q"})
    assert loc.text_content() == "q"                                          # no value: as before


def test_a_replay_descriptor_is_scrubbed_but_a_direct_navigation_keeps_its_address():
    meta = json.dumps({"tag": "a", "href": "/p?name=ivan"})
    assert "ivan" not in urlscrub.scrub_doc({"replay_meta": meta})["replay_meta"]
    nav = json.dumps({"tag": "direct-nav", "href": "https://h/p?lead=abc"})
    assert urlscrub.scrub_doc({"replay_meta": nav})["replay_meta"] == nav
