"""What a step leaves behind besides requests (effects.py): storage and cookie keys, a download, whether a choice was
already picked; and, on the fields, prefilled and how "required" is known. Invented pages on a local server."""
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout import crawler, effects
from flowscout.actions import discover_candidates
from flowscout.models import RunResult

PAGE = """<!doctype html><title>Shop</title><h1>Shop</h1>
<button id="add">Add to basket</button><button id="clear">Empty basket</button><button id="nothing">Nothing</button>
<button id="pdf">Receipt</button>
<div id="size"><div class="card on">Small</div><div class="card">Large</div></div>
<div id="bare"><div class="card">Red</div><div class="card">Blue</div></div>
<div id="aria"><div role="radio" aria-checked="true">Day</div><div role="radio" aria-checked="false">Night</div></div>
<form><label>Plan <select id="plan"><option value="a">Basic</option><option value="b" selected>Pro</option></select></label>
<label><input type="radio" name="pay" value="c" checked> Card</label><label><input type="radio" name="pay" value="d"> Cash</label>
<label>City <input name="city" value="Oslo"></label><label>Note <input name="note"></label>
<label>Mail * <input name="mail"></label><label>Name <input name="who" required></label>
<label>Tel <input name="tel" aria-required="true"></label></form>
<script>
localStorage.setItem('seen-at', String(Math.random()));
sessionStorage.setItem('tab-stamp', String(Math.random()));
document.cookie = 'hit=' + Math.random();
if (!localStorage.getItem('visitor')) localStorage.setItem('visitor', 'v1');
const $ = id => document.getElementById(id);
$('add').onclick = () => { localStorage.setItem('basket', '["pear"]'); localStorage.setItem('seen-at', 'x');
    sessionStorage.setItem('draft-3f9a1c2b7d4e', '1'); document.cookie = 'items=1'; };
$('clear').onclick = () => localStorage.removeItem('basket');
$('pdf').onclick = () => { const a = document.createElement('a'); a.href = URL.createObjectURL(new Blob(['%PDF'], {type: 'application/pdf'}));
    a.download = 'receipt-2026-0042.pdf'; a.click(); };
for (const box of ['size', 'bare']) $(box).onclick = e => {
    if (box === 'size') { for (const c of $(box).children) c.className = 'card'; e.target.className = 'card on'; } };
$('aria').onclick = e => { for (const c of $('aria').children) c.setAttribute('aria-checked', String(c === e.target)); };
</script>"""


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        body = PAGE.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture(scope="module")
def site():
    api = pytest.importorskip("playwright.sync_api")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        pw = api.sync_playwright().start()
        browser = pw.chromium.launch()
    except Exception:
        server.shutdown()
        pytest.skip("Playwright Chromium is not available")
    yield browser, f"http://127.0.0.1:{server.server_address[1]}/"
    browser.close()
    pw.stop()
    server.shutdown()


@pytest.fixture
def page(site):
    browser, url = site
    context = browser.new_context()
    page = context.new_page()
    page.goto(url)
    yield page
    context.close()


def _scratch(url):
    return RunResult(project="it", start_url=url, config={"allowed_domains": ["127.0.0.1"]})


def _look(page, run):
    return effects.noisy_keys(page.context.browser, page.context, page, run.config, run)


def _press(page, selector, choice=False, el_meta=None, act=None):
    seen = effects.StepEffects(choice=choice)
    locator = page.locator(selector)
    seen.before(page, locator, el_meta or {})
    try:
        (act or (lambda: locator.click()))()
        page.wait_for_timeout(300)
        seen.after()
    finally:
        seen.stop()
    return seen


def test_the_keys_a_press_changes_are_named_and_keys_a_load_rewrites_are_dropped(page):
    seen = _press(page, "#add")
    assert seen.storage == ["cookie:items", "local:basket", "local:seen-at", "session:draft-3f9a1c2b7d4e"]
    run = _scratch(page.url)
    noise, loaded = _look(page, run)
    assert {"local:seen-at", "session:tab-stamp", "cookie:hit"} <= noise
    assert not {"local:basket", "cookie:items", "local:visitor", "session:draft-3f9a1c2b7d4e"} & noise
    assert loaded and run.noisy_keys == {page.url: noise} and len(page.context.browser.contexts) == 1     # closed
    assert (run.plain_loads["addresses"], run.plain_loads["loads"]) == (1, 2)
    assert _look(page, run) == (noise, False) and run.plain_loads["loads"] == 2          # once per address in a run
    assert [effects.key_name(k) for k in seen.storage if k not in noise] == \
        ["cookie:items", "local:basket", "session:draft-{id}"]


