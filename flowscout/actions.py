"""Element discovery, locator resolution, and form-filling.

Kept separate from crawler.py so the "how do we interact with a page"
concerns are isolated from the "how do we walk the graph" concerns.
"""
from __future__ import annotations

import json
import re
import time
from typing import NamedTuple
from types import SimpleNamespace
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from .defaults import ACTION_TIMEOUT_MS, API_WAIT_MS, STABLE_QUIET_MS
from .api_calls import ApiCallRecorder, normalize_api_path
from . import urlscrub
from .fingerprint import normalize_signature
from .models import ElementCandidate, Risk
from .network_guard import guard_of
from .personas import NoCredentials
from .step_effect import Effect, SubmitWatch
from .risk import _MUTATING_KEYWORDS, classify
from .trace_propagation import HopWatcher

# ONE source for "which container is this element's form", used by element discovery (the `inForm` flag)
# and at action time (which fields to fill before a click). Two copies once drifted apart in intent.
#
# A <form> element is the form, unless it is really the whole page (ASP.NET WebForms wraps everything in one):
# a form that contains page chrome (header/nav/footer or their ARIA roles) is not a form to fill.
# Without a real form, modern JS apps build "forms" as plain containers (a <div> around the fields with a
# type="button" submit), so the closest ancestor that holds a real input/select/textarea (at most 200
# descendants) counts, with two limits learned from live pages (saucedemo: 175 of 439 recorded steps, the
# OpenTelemetry demo: every header/body control, silently picked a value in the page's one <select> before
# clicking):
#   1. the climb stops at page chrome: a container that is, or contains, a header/nav/footer is a page
#      region, not a form;
#   2. only a button-like control can submit such a container (button, input submit/button/image,
#      role=button); a link next to a select is a link;
#   3. inside page chrome a container holding only a <select> (a language/currency switch) is not a form:
#      it needs a text field too (a search box).
_CLOSEST_FORM_LIKE_FN_JS = r"""
    const LANDMARKS = 'header, nav, footer, [role=banner], [role=navigation], [role=contentinfo]';
    const TEXT_FIELDS = 'textarea, input:not([type=hidden]):not([type=submit]):not([type=button]):not([type=image]):not([type=checkbox]):not([type=radio])';
    const landmarkMemo = new WeakMap();
    function isPageChrome(n) {
        if (n.matches(LANDMARKS)) return true;
        if (!landmarkMemo.has(n)) landmarkMemo.set(n, !!n.querySelector(LANDMARKS));
        return landmarkMemo.get(n);
    }
    function canSubmitLooseForm(el) {
        const tag = el.tagName.toLowerCase();
        if (tag === 'button') return true;
        if (tag === 'input') return ['submit', 'button', 'image'].includes((el.type || '').toLowerCase());
        return el.getAttribute('role') === 'button';
    }
    function closestFormLike(el) {
        const real = el.closest('form');
        if (real && !isPageChrome(real)) return real;
        const inChrome = !!el.closest(LANDMARKS);
        let n = el.parentElement;
        while (n && n !== document.body) {
            if (isPageChrome(n)) return null;
            if (n.querySelector('input, select, textarea') && n.querySelectorAll('*').length <= 200) {
                if (!canSubmitLooseForm(el)) return null;
                // inside the page's header/menu a lone <select> is a language/currency switch, not a form
                if (inChrome && !n.querySelector(TEXT_FIELDS)) return null;
                return n;
            }
            n = n.parentElement;
        }
        return null;
    }
    // What kind of form the control belongs to, for the structural guard (never a word of any language):
    // '' not in a form; 'get' a real <form> that SAYS method="get" (the only safe one); 'post' any other real <form>
    // (no method at all included: such a form is as often sent by a script); 'loose' a sender whose endpoint is not
    // knowable here: a container the page built itself, or a type="button" in a real form with no submit control;
    // 'choices' such a container that asks only to choose (a wizard's step): not withheld, the guard stays on.
    function formMethodOf(el, form) {
        return (el.getAttribute('formmethod') || form.getAttribute('method') || '').toLowerCase();
    }
    // Whether the block around a formless sender asks for anything to be written or attached: the container and every
    // ancestor below the page's chrome (at most 200 elements), since a contact form's button may stand beside its
    // fields' wrapper, not inside it.
    function takesWriting(f) {
        for (let n = f; n && n !== document.body && !isPageChrome(n) && n.querySelectorAll('*').length <= 200;
             n = n.parentElement) {
            if (n.querySelector(TEXT_FIELDS + ', [contenteditable=""], [contenteditable=true]')) return true;
        }
        return false;
    }
    // Whether every field beside a formless sender is empty: nothing written, no file chosen, and no password or
    // payment field at all. A block too large to look through is not called empty.
    function quietBeside(el) {
        const f = closestFormLike(el);
        if (!f || f.querySelectorAll('*').length > 200) return false;
        for (let n = f; n && n !== document.body && !isPageChrome(n) && n.querySelectorAll('*').length <= 200;
             n = n.parentElement) {
            for (const x of n.querySelectorAll('input, textarea, select, [contenteditable=""], [contenteditable=true]')) {
                const type = (x.getAttribute('type') || '').toLowerCase();
                const named = [x.name, x.id, x.getAttribute('aria-label'), x.getAttribute('placeholder')].join(' ');
                if (type === 'password' || /^cc-/.test(x.getAttribute('autocomplete') || '')
                        || /card|cvv|cvc|iban|payment/i.test(named)) return false;
                if (type === 'file') { if (x.files.length) return false; continue; }
                if (['checkbox', 'radio', 'button', 'submit', 'reset', 'hidden', 'image', 'range', 'color'].includes(type)
                        || x.tagName === 'SELECT') continue;
                const written = x.tagName === 'INPUT' || x.tagName === 'TEXTAREA' ? x.value : x.textContent;
                if ((written || '').trim()) return false;
            }
        }
        return true;
    }
    function formKindOf(el) {
        const f = closestFormLike(el);
        if (!f) return '';
        if (f.tagName !== 'FORM') return takesWriting(f) ? 'loose' : 'choices';
        if (formMethodOf(el, f) === 'get') return 'get';
        const isButton = (el.getAttribute('type') || '').toLowerCase() === 'button';
        const hasSubmit = f.querySelector(
            'button:not([type=button]):not([type=reset]), input[type=submit], input[type=image]');
        return isButton && !hasSubmit ? 'loose' : 'post';
    }
    // Where a real form sends to, as the allow-list would name it: a method (capitals) and its action as an absolute
    // URL (the page's own URL when it has none). A form with no method (or an unknown one) is taken as POST, what its
    // script most likely sends. '' for a dialog form and for anything not a real form. The query string is dropped
    // here: a path is all the guard compares.
    function formTargetOf(el) {
        const f = closestFormLike(el);
        if (!f || f.tagName !== 'FORM') return '';
        const said = formMethodOf(el, f);
        if (said === 'dialog') return '';
        const method = ['get', 'put', 'patch', 'delete'].includes(said) ? said : 'post';
        try {
            const action = el.getAttribute('formaction') || f.getAttribute('action') || location.href;
            const u = new URL(action, location.href);
            return method.toUpperCase() + ' ' + u.origin + u.pathname;
        } catch (e) { return ''; }
    }
"""

# Whether a sighted user can see an alert or a live region: the fingerprint counts only those, and a replay
# (paths.py) reports only those as messages. One source for both.
SEEN_FN_JS = r"""
    function up(el) { return el.parentElement || (el.getRootNode && el.getRootNode().host) || null; }
    function clippedAway(st) {
        const rect = /^rect\(([^)]*)\)$/.exec(st.clip || '');
        if (rect) {
            const [t, r, b, l] = rect[1].split(/[ ,]+/).map(parseFloat);
            if (r - l <= 1 || b - t <= 1) return true;
        }
        return /^(inset\((50|[6-9]\d|100)%|circle\(0(px|%)?[ )])/.test(st.clipPath || '');
    }
    function seen(alert) {
        try {
            const own = getComputedStyle(alert);
            if (own.visibility !== 'visible') return false;
            if (own.display !== 'contents' && !alert.checkVisibility()) return false;     // also a closed <details>
            let fixed = false, escaping = false, outOfFlow = false;
            for (let el = alert; el && el !== document.body && el !== document.documentElement; el = up(el)) {
                const st = getComputedStyle(el);
                if (st.display === 'none' || st.opacity === '0' || clippedAway(st)) return false;
                if (escaping && st.position !== 'static') escaping = false;      // the containing block is reached
                if (!fixed && !escaping && st.display !== 'contents' && st.overflow !== 'visible') {
                    const box = el.getBoundingClientRect();
                    if (box.width <= 1 || box.height <= 1) return false;
                }
                fixed = fixed || st.position === 'fixed';
                escaping = escaping || st.position === 'absolute';
                outOfFlow = outOfFlow || st.position === 'fixed' || st.position === 'absolute';
            }
            const box = alert.getBoundingClientRect();
            return !(outOfFlow && (box.right + window.scrollX <= 0 || box.bottom + window.scrollY <= 0));
        } catch (e) { return true; }
    }
"""

# Where an element sits, in the page's own words: the landmark around it, the nearest heading above it inside that
# landmark, and the operator's regions it is in. One source for discovery (every listed control) and for the press
# itself (the element actually pressed). A description only: nothing in a signature, fingerprint or identity reads it.
_PLACE_FN_JS = r"""
    const PLACE_HEADINGS = 'h1, h2, h3, h4, h5, h6, [role=heading]';
    const PLACE_LANDMARKS = {HEADER: 'header', NAV: 'nav', MAIN: 'main', ASIDE: 'aside', FOOTER: 'footer'};
    const PLACE_ROLES = {banner: 'header', navigation: 'nav', main: 'main', complementary: 'aside',
                         contentinfo: 'footer', search: 'search'};
    const placeUp = n => n.parentElement || (n.getRootNode && n.getRootNode().host) || null;
    const placeText = s => ((s || '').split(/\n+/).map(x => x.replace(/\s+/g, ' ').trim()).find(x => x) || '').slice(0, 80);
    const placeShown = n => n.getClientRects().length > 0 && getComputedStyle(n).visibility !== 'hidden';
    function placeRegionOf(n, list) {
        for (let e = n; e; e = placeUp(e)) {
            const hit = list.find(s => s && e.matches(s));
            if (hit) return hit;
        }
        return null;
    }
    function placeLandmark(n) {
        const role = (n.getAttribute('role') || '').trim().split(/\s+/)[0];
        const by = (n.getAttribute('aria-labelledby') || '').split(/\s+/).map(i => i && document.getElementById(i))
            .find(x => x);
        const name = placeText(n.getAttribute('aria-label') || (by ? by.textContent : ''));
        const kind = PLACE_ROLES[role] || PLACE_LANDMARKS[n.tagName]
            || ((role === 'region' || n.tagName === 'SECTION' || n.tagName === 'FORM') && name ? 'region' : '');
        return kind ? {kind, name} : null;
    }
    // The heading a sibling stands for: itself, or the only heading of a block that is not one more of the same
    // (a previous card's title is that card's, not the next one's) and not a section of its own.
    function placeHeadingOf(sib, like) {
        if (sib.matches(PLACE_HEADINGS)) return placeShown(sib) ? sib : null;
        if (sib.tagName === like.tagName && sib.className === like.className) return null;
        if (placeLandmark(sib) || sib.tagName === 'SECTION' || sib.tagName === 'ARTICLE') return null;
        const inside = Array.from(sib.querySelectorAll(PLACE_HEADINGS)).filter(placeShown);
        return inside.length === 1 ? inside[0] : null;
    }
    function placeOf(el, dataSel, noClickSel) {
        const out = {};
        const regions = [...new Set([...dataSel, ...noClickSel].filter(s => s && el.closest(s)))];
        if (regions.length) out.region = regions;
        let heading = null;
        for (let n = el; n && n !== document.body && n !== document.documentElement; n = placeUp(n)) {
            const mark = n !== el && placeLandmark(n);
            if (!heading) {
                for (let s = n.previousElementSibling; s && !heading; s = s.previousElementSibling) {
                    heading = placeHeadingOf(s, n);
                }
            }
            if (mark) {
                const hidden = mark.name && placeRegionOf(n, dataSel);
                out.landmark = mark.name && !hidden ? mark.kind + ': ' + mark.name : mark.kind;
                break;                       // a heading outside the element's landmark names something else
            }
        }
        if (heading) {
            const data = placeRegionOf(heading, dataSel);
            if (data) out.heading_region = data;          // the region, never its changing content
            else if (placeText(heading.innerText)) out.heading = placeText(heading.innerText);
        }
        return out;
    }
"""

_PLACE_ONE_JS = r"""
(el, regions) => {
    /*__PLACE__*/
    const valid = list => (list || []).filter(s => { try { document.querySelector(s); return true; } catch (e) { return false; } });
    return placeOf(el, valid(regions.data), valid(regions.noClick));
}
""".replace("/*__PLACE__*/", _PLACE_FN_JS)

