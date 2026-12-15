"""Regions of a page that the operator names in the config (Dec 2026): content a site fills by itself (a feed, other
visitors' records, a random block). Two separate settings, both explicit CSS selectors, never guessed:

  "data_regions":     ["selector", ...]  controls inside are left OUT OF THE FINGERPRINT (what the page is does not
                      depend on what the feed shows today) and are explored AFTER every other control of their state,
                      so they cannot crowd the stable ones out of `max_breadth_per_state`. They are still clicked.
  "no_click_regions": ["selector", ...]  controls inside are NOT CLICKED: listed as skipped, with that reason. They
                      stay part of the fingerprint, unless they are in a data region as well. This loses coverage (a
                      record opened from a dashboard list is not opened), which is why it is never implied by the
                      first setting.

What each selector did is written to the run (`regions`) and shown in the report: how many elements it matched, how
many controls it took, and a selector that matched nothing in the whole run (or is not a valid selector) is said so."""
from __future__ import annotations

from dataclasses import dataclass, field

KEYS = (("data_regions", "data"), ("no_click_regions", "noClick"))


def _selectors(config: dict, key: str) -> list[str]:
    raw = config.get(key)
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(s, str) and s.strip() for s in raw):
        raise ValueError(f'"{key}" must be a list of CSS selectors (non-empty strings), got {raw!r}')
    return [s.strip() for s in raw]


@dataclass
class Regions:
    data: list[str]
    no_click: list[str]
    # One entry per selector, in the order of the config: what it did over the whole run.
    stats: dict = field(default_factory=dict)
    seen: set = field(default_factory=set)         # state fingerprints already counted
    _call: dict = field(default_factory=dict)

    @classmethod
    def from_config(cls, config: dict) -> "Regions | None":
        """None when the config names no region at all (nothing changes for such a run). Raises ValueError for a
        value that is not a list of selectors."""
        data, no_click = _selectors(config, "data_regions"), _selectors(config, "no_click_regions")
        if not data and not no_click:
            return None
        return cls(data, no_click)

    def js_arg(self) -> dict:
        return {"data": self.data, "noClick": self.no_click}

    # -- one discovery (a state, read once) ------------------------------------------------------------------
    def begin(self) -> None:
        self._call = {"data": [self._blank() for _ in self.data], "noClick": [self._blank() for _ in self.no_click]}

    @staticmethod
    def _blank() -> dict:
        return {"matched": 0, "controls": 0, "invalid": False}

    def note_matches(self, stats: dict) -> None:
        for kind in ("data", "noClick"):
            for mine, theirs in zip(self._call.get(kind, ()), (stats or {}).get(kind, ())):
                mine["matched"] += int(theirs.get("matched", 0))
                mine["invalid"] = mine["invalid"] or bool(theirs.get("invalid"))

    def note_control(self, el: dict) -> None:
        for kind in ("dataRegion", "noClick"):
            for i in el.get(kind) or ():
                self._call["data" if kind == "dataRegion" else "noClick"][i]["controls"] += 1

    def end(self, state_fp: str) -> None:
        """Count what the last discovery found, once per state."""
        if state_fp in self.seen:
            return
        self.seen.add(state_fp)
        for kind in ("data", "noClick"):
            for i, call in enumerate(self._call.get(kind, ())):
                total = self.stats.setdefault((kind, i), {"matched": 0, "controls": 0, "states": 0, "invalid": False})
                total["matched"] += call["matched"]
                total["controls"] += call["controls"]
                total["states"] += 1 if call["controls"] else 0
                total["invalid"] = total["invalid"] or call["invalid"]

    # -- what is written to the run ---------------------------------------------------------------------------
    def summary(self) -> dict:
        out = {}
        for key, kind, names in (("data_regions", "data", self.data), ("no_click_regions", "noClick", self.no_click)):
            if not names:
                continue
            rows = []
            for i, name in enumerate(names):
                s = self.stats.get((kind, i), {"matched": 0, "controls": 0, "states": 0, "invalid": False})
                rows.append({"selector": name, **s})
            out[key] = rows
        return out


def unmatched(summary: dict) -> list[str]:
    """Selectors that matched no element in the whole run, or are not valid selectors."""
    return [r["selector"] for rows in (summary or {}).values() for r in rows if not r["matched"]]       # an invalid selector matched nothing, too
