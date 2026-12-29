"""What the web UI may hand to the page or take from it. A password, a card number or a session never passes: the page
works with the NAME of an environment variable (the value is in .env.local). A value an older config already holds
stays in its file, stands as KEPT on the page, and is put back from the file on the server."""
from __future__ import annotations

import copy
import re

from .. import embeddings, redaction, scenario_model

KEPT = "__kept_in_the_file__"
# A field is a secret unless its name says it is a plain one: a name nobody thought of must not show its value.
SECRET_FIELD = r"pass|pwd|pw$|card|cvv|cvc|secret|token|key|(^|[_-])pin($|[_-])"
PLAIN_FIELD = r"user|e-?mail|login|name|account|tenant|organi[sz]ation|company|domain"
_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_NEW_NAME = re.compile(r"[A-Z_][A-Z0-9_]*")


def is_secret(field: str) -> bool:
    return bool(re.search(SECRET_FIELD, field, re.I)) or not re.search(PLAIN_FIELD, field, re.I)


def model_keys() -> set[str]:
    """The names of FlowScout's own keys: never typed into a site's form."""
    named = {"OPENAI_API_KEY", "VOYAGE_API_KEY", "ANTHROPIC_API_KEY"} | {p["key_env"] for p in embeddings._PROVIDERS.values()}
    return named | {key_env for _model, key_env in scenario_model.PROVIDERS.values()}


def _values(config: dict):
    """(place, holder, key, secret) of everything typed into a site, and of an inline session."""
    people = config.get("personas") or []
    if not people:
        people = [config]                                  # "credentials" is the first persona
    for n, person in enumerate(people):
        for key in (person.get("credentials") or {}):
            yield ("user", n, key), person["credentials"], key, is_secret(key)
    fields = (config.get("payment_sandbox") or {}).get("fields") or {}
    for key in fields:
        yield ("card", 0, key), fields, key, True
    session = lambda v: isinstance(v, dict) or v == KEPT
    if session(config.get("storage_state")):
        yield ("session", 0, ""), config, "storage_state", True
    for n, step in enumerate((config.get("handoff") or {}).get("steps") or []):
        if session(step.get("storage_state")):
            yield ("session", n + 1, ""), step, "storage_state", True


def _says(place: tuple) -> str:
    kind, n, key = place
    if kind == "session":
        return "storage_state" if n == 0 else f"handoff step {n}: storage_state"
    return key if kind == "card" or n == 0 else f"persona {n + 1}: {key}"


def _is_ref(value) -> bool:
    return value in ("", None) or bool(isinstance(value, str) and _REF.fullmatch(value))


def for_page(config: dict) -> tuple[dict, list[str]]:
    """(the config as the page may see it, the places whose value stayed behind)."""
    out, kept = copy.deepcopy(config), []
    for place, holder, key, secret in _values(out):
        if secret and not _is_ref(holder[key]):
            holder[key] = KEPT
            kept.append(_says(place))
    return out, kept


def from_page(config: dict, stored: dict | None = None) -> dict:
    """The page's config with what it was never given put back from `stored`, the file it was loaded from. ValueError
    for a value where a variable name belongs."""
    out = copy.deepcopy(config)
    before = {place: holder[key] for place, holder, key, _ in _values(stored or {})}
    for place, holder, key, secret in _values(out):
        value = holder[key]
        if value == KEPT:
            if place not in before:
                raise ValueError(f"{_says(place)}: its value is in another config file and is not copied. Put it into "
                                 ".env.local and give the variable's name")
            holder[key] = before[place]
            continue
        refs = redaction._ENV_REF.findall(value) if isinstance(value, str) else []
        if set(refs) & model_keys():
            raise ValueError(f"{_says(place)}: that is a key of an AI provider; it is never typed into a site")
        if not secret or before.get(place) == value or value in ("", None):
            continue
        if not (_is_ref(value) and _NEW_NAME.fullmatch(refs[0] if refs else "")):
            raise ValueError(f"{_says(place)}: give the NAME of an environment variable (capital letters, for example "
                             "SITE_PASSWORD) and put the value into .env.local; the page does not take the value")
    return out