def test_a_removed_key_counts_and_a_press_that_stores_nothing_names_nothing(page):
    assert _press(page, "#nothing").storage == []
    _press(page, "#add")
    assert _press(page, "#clear").storage == ["local:basket"]


def test_no_value_is_ever_part_of_what_is_recorded(page):
    seen = _press(page, "#add")
    assert "pear" not in json.dumps([seen.storage, effects.snapshot(page)])


def test_an_address_with_a_fragment_is_still_loaded_twice(page):
    page.goto(page.url + "#part")
    assert "local:seen-at" in _look(page, _scratch(page.url))[0]


def test_across_two_origins_only_cookies_are_compared():
    a = {"origin": "http://a", "keys": {"local:x": "1", "cookie:c": "1"}}
    b = {"origin": "http://b", "keys": {"local:y": "1", "cookie:c": "2"}}
    assert effects.changed(a, b) == ["cookie:c"]


def test_a_download_is_named_by_its_pattern_and_type(page):
    seen = _press(page, "#pdf")
    assert seen.download == {"name": "receipt-{n}-{n}.pdf", "type": "application/pdf"}
    assert _press(page, "#nothing").download is None
    assert effects.file_of("export-0f8a9b7c6d5e4f.csv")["name"] == "export-{id}.csv"


@pytest.mark.parametrize("selector, preselected", [
    ("#size .card >> nth=0", True),             # pressed what is marked apart: nothing moves
    ("#size .card >> nth=1", False),
    ("#bare .card >> nth=0", None),             # the group marks nothing: unknown, not "yes"
    ("#aria [role=radio] >> nth=0", True),
    ("#aria [role=radio] >> nth=1", False),
])
def test_a_card_is_preselected_when_pressing_it_changes_no_mark(page, selector, preselected):
    assert _press(page, selector, choice=True).selection["preselected"] is preselected


def test_the_values_of_a_choice_are_listed(page):
    assert _press(page, "#size .card >> nth=1", choice=True).selection["among"] == ["Small", "Large"]


@pytest.mark.parametrize("value, preselected", [("b", True), ("a", False)])
def test_a_select_value_is_preselected_when_it_was_already_chosen(page, value, preselected):
    loc = page.locator("#plan")
    seen = _press(page, "#plan", choice=True, el_meta={"tag": "select", "selectValue": value},
                  act=lambda: loc.select_option(value=value))
    assert seen.selection == {"preselected": preselected, "among": ["Basic", "Pro"], "default": "Pro"}


@pytest.mark.parametrize("value, preselected", [("c", True), ("d", False)])
def test_a_radio_button_is_preselected_when_it_was_checked_before(page, value, preselected):
    seen = _press(page, f"input[value={value}]", choice=True)
    assert seen.selection == {"preselected": preselected, "among": ["Card", "Cash"], "default": "Card"}


def test_a_step_that_is_no_choice_has_no_selection(page):
    assert _press(page, "#size .card >> nth=1").selection is None


def test_fields_say_whether_they_were_prefilled_and_how_required_is_known(page):
    page.fill("input[name=note]", "typed afterwards")
    fields = []
    discover_candidates(page, "127.0.0.1", ["127.0.0.1"], fields=fields)
    by = {f["label"].strip(" *").split()[0]: (f["prefilled"], f["required_by"], f["required"]) for f in fields}
    assert by["City"] == (True, "", False) and by["Note"] == (False, "", False)
    assert by["Mail"] == (False, "label mark", False)
    assert by["Name"] == (False, "attribute", True) and by["Tel"] == (False, "aria", True)
    assert by["Card"][0] is True and by["Cash"][0] is False and by["Plan"][0] is True
    assert "typed afterwards" not in json.dumps(fields) and "Oslo" not in json.dumps(fields)


def test_a_crawl_records_it_on_the_step_and_identities_do_not_depend_on_it(site, tmp_path):
    from flowscout.crawler import crawl
    _browser, url = site
    config = {"project": "it", "start_url": url, "allow_mutating": True, "allowed_domains": ["127.0.0.1"],
              "limits": {"max_depth": 1, "max_breadth_per_state": 12, "max_states": 12, "max_flows": 20},
              "semantic_dedup": {"enabled": False}}
    with ThreadPoolExecutor(1) as apart:            # this thread already runs the module's playwright
        run = apart.submit(crawl, config).result()
    steps = {t.action_label: t for f in run.flows for t in f.transitions}
    add = next(t for label, t in steps.items() if "Add to basket" in label)
    assert add.storage_changed == ["cookie:items", "local:basket", "session:draft-{id}"]
    assert add.download == {} and add.selection is None
    receipt = next(t for label, t in steps.items() if "Receipt" in label)
    assert receipt.download["type"] == "application/pdf"
    again = RunResult.from_json(json.loads(json.dumps(run.to_json())))
    kept = {t.action_label: (t.storage_changed, t.download, t.selection) for f in again.flows for t in f.transitions}
    assert kept[add.action_label] == (add.storage_changed, add.download, add.selection)
    for t in (t for f in run.flows for t in f.transitions):
        assert "storage" not in t.action_norm_signature


