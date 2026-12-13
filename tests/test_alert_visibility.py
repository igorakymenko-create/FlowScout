"""Only an alert a sighted user can see is part of a page's state: a screen-reader announcer is not (it holds the
title, a heading or nothing, depending on how the page was reached), a validation message is."""
import pytest

from flowscout.actions import discover_candidates
from flowscout.fingerprint import state_fingerprint

# the element as measured on a real Next.js site (2026-12-13), and the two texts two runs recorded from it
ANNOUNCER = """<next-route-announcer></next-route-announcer><script>
const root = document.querySelector('next-route-announcer').attachShadow({mode: 'open'});
root.innerHTML = '<div aria-live="assertive" id="__next-route-announcer__" role="alert" style="position:absolute;border:0;'
  + 'height:1px;margin:-1px;padding:0;width:1px;clip:rect(0 0 0 0);overflow:hidden;white-space:nowrap;word-wrap:normal"></div>';
</script>"""
RECORDED = ["AMFIT — Because you are | Розумний генератор тренувань", "Зв'яжіться з нами"]
FORM = ('<h1>Contact</h1><form><input name="email"><button type="button" onclick="{}">Check</button></form>'
        '<div id="box" style="{}">{}</div>')


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


@pytest.fixture
def page(browser):
    p = browser.new_page(viewport={"width": 800, "height": 600})
    yield p
    p.close()


def read(page):
    """(validation signals, the state's fingerprint) as the crawler would take them."""
    found = discover_candidates(page, "t.test", ["t.test"], [], [])
    candidates, signals = found[0], found[4]
    return signals, state_fingerprint("http://t.test/p", [c.signature for c in candidates] + signals)


def show(page, body):
    page.set_content("<!DOCTYPE html><body>" + body)
    return read(page)


def alert(style="", inner="Email is required", wrap=""):
    node = f'<div role="alert" style="{style}">{inner}</div>'
    return f'<div style="{wrap}">{node}</div>' if wrap else node


def test_the_two_recorded_announcer_texts_and_an_empty_one_give_one_fingerprint(page):
    show(page, ANNOUNCER + "<h1>Зв'яжіться з нами</h1><button>Send</button>")
    seen = [read(page)]
    for text in RECORDED:
        page.evaluate("t => { document.querySelector('next-route-announcer').shadowRoot.firstElementChild.textContent = t }", text)
        seen.append(read(page))
    assert [s for s, _ in seen] == [[], [], []] and len({fp for _, fp in seen}) == 1


HIDDEN = {
    "display none": alert("display:none"),
    "display none above": alert(wrap="display:none"),
    "visibility": alert("visibility:hidden"),
    "visibility above": alert(wrap="visibility:hidden"),
    "opacity": alert("opacity:0"),
    "opacity above": alert(wrap="opacity:0"),
    "clip": alert("position:absolute;clip:rect(0 0 0 0)"),
    "clip 1px": alert("position:absolute;clip:rect(1px,1px,1px,1px)"),
    "clip-path above": alert(wrap="clip-path:inset(50%)"),
    "one pixel wide": alert("width:1px;overflow:hidden"),
    "no height above": alert(wrap="height:0;overflow:hidden"),
    "absolute in a positioned one pixel box": alert("position:absolute", wrap="position:relative;width:1px;height:1px;overflow:hidden"),
    "off to the left": alert("position:absolute;left:-9999px"),
    "off above": alert("position:fixed;top:-500px"),
    "off above by its wrapper": alert(wrap="position:absolute;top:-9999px"),
    "no box of its own under display none": alert("display:contents", wrap="display:none"),
    "inside a closed details": "<details><summary>more</summary>" + alert() + "</details>",
    "a child its shadow host never shows": "<x-h><div role=alert>Email is required</div></x-h>"
        "<script>document.querySelector('x-h').attachShadow({mode:'open'}).innerHTML='<p>x</p>'</script>",
    "in a shadow root of a host faded out": "<x-f style='display:block;opacity:0'></x-f><script>document.querySelector('x-f')"
        ".attachShadow({mode:'open'}).innerHTML='<div role=alert>Email is required</div>'</script>",
}
SEEN = {
    "plain": alert(),
    "below the fold": '<div style="height:3000px"></div>' + alert(),
    "the heading's own words": "<h1>Email is required</h1>" + alert(),
    "half transparent": alert("opacity:0.2"),
    "fixed toast in a zero height wrapper": alert("position:fixed;top:10px;left:10px", wrap="height:0;overflow:hidden"),
    "absolute escaping a small static box": alert("position:absolute;top:40px", wrap="height:0;overflow:hidden"),
    "a box without its own box": alert(wrap="display:contents"),
    "itself without a box": alert("display:contents"),
    "a boxless wrapper that says overflow hidden": alert(wrap="display:contents;overflow:hidden"),
    "overflowing a zero height": alert("height:0"),
    "in a shadow root": "<x-e></x-e><script>document.querySelector('x-e').attachShadow({mode:'open'}).innerHTML="
                        "'<div role=alert>Email is required</div>'</script>",
}


