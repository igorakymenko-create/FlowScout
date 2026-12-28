"""`flowscout links`: GET only, with the session, within its limits, and only where the crawl was free to go."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout import links, urlscrub
from flowscout.models import ElementCandidate, Flow, FlowStatus, Risk, RunResult, StateNode, Transition

SEEN: list = []        # (method, path, carries the session)
HOME = """<!doctype html><title>Home</title><h1>Home</h1>
<form method="get" action="/inside"><input name="user"><input type="password" name="pass"><button>Sign in</button></form>
<a href="/about">About</a>"""
INSIDE = """<!doctype html><title>Inside</title><h1>Inside</h1>
<a href="/private">Private</a><a href="/gone">Gone</a><a href="#" onclick="history.pushState({}, '', '/app/page');
document.querySelector('h1').textContent='App page';return false">Stay</a><a href="/app/page" id="spa">App</a>
<a href="/logout">Exit</a><a href="/items/1/delete">Delete item</a><a href="https://elsewhere.test/x">Out</a>
<script>document.getElementById('spa').onclick = e => { e.preventDefault(); history.pushState({}, '', '/app/page');
document.querySelector('h1').textContent = 'App page'; };</script>"""


class _H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        path = self.path.split("?")[0]
        signed = "session=yes" in (self.headers.get("Cookie") or "")
        SEEN.append(("GET", path, signed))
        status, body, extra = 200, "<!doctype html><title>x</title><h1>x</h1>", {}
        if path == "/":
            body = HOME
        elif path == "/inside":
            body, extra = INSIDE, {"Set-Cookie": "session=yes; Path=/"}
        elif path == "/private" and not signed:
            status = 403
        elif path in ("/gone", "/app/page"):
            status = 404
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for k, v in extra.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        SEEN.append(("POST", self.path, False))
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()


@pytest.fixture(scope="module")
def site():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest.fixture()
def browser():
    sync_api = pytest.importorskip("playwright.sync_api")
    pw = sync_api.sync_playwright().start()
    try:
        b = pw.chromium.launch()
    except Exception as exc:
        pw.stop()
        pytest.skip(f"Chromium unavailable: {exc}")
    yield b
    b.close()
    pw.stop()


def link(label, href, risk=Risk.SAFE):
    return ElementCandidate(signature=label, norm_signature=label, label=label,
                            selector=json.dumps({"tag": "a", "href": href}), risk=risk, risk_reason="because")


def made(base, candidates, config=None, flows=(), states=()):
    run = RunResult(project="p", start_url=base + "/", config={"allowed_domains": ["127.0.0.1"], **(config or {})})
    run.states["s"] = StateNode(fingerprint="s", url_pattern=base + "/", raw_url=base + "/", title="",
                                candidates=list(candidates))
    for fp, url in states:
        run.states[fp] = StateNode(fingerprint=fp, url_pattern=url, raw_url=url, title="")
    run.flows = list(flows)
    return run


def step(to, outcome="ok", status=None, fields=()):
    return Transition(from_fp="s", to_fp=to, action_label="x", action_norm_signature="x", risk=Risk.SAFE,
                      outcome=outcome, response_status=status, form_fields=list(fields))


def flow(*steps):
    return Flow(id=1, status=FlowStatus.UNIQUE, duplicate_of=None, dedup_reason="", transitions=list(steps))


def test_only_a_link_the_crawl_was_free_to_follow_is_asked_for():
    run = made("http://127.0.0.1:1", [
        link("A", "/a"), link("A again", "/a#part"), link("Top", "#top"), link("Out", "https://elsewhere.test/x"),
        link("Mail", "mailto:a@b.test"), link("Excluded", "/private/x"), link("Delete item", "/i/1", Risk.MUTATING),
        link("Exit", "/account/logout"), link("Bye", "/b?next=/i/1/delete"), link("Order", "/o?id=*"),
        link("Both", "/c"), link("Both risky", "/c", Risk.MUTATING),
        ElementCandidate(signature="b", norm_signature="b", label="Button", selector=json.dumps({"tag": "button", "href": "/no"}),
                         risk=Risk.SAFE),
    ], {"exclude_patterns": ["/private/*"]})
    ask, not_asked, off = links.collect(run)
    assert [(v["url"].split(":1")[1], v["names"]) for v in ask] == [("/a", ["A", "A again"]), ("/b?next=/i/1/delete", ["Bye"])]
    why = {v["url"].split(":1")[1]: v["why"] for v in not_asked}
    assert set(why) == {"/private/x", "/i/1", "/account/logout", "/o?id=*", "/c"}
    assert "exclude" in why["/private/x"] and "because" in why["/i/1"] and "signs out" in why["/account/logout"]
    assert "did not record" in why["/o?id=*"] and "because" in why["/c"]
    assert off == 1


def test_an_address_counts_as_reached_only_when_a_click_showed_a_page():
    run = made("http://h.test", [], flows=[flow(step("ok"), step("rev", "revisit")), flow(step("err", "error"), step("nf", status=404))],
               states=[(n, f"http://h.test/{n}/") for n in ("ok", "rev", "err", "nf")])
    assert links.reached(run) == {"http://h.test", "http://h.test/ok", "http://h.test/rev"}


def test_the_sign_in_path_is_the_shortest_one_that_fills_a_configured_field():
    creds = {"user": "u", "pass": "p"}
    open_, sign, other = step("a"), step("b", fields=["user", "pass"]), step("c", fields=["q"])
    run = made("http://h.test", [], flows=[flow(open_, other, sign), flow(open_, sign, other),
                                           flow(step("x", "error"), sign)])
    assert links.login_path(run, creds) == [open_, sign]
    assert links.login_path(run, {}) == []
    assert links.login_path(made("http://h.test", [], flows=[flow(step("x", "blocked", fields=["user"]))]), creds) == []


def test_statuses_are_sorted_into_broken_direct_only_and_refused(site, browser):
    del SEEN[:]
    run = made(site, [link("Fine", "/about"), link("Gone", "/gone"), link("App", "/app/page"), link("Private", "/private"),
                      link("Nobody", "http://127.0.0.1:9/x")],
               flows=[flow(step("app"))], states=[("app", site + "/app/page")])
    doc = links.check(run, browser, per_second=50)
    assert doc["ok"] == 1 and doc["asked"] == 5
    assert [(e["names"], e["status"]) for e in doc["broken"]] == [(["Gone"], 404)]
    assert [(e["names"], e["status"]) for e in doc["fails_when_opened_directly"]] == [(["App"], 404)]
    assert [(e["names"], e["status"]) for e in doc["refused"]] == [(["Private"], 403)]
    assert [e["names"] for e in doc["no_answer"]] == [["Nobody"]]
    assert doc["session"].startswith("not signed in") and {m for m, _p, _s in SEEN} == {"GET"}
    text = "\n".join(links.summary_lines(doc))
    assert "broken: 404" in text and "fails when opened directly: 404" in text and "not signed in" in text


def test_the_session_of_the_config_goes_with_the_requests(site, browser):
    del SEEN[:]
    cookie = {"name": "session", "value": "yes", "domain": "127.0.0.1", "path": "/", "expires": -1,
              "httpOnly": False, "secure": False, "sameSite": "Lax"}
    run = made(site, [link("Private", "/private")], {"storage_state": {"cookies": [cookie], "origins": []}})
    doc = links.check(run, browser)
    assert doc["ok"] == 1 and SEEN == [("GET", "/private", True)] and "storage_state" in doc["session"]


def test_the_rate_and_the_number_are_limited(site, browser):
    del SEEN[:]
    run = made(site, [link(str(i), f"/p{i}") for i in range(5)])
    began = time.monotonic()
    doc = links.check(run, browser, per_second=4, at_most=3)
    assert time.monotonic() - began >= 0.5
    assert doc["asked"] == 3 and len(SEEN) == 3 and doc["limits"] == {"per_second": 4, "at_most": 3}
    assert [e["why"] for e in doc["not_asked"]] == ["over the limit of 3 links"] * 2


def test_429_stops_the_check_and_says_what_was_left(browser):
    class Slow(_H):
        def do_GET(self):
            SEEN.append(("GET", self.path, False))
            self.send_response(429 if self.path == "/p1" else 200)
            self.send_header("Content-Length", "0")
            self.end_headers()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Slow)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    del SEEN[:]
    try:
        doc = links.check(made(f"http://127.0.0.1:{server.server_address[1]}", [link(str(i), f"/p{i}") for i in range(4)]),
                          browser, per_second=50)
    finally:
        server.shutdown()
    assert [p for _m, p, _s in SEEN] == ["/p0", "/p1"] and doc["asked"] == 1 and doc["ok"] == 1
    assert [e["url"][-3:] for e in doc["not_asked"]] == ["/p1", "/p2", "/p3"]
    assert all("429" in e["why"] for e in doc["not_asked"])


def test_a_crawled_site_is_signed_in_by_the_runs_own_step_and_the_file_is_written(site, tmp_path):
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright

    from flowscout.crawler import crawl
    del SEEN[:]
    config = {"project": "links", "start_url": site + "/", "allow_mutating": False, "allowed_domains": ["127.0.0.1"],
              "credentials": {"user": "ann", "pass": "secret-word"}, "semantic_dedup": {"enabled": False},
              "limits": {"max_depth": 2, "max_breadth_per_state": 12, "max_states": 8, "max_flows": 20}}
    run = crawl(config)
    pw = sync_playwright().start()
    try:
        browser = pw.chromium.launch()
        del SEEN[:]
        doc = links.check(run, browser, per_second=50)
        browser.close()
    finally:
        pw.stop()
    assert doc["session"] == "signed in by repeating the run's sign-in step", doc["session"]
    assert ("GET", "/private", True) in SEEN and not doc["refused"], doc
    paths = lambda key: {e["url"].split(site)[1] for e in doc[key]}
    assert "/gone" in paths("broken") and "/app/page" in paths("fails_when_opened_directly"), doc
    assert not [p for _m, p, _s in SEEN if p in ("/logout", "/items/1/delete")] and {m for m, _p, _s in SEEN} == {"GET"}
    written = links.write(run, tmp_path, doc)
    assert written.name == "links.json" and "secret-word" not in written.read_text(encoding="utf-8")


def test_the_cli_writes_the_file_and_refuses_a_bad_rate(site, tmp_path, capsys):
    pytest.importorskip("playwright.sync_api")
    from flowscout import cli
    run = made(site, [link("Gone", "/gone")])
    (tmp_path / "flows.json").write_text(json.dumps(run.to_json()), encoding="utf-8")
    args = cli.build_parser().parse_args(["links", "--run", str(tmp_path)])
    assert (args.rate, args.max) == (links.PER_SECOND, links.AT_MOST) == (2.0, 200)
    args.func(args)
    assert json.loads((tmp_path / "links.json").read_text(encoding="utf-8"))["broken"][0]["status"] == 404
    assert "broken: 404" in capsys.readouterr().err
    for bad in (["--rate", "0"], ["--max", "0"]):
        with pytest.raises(SystemExit):
            args = cli.build_parser().parse_args(["links", "--run", str(tmp_path), *bad])
            args.func(args)
    urlscrub.configure(None)


def test_what_is_written_goes_out_masked_and_without_query_values(tmp_path):
    class Masker:
        def mask(self, doc):
            return json.loads(json.dumps(doc).replace("ann", "MASKED"))
    run = made("http://h.test", [])
    run.masker = Masker()
    links.write(run, tmp_path, {"broken": [{"url": "http://h.test/u/ann?token=abc123", "names": ["ann"]}]})
    text = (tmp_path / links.FILE).read_text(encoding="utf-8")
    assert "ann" not in text and "abc123" not in text and "MASKED" in text


def test_one_folder_of_dead_files_is_one_line_and_the_others_stay_named():
    def dead(path, status=404):
        return {"url": "http://h.test" + path, "names": [path], "on": ["http://h.test/"], "status": status}
    broken = [dead(f"/download/f{i}.txt") for i in range(5)] + [dead("/download/x", 500), dead("/about/"), dead("/contact/"),
              dead("/a"), dead("/b"), dead("/c"), *[dead(f"/few/{i}") for i in range(4)]]
    folders, rest = links.by_folder(broken)
    assert [(f, len(v)) for f, v in folders] == [("/download/*", 6)]
    assert [e["url"][len("http://h.test"):] for e in rest] == ["/about/", "/contact/", "/a", "/b", "/c",
                                                             "/few/0", "/few/1", "/few/2", "/few/3"]
    doc = {"session": "s", "asked": 15, "ok": 0, "not_asked": [], "off_site": 0, "broken": broken,
           "fails_when_opened_directly": [], "refused": [], "no_answer": []}
    lines = links.summary_lines(doc)
    assert len(lines) == 2 + 1 + 9
    assert lines[2] == ("broken: 404, 500 /download/*: 6 links, for example http://h.test/download/f0.txt "
                        "(on http://h.test/); all are in links.json")


def test_two_hosts_are_two_folders():
    one = [{"url": f"http://{h}.test/d/{i}", "names": ["n"], "on": ["x"]} for h in ("a", "b") for i in range(3)]
    assert links.by_folder(one) == ([], one)
    five = [{"url": f"http://h.test/d/{i}", "names": ["n"], "on": ["x"]} for i in range(5)]
    assert links.by_folder(five) == ([("/d/*", five)], [])