# ---- the extra load never touches the walk ---------------------------------------------------------------------------

COUNTING = """<!doctype html><title>Counting</title><h1>Counting</h1>
<button onclick="localStorage.setItem('basket', '1')">Put in basket</button><a href="/next">Next page</a>
<a href="/">Home</a><button id="visit">Visit %d</button>
<script>
const n = Number((document.cookie.match(/loads=(\\d+)/) || [0, 0])[1]) + 1;
document.cookie = 'loads=' + n + '; path=/';
localStorage.setItem('counter', String(Number(localStorage.getItem('counter') || 0) + 1));
document.getElementById('visit').insertAdjacentHTML('afterend', '<button>Load ' + n + '</button>');
fetch('/seen', {method: 'POST', body: ''});
</script>"""


class _Counting(BaseHTTPRequestHandler):
    """A page that counts its loads in a cookie, in localStorage and, for the session, on the server."""
    visits: dict = {}
    posts: list = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        sid = (self.headers.get("Cookie") or "").partition("sid=")[2].split(";")[0]
        new = not sid
        sid = sid or f"s{len(self.visits) + 1}"
        self.visits[sid] = self.visits.get(sid, 0) + 1
        body = (COUNTING % self.visits[sid]).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if new:
            self.send_header("Set-Cookie", f"sid={sid}; Path=/")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        self.posts.append(self.path)
        self.send_response(204)
        self.end_headers()


@pytest.fixture
def counting():
    _Counting.visits, _Counting.posts = {}, []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Counting)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/"
    server.shutdown()


def test_the_extra_load_leaves_the_walked_session_as_it_was_and_sends_only_gets(site, counting):
    browser, _url = site
    context = browser.new_context()
    page = context.new_page()
    page.goto(counting)
    page.evaluate("sessionStorage.setItem('wizard', 'step-2')")
    page.wait_for_timeout(300)
    before = (context.cookies(), page.evaluate(effects._STORAGE_JS), len(context.pages), len(_Counting.posts))
    seen_by_copy = []
    real = effects.snapshot
    effects.snapshot = lambda tab: seen_by_copy.append(tab.evaluate("sessionStorage.getItem('wizard')")) or real(tab)
    try:
        noise, loaded = _look(page, _scratch(counting))
    finally:
        effects.snapshot = real
    assert loaded and {"cookie:loads", "local:counter"} <= noise and "cookie:sid" not in noise
    page.wait_for_timeout(300)
    assert (context.cookies(), page.evaluate(effects._STORAGE_JS), len(context.pages), len(_Counting.posts)) == before
    assert seen_by_copy == ["step-2", "step-2"]                         # the copy had the wizard's place
    context.close()


def _walk(url):
    config = {"project": "it", "start_url": url, "allow_mutating": True, "allowed_domains": ["127.0.0.1"],
              "limits": {"max_depth": 2, "max_breadth_per_state": 6, "max_states": 20, "max_flows": 30},
              "semantic_dedup": {"enabled": False}}
    with ThreadPoolExecutor(1) as apart:
        run = apart.submit(crawler.crawl, config).result()
    steps = [[(t.action_label, t.outcome, t.storage_changed) for t in f.transitions] for f in run.flows]
    return run, steps


def test_the_walk_and_the_recorded_change_are_the_same_with_the_extra_load_and_without(counting, monkeypatch):
    with_it, on = _walk(counting)
    _Counting.visits, _Counting.posts = {}, []
    monkeypatch.setattr(effects, "noisy_keys", lambda *a: (set(), False))
    without, off = _walk(counting)
    assert with_it.plain_loads["loads"] >= 2 and not without.plain_loads
    noise = {"cookie:loads", "local:counter"}
    assert on == [[(label, outcome, None if keys is None else [k for k in keys if k not in noise])
                   for label, outcome, keys in flow] for flow in off]
    assert any(keys == ["local:basket"] for flow in on for _l, _o, keys in flow)
    assert [sorted(c.label for c in s.candidates) for s in with_it.states.values()] == \
        [sorted(c.label for c in s.candidates) for s in without.states.values()]


# ---- a key noisy once is noisy everywhere; preselected as read; what a replay of `paths` records ----------------------