_DISCOVER_JS = r"""
(regions) => {
    // The operator's own regions (config: data_regions / no_click_regions, see regions.py): an element inside one
    // carries the indexes of the selectors it is inside. A selector that is not valid CSS is skipped here and said
    // so in regionStats.
    function validSelectors(list) {
        return (list || []).map(s => { try { document.querySelector(s); return s; } catch (e) { return null; } });
    }
    const dataSel = validSelectors((regions || {}).data), noClickSel = validSelectors((regions || {}).noClick);
    // locales.py: the CSS selector of each locale's switcher ('' = none); an element inside one carries its index.
    const switchSel = validSelectors((regions || {}).switch);
    /*__PLACE__*/
    function regionFlags(n) {
        const out = {place: placeOf(n, dataSel.filter(s => s), noClickSel.filter(s => s))};
        const inside = list => list.map((s, i) => (s && n.closest(s)) ? i : -1).filter(i => i >= 0);
        const d = inside(dataSel), c = inside(noClickSel), w = inside(switchSel);
        if (d.length) out.dataRegion = d;
        if (c.length) out.noClick = c;
        if (w.length) out.switchSel = w;
        return out;
    }
    // A control that submits its <form>, by its effective type: a <button> with no type attribute does.
    function submitFlag(e) {
        return e.form && (e.type === 'submit' || e.type === 'image') ? {submits: true} : {};
    }
    function regionStat(s) {
        return s ? {matched: document.querySelectorAll(s).length} : {matched: 0, invalid: true};
    }
    // Recurses into every OPEN shadow root under `root` (a document or
    // shadow root itself), collecting every element matching `selector`
    // at any depth -- plain document.querySelectorAll cannot see past a
    // shadow boundary at all (verified live: a button rendered inside
    // an open shadow root scored ZERO matches via querySelectorAll,
    // even though Playwright's OWN locator engine finds and clicks it
    // just fine -- CSS/text locators pierce open shadow DOM
    // automatically, so replay was never the problem here, only
    // discovery was). A CLOSED shadow root (`el.shadowRoot` returns
    // null) is structurally unreachable by ANY method, including
    // Playwright's own -- not something this can work around.
    function queryAllDeep(root, selector) {
        const found = Array.from(root.querySelectorAll(selector));
        for (const el of root.querySelectorAll('*')) {
            if (el.shadowRoot) found.push(...queryAllDeep(el.shadowRoot, selector));
        }
        return found;
    }

    // document.elementFromPoint() does NOT pierce an open shadow root
    // on its own -- verified live, not assumed: it stops at the shadow
    // HOST (the element hosting the shadow tree), not the actual
    // element rendered inside it. Every shadow-DOM candidate this
    // queryAllDeep() above finds would otherwise register as
    // "occluded by its own host" and never get clicked -- a real,
    // blocking bug for this whole feature, found by testing end to
    // end rather than assuming the occlusion check would just work.
    // ShadowRoot has its OWN elementFromPoint() that resolves within
    // that specific tree -- recursing through it reaches the true
    // topmost element a real click would actually hit, however many
    // shadow roots deep.
    function deepElementFromPoint(x, y) {
        let el = document.elementFromPoint(x, y);
        while (el && el.shadowRoot) {
            const inner = el.shadowRoot.elementFromPoint(x, y);
            if (!inner || inner === el) break;
            el = inner;
        }
        return el;
    }

    // Plain 'a' (not 'a[href]'): some real, functional links are JS-driven
    // with no href at all -- e.g. saucedemo's cart icon is
    // <a data-test="shopping-cart-link" class="shopping_cart_link"> with
    // no href attribute. Requiring href silently made it (and anything
    // built the same way) invisible to discovery from the very first run.
    const sel = 'a, button, input[type=submit], input[type=button], [role="button"]';
    const nodes = queryAllDeep(document, sel);
    const vw = window.innerWidth || document.documentElement.clientWidth;
    const vh = window.innerHeight || document.documentElement.clientHeight;
    const isRelatedToCandidate = (el) => nodes.some(c => el === c || el.contains(c) || c.contains(el));

    // Text capture, shared by every element-gathering pass below.
    // Deliberately takes only the FIRST block (split on raw newlines,
    // before any whitespace collapsing) -- found necessary on a real
    // replay failure, not assumed: a multi-block element's full
    // innerText (e.g. a card's heading + description, "Option A\n\n
    // Sample description text...") reads naturally to a human, but
    // Playwright's own get_by_text() matches against textContent, which
    // has NO whitespace between adjacent block children at all --
    // "Option A" and "Sample description text..." concatenate directly with
    // no separator, so neither an exact NOR a substring match against
    // the (space-joined) full text ever succeeds, at any truncation
    // length. Confirmed live: every attempt to click Site B's wizard
    // cards via their full combined text timed out; the same locator
    // built from just the first line ("Option A") resolves to exactly
    // one element and the click correctly bubbles to the card's own
    // handler. Bonus: this also produces a cleaner label than the old
    // "Option A Sample description text that keeps going for a whi"
    // (silently truncated mid-word at 60 chars) ever did.
    function firstBlockText(raw) {
        const first = (raw || '').split(/\n+/)[0] || '';
        return first.replace(/\s+/g, ' ').trim().slice(0, 60);
    }

    // The same first block, NOT cut at 60 characters, but only when the label above WAS cut (otherwise ''): what
    // replay must look for. get_by_text(label, exact=True) can never match an element whose text is longer than
    // the label (found on an FAQ accordion: questions of 61, 70 and 103 characters failed on every replay).
    function fullFirstBlockText(raw) {
        const first = ((raw || '').split(/\n+/)[0] || '').replace(/\s+/g, ' ').trim();
        return first.length > 60 ? first.slice(0, 300) : '';
    }

    // Full, untruncated diagnostic text for a validation-error message --
    // deliberately NOT firstBlockText() above, which is locator-safe-short
    // (60 chars, first line only) by design for BUTTON/LINK LABELS, not
    // error text. Found directly from a live question: a real, otherwise-
    // correct detection ("alert:Epic sadface: Username and password do
    // not match any user in") was silently cut off mid-sentence by
    // reusing firstBlockText here, hiding exactly the diagnostic detail a
    // QA engineer needs to actually read (the real saucedemo message
    // continues "...in this service."). Capped at 500 chars, not
    // unbounded, only to guard against a pathological role="alert"
    // region that isn't really a short message at all -- no real,
    // human-written validation message gets anywhere close to that.
    function fullErrorText(raw) {
        return (raw || '').replace(/\s+/g, ' ').trim().slice(0, 500);
    }

    // What a replay needs to find an element it can only know by its text (see _locate_by_text): the role it
    // announces, and, when other elements of the same tag hold the same text, which one of them this is.
    function replayRole(n) {
        const explicit = (n.getAttribute('role') || '').trim().split(/\s+/)[0];
        if (explicit) return explicit === 'presentation' || explicit === 'none' ? '' : explicit;
        const tag = n.tagName.toLowerCase();
        if (tag === 'button') return 'button';
        if (tag === 'a') return n.hasAttribute('href') ? 'link' : '';
        if (tag === 'input') return ['button', 'submit', 'reset', 'image'].includes(n.type) ? 'button' : '';
        return '';
    }

    const spaced = s => (s || '').replace(/\s+/g, ' ').trim();
    let textHolders = null;      // text -> the innermost elements holding exactly it, built on first use
    function textIndex(n, text) {
        if (!text) return 0;
        if (!textHolders) {
            textHolders = new Map();
            const held = e => e.tagName === 'INPUT' ? spaced(e.value) : spaced(e.textContent);
            for (const e of queryAllDeep(document, '*')) {
                const t = held(e);
                if (!t || t.length > 300 || Array.from(e.children).some(c => held(c) === t)) continue;
                if (!textHolders.has(t)) textHolders.set(t, []);
                textHolders.get(t).push(e);
            }
        }
        const same = [];
        for (const e of textHolders.get(spaced(text)) || []) {
            const owner = e.closest(n.localName);
            if (owner && !same.includes(owner) && owner.getClientRects().length
                    && getComputedStyle(owner).visibility === 'visible') same.push(owner);
        }
        return Math.max(same.indexOf(n), 0);
    }

    /*__CLOSEST_FORM_LIKE__*/

    // Real-world motivation: a live user question about a bank FAQ page
    // where a topic link had no matching anchor and silently "led to
    // itself" -- fingerprint.py always strips fragments, so a dangling
    // in-page anchor and a working one look identical to the crawler.
    // This checks an objective, present-tense fact (does an element with
    // this id/name exist in the DOM right now), not the link's intent --
    // consistent with the project's own rule of observing, never guessing
    // at correctness. Deliberately skips a literal href="#" (no fragment
    // at all): that's a ubiquitous, legitimate idiom for a JS-driven
    // button, not a broken link, and flagging it would be pure noise.
    function anchorTargetMissing(href) {
        if (!href) return false;
        let u;
        try { u = new URL(href, location.href); } catch (e) { return false; }
        const frag = u.hash ? u.hash.slice(1) : '';
        if (!frag) return false;
        // A fragment on a DIFFERENT document (different origin/path/query)
        // targets that OTHER page's DOM, which isn't available to check
        // from here -- only claim "missing" about this document's own DOM.
        const samePage = u.origin === location.origin && u.pathname === location.pathname
            && u.search === location.search;
        if (!samePage) return false;
        return !document.getElementById(frag) && document.getElementsByName(frag).length === 0;
    }

    function isFixedPositioned(el) {
        // react-burger-menu-style off-canvas panels are position:fixed and
        // slide past the viewport edge while "closed". That's the pattern
        // the viewport check below exists to catch.
        let n = el;
        while (n && n !== document.body && n !== document.documentElement) {
            if (getComputedStyle(n).position === 'fixed') return true;
            n = n.parentElement;
        }
        return false;
    }

    // A full-page fixed overlay (a modal/dialog backdrop) blocks
    // EVERYTHING outside itself, regardless of on/off-screen status --
    // found live on a real production crawl: a "Sign In" click opened
    // an "Account Access" modal, and a background link far below the
    // fold got promoted as a normal candidate anyway, because the
    // per-candidate occlusion check just below only ever runs for
    // on-screen elements (elementFromPoint can't assess a point
    // outside the current viewport) -- it assumes scrolling to an
    // off-screen element will make it reachable, which is exactly
    // wrong for a FIXED overlay: it stays pinned over the viewport at
    // any scroll position, so scrolling never uncovers what's behind
    // it. Every later replay of that "candidate" failed the exact same
    // way, indistinguishable from ordinary slowness until inspected
    // directly (a screenshot showing the modal, taken mid-investigation).
    function findBlockingOverlay() {
        for (const el of document.querySelectorAll('body *')) {
            const style = getComputedStyle(el);
            if (style.position !== 'fixed' || style.display === 'none' || style.visibility === 'hidden') continue;
            const r = el.getBoundingClientRect();
            if (r.width >= vw * 0.9 && r.height >= vh * 0.9) return el;
        }
        return null;
    }
    const blockingOverlay = findBlockingOverlay();

    // Whether something else is drawn over `n` at the centre of its
    // visible part. null: no part of it is on screen, so nothing can be
    // told from here.
    function coverAt(n) {
        const r = n.getBoundingClientRect();
        if (!(r.bottom > 0 && r.top < vh && r.right > 0 && r.left < vw)) return null;
        const left = Math.max(r.left, 0), right = Math.min(r.right, vw);
        const top = Math.max(r.top, 0), bottom = Math.min(r.bottom, vh);
        const atPoint = deepElementFromPoint((left + right) / 2, (top + bottom) / 2);
        return {covered: !atPoint || !(n.contains(atPoint) || atPoint.contains(n)), atPoint};
    }
    // The same with `n` scrolled to the middle of the screen (and of any
    // scrolling box around it), every scroll position put back afterwards.
    // All in one task, so the page never paints or observes the move.
    function coverAtCentre(n) {
        const saved = [];     // the ancestors include <html> / <body>: the window's own scroll
        for (let e = n; e; e = e.parentNode || e.host) {
            if (e.nodeType === 1) saved.push([e, e.scrollLeft, e.scrollTop]);
        }
        n.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});
        const found = coverAt(n);
        for (const [e, left, top] of saved) {
            if (e.scrollLeft !== left || e.scrollTop !== top) e.scrollTo({left, top, behavior: 'instant'});
        }
        return found;
    }

    // Outside the overlay is not the same as behind it: component libraries put the backdrop BESIDE the dialog, so the
    // dialog's own buttons are outside it and above it. Behind is what is not on top at its own point. A part of a
    // fixed window (or of a role=dialog) that is scrolled out of sight is brought into view first; anything else off
    // screen stays behind. With one dialog over another only the upper one is on top.
    function isBehindOverlay(n) {
        if (!blockingOverlay || blockingOverlay.contains(n)) return false;
        let cover = coverAt(n);
        if ((!cover || cover.covered) && (n.closest('[role=dialog],[role=alertdialog],dialog') || isFixedPositioned(n))) {
            cover = coverAtCentre(n) || cover;
        }
        // a styled radio or checkbox is drawn by its own <label>, which is what is on top
        if (cover && cover.covered && n.labels && [...n.labels].some(l => l.contains(cover.atPoint))) return false;
        return !cover || cover.covered;
    }
    // an SVG element's className is an object, not text
    const classOf = e => (e.getAttribute('class') || e.tagName || '').slice(0, 60);

    // The frame of the page, the part every page repeats: told by structure, never by words.
    const FRAME = 'header, nav, footer, [role=banner], [role=navigation], [role=contentinfo]';
    const inFrame = n => n.closest(FRAME) ? {frame: true} : {};
    // What can take the hold of a word off a control (risk.classify, `word_alone`): it opens a text of its own, or it
    // is one of three or more buttons side by side; and whether ARIA says which of those is picked.
    const BUTTONS = 'button, [role=button], input[type=button]';
    function wordMarks(n) {
        const marks = {};
        if (n.hasAttribute('aria-expanded') || n.closest('summary, h1, h2, h3, h4, h5, h6, [role=heading]'))
            marks.opensText = true;
        let box = n.parentElement;
        if (box && box.tagName === 'LI') box = box.parentElement;
        if (!box) return marks;
        const beside = Array.from(box.children).map(c => c.tagName === 'LI' ? c.firstElementChild : c).filter(Boolean);
        const alike = n.matches(BUTTONS) ? beside.filter(c => c.matches(BUTTONS))
            : beside.filter(c => c.tagName === n.tagName && c.getAttribute('class') === n.getAttribute('class'));
        if (alike.length >= 3) {
            marks.optionOf = alike.length;
            if (['aria-pressed', 'aria-checked', 'aria-selected'].some(a => n.hasAttribute(a))) marks.picks = true;
        }
        return marks;
    }
    // A tab is read once, as one choice of its tab list (below), not as a button as well. A tab that is a link to
    // an address stays a link.
    const isTabLink = n => n.tagName === 'A' && !(n.getAttribute('href') || '#').startsWith('#');
    const readAsTab = n => n.getAttribute('role') === 'tab' && n.tagName !== 'INPUT' && !isTabLink(n)
        && isUsableInput(n) && !!(firstBlockText(n.innerText || '') || n.getAttribute('aria-label')
                                  || n.getAttribute('title') || n.id || n.getAttribute('data-testid'));

    const candidates = nodes.filter(n => {
        const r = n.getBoundingClientRect();
        const style = getComputedStyle(n);
        if (r.width <= 0 || r.height <= 0 || style.visibility === 'hidden'
            || style.display === 'none' || n.disabled || readAsTab(n)) {
            return false;
        }
        // Only a fixed-positioned element being outside the current
        // viewport actually means "hidden by design" (off-canvas). Normal
        // document-flow content below/above the fold has a large/negative
        // top for the boring reason that the page hasn't scrolled there --
        // Playwright scrolls to it automatically before clicking. Applying
        // the same viewport check to everything silently hid an entire
        // page's worth of below-the-fold content (including a wizard's own
        // "Next" button on a real site) on any page taller than one screen.
        if (isFixedPositioned(n)) {
            const onScreen = r.bottom > 0 && r.top < vh && r.right > 0 && r.left < vw;
            if (!onScreen) return false;
        }
        return true;
    }).map(n => {
        const r = n.getBoundingClientRect();
        // Occlusion check: an element can be on-screen, correctly sized and
        // still unclickable because something else (an open menu panel, a
        // modal backdrop) is stacked on top of it at its own coordinates --
        // e.g. saucedemo's hamburger button stays visible after the side
        // menu opens, but the menu panel now covers it. This decides only
        // whether it is CLICKED: a covered control is still part of the
        // state's fingerprint. Uncovered where it stands, or else scrolled
        // to the middle (a sticky header over it, or a part of a scrolling
        // box out of view, is no obstacle to a click) -- so the answer does
        // not follow where the page happens to be scrolled.
        const behindOverlay = isBehindOverlay(n);
        let cover = coverAt(n);
        if (!behindOverlay && (!cover || cover.covered)) cover = coverAtCentre(n) || cover;
        const atPoint = cover ? cover.atPoint : null;
        // Behind a full-page overlay nothing is reachable at any position
        // -- see findBlockingOverlay's own comment.
        const occluded = behindOverlay || !!(cover && cover.covered);
        // One of several links (or tabs) side by side: a menu or a tab bar.
        let box = n.parentElement;
        if (box && box.tagName === 'LI') box = box.parentElement;
        const linkGroup = (n.tagName === 'A' || n.getAttribute('role') === 'tab') && !!box
            && box.querySelectorAll(':scope > a, :scope > li > a, :scope > [role=tab]').length >= 2;
        // Extra signals for classifying *what kind* of menu a toggle opens
        // (hamburger / sidebar / dropdown / ...), since a lot of UI
        // libraries encode that in the id/class rather than ARIA. Where a
        // library IS accessible, aria-controls lets us peek at the panel
        // it actually opens, which is a stronger signal than the button's
        // own naming.
        const ariaControls = n.getAttribute('aria-controls') || '';
        let controlledTag = '', controlledClass = '';
        if (ariaControls) {
            const controlled = document.getElementById(ariaControls);
            if (controlled) {
                controlledTag = controlled.tagName.toLowerCase();
                controlledClass = (controlled.className || '').toString();
            }
        }
        // One ordered list decides both the text and where it came from, so
        // the two can never disagree.
        const pickedText = [
            ['text', n.innerText], ['text', n.value], ['aria-label', n.getAttribute('aria-label')],
            ['title', n.getAttribute('title')], ['alt', (n.querySelector('img[alt]') || {}).alt],
        ].find(([, v]) => v) || ['text', ''];
        return {
            ...regionFlags(n),
            ...inFrame(n),
            ...wordMarks(n),
            preselected: pickedOnRead(n),
            tag: n.tagName.toLowerCase(),
            dataTest: n.getAttribute('data-test') || n.getAttribute('data-testid') || '',
            id: n.id || '',
            href: n.getAttribute('href') || '',
            anchorTargetMissing: anchorTargetMissing(n.getAttribute('href') || ''),
            // Icon-only elements (a logo link, an icon button) often carry
            // no text of their own -- the accessible name lives on a child
            // <img alt="..."> instead (e.g. a logo <a> wrapping <img
            // alt="ACME">), or on a title attribute. Without this, the
            // label falls all the way through to the bare tag name ("a"),
            // which tells a reader nothing about what was actually clicked.
            text: firstBlockText(pickedText[1]),
            // Where that text came from, and its full value. Only text the
            // page itself shows can be found by text on replay; the others
            // need their own lookup (see build_locator), which must use
            // the untruncated value the page actually carries.
            textSource: pickedText[0],
            role: replayRole(n),
            textIndex: pickedText[0] === 'text' ? textIndex(n, fullFirstBlockText(pickedText[1]) || firstBlockText(pickedText[1])) : 0,
            textSourceValue: pickedText[0] === 'text' ? fullFirstBlockText(pickedText[1]) : String(pickedText[1]).slice(0, 300),
            type: (n.getAttribute('type') || '').toLowerCase(),
            ...submitFlag(n),
            inForm: !!closestFormLike(n), formKind: formKindOf(n), formTarget: formTargetOf(n),
            ...(formKindOf(n) === 'loose' ? {quiet: quietBeside(n)} : {}),
            ...(linkGroup ? {linkGroup: true} : {}),
            occluded: occluded,
            behindOverlay: behindOverlay,
            occludedBy: occluded
                ? (atPoint ? classOf(atPoint)
                            : (blockingOverlay ? 'a full-page overlay/modal (' + blockingOverlay.tagName + ')' : ''))
                : '',
            className: (n.className || '').toString().slice(0, 120),
            ariaLabel: n.getAttribute('aria-label') || '',
            ariaHasPopup: n.getAttribute('aria-haspopup') || '',
            ariaExpandedSet: n.hasAttribute('aria-expanded'),
            ariaControls: ariaControls,
            controlledTag: controlledTag,
            controlledClass: controlledClass,
        };
    });

    // Div-as-button detection (Aug 2026 rewrite): a page can have real,
    // functional controls built as a <div onClick> instead of a
    // <button>/<a> (React/Tailwind apps do this constantly -- Site B's
    // entire setup wizard, all 15 selectable cards across 4 steps, is
    // built this way with zero ARIA signal). The old version of this pass
    // only *counted* such elements via a cursor:pointer/role/tabindex
    // guess and never clicked them, because a guess isn't safe to click.
    // It's been replaced with ground truth: gather every visible element
    // NOT already part of a formal candidate, hand it to Python, which
    // asks the browser via CDP (DOMDebugger.getEventListeners) whether it
    // actually has a click handler -- a fact, not a style-based guess, and
    // works regardless of framework or how the element happens to be
    // styled. Verified elements get promoted into real candidates.
    //
    // This pass only GATHERS the pool and stashes live references for the
    // CDP follow-up (see actions.py's _verify_pool) -- nothing here decides
    // what's real.
    // Whether the page shows this control as already picked: what ARIA says of its group, else the one member of
    // three or more that is marked apart from all the others. null: it cannot be told.
    function pickedOnRead(el) {
        const group = el.parentElement ? [...el.parentElement.children].filter(x => x.tagName === el.tagName) : [el];
        const on = x => ['aria-checked', 'aria-pressed', 'aria-selected'].some(a => x.getAttribute(a) === 'true');
        if (group.some(on)) return on(el);
        const marks = group.map(x => x.getAttribute('class') || '');
        const kinds = [...new Set(marks)];
        if (kinds.length !== 2) return null;
        const alone = kinds.filter(k => marks.filter(m => m === k).length === 1);
        return alone.length === 1 ? (el.getAttribute('class') || '') === alone[0] : null;
    }
    const SVG_NS = 'http://www.w3.org/2000/svg';
    const SKIP_TAGS = new Set(['SCRIPT','STYLE','HEAD','META','LINK','TITLE','NOSCRIPT']);
    const poolEls = [];
    for (const el of document.querySelectorAll('body *')) {
        if (el.namespaceURI === SVG_NS) continue;
        if (SKIP_TAGS.has(el.tagName)) continue;
        if (isRelatedToCandidate(el)) continue;
        const style = getComputedStyle(el);
        const r = el.getBoundingClientRect();
        if (r.width <= 2 || r.height <= 2 || style.visibility === 'hidden' || style.display === 'none') continue;
        // Sanity cap against huge containers (a whole <nav>/<section> that
        // happens to have SOME click handler on it, e.g. event-delegation
        // roots) -- a real clickable card/button is a small, specific
        // element, not a page region. Known tradeoff: a legitimately large
        // custom card (>40 descendants) is missed by this cap; raised from
        // the old heuristic's 15 to be more permissive, not proven optimal.
        if (el.querySelectorAll('*').length > 40) continue;
        const onScreen = r.bottom > 0 && r.top < vh + 4000 && r.right > 0 && r.left < vw;
        if (!onScreen) continue;
        poolEls.push(el);
    }

    // React attaches ONE native listener per event type to its root
    // container (React 17+'s delegation model) and dispatches internally
    // to whichever component's onClick prop matches the real target --
    // so an individual div-as-button element in a React app commonly has
    // NO listener of its own to find via CDP at all, and walking its
    // ancestors for "some listener somewhere" was tried and rejected: it
    // reliably hits that root-level delegation listener for nearly any
    // element a few levels deep (confirmed false-positive on saucedemo's
    // own footer text, 3 levels below its React root) -- not a specific
    // signal, just "this page uses React". The fiber's own onClick prop,
    // read directly, says what THIS element does regardless of where the
    // underlying native listener physically lives.
    function hasReactOnClick(el) {
        for (const k of Object.keys(el)) {
            if (!/^__react(Props|EventHandlers)/.test(k)) continue;
            const v = el[k];
            if (v && typeof v === 'object' && typeof v.onClick === 'function') return true;
        }
        return false;
    }

    const DISABLED_RE = /disabled|not-allowed/i;
    const pool = poolEls.map(el => {
        const style = getComputedStyle(el);
        const cls = (el.className || '').toString();
        const ariaDisabled = el.getAttribute('aria-disabled') === 'true'
            || DISABLED_RE.test(cls) || style.pointerEvents === 'none';
        return {
            ...regionFlags(el),
            ...inFrame(el),
            ...wordMarks(el),
            preselected: pickedOnRead(el),
            role: replayRole(el),
            textIndex: textIndex(el, fullFirstBlockText(el.innerText || '') || firstBlockText(el.innerText || '')),
            tag: el.tagName.toLowerCase(),
            dataTest: el.getAttribute('data-test') || el.getAttribute('data-testid') || '',
            id: el.id || '',
            href: el.getAttribute('href') || '',
            anchorTargetMissing: anchorTargetMissing(el.getAttribute('href') || ''),
            // See firstBlockText above -- matters most here: a wizard
            // card's own text commonly spans a heading + description,
            // which is exactly the shape that broke replay.
            text: firstBlockText(el.innerText || el.getAttribute('aria-label')
                   || (el.querySelector('img[alt]') || {}).alt || el.getAttribute('title') || ''),
            textSourceValue: fullFirstBlockText(el.innerText || el.getAttribute('aria-label')
                   || (el.querySelector('img[alt]') || {}).alt || el.getAttribute('title') || ''),
            type: (el.getAttribute('type') || '').toLowerCase(),
            ...submitFlag(el),
            inForm: !!closestFormLike(el), formKind: formKindOf(el), formTarget: formTargetOf(el),
            ...(formKindOf(el) === 'loose' ? {quiet: quietBeside(el)} : {}),
            // Same full-page-overlay reasoning as the main candidates
            // above -- a div-as-button element behind an open modal is
            // just as unreachable as an <a>/<button> would be.
            occluded: isBehindOverlay(el),
            behindOverlay: isBehindOverlay(el),
            occludedBy: isBehindOverlay(el)
                ? ('a full-page overlay/modal (' + blockingOverlay.tagName + ')') : '',
            className: cls.slice(0, 120),
            ariaLabel: el.getAttribute('aria-label') || '',
            ariaHasPopup: el.getAttribute('aria-haspopup') || '',
            ariaExpandedSet: el.hasAttribute('aria-expanded'),
            ariaControls: '', controlledTag: '', controlledClass: '',
            ariaDisabled: ariaDisabled,
            // Secondary signal alongside CDP's direct-listener check
            // (see actions.py's _verify_pool) -- React-specific, but
            // React is common enough that skipping this misses real
            // controls in exactly the delegation style described above.
            reactOnClick: hasReactOnClick(el),
        };
    });
    window.__flowscout_pool = poolEls;

    // Fallback bucket, used only if the CDP verification pass in Python
    // fails outright (session error) -- so that failure degrades to the
    // previously-shipped guess instead of promoting nothing at all.
    const INTERACTIVE_ROLES = new Set([
        'link', 'menuitem', 'tab', 'option', 'checkbox', 'radio', 'switch', 'button',
    ]);
    const legacyRaw = poolEls.filter(el => {
        const style = getComputedStyle(el);
        const role = el.getAttribute('role');
        const hasTabindex = el.hasAttribute('tabindex') && el.getAttribute('tabindex') !== '-1';
        return style.cursor === 'pointer' || (role && INTERACTIVE_ROLES.has(role)) || hasTabindex;
    });
    const legacyUnclassified = legacyRaw
        .filter(el => !legacyRaw.some(other => other !== el && other.contains(el)))
        .map(el => ({
            tag: el.tagName.toLowerCase(),
            className: (el.className || '').toString().slice(0, 80),
            text: firstBlockText(el.innerText || ''),
        }));

    // Native <select>: one action per option, not one per <select> --
    // "choose Price (low to high)" and "choose Price (high to low)" are
    // different user actions, not the same click on different days. Each
    // option becomes its own candidate-shaped entry (built via
    // actions.py's _build_candidate, tag: 'select' branch), carrying the
    // select's own dataTest/id for locating plus the specific option's
    // value/text for identity -- see identity.py's mutating_signature_set
    // for why the choice itself, not just "a select happened", matters.
    const selects = [];
    const allSelects = queryAllDeep(document, 'select');
    for (const s of allSelects) {
        const r = s.getBoundingClientRect();
        const style = getComputedStyle(s);
        if (r.width <= 0 || r.height <= 0 || style.visibility === 'hidden'
            || style.display === 'none' || s.disabled) continue;
        const sameName = allSelects.filter(x => (x.getAttribute('name') || '') === (s.getAttribute('name') || ''));
        const selectOrdinal = allSelects.indexOf(s);
        // What the page calls the list, in words for a reader: its <label>s without the options inside them. Kept
        // beside `selectName` and `ariaLabel`; no key or label of a step is built from it.
        const selectLabel = spaced(Array.from(s.labels || []).map(node => {
            const copy = node.cloneNode(true);
            copy.querySelectorAll('input, select, textarea, option, [contenteditable]').forEach(x => x.remove());
            return copy.textContent;
        }).join(' ')).slice(0, 80);
        for (const opt of s.options) {
            if (opt.disabled) continue;
            selects.push({
                tag: 'select',
                dataTest: s.getAttribute('data-test') || s.getAttribute('data-testid') || '',
                id: s.id || '',
                href: '',
                text: (opt.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 60),
                type: 'select-option',
                ...submitFlag(s),
                inForm: !!closestFormLike(s), formKind: formKindOf(s), formTarget: formTargetOf(s),
                occluded: false, occludedBy: '', behindOverlay: isBehindOverlay(s),
                ...regionFlags(s),
                preselected: opt.defaultSelected || (opt.index === 0 && ![...s.options].some(o => o.defaultSelected)),
                className: (s.className || '').toString().slice(0, 120),
                ariaLabel: s.getAttribute('aria-label') || '',
                ariaHasPopup: '', ariaExpandedSet: false,
                ariaControls: '', controlledTag: '', controlledClass: '',
                selectValue: opt.value,
                // Located again by name when it has no data-test/id (a
                // currency switcher usually has neither). The name need not
                // be unique, so the position among same-named selects and
                // their count travel along: replay uses the position and
                // refuses to guess when the count has changed.
                selectName: s.getAttribute('name') || '',
                selectLabel: selectLabel,
                selectNameIndex: sameName.indexOf(s),
                selectNameCount: sameName.length,
                // The value the control already shows: choosing it again
                // changes nothing, so sampling a long list leaves it out.
                selectedOption: !!opt.selected,
                // Which <select> this option belongs to when it has no
                // data-test, id or name: groups a long list's options for
                // sampling, and finds the select again on replay.
                selectOrdinal: selectOrdinal,
                selectCount: allSelects.length,
            });
        }
    }

    // Radio/checkbox labels live on a sibling <label>, not the input
    // itself -- an <input type=radio> has no text content of its own.
    // Falls all the way to a sibling <label> anywhere in the same
    // parent as a last resort (added alongside role-checkbox/role-radio
    // support below) -- found live that a component library (Radix/
    // shadcn's Checkbox) can render a <label> next to a control with a
    // `for` attribute that doesn't even match anything (a decoy hidden
    // input has no id at all), so neither the for/id nor the
    // wrapping-label lookup above finds it, even though a human reading
    // the page would obviously associate the two.
    function inputLabelText(el) {
        if (el.id) {
            const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
            if (lbl) return firstBlockText(lbl.innerText || '');
        }
        const wrapping = el.closest('label');
        if (wrapping) return firstBlockText(wrapping.innerText || '');
        if (el.getAttribute('aria-label') || el.value) {
            return firstBlockText(el.getAttribute('aria-label') || el.value || '');
        }
        if (el.parentElement) {
            const siblingLabel = el.parentElement.querySelector('label');
            if (siblingLabel) return firstBlockText(siblingLabel.innerText || '');
        }
        return '';
    }
    function isUsableInput(el) {
        const r = el.getBoundingClientRect();
        const style = getComputedStyle(el);
        // pointerEvents check (Aug 2026): found live on a real crawl --
        // a component library (Radix/shadcn's Checkbox) renders the
        // REAL interactive control as a styled <button role="checkbox">
        // and keeps a native <input type=checkbox> alongside it purely
        // for form semantics, deliberately non-interactive
        // (pointer-events:none, opacity:0, translated off-screen).
        // Every one of the other checks here already passed for that
        // decoy (nonzero size, not display:none, not .disabled) -- only
        // pointer-events catches it. Clicking it was structurally
        // guaranteed to time out: Playwright correctly waits forever
        // for an element to become "actionable" that never can be.
        return !(r.width <= 0 || r.height <= 0 || style.visibility === 'hidden'
                 || style.display === 'none' || el.disabled || style.pointerEvents === 'none');
    }

    // Radio groups: "pick one of N" is structurally the same choice a
    // <select> represents -- one candidate per option (grouped by `name`,
    // the attribute that actually defines a radio group in HTML), each
    // is_choice, same as a select option. A radio with no `name` isn't
    // really grouped with anything; treated as a lone group of one rather
    // than dropped.
    const radios = [];
    let ungroupedSeq = 0;
    for (const el of queryAllDeep(document, 'input[type=radio]')) {
        if (!isUsableInput(el)) continue;
        const groupName = el.name || `__ungrouped_${ungroupedSeq++}`;
        radios.push({
            tag: 'radio',
            dataTest: el.getAttribute('data-test') || el.getAttribute('data-testid') || '',
            id: el.id || '',
            href: '',
            text: inputLabelText(el),
            type: 'radio-choice',
            ...submitFlag(el),
            inForm: !!closestFormLike(el), formKind: formKindOf(el), formTarget: formTargetOf(el),
            occluded: false, occludedBy: '', behindOverlay: isBehindOverlay(el),
            ...regionFlags(el),
            preselected: el.defaultChecked,
            className: (el.className || '').toString().slice(0, 120),
            ariaLabel: el.getAttribute('aria-label') || '',
            ariaHasPopup: '', ariaExpandedSet: false,
            ariaControls: '', controlledTag: '', controlledClass: '',
            radioGroup: groupName, radioValue: el.value,
        });
    }

    // Checkboxes: unlike radios, NOT mutually exclusive -- checking one
    // doesn't rule out any other, so this is one independent toggle
    // action per checkbox, not "pick one of N". Still is_choice (see
    // actions.py's _build_candidate): two flows that end up with
    // different boxes checked did genuinely different things, the same
    // reason a radio pick or a sort order has to stay distinct in
    // identity -- ticking a checkbox just isn't exclusive with its
    // siblings the way those are.
    const checkboxes = [];
    for (const el of queryAllDeep(document, 'input[type=checkbox]')) {
        if (!isUsableInput(el)) continue;
        checkboxes.push({
            tag: 'checkbox',
            dataTest: el.getAttribute('data-test') || el.getAttribute('data-testid') || '',
            id: el.id || '',
            href: '',
            text: inputLabelText(el),
            type: 'checkbox-toggle',
            ...submitFlag(el),
            inForm: !!closestFormLike(el), formKind: formKindOf(el), formTarget: formTargetOf(el),
            occluded: false, occludedBy: '', behindOverlay: isBehindOverlay(el),
            ...regionFlags(el),
            preselected: el.defaultChecked,
            className: (el.className || '').toString().slice(0, 120),
            ariaLabel: el.getAttribute('aria-label') || '',
            ariaHasPopup: '', ariaExpandedSet: false,
            ariaControls: '', controlledTag: '', controlledClass: '',
            checkboxName: el.name || el.id || '', checkboxValue: el.value || 'on',
        });
    }

    // role="checkbox"/role="radio" custom controls (Radix/shadcn/
    // Headless-UI style component libraries, extremely common in
    // current React apps): the REAL, visible, clickable element is
    // often a styled <button role="checkbox"> (or a <div role="radio">
    // inside a role="radiogroup"), not a native <input> at all -- a
    // native input, if present alongside it, exists purely for form
    // semantics and is deliberately non-interactive (see
    // isUsableInput's own pointerEvents check above, which excludes
    // exactly that decoy). `[role="checkbox"]`/`[role="radio"]` on a
    // literal <input> is skipped here -- those are already covered by
    // the native loops above, role attribute or not.
    //
    // Label resolution is JS-side best-effort only, used for THIS
    // candidate's display text and signature -- actually relocating it
    // on replay (actions.py's build_locator) asks Playwright's own
    // get_by_role(role, name=...) to compute the real accessible name
    // again, which is more reliable than reimplementing that
    // computation here. Verified live: Playwright's own accessible-name
    // resolution reached a sibling <label> with no formal
    // aria-labelledby/for wiring at all on a real Radix Checkbox
    // (that site's "Show password" toggle) -- inputLabelText's
    // sibling-<label> fallback mirrors that specifically so the label
    // captured here has a good chance of matching what get_by_role
    // will actually find.
    const roleControls = [];
    for (const el of queryAllDeep(document, '[role="checkbox"], [role="radio"]')) {
        if (el.tagName === 'INPUT') continue;
        if (!isUsableInput(el)) continue;
        const role = el.getAttribute('role');
        const checked = el.getAttribute('aria-checked') === 'true' || el.getAttribute('data-state') === 'checked';
        const name = inputLabelText(el) || el.getAttribute('title') || '';
        let group = '__ungrouped_role_checkbox';
        if (role === 'radio') {
            const groupEl = el.closest('[role="radiogroup"]');
            group = groupEl
                ? (groupEl.getAttribute('data-test') || groupEl.id || groupEl.getAttribute('aria-label') || 'radiogroup')
                : `__ungrouped_${roleControls.length}`;
        }
        roleControls.push({
            tag: role === 'radio' ? 'role-radio' : 'role-checkbox',
            dataTest: el.getAttribute('data-test') || el.getAttribute('data-testid') || '',
            id: el.id || '',
            href: '',
            text: name,
            type: role === 'radio' ? 'role-radio-choice' : 'role-checkbox-toggle',
            ...submitFlag(el),
            inForm: !!closestFormLike(el), formKind: formKindOf(el), formTarget: formTargetOf(el),
            occluded: false, occludedBy: '', behindOverlay: isBehindOverlay(el),
            ...regionFlags(el),
            preselected: checked,
            className: (el.className || '').toString().slice(0, 120),
            ariaLabel: el.getAttribute('aria-label') || '',
            ariaHasPopup: '', ariaExpandedSet: false,
            ariaControls: '', controlledTag: '', controlledClass: '',
            roleAccessibleName: name, roleChecked: checked, roleGroup: group,
        });
    }

    // role="tab" (inside a role="tablist"): structurally the same
    // "pick one of N" choice a radio group represents -- selecting a
    // tab shows its own panel and hides the others, exactly like a
    // radio option deselects its siblings. Previously invisible to
    // is_choice entirely (an ordinary, ungrouped candidate), meaning a
    // click on one tab read as an unremarkable "new state" and picking
    // a DIFFERENT tab later in the same run wasn't recognized as a
    // distinct alternative the way a radio/select pick already is (see
    // identity.py's own anchor-widening for is_choice actions).
    for (const el of queryAllDeep(document, '[role="tab"]')) {
        if (!readAsTab(el)) continue;
        const selected = el.getAttribute('aria-selected') === 'true';
        // NOT inputLabelText() -- that's built for a form control whose
        // own text is typically empty and whose real label lives on a
        // PAIRED <label> element (a checkbox/radio's usual shape). A tab
        // is the opposite: its accessible name is normally its OWN visible
        // text ("Plan A"), same as how the generic candidate loop above
        // reads a button/link's name. Caught live -- inputLabelText()
        // found nothing here and silently fell back to the data-test
        // attribute as the displayed label instead of the real tab text.
        const name = firstBlockText(el.innerText || '') || el.getAttribute('aria-label')
            || el.getAttribute('title') || '';
        const listEl = el.closest('[role="tablist"]');
        const group = listEl
            ? (listEl.getAttribute('data-test') || listEl.id || listEl.getAttribute('aria-label') || 'tablist')
            : `__ungrouped_tab_${roleControls.length}`;
        roleControls.push({
            tag: 'role-tab',
            dataTest: el.getAttribute('data-test') || el.getAttribute('data-testid') || '',
            id: el.id || '',
            href: '',
            text: name,
            type: 'role-tab-choice',
            ...submitFlag(el),
            inForm: !!closestFormLike(el), formKind: formKindOf(el), formTarget: formTargetOf(el),
            occluded: false, occludedBy: '', behindOverlay: isBehindOverlay(el),
            ...regionFlags(el),
            preselected: selected,
            className: (el.className || '').toString().slice(0, 120),
            ariaLabel: el.getAttribute('aria-label') || '',
            ariaHasPopup: '', ariaExpandedSet: false,
            ariaControls: '', controlledTag: '', controlledClass: '',
            roleAccessibleName: name, roleChecked: selected, roleGroup: group,
        });
    }

    // Validation-error visibility (Sep 2026): state_fingerprint() is
    // built from (url pattern, candidate signatures) alone -- blind to
    // page TEXT entirely. Rejecting an invalid form submission typically
    // keeps the same URL and the same field/submit-button set, so the
    // error state fingerprints IDENTICALLY to the pre-submit state and
    // the crawler read it as a plain revisit, never exploring further --
    // an entire class of negative scenarios (bad input, duplicate
    // values, required-field misses) was structurally invisible, not
    // merely deprioritized. Detected via standards-based signals only,
    // never a guessed framework-specific CSS class name:
    const validationSignals = [];
    for (const el of queryAllDeep(document, '[aria-invalid="true"]')) {
        const name = el.getAttribute('name') || el.id || el.getAttribute('aria-label')
            || el.getAttribute('placeholder') || el.tagName;
        validationSignals.push('invalid-field:' + name);
    }
    // An alert nobody can SEE carries no page state: it speaks to a screen reader (a router's announcer holds the
    // document title, a heading or nothing, depending on how and when the page was reached, which made one page two
    // states). Not seen: not rendered, visibility hidden, opacity 0, clipped to nothing, 1 px or less with its
    // overflow hidden, or wholly off the page to the left or above -- on the element or an ancestor, through shadow
    // roots. Below the fold is seen. Anything that cannot be measured counts, as before.
    /*__SEEN__*/
    for (const el of queryAllDeep(document, '[role="alert"]')) {
        const msg = seen(el) ? fullErrorText(el.innerText || el.textContent || '') : '';
        if (msg) validationSignals.push('alert:' + msg);
    }
    // :user-invalid (NOT plain :invalid) -- verified live: :invalid
    // matches an empty `required` field from the very first page load,
    // before any submit attempt ever happens, so it never actually
    // distinguishes "rejected" from "untouched" and would just be
    // constant noise in the fingerprint. :user-invalid only matches
    // once the field has genuinely been interacted with/submitted,
    // which is exactly the discriminator needed here. Guarded in a
    // try/catch since pseudo-class support can't be assumed forever.
    try {
        for (const el of queryAllDeep(document, ':user-invalid')) {
            const name = el.getAttribute('name') || el.id || el.tagName;
            const msg = fullErrorText(el.validationMessage || '');
            validationSignals.push('native-invalid:' + name + (msg ? ':' + msg : ''));
        }
    } catch (e) { /* :user-invalid unsupported -- aria-invalid/role=alert above still apply */ }

    // CAPTCHA/challenge visibility (Sep 2026): a page behind a CAPTCHA or
    // a bot-mitigation interstitial (Cloudflare's own "Just a moment..."
    // page, a reCAPTCHA/hCaptcha/Turnstile widget gating a form) was
    // previously indistinguishable from ordinary content -- the crawler
    // would discover whatever candidates the challenge page itself
    // happens to expose and keep exploring it like any other state,
    // rather than recognizing it and stopping. Detected via each
    // vendor's OWN documented integration markers -- never a guess about
    // any one site's markup, the same standards-based discipline as
    // validationSignals above:
    const captchaSignals = new Set();
    // A captcha frame counts only when a USER could be shown it: rendered at 2x2 px or more, not hidden, and not
    // inside reCAPTCHA's own corner badge (the invisible integration, where the challenge comes later, on demand).
    // Found on a real site that has NO captcha: Google AdSense (ads) loads a hidden 0x0 `recaptcha/api2/aframe` frame
    // (its ad-traffic-quality check) on every page, and the word "recaptcha" in its address made the whole site
    // "blocked by a CAPTCHA". The frame a challenge is shown in
    // (anchor, bframe) is rendered and visible exactly while one is shown, so it is still detected then.
    const renderedForUser = (el) => {
        const r = el.getBoundingClientRect();
        const cs = getComputedStyle(el);
        if (r.width < 2 || r.height < 2 || cs.visibility === 'hidden') return false;       // display:none is a 0x0 box
        return !(el.closest && el.closest('.grecaptcha-badge'));
    };
    for (const el of queryAllDeep(document, 'iframe[src]')) {
        if (!renderedForUser(el)) continue;
        const src = el.src || '';
        if (/recaptcha/i.test(src)) captchaSignals.add('reCAPTCHA (iframe)');
        else if (/hcaptcha\.com/i.test(src)) captchaSignals.add('hCaptcha (iframe)');
        else if (/challenges\.cloudflare\.com/i.test(src)) captchaSignals.add('Cloudflare Turnstile (iframe)');
    }
    // .g-recaptcha/.h-captcha/[data-sitekey]/.cf-turnstile are each
    // vendor's own documented widget-container class/attribute, required
    // by their own integration instructions -- not this project's guess.
    if (queryAllDeep(document, '.g-recaptcha, [data-sitekey]').length) captchaSignals.add('CAPTCHA widget marker (data-sitekey)');
    if (queryAllDeep(document, '.cf-turnstile').length) captchaSignals.add('Cloudflare Turnstile widget marker');
    // Cloudflare's own full-page challenge interstitial ("Just a
    // moment...") loads its orchestration script from this documented
    // path regardless of the page's own markup -- catches the
    // whole-page-is-a-challenge case the widget markers above don't
    // (there's no ordinary content there for a widget to sit inside).
    // NOTE: matched against Cloudflare's publicly documented script path,
    // not verified live against a real Cloudflare challenge (this
    // project has no such site to test against) -- see ROADMAP.md.
    for (const el of queryAllDeep(document, 'script[src]')) {
        if ((el.src || '').includes('/cdn-cgi/challenge-platform/')) {
            captchaSignals.add('Cloudflare challenge interstitial');
            break;
        }
    }

    // The visible fields a user could fill (never hidden or button-like inputs, never a value). The label never
    // comes from what the field holds now.
    const fieldForms = [];
    function fieldLabel(el) {
        const plain = node => { const c = node.cloneNode(true);
            c.querySelectorAll('input, select, textarea, option, [contenteditable]').forEach(x => x.remove());
            return spaced(c.textContent); };
        const by = (el.getAttribute('aria-labelledby') || '').split(/\s+/).map(i => i && document.getElementById(i))
            .filter(x => x).map(plain).join(' ');
        const now = [];
        if (!['checkbox', 'radio'].includes(el.type)) {
            now.push(el.value);
            if (el.tagName === 'SELECT') now.push(...Array.from(el.selectedOptions).map(o => o.textContent));
        }
        const values = now.map(v => spaced(v).toLowerCase()).filter(v => v);
        const mirrors = text => { const t = text.toLowerCase(), words = t.split(/[^\p{L}\p{N}]+/u);
            return values.some(v => words.includes(v) || (v.length >= 3 && t.includes(v))); };
        const tries = [['label', Array.from(el.labels || []).map(plain).join(' ')],
                       ['aria-label', el.getAttribute('aria-label') || by],
                       ['placeholder', el.getAttribute('placeholder')], ['name', el.getAttribute('name')]];
        for (const [from, raw] of tries) {
            const text = spaced(raw).slice(0, 80);
            if (text && !mirrors(text)) return {label: text, labelled_by: from};
        }
        return {label: '', labelled_by: ''};
    }
    function fieldForm(el) {
        const real = el.closest('form');
        if (real && !isPageChrome(real)) return real;
        for (let n = el.parentElement; n && n !== document.body; n = n.parentElement) {
            if (isPageChrome(n)) return null;
            if (n.querySelector('button, input[type=submit], input[type=button], [role=button]')) return n;
        }
        return null;
    }
    const fields = [];
    for (const el of queryAllDeep(document, 'input, textarea, select')) {
        const tag = el.tagName.toLowerCase(), type = tag === 'input' ? (el.type || 'text') : tag;
        if (['hidden', 'submit', 'button', 'image', 'reset'].includes(type)) continue;
        const r = el.getBoundingClientRect(), style = getComputedStyle(el);
        if (r.width <= 0 || r.height <= 0 || style.visibility === 'hidden' || style.display === 'none' || el.disabled) continue;
        if (isFixedPositioned(el) && !(r.bottom > 0 && r.top < vh && r.right > 0 && r.left < vw)) continue;
        if (dataSel.some(s => s && el.closest(s))) continue;          // a field inside a data region is data
        const out = {tag, type, ...fieldLabel(el), required: !!(el.required || el.getAttribute('aria-required') === 'true')};
        const starred = Array.from(el.labels || []).some(l => /\*/.test(l.textContent || ''));
        out.required_by = el.required ? 'attribute' : el.getAttribute('aria-required') === 'true' ? 'aria'
            : starred ? 'label mark' : '';
        // as the page gave it, not as it was typed into since
        out.prefilled = tag === 'select' ? true : ['checkbox', 'radio'].includes(type) ? el.defaultChecked : !!el.defaultValue;
        const box = fieldForm(el);
        if (box) {
            if (!fieldForms.includes(box)) fieldForms.push(box);
            out.form = fieldForms.indexOf(box) + 1;
            const real = box.tagName === 'FORM';
            out.form_kind = !real ? 'loose' : (box.getAttribute('method') || '').toLowerCase() === 'get' ? 'get' : 'post';
            if (real) out.form_target = formTargetOf(el);
        }
        fields.push(out);
    }

    // What tells one reading of a page from another, beyond its controls: a dialog open over it, and how many of
    // its fields hide what is typed (a "show password" control changes that and nothing else).
    const shown = e => e.getClientRects().length > 0 && getComputedStyle(e).visibility !== 'hidden';
    const facts = {
        dialog: !!blockingOverlay
            || queryAllDeep(document, '[role=dialog], [role=alertdialog], [aria-modal=true], dialog[open]').some(shown),
        passwords: queryAllDeep(document, 'input[type=password]').filter(shown).length,
        inputs: queryAllDeep(document, 'input:not([type=hidden])').filter(shown).length,
        // a mark of how far one is: a progress bar, or "Question 3 of 40"
        progress: queryAllDeep(document, 'progress, [role=progressbar]').filter(shown).length
            + (/\b(question|step|page|section|part)\s+\d+\s*(of|\/)\s*\d+/i.test(document.body.innerText) ? 1 : 0),
    };

    return {
        candidates, pool, legacyUnclassified, selects, radios, checkboxes, roleControls, fields, facts,
        validationSignals, captchaSignals: Array.from(captchaSignals),
        regionStats: {data: dataSel.map(regionStat), noClick: noClickSel.map(regionStat)},
    };
}
"""
_DISCOVER_JS = _DISCOVER_JS.replace("/*__CLOSEST_FORM_LIKE__*/", _CLOSEST_FORM_LIKE_FN_JS)
_DISCOVER_JS = _DISCOVER_JS.replace("/*__SEEN__*/", SEEN_FN_JS)
_DISCOVER_JS = _DISCOVER_JS.replace("/*__PLACE__*/", _PLACE_FN_JS)


