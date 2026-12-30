"""Two real sites are tried locally and are nobody's business: their names stay out of the repository. The names are
spelled here by character codes only, so that this file does not hold them either."""
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
HEAD, TAIL = "".join(map(chr, (97, 109))), "".join(map(chr, (102, 105, 116)))
NAMES = ((HEAD, TAIL), ("".join(map(chr, (97, 108, 116, 101, 114, 110, 97, 116, 101))), "".join(map(chr, (113, 97)))))
NAME = re.compile("|".join(head + r"[.\-_]?" + tail for head, tail in NAMES), re.IGNORECASE)


def holding(files: dict) -> list:
    """The paths, of {path: text}, that hold the name in the path or in the text."""
    return sorted(p for p, text in files.items() if NAME.search(p) or NAME.search(text))


def test_no_tracked_file_holds_the_name():
    tracked = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, check=True).stdout.decode("utf-8")
    files = {name: (ROOT / name).read_bytes().decode("utf-8", errors="ignore")
             for name in tracked.split("\0") if name and (ROOT / name).is_file()}
    assert len(files) > 100                                   # the list was read
    assert holding(files) == []


@pytest.mark.parametrize("joint", ["", ".", "-", "_"])
def test_every_spelling_is_seen_in_a_text_and_in_a_path(joint):
    for head, tail in NAMES:
        _is_seen(head.upper() + joint + tail)


def _is_seen(name):
    assert holding({"a.md": f"see {name} there", "b/" + name + ".json": "{}", "c.md": "nothing"}) == sorted(["a.md", "b/" + name + ".json"])
