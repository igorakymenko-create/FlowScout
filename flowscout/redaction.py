"""Values from `credentials` are never written to disk or to the console.

In memory a run holds the real values: the crawler types them, fingerprints are computed from the live page. What is
WRITTEN carries a marker instead -- the config's own `${SITE_PASSWORD}` when it was written that way, else
`${credentials.KEY}` -- and a command that replays a saved run puts the text back from the config (`load_run`).

Which values are replaced where (`_scope`): everywhere, as a whole word, when the value is distinct enough; a short
one (`Admin`, a CVV) only where a URL or a message is kept, because it is also an ordinary word of the page; one or
two characters only in the config block, where the value is replaced by its place, not by its text."""
from __future__ import annotations

import copy
import json
import os
import re
from urllib.parse import quote, quote_plus

from . import urlscrub

_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_MARKER = re.compile(r"\$\{[^{}]*\}")
_PLACED = re.compile(r"\$\{(?:credentials|personas|payment_sandbox)\.[^{}]*\}")       # a marker inside a run's text
_SECRET_KEY = re.compile(r"pass|pwd|card|cvv|cvc|secret|token|(^|[_-])pin($|[_-])", re.I)

# Where a control's quoted name stays although it reads like a short value: the crawl's own sentences.
_SAYS = frozenset({"message", "reason", "why"})

# Where a short value is still replaced: the fields that hold a URL or what was said back.
_FIELDS = frozenset({
    "start_url", "raw_url", "url_pattern", "end_url_pattern", "url", "href", "path", "opened_new_page",
    "dialog_message", "validation_errors", "detail", "message", "error", "reason", "why", "state_note",
})

# Every masker made by this process: what the console must not show (cli.MaskedStream).
ACTIVE: list["Masker"] = []


class ConfigError(ValueError):
    pass


class MissingValues(ValueError):
    """A command needs the values a saved run no longer holds."""


def _locations(config: dict):
    """(where it sits in the config, the dict that holds it, key) of every credential value."""
    for key in (config.get("credentials") or {}):
        yield f"credentials.{key}", config["credentials"], key
    for person in config.get("personas") or []:
        for key in (person.get("credentials") or {}):
            yield f"personas.{person.get('name', 'default')}.{key}", person["credentials"], key
    fields = (config.get("payment_sandbox") or {}).get("fields") or {}
    for key in fields:
        yield f"payment_sandbox.{key}", fields, key


def resolve_env(config: dict, env=None) -> tuple[dict, dict]:
    """(a copy of the config with `${NAME}` in credential values filled from the environment, {location: the text as
    written} of those that used one). An unset variable stops the command: typing "${SITE_PASSWORD}" into a site's
    login form is never what was meant."""
    env = os.environ if env is None else env
    out = copy.deepcopy(config)
    refs = {}
    for location, holder, key in _locations(out):
        written = holder[key]
        if not isinstance(written, str) or not _ENV_REF.search(written):
            continue
        missing = sorted({n for n in _ENV_REF.findall(written) if not env.get(n)})
        if missing:
            raise ConfigError(f"{location} refers to {', '.join('${%s}' % n for n in missing)}, which is not set "
                              "(set it in the environment or in .env.local)")
        holder[key] = _ENV_REF.sub(lambda m: env[m.group(1)], written)
        refs[location] = written
    return out, refs


def _scope(key: str, value: str) -> str:
    if len(value) < 3:
        return "config"
    if len(value) >= 6 and (_SECRET_KEY.search(key) or len(value) >= 8 or not value.isalpha()):
        return "all"
    return "fields"


def _variants(value: str) -> list[tuple[str, str]]:
    """The ways a value is spelled inside other text: as it is, inside a URL, inside a JSON string (`replay_meta`)."""
    out, seen = [], set()
    for tag, spelled in (("", value), ("|url", quote(value, safe="")), ("|plus", quote_plus(value)),
                         ("|json", json.dumps(value)[1:-1]), ("|jsonu", json.dumps(value, ensure_ascii=False)[1:-1])):
        if spelled and spelled not in seen:
            seen.add(spelled)
            out.append((tag, spelled))
    return out