# Ordered so a more specific pattern (hamburger) wins over a broader one
# that could also match it (nav). Matched against the trigger's own
# id/class/aria-label, and against the panel it opens when aria-controls
# resolves to one -- whichever names it more specifically.
_MENU_KIND_PATTERNS = [
    (re.compile(r"burger|hamburger", re.I), "hamburger menu"),
    (re.compile(r"sidebar|drawer|off-?canvas", re.I), "sidebar menu"),
    (re.compile(r"dropdown", re.I), "dropdown menu"),
    (re.compile(r"context-?menu", re.I), "context menu"),
    (re.compile(r"\bnav(igation)?\b", re.I), "navigation menu"),
]
# Gate before pattern-matching id/class at all: without it, a plain nav
# link that merely *lives inside* a sidebar (e.g. saucedemo's "All Items"
# link has id="inventory_sidebar_link", class="bm-item menu-item") would
# get mislabeled as a menu *trigger*. A real toggle either exposes it via
# ARIA, or its own accessible text says so ("Open Menu", "Toggle nav").
_TOGGLE_TEXT_RE = re.compile(r"\b(menu|open|close|toggle|expand|collapse|nav)\b", re.I)


def classify_menu_kind(el_meta: dict) -> str | None:
    """What kind of menu does this element toggle, if any -- 'hamburger
    menu', 'dropdown menu', etc. Returns None for elements that aren't
    menu toggles at all."""
    text = el_meta.get("text", "")
    has_aria_signal = bool(el_meta.get("ariaHasPopup")) or el_meta.get("ariaExpandedSet") \
        or bool(el_meta.get("ariaControls"))
    if not (has_aria_signal or _TOGGLE_TEXT_RE.search(text)):
        return None
    blob = " ".join(filter(None, [
        el_meta.get("id", ""), el_meta.get("className", ""), el_meta.get("ariaLabel", ""),
        el_meta.get("controlledTag", ""), el_meta.get("controlledClass", ""),
    ]))
    for pattern, kind in _MENU_KIND_PATTERNS:
        if pattern.search(blob):
            return kind
    if has_aria_signal or re.search(r"\bmenu\b", text, re.I):
        return "menu"
    return None


