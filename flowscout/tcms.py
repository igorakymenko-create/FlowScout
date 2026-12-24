"""Minimal TCMS import: a CSV export of an existing test plan.

Deliberately format-agnostic rather than tied to one vendor (TestRail /
Xray / Zephyr all export CSV with slightly different column names) --
column matching is case-insensitive and accepts a few common synonyms.
Only `id` and `title` are required; `steps` is optional but improves
match quality since it gives the embedding more to work with than a
short title alone.
"""
from __future__ import annotations

import csv
import hashlib
import io
from dataclasses import dataclass
from pathlib import Path

_TITLE_COLUMNS = ["title", "name", "summary", "test case", "test_case"]
_STEPS_COLUMNS = ["steps", "description", "preconditions", "test_steps"]
_ID_COLUMNS = ["id", "case_id", "test_id", "key"]


@dataclass
class TcmsItem:
    id: str
    title: str
    steps: str = ""

    def text(self) -> str:
        return f"{self.title}. {self.steps}".strip()

    def case_hash(self) -> str:
        """Of the title and steps, whatever their spacing: a confirmation is of the case as it then read."""
        return hashlib.sha256(" ".join(f"{self.title} {self.steps}".split()).encode("utf-8")).hexdigest()


def _find_column(fieldnames: list[str], candidates: list[str]) -> str | None:
    lower = {f.lower().strip(): f for f in fieldnames}
    for c in candidates:
        if c in lower:
            return lower[c]
    return None


class TcmsFileError(ValueError):
    """The export cannot be read as it is; the message says what to do."""


def read_csv_text(path: str, encoding: str | None = None) -> tuple[str, str]:
    """(text, delimiter) of a CSV file a person saved. UTF-8 unless `encoding` names another: guessing one would load
    broken text without a word. The delimiter is read from the header line: Excel writes ";" where the decimal sign is a comma."""
    raw = Path(path).read_bytes()
    try:
        text = raw.decode(encoding or "utf-8-sig").lstrip("\ufeff")
    except LookupError:
        raise TcmsFileError(f"{encoding!r} is not an encoding Python knows (for example cp1251, cp1252)") from None
    except UnicodeError:
        if encoding:
            raise TcmsFileError(f"{path} is not {encoding}. Nothing was read from it.") from None
        raise TcmsFileError(f"{path} is not UTF-8. In Excel: Save As, then \"CSV UTF-8 (Comma delimited)\", or name "
                            "its encoding (--tcms-encoding cp1251). Nothing was read from it.") from None
    header = text.split("\n", 1)[0]
    return text, ";" if header.count(";") > header.count(",") else ","


def load_tcms_csv(path: str, encoding: str | None = None) -> list[TcmsItem]:
    text, delimiter = read_csv_text(path, encoding)
    reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=delimiter)
    fieldnames = reader.fieldnames or []
    id_col = _find_column(fieldnames, _ID_COLUMNS)
    title_col = _find_column(fieldnames, _TITLE_COLUMNS)
    steps_col = _find_column(fieldnames, _STEPS_COLUMNS)
    if not title_col:
        raise TcmsFileError(
            f"Could not find a title/name/summary column in {path}. "
            f"Columns found: {fieldnames}"
        )
    items = []
    for i, row in enumerate(reader, start=1):
        item_id = (row.get(id_col) if id_col else None) or f"row-{i}"
        title = (row.get(title_col) or "").strip()
        if not title:
            continue
        steps = (row.get(steps_col) or "").strip() if steps_col else ""
        if any(x.id == item_id.strip() for x in items):
            raise TcmsFileError(f"{path}: the case id {item_id.strip()!r} is on two rows; a confirmation names "
                                "a case by its id, so each must be unique")
        items.append(TcmsItem(id=item_id.strip(), title=title, steps=steps))
    return items
