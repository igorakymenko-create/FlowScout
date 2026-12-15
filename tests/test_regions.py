"""Regions the operator names (data_regions / no_click_regions, Dec 2026): two separate settings, explicit selectors only.
data_regions: left out of the fingerprint, explored after everything else, still clicked. no_click_regions: not
clicked, listed as skipped, still part of the fingerprint. Needs Chromium."""
import itertools
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from playwright.sync_api import sync_playwright

from flowscout.actions import discover_candidates
from flowscout.crawler import crawl
from flowscout.fingerprint import state_fingerprint
from flowscout.link_clusters import fingerprint_signatures
from flowscout.models import RunResult
from flowscout.regions import Regions, unmatched
from flowscout.report import render_html


@pytest.fixture
def browser():   # per test: crawl() starts a Playwright of its own, and two cannot share a thread
    with sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


@pytest.fixture
def page(browser):
    pg = browser.new_page()
    yield pg
    pg.close()


def feed(*names):
    return "<section id='feed'>" + "".join(f"<button>{n}</button>" for n in names) + "</section>"


NAV = "<nav><button>About</button><button>Help</button></nav>"


def read(page, html, **config):
    page.set_content(html)
    regions = Regions.from_config(config)
    if regions is not None:
        regions.begin()
    found = discover_candidates(page, "t.test", ["t.test"], [], [], regions=regions)
    candidates, occluded = found[0], found[1]
    return candidates, occluded, state_fingerprint("/p", fingerprint_signatures(candidates, {}, occluded)), regions


def test_a_data_region_is_left_out_of_the_fingerprint_but_its_controls_are_still_offered(page):
    one, two = feed("Alice", "Bob") + NAV, feed("Carol") + NAV
    assert read(page, one)[2] != read(page, two)[2]                                   # unnamed: the feed makes the state
    cands, _occ, fp1, _ = read(page, one, data_regions=["#feed"])
    assert fp1 == read(page, two, data_regions=["#feed"])[2]
    assert {c.label for c in cands} == {"Alice", "Bob", "About", "Help"}               # still clicked
    assert {c.label for c in cands if c.in_data_region} == {"Alice", "Bob"}


def test_a_no_click_region_is_not_clicked_listed_as_skipped_and_still_part_of_the_state(page):
    one, two = feed("Alice", "Bob") + NAV, feed("Carol") + NAV
    cands, occ, fp1, _ = read(page, one, no_click_regions=["#feed"])
    assert {c.label for c in cands} == {"About", "Help"}
    assert {o["label"] for o in occ} == {'Click "Alice"', 'Click "Bob"'}
    assert all("no_click_region ('#feed')" in o["reason"] for o in occ)
    assert fp1 != read(page, two, no_click_regions=["#feed"])[2]                      # not implied by data_regions


def test_both_settings_together_neither_clicked_nor_counted(page):
    one, two = feed("Alice", "Bob") + NAV, feed("Carol") + NAV
    cands, occ, fp1, _ = read(page, one, data_regions=["#feed"], no_click_regions=["#feed"])
    assert {c.label for c in cands} == {"About", "Help"} and len(occ) == 2
    assert fp1 == read(page, two, data_regions=["#feed"], no_click_regions=["#feed"])[2]


def test_a_control_outside_every_region_is_untouched(page):
    cands, occ, _fp, _ = read(page, feed("Alice") + NAV, data_regions=["#feed"], no_click_regions=["#nothing"])
    assert [c.in_data_region for c in cands if c.label == "About"] == [False]
    assert occ == []


def test_what_each_selector_did_is_counted_and_a_selector_that_matched_nothing_is_said(page):
    _c, _o, _fp, regions = read(page, feed("Alice", "Bob") + NAV, data_regions=["#feed", "#gone", "###"],
                                no_click_regions=["nav"])
    regions.end("fp1")
    regions.end("fp1")                                                                  # counted once per state
    summary = regions.summary()
    data = {r["selector"]: r for r in summary["data_regions"]}
    assert (data["#feed"]["matched"], data["#feed"]["controls"], data["#feed"]["states"]) == (1, 2, 1)
    assert data["#gone"]["matched"] == 0 and data["###"]["invalid"] is True
    assert summary["no_click_regions"][0]["controls"] == 2
    assert unmatched(summary) == ["#gone", "###"]


@pytest.mark.parametrize("bad", ["#feed", [1], [""], {"a": 1}])
def test_a_value_that_is_not_a_list_of_selectors_is_refused(bad):
    with pytest.raises(ValueError, match="data_regions"):
        Regions.from_config({"data_regions": bad})
    assert Regions.from_config({}) is None and Regions.from_config({"data_regions": []}) is None


