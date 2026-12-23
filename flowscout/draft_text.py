"""The words of a draft's steps and titles, built from what the step's element WAS (its replay descriptor), not by
cutting the stored label.

The stored label (`actions.describe_action`) is part of baselines, state records and identities, and is not changed.
A draft is read by a person. This module names an element as it is seen on screen (its visible text, then what kind of
control it is; a hidden name only when nothing is visible; a bare number by what the control is), words a filled form,
and gives a title from a small table of common English control verbs. It never guesses a kind the page did not record
(there is no "product" or "icon": the record has a tag), and falls back to the stored label when it does not recognise
the shape. View side only: nothing here feeds identity, fingerprints or dedup.
"""
from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

from .fingerprint import human_page_label

_LINK_OR_BUTTON = re.compile(r'^(Open|Click) "(.*)"(?: \(([^()]*)\))?$', re.S)
_FORM = re.compile(r'^Fill form and submit "(.*)"(?: \([^()]*\))?$', re.S)
_KEPT = "kept as the page had them"                      # actions.describe_action
_HIDDEN_SOURCES = ("aria-label", "title", "alt")
_KINDS = {"a": "link", "button": "button", "summary": "control", "checkbox": "checkbox", "radio": "option",
          "role-checkbox": "checkbox", "role-radio": "option", "role-tab": "tab"}


def meta(t) -> dict:
    try:
        found = json.loads(t.replay_meta or "")
    except (TypeError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def field_words(name: str) -> str:
    """`firstName` -> `first name`, `user-name` -> `user name`."""
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name)
    return re.sub(r"[-_\s]+", " ", spaced).strip().lower()


def _kind(m: dict) -> str:
    tag = (m.get("tag") or "").lower()
    if tag == "input":
        return "button" if (m.get("type") or "").lower() in ("submit", "button", "reset", "image") else "field"
    return _KINDS.get(tag, "control")


def _visible(m: dict) -> str:
    """The text a person sees on the control, or "" when the name came from a hidden attribute."""
    if (m.get("textSource") or "") in _HIDDEN_SOURCES:
        return ""
    return (m.get("text") or "").strip()