def describe_action(el_meta: dict, fill_summary: dict | None, kept: int = 0) -> str:
    """Human-readable description of an interaction, for the flow report.
    Raw element text alone ("Sauce Labs Backpack", "Open Menu") reads as
    ambiguous -- readers can't tell if that's a link being followed, a
    button being pressed, or a form being submitted. Name the verb, and
    for form submissions, name the fields that were filled or chosen --
    never their values: a label goes into every report and state file, and
    what was typed can be a password or a card number."""
    if el_meta.get("tag") == "direct-nav":
        return f'Open URL directly: "{el_meta.get("text") or el_meta["href"]}"'
    # A link's name: what it shows, aria-label, title, the alt of its image (the page's own order, see the picker in
    # the page script), then where it goes; the bare tag only when nothing else is left.
    text = (el_meta.get("text") or el_meta.get("dataTest") or el_meta.get("id")
            or (el_meta.get("href") if el_meta.get("tag") == "a" else "") or el_meta.get("tag", "element"))
    if fill_summary is not None:
        parts = []
        if fill_summary:
            parts.append(", ".join(fill_summary))
        if kept:
            parts.append(f"{kept} field{'s' if kept > 1 else ''} kept as the page had them")
        if parts:
            return f'Fill form and submit "{text}" ({"; ".join(parts)})'
        return f'Fill form and submit "{text}"'
    if el_meta.get("tag") == "select":
        group = el_meta.get("dataTest") or el_meta.get("id") or "dropdown"
        return f'Select "{text}" in "{group}"'
    if el_meta.get("tag") == "radio":
        group = el_meta.get("radioGroup", "").lstrip("_") or "options"
        return f'Select "{text}" in "{group}"'
    if el_meta.get("tag") == "checkbox":
        return f'Toggle "{text}"'
    if el_meta.get("tag") == "role-radio":
        group = (el_meta.get("roleGroup") or "").lstrip("_") or "options"
        return f'Select "{text}" in "{group}"'
    if el_meta.get("tag") == "role-checkbox":
        return f'Toggle "{text}"'
    if el_meta.get("tag") == "role-tab":
        group = (el_meta.get("roleGroup") or "").lstrip("_") or "tabs"
        return f'Select tab "{text}" in "{group}"'
    base = f'Open "{text}"' if el_meta.get("tag") == "a" else f'Click "{text}"'
    kind = classify_menu_kind(el_meta)
    return f"{base} ({kind})" if kind else base


def _aggregate_unclassified(raw: list[dict]) -> list[dict]:
    """Dedupe the coverage-delta list: a pricing page with 9 near-identical
    "Purchase" buttons should report as one line with count=9, not nine
    identical rows."""
    counts: dict[tuple[str, str, str], int] = {}
    for el in raw:
        key = (el["tag"], el["className"][:40], el["text"])
        counts[key] = counts.get(key, 0) + 1
    return [
        {"tag": tag, "className": cls, "text": text, "count": n}
        for (tag, cls, text), n in sorted(counts.items(), key=lambda kv: -kv[1])
    ]


def _verify_pool(page, pool_meta: list[dict]) -> list[bool]:
    """Ground truth for `pool_meta` (parallel to window.__flowscout_pool,
    stashed by _DISCOVER_JS): does this element actually have a click
    handler of its own? Two independent signals, either is enough:

    1. CDP's DOMDebugger.getEventListeners, checked on the element
       itself -- a real addEventListener/onclick, framework-agnostic.
    2. The element's own React fiber onClick prop (see _DISCOVER_JS's
       hasReactOnClick) -- needed because React 17+ commonly attaches
       its actual native listener to the app's *root* container, not
       to individual elements, so signal 1 alone finds nothing for a
       real React div-as-button control.

    An ancestor walk (checking a few parent levels for CDP signal 1) was
    tried first and rejected: it reliably matches React's own root-level
    delegation listener for nearly any element a few DOM levels deep,
    regardless of whether that specific element does anything at all --
    confirmed as a real false positive on saucedemo's footer copyright
    text (3 levels below its React root, no onClick of its own). Signal
    2 covers the actual delegation case correctly, by reading what the
    element's own fiber declares rather than guessing from listener
    presence somewhere in its ancestry.

    Known gap, not solved by either signal: a div-as-button built with
    event delegation to a *non-React* framework's own root/document-level
    handler (or a raw addEventListener attached to a wrapper on purpose)
    won't be found. Left as a real limitation rather than reintroducing
    the ancestor walk's false-positive class to chase it.

    Measured cost (real pages, Aug 2026): ~0.7-0.8ms per element for the
    CDP call, so a page with a few hundred pool candidates costs well
    under a second -- checked, not assumed.

    Raises on CDP failure (caller falls back to the legacy heuristic
    bucket rather than silently promoting nothing)."""
    if not pool_meta:
        return []
    cdp = page.context.new_cdp_session(page)
    cdp.send("DOM.enable")
    cdp.send("Runtime.enable")

    def has_click(obj_id: str) -> bool:
        res = cdp.send("DOMDebugger.getEventListeners", {"objectId": obj_id})
        return any(l["type"] == "click" for l in res.get("listeners", []))

    verified = []
    for i, meta in enumerate(pool_meta):
        if meta.get("reactOnClick"):
            verified.append(True)
            continue
        ev = cdp.send("Runtime.evaluate",
                      {"expression": f"window.__flowscout_pool[{i}]", "returnByValue": False})
        obj_id = ev["result"].get("objectId")
        verified.append(bool(obj_id) and has_click(obj_id))
    return verified


def _dedupe_outermost(page, indices: list[int]) -> set[int]:
    """Among the given indices into window.__flowscout_pool, keep only
    the outermost element per containment cluster. A verified card
    commonly contains its own text-bearing children (a heading, a
    paragraph) that _verify_pool's ancestor walk *also* verifies -- the
    click bubbles from any of them to the same handler on the same
    element, so without this a single real control promotes as several
    duplicate candidates (confirmed on Site B: one wizard card
    produced 3, including one with an empty label from an icon-only
    wrapper div). Mirrors the old cursor-heuristic code's same dedup,
    just applied to CDP-verified elements instead of a visual guess."""
    if not indices:
        return set()
    kept = page.evaluate(
        """(indices) => {
            const els = indices.map(i => window.__flowscout_pool[i]);
            return indices.filter((idx, pos) =>
                !els.some((other, otherPos) => otherPos !== pos && other.contains(els[pos]))
            );
        }""",
        indices,
    )
    return set(kept)


def _detect_choice_groups(page, indices: list[int]) -> set[int]:
    """Among verified, deduped handler-discovered indices, which ones are
    part of a "choice group" -- 2+ siblings under the same parent, the
    shape a wizard's mutually-exclusive option cards commonly take
    (confirmed on Site B: Option A/Option B/Option C are three
    identically-styled siblings under one grid container). Grouping by
    literal parent-element identity rather than a class/text heuristic --
    JS Map supports object keys natively, so this doesn't need a
    generated string key that could collide or miss a match. Feeds
    ElementCandidate.is_choice, which identity.py's mutating_signature_set
    uses to keep two flows that picked different siblings from collapsing
    into one (see ROADMAP.md's state-fingerprint-blind-to-configuration
    entry)."""
    if not indices:
        return set()
    kept = page.evaluate(
        """(indices) => {
            const els = indices.map(i => window.__flowscout_pool[i]);
            const byParent = new Map();
            els.forEach((el, pos) => {
                const p = el.parentElement;
                if (!p) return;
                if (!byParent.has(p)) byParent.set(p, []);
                byParent.get(p).push(pos);
            });
            const choicePos = new Set();
            for (const posList of byParent.values()) {
                if (posList.length >= 2) posList.forEach(p => choicePos.add(p));
            }
            return indices.filter((idx, pos) => choicePos.has(pos));
        }""",
        indices,
    )
    return set(kept)


class _Seen(set):
    """The signatures already built, remembering the one last asked about: the caller of _build_candidate learns
    which candidate a duplicate element belongs to."""
    asked = None

    def __contains__(self, signature) -> bool:
        self.asked = signature
        return super().__contains__(signature)


def _build_candidate(el: dict, via: str, current_domain: str, allowed_domains: list[str],
                      exclude_patterns: list[str] | None, seen: set,
                      is_choice: bool = False, excursion_domains: list[str] | None = None
                      ) -> tuple[ElementCandidate | None, dict | None]:
    """Returns (candidate, occlusion_dict) -- exactly one is non-None,
    or both are None for a duplicate signature already seen. `is_choice`
    is only meaningful for the non-select branch below -- a select
    option is always is_choice=True by construction (see
    identity.py's mutating_signature_set). `excursion_domains` is
    passed straight through to classify() -- see its own docstring."""
    if el.get("tag") == "select":
        # A <select>'s own dataTest/id names the CONTROL, shared by every
        # one of its options -- the generic signature scheme below would
        # collapse "sort low-to-high" and "sort high-to-low" into the same
        # signature and silently drop all but the first. The option's own
        # value is what actually distinguishes one choice from another.
        base = el["dataTest"] or el["id"] or el["text"]
        signature = f"select-choice:{base}:{el['selectValue']}"
        if signature in seen:
            return None, None
        seen.add(signature)
        label = el["text"] or el["selectValue"] or "option"
        # Deliberately NOT prefixed "select-": normalize_signature's
        # known_prefixes list generalizes away a specific *item*
        # ("add-to-cart-sauce-labs-backpack" -> "add-to-cart-*") and
        # includes "select-" -- which would collapse "sort low-to-high"
        # and "sort high-to-low" to the identical "select-*" and defeat
        # the whole point. Caught by testing the actual output, not
        # assumed safe: an earlier version of this line used a
        # "select-choice-" prefix, which still starts with "select-" and
        # collapsed both anyway. "choice-" isn't one of the known prefixes.
        norm_signature = normalize_signature(f"choice-{base}-{el['selectValue']}")
        risk, reason = classify(label, None, current_domain, allowed_domains, exclude_patterns, excursion_domains)
        return ElementCandidate(
            signature=signature, norm_signature=norm_signature, label=label,
            selector=json.dumps(el), risk=risk, risk_reason=reason, discovered_via=via,
            is_choice=True, choice_group=base,
        ), None

    if el.get("tag") == "radio":
        # Same reasoning as <select> above: the group name is shared by
        # every option in it, so the specific value picked has to be part
        # of the signature or every radio in a group collapses to one.
        base = el["dataTest"] or el["id"] or el["radioGroup"]
        signature = f"radio-choice:{base}:{el['radioValue']}"
        if signature in seen:
            return None, None
        seen.add(signature)
        label = el["text"] or el["radioValue"] or "option"
        # "choice-" prefix, not "radio-": normalize_signature's
        # known_prefixes list would be a coincidence away from swallowing
        # a literal "radio-" prefix the same way "select-" already did --
        # reusing the one already proven safe rather than trusting a new
        # one without the same live check.
        norm_signature = normalize_signature(f"choice-{base}-{el['radioValue']}")
        risk, reason = classify(label, None, current_domain, allowed_domains, exclude_patterns, excursion_domains,
                                word_alone=True)         # choosing it submits nothing: its words name a value
        return ElementCandidate(
            signature=signature, norm_signature=norm_signature, label=label,
            selector=json.dumps(el), risk=risk, risk_reason=reason, discovered_via=via,
            is_choice=True, choice_group=base,
        ), None

    if el.get("tag") == "checkbox":
        # Unlike select/radio, there's no "value chosen among alternatives"
        # -- a checkbox has exactly one action (toggle), so the signature
        # only needs to identify *which* checkbox, not a value picked from
        # a set. Still is_choice=True: two flows ending up with different
        # boxes checked are different flows for identity purposes, even
        # though checking one doesn't exclude any other (see _DISCOVER_JS).
        base = el["dataTest"] or el["id"] or el["checkboxName"]
        signature = f"checkbox-toggle:{base}:{el['checkboxValue']}"
        if signature in seen:
            return None, None
        seen.add(signature)
        label = el["text"] or el["checkboxName"] or "checkbox"
        norm_signature = normalize_signature(f"choice-{base}-{el['checkboxValue']}")
        risk, reason = classify(label, None, current_domain, allowed_domains, exclude_patterns, excursion_domains)
        return ElementCandidate(
            signature=signature, norm_signature=norm_signature, label=label,
            selector=json.dumps(el), risk=risk, risk_reason=reason, discovered_via=via,
            is_choice=True, choice_group=base,
        ), None

    if el.get("tag") == "role-checkbox":
        # Same shape as the native "checkbox" branch above -- one toggle
        # action, is_choice=True for the same identity reason -- but the
        # element is a role="checkbox" custom control (Radix/shadcn
        # style), not a native <input>, so there's no name/value pair to
        # lean on; roleAccessibleName (JS-side best-effort label lookup,
        # see _DISCOVER_JS) is the identifying "value" instead.
        base = el["dataTest"] or el["id"] or el["roleAccessibleName"]
        if not base:
            # Mirrors the generic "no reliable locator" guard below --
            # without data-test/id/accessible name, build_locator()'s
            # own get_by_role(name="") fallback would match ANY checkbox
            # with no name at all, the exact class of bug this whole
            # feature exists to fix, not reproduce for a new element shape.
            return None, {
                "label": describe_action(el, None),
                "reason": "no reliable locator for this checkbox (no data-test/id/accessible name) "
                          "-- skipped rather than risk clicking the wrong element",
            }
        signature = f"role-checkbox-toggle:{base}:{el['roleChecked']}"
        if signature in seen:
            return None, None
        seen.add(signature)
        label = el["roleAccessibleName"] or el["dataTest"] or el["id"] or "checkbox"
        norm_signature = normalize_signature(f"choice-{base}-{el['roleChecked']}")
        risk, reason = classify(label, None, current_domain, allowed_domains, exclude_patterns, excursion_domains)
        return ElementCandidate(
            signature=signature, norm_signature=norm_signature, label=label,
            selector=json.dumps(el), risk=risk, risk_reason=reason, discovered_via=via,
            is_choice=True, choice_group=base,
        ), None

    if el.get("tag") == "role-radio":
        # Same shape as the native "radio" branch above -- group name
        # (roleGroup, from the nearest role="radiogroup" ancestor, or an
        # __ungrouped_N fallback) plus the specific option picked.
        # roleGroup alone never identifies which SPECIFIC option this is
        # on replay though -- that still needs data-test/id/accessible
        # name, same reasoning as role-checkbox above.
        base = el["dataTest"] or el["id"] or el["roleGroup"]
        name = el["roleAccessibleName"]
        if not (el["dataTest"] or el["id"] or name):
            return None, {
                "label": describe_action(el, None),
                "reason": "no reliable locator for this radio option (no data-test/id/accessible name) "
                          "-- skipped rather than risk clicking the wrong element",
            }
        value_key = name or el["dataTest"] or el["id"]
        signature = f"role-radio-choice:{base}:{value_key}"
        if signature in seen:
            return None, None
        seen.add(signature)
        label = name or el["dataTest"] or el["id"] or "option"
        norm_signature = normalize_signature(f"choice-{base}-{value_key}")
        risk, reason = classify(label, None, current_domain, allowed_domains, exclude_patterns, excursion_domains,
                                word_alone=True)         # choosing it submits nothing: its words name a value
        return ElementCandidate(
            signature=signature, norm_signature=norm_signature, label=label,
            selector=json.dumps(el), risk=risk, risk_reason=reason, discovered_via=via,
            is_choice=True, choice_group=base,
        ), None

    if el.get("tag") == "role-tab":
        # Deliberately NOT the same "base" computation role-radio/
        # role-checkbox use above (dataTest/id first, roleGroup as a
        # last resort) -- caught live: a real tab typically carries its
        # OWN per-tab data-test ("tab-a", "tab-b", ...), which is common
        # and reasonable markup, unlike a radio option (where a shared
        # per-GROUP data-test, or none at all, is the more typical
        # shape this project has actually been tested against). Using
        # dataTest-first for `base` there would split every tab into
        # its OWN one-tab "group", defeating the entire point of
        # recognizing them as mutually-exclusive alternatives. `group`
        # (always roleGroup -- the tablist's own identifier) is kept
        # separate from the per-tab distinguishing value on purpose.
        group = el["roleGroup"]
        name = el["roleAccessibleName"]
        value_key = el["dataTest"] or el["id"] or name
        if not value_key:
            return None, {
                "label": describe_action(el, None),
                "reason": "no reliable locator for this tab (no data-test/id/accessible name) "
                          "-- skipped rather than risk clicking the wrong element",
            }
        signature = f"role-tab-choice:{group}:{value_key}"
        if signature in seen:
            return None, None
        seen.add(signature)
        label = name or el["dataTest"] or el["id"] or "tab"
        norm_signature = normalize_signature(f"choice-{group}-{value_key}")
        risk, reason = classify(label, None, current_domain, allowed_domains, exclude_patterns, excursion_domains,
                                word_alone=True)         # choosing it submits nothing: its words name a value
        return ElementCandidate(
            signature=signature, norm_signature=norm_signature, label=label,
            selector=json.dumps(el), risk=risk, risk_reason=reason, discovered_via=via,
            is_choice=True, choice_group=group,
        ), None

    # An auto-generated id (see id_looks_generated) is neither a stable
    # locator nor a stable signature -- treated as if the element had no
    # id at all, so it falls back to its text/href/tag like any other
    # id-less element, or is reported as unlocatable below.
    stable_id = "" if id_looks_generated(el["id"]) else el["id"]
    sig_key = el["dataTest"] or stable_id or f"{el['tag']}:{el['text']}"
    signature = f"data-test:{sig_key}" if el["dataTest"] else (
        f"id:{sig_key}" if stable_id else f"text:{sig_key}"
    )
    if signature in seen:
        return None, None
    seen.add(signature)
    label = el["text"] or el["dataTest"] or stable_id or el["tag"]
    locatable = bool(el.get("dataTest") or stable_id or el.get("href") or el.get("text"))
    if el.get("occluded"):
        occ = {
            "label": describe_action(el, None),
            "reason": f"obstructed by another element ({el.get('occludedBy') or 'unknown'}) at click point",
        }
        # Covered is not clicked, but it is still on the page: it counts in
        # the state's fingerprint (not behind a full-page overlay, where the
        # page under it is out of play).
        if locatable and not el.get("behindOverlay"):
            occ["counted"] = SimpleNamespace(signature=signature, selector=json.dumps(el))
        return None, occ
    if not locatable:
        # build_locator()'s only remaining option for THIS element would be
        # page.get_by_text(el["text"], exact=True) with an EMPTY string --
        # found on a real crawl (a real production site, an icon-only button with
        # no aria-label/data-test/id) to resolve to a completely unrelated,
        # hidden <div>, then hang for the entire click timeout waiting for
        # it to become visible. An element with no data-test, no id, no
        # href and no visible text has no reliable way to be relocated on
        # replay at all -- reported the same way an occluded candidate
        # already is (visible in the report's Safety register, never
        # explored) rather than risking a locator that's guaranteed to
        # resolve to the wrong element.
        return None, {
            "label": describe_action(el, None),
            "reason": ("no reliable locator for this element (its only identifier, an id, looks "
                       "auto-generated and changes on every page load)" if el.get("id") else
                       "no reliable locator for this element (no data-test/id/href/visible text)")
                      + " -- skipped rather than risk clicking the wrong element",
        }
    norm_signature = normalize_signature(el["dataTest"] or stable_id or el["text"] or el["tag"])
    risk, reason = classify(label, el["href"] or None, current_domain, allowed_domains, exclude_patterns, excursion_domains,
                            plain_link=_is_plain_link(el), word_alone=_word_is_not_enough(el, label))
    return ElementCandidate(
        signature=signature, norm_signature=norm_signature, label=label,
        selector=json.dumps(el), risk=risk, risk_reason=reason, discovered_via=via,
        is_choice=is_choice, anchor_target_missing=bool(el.get("anchorTargetMissing", False)),
    ), None


OPTION_WORDS = 5          # an option among buttons with no ARIA state is a sentence, not a command


def _word_is_not_enough(el: dict, label: str) -> bool:
    """The control's shape says its words name a thing, not an act: a question that opens its answer, or one option of
    a group. A control that submits a form is neither."""
    if el.get("submits"):
        return False
    if el.get("opensText") and label.rstrip().endswith("?"):
        return True
    return bool(el.get("optionOf")) and (bool(el.get("picks")) or len(label.split()) >= OPTION_WORDS)


def _is_plain_link(el: dict) -> bool:
    """A link that goes to an address: an <a> not dressed as a button, whose href is no "#..." and no script."""
    href = (el.get("href") or "").strip()
    return (el.get("tag") == "a" and el.get("role") != "button" and bool(href) and not href.startswith("#")
            and urlsplit(href).scheme.lower() in ("", "http", "https"))


