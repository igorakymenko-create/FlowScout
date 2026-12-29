"""Locales (Dec 2026): one locale is crawled in full, the others get a short check only. Switcher controls are named
in `locales.switcher_labels` and matched together with their role, never by text alone. Needs Chromium."""
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from flowscout import change_detection, locales as loc, project_state, state_rebase
from flowscout.crawler import crawl
from flowscout.locales import LocaleConfigError, Locales
from flowscout.models import FlowStatus

PATTERNS = {"en": "/en", "ua": "/ua", "ru": "/ru"}
HREFLANG = "<link rel='alternate' hreflang='ru' href='/ua/'>"


def page(path, extra=""):
    name = path.strip("/")
    return f"<!doctype html><title>{name}</title><h1>{name}</h1>{extra}"


class Site(BaseHTTPRequestHandler):
    ambiguous = False
    broken = {"/ru/about"}
    hreflang = False

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in self.broken:
            self.send_response(404)
            self.end_headers()
            return
        body = None
        if path in ("/en/", "/en", "/en/about"):
            switch = ("<a href='/ua/'>UA</a><button onclick=\"location='/ru/'\">RU</button>"
                      + ("<button onclick=\"location='/ru/'\">RU</button>" if self.ambiguous else ""))
            more = "<a href='/en/about'>About</a><a href='/contact'>Contact</a>" if path != "/en/about" else "<a href='/en/'>Home</a>"
            body = page(path, f"<nav>{switch}{more}<button onclick=\"location='/ua/'\">Ukrainian</button></nav>"
                        + (HREFLANG if self.hreflang else ""))
        elif path in ("/ua/", "/ru/", "/ua", "/ru"):
            body = page(path, f"<a href='/{path.strip('/')}/about'>About</a>")
        elif path in ("/ua/about", "/ru/about", "/contact"):
            body = page(path, "<p>text</p>")
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


def run_site(labels=None, primary="", start="/en/", site=None, **extra):
    server = ThreadingHTTPServer(("127.0.0.1", 0), site or Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    cfg = {"patterns": PATTERNS, **({"primary": primary} if primary else {}),
           **({"switcher_labels": labels} if labels else {})}
    try:
        return crawl({"project": "loc", "start_url": base + start, "allowed_domains": ["127.0.0.1"],
                      "semantic_dedup": {"enabled": False}, "locales": cfg,
                      "limits": {"max_depth": 3, "max_breadth_per_state": 8, "max_states": 20, "max_flows": 20}, **extra})
    finally:
        server.shutdown()


NAMED = {"ua": "UA", "ru": {"label": "RU", "role": "button"}}


@pytest.fixture(scope="module")
def named():
    pytest.importorskip("playwright.sync_api")
    return run_site(NAMED)


# -- configuration -----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("cfg", [
    {"patterns": {"en": "/en"}},
    {"patterns": {"en": "/en", "ua": "/en"}},
    {"patterns": {"en": "/en", "ua": "/ua"}, "primary": "fr"},
    {"patterns": {"en": "/en", "ua": "/ua"}, "switcher_labels": {"fr": "FR"}},
    {"patterns": {"en": "/en", "ua": "/ua"}, "switcher_labels": {"ua": {"label": "UA", "role": "tab"}}},
    {"patterns": {"en": "/en", "ua": "/ua"}, "extra": 1},
])
def test_a_wrong_locales_config_is_refused(cfg):
    with pytest.raises(LocaleConfigError):
        Locales.from_config({"locales": cfg})


def test_no_locales_key_means_the_feature_is_off():
    assert Locales.from_config({}) is None


def test_urls_belong_to_a_locale_by_path_prefix_and_neutral_ones_to_none():
    L = Locales.from_config({"locales": {"patterns": PATTERNS}})
    assert [L.locale_of(u) for u in ("http://x/en/a", "http://x/ua", "http://x/ru/a?b=1", "http://x/contact", "http://x/english")] \
        == ["en", "ua", "ru", "", ""]
    assert L.counterpart("http://x/en/a/b?q=1#f", "ua") == "http://x/ua/a/b"