_UUID = re.compile(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


def id_like(segment: str) -> bool:
    """A URL segment that names nothing to a reader: a number, a UUID, a code (8 or more letters and digits with no
    separator, mixed or all capitals), or the crawler's own wildcard."""
    s = re.sub(r"\.\w+$", "", segment)
    if "*" in s or s.isdigit() or _UUID.fullmatch(s):
        return True
    if len(s) < 8 or not s.isalnum():
        return False
    return (any(c.isdigit() for c in s) and any(c.isalpha() for c in s)) or s.isupper()


def page_name(url_pattern: str, heading: str, title: str) -> str:
    """The display name of a page whose last URL segment is an id: its heading, else its own title (the caller passes
    "" for a title other pages share), else the segment above it. "" for every other page: the URL label stands."""
    segments = [s for s in urlsplit(url_pattern).path.split("/") if s]
    if not segments or not id_like(segments[-1]):
        return ""
    above = segments[-2].replace("-", " ").replace("_", " ") if len(segments) > 1 else "item"
    return heading or title or above[:1].upper() + above[1:]


def _path_link(name: str) -> str:
    """"" unless a link's only name is a path: then the page it leads to, in words."""
    if not re.fullmatch(r"/\S*", name or ""):
        return ""
    return "start page" if name == "/" else page_words(human_page_label(name))


def element_words(t, shown: str) -> str:
    """`the "Add to cart" button`; `the shopping cart link (shows "1")`; `the link labelled "X" (no visible text)`.
    `shown` is the name in the stored label, used when the descriptor has none."""
    m = meta(t)
    kind = _kind(m)
    text = _visible(m)
    if text and text.isdigit():
        words = field_words(m.get("dataTest") or "")
        if words:
            if words != kind and not words.endswith(" " + kind):
                words = f"{words} {kind}"
            return f'the {words} (shows "{text}")'
        aria = (m.get("ariaLabel") or "").strip()
        if aria and aria != text:
            return f'the {kind} labelled "{aria}" (shows "{text}")'
    hidden = (text or m.get("ariaLabel") or m.get("text") or shown).strip()
    if kind == "link" and _path_link(hidden):
        return f"the link to the {_path_link(hidden)}"
    if text:
        return f'the "{text}" {kind}'
    return f'the {kind} labelled "{hidden}" (no visible text)'


def list_name(t) -> str:
    """A `<select>` has no visible text of its own: its accessible name, else the words of its attribute."""
    m = meta(t)
    aria = (m.get("ariaLabel") or "").strip()
    return aria or field_words(m.get("dataTest") or m.get("selectName") or m.get("id") or "") or "drop-down"


def is_select(t) -> bool:
    return (meta(t).get("tag") or "").lower() == "select"


def option_text(t) -> str:
    return (meta(t).get("text") or "").strip()


def _form_parts(t):
    """(control name, whether it is a submit control, field words) of a form step, or None. No field words: the crawler
    kept every field as the page had it, which the stored label says and a draft words in its own way."""
    found = _FORM.match(t.action_label)
    if not found or not (t.form_fields or _KEPT in t.action_label):
        return None
    submits = bool(meta(t).get("submits")) or (meta(t).get("type") or "").lower() == "submit"
    return found.group(1), submits, [field_words(f) for f in t.form_fields]


def picture_words(t, shown: str, picture: str) -> str:
    """A control that shows a picture and no text: `the picture link for "X"`; without a name, its hidden label."""
    m = meta(t)
    if picture:
        return f'the picture {_kind(m)} for "{picture}"'
    name = (m.get("ariaLabel") or m.get("text") or shown).strip()
    if _kind(m) == "link" and _path_link(name):
        return f"the picture link to the {_path_link(name)}"
    return f'the picture {_kind(m)} labelled "{(m.get("ariaLabel") or m.get("text") or shown).strip()}" (hidden label)'


_KEPT_LABEL = re.compile(r'''Fill form and submit "([^"]*)" \([^()]*kept as the page had them\)''')


def replay_note(note: str) -> str:
    """A note of paths.json as a sentence: no browser error text, no stored label wording."""
    if not note:
        return ""
    head, found, rest = note.partition("a shorter path was not confirmed: ")
    why = rest if found else note
    if "not found" in why:
        why = ("the replay did not find an element of this path again (a page may show different content on each "
               "load)")
    elif "Timeout" in why:
        why = "the replay timed out waiting for an element"
    elif "\n" in why.strip() or "Error" in why:
        why = "the replay failed"
    why = _KEPT_LABEL.sub(r'submit with "\1"', why.strip()).rstrip(".")
    text = f"a shorter path was not confirmed: {why}" if found else why
    return text[:1].upper() + text[1:] + "."


def step_text(t, picture: str | None = None) -> str:
    """The step as a tester would read it. `picture`: what a replay saw on a control with no visible text (its
    picture's name, "" when nothing names it); None when there is no picture or nothing was replayed."""
    if not meta(t):
        return t.action_label
    form = _form_parts(t)
    if form:
        name, submits, fields = form
        if not fields:
            return (f'{"Submit with" if submits else "Click"} {element_words(t, name)}, '
                    "leaving the form as the page filled it")
        kept = ", leaving the other fields as the page filled them" if _KEPT in t.action_label else ""
        return (f'Fill in {", ".join(fields)}, then {"submit with" if submits else "click"} '
                f"{element_words(t, name)}{kept}")
    if is_select(t) and option_text(t):
        return f'In the list labelled "{list_name(t)}", choose "{option_text(t)}"'
    found = _LINK_OR_BUTTON.match(t.action_label)
    if found:
        _verb, shown, menu = found.groups()
        hidden = picture is not None and not _visible(meta(t))
        named = picture_words(t, shown, picture) if hidden else element_words(t, shown)
        return f"Click {named}" + (f" ({menu})" if menu else "")
    return t.action_label


def short_name(t) -> str:
    """One step in a compact path: just the name of what is used."""
    form = _form_parts(t)
    if form:
        return form[0]
    if is_select(t) and option_text(t):
        return option_text(t)
    found = _LINK_OR_BUTTON.match(t.action_label)
    if found:
        m = meta(t)
        text = _visible(m)
        if text and not text.isdigit():
            return text
        name = (m.get("ariaLabel") or "").strip() or found.group(2)
        return f"{_path_link(name)} link" if _path_link(name) else name
    return t.action_label


# ------------------------------------------------------------------------------------------------------------ titles
# (pattern on the control's name, plain words, preposition). English only: any other name stays quoted.
_VERBS = [
    (r"add to (cart|basket)", "Add an item to the cart", "on"),
    (r"continue shopping", "Return to shopping", "from"),
    (r"remove( item)?", "Remove an item", "from"),
    (r"delete( item)?", "Delete an item", "from"),
    (r"check ?out", "Check out", "from"),
    (r"(log|sign) ?out", "Sign out", "from"),
    (r"(log|sign) ?in", "Sign in", "on"),
    (r"search", "Search", "on"),
    (r"cancel", "Cancel", "on"),
    (r"reset app state", "Reset the app state", "from"),
]
CHECKOUT_PHRASES = ("Check out", "Finish the checkout")


def page_words(label: str) -> str:
    return label if label.lower().endswith("page") else f"{label} page"


def title_parts(t, page: str) -> tuple[str, str]:
    """(plain words, preposition) for the step that names a draft; `page` is the label of the page it is taken on."""
    if is_select(t) and option_text(t):
        if "sort" in f"{list_name(t)} {meta(t).get('dataTest', '')}".lower():
            return f'Sort by "{option_text(t)}"', "on"
        return f'Choose "{option_text(t)}" in the "{list_name(t)}" list', "on"
    form = _form_parts(t)
    if form and form[2]:
        return f'Fill in the form and click "{form[0]}"', "on"
    name = short_name(t)
    lower = re.sub(r"\s+", " ", name.lower()).strip()
    if lower == "finish" and "checkout" in page.lower():
        return "Finish the checkout", "on"
    for pattern, words, preposition in _VERBS:
        if re.fullmatch(pattern, lower):
            return words, preposition
    if form:                                              # nothing was typed, and no common verb names the control
        return f'Submit the form with "{name}"', "on"
    found = _LINK_OR_BUTTON.match(t.action_label)
    if found and name.endswith(" link") and _path_link(found.group(2)):
        return f"Open the {name}", "on"
    if not found:
        return name, "on"                                  # a shape not recognised keeps its own words
    return f'{found.group(1)} "{name}"', "on"


def title_text(words: str, preposition: str, page: str) -> str:
    return f"{words} {preposition} the {page_words(page)}"