def structural_form_risk(el: dict, allowed=None) -> str:
    """Why a control may send data, judged by structure alone (the second layer of the network guard, see
    network_guard.py): "" when it does not, or when the form's own request is in the allow-list. A control that can
    send is a button, an input or role=button of a real <form> that does not SAY method="get", or of a form-like
    container the page built itself. A type="button" of a real form that has a submit control is a Cancel, not a
    submit (the rule fill_enclosing_form applies). No label is read.

    `allowed(method, url) -> bool` says whether the allow-list names the form's request; with none given nothing is
    allowed. Where a form-like container ("loose") sends to is not knowable from the page, so no allow-list entry
    opens it."""
    kind = el.get("formKind") or ""
    if kind not in ("post", "loose") or not el.get("inForm"):
        return ""
    if el.get("type") in ("select-option", "radio-choice", "checkbox-toggle", "role-radio-choice",
                          "role-checkbox-toggle", "role-tab-choice"):
        return ""
    tag, role, type_ = el.get("tag"), el.get("role"), (el.get("type") or "").lower()
    if not (tag in ("button", "input") or role == "button"):
        return ""
    if tag == "input" and type_ not in (("submit", "image") if kind == "post" else ("submit", "image", "button")):
        return ""
    if kind == "loose":
        return "a button of a form that a script sends, to an endpoint that cannot be told from the page"
    if type_ == "button":
        return ""
    method, _, url = (el.get("formTarget") or "").partition(" ")
    if allowed is not None and method and url and allowed(method, url):
        return ""
    # The request, in the form an allow-list entry takes (method, host, path template), so the operator can copy it.
    named = f" ({method} {urlsplit(url).netloc}{normalize_api_path(url)})" if method and url else ""
    return f"a button of a form that may send data (it does not say method=get), not named by the allow-list{named}"


# The languages of the keyword rules (risk.py): English.
_OPENS_A_FORM = re.compile(r"\b(add|new|create)\b", re.I)
_NEVER_AN_OPENER = re.compile(r"\b(delete|pay|send|confirm|remove)", re.I)


_MOVES_BETWEEN_PARTS = re.compile(r"^\W*(next|previous|prev|back)\b", re.I)


def release_step_through(held: list, progress: int, open_socket: bool) -> None:
    """Presses the buttons of a step-through page although a script sends their form (a questionnaire that stays in
    the browser until its end). `held`: [(candidate, element)] withheld for that and nothing else.

    A page is a step-through when two of them move between parts (next, previous), or it shows how far one is and has
    two of them. One button beside text fields stays held: it is most likely a contact form without <form>. Each must
    stand beside empty fields only, with no password or payment field, and the page must have no open WebSocket: what
    goes through one is not stopped by the guard. The guard stays on and nothing is typed."""
    movers = {name for _c, el in held if _MOVES_BETWEEN_PARTS.match(name := (el.get("text") or "").strip().lower())}
    if open_socket or not (len(movers) >= 2 or (progress and len(held) >= 2)):
        return
    for cand, el in held:
        if el.get("quiet"):
            cand.risk, cand.risk_reason = Risk.SAFE, ""
            cand.selector = json.dumps({**el, "released": True})


def opens_a_form(el: dict) -> bool:
    """A button of a page-built form that is not its submit and whose name says it opens a form ("Add", "+ New")."""
    tag, type_ = el.get("tag"), (el.get("type") or "").lower()
    if el.get("formKind") != "loose" or not (tag == "button" or el.get("role") == "button") or type_ == "submit":
        return False
    name = " ".join(filter(None, [el.get("text"), el.get("ariaLabel")])).strip()
    return bool(_OPENS_A_FORM.search(name) or name == "+") and not _NEVER_AN_OPENER.search(name)


def only_navigates(el: dict) -> bool:
    """A tab, or a link among sibling links and outside any form, named with "submit" and no other word that acts:
    the word names the page it opens ("Submit Claim")."""
    text = " ".join(filter(None, [el.get("text"), el.get("ariaLabel")])).lower()
    return (bool(el.get("linkGroup")) and not el.get("inForm") and "submit" in text
            and not any(kw in text for kw in _MUTATING_KEYWORDS if kw != "submit"))


# The stable wait watches the URL, the title and the number of controls: an alert animating in changes none of them,
# and measured half way it has no size yet. Only the finite animations of alerts that hold a text are waited for.
_ALERTS_APPEARED_JS = r"""
(maxWait) => {
    const alerts = [];
    const walk = root => {
        for (const el of root.querySelectorAll('*')) {
            if (el.getAttribute('role') === 'alert' && el.textContent.trim()) alerts.push(el);
            if (el.shadowRoot) walk(el.shadowRoot);
        }
    };
    walk(document);
    if (!alerts.length) return;
    return new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => {
        const running = [];
        for (let el of alerts) {
            for (; el; el = el.parentElement || el.getRootNode().host) {
                for (const a of el.getAnimations()) {
                    const end = a.effect ? a.effect.getComputedTiming().endTime : Infinity;
                    if (end !== Infinity) running.push(a.finished.catch(() => {}));
                }
            }
        }
        Promise.race([Promise.all(running), new Promise(r => setTimeout(r, maxWait))]).then(done);
    })));
}
"""
ALERT_APPEAR_MS = 1500


# Which of the buttons follow the page's choices inside the block that holds them (the closest ancestor of the choices
# with a heading, else the page). Chrome (header, navigation, footer) is on neither side. Nothing is read but place.
_AFTER_CHOICES_JS = """([choices, buttons]) => {
    const chrome = e => !!e.closest('header, nav, footer, [role=banner], [role=navigation], [role=contentinfo]');
    const group = choices.filter(c => !chrome(c));
    if (group.length < 2) return buttons.map(() => false);
    let block = group[0];
    while (block && !group.every(c => block.contains(c))) block = block.parentElement;
    const heading = 'h1, h2, h3, h4, h5, h6, legend, [role=heading]';
    while (block && block !== document.body && !block.querySelector(heading)) block = block.parentElement;
    block = block || document.body;
    return buttons.map(b => block.contains(b) && !chrome(b) && group.every(c => c !== b && !c.contains(b)
        && !!(c.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING)));
}"""


def _is_plain_button(el: dict) -> bool:
    """A button that is no link and opens no menu."""
    if el.get("ariaHasPopup") or el.get("ariaExpandedSet") or el.get("frameUrl") or el.get("href"):
        return False
    tag = el.get("tag")
    return (tag == "button" or el.get("role") == "button"
            or (tag == "input" and el.get("type") in ("button", "submit", "image")))


def _mark_after_choices(page, candidates: list[ElementCandidate]) -> None:
    """Sets `afterChoices` in the description of each button that follows a choice group in its block: the walk keeps
    it under the breadth limit (crawler._promoted_first). A dropdown is no group: its choices are inside it."""
    metas = [(c, json.loads(c.selector)) for c in candidates]
    choices = [m for c, m in metas if c.is_choice and m.get("type") != "select-option" and not m.get("frameUrl")]
    buttons = [(c, m) for c, m in metas if not c.is_choice and _is_plain_button(m)]
    if len(choices) < 2 or not buttons:
        return

    def handle(meta):
        try:
            return build_locator(page, meta, timeout_ms=500).element_handle(timeout=500)
        except Exception:
            return None                                   # not found again: the control keeps its ordinary place

    group = [h for h in map(handle, choices) if h is not None]
    found = [(c, m, h) for c, m in buttons for h in [handle(m)] if h is not None]
    try:
        follows = page.evaluate(_AFTER_CHOICES_JS, [group, [h for _c, _m, h in found]])
    except Exception:
        return
    for (c, m, _h), yes in zip(found, follows):
        if yes:
            c.selector = json.dumps({**m, "afterChoices": True})


def discover_candidates(page, current_domain: str, allowed_domains: list[str],
                         exclude_patterns: list[str] | None = None,
                         excursion_domains: list[str] | None = None, block_forms: bool = False, form_allowed=None,
                         regions=None, locales=None, fields: list | None = None, facts: dict | None = None
                         ) -> tuple[list[ElementCandidate], list[dict], list[dict], list[dict], list[str], list[str]]:
    """Returns (candidates, occluded, unclassified, disabled, validation_signals,
    captcha_signals). `excursion_domains` is passed straight through to
    every classify() call -- see its own docstring for what it does.

    occluded: on-screen and otherwise valid candidates currently covered
    by something else (an open menu panel, a modal) per the browser's own
    elementFromPoint, so clicking them would just time out. Reported,
    never explored.

    candidates now includes both markup-matched elements (a/button/
    [role=button]/...) and div-as-button elements CDP confirmed have a
    real click listener (see _verify_pool) -- discovered_via on each
    tells them apart.

    unclassified: only populated if CDP verification itself failed
    (session error) -- a fallback to the old cursor/role/tabindex guess,
    expected to be empty on a normal Chromium run.

    disabled: elements CDP confirmed are real (have a click listener)
    but are currently disabled (aria-disabled, a disabled-looking class,
    or pointer-events:none) -- correctly never clicked, surfaced anyway
    since "this control exists but isn't available right now" is a real
    finding (e.g. a wizard option gated behind an earlier choice).

    validation_signals: normalized strings describing any validation-error
    indicator currently visible on the page (aria-invalid fields, non-empty
    role="alert" regions, native :user-invalid constraint failures) --
    see _DISCOVER_JS's own comment for why :user-invalid and not plain
    :invalid. Fed into state_fingerprint() by the caller so a rejected-
    submission state fingerprints differently from its pre-submit state,
    instead of reading as an indistinguishable revisit.

    captcha_signals: normalized strings naming which CAPTCHA/challenge
    marker was found (a reCAPTCHA/hCaptcha/Turnstile iframe or widget
    container, or Cloudflare's own challenge-interstitial script) -- see
    _DISCOVER_JS's own comment for exactly what's checked and its
    disclosed verification limit. NOT fed into state_fingerprint() --
    unlike validation_signals, the caller doesn't want to keep exploring
    a CAPTCHA state at all, so fingerprint stability there doesn't
    matter; it forces the resulting flow to BLOCKED instead.

    Runs across every frame in the page (`page.frames`), not just the
    main one (Aug 2026) -- a same- or cross-origin <iframe>'s own
    content was previously completely invisible: it's a genuinely
    separate document, so the top-level document.querySelectorAll this
    used to run can't see into it at all, and neither can a plain
    page.locator() at replay time (verified live against a real
    cross-origin iframe before building this: `frame.evaluate()`
    reaches in via CDP regardless of origin, but page.locator() itself
    finds nothing). Only the MARKUP-based candidate types
    (candidates/selects/radios/checkboxes/roleControls) are gathered
    from non-main frames -- the CDP-based div-as-button pool
    (_verify_pool, below) stays main-frame-only for this pass:
    extending its own DOMDebugger session per-frame is a materially
    bigger, riskier change than this one covers. Each candidate found
    outside the main frame is tagged with `frameUrl` (see
    build_locator's own frame-resolution logic) so it can be relocated
    on replay; main-frame elements are untagged, identical to before
    this existed.
    """
    formal: list[tuple[dict, str, bool]] = []
    under: list[dict] = []
    pool: list[dict] = []
    legacy_unclassified_raw: list[dict] = []
    validation_signals: list[str] = []
    captcha_signals: list[str] = []
    scrolled_to = None
    if len(page.frames) > 1:
        try:
            scrolled_to = page.evaluate("() => [window.scrollX, window.scrollY]")
        except Exception:
            pass
    held: list = []             # withheld only because a script sends their form
    progress = 0
    for frame in page.frames:
        try:
            frame.evaluate(_ALERTS_APPEARED_JS, ALERT_APPEAR_MS)
        except Exception:
            pass  # the wait is a courtesy: the frame is still read below
        try:
            arg = {**(regions.js_arg() if regions is not None else {}),
                   **({"switch": locales.js_arg()["selectors"]} if locales is not None else {})}
            payload = frame.evaluate(_DISCOVER_JS, arg or None)
        except Exception:
            continue  # a torn-down or not-yet-loaded frame -- skip it, not fatal to the rest
        is_main = frame == page.main_frame
        frame_url = "" if is_main else frame.url
        if regions is not None:
            regions.note_matches(payload.get("regionStats"))
        if fields is not None:
            fields.extend(payload.get("fields", []))
        if facts is not None:
            for key, value in payload.get("facts", {}).items():
                facts[key] = facts.get(key, 0) + value         # a dialog in any frame, the fields of all of them
        progress += payload.get("facts", {}).get("progress", 0)
        for key in ("candidates", "selects", "radios", "checkboxes", "roleControls"):
            for el in payload.get(key, []):
                if frame_url:
                    el["frameUrl"] = frame_url
                if key != "candidates" and el.get("behindOverlay"):
                    under.append(el)                # a choice behind a dialog is as unreachable as a button there
                    continue
                formal.append((el, "markup", False))
        # Gathered from every frame, not just main -- an error banner or
        # invalid field inside an iframe (a payment widget, say) is a
        # real validation-error state too.
        for sig in payload.get("validationSignals", []):
            validation_signals.append(f"{frame_url}:{sig}" if frame_url else sig)
        # Same reasoning as validation_signals -- a CAPTCHA embedded as a
        # same/cross-origin iframe (a login form's reCAPTCHA widget) is
        # gathered here too, not just a whole-page interstitial.
        for sig in payload.get("captchaSignals", []):
            captcha_signals.append(f"{frame_url}:{sig}" if frame_url else sig)
        if is_main:
            pool = payload["pool"]
            legacy_unclassified_raw = payload.get("legacyUnclassified", [])
    if scrolled_to is not None:
        try:
            page.evaluate("([x, y]) => window.scrollTo({left: x, top: y, behavior: 'instant'})", scrolled_to)
        except Exception:
            pass

    unclassified: list[dict] = []
    promoted: list[tuple[dict, str, bool]] = []
    disabled_raw: list[dict] = []
    if pool:
        try:
            verified = _verify_pool(page, pool)
        except Exception:
            unclassified = _aggregate_unclassified(legacy_unclassified_raw)
        else:
            verified_indices = [i for i, ok in enumerate(verified) if ok]
            outermost = _dedupe_outermost(page, verified_indices)
            choice_indices = _detect_choice_groups(page, list(outermost))
            for i in outermost:
                meta = pool[i]
                if meta.get("ariaDisabled"):
                    disabled_raw.append(meta)
                else:
                    promoted.append((meta, "handler", i in choice_indices))

    candidates: list[ElementCandidate] = []
    occluded: list[dict] = []
    seen = _Seen()
    places: dict = {}                 # signature -> every place an element of that signature was found at
    for el, via, is_choice in formal + promoted:
        place = el.pop("place", None)             # out of the element's description: it goes into its selector
        picked = el.pop("preselected", None)      # as the page was read; data only
        seen.asked = None
        cand, occ = _build_candidate(el, via, current_domain, allowed_domains, exclude_patterns, seen,
                                      is_choice=is_choice, excursion_domains=excursion_domains)
        if place is not None and seen.asked is not None:
            at = places.setdefault(seen.asked, [])
            if place not in at:
                at.append(place)
            if cand is not None:
                cand.places = at
        if cand is not None:
            cand.preselected = picked
        if regions is not None and (cand is not None or occ is not None):
            regions.note_control(el)
        # A control that is listed but not clicked has its place too: "the one in that block" must be tellable.
        where = {} if place is None else {"places": [place]}
        if el.get("dataRegion"):
            # Its signature stays out of the state's fingerprint (a data region); it is still explored, last.
            if cand is not None:
                cand.in_data_region = True
            if occ is not None:
                occ.pop("counted", None)
        if cand is not None and el.get("noClick"):
            # Never clicked, but on the page: counts in the fingerprint like a covered control, unless it is data.
            names = ", ".join(repr(regions.no_click[i]) for i in el["noClick"]) if regions is not None else ""
            occluded.append({"label": describe_action(el, None), "reason": f"in a no_click_region ({names})", **where,
                             **({} if el.get("dataRegion") else {"counted": cand})})
            continue
        if cand is not None and locales is not None:
            target = locales.target_of(el)
            if target:
                # The crawl stays inside the primary locale: a way into another one is counted, not followed. It is
                # still on the page, so it counts in the state's fingerprint (unless it is data).
                occluded.append({"label": describe_action(el, None), "locale": target,
                                 "reason": f"leads to locale {target} (not followed: the locale check covers it)", **where,
                                 **({} if el.get("dataRegion") else {"counted": cand})})
                continue
        if cand is not None:
            if block_forms and cand.risk == Risk.MUTATING and only_navigates(el) \
                    and cand.risk_reason == "matches mutating keyword 'submit'":
                cand.risk, cand.risk_reason = Risk.SAFE, ""
            if block_forms and cand.risk == Risk.SAFE:
                why = structural_form_risk(el, form_allowed)
                if why and opens_a_form(el):                 # pressed, and nothing is filled; the guard stays on
                    cand.selector = json.dumps({**el, "opensForm": True})
                elif why:
                    cand.risk, cand.risk_reason = Risk.MUTATING, f"{why} (structure, allow_mutating is false)"
                    if el.get("formKind") == "loose":
                        held.append((cand, el))
            candidates.append(cand)
        elif occ is not None:
            occluded.append({**occ, **where})
    if held:
        opened = getattr(page, "_flowscout_sockets", None)
        # a page nobody watched for sockets is taken to have one
        release_step_through(held, progress, opened is None or any(not ws.is_closed() for ws in opened))
    # priority order for exploration: safe, then mutating, then destructive.
    # Within a tier, handler-discovered candidates sort before markup ones --
    # found necessary on a real crawl: Site B's wizard cards, positioned
    # after ~13 ordinary nav links in the candidate list, never survived
    # max_breadth_per_state's truncation even after CDP correctly found
    # them, because truncation happens before anything is clicked and the
    # old order put the newly-detected content last. Handler-discovered
    # elements are exactly the ones this detection mechanism exists to
    # reach -- worth spending scarce breadth budget on first, not last.
    order = {Risk.SAFE: 0, Risk.MUTATING: 1, Risk.DESTRUCTIVE: 2}
    via_order = {"handler": 0, "markup": 1}
    candidates.sort(key=lambda c: (order[c.risk], via_order.get(c.discovered_via, 1)))
    disabled = _aggregate_unclassified(disabled_raw)
    _mark_after_choices(page, candidates)
    for el in under:
        occluded.append({"label": describe_action(el, None),
                         "reason": "obstructed by another element (a full-page overlay/modal) at click point"})
    return candidates, occluded, unclassified, disabled, validation_signals, captcha_signals


# Which of several links with one address show the recorded text: a line of what it shows, its aria-label, title or
# picture's name. A menu's link and the page's own can lead to the same place.
_SHOWING_JS = r"""(els, want) => {
    const plain = s => (s || '').replace(/\s+/g, ' ').trim();
    const shows = e => [e.innerText, ...(e.innerText || '').split('\n'), e.getAttribute('aria-label'),
                        e.getAttribute('title'), e.querySelector('img') && e.querySelector('img').alt]
        .some(v => plain(v) === want || (want.length >= 60 && plain(v).startsWith(want)));
    return els.map((e, i) => ({i, seen: e.getClientRects().length > 0, shows: !!want && shows(e)}));
}"""


def _showing(found, el_meta: dict):
    """Which of the links `found` by their address is the recorded one: the only one there is; else the one showing the
    recorded text (a visible one first); else the only visible one (a text does change: a cart's count); else the only
    one at the recorded place. Otherwise the step fails: taking the first one pressed another element."""
    try:
        found.first.wait_for(state="attached", timeout=3000)     # count() alone does not wait for the page
    except PlaywrightError:
        return found.first                                       # nothing there: the press says so itself
    if found.count() < 2:
        return found.first
    want = " ".join((el_meta.get("textSourceValue") or el_meta.get("text") or "").split())
    links = found.evaluate_all(_SHOWING_JS, want)
    visible = [x for x in links if x["seen"]]
    hits = [x for x in visible if x["shows"]] or [x for x in links if x["shows"]]
    if hits:
        return found.nth(hits[0]["i"])
    if len(visible) == 1:
        return found.nth(visible[0]["i"])
    place = el_meta.get("place")
    if place:                                                    # None: not recorded; {}: nothing named it
        regions = el_meta.get("placeRegions") or {"data": [], "noClick": []}
        there = [x["i"] for x in visible or links if found.nth(x["i"]).evaluate(_PLACE_ONE_JS, regions) == place]
        if len(there) == 1:
            return found.nth(there[0])
    raise RuntimeError(f"several links to {el_meta['href'].split('?')[0]}, none shows the recorded text")


def step_meta(replay_meta: str, place: dict | None, config: dict) -> dict:
    """A recorded step's element as the lookup needs it: with the place it was pressed at, when one was recorded."""
    meta = json.loads(replay_meta)
    if place:
        meta["place"] = place
        meta["placeRegions"] = {"data": config.get("data_regions") or [],
                                "noClick": config.get("no_click_regions") or []}
    return meta


def build_locator(page, el_meta: dict, timeout_ms: int = 8000):
    return locate(page, el_meta, timeout_ms)[0]