def test_a_switcher_is_a_role_plus_the_exact_label_never_the_text_alone():
    L = Locales.from_config({"locales": {"patterns": PATTERNS, "switcher_labels": {"ua": "UA", "ru": {"label": "RU", "role": "button"}}}})
    L.primary = "en"
    assert L.target_of({"tag": "a", "href": "http://x/ua/", "text": "anything"}) == "ua"        # href says it
    assert L.target_of({"tag": "button", "text": "UA"}) == "ua"
    assert L.target_of({"tag": "div", "role": "button", "text": "UA"}) == "ua"
    assert L.target_of({"tag": "span", "text": "UA"}) == ""                                      # no role: plain text
    assert L.target_of({"tag": "button", "text": "UA news"}) == ""                               # exact, not a substring
    assert L.target_of({"tag": "a", "text": "RU"}) == ""                                         # RU is a button only
    assert L.target_of({"tag": "button", "text": "EN"}) == ""                                    # the primary one: nothing to name


def test_a_selector_limits_a_switcher_to_the_elements_inside_it():
    L = Locales.from_config({"locales": {"patterns": PATTERNS, "switcher_labels": {"ua": {"label": "UA", "selector": "nav"}}}})
    L.primary = "en"
    assert L.target_of({"tag": "button", "text": "UA", "switchSel": [0]}) == "ua"
    assert L.target_of({"tag": "button", "text": "UA", "switchSel": []}) == ""         # a "UA" outside the nav is not it
    assert L.target_of({"tag": "button", "text": "UA"}) == ""


# -- the crawl ---------------------------------------------------------------------------------------------------
def test_the_primary_locale_is_detected_and_only_it_is_crawled(named):
    assert named.locales["primary"] == "en" and not named.locales["pinned"]
    patterns = {s.url_pattern for s in named.states.values()}
    assert patterns and all("/ua" not in p and "/ru" not in p for p in patterns)
    assert any("/en/about" in p for p in patterns) and any("contact" in p for p in patterns)    # neutral URL: crawled as usual


def test_named_switchers_are_not_followed_and_counted(named):
    assert named.locales["controls_not_followed"] == {"ru": 2, "ua": 2}           # on /en/ and /en/about; the pages it would lead to count nothing
    assert named.locales.get("left_by_unnamed_controls") == 2           # the "Ukrainian" button (one per page) is named nowhere


def test_a_control_that_leaves_the_locale_and_is_not_named_is_blocked_and_said(named):
    left = [f for f in named.flows if f.status == FlowStatus.BLOCKED and "Left the primary locale" in (f.dedup_reason or "")]
    assert len(left) == 2 and all("locales.switcher_labels" in f.dedup_reason for f in left)


def test_the_short_check_reads_every_primary_page_in_the_other_locales(named):
    check = named.locales["check"]
    verdicts = {(r["url"], n): v["verdict"] for r in check["pages"] for n, v in r["locales"].items()}
    by = {(u.split("/", 3)[-1], n): v for (u, n), v in verdicts.items()}
    assert by[("en/", "ua")] == "ok" and by[("en/", "ru")] == "ok"
    assert by[("en/about", "ua")] == "ok" and by[("en/about", "ru")] == "fail"      # /ru/about answers 404
    assert check["failures"] == 1
    assert [s["verdict"] for s in check["switcher"]] == ["ok"] * 4        # the start page and one more, two locales each
    assert not any("contact" in r["url"] for r in check["pages"])                    # a neutral page has no counterpart


def test_a_failed_check_has_its_own_exit_code_and_is_said_on_the_console(named):
    assert loc.failures(named.locales) == 1
    assert any("locale check: " in line and "exit code 7" in line for line in loc.summary_lines(named.locales))
    assert any("FAIL" in line or "FAIL".lower() in line.lower() for line in loc.summary_lines(named.locales))


