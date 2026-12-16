"""Reading a saved run back. `flows.json` holds markers where the config had credential values; with the config at
hand the text is restored exactly, so that a replay finds its elements and identities are the live run's."""
from __future__ import annotations

import json
from pathlib import Path

from . import redaction, urlscrub
from .models import RunResult


def _values_from(config_path, config):
    """(the config with real values, its env refs) or (None, None)."""
    if config is None:
        if not config_path or not Path(config_path).is_file():
            return None, None
        config = json.loads(Path(config_path).read_text(encoding="utf-8"))
    from .crawler import _apply_payment_sandbox
    resolved, refs = redaction.resolve_env(config)
    return _apply_payment_sandbox(resolved), refs


def load_run(run_dir, config_path: str = "", config: dict | None = None, require: str = "") -> RunResult:
    """`config_path` (--config) overrides the file `flows.json` names; `config` is one held in memory (the web UI).
    `require`: the command that cannot work without the values, for the message."""
    doc = json.loads((Path(run_dir) / "flows.json").read_text(encoding="utf-8"))
    urlscrub.configure(doc.get("config"))
    wanted = redaction.marked(doc.get("config") or {})
    masker = None
    if wanted:
        source = config_path or doc.get("config_file") or ""
        why = ""
        try:
            values, refs = _values_from(source, config)
        except (OSError, ValueError) as exc:
            if require:
                raise redaction.MissingValues(f"{require}: cannot take the credential values from {source}: {exc}")
            values, refs, why = None, None, str(exc)
        if values is not None:
            masker = redaction.from_config(values, refs)
            if masker is not None:
                doc = masker.unmask(doc)
        missing = redaction.marked(doc.get("config") or {})
        if require and missing:
            where = f"{source} does not give them" if source and not why else "no config file to take them from"
            raise redaction.MissingValues(f"{require}: this run does not hold the values of {', '.join(missing)} and "
                                          f"{where}: give the run's config with --config")
    run = RunResult.from_json(doc)
    if masker is not None:
        run.masker = masker
    return run