def locate(page, el_meta: dict, timeout_ms: int = 8000):
    """(locator, how). `how` is None unless the element had to be found by the text it shows (see
    _locate_by_text); every other lookup is by an attribute the element carries."""
    scope = page
    frame_url = el_meta.get("frameUrl")
    if frame_url:
        # Discovered inside an <iframe> (see discover_candidates' own
        # per-frame pass, Aug 2026) -- resolve the SAME frame by its
        # own URL rather than walking a chain of iframe DOM elements
        # down to it: page.frame(url=...) finds a frame anywhere in
        # the tree (any nesting depth) directly, verified live before
        # relying on it against a real cross-origin iframe. Falls back
        # to `page` itself if the frame isn't present on replay (not
        # loaded yet, or the app genuinely changed) -- every selector
        # below will then simply find nothing, a clear "not found"
        # rather than a silent wrong-frame match.
        scope = page.frame(url=frame_url) or page
    if el_meta.get("dataTest"):
        return scope.locator(f'[data-test="{el_meta["dataTest"]}"]').first, None
    if el_meta.get("id") and not id_looks_generated(el_meta["id"]):
        return scope.locator(id_selector(el_meta["id"])).first, None
    if el_meta.get("tag") == "radio":
        # Structural (type+name+value), not text: radio labels are often
        # short and generic ("Yes", "Small") -- more likely to collide
        # elsewhere on the page than a select's own dataTest/id would be,
        # so this is tried before falling all the way to text.
        return scope.locator(
            f'input[type="radio"][name="{el_meta["radioGroup"]}"][value="{el_meta["radioValue"]}"]'
        ).first, None
    if el_meta.get("tag") == "checkbox":
        return scope.locator(
            f'input[type="checkbox"][name="{el_meta["checkboxName"]}"][value="{el_meta["checkboxValue"]}"]'
        ).first, None
    if el_meta.get("tag") in ("role-checkbox", "role-radio", "role-tab"):
        # No data-test/id (handled above already) -- fall back to
        # Playwright's own accessible-name resolution via get_by_role(),
        # the same mechanism that actually located this element
        # correctly on a real site (a Radix/shadcn Checkbox with no
        # data-test/id at all, and no formal aria-labelledby/for wiring
        # to its own sibling <label> either -- verified live: get_by_role
        # found it anyway, and a subsequent .click() correctly toggled
        # its aria-checked/data-state, which raw CSS never could have).
        role = {"role-checkbox": "checkbox", "role-radio": "radio", "role-tab": "tab"}[el_meta["tag"]]
        name = el_meta.get("roleAccessibleName") or el_meta.get("text") or ""
        return scope.get_by_role(role, name=name, exact=True).first, None
    if el_meta.get("tag") == "select" and el_meta.get("selectName"):
        return _locate_named_select(scope, el_meta), None
    if el_meta.get("tag") == "select" and el_meta.get("selectOrdinal") is not None:
        return _locate_unnamed_select(scope, el_meta), None
    if el_meta.get("href"):
        return _showing(scope.locator(urlscrub.href_selector(el_meta["tag"], el_meta["href"])), el_meta), None
    source = el_meta.get("textSource")
    value = el_meta.get("textSourceValue") or el_meta["text"]
    tag = el_meta.get("tag") or "*"
    if source == "alt":
        # An icon-only control: its "text" is the <img alt> inside. The
        # element with that accessible name is the image itself, not the
        # <a> around it (an <a> without href has no role at all, so
        # get_by_role("link") finds nothing -- checked live); a click on the
        # image reaches the control around it.
        return scope.get_by_alt_text(value, exact=True).first, None
    if source == "aria-label":
        return scope.locator(f'{tag}[aria-label={_css_string(value)}]').first, None
    if source == "title":
        return scope.locator(f'{tag}[title={_css_string(value)}]').first, None
    return _locate_by_text(scope, el_meta, value, timeout_ms)


def _locate_by_text(scope, el_meta: dict, value: str, timeout_ms: int):
    """An element known only by the text it shows. In this order: its accessible role and name; then the elements
    with that text narrowed to the recorded tag (the element itself or the one the text sits inside). Nothing of
    that kind is "not found" -- the text alone is never enough: a heading with the words of a button would take
    the click. Several of that kind: the position recorded at discovery, else the first, and the step is positional.

    `value` is the full text when the recorded label was cut at 60 characters (an exact match on the cut label
    finds nothing), else the label itself; a run recorded before that was kept has only the label."""
    tag, role = el_meta.get("tag"), el_meta.get("role")
    if not tag:
        raise RuntimeError(f"not found: {value!r} was recorded without its element kind -- crawl again")
    by_tag = scope.get_by_text(value, exact=True).locator(tag_step(tag))
    by_role = scope.get_by_role(role, name=value, exact=True) if role else None
    either = by_tag if by_role is None else by_role.or_(by_tag)
    try:
        either.locator("visible=true").first.wait_for(state="visible", timeout=timeout_ms)
    except Exception:
        pass        # what is there, if anything, is counted below
    for by, found in (("role", by_role), ("tag", by_tag)):
        if found is None:
            continue
        found = found.locator("visible=true")
        matches = found.count()
        if not matches:
            continue
        index = int(el_meta.get("textIndex") or 0)
        index = index if index < matches else 0
        how = {"by": by, "kind": role if by == "role" else tag, "matches": matches, "index": index}
        return found.nth(index), how
    raise RuntimeError(f"not found: no {role or tag} showing {value!r} (recorded tag <{tag}>)")


def tag_step(tag: str) -> str:
    """From an element holding a text to the nearest one of `tag`, itself included. By local name, so that an
    element in another namespace (svg) is found as well."""
    return f"xpath=ancestor-or-self::*[local-name()='{tag}'][1]"

def id_selector(value: str) -> str:
    """`#value` when the id can be written that way. An id that starts with a digit is not a valid selector
    there (OrangeHRM: `#4F28JGFD`), and one with a dot or a colon means something else: those are matched as
    the attribute."""
    if re.fullmatch(r"-?[A-Za-z_][A-Za-z0-9_-]*", value):
        return f"#{value}"
    return f"[id={_css_string(value)}]"


def _css_string(value: str) -> str:
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _locate_named_select(scope, el_meta: dict):
    """A <select> found by its name attribute. A name is not necessarily
    unique (the same switcher in a header and a footer), so the position
    recorded at discovery is used, and a page whose number of same-named
    selects differs from the recorded one is an error, never a guess."""
    loc = scope.locator(f'select[name={_css_string(el_meta["selectName"])}]')
    recorded = int(el_meta.get("selectNameCount") or 1)
    try:
        loc.first.wait_for(state="attached", timeout=3000)     # count() alone does not wait for the page
    except Exception:
        pass
    found = loc.count()
    if found != recorded:
        raise RuntimeError(
            f"select named {el_meta['selectName']!r}: {found} found on replay, {recorded} at discovery "
            f"-- not attempted (would be a guess)")
    return loc.nth(int(el_meta.get("selectNameIndex") or 0))


def _locate_unnamed_select(scope, el_meta: dict):
    """A <select> with no data-test, usable id or name, found by its position among the page's selects. Never
    through the text of an option: two selects offering the same options would resolve to the first one,
    silently. A page whose number of selects differs from the recorded one, or whose select at that position
    does not offer the recorded value, is "not found", never a guess."""
    loc = scope.locator("select")
    try:
        loc.first.wait_for(state="attached", timeout=3000)     # count() alone does not wait for the page
    except Exception:
        pass
    found, index = loc.count(), int(el_meta["selectOrdinal"])
    recorded = el_meta.get("selectCount")          # absent in a run saved before it was kept
    if (recorded is not None and found != int(recorded)) or index >= found:
        raise RuntimeError(
            f"not found: select #{index + 1} of the page: {found} selects on replay, "
            f"{recorded if recorded is not None else 'an unrecorded number'} at discovery")
    select = loc.nth(index)
    option = select.locator(f'option[value={_css_string(el_meta.get("selectValue", ""))}]')
    try:
        option.first.wait_for(state="attached", timeout=3000)
    except Exception:
        raise RuntimeError(
            f"not found: select #{index + 1} of the page does not offer {el_meta.get('text')!r}") from None
    return select


# Wholly where no scrolling can bring it: above or left of the document (a skip link parked there until it gets
# focus), or, for a fixed element, anywhere outside the viewport.
_OUT_OF_REACH_JS = """el => {
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    if (getComputedStyle(el).position === 'fixed')
        return r.bottom <= 0 || r.right <= 0 || r.top >= innerHeight || r.left >= innerWidth;
    return r.bottom + scrollY <= 0 || r.right + scrollX <= 0;
}"""


def _focus_if_out_of_reach(loc, timeout_ms: int) -> bool:
    """Focus an element that cannot be scrolled to, before clicking it. Decided by where it is, never by what it
    says. True when it was focused; an element within reach is not touched."""
    try:
        if not loc.evaluate(_OUT_OF_REACH_JS, timeout=timeout_ms):
            return False
        loc.focus(timeout=timeout_ms)
    except PlaywrightError:
        return False        # gone or not there: the click says so
    return True


def _synth_value(name: str, type_: str, credentials: dict) -> str:
    name = name.lower()
    for key, val in credentials.items():
        if key.lower() in name:
            return val
    if type_ == "password":
        return "FlowScout!1"
    if type_ == "email" or "email" in name:
        return "flowscout_test@example.com"
    if type_ == "number" or "zip" in name or "postal" in name:
        return "12345"
    if "first" in name:
        return "Flow"
    if "last" in name:
        return "Scout"
    return "flowscout_test"


_CLOSEST_FORM_LIKE_JS = "(el) => {" + _CLOSEST_FORM_LIKE_FN_JS + " return closestFormLike(el); }"


def _closest_form_like_handle(page, el_meta: dict):
    """Resolves el_meta's own container -- a real <form> ancestor if
    one exists, else the closest ancestor that actually contains a real
    input/select/textarea (see _CLOSEST_FORM_LIKE_JS's own comment).
    Returns None if the target can't be located at all, or has no such
    container (a bare button with no nearby fields, correctly nothing
    to fill)."""
    try:
        target_handle = build_locator(page, el_meta, timeout_ms=2000).element_handle(timeout=2000)
    except Exception:
        return None
    if target_handle is None:
        return None
    try:
        container = target_handle.evaluate_handle(_CLOSEST_FORM_LIKE_JS)
        return container.as_element()
    except Exception:
        return None


_NON_SUBMIT_TAGS = {"li", "ul", "ol", "canvas", "svg"}


def _is_non_submit_control_in_loose_container(container, el_meta: dict) -> bool:
    """True when `el_meta` can't plausibly be a form's submit control AND
    the "form" it was matched to is only closestFormLike()'s loose
    fallback (an ancestor that merely CONTAINS some input), not a real
    <form>. Found live on OrangeHRM (reported by a LinkedIn user's run,
    reproduced against the public demo): the sidebar menu holds a Search
    box, so every menu link -- and the user-dropdown -- counted as
    "submitting" that sidebar. Clicking "Admin" first typed
    "flowscout_test" into the Search box, which filters the menu live,
    which removed the very link about to be clicked: Locator.click
    timed out on Admin, PIM, Leave... every time, and the crawl spent
    its budget on the resulting error flows.

    A navigational link (a real href), a list item, or a graphic
    (canvas/svg) never submits anything -- a form is submitted by a
    button-like control. A real <form> is left alone entirely (a link
    inside one is still rare but not this bug), and so is an <a> with no
    real href (`href="#"`, `javascript:` -- a common "submit link")."""
    tag = (el_meta.get("tag") or "").lower()
    href = (el_meta.get("href") or "").strip()
    if tag == "a":
        looks_navigational = bool(href) and href != "#" and not href.lower().startswith("javascript:")
        if not looks_navigational:
            return False
    elif tag not in _NON_SUBMIT_TAGS:
        return False
    try:
        return not container.evaluate("e => e.tagName.toLowerCase() === 'form'")
    except Exception:
        return False


def _is_beside_the_send_control(container, el_meta: dict) -> bool:
    """A plain element (a card, a tile, a row) in a form that shows a send button of its own is not the sender:
    pressing it chooses something. Without such a button the plain element may well be what sends, and stays so.
    A custom element is left alone: it may stand for a send button the page hides."""
    tag = (el_meta.get("tag") or "").lower()
    if tag in ("button", "input", "a", "select", "textarea", "label") or "-" in tag or el_meta.get("role") == "button":
        return False
    try:
        return container.evaluate("""f => [...f.querySelectorAll(
            'button:not([type]), button[type="submit" i], input[type="submit" i], input[type="image" i]')]
            .some(b => b.getClientRects().length > 0 && getComputedStyle(b).visibility !== 'hidden')""")
    except Exception:
        return False


_ID_INTERLEAVED_DIGIT_RE = re.compile(r"[A-Za-z][0-9][A-Za-z]")
_ID_LOWER_WORD_RE = re.compile(r"[a-z]{4,}")
_ID_CAMEL_WORD_RE = re.compile(r"[A-Z]?[a-z]{2,}")


def id_looks_generated(value: str) -> bool:
    """Whether an element `id` looks machine-generated per page load
    (a chart library's `xyKbEpDm`, `A3RHS-sP`) rather than authored.
    Such an id is a poisonous locator AND a poisonous signature: a fresh
    browser context re-rolls it, so a replay's `#id` selector times out
    and the same state fingerprints differently on every visit (found
    live on OrangeHRM: dashboard chart <canvas> elements produced 4 of a
    reported run's 5 click timeouts, plus phantom duplicate states).

    A shape heuristic, deliberately conservative -- 6..16 characters of
    [A-Za-z0-9_-] only, and either (a) a digit sandwiched between
    letters (`Yw9o2G97`), or (b) mixed case with no camelCase words
    (`rEcis_IZ`, `THYtyqxh`). Ordinary authored ids (`user-name`,
    `shopping_cart_link`, `loginButton`, `getUserId`, `btnSubmit2`) are
    exempt: single-case, hyphen/underscore-separated words, or at least
    two real camelCase words. A rare false positive only demotes the id
    below href/text in build_locator, or reports an id-only element as
    "no reliable locator" -- visible in the report, never a silent skip."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{6,16}", value or ""):
        return False
    if _ID_INTERLEAVED_DIGIT_RE.search(value):
        return True
    if not (re.search(r"[a-z]", value) and re.search(r"[A-Z]", value)):
        return False
    if any(re.search(r"[aeiou]", run) for run in _ID_LOWER_WORD_RE.findall(value)):
        return False
    words = [w for w in _ID_CAMEL_WORD_RE.findall(value) if re.search(r"[aeiouAEIOU]", w)]
    return len(words) < 2


_SELECT_STATE_JS = """(s) => {
    const usable = (o) => o && !o.disabled && !(o.parentElement && o.parentElement.disabled) && o.value !== '';
    return {keeps: usable(s.options[s.selectedIndex]), value: s.value,
            first: Array.from(s.options).findIndex(usable)};
}"""


def _configured_value(match_key: str, credentials: dict) -> str | None:
    """The value `credentials` names for a field, or None: the operator's word beats what the page holds."""
    name = match_key.lower()
    return next((val for key, val in credentials.items() if key.lower() in name), None)


_REQUIRED_BOXES_JS = """f => {
    const label = e => ((e.labels && e.labels[0] && e.labels[0].innerText) || '').trim();
    const need = e => (e.required || e.getAttribute('aria-required') === 'true') && !e.checked
        && e.getClientRects().length > 0;
    const out = [], groups = new Set();
    for (const e of f.querySelectorAll('input[type=checkbox], input[type=radio]')) {
        const key = e.type === 'radio' ? e.name : '';
        if (key && (groups.has(key) || f.querySelector(`input[type=radio][name="${CSS.escape(key)}"]:checked`))) continue;
        if (!need(e)) continue;
        if (key) groups.add(key);
        e.click();
        if (e.checked) out.push({name: e.name || e.id || '', label: label(e) || e.value || 'checked'});
    }
    return out;
}"""


def _tick_required(container, ticked: list | None) -> None:
    """The required boxes and radio groups of the form that nothing has chosen yet: tick the box, pick the first
    radio. A consent box is among them, which is why each is named in the step."""
    try:
        got = container.evaluate(_REQUIRED_BOXES_JS)
    except Exception:
        return
    if ticked is not None:
        ticked.extend(got)


# One-pixel PNG, for a file field that takes images only.
_PNG = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000" "1f15c489"
                     "0000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")
_OF_TYPE = {"date": "2026-01-15", "time": "12:00", "month": "2026-01", "week": "2026-W03",
            "datetime-local": "2026-01-15T12:00", "url": "https://example.com", "number": "12345"}


def typed_value(type_: str, low: str | None, high: str | None) -> str | None:
    """A value of the field's type inside its `min` / `max`; None for a type that takes free text."""
    value = _OF_TYPE.get(type_)
    if value is None:
        return None
    if type_ == "number":
        try:
            n = float(value)
            if low not in (None, ""):
                n = max(n, float(low))
            if high not in (None, ""):
                n = min(n, float(high))
            return str(int(n)) if n == int(n) else str(n)
        except ValueError:
            return value
    if type_ == "url":
        return value
    if low and value < low:                      # these forms of date and time sort as text
        value = low
    if high and value > high:
        value = high
    return value


_REFUSED_JS = "e => !!(e.validity && (e.validity.patternMismatch || e.validity.tooShort || e.validity.tooLong))"
_OTHERS = ("flowscout1", "flowscout", "12345", "555-1234567", "5551234567", "AB12345")


def _fit_own_rules(field) -> str | None:
    """When the field's own `pattern` or length refuses the value just typed, the first plain value it takes."""
    if not field.evaluate(_REFUSED_JS):
        return None
    low = field.get_attribute("minlength")           # (the browser itself cuts a value at `maxlength`)
    for value in _OTHERS:
        if low and low.isdigit() and len(value) < int(low):
            value = (value * int(low))[:int(low)]
        field.fill(value)
        if not field.evaluate(_REFUSED_JS):
            return value
    return None                       # nothing plain fits: the page's own message says so


def _attach_file(field) -> bool:
    """A small dummy file, only where the form requires one."""
    if field.get_attribute("required") is None and field.get_attribute("aria-required") != "true":
        return False
    accept = (field.get_attribute("accept") or "").lower()
    image = "image" in accept or ".png" in accept
    field.set_input_files({"name": "flowscout.png" if image else "flowscout.txt",
                           "mimeType": "image/png" if image else "text/plain",
                           "buffer": _PNG if image else b"flowscout"})
    return True


def _field_match_key(field) -> str:
    """Every attribute a credential's name is matched against."""
    return " ".join(filter(None, [
        field.get_attribute("name"), field.get_attribute("id"), field.get_attribute("placeholder"),
        field.get_attribute("data-test") or field.get_attribute("data-testid")]))


def _sign_in_gaps(container, credentials: dict) -> list[str]:
    """The fields of a sign-in form (one with a password field) that would get a made-up or an empty value; [] for any
    other form. A field the page filled itself is not one: it is left as it is."""
    try:
        if not any(f.is_visible() for f in container.query_selector_all("input[type=password]")):
            return []
        fields = container.query_selector_all("input, textarea")
    except Exception:
        return []
    gaps = []
    for field in fields:
        try:
            if ((field.get_attribute("type") or "text").lower()
                    in ("submit", "button", "checkbox", "radio", "hidden", "file", "image", "reset")
                    or not field.is_visible()):
                continue
            key = _field_match_key(field)
            configured = _configured_value(key, credentials)
            if str(configured) == "" if configured is not None else not field.input_value().strip():
                gaps.append(field.get_attribute("name") or field.get_attribute("id")
                            or field.get_attribute("placeholder") or "input")
        except Exception:
            continue
    return gaps


def fill_enclosing_form(page, el_meta: dict, credentials: dict, kept: dict | None = None,
                        ticked: list | None = None, made_up: list | None = None) -> dict | None:
    """Best-effort: fill the EMPTY visible fields of the form
    (or form-LIKE container -- see _closest_form_like_handle) that
    contains the target element, using config credentials where the
    field name matches, else a synthetic safe value. Mirrors the spec's
    'boundary/valid-value' idea in its simplest form for M0.

    A field (or select) that already holds a value is left alone unless
    `credentials` names it: typing over what the page filled in replaced a
    valid card number with a dummy and stopped the order. `kept`, when
    given, collects {field_name: value} of those left alone -- for counting
    and for redacting validation messages; the values are never written.

    Returns None if `el_meta` isn't actually a submit control (so the
    caller knows this wasn't a form submission at all -- e.g. a "Cancel"
    button with type="button" inside a REAL form shouldn't be
    mislabeled as submitting it), otherwise a {field_name: value_used}
    summary (values masked for password fields) so the report can say
    what was filled, which matters most for login steps.

    A sign-in form with a field the persona has no value for is not filled and raises personas.NoCredentials, unless
    the persona is a declared guest; `made_up` then collects the names of the fields a guest's made-up values went in.
    A plain link inside such a form sends nothing: None.
    """
    if not el_meta.get("inForm") or el_meta.get("opensForm") or el_meta.get("type") in (
            "select-option", "radio-choice", "checkbox-toggle",
            "role-radio-choice", "role-checkbox-toggle", "role-tab-choice"):
        return None
    container = _closest_form_like_handle(page, el_meta)
    if container is None:
        return {}
    if el_meta.get("released"):
        return None                        # pressed as it stands: nothing is typed (release_step_through)
    if _is_non_submit_control_in_loose_container(container, el_meta) or _is_beside_the_send_control(container, el_meta):
        return None
    if el_meta.get("type") == "button":
        # type="button" is ambiguous on its own -- inside a REAL <form>
        # it's very likely a genuine Cancel/decorative control (the
        # form's own submit would ordinarily be type="submit", or a
        # bare <button> which defaults to submit). But when there's no
        # real <form> at all -- closestFormLike's own fallback to a
        # plain container -- type="button" is often the ONLY way a
        # modern JS app marks its actual submit action, precisely to
        # suppress native submission and handle it in JS instead.
        # Found live: a formless React-style login (a <div> wrapping
        # two inputs and a type="button" submit) was clicked with both
        # fields still empty, every time, because this guard treated
        # every type="button" as "not a submission" unconditionally.
        # Only exclude it when a genuine <form> exists to make "Cancel"
        # a meaningful alternative to begin with.
        try:
            is_real_form = container.evaluate("e => e.tagName.toLowerCase() === 'form'")
        except Exception:
            is_real_form = False
        if is_real_form:
            return None
    gaps = _sign_in_gaps(container, credentials)
    if gaps:
        if _is_plain_link(el_meta):
            return None
        if not getattr(credentials, "guest", False):
            raise NoCredentials(gaps)
        if made_up is not None:
            made_up.extend(gaps)
    _tick_required(container, ticked)
    try:
        fields = container.query_selector_all("input, select, textarea")
    except Exception:
        return {}
    summary: dict[str, str] = {}
    for field in fields:
        try:
            tag = field.evaluate("e => e.tagName.toLowerCase()")
            type_ = (field.get_attribute("type") or "text").lower()
            if type_ in ("submit", "button", "checkbox", "radio", "hidden"):
                continue
            data_test = field.get_attribute("data-test") or field.get_attribute("data-testid") or ""
            name = (field.get_attribute("name") or field.get_attribute("id")
                     or field.get_attribute("placeholder") or data_test or "")
            display_name = name or tag
            # match_key -- NOT just `name` above -- is what credentials
            # actually get matched against (see _synth_value). Found
            # directly from a live question: a real config used
            # "username" as its credential key, saucedemo's real field
            # is name="user-name"/id="user-name" (the hyphen defeats a
            # substring match against "username"), and its OWN
            # data-test="username" -- exactly what a QA engineer looks
            # at first in devtools -- was silently never even consulted,
            # so the login field got filled with the generic synthetic
            # fallback instead, and every login attempt failed the same
            # way. `name` above still picks ONE attribute (preferring
            # name/id/placeholder, for the label shown in the report),
            # but matching now considers all of them together, not just
            # whichever one happened to win that preference order.
            match_key = _field_match_key(field)
            configured = _configured_value(match_key, credentials)
            if tag == "select":
                state = field.evaluate(_SELECT_STATE_JS)
                if configured is not None:
                    try:
                        field.select_option(value=str(configured), timeout=1000)
                    except Exception:
                        field.select_option(label=str(configured), timeout=1000)
                elif state["keeps"]:
                    if kept is not None:
                        kept[display_name] = state["value"]
                    continue
                elif state["first"] >= 0:
                    field.select_option(index=state["first"])
                else:
                    continue
                summary[display_name] = "(selected)"
            else:
                if configured is None:
                    held = field.input_value()
                    if held.strip():
                        if kept is not None:
                            kept[display_name] = held
                        continue
                if type_ == "file":
                    if configured is None and _attach_file(field):
                        summary[display_name] = "(file)"
                    continue
                value = None if configured is not None else typed_value(
                    type_, field.get_attribute("min"), field.get_attribute("max"))
                if value is None:
                    value = _synth_value(match_key, type_, credentials)
                field.fill(value)
                if configured is None:
                    value = _fit_own_rules(field) or value
                summary[display_name] = "•" * min(len(value), 10) if type_ == "password" else value
        except Exception:
            continue  # non-fatal: leave field as-is, action may still succeed or will error visibly
    return summary