def test_the_report_has_a_locales_section(named):
    from flowscout.report import render_html
    html = render_html(named)
    assert "<h2>Locales</h2>" in html and "/ru/about" in html and "fail" in html


def test_the_header_survives_the_run_file(named):
    from flowscout.models import RunResult
    again = RunResult.from_json(named.to_json())
    assert again.locales == named.locales


# -- ambiguous labels, pins, hreflang ----------------------------------------------------------------------------
class Ambiguous(Site):
    """A second "RU" button outside the nav (a footer): the label alone names two elements."""
    def do_GET(self):
        if self.path.split("?")[0] in ("/en/", "/en", "/en/about"):
            body = page(self.path, "<nav><button onclick=\"location='/ru/'\">RU</button><a href='/ua/'>UA</a><a href='/en/about'>About</a></nav>"
                                   "<footer><button onclick=\"location='/ru/'\">RU</button></footer>").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()


def test_an_ambiguous_label_fails_the_check_until_a_selector_names_the_one_to_press():
    bare = run_site({"ua": "UA", "ru": {"label": "RU", "role": "button"}}, site=Ambiguous)
    bad = [s for s in bare.locales["check"]["switcher"] if s["locale"] == "ru"]
    assert bad and all(s["verdict"] == "fail" and "2 elements match 'RU'" in s["detail"] for s in bad)
    fixed = run_site({"ua": "UA", "ru": {"label": "RU", "role": "button", "selector": "nav"}}, site=Ambiguous)
    ru = [s for s in fixed.locales["check"]["switcher"] if s["locale"] == "ru"]
    assert all(s["verdict"] == "ok" for s in ru), ru          # says why: this failed once under the full suite


def test_a_pin_makes_the_crawl_start_in_that_locale_and_says_so():
    run = run_site(NAMED, primary="ua")
    assert run.locales["primary"] == "ua" and run.locales["pinned"] and run.locales["detected"] == "en"
    assert run.start_url.endswith("/ua") and run.locales["entry_start_url"].endswith("/en/")
    assert run.states and all("/ua" in s.url_pattern for s in run.states.values())
    assert any("pinned to ua" in line for line in loc.summary_lines(run.locales))


class Hreflang(Site):
    hreflang = True


def test_an_hreflang_that_points_at_another_locale_than_it_says_is_reported_not_decided():
    run = run_site(NAMED, site=Hreflang)
    found = run.locales["hreflang_mismatches"]
    assert found and found[0]["hreflang"] == "ru" and "locale ua" in found[0]["why"]


def test_without_a_locales_config_nothing_changes():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        run = crawl({"project": "plain", "start_url": f"http://127.0.0.1:{server.server_address[1]}/en/",
                     "allowed_domains": ["127.0.0.1"], "semantic_dedup": {"enabled": False},
                     "limits": {"max_depth": 2, "max_breadth_per_state": 8, "max_states": 20, "max_flows": 20}})
    finally:
        server.shutdown()
    assert run.locales == {} and "locales" not in run.to_json()
    assert any("/ua" in s.url_pattern for s in run.states.values())       # it simply follows the language links
    assert loc.summary_lines(run.locales) == [] and loc.failures(run.locales) == 0


# -- baselines ---------------------------------------------------------------------------------------------------
@pytest.fixture
def state_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(project_state, "PROJECTS_DIR", tmp_path / "projects")
    return tmp_path


def baseline(run, *, locale="en", decided=()):
    """A baseline of the run's own en identities plus a ua and a ru record (one of them with a TCMS link)."""
    state = project_state.ProjectState(project=run.project, start_url=run.start_url, locale={"primary": locale} if locale else {})
    for o in project_state.representatives(project_state.observations(run)):
        state.record_seen(o.identity, "r0", o.content_hash, o.summary, o.persona, o.end_url_pattern, o.mutations, o.steps)
    base = run.start_url.split("/en/")[0]
    state.record_seen("ua-1", "r0", "h", "Open UA", "default", base + "/ua/about", [], ["Open UA"])
    state.record_seen("ru-1", "r0", "h", "Open RU", "default", base + "/ru/", [], ["Open RU"])
    state.record_seen("gone-1", "r0", "h", "Open gone", "default", base + "/en/gone", [], ["Open gone"])
    for ident in decided:
        state.confirm_tcms_link(ident, "TC-1")
    state.last_built_by = state.baseline_built_by = {"version": "x", "commit": "c", "code_hash": "h"}
    project_state.save(state)
    return state