# ---------------------------------------------------------------------------------------------- a whole crawl
class _Site(BaseHTTPRequestHandler):
    counter = itertools.count()

    def do_GET(self):
        path = self.path.strip("/")
        if not path:
            n = next(self.counter)
            body = (f"<section id='feed'><a href='/post'>Feed {n}a</a> <a href='/post'>Feed {n}b</a></section>"
                    "<nav><a href='/about'>About</a> <a href='/help'>Help</a> <a href='/contact'>Contact</a></nav>")
        else:
            body = f"<h1>{path}</h1>"
        data = f"<!doctype html><title>{path}</title>{body}".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def site():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def _config(base, breadth=8, **extra):
    return {"project": "regions", "start_url": base + "/", "allowed_domains": ["127.0.0.1"],
            "semantic_dedup": {"enabled": False}, **extra,
            "limits": {"max_depth": 1, "max_breadth_per_state": breadth, "max_states": 20, "max_flows": 20}}


def _first_steps(run):
    return {t.action_label for f in run.flows for t in f.transitions[:1]}


def test_data_region_controls_come_after_all_the_others_so_they_cannot_crowd_them_out(site):
    crowded = _first_steps(crawl(_config(site, breadth=3)))
    assert any(s.startswith('Open "Feed') for s in crowded) and 'Open "Contact"' not in crowded   # the feed is first in the page
    ordered = _first_steps(crawl(_config(site, breadth=3, data_regions=["#feed"])))
    assert ordered == {'Open "About"', 'Open "Help"', 'Open "Contact"'}


def test_data_regions_alone_does_not_forbid_clicking(site):
    steps = _first_steps(crawl(_config(site, breadth=8, data_regions=["#feed"])))
    assert any(s.startswith('Open "Feed') for s in steps)


def test_a_changing_feed_does_not_split_the_state_in_a_crawl(site):
    run = crawl(_config(site, breadth=8, data_regions=["#feed"]))
    root = [s for s in run.states.values() if s.url_pattern.rstrip("/").endswith(site.split("//")[1])]
    again = crawl(_config(site, breadth=8, data_regions=["#feed"]))
    assert set(run.states) == set(again.states) and len(root) == 1
    assert set(crawl(_config(site, breadth=8)).states) != set(crawl(_config(site, breadth=8)).states)   # unnamed: it does


def test_no_click_regions_in_a_crawl_never_click_and_say_why(site):
    run = crawl(_config(site, breadth=8, no_click_regions=["#feed"]))
    assert not any(s.startswith('Open "Feed') for s in _first_steps(run))
    assert any("no_click_region" in s["reason"] and s["label"].startswith('Open "Feed') for s in run.skipped_candidates)


def test_the_run_the_report_and_the_saved_file_carry_the_regions(site):
    run = crawl(_config(site, data_regions=["#feed", "#gone", "###"], no_click_regions=["nav"]))
    feed_row = next(r for r in run.regions["data_regions"] if r["selector"] == "#feed")
    assert feed_row["controls"] >= 2 and feed_row["matched"] >= 1
    page = render_html(run)
    assert "Regions named in the config" in page and "#feed" in page and "Matched nothing" in page and "#gone" in page
    assert page.count("invalid selector") == 1 and "###" in page
    assert RunResult.from_json(json.loads(json.dumps(run.to_json()))).regions == run.regions
    assert "regions" not in crawl(_config(site)).to_json()                              # none named: nothing written


def test_the_command_warns_about_a_selector_that_matched_nothing(site, tmp_path, monkeypatch, capsys):
    from flowscout.cli import main
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps(_config(site, data_regions=["#feed", "#gone"])), encoding="utf-8")
    main(["crawl", "--config", str(cfg), "--out", str(tmp_path / "out"), "--no-state"])
    said = capsys.readouterr().err
    assert "WARNING: region selector '#gone' matched nothing" in said and "'#feed' matched" in said
    assert "region selector '#feed' matched nothing" not in said


def test_a_covered_control_in_a_data_region_is_not_counted_either(page):
    cover = "<div style='position:absolute;left:0;top:0;width:400px;height:200px;background:#eee'>panel</div>"
    one = "<div style='position:relative'>" + feed("Alice", "Bob") + cover + "</div>" + NAV
    two = "<div style='position:relative'>" + feed("Carol") + cover + "</div>" + NAV
    assert read(page, one)[2] != read(page, two)[2]                                   # covered still counts, unnamed
    assert read(page, one, data_regions=["#feed"])[2] == read(page, two, data_regions=["#feed"])[2]