def _wait_for_render(page, timeout_ms: int = 5000):
    """Bounded wait for in-flight network activity to quiet down --
    catches a modern SPA's OWN async data-fetch-then-render cycle (an
    authenticated app's dashboard/nav that only appears once a client-
    side XHR/fetch resolves), which neither page.wait_for_load_state
    ("load") (fires once the initial HTML/JS/CSS finishes loading --
    well BEFORE the app's own JS has fetched and rendered anything) nor
    _settle() below (CSS animations only, not an XHR-driven re-render
    with no animation involved at all) accounts for. Found directly
    from a live question, verified live: a real production SPA
    (OrangeHRM, Vue-based, not a local fixture) showed 0 real
    candidates 200ms after its own dashboard's `load` event fired --
    the nav genuinely hadn't rendered yet -- and 34 after roughly 3
    seconds.

    Deliberately called ONLY when discovery already came back with
    NOTHING at all (see crawler.py's _discover_state), not
    unconditionally after every navigation/click -- tried that first
    and reverted it after measuring the real cost: saucedemo.com's own
    ordinary background traffic (analytics, unrelated to anything worth
    crawling) alone takes ~2.7s to naturally go network-idle, so calling
    this after every single action would have taxed EVERY crawl by
    seconds per step for a problem specific to pages that render
    late, not a general one. Confining it to "discovery found literally
    nothing" means an ordinary, already-rendered page never pays this
    cost at all, while a genuinely slow-rendering one gets exactly the
    extra wait it needs. Bounded (not a hard requirement) for the same
    reason every other grace period in this codebase is: a page with
    continuous background activity (polling, a websocket) would never
    go network-idle at all, and this has to degrade to "proceed
    anyway, still nothing found", not hang the crawl."""
    try:
        page.wait_for_load_state("networkidle", timeout=timeout_ms)
    except Exception:
        pass


def _settle(page, max_wait_ms: int = 1500):
    """Wait for in-flight CSS transitions/animations to finish (e.g. a
    slide-out menu closing) instead of a flat sleep. A fixed sleep either
    undershoots real transitions (saucedemo's menu takes 500ms -- a 250ms
    sleep catches it mid-slide and misreads its links as on-screen) or
    wastes time overshooting fast ones. Guarded by max_wait_ms so a looping
    animation (e.g. a spinner) can't hang the crawl."""
    try:
        page.evaluate(
            """(maxWait) => new Promise(resolve => {
                // A transition triggered by this click's class/style change isn't
                // necessarily registered in getAnimations() yet on the very next
                // tick -- the browser needs a style recalc first. Two rAFs give
                // it that frame before we ask what's actually running.
                requestAnimationFrame(() => requestAnimationFrame(() => {
                    Promise.race([
                        Promise.all(document.getAnimations().map(a => a.finished.catch(() => {}))),
                        new Promise(res => setTimeout(res, maxWait)),
                    ]).then(resolve);
                }));
            })""",
            max_wait_ms,
        )
    except Exception:
        pass
    page.wait_for_timeout(80)  # let layout/paint flush after animations resolve


def _read_choice_state(page, el_meta: dict) -> dict[str, str]:
    """Read-only: which radio option is currently selected (per group)
    and which checkboxes are currently checked, in the same form
    el_meta's own submit control belongs to -- recorded for the flow's
    label even for parameters this specific DFS path never explicitly
    clicked. A submitted form's real values shouldn't be invisible just
    because nothing on this particular path happened to touch them --
    they still carry SOME state, the page's own default, and that's what
    actually got submitted.

    Deliberately kept separate from fill_enclosing_form's own summary
    (see perform_action): that one becomes Transition.form_fields, which
    M4's codegen turns into `.fill()` calls -- and `.fill()` raises on a
    radio/checkbox input. This is display-only and never reaches
    form_fields."""
    if not el_meta.get("inForm"):
        return {}
    try:
        container = _closest_form_like_handle(page, el_meta)
        if container is None:
            return {}
        result = container.evaluate("""(formEl) => {
            // Same label lookup as inputLabelText() in _DISCOVER_JS: a
            // label[for=id] first, but real markup (e.g. httpbin's own
            // pizza form) commonly wraps the input in <label> instead of
            // using for/id at all -- checked.closest('label') has to be
            // tried too, or this silently falls back to the raw value
            // attribute ("small") instead of the display text ("Small").
            function labelFor(el) {
                if (el.id) {
                    const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                    if (lbl) return (lbl.innerText || '').trim();
                }
                const wrapping = el.closest('label');
                return wrapping ? (wrapping.innerText || '').trim() : '';
            }
            const out = {};
            const seenGroups = new Set();
            for (const el of formEl.querySelectorAll('input[type=radio]')) {
                const name = el.name || '';
                if (!name || seenGroups.has(name)) continue;
                seenGroups.add(name);
                const checked = formEl.querySelector(`input[type=radio][name="${CSS.escape(name)}"]:checked`);
                if (!checked) continue;
                out[name] = (labelFor(checked) || checked.value || '').slice(0, 40);
            }
            for (const el of formEl.querySelectorAll('input[type=checkbox]')) {
                if (!el.checked) continue;
                const name = el.name || el.id || '';
                if (!name) continue;
                out[name] = (labelFor(el) || el.value || 'checked').slice(0, 40);
            }
            return out;
        }""")
        return result or {}
    except Exception:
        return {}


def _capture_nav_status(page):
    """Registers a response listener that records the main document's
    own HTTP status (not a sub-resource's -- an image/CSS/XHR loading
    alongside the real navigation isn't what this is asking about),
    last-one-wins if a redirect chain fires more than one (the final
    destination's status is what matters, not an intermediate 30x).
    Returns (holder_dict, remove_fn) -- read holder["status"] after
    whatever action might have triggered a navigation, then always call
    remove_fn() so the listener doesn't keep firing for later, unrelated
    actions on the same page.

    Purely a side channel: never raises, never affects control flow --
    a click's own failure (element not actionable, timeout) still
    propagates exactly as it did before this existed. Added directly
    from a live question: a same-domain link landing on a 404 was
    previously indistinguishable, in every way, from a normal page."""
    holder = {"status": None}

    def _on_response(resp):
        try:
            if resp.request.resource_type == "document" and resp.frame == page.main_frame:
                holder["status"] = resp.status
        except Exception:
            pass  # a torn-down frame/request mid-navigation -- not worth this any attention

    page.on("response", _on_response)
    return holder, lambda: page.remove_listener("response", _on_response)


def _capture_dialog(page):
    """Registers a dialog listener for the duration of one action --
    catches alert()/confirm()/prompt()/beforeunload triggered by the
    click itself. Playwright's own documented default with NO listener
    at all is to silently auto-dismiss every dialog -- found live that
    this makes a "Delete" button gated behind `confirm("Are you
    sure?")` LOOK like an ordinary, inert click: the confirm always
    resolves to Cancel, nothing on the page changes, and the crawler
    records a completely unremarkable "revisit", with zero signal that
    a real, consequential dialog even existed.

    ACCEPTS every dialog instead of the previous silent-dismiss
    default -- deliberately, not a softer default: risk classification
    and `allow_mutating` already decided, before this click ever
    happened, whether this specific action was safe/acceptable to
    perform at all (see risk.py). A confirm() the app shows immediately
    afterward is procedurally part of THAT SAME action, not a separate
    decision point -- auto-rejecting it would silently prevent an
    already-opted-into mutating action from ever actually completing,
    the opposite of what allow_mutating=true is FOR. `dialog.accept()`
    on a prompt() uses whatever default text the dialog itself offers
    (Playwright's own behavior), not a synthesized value.

    Returns (holder_dict, remove_fn) -- read holder["messages"] (a
    list of "type: message" strings, ordinarily zero or one) after the
    action, then always call remove_fn()."""
    holder = {"messages": []}

    def _on_dialog(dialog):
        try:
            holder["messages"].append(f"{dialog.type}: {dialog.message}")
        except Exception:
            pass
        try:
            dialog.accept()
        except Exception:
            pass  # already handled by another listener, or the page tore down mid-dialog

    page.on("dialog", _on_dialog)
    return holder, lambda: page.remove_listener("dialog", _on_dialog)


def _capture_new_page(page):
    """Registers a listener for a new page/tab opening as a direct
    result of one action (a target="_blank" link, window.open(), ...)
    -- previously completely invisible: the crawler always keeps
    looking at the SAME page object it started the replay with, so a
    spawned tab's own URL never changes anything the crawler can see.
    The click gets recorded as an ordinary "revisit" (identical
    fingerprint, nothing about THIS page changed) -- indistinguishable
    from a genuinely inert click, even though a whole new page just
    opened.

    Does NOT follow the new tab -- a much bigger architectural change
    (this crawler explores exactly one page per replay path); this
    only reports that one appeared and where it pointed, so the report
    at least states the fact instead of staying silent. The spawned
    page closes on its own when the browser context itself does, at
    the end of this replay -- no separate cleanup needed here.

    Returns (holder_dict, remove_fn) -- read holder["url"] after the
    action, then always call remove_fn()."""
    holder = {"url": None}

    def _on_page(new_page):
        if holder["url"] is not None:
            return  # first one wins -- extra popups from the same click aren't this signal's job
        try:
            new_page.wait_for_load_state("load", timeout=3000)
        except Exception:
            pass
        try:
            holder["url"] = new_page.url
        except Exception:
            pass

    page.context.on("page", _on_page)
    return holder, lambda: page.context.remove_listener("page", _on_page)


class ActionOutcome(NamedTuple):
    """What perform_action observed for one action -- named fields so a
    caller can't mix up positions (see perform_action's docstring for
    what each one means)."""
    fill_summary: dict | None
    choice_state: dict
    response_status: int | None
    dialog_message: str
    opened_new_page: str | None
    # XHR/fetch calls this action caused (api_calls.py) -- None when no
    # recorder was passed (not recorded), [] when recorded and none fired.
    api_calls: list | None = None
    api_calls_truncated: bool = False
    # Trace ids of the requests this action caused (trace_propagation.py) --
    # None when propagation wasn't on, [] when on and nothing was tagged --
    # and how the trace context was supplied ("injected", "app-sampled", ...).
    trace_ids: list | None = None
    trace_note: str = ""
    own_trace_id: str = ""      # the id FlowScout generated, when any request carried it
    # A form submission only (step_effect.py): the fields left as the page had them ({name: value}, never written),
    # the evidence of what the click did (None = not watched) and the validation signals from before the step.
    kept: dict | None = None
    effect: "Effect | None" = None
    validation_before: list | None = None
    located: dict | None = None     # how the element was found when only its text could find it (locate)
    focused_first: bool = False     # it was out of reach of scrolling and got focus before the click
    click_ms: int | None = None     # click (or selection, or direct navigation) until the page stopped changing
    place: dict | None = None           # where the pressed element sits (_PLACE_FN_JS); None: not read
    left: object = None                 # a watched replay only: what the step left behind (effects.StepEffects)
    made_up: list | None = None         # a guest's sign-in form: the fields that got made-up values


def _noop():
    return None


def _capture_trace_context(page, injector):
    """Register / act / remove, fifth of its kind: for the duration of ONE
    action, tag same-domain document/xhr/fetch requests with a W3C trace
    context (trace_propagation.TraceInjector) and watch for redirects of
    tagged requests. A context-level route (not page-level) so a popup
    and service-worker requests are covered. Returns remove_fn; with no
    injector nothing is registered at all -- not even a route, because
    routing has side effects (the HTTP cache is off while it's active and
    CORS preflight is skipped) that must not apply when propagation is off."""
    if injector is None:
        return _noop
    context = page.context

    sessions: list = []                 # CDP sessions, one per page seen (the tab and its popups)
    watcher = HopWatcher(injector.allowed_domains)

    def _watch(pg) -> None:
        """Read the Network events of one page. Playwright's own request events, with a route
        installed, sometimes lose a redirect hop; the browser's events do not."""
        try:
            cdp = context.new_cdp_session(pg)
            n = len(sessions)
            cdp.on("Network.requestWillBeSent", lambda e, n=n: watcher.on_sent(e, n))
            cdp.on("Network.responseReceived", lambda e, n=n: watcher.on_response(e, n))
            cdp.on("Network.loadingFinished", lambda e, n=n: watcher.on_end(e, n))
            cdp.on("Network.loadingFailed", lambda e, n=n: watcher.on_end(e, n))
            sessions.append(cdp)
            cdp.send("Network.enable")
        except Exception:               # no CDP for this page: Playwright's events are all there is
            pass

    def _on_page(new_page) -> None:     # a popup (an OAuth sign-in window) opened during the action
        _watch(new_page)

    def _flush() -> None:
        for cdp in list(sessions):
            try:
                cdp.send("Runtime.getIsolateId")
            except Exception:
                pass

    guard = guard_of(context)

    def _remove():
        if guard is not None:
            guard.clear_delegate()
        else:
            try:
                context.unroute("**/*", injector.handle, behavior="wait")
            except Exception:
                # Older Playwright (no `behavior`) or a failure while waiting for
                # a running handler: ask once more, without waiting, so a route
                # is never left behind just because the patient form failed.
                try:
                    context.unroute("**/*", injector.handle)
                except Exception:
                    pass
        try:
            context.remove_listener("page", _on_page)
        except Exception:
            pass
        if sessions:
            # The waiting is done by the step's one wait (_wait_for_api_calls, which asks
            # `_remove.pending` too); here the hops that arrived are read, then let go.
            try:
                injector.finish_hops(watcher, page, flush=_flush, max_ms=0)
            except Exception:
                pass
            for cdp in sessions:
                try:
                    cdp.detach()
                except Exception:
                    pass
            sessions.clear()
        try:
            context.remove_listener("request", injector.on_request)
        except Exception:
            pass
    # Registered AFTER _remove exists so a failure half-way (route added,
    # listener not) takes the route back out instead of leaking it.
    try:
        if guard is not None:
            guard.set_delegate(injector.handle)     # the guard's handler stays the only one: it decides first
        else:
            context.route("**/*", injector.handle)
        context.on("request", injector.on_request)
        context.on("page", _on_page)
        _watch(page)
    except BaseException:
        _remove()
        raise
    _remove.pending = lambda: watcher.pending(injector.tagged_urls()) if sessions else 0
    return _remove


def _trace_fields(injector) -> tuple[list | None, str, str]:
    if injector is None:
        return None, "", ""
    return list(injector.trace_ids), injector.note(), injector.own_trace_id


def _capture_api_calls(page, recorder):
    """Fourth listener of the register / act / remove shape: feeds every
    request/response/requestfailed event of ONE action to `recorder`
    (api_calls.ApiCallRecorder). Returns remove_fn; with no recorder it
    registers nothing and the returned remove is a no-op, so non-recorded
    steps pay nothing. Purely a side channel -- the recorder swallows its
    own errors, nothing here can change what the action does."""
    if recorder is None:
        return _noop

    def _remove():
        for event, handler in (("request", recorder.on_request), ("response", recorder.on_response),
                               ("requestfailed", recorder.on_failed)):
            try:
                page.remove_listener(event, handler)
            except Exception:
                pass
    try:
        page.on("request", recorder.on_request)
        page.on("response", recorder.on_response)
        page.on("requestfailed", recorder.on_failed)
    except BaseException:
        _remove()               # a half-registered set must not stay attached
        raise
    return _remove


DEFAULT_API_WAIT_MS = API_WAIT_MS # crawl; a rerun asks for more (limits.api_wait_ms, see crawler.py)
MAX_API_WAIT_MS = 120_000


def api_wait_ms_from(config: dict) -> int:
    """`limits.api_wait_ms`: the one ceiling of the wait after a step for the requests it
    started (API calls and redirect hops, see _wait_for_api_calls). Not a pause: the wait
    ends as soon as nothing is pending. 0 turns the wait off. An invalid value is an error,
    not a silent default: a ceiling that quietly stayed at 1500 would make the setting lie."""
    value = (config.get("limits") or {}).get("api_wait_ms", DEFAULT_API_WAIT_MS)
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_API_WAIT_MS:
        raise ValueError(f"limits.api_wait_ms must be a whole number of milliseconds from 0 to {MAX_API_WAIT_MS}, "
                         f"got {value!r}")
    return value


DEFAULT_STABLE_QUIET_MS = STABLE_QUIET_MS  # see stable_quiet_ms_from and ROADMAP "Waiting for the page to stop changing"


def stable_quiet_ms_from(config: dict) -> int:
    """`limits.stable_quiet_ms`: how long the page must stay unchanged (URL, title, number of interactive
    elements) after a step before the step is read. It is a part of the SAME wait as
    the API calls and under the SAME ceiling (`limits.api_wait_ms`), so it cannot be longer than that
    ceiling: a window that can never fit would end every step at the ceiling. 0 turns the check off.

    It has to be longer than the slowest start of a client-side route change (measured on the live site,
    see ROADMAP): the window only catches a change that begins INSIDE it. A change that begins later is
    not caught by this method at all."""
    ceiling = api_wait_ms_from(config)
    limits = config.get("limits") or {}
    if "stable_quiet_ms" not in limits:
        # Not set: the default, cut to a ceiling set lower than it (a config that turned the wait off, or
        # kept it short, from before this setting existed, must keep running as it was configured).
        return min(DEFAULT_STABLE_QUIET_MS, ceiling)
    value = limits["stable_quiet_ms"]
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_API_WAIT_MS:
        raise ValueError(f"limits.stable_quiet_ms must be a whole number of milliseconds from 0 to {MAX_API_WAIT_MS}, "
                         f"got {value!r}")
    if value > ceiling:
        raise ValueError(f"limits.stable_quiet_ms ({value}) is longer than the ceiling of the wait after a step, "
                         f"limits.api_wait_ms ({ceiling}): the page could never be seen as stable. Raise the "
                         "ceiling or shorten the window; 0 turns the check off.")
    return value


SIGNATURE_PARTS = ("url", "title", "interactive")

# The page's signature: no text, and no count of all elements (the private site moves that one by 1 for 1.4 s after every
# load, see ROADMAP): a clock, a rotating quote or a small animation does not keep it changing.
_PAGE_SIGNATURE_JS = """() => {
    return [location.href, document.title,
            document.querySelectorAll('a[href],button,input,select,textarea,[role],[onclick],[tabindex]').length];
}"""


def _page_signature(page):
    """The signature, or None while the page cannot be read (a navigation is replacing the document):
    the caller treats that as a change."""
    try:
        return tuple(page.evaluate(_PAGE_SIGNATURE_JS))
    except Exception:
        return None


def note_settle(settle: dict | None, quiet_ms: int, unsettled_parts: tuple | None) -> None:
    """Count one step into the run's `settle` summary: `unsettled_parts` is None when the page was stable (or the
    wait ended for another reason), else the parts of the signature still changing at the ceiling."""
    if settle is None:
        return
    settle["quiet_ms"] = quiet_ms
    settle["steps"] = settle.get("steps", 0) + 1
    if unsettled_parts is not None:
        settle["unsettled"] = settle.get("unsettled", 0) + 1
        parts = settle.setdefault("parts", {})
        for part in unsettled_parts:
            parts[part] = parts.get(part, 0) + 1


def _wait_for_api_calls(page, recorder, max_wait_ms: int = DEFAULT_API_WAIT_MS, poll_ms: int = 50,
                        quiet_ms: int = 300, also_pending=None, stable_ms: int = 0, settle: dict | None = None) -> None:
    """After _settle (which only waits for CSS animations, not the
    network): wait until this action's own tracked XHR/fetch requests are
    all answered AND have been quiet for quiet_ms, up to max_wait_ms (a
    ceiling, not a fixed pause). Not a network-idle wait -- third party
    analytics and polling outside allowed_domains don't count, and a step
    that fired nothing tracked returns immediately. The quiet period is
    what catches a request waterfall (see ApiCallRecorder.settled).
    Anything still pending at the ceiling is recorded as "pending", not
    failed.

    `also_pending` (a callable returning how many tagged requests may still redirect, see
    _capture_trace_context) is part of the SAME wait under the SAME ceiling: the redirect
    watch is not a second wait after this one, or the step could take twice max_wait_ms.

    `stable_ms` (limits.stable_quiet_ms) is a third condition of the same loop: the page's signature
    (_PAGE_SIGNATURE_JS) has not changed for that long. A client-side route change, a language switch or a
    redirect that has not started yet is not "pending" for any of the other two, and `load` has already
    fired for it. At the ceiling, the parts of the signature that changed within the last window are
    counted into `settle` (note_settle). 0 = not checked."""
    if recorder is None and also_pending is None and not stable_ms:
        return
    start = time.monotonic()
    deadline = start + max_wait_ms / 1000
    last_sig = _page_signature(page) if stable_ms else None
    changed_at = [start] * len(SIGNATURE_PARTS)        # when each part last differed from the sample before
    stable_now = not stable_ms
    while time.monotonic() < deadline:
        now = time.monotonic()
        if stable_ms:
            sig = _page_signature(page)
            for i in range(len(SIGNATURE_PARTS)):
                if sig is None or last_sig is None or sig[i] != last_sig[i]:
                    changed_at[i] = now
            last_sig = sig
            stable_now = sig is not None and now - max(changed_at) >= stable_ms / 1000
        calls_settled = recorder is None or recorder.settled(quiet_ms / 1000)
        hops_settled = also_pending is None or not _safe_count(also_pending)
        if calls_settled and hops_settled and stable_now:
            break
        try:
            page.wait_for_timeout(poll_ms)
        except Exception:
            return
    if recorder is not None and max_wait_ms and time.monotonic() >= deadline:
        recorder.give_up(max_wait_ms / 2000)          # half the ceiling: it was there for most of the wait
    if stable_ms:
        if stable_now:
            note_settle(settle, stable_ms, None)
        else:
            now = time.monotonic()
            recent = tuple(part for part, at in zip(SIGNATURE_PARTS, changed_at) if now - at < stable_ms / 1000)
            note_settle(settle, stable_ms, recent or ("unreadable",))