def test_a_record_of_another_locale_is_not_reached_by_the_crawl_and_not_missing(named, state_dir):
    from flowscout.unreached import why_not_reached, is_locale_limit
    state = baseline(named)
    assert is_locale_limit(why_not_reached(state.flows["ua-1"], named)) and "ua" in why_not_reached(state.flows["ua-1"], named)
    assert why_not_reached(state.flows["gone-1"], named) == ""            # an en record that is not there is missing
    report = change_detection.detect_changes(named)
    kinds = {e.identity: e.kind for e in report.events}
    assert kinds == {"ua-1": "not_reached", "ru-1": "not_reached", "gone-1": "missing"}
    assert "outside the primary locale" in [e for e in report.events if e.identity == "ua-1"][0].limit


def test_the_rebase_drops_undecided_other_locale_records_with_the_reason_and_orphans_decided_ones(named, state_dir):
    state = baseline(named, decided=("ru-1",))
    plan = state_rebase.make_plan(state, named, "run-dir", allow_unknown_build=True)
    assert [r.identity for r, _ in plan.dropped_locale] == ["ua-1"]
    assert [o.record.identity for o in plan.orphaned] == ["ru-1"]
    assert [r.identity for r in plan.dropped] == ["gone-1"]
    assert "dropped, outside the primary locale: 1" in plan.render()
    state_rebase.apply_plan(plan, state)
    again = project_state.load(named.project)
    assert "ua-1" not in again.flows and "ru-1" in again.orphans and again.locale == {"primary": "en"}
    assert [(d["identity"], "outside the primary locale" in d["reason"]) for d in again.dropped_log] == [("ua-1", True)]


def test_a_baseline_in_another_primary_locale_is_not_compared_and_a_rebase_refuses(named, state_dir):
    baseline(named, locale="ua")
    report = change_detection.detect_changes(named)
    assert report.locale_mismatch and report.not_compared and report.events == []
    state = project_state.load(named.project)
    plan = state_rebase.make_plan(state, named, "run-dir", allow_unknown_build=True)
    assert plan.refused and "--allow-other-locale" in plan.render()
    assert not state_rebase.make_plan(state, named, "run-dir", allow_other_locale=True, allow_unknown_build=True).refused


def test_a_baseline_without_a_locale_is_compared_with_a_note(named, state_dir):
    baseline(named, locale="")
    report = change_detection.detect_changes(named)
    assert not report.locale_mismatch and report.locale_note and "does not record a locale" in report.locale_note


def test_the_exit_codes_are_distinct_and_the_mismatch_wins_over_a_failed_check(named, state_dir, monkeypatch, tmp_path):
    from flowscout import cli
    assert (cli.EXIT_LOCALE_CHECK, cli.EXIT_OTHER_LOCALE) == (7, 8)
    args = SimpleNamespace(no_state=True, state_readonly=False, tcms=None, gap_threshold=0.5, out=str(tmp_path / "out"))
    monkeypatch.setattr(cli, "_write_outputs", lambda *a, **k: None)
    with pytest.raises(SystemExit) as failed:
        cli._finish_run(named, args)
    assert failed.value.code == 7                                         # the check failed (the 404 counterpart)
    baseline(named, locale="ua")
    args.no_state = False
    with pytest.raises(SystemExit) as other:
        cli._finish_run(named, args)
    assert other.value.code == 8