class Masker:
    def __init__(self, config: dict, refs: dict | None = None):
        """`config`: with real values. `refs`: resolve_env's, for values written as `${NAME}`."""
        refs = refs or {}
        self.markers: dict[str, str] = {}            # location -> marker
        self.spelled: dict[str, tuple[str, str]] = {}          # spelled value -> (marker, scope)
        self.restore: dict[str, str] = {}            # marker -> spelled value
        self.names: set = set()                      # names of controls the run has seen
        for location, holder, key in _locations(config):
            value = str(holder[key])
            if not value or _MARKER.fullmatch(value):
                continue
            base = "${%s}" % location                # in text: the place, never anything made from the value
            as_written = refs.get(location) or ""
            self.markers[location] = as_written if _ENV_REF.fullmatch(as_written) else base       # in the config block
            self.restore[self.markers[location]] = value
            for tag, spelled in _variants(value):
                marker = base[:-1] + tag + "}"
                self.restore[marker] = spelled
                self.spelled.setdefault(spelled, (marker, _scope(key, value)))
        self._patterns = {wide: self._pattern(wide) for wide in (False, True)}
        if not any(other.restore == self.restore for other in ACTIVE):
            ACTIVE.append(self)

    def _pattern(self, in_field: bool):
        wanted = ("all", "fields") if in_field else ("all",)
        values = sorted((s for s, (_m, scope) in self.spelled.items() if scope in wanted), key=len, reverse=True)
        if not values:
            return None
        # a marker already there is matched first and left alone; values only as whole words
        return re.compile(r"(\$\{[^{}]*\})|(?<![A-Za-z0-9_])(" + "|".join(map(re.escape, values)) + r")(?![A-Za-z0-9_])")

    def text(self, text: str, in_field: bool = False, says: bool = False) -> str:
        """`says`: a sentence that quotes controls by name ('Action \'Open "Admin"\' raised an error')."""
        pattern = self._patterns[in_field]
        if pattern is None:
            return text

        def put(m):
            if m.group(1):
                return m.group(1)
            value = m.group(2)
            marker, scope = self.spelled[value]
            quoted = m.string[max(m.start() - 1, 0):m.start()] == '"' and m.string[m.end():m.end() + 1] == '"'
            return value if says and quoted and scope == "fields" and value in self.names else marker

        return pattern.sub(put, text)

    def mask(self, obj, field: str = ""):
        """A copy of a JSON-able document with every value replaced by its marker. A `config` block inside it has
        its credential values replaced by their place, whatever their length."""
        if isinstance(obj, str):
            return self.text(obj, field in _FIELDS, field in _SAYS)
        if isinstance(obj, dict):
            return {k: (self.config(v) if k == "config" and isinstance(v, dict) else
                        self.mask(v, field if field in _FIELDS else str(k))) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [self.mask(v, field) for v in obj]
        return obj

    def config(self, config: dict) -> dict:
        out = copy.deepcopy(config)
        for location, holder, key in _locations(out):
            marker = self.markers.get(location)
            if marker is None and holder[key] not in ("", None) and not _MARKER.fullmatch(str(holder[key])):
                marker = "${%s}" % location
            if marker:
                holder[key] = marker
        return {k: self.mask(v, str(k)) for k, v in out.items()}      # the rest by value; a marker is left alone

    def unmask(self, obj):
        if isinstance(obj, str):
            return _MARKER.sub(lambda m: self.restore.get(m.group(0), m.group(0)), obj)
        if isinstance(obj, dict):
            return {k: self.unmask(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.unmask(v) for v in obj]
        return obj


def hashed(text: str, masker: "Masker | None" = None, in_field: bool = False) -> str:
    """What a hash over page text is taken from: the text AS IT IS WRITTEN, its markers collapsed to one token. A hash
    over the live text would let anyone with the written run try values until it matches (a CVV is 1000 tries).
    Without a masker the text is a saved run's, already written."""
    if masker is not None:
        text = masker.text(text, in_field)
    return _PLACED.sub("${}", text)


def shown(text: str, in_field: bool = False) -> str:
    """`text` without the values of any run this process made or read: for what leaves it other than as a run's own
    documents (the console, an embeddings provider, the web UI's error messages)."""
    for masker in ACTIVE:
        text = masker.text(text, in_field)
    return urlscrub.scrub_text(text)       # and the query values of any URL in it (urlscrub.py)


def from_config(config: dict, refs: dict | None = None) -> "Masker | None":
    """A masker for a config that holds values; None when there is nothing to keep out of the output."""
    if not any(str(h[k]) and not _MARKER.fullmatch(str(h[k])) for _l, h, k in _locations(config or {})):
        return None
    return Masker(config, refs)


def marked(config: dict) -> list[str]:
    """The places of a saved config whose value is a marker."""
    return [location for location, holder, key in _locations(config or {}) if _MARKER.fullmatch(str(holder[key]))]
