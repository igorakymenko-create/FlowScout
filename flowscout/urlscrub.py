"""Query values are data about a person or a session, not about the application (`?name=ivan`, `?user=olga`,
`?next=/checkout/<uuid>`, `?token=...`). They never reach a file or the console.

The rule (Dec 2026): every query value becomes `*`, except
  - a value of a key on the allow-list: the page-shaping keys below plus `query_allow` of the config;
  - a value that is itself a path (`next=/checkout/<uuid>`), which says where the page leads: it is kept as a path, with
    its numeric / uuid segments and query values replaced the way a URL path is (`/checkout/*`).
Short words are NOT kept by default: `?name=ivan` is a person.

Used for the URL pattern (`fingerprint.normalize_url`, so a value that changes at every request is one state, not many)
and, as `scrub_text` / `scrub_doc`, at every place a run's text leaves the process: flows.json, state.json, the change
report, the HTML report, the console. The operator's own `start_url` and the `config` block are left as written."""
from __future__ import annotations

import re
from urllib.parse import parse_qsl, quote_plus, unquote, urlencode, urlsplit

BUILTIN_ALLOW = frozenset({"tab", "page", "sort", "lang", "view"})
_NUMERIC = re.compile(r"^\d+$")
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
# `?a=b&c=d` after a character a path or a host ends with; stops at what ends a URL in text, JSON or HTML. `&amp;` joins.
_QUERY_IN_TEXT = re.compile(r"(?<=[\w/.\-%*])\?([\w.\-%\[\]*]+=[^\s\"'<>#\\&]*(?:&(?:amp;)?[\w.\-%\[\]*]+=[^\s\"'<>#\\&]*)*)")
_SKIP_KEYS = frozenset({"config", "start_url"})   # an operator's own words

_allow: set = set(BUILTIN_ALLOW)


def configure(config: dict | None) -> None:
    """Take `query_allow` from the config of the run that is starting (or being read)."""
    extra = (config or {}).get("query_allow") or []
    if not isinstance(extra, list) or not all(isinstance(k, str) and k for k in extra):
        raise ValueError('"query_allow" must be a list of query keys, e.g. ["filter", "q_type"]')
    _allow.clear()
    _allow.update(BUILTIN_ALLOW)
    _allow.update(k.lower() for k in extra)


def allowed() -> frozenset:
    return frozenset(_allow)


def path_of(path: str) -> str:
    """A URL path with its numeric / uuid segments replaced by `*`."""
    return "/".join("*" if _NUMERIC.match(seg) or _UUID.match(seg) else seg for seg in path.split("/"))


def value_of(key: str, value: str) -> str:
    if key.lower() in _allow or value in ("*", "%2A"):          # already a placeholder: a second pass changes nothing
        return value
    plain = unquote(value)
    if plain.startswith("/") and not plain.startswith("//"):
        parts = urlsplit(plain)
        inner = "&".join(f"{k}={value_of(k, v)}" for k, v in sorted(parse_qsl(parts.query, keep_blank_values=True)))
        return path_of(parts.path) + ("?" + inner if inner else "")
    return "*"


def scrub_pairs(query: str) -> str:
    """`a=1&b=x` as it may be written: sorted by key, every value by `value_of`."""
    pairs = [(k, value_of(k, v)) for k, v in parse_qsl(query, keep_blank_values=True)]
    return urlencode(sorted(pairs))


def scrub_text(text: str) -> str:
    """`text` with the query values of every URL in it replaced (the order of the pairs is kept)."""
    if "?" not in text:
        return text

    def one(match: re.Match) -> str:
        joiner = "&amp;" if "&amp;" in match.group(1) else "&"
        out = []
        for pair in re.split(r"&(?:amp;)?", match.group(1)):
            key, _eq, value = pair.partition("=")
            new = value_of(unquote(key), value) if value else value
            out.append(f"{key}={new if new == value else quote_plus(new)}")
        return "?" + joiner.join(out)

    return _QUERY_IN_TEXT.sub(one, text)


def href_selector(tag: str, href: str) -> str:
    """The CSS selector of a link by its `href`. A saved run holds `*` where the page had a query value, so a link is found
    by the part that is kept: the path and the keys (`a[href^="/p?"][href*="name="]`), never by the value."""
    base, _q, query = href.partition("?")
    if not any(v in ("*", "%2A") for _k, v in parse_qsl(query, keep_blank_values=True)):
        return f'{tag}[href="{href}"]'
    parts = [f'{tag}[href^="{base}?"]']
    for k, v in parse_qsl(query, keep_blank_values=True):
        parts.append(f'[href*="{k}="]' if v in ("*", "%2A") else f'[href*="{k}={v}"]')
    return "".join(parts)


def _replay_meta(text: str) -> str:
    """The descriptor a replay finds an element by: scrubbed like any text, except a direct navigation, whose address is
    the operator's own (a seed URL of the config) and is what the replay goes to."""
    import json
    try:
        meta = json.loads(text)
    except ValueError:
        return scrub_text(text)
    if isinstance(meta, dict) and meta.get("tag") == "direct-nav":
        return text
    return scrub_text(text)


def scrub_doc(obj, key: str = ""):
    """A copy of a JSON-able document with `scrub_text` applied to every string, but the operator's own `config` block
    and `start_url`."""
    if key in _SKIP_KEYS:
        return obj
    if key == "replay_meta" and isinstance(obj, str):
        return _replay_meta(obj)
    if isinstance(obj, str):
        return scrub_text(obj)
    if isinstance(obj, dict):
        return {k: scrub_doc(v, str(k)) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [scrub_doc(v, key) for v in obj]
    return obj
