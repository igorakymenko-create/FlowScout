"""What a replay saw at a step, in the words of a draft. View side: it reads `paths.json` readings (paths.py)."""
from __future__ import annotations

from .draft_text import page_words
from .fingerprint import human_page_label
from .paths import difference, order_change

_SHOWN = 3


def _listed(names: list[str]) -> str:
    names = list(dict.fromkeys(names))
    more = f" and {len(names) - _SHOWN} more" if len(names) > _SHOWN else ""
    return ", ".join(f'"{n}"' for n in names[:_SHOWN]) + more


def order_words(seen: dict) -> str:
    found = order_change(seen.get("items_before") or [], seen.get("items_after") or [])
    return {"changed": "item order changed", "unchanged": "item order did not change"}.get(found, "")


def step_words(seen: dict, item: str = "", sorting: bool = False, opened: str = "") -> str:
    """What a tester would check first (page, heading, message, the item, the badge), then, shortly, the rest.
    `item`: what an earlier step of the path added.
    `opened`: the display name of the page the step opens, when its URL does not name it."""
    went, appeared = difference(seen["before"], seen["after"])
    moved = seen["url_before"] != seen["url_after"]
    new = lambda kind: [text for k, text in appeared if k == kind]
    gone = lambda kind: [text for k, text in went if k == kind]
    parts = [f"Opens the {page_words(opened or human_page_label(seen['url_after']))}" if moved else "Stays on the page"]
    if new("heading"):
        parts.append(f"heading {_listed(new('heading'))}")
    if new("message"):
        parts.append(f"message {_listed(new('message'))}")
    if seen.get("panel"):
        parts.append("a panel opens" if seen["panel"] == "opens" else "the panel closes")
    if item and any(text == item for _k, text in seen["after"]) and (moved or any(t == item for _k, t in appeared)):
        parts.append(f'"{item}" is shown')
    elif not moved and item and any(t == item for _k, t in went) and not any(text == item for _k, text in seen["after"]):
        parts.append(f'"{item}" is gone')
    if new("badge"):
        parts.append(f"the badge shows {_listed(new('badge'))}")
    elif not moved and gone("badge"):
        parts.append("the badge is gone")
    if sorting:
        parts.append(order_words(seen) or "item order not recorded")
    # a step that opens another page lists nothing of the one it left
    for verb, lines in (("appeared", appeared),) + (() if moved else (("went", went),)):
        controls = [text for k, text in lines if k == "control" and text != item]
        if controls:
            parts.append(f"{verb}: {_listed(controls)}")
    if seen.get("dialog"):
        parts.append(f'dialog "{seen["dialog"]}"')
    if seen.get("new_page"):
        parts.append("a new tab opens")
    return "; ".join(parts)


def path_words(readings: list[dict], sorting: list[bool], opened: list[str] | None = None) -> list[str]:
    """One line per step of a whole path; the item an earlier step added is looked for in the later ones."""
    item, lines = "", []
    for seen, sorts, name in zip(readings, sorting, opened or [""] * len(readings)):
        lines.append(step_words(seen, item, sorts, name))
        item = seen.get("item") or item
    return [line.replace("|", "/") for line in lines]