@pytest.mark.parametrize("name", list(HIDDEN))
def test_an_alert_nobody_can_see_is_not_part_of_the_state(page, name):
    assert show(page, HIDDEN[name])[0] == []


@pytest.mark.parametrize("name", list(SEEN))
def test_an_alert_that_can_be_seen_still_counts(page, name):
    assert show(page, SEEN[name])[0] == ["alert:Email is required"]


def test_a_rejected_submit_still_fingerprints_differently(page):
    body = FORM.format("document.getElementById('box').innerHTML = '<div role=alert>Email is required</div>'", "", "")
    before = show(page, body + ANNOUNCER)
    page.click("button")
    after = read(page)
    assert before[0] == [] and after[0] == ["alert:Email is required"] and before[1] != after[1]


def test_an_invalid_field_counts_with_no_visibility_asked(page):
    plain = show(page, '<input name="email" style="opacity:0"><button>Go</button>')
    marked = show(page, '<input name="email" aria-invalid="true" style="opacity:0"><button>Go</button>')
    assert marked[0] == ["invalid-field:email"] and plain[1] != marked[1]


APPEAR = {                                   # the delayed ones are still invisible long after the next frames
    "a wrapper fading in late": ("opacity:0;transition:opacity .1s linear .4s", "b.style.opacity = 1"),
    "fading in": ("opacity:0;transition:opacity .4s", "b.style.opacity = 1"),
    "growing from nothing": ("height:0;overflow:hidden;transition:height .4s", "b.style.height = '40px'"),
    "an animation": ("", "b.animate([{opacity: 0}, {opacity: 1}], {duration: 400})"),
    "itself fading in": ("", "const a = b.firstChild; a.style.opacity = 0; a.getBoundingClientRect(); "
                             "a.style.transition = 'opacity .4s'; a.style.opacity = 1"),
}


@pytest.mark.parametrize("name", list(APPEAR))
def test_an_alert_still_appearing_is_waited_for(page, name):
    style, grow = APPEAR[name]
    show(page, f'<div id="box" style="{style}"></div><button>Go</button>')
    text = "<div role=alert>Email is required</div>"
    page.evaluate(f"""() => {{ const b = document.getElementById('box'); b.innerHTML = '{text}';
        b.getBoundingClientRect(); {grow}; }}""")
    assert read(page)[0] == ["alert:Email is required"]


def test_an_animation_that_never_ends_does_not_hold_the_read(page):
    body = ('<style>@keyframes blink { 50% { opacity: .5 } }</style>'
            + alert("animation: blink 1s infinite"))
    page.set_content(body)
    took = page.evaluate("() => performance.now()")
    assert read(page)[0] == ["alert:Email is required"]
    assert page.evaluate("() => performance.now()") - took < 1200