# -- what the check must call a failure ---------------------------------------------------------------------------
class Redirects(Site):
    """/ua/about sends the visitor to the English page; the RU button of /en/about leads to English too."""
    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/ua/about":
            self.send_response(302)
            self.send_header("Location", "/en/about")
            self.end_headers()
            return
        if path == "/en/about":
            body = page(path, "<nav><a href='/ua/'>UA</a><button onclick=\"location='/en/'\">RU</button></nav>").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()


def test_a_counterpart_that_sends_the_visitor_to_another_locale_is_a_failure():
    run = run_site(NAMED, site=Redirects)
    row = [r for r in run.locales["check"]["pages"] if r["url"].endswith("/en/about")][0]
    assert row["locales"]["ua"]["verdict"] == "fail" and "redirected to locale en" in row["locales"]["ua"]["detail"]


def test_a_switcher_that_does_not_lead_into_its_locale_is_a_failure():
    run = run_site(NAMED, site=Redirects)
    bad = [s for s in run.locales["check"]["switcher"] if s["page"].endswith("/en/about") and s["locale"] == "ru"]
    assert bad and bad[0]["verdict"] == "fail" and "led to locale en" in bad[0]["detail"]
    assert len(bad[0]["click_ms"]) >= 1 and bad[0]["click_ms"][0] > 0          # a failed press has its time too


def test_a_passing_switcher_says_where_it_led(named):
    assert named.locales["check"]["switcher"][0]["detail"] == "led to /ua/"


def test_earlier_dropped_records_stay_in_the_log_through_a_rebase(named, state_dir):
    state = baseline(named)
    state.dropped_log = [{"identity": "old", "summary": "s", "reason": "an earlier rebase", "run": "r-1", "at": "t"}]
    project_state.save(state)
    state = project_state.load(named.project)
    state_rebase.apply_plan(state_rebase.make_plan(state, named, "run-dir", allow_unknown_build=True), state)
    assert [d["identity"] for d in project_state.load(named.project).dropped_log] == ["old", "ua-1", "ru-1"]


def test_an_ordinary_run_records_its_primary_locale_into_the_baseline(named, state_dir):
    project_state.record_run(named, "r1")
    assert project_state.load(named.project).locale == {"primary": "en"}


class SlowStart(Site):
    """The switch buttons only work once the app has started, 0.6 s after the document: an early click does nothing."""
    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/en/", "/en", "/en/about"):
            body = page(path, "<nav><a href='/en/about'>About</a><button id=ua>UA</button><button id=ru>RU</button></nav>"
                              "<script>setTimeout(()=>{for (const [id,to] of [['ua','/ua/'],['ru','/ru/']]) "
                              "document.getElementById(id).onclick=()=>{location=to}}, 600)</script>").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()


def test_a_switch_that_is_not_ready_at_the_first_click_is_pressed_again():
    run = run_site({"ua": {"label": "UA", "role": "button"}, "ru": {"label": "RU", "role": "button"}}, site=SlowStart)
    check = run.locales["check"]
    # once 2 switches instead of 4 (the crawl had not seen /en/about, cause not established): say what the crawl did
    crawled = (sorted(s.raw_url for s in run.states.values()),
               [(f.status, [t.action_label for t in f.transitions]) for f in run.flows],
               run.skipped_candidates, run.checkpoints)
    assert [s["verdict"] for s in check["switcher"]] == ["ok"] * 4, crawled
    assert check["second_clicks"] >= 1 and any("needed a second click" in s["detail"] for s in check["switcher"])   # said, not hidden
    assert any("needed a second click" in line for line in loc.summary_lines(run.locales))
    from flowscout.report import render_html
    assert "needed a second click" in render_html(run)


def test_a_switch_that_works_at_the_first_click_says_nothing_about_a_second(named):
    assert not named.locales["check"].get("second_clicks")
    assert not any("second click" in line for line in loc.summary_lines(named.locales))


