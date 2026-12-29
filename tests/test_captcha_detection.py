"""When a page counts as behind a CAPTCHA. A reCAPTCHA/hCaptcha/Turnstile iframe counts only when it is RENDERED for
a user. Found on a real site (private.example, which has no captcha): Google AdSense loads a hidden 0x0 `recaptcha/api2/aframe` frame on
EVERY page, the detector took the word "recaptcha" in an iframe address for a challenge, and 13 of 16 flows of the crawl were
"blocked by a CAPTCHA". Real Chromium, small fixture pages (the frames point at a closed local port: only the
element and its size matter)."""
import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import sync_playwright  # noqa: E402

from flowscout import actions  # noqa: E402

DEAD = "http://127.0.0.1:9"


@pytest.fixture(scope="module")
def page():
    try:
        pw = sync_playwright().start()
        browser = pw.chromium.launch()
    except Exception:
        pytest.skip("Playwright Chromium is not available")
    pg = browser.new_page()
    yield pg
    browser.close()
    pw.stop()


def signals(page, body):
    page.set_content(f"<html><body><a href='#x'>Link</a>{body}</body></html>")
    return page.evaluate(actions._DISCOVER_JS)["captchaSignals"]


def frame(path, style="", host=DEAD):
    return f'<iframe src="{host}/{path}" style="border:0;{style}"></iframe>'      # an iframe has a 2px border by default


# ------------------------------------------------------------------- not a challenge (nothing a user could be asked)
@pytest.mark.parametrize("name,body", [
    ("hidden 0x0 background frame (the real private.example case: Google AdSense)", frame("recaptcha/api2/aframe", "width:0;height:0;border:0")),
    ("1x1 pixel frame", frame("recaptcha/api2/aframe", "width:1px;height:1px;border:0")),
    ("display:none", frame("recaptcha/api2/anchor", "display:none;width:300px;height:80px")),
    ("visibility:hidden (the v2 challenge frame before it is needed)", frame("recaptcha/api2/bframe", "visibility:hidden;width:400px;height:580px")),
    ("inside the invisible-reCAPTCHA corner badge", '<div class="grecaptcha-badge">' + frame("recaptcha/api2/anchor", "width:256px;height:60px") + "</div>"),
    ("hCaptcha frame 0x0", frame("hcaptcha.com/x", "width:0;height:0")),
    ("Turnstile frame hidden", frame("challenges.cloudflare.com/x", "visibility:hidden;width:300px;height:65px")),
])
def test_an_iframe_nobody_can_see_is_not_a_challenge(page, name, body):
    assert signals(page, body) == [], name


# --------------------------------------------------------------------------------------- a challenge a user can see
@pytest.mark.parametrize("body,expected", [
    (frame("recaptcha/api2/anchor", "width:304px;height:78px"), "reCAPTCHA (iframe)"),
    (frame("recaptcha/api2/bframe", "width:400px;height:580px"), "reCAPTCHA (iframe)"),
    (frame("hcaptcha.com/captcha", "width:303px;height:78px"), "hCaptcha (iframe)"),
    (frame("challenges.cloudflare.com/turnstile", "width:300px;height:65px"), "Cloudflare Turnstile (iframe)"),
])
def test_a_rendered_captcha_frame_still_is(page, body, expected):
    assert signals(page, body) == [expected]


def test_the_threshold_is_two_pixels(page):
    assert signals(page, frame("recaptcha/api2/anchor", "width:2px;height:2px")) == ["reCAPTCHA (iframe)"]
    assert signals(page, frame("recaptcha/api2/anchor", "width:2px;height:1px")) == []
    assert signals(page, frame("recaptcha/api2/anchor", "width:1px;height:2px")) == []


def test_an_invisible_frame_does_not_hide_a_visible_one_next_to_it(page):
    body = frame("recaptcha/api2/aframe", "width:0;height:0") + frame("hcaptcha.com/x", "width:300px;height:80px")
    assert signals(page, body) == ["hCaptcha (iframe)"]


# ---------------------------------------------------------------- the other markers are untouched by this rule
def test_the_widget_markers_and_the_cloudflare_interstitial_are_unchanged(page):
    assert signals(page, '<div class="g-recaptcha" data-sitekey="k"></div>') == ["CAPTCHA widget marker (data-sitekey)"]
    assert signals(page, '<div class="cf-turnstile"></div>') == ["Cloudflare Turnstile widget marker"]
    assert signals(page, '<script src="/cdn-cgi/challenge-platform/x.js"></script>') == ["Cloudflare challenge interstitial"]
    assert signals(page, "") == []


def test_a_frame_inside_a_shadow_root_is_seen_by_the_same_rule(page):
    page.set_content("<html><body><div id=h></div></body></html>")
    page.evaluate("""(dead) => {
        const root = document.getElementById('h').attachShadow({mode: 'open'});
        root.innerHTML = '<iframe src="' + dead + '/recaptcha/api2/aframe" style="width:0;height:0"></iframe>'
                       + '<iframe src="' + dead + '/recaptcha/api2/anchor" style="width:300px;height:80px"></iframe>';
    }""", DEAD)
    assert page.evaluate(actions._DISCOVER_JS)["captchaSignals"] == ["reCAPTCHA (iframe)"]
