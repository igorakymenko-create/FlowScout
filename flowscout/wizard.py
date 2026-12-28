"""Steps of a wizard that stays on one address, told by behaviour.

A press is a step when the address is the same, the pressed control is no link, and in the block that holds it the
heading or the choices were replaced (some gone, new ones there) while there is still something to choose or write.
Only added (a menu, an accordion) is no step, nor is a button that changes its own name.

Two steps built alike have one fingerprint: the question is text. So where a later step of a path has the fingerprint
of an earlier one and shows another block, its fingerprint takes the block's headings and control labels in. Only
there: every other fingerprint is what it was. Text that changes by itself (a timer, a counter) is told by reading
twice and is left out."""
from __future__ import annotations

import hashlib
import re

from . import redaction
from .actions import build_locator

MAX_STEPS = 12
_AGAIN_MS = 1100

# The block of a pressed control: its closest ancestor that holds a heading (never the page's chrome).
_BLOCK = """el => {
    const heading = 'h1, h2, h3, h4, h5, h6, legend, [role=heading]';
    let n = el.parentElement;
    while (n && n !== document.body && !n.querySelector(heading)) n = n.parentElement;
    return n || document.body;
}"""

# What the block shows: h headings, c things to choose or write, b buttons. Values are never read.
_READ = """([block, pressed]) => {
    const seen = e => e.getClientRects().length > 0 && getComputedStyle(e).visibility !== 'hidden';
    const text = e => ((e.innerText || '').trim() || e.getAttribute('aria-label') || '').slice(0, 80);
    const chrome = e => !!e.closest('header, nav, footer, [role=banner], [role=navigation], [role=contentinfo]');
    const out = [];
    for (const h of block.querySelectorAll('h1, h2, h3, h4, h5, h6, legend, [role=heading]'))
        if (seen(h) && !chrome(h)) out.push(['h', text(h)]);
    for (const f of block.querySelectorAll('input:not([type=hidden]):not([type=submit]):not([type=button]), select, textarea'))
        if (seen(f) && !chrome(f)) out.push(['c', f.type + ' ' + (((f.labels && f.labels[0] && f.labels[0].innerText) || '')
            || f.getAttribute('aria-label') || f.placeholder || f.name || '').trim().slice(0, 80)]);
    const pressable = e => e.matches('button, [role=button], [role=radio], [role=checkbox], [role=option]')
        || (getComputedStyle(e).cursor === 'pointer' && !e.closest('button, a, label')
            && (!e.parentElement || getComputedStyle(e.parentElement).cursor !== 'pointer'));
    const all = [...block.querySelectorAll('*')].filter(e => !e.matches('a, input, select, textarea, label')
        && seen(e) && !chrome(e) && pressable(e) && text(e));
    for (const e of all) {
        const grouped = all.filter(x => x.parentElement === e.parentElement && x.tagName === e.tagName
            && text(x) !== pressed).length >= 2;
        const role = e.getAttribute('role') || '';
        out.push([(grouped && text(e) !== pressed) || /^(radio|checkbox|option)$/.test(role) ? 'c' : 'b', text(e)]);
    }
    return out;
}"""


def _shape(item: tuple) -> tuple:
    return item[0], re.sub(r"\d+", "#", item[1])


def is_step(before: list, after: list) -> bool:
    def replaced(kind: str) -> bool:
        old, new = {i for i in before if i[0] == kind}, {i for i in after if i[0] == kind}
        return bool(old - new) and bool(new - old)
    return any(i[0] == "c" for i in after) and (replaced("h") or replaced("c"))


def signature(items: list, masker=None) -> str:
    """One hash of the headings and control labels, masked like everything a fingerprint is made of. Which of the
    controls is a choice is left out: it depends on which one was pressed."""
    parts = sorted(f"{'h' if kind == 'h' else 'x'}:{redaction.hashed(text, masker, True)}" for kind, text in items)
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


def chain_fingerprint(fp: str, block: str) -> str:
    return hashlib.sha256(f"{fp}|wizard|{block}".encode("utf-8")).hexdigest()[:16]


class Watch:
    """Reads the pressed control's block before the press and after it. Never raises: nothing read is no step."""

    def __init__(self, page, el_meta: dict):
        self.page, self.url, self.block, self.before = page, page.url, None, None
        self.pressed = (el_meta.get("text") or "").strip()[:80]
        if el_meta.get("tag") in ("a", "direct-nav", "select", "radio", "checkbox") or el_meta.get("href"):
            return
        try:
            control = build_locator(page, el_meta, timeout_ms=2000).element_handle(timeout=2000)
            self.block = control.evaluate_handle(_BLOCK).as_element()
            self.parent = self.block.evaluate_handle("b => b.parentElement || b").as_element()
            self.before = self._read()
        except Exception:
            self.before = None

    def _read(self) -> list:
        block = self.block if self.block.evaluate("b => b.isConnected") else self.parent
        return [tuple(i) for i in self.page.evaluate(_READ, [block, self.pressed])]

    def result(self, in_chain: bool) -> tuple[bool, list, list] | None:
        """(a step, what the block showed before, what it shows now) without what changes by itself; None: unreadable,
        or the address changed."""
        if self.before is None:
            return None
        try:
            if self.page.url != self.url:
                return None
            before, after = self.before, self._read()
            # Twice where it decides something: a press that looks like a step, or any press inside a chain (there the
            # block is compared with what it showed steps ago, so a timer must be out even if it stood still just now).
            if in_chain or is_step(before, after):
                self.page.wait_for_timeout(_AGAIN_MS)
                again = self._read()
                moving = {_shape(i) for i in set(after) ^ set(again)}
                before = [i for i in before if _shape(i) not in moving]
                after = [i for i in again if _shape(i) not in moving]
        except Exception:
            return None
        return is_step(before, after), before, after