def test_every_switcher_press_has_its_time_since_page_load_and_a_second_press_is_listed_with_both():
    run = run_site({"ua": {"label": "UA", "role": "button"}, "ru": {"label": "RU", "role": "button"}}, site=SlowStart)
    check = run.locales["check"]
    second = [s for s in check["switcher"] if s.get("second_click")]
    assert second
    for s in second:
        first_ms, second_ms = s["click_ms"]
        assert 0 < first_ms < 600 < second_ms                   # the handlers arrive at 600 ms: the first press was early
    lines = [line for line in loc.summary_lines(run.locales) if "second press on" in line]
    assert len(lines) == len(second) and f"at {second[0]['click_ms'][0]} ms" in lines[0] and f"second at {second[0]['click_ms'][1]} ms" in lines[0]
    assert f"the URL changed {second[0]['url_change_ms']} ms after the second press" in lines[0]
    from flowscout.report import render_html
    html = render_html(run)
    assert f"{second[0]['click_ms'][0]}, {second[0]['click_ms'][1]}" in html
    assert "URL changed, ms after the last press" in html and f"<td>{second[0]['url_change_ms']}</td>" in html


def test_a_press_that_worked_at_once_has_one_time_and_no_second_press_line(named):
    check = named.locales["check"]
    assert check["switcher"] and all(len(s["click_ms"]) == 1 and s["click_ms"][0] > 0 for s in check["switcher"])
    assert not any("second press on" in line for line in loc.summary_lines(named.locales))


class ButtonSite(Site):
    """UA and RU buttons on /en/ and /en/about; `script` says what a press does (an f-string-free JS body using `to`)."""
    script = "location=to"
    counted: dict = {}

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/en/", "/en", "/en/about"):
            body = page(path, "<nav><a href='/en/about'>About</a><button id=ua>UA</button><button id=ru>RU</button></nav>"
                              "<script>for (const [id,to] of [['ua','/ua/'],['ru','/ru/']]) "
                              f"document.getElementById(id).onclick=()=>{{{self.script}}}</script>").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.headers.get("Referer") and path in ("/ua/", "/ru/"):         # a navigation made by a press, not by the check's own visits
            type(self).counted[path] = type(self).counted.get(path, 0) + 1
            time.sleep(getattr(self, "delay", 0))
        super().do_GET()


def test_a_url_that_changes_late_after_the_press_is_not_pressed_again():
    class Late(ButtonSite):
        script = "setTimeout(()=>history.pushState({}, '', to), 400)"
        counted = {}
    run = run_site(NAMED, site=Late)
    check = run.locales["check"]
    assert [s["verdict"] for s in check["switcher"]] == ["ok"] * 4
    assert not check.get("second_clicks")
    for s in check["switcher"]:
        assert len(s["click_ms"]) == 1 and 300 <= s["url_change_ms"] < 700        # the change took about 400 ms and was waited for


def test_a_navigation_that_is_on_its_way_is_never_pressed_on_top_of():
    class Slow(ButtonSite):
        script = "setTimeout(()=>{location=to}, 300)"      # the request is made after the press has returned, and the answer takes 1.5 s
        delay = 1.5
        counted = {}
    run = run_site(NAMED, site=Slow)
    check = run.locales["check"]
    assert [s["verdict"] for s in check["switcher"]] == ["ok"] * 4
    assert not check.get("second_clicks")
    assert Slow.counted == {"/ua/": 2, "/ru/": 2}               # one request per press (two pages x one press), none doubled
    assert all(s["url_change_ms"] >= 1400 for s in check["switcher"])


def test_a_press_that_does_nothing_is_pressed_again_after_the_window_and_says_so():
    class Dead(ButtonSite):
        script = "if (!window.__armed) { window.__armed = true; return } location=to"      # the first press does nothing, the second works
        counted = {}
    run = run_site(NAMED, site=Dead)
    check = run.locales["check"]
    assert [s["verdict"] for s in check["switcher"]] == ["ok"] * 4 and check["second_clicks"] == 4
    for s in check["switcher"]:
        first_ms, second_ms = s["click_ms"]
        assert second_ms - first_ms >= 700                      # the second press came after the window, not at once
