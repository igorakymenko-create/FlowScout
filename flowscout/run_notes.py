"""Notes about the CONDITIONS a reference run was taken under (`run_notes.json`, next to its flows.json).

A reference taken while a fault flag was on is a reference of a broken world: every verdict against it comes out
inverted and nothing in the data shows it. So before a reference is taken the flagd flag file is checked and its
state written here (`flowscout flags --flagd-file FILE --run DIR`); `rerun` copies the notes into its header, and
says so when they are missing or show a flag on. Nothing here feeds identity (fingerprints, flow identity, dedup,
change detection).
"""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

FILE = "run_notes.json"
_OFF_VALUES = (False, 0, 0.0, None, "", "off")


class NotesError(ValueError):
    pass


def _targeting_variants(rule):
    """The variant names a targeting rule can return, when it is a plain json-logic `if` whose results are
    literal variant names (the shape flagd's own UI writes); None when it is anything else (fractional,
    nested, computed): such a rule is not evaluated."""
    if not isinstance(rule, dict) or set(rule) != {"if"} or not isinstance(rule["if"], list) or not rule["if"]:
        return None
    args = rule["if"]
    results = [a for i, a in enumerate(args) if i % 2 == 1 or (i == len(args) - 1 and len(args) % 2 == 1 and i > 0)]
    return set(results) if results and all(isinstance(r, str) for r in results) else None


def flagd_state(doc: dict) -> dict:
    """Which flags of a flagd file are ON. A flag is on when it is ENABLED and its default variant's value is
    not false/0/"off", or a targeting rule of the simple `if` shape can return a variant whose value is on (a
    rule that returns "on" for ONE product makes that product's failure permanent). A flag whose targeting is
    of another shape cannot be evaluated here and is listed apart, not assumed off."""
    flags = doc.get("flags") if isinstance(doc, dict) else None
    if not isinstance(flags, dict):
        raise NotesError("not a flagd flag file (no \"flags\" object)")
    active, unevaluated = [], []
    for name, flag in sorted(flags.items()):
        if not isinstance(flag, dict) or flag.get("state", "ENABLED") != "ENABLED":
            continue
        values = flag.get("variants") or {}
        variant = flag.get("defaultVariant")
        found = [(variant, "default")] if values.get(variant) not in _OFF_VALUES else []
        if flag.get("targeting"):
            returned = _targeting_variants(flag["targeting"])
            if returned is None:
                unevaluated.append({"flag": name, "variant": variant, "why": "has targeting rules that are not evaluated"})
            else:
                found += [(v, "targeting rule") for v in sorted(returned) if values.get(v) not in _OFF_VALUES]
        if found:
            v, how = found[0]
            active.append({"flag": name, "variant": v, "value": values.get(v), "by": how})
    return {"flags_checked": len(flags), "active": active, "unevaluated": unevaluated,
            "all_off": not active and not unevaluated}


def read_flags(flagd_file) -> dict:
    """The state of a flagd flag file right now (`flagd_state` plus where it came from, its hash and when)."""
    raw = Path(flagd_file).read_bytes()
    try:
        state = flagd_state(json.loads(raw.decode("utf-8")))
    except (ValueError, UnicodeDecodeError) as exc:
        raise NotesError(f"cannot read {flagd_file}: {exc}") from exc
    state.update(source=str(flagd_file), sha256=hashlib.sha256(raw).hexdigest(),
                 checked_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    return state


def record_flags(run_dir, flagd_file) -> dict:
    """Write the flags' state into `run_dir/run_notes.json` (other keys are kept) and return it."""
    state = read_flags(flagd_file)
    notes = read(run_dir) or {}
    notes["flags"] = state
    Path(run_dir).mkdir(parents=True, exist_ok=True)
    Path(run_dir, FILE).write_text(json.dumps(notes, indent=2, ensure_ascii=False), encoding="utf-8")
    return notes


def read(run_dir) -> dict | None:
    try:
        doc = json.loads(Path(run_dir, FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def concerns(notes: dict | None) -> list[str]:
    """What a reader of these notes should be told: nothing recorded, or a flag on."""
    if not notes or "flags" not in notes:
        return [f"the reference run has no recorded flag state ({FILE}): whether the system was healthy when it was "
                "taken is not known"]
    flags = notes["flags"]
    out = []
    if flags.get("active"):
        out.append("the reference run was taken with fault flags ON: "
                   + ", ".join(f"{a['flag']}={a['variant']}" for a in flags["active"]))
    if flags.get("unevaluated"):
        out.append("flags with targeting rules were not evaluated: " + ", ".join(u["flag"] for u in flags["unevaluated"]))
    return out