def test_no_page_is_loaded_when_every_changed_key_was_already_noise_in_this_run(page):
    run = _scratch(page.url)
    ask = lambda keys: effects.evidence(page.context.browser, page.context, page, run.config, run, keys)
    assert ask([]) == ([], False) and not run.plain_loads
    assert ask(["local:seen-at", "local:basket"]) == (["local:basket"], True)
    assert "local:seen-at" in run.noise_keys
    page.goto(page.url + "?other")
    assert ask(["local:seen-at", "cookie:hit"]) == ([], False) and run.plain_loads["loads"] == 2      # not looked at
    assert ask(["local:seen-at", "local:basket"]) == (["local:basket"], True)                    # a new one: looked
    assert ask(["session:draft-3f9a1c2b7d4e"])[0] == ["session:draft-{id}"]
    again = RunResult.from_json(json.loads(json.dumps(run.to_json())))
    assert again.noise_keys == run.noise_keys and again.plain_loads == run.plain_loads


PICKS = """<title>Picks</title>
<div><button class="card">3$</button><button class="card on">5$</button><button class="card">10$</button></div>
<div><button class="card on">Stretch</button><button class="card">Strength</button></div>
<div><button class="card">15</button><button class="card">30</button><button class="card">45</button></div>
<div><button aria-pressed="false">Day</button><button aria-pressed="true">Night</button></div>
<div><button class="a">One</button><button class="b">Two</button><button class="c">Three</button></div>
<div><button class="p">L1</button><button class="p">L2</button><button class="q">M1</button><button class="q">M2</button>
<button class="r">N1</button></div>
<select><option>Grey</option><option selected>Red</option></select><select><option>First</option><option>Second</option></select>
<label><input type="radio" name="p" value="c" checked> Card</label><label><input type="radio" name="p" value="d"> Cash</label>
<label><input type="checkbox" name="n" checked> News</label>"""


def test_whether_a_control_was_picked_is_read_with_the_page(site):
    browser, _url = site
    page = browser.new_page()
    page.set_content(PICKS)
    page.click("text=15")                   # a press after the load: the marks of the first reading are what counts
    candidates = discover_candidates(page, "", [])[0]
    page.close()
    got = {c.label: c.preselected for c in candidates}
    assert [got[x] for x in ("3$", "5$", "10$")] == [False, True, False]
    assert got["Stretch"] is None and got["Strength"] is None                # two: which one is apart cannot be told
    assert [got[x] for x in ("15", "30", "45")] == [None, None, None]        # nothing marked
    assert got["Day"] is False and got["Night"] is True
    assert got["N1"] is None and got["L1"] is None              # more than two kinds: the single one is not "picked"
    assert [got[x] for x in ("One", "Two", "Three")] == [None, None, None]
    assert (got["Grey"], got["Red"], got["First"], got["Second"]) == (False, True, True, False)
    assert (got["Card"], got["Cash"], got["News"]) == (True, False, True)
    assert all("preselected" not in c.selector for c in candidates)


def test_the_replay_of_paths_records_each_step(site, tmp_path):
    from flowscout import paths
    browser, url = site
    config = {"project": "it", "start_url": url, "allow_mutating": True, "allowed_domains": ["127.0.0.1"],
              "limits": {"max_depth": 2, "max_breadth_per_state": 12, "max_states": 12, "max_flows": 40},
              "semantic_dedup": {"enabled": False}}

    def both():
        from playwright.sync_api import sync_playwright
        run = crawler.crawl(config)
        steps = {t.action_label: t for f in run.flows for t in f.transitions}       # one page: any order replays
        path = [next(t for label, t in steps.items() if name in label) for name in ("Add to basket", "Empty basket")]
        with sync_playwright() as pw:
            chromium = pw.chromium.launch()
            run.noise_keys.add("cookie:items")                  # what the run knows as noise is dropped on a replay too
            seen = paths.real_runner(run, chromium)(path, {})
            known, run.noise_keys = run.noise_keys, run.noise_keys | {"local:basket", "session:draft-{id}"}
            real, looks = effects.noisy_keys, []
            effects.noisy_keys = lambda *a: looks.append(a) or real(*a)
            try:                                    # nothing is left to tell apart: the replay loads no page for it
                paths.real_runner(run, chromium)(path, {})
            finally:
                effects.noisy_keys, run.noise_keys = real, known
            assert looks == []
            chromium.close()
        return run, seen

    with ThreadPoolExecutor(1) as apart:
        run, seen = apart.submit(both).result()
    assert seen["error"] == ""
    assert run.noise_keys >= {"local:seen-at"}
    first, second = seen["steps"]
    assert first["storage"] == ["local:basket", "session:draft-{id}"]
    assert second["storage"] == ["local:basket"] and second["download"] == {}
