"""The values a config gets when it does not say, in one place: the crawler, the network guard, resume, handoff, the
report and the web form all take them from here."""
from __future__ import annotations

# A config that does not say `allow_mutating: true` sends nothing that changes data. Until 2026-12-28 the crawler and
# the guard read a missing key as true, against what the README promised.
ALLOW_MUTATING = False
# limits
MAX_DEPTH = 6
MAX_BREADTH_PER_STATE = 8
MAX_STATES = 30
MAX_FLOWS = 50
MAX_ACTION_REPEAT = 2
ACTION_TIMEOUT_MS = 8000
API_WAIT_MS = 1500
STABLE_QUIET_MS = 700
# outside services and extra pages
EXCURSION_MAX_DEPTH = 4
EXCURSION_MAX_BREADTH = 1
MAX_SEED_URLS = 50
# the older comparison by meaning
SEMANTIC_THRESHOLD = 0.95
GAP_THRESHOLD = 0.74


def allows_mutating(config: dict) -> bool:
    """Only a JSON `true` turns the protection off: a missing key, null or the text "false" do not."""
    return config.get("allow_mutating", ALLOW_MUTATING) is True


def record_mutating(config: dict) -> dict:
    """What a run keeps of the value it used (RunResult.mutating)."""
    return {"allowed": allows_mutating(config), "by_default": "allow_mutating" not in config}


def mutating_of(run) -> tuple[bool, bool]:
    """(allowed, by default) as it was for a saved run. A run without the record is from before it: then a missing key
    meant true, and nothing but a `false` turned the protection on."""
    if run.mutating:
        return bool(run.mutating["allowed"]), bool(run.mutating["by_default"])
    return run.config.get("allow_mutating", True) is not False, "allow_mutating" not in run.config


def mutating_text(allowed: bool, by_default: bool) -> str:
    return ("allowed" if allowed else "withheld") + (" (default: the config has no allow_mutating)" if by_default else "")
