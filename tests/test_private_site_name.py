"""A local test project is a real private site: its name stays out of the repository. The name is spelled here by character
codes only, so that this file does not hold it either."""
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
HEAD, TAIL = "".join(map(chr, (97, 109))), "".join(map(chr, (102, 105, 116)))
NAME = re.compile(HEAD + r"[.\-_]?" + TAIL, re.IGNORECASE)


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
    name = HEAD.upper() + joint + TAIL
    assert holding({"a.md": f"see {name} there", "b/" + name + ".json": "{}", "c.md": "nothing"}) == sorted(["a.md", "b/" + name + ".json"])