def _safe_count(fn) -> int:
    try:
        return fn()
    except Exception:
        return 0


def _api_fields(recorder, injector=None) -> tuple[list | None, bool]:
    """(entries, truncated); with a trace injector each entry also carries the trace ids of its requests."""
    if recorder is None:
        return None, False
    return recorder.result(injector.by_request.get if injector is not None else None)


class Waits:
    """The one wait rule of a run: every load and every step, replayed or final, waits for the requests it started
    (XHR/fetch to the allowed domains) and for the page to stop changing. A replayed step records nothing, and still
    needs a recorder to know what is pending."""

    def __init__(self, config: dict, run=None):
        self.config, self.run = config, run
        self.api_wait_ms, self.stable_ms = api_wait_ms_from(config), stable_quiet_ms_from(config)

    @property
    def unwaited(self) -> list | None:
        return None if self.run is None else self.run.unwaited

    def recorder(self) -> ApiCallRecorder:
        return ApiCallRecorder(self.config.get("allowed_domains", []), self.config.get("graphql_paths"),
                               telemetry_paths=self.config.get("telemetry_paths"),
                               ignored_content_types=self.config.get("api_ignore_content_types"),
                               ignored_extensions=self.config.get("api_ignore_extensions"), unwaited=self.unwaited)


def load_and_wait(page, url: str, config: dict, settle: dict | None = None, run=None) -> None:
    """Open `url` and wait as after a click: for the requests the load started and for the page to stop changing, under
    the same `limits.stable_quiet_ms` and `limits.api_wait_ms`. `load` does not wait for fetch/XHR: without this a page
    is read, or clicked, before what it asks for has arrived (ROADMAP step 3b). The recorder is attached before the
    navigation, only to know what is pending; its result is not kept. `settle`: a dict of the run's own for page loads
    (note_settle), apart from the steps."""
    waits = Waits(config, run)
    api_wait_ms, stable_ms, recorder = waits.api_wait_ms, waits.stable_ms, waits.recorder()
    remove = _capture_api_calls(page, recorder)
    try:
        page.goto(url, wait_until="load")
        if not api_wait_ms:                     # waiting is turned off: the short pause there always was
            page.wait_for_timeout(200)
            return
        _settle(page)
        _wait_for_api_calls(page, recorder, max_wait_ms=api_wait_ms, stable_ms=stable_ms, settle=settle)
    finally:
        remove()


def _place_of_pressed(loc, waits: "Waits | None", timeout_ms: int) -> dict | None:
    """The place of the element about to be pressed; None when it cannot be read (not recorded, never "no place")."""
    config = waits.config if waits is not None else {}
    regions = {"data": config.get("data_regions") or [], "noClick": config.get("no_click_regions") or []}
    try:
        if not loc.count():                  # not there: the press says so itself, without a second wait
            return None
        return loc.evaluate(_PLACE_ONE_JS, regions, timeout=min(2000, timeout_ms))
    except PlaywrightError:
        return None


def perform_action(page, el_meta: dict, credentials: dict, timeout_ms: int = 8000,
                   api_recorder=None, trace_injector=None, api_wait_ms: int = DEFAULT_API_WAIT_MS,
                   stable_quiet_ms: int = 0, settle: dict | None = None,
                   watch: SubmitWatch | None = None, waits: Waits | None = None, effects=None) -> ActionOutcome:
    """Returns an ActionOutcome(fill_summary, choice_state,
    response_status, dialog_message, opened_new_page, api_calls,
    api_calls_truncated). `api_recorder` (api_calls.ApiCallRecorder or
    None): when given, the XHR/fetch requests this action causes are
    recorded into it (a fourth listener, see _capture_api_calls) and the
    action waits, bounded, for its own unanswered ones to finish.
    `api_wait_ms`: the ceiling of that wait (limits.api_wait_ms, see api_wait_ms_from).
    `stable_quiet_ms` (limits.stable_quiet_ms, see stable_quiet_ms_from; 0 = off here, the crawl passes
    its configured value) and `settle` (the run's summary dict) belong to the same wait.
    `trace_injector` (trace_propagation.TraceInjector or None): when given,
    same-domain requests this action causes carry a W3C trace context
    (see _capture_trace_context); the outcome then carries the trace ids.
    fill_summary is None if this action wasn't a form submission -- see
    fill_enclosing_form. choice_state (see _read_choice_state) is always
    a dict, empty if there was nothing to observe; it's for the label
    only and never feeds Transition.form_fields. response_status is the
    main-document HTTP status of whatever navigation this action
    actually caused, or None if it didn't cause one (see
    _capture_nav_status). dialog_message is "" if no alert()/confirm()/
    prompt()/beforeunload fired, else each one's "type: message" joined
    by "; " (see _capture_dialog -- every dialog is accepted, not
    silently dismissed). opened_new_page is the URL of a new tab/page
    this action spawned (a target="_blank" link, window.open()), or
    None if it didn't (see _capture_new_page -- observed, not followed).

    timeout_ms (Aug 2026): was a hard-coded 8000 in four places here
    until a real crawl of a live production site (a live app, not
    a local fixture) showed it wasn't always enough -- a slower/heavier
    real deploy can genuinely take longer than any local test site to
    settle. Now threaded from crawler.py's own
    limits.get("action_timeout_ms", ACTION_TIMEOUT_MS), so a config can raise it for
    a known-slow site without patching code; 8000 stays the default,
    identical to every crawl run before this existed."""
    # `waits` (every walk of a site passes it) makes the step wait by the run's one rule, whether or not it records.
    waiting = api_recorder
    if waits is not None:
        api_wait_ms, stable_quiet_ms = waits.api_wait_ms, waits.stable_ms
        if waiting is None:
            waiting = waits.recorder()
        else:
            waiting.unwaited = waits.unwaited
    # tag == "direct-nav" (Sep 2026): a synthetic pseudo-candidate built
    # by crawler.py from a config's seed_urls/sitemap_url, not something
    # discovered on any page -- there's no DOM element to locate at all,
    # so this branches before build_locator() ever runs. Reuses the same
    # nav-status/dialog/new-page observation as an ordinary click,
    # since a direct page.goto() can trigger all three (a redirect
    # chain landing on a 404, a beforeunload dialog, none of these are
    # click-specific).
    if el_meta.get("tag") == "direct-nav":
        holder, remove = _capture_nav_status(page)
        dlg_holder, dlg_remove = _capture_dialog(page)
        page_holder, page_remove = _capture_new_page(page)
        api_remove = trace_remove = _noop
        try:
            api_remove = _capture_api_calls(page, waiting)
            trace_remove = _capture_trace_context(page, trace_injector)
            clicked_at = time.monotonic()
            page.goto(el_meta["href"], wait_until="load", timeout=timeout_ms)
            _settle(page)
            _wait_for_api_calls(page, waiting, max_wait_ms=api_wait_ms,
                                also_pending=getattr(trace_remove, "pending", None),
                                stable_ms=stable_quiet_ms, settle=settle)
            click_ms = int((time.monotonic() - clicked_at) * 1000)
        finally:
            api_remove()
            trace_remove()
            remove()
            dlg_remove()
            page_remove()
        api_calls, api_truncated = _api_fields(api_recorder, trace_injector)
        trace_ids, trace_note, own_trace_id = _trace_fields(trace_injector)
        return ActionOutcome(None, {}, holder["status"], "; ".join(dlg_holder["messages"]),
                             page_holder["url"], api_calls, api_truncated, trace_ids, trace_note, own_trace_id,
                             click_ms=click_ms)
    loc, located = locate(page, el_meta, timeout_ms)
    place = _place_of_pressed(loc, waits, timeout_ms)       # before the press: the element may be gone after it
    # Bounded occlusion recheck (Aug 2026), same grace period for both
    # branches below -- see _wait_until_unoccluded's own docstring for
    # why this exists and why it's capped well under timeout_ms.
    occlusion_grace_ms = min(2000, timeout_ms)
    if el_meta.get("tag") == "select":
        # build_locator resolves the <select> itself (via its own
        # dataTest/id) -- select_option targets the value recorded at
        # discovery time, not whatever happens to be selected on replay.
        blocker = _wait_until_unoccluded(page, loc, max_wait_ms=occlusion_grace_ms)
        if blocker:
            raise RuntimeError(
                f"element became covered by {blocker!r} between discovery and this replay "
                f"(waited {occlusion_grace_ms}ms for it to clear) -- not attempted"
            )
        holder, remove = _capture_nav_status(page)
        dlg_holder, dlg_remove = _capture_dialog(page)
        page_holder, page_remove = _capture_new_page(page)
        api_remove = trace_remove = _noop
        if api_recorder is not None:
            api_recorder.choice = el_meta.get("selectValue")     # compared with each request's query values, never stored
        try:
            api_remove = _capture_api_calls(page, waiting)
            trace_remove = _capture_trace_context(page, trace_injector)
            if watch is not None:
                watch.listen(page)
            if effects is not None:
                effects.before(page, loc, el_meta)
            clicked_at = time.monotonic()
            _click_with_occlusion_retry(
                lambda t: loc.select_option(value=el_meta["selectValue"], timeout=t), timeout_ms)
            try:
                page.wait_for_load_state("load", timeout=timeout_ms)
            except Exception:
                pass
            _settle(page)
            _wait_for_api_calls(page, waiting, max_wait_ms=api_wait_ms,
                                also_pending=getattr(trace_remove, "pending", None),
                                stable_ms=stable_quiet_ms, settle=settle)
            click_ms = int((time.monotonic() - clicked_at) * 1000)
            if effects is not None:
                effects.after()
        finally:
            if effects is not None:
                effects.stop()
            if watch is not None:
                watch.stop()
            api_remove()
            trace_remove()
            remove()
            dlg_remove()
            page_remove()
        api_calls, api_truncated = _api_fields(api_recorder, trace_injector)
        trace_ids, trace_note, own_trace_id = _trace_fields(trace_injector)
        return ActionOutcome(None, {}, holder["status"], "; ".join(dlg_holder["messages"]),
                             page_holder["url"], api_calls, api_truncated, trace_ids, trace_note, own_trace_id,
                             effect=watch.effect if watch is not None else None, click_ms=click_ms, place=place)
    validation_before = None
    if watch is not None and el_meta.get("inForm"):      # what the page already complained of, before any typing
        try:
            validation_before = discover_candidates(page, current_domain(page.url), watch.allowed)[4]
        except Exception:
            validation_before = []
    kept: dict = {}
    ticked: list = []
    made_up: list = []
    fill_summary = fill_enclosing_form(page, el_meta, credentials, kept, ticked, made_up)
    listener = None
    if fill_summary is None:                             # not a submission: only a blocked request is judged
        watch, listener = None, watch
    effect = None
    choice_state = _read_choice_state(page, el_meta)
    for box in ticked:                      # named apart: a consent FlowScout gave must be seen in the draft
        choice_state.pop(box["name"], None)
        choice_state[f"{box['name'] or box['label'][:40]} ticked by FlowScout"] = box["label"][:40]
    focused_first = _focus_if_out_of_reach(loc, timeout_ms)
    blocker = _wait_until_unoccluded(page, loc, max_wait_ms=occlusion_grace_ms)
    if blocker:
        raise RuntimeError(
            f"element became covered by {blocker!r} between discovery and this replay "
            f"(waited {occlusion_grace_ms}ms for it to clear) -- not attempted"
        )
    holder, remove = _capture_nav_status(page)
    dlg_holder, dlg_remove = _capture_dialog(page)
    page_holder, page_remove = _capture_new_page(page)
    api_remove = trace_remove = _noop
    try:
        api_remove = _capture_api_calls(page, waiting)
        trace_remove = _capture_trace_context(page, trace_injector)
        if watch is not None:
            watch.start(page, loc)
        elif listener is not None:
            listener.listen(page)
        if effects is not None:
            effects.before(page, loc, el_meta)
        clicked_at = time.monotonic()
        _press_once(loc, timeout_ms)
        try:
            page.wait_for_load_state("load", timeout=timeout_ms)
        except Exception:
            pass
        _settle(page)
        redirects = getattr(trace_remove, "pending", None)
        also_pending = redirects if watch is None else (
            lambda: watch.pending() + (redirects() if redirects else 0))
        _wait_for_api_calls(page, waiting, max_wait_ms=api_wait_ms, also_pending=also_pending,
                            stable_ms=stable_quiet_ms, settle=settle)
        if watch is not None:
            effect = watch.finish(max(stable_quiet_ms, DEFAULT_STABLE_QUIET_MS),
                                  dialog=bool(dlg_holder["messages"]), new_page=page_holder["url"] is not None)
        if listener is not None:
            effect = listener.effect
        click_ms = int((time.monotonic() - clicked_at) * 1000)
        if effects is not None:
            effects.after()
    finally:
        if effects is not None:
            effects.stop()
        if watch is not None:
            watch.stop()
        if listener is not None:
            listener.stop()
        api_remove()
        trace_remove()
        remove()
        dlg_remove()
        page_remove()
    api_calls, api_truncated = _api_fields(api_recorder, trace_injector)
    trace_ids, trace_note, own_trace_id = _trace_fields(trace_injector)
    return ActionOutcome(fill_summary, choice_state, holder["status"],
                         "; ".join(dlg_holder["messages"]), page_holder["url"], api_calls, api_truncated, trace_ids, trace_note,
                         own_trace_id, kept or None, effect, validation_before, located,
                         focused_first, click_ms, place, made_up=made_up or None)


_OCCLUSION_CHECK_JS = """(el) => {
    // Same deepElementFromPoint reasoning as _DISCOVER_JS's own copy
    // (a separate copy here, not shared code -- this runs as its own
    // standalone evaluate() at replay time): plain
    // document.elementFromPoint() stops at an open shadow root's HOST,
    // not the actual element rendered inside it -- verified live,
    // found to make every shadow-DOM element register as permanently
    // "occluded by its own host" without this.
    function deepElementFromPoint(x, y) {
        let n = document.elementFromPoint(x, y);
        while (n && n.shadowRoot) {
            const inner = n.shadowRoot.elementFromPoint(x, y);
            if (!inner || inner === n) break;
            n = inner;
        }
        return n;
    }
    const vw = window.innerWidth || document.documentElement.clientWidth;
    const vh = window.innerHeight || document.documentElement.clientHeight;
    function look() {
        const r = el.getBoundingClientRect();
        const inViewport = r.bottom > 0 && r.top < vh && r.right > 0 && r.left < vw;
        if (!inViewport) return {occluded: false, blocker: ''};
        const left = Math.max(r.left, 0), right = Math.min(r.right, vw);
        const top = Math.max(r.top, 0), bottom = Math.min(r.bottom, vh);
        const atPoint = deepElementFromPoint((left + right) / 2, (top + bottom) / 2);
        const occluded = !atPoint || !(el.contains(atPoint) || atPoint.contains(el));
        return {occluded, blocker: (occluded && atPoint) ? (atPoint.getAttribute('class') || atPoint.tagName || '').slice(0, 60) : ''};
    }
    const first = look();
    if (!first.occluded) return first;
    // Under a sticky header, or out of a scrolling box's view: as at
    // discovery, judged in the middle. Left there, so the click lands.
    el.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});
    return look();
}"""


def _wait_until_unoccluded(page, loc, max_wait_ms: int = 2000, poll_interval_ms: int = 150) -> str:
    """Bounded recheck of the exact same occlusion test _DISCOVER_JS
    already applies at discovery time (see actions.py's _DISCOVER_JS),
    run again right before a click/select_option -- catches a modal,
    toast, or onboarding overlay that appeared AFTER discovery but
    before this replay reaches it (see ROADMAP.md "Discovery->click
    occlusion desync", found live on a real production crawl: an
    element correctly not occluded at discovery, then genuinely
    covered by something else by the time a much-later replay step
    finally got to it -- previously indistinguishable from any other
    slow-to-load element, burning the FULL click timeout every time
    before failing with an opaque Playwright stack trace).

    Returns "" if the element is clear to click (immediately, or after
    a transient overlay cleared within the grace period) -- including
    when the locator can't be resolved to exactly one attached element
    at all, or is currently off-screen: neither is this function's call
    to make, so it steps aside and lets click()/select_option() raise
    their own, more specific error instead of guessing here. Returns a
    short description of whatever is still on top (its class or tag)
    if the SAME point is still covered after the whole grace period --
    the caller treats that as a fast, clearly-explained failure instead
    of attempting a click already known to be doomed.

    `max_wait_ms` is deliberately much shorter than the overall action
    timeout (2000ms here vs. 8000ms+ for the click itself) -- long
    enough to give a genuinely transient overlay (a toast, a brief
    animation) a real chance to clear, short enough that a PERSISTENT
    one (an onboarding modal that never goes away this session) fails
    fast instead of wasting the whole budget on a doomed retry loop."""
    try:
        handle = loc.element_handle(timeout=500)
    except Exception:
        return ""
    if handle is None:
        return ""
    attempts = max(1, max_wait_ms // poll_interval_ms)
    blocker = ""
    for i in range(attempts):
        try:
            # handle.evaluate(...), NOT page.evaluate(..., handle) --
            # the callback's own document.elementFromPoint() has to run
            # in the SAME document the element actually lives in.
            # page.evaluate() always runs in the main frame regardless
            # of which frame a passed-in handle belongs to -- harmless
            # for an ordinary main-frame element, but silently wrong
            # for one discovered inside an <iframe> (see
            # discover_candidates' own per-frame pass): "document" in
            # the callback would mean the WRONG document entirely.
            # ElementHandle.evaluate() runs in the handle's own frame,
            # correctly, regardless of where it came from.
            result = handle.evaluate(_OCCLUSION_CHECK_JS)
        except Exception:
            return ""  # element detached mid-check or similar -- not this function's call either
        if not result.get("occluded"):
            return ""
        blocker = result.get("blocker") or "an unknown element"
        if i < attempts - 1:
            page.wait_for_timeout(poll_interval_ms)
    return blocker


def _click_with_occlusion_retry(action_fn, timeout_ms: int) -> None:
    """Calls `action_fn(this_timeout)` (a `loc.click(timeout=...)` or
    `loc.select_option(timeout=...)` closure), retrying when -- and
    only when -- Playwright's own failure explicitly says something
    else is intercepting pointer events at the target (its exact
    wording for this scenario, checked directly, not guessed at).
    Total time spent across every attempt never exceeds `timeout_ms`,
    the same overall budget a single un-retried call would have used:
    a genuinely slow (not occluded) page still gets its full timeout
    in one shot the moment any attempt fails for a DIFFERENT reason.

    Exists because `_wait_until_unoccluded`'s pre-click snapshot,
    above, isn't enough on its own -- confirmed live, re-crawling
    a real production site a second time with that fix already in place: the
    exact same failure recurred, unchanged, because the covering
    element (a button inside what reads like an onboarding/API-key
    prompt) appeared as a direct RESULT of the click's own
    scroll-into-view step, not before it even started. A snapshot
    taken beforehand cannot see that; only re-running the whole
    action -- which redoes Playwright's own scroll + actionability
    checks from scratch -- can.

    First attempt is a short probe (capped at 1500ms) specifically so
    a PERSISTENT occlusion (an onboarding modal that never goes away
    this session) is detected quickly rather than only after an
    entire full-length attempt already burned most of the budget. If
    that specific failure is occlusion-shaped, further short probes
    keep retrying (giving a transient overlay -- a toast, a brief
    animation -- real chances to clear) until the budget runs out, at
    which point the last attempt's own TimeoutError (Playwright's own
    rich diagnosis, naming what's actually on top) propagates
    unchanged -- no custom message invented here to replace it."""
    probe_ms = min(1500, timeout_ms)
    remaining = timeout_ms - probe_ms
    try:
        action_fn(probe_ms)
        return
    except PlaywrightTimeoutError as first_exc:
        if "intercepts pointer events" not in str(first_exc):
            # Not occlusion -- one final attempt with the rest of the
            # original budget, same total time a single un-retried
            # call would have spent, so a merely-slow element isn't
            # shortchanged by the shorter first probe above.
            if remaining <= 0:
                raise
            action_fn(remaining)
            return
        while remaining > 0:
            this_timeout = min(probe_ms, remaining)
            remaining -= this_timeout
            try:
                action_fn(this_timeout)
                return
            except PlaywrightTimeoutError as exc:
                if "intercepts pointer events" not in str(exc) or remaining <= 0:
                    raise


def _press_once(loc, timeout_ms: int) -> None:
    """One press. What covers the element is waited out by trial clicks, which check everything a click checks and
    press nothing; the press itself is never repeated. Until 2026-12-30 the press was retried when it took longer
    than the first probe, and a slow answer was sent twice."""
    _click_with_occlusion_retry(lambda t: loc.click(trial=True, timeout=t), timeout_ms)
    loc.click(timeout=timeout_ms)


def current_domain(url: str) -> str:
    return urlsplit(url).netloc
