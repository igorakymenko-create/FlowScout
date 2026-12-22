"""The words of a draft's steps and title, built from what the step's element WAS (its replay descriptor), not by
cutting the stored label.

The stored label (`actions.describe_action`) is part of baselines, state records and identities, and is not changed.
A draft is read by a person, and the label has four faults for that: a cut at the first ` (` loses what follows inside
the quotes (`Select "Name (A to Z)"`), a cart badge is named by its digit (`Open "1"`), a `Cancel` inside a filled
form reads "Fill form and submit", and the field dump is camel case. This module words a step from `replay_meta`
(tag, text, aria-label, input type) and gives back the stored label when it does not recognise the shape: it never
guesses and never changes what a step does. View side only: nothing here feeds identity, fingerprints or dedup.
"""
from __future__ import annotations

import json
import re

_LINK_OR_BUTTON = re.compile(r'^(Open|Click) "(.*)"(?: \(([^()]*)\))?$', re.S)
_FORM = re.compile(r'^Fill form and submit "(.*)"(?: \([^()]*\))?$', re.S)
_TRAILING_PAREN = re.compile(r"\s\([^()]*\)$")


def _meta(t) -> dict:
    try:
        meta = json.loads(t.replay_meta or "")
    except (TypeError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def _name(meta: dict, shown: str) -> str:
    """What the control is called: its accessible name when the visible text is only a number (a cart badge), else the
    text as stored."""
    aria = (meta.get("ariaLabel") or "").strip()
    if aria and aria != shown and (not shown.strip() or shown.strip().isdigit()):
        return aria
    return shown


def field_words(name: str) -> str:
    """`firstName` -> `first name`, `user-name` -> `user name`."""
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name)
    return re.sub(r"[-_\s]+", " ", spaced).strip().lower()


def _submits(meta: dict) -> bool:
    return (meta.get("type") or "").lower() == "submit"


def _form_parts(t):
    """(control name, whether it is a submit control, field words) of a filled-form step, or None."""
    m = _FORM.match(t.action_label)
    if not m or not t.form_fields:
        return None
    meta = _meta(t)
    return _name(meta, m.group(1)), _submits(meta), [field_words(f) for f in t.form_fields]


def step_text(t) -> str:
    """The step as a tester would read it."""
    form = _form_parts(t)
    if form:
        name, submits, fields = form
        return f'Fill in {", ".join(fields)}, then {"submit with" if submits else "click"} "{name}"'
    m = _LINK_OR_BUTTON.match(t.action_label)
    if m:
        verb, shown, kind = m.groups()
        name = _name(_meta(t), shown)
        return f'{verb} "{name}"' + (f" ({kind})" if kind else "")
    return t.action_label


def title_bit(t) -> str:
    """One step as a part of a draft's title: no field list, no menu kind; a select keeps its whole label."""
    form = _form_parts(t)
    if form:
        name, submits, _ = form
        return f'Fill form and {"submit" if submits else "click"} "{name}"'
    m = _LINK_OR_BUTTON.match(t.action_label)
    if m:
        verb, shown, _kind = m.groups()
        return f'{verb} "{_name(_meta(t), shown)}"'
    return _TRAILING_PAREN.sub("", t.action_label.strip())
