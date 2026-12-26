"""What a step leaves behind besides requests (effects.py): storage and cookie keys, a download, whether a choice was
already picked; and, on the fields, prefilled and how "required" is known. Invented pages on a local server."""
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowscout import effects
from flowscout.actions import discover_candidates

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
    known = {}
    noise = effects.noisy_keys(page, {}, known)
    assert {"local:seen-at", "session:tab-stamp", "cookie:hit"} <= noise
    assert not {"local:basket", "cookie:items", "local:visitor", "session:draft-3f9a1c2b7d4e"} & noise
    assert known == {page.url: noise} and len(page.context.pages) == 1          # once per address; the tab is closed
    assert effects.noisy_keys(page, {}, {page.url: {"local:x"}}) == {"local:x"}  # a known address is not loaded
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
    assert "local:seen-at" in effects.noisy_keys(page, {}, {})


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
    from flowscout.models import RunResult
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
