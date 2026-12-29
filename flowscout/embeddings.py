"""Text embeddings, used by semantic_dedup.py and gap_analysis.py to
catch flow duplicates / TCMS matches that exact/structural comparison
misses -- same intent, different wording or action sequence.

Multi-provider abstraction added (Aug 2026) -- originally Gemini-only,
with the choice hardcoded (`_API_KEY_ENV = "GEMINI_API_KEY"`, no
abstraction at all). Widened after a direct question: not every operator
has a Gemini key -- some run on Anthropic (which has no embeddings model
of its own; Voyage AI is Anthropic's own recommended embeddings partner)
or a local model.

**openai and voyage are commented out below, PAUSED, not removed --
Aug 2026.** Both were written from each provider's documented API
contract with no live key to test against (unlike everything else in
this project -- see ROADMAP.md throughout). A real OpenAI key became
available and was used for the first live check: `GET /v1/models`
succeeded (key valid, `text-embedding-3-small` visible), but the actual
embeddings call returned `429 insufficient_quota` -- an account-level
billing/balance problem, not a bug in the request/response handling
here (confirmed: it's a different error code than a rate-limit error
would be). Still genuinely unverified as a result -- the one thing that
actually matters (does the success-path response parsing match a real
200 payload) was never exercised. Commented out at the user's explicit
request rather than left registered-but-broken. To re-enable: uncomment
the OpenAI/Voyage sections below and their two lines in `_PROVIDERS`,
then re-run the smoke test once billing is sorted:
`python -c "from flowscout.embeddings import embed_text; print(len(embed_text('hello world', provider='openai')))"`
should print a plausible vector length (1536 for text-embedding-3-small)
with no exception. Voyage (voyage-3.5, 1024-dim) has had no live check
at all yet, key or no key.

**Threshold calibration does NOT carry over between providers.**
semantic_dedup.py's 0.95 and gap_analysis.py's 0.74 were both measured
empirically against Gemini's own similarity distribution -- real false-
merge bugs were found and fixed while calibrating them (see ROADMAP.md's
M1/M2 entries), not picked once and assumed correct. A different
provider's embedding space won't necessarily cluster the same way at
the same thresholds. Switching provider without redoing that same
live-measurement discipline risks silently reintroducing exactly the
bugs those thresholds exist to prevent -- pass an explicit threshold
(don't trust the Gemini-tuned defaults) until you've measured your own
provider's distribution the same way. Moot while openai/voyage are
paused, kept here for whoever re-enables them.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

from . import redaction

DEFAULT_PROVIDER = "gemini"
HOSTS = {"gemini": "generativelanguage.googleapis.com"}

# Batching + retry-with-backoff (Aug 2026) -- added directly from a
# real run hitting Gemini's free-tier "embed_content_free_tier_requests"
# quota (100 requests/minute) suspiciously fast. Root cause, found by
# reading semantic_dedup.py/gap_analysis.py rather than assuming the
# limit itself was unusually low: every embedding comparison in this
# project issued ONE unbatched HTTP call per text -- one per unique
# flow in dedup, plus one per skipped-candidate/error/discovered-but-
# unwalked-candidate/TCMS-item in gap analysis. A single crawl with a
# TCMS export attached can easily need 60-150+ individual embeddings,
# comfortably exceeding a 100/min ceiling with zero batching and zero
# backoff. Two independent fixes, chosen together rather than either
# alone papering over the other: batch calls (see embed_texts_batch
# below) cut the NUMBER of HTTP requests roughly 100x, and retrying a
# 429 using the wait time Gemini's own error body already names
# ("Please retry in 42.86s") smooths over whatever this doesn't
# eliminate outright, instead of failing the whole dedup/gap-analysis
# pass on the first rate-limit hit.
_RETRY_SECONDS_RE = re.compile(r"retry in ([\d.]+)\s*s", re.IGNORECASE)
_MAX_RETRIES = 2
_MAX_RETRY_WAIT_S = 60.0  # never block a crawl for more than a minute on one retry
_MAX_BATCH_SIZE = 100


def _parse_retry_seconds(detail: str) -> float | None:
    m = _RETRY_SECONDS_RE.search(detail)
    return float(m.group(1)) if m else None


def _post_json_with_retry(url: str, body: bytes, headers: dict) -> dict:
    """Shared by every provider's single and batch embed calls. Retries
    ONLY a 429, and only up to `_MAX_RETRIES` times, honoring the wait
    time the API's own error body names (capped at `_MAX_RETRY_WAIT_S`
    so a client bug or an unusually long suggested wait can't hang a
    crawl indefinitely) -- falls back to a flat 5s if the body doesn't
    name one. Any other HTTP error, or a 429 on the last retry,
    propagates as EmbeddingsUnavailable exactly as a single un-retried
    call already did before this existed."""
    last_detail = ""
    for attempt in range(_MAX_RETRIES + 1):
        req = urllib.request.Request(url, data=body, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            if exc.code != 429 or attempt == _MAX_RETRIES:
                raise EmbeddingsUnavailable(f"embeddings API returned {exc.code}: {detail}") from exc
            last_detail = detail
            wait_s = min(_parse_retry_seconds(detail) or 5.0, _MAX_RETRY_WAIT_S)
            time.sleep(wait_s)
        except urllib.error.URLError as exc:
            raise EmbeddingsUnavailable(f"embeddings API unreachable: {exc}") from exc
    raise EmbeddingsUnavailable(f"embeddings API still rate-limited after {_MAX_RETRIES} retries: {last_detail}")


class EmbeddingsUnavailable(Exception):
    """Embeddings can't be computed right now (no key, API error, network,
    unknown provider). Callers catch this and degrade to structural-dedup-
    only / not_found gap status -- a crawl should never fail just because
    semantic comparison couldn't run."""


# ---------------------------------------------------------------------
# Gemini -- the original, live-verified implementation (see module
# docstring). Unchanged in behavior from before the provider split.
# ---------------------------------------------------------------------
# Model choice: there is no Flash/Pro split for Gemini embeddings (that's
# a generative-model concept) -- as of Aug 2026 the available embedding
# models are gemini-embedding-001, gemini-embedding-2, and
# gemini-embedding-2-preview. Verified live against this project's own
# key (GET /v1beta/models) rather than docs, which gave inconsistent
# answers across pages. gemini-embedding-001 has a documented free-tier
# quota problem on batch embedding
# (github.com/RooCodeInc/Roo-Code/issues/5713, HTTP 429 on the "Batch
# Embed Content API requests" metric); gemini-embedding-2 is GA (not
# preview), doubles the input token limit (8192 vs 2048 -- matters once
# flows have many steps), and passed an 8-call back-to-back burst test on
# this key with zero failures, same as -001. No reason found to prefer
# -001 or the -preview variant.
_GEMINI_MODEL = "gemini-embedding-2"
_GEMINI_ENDPOINT = f"https://generativelanguage.googleapis.com/v1beta/models/{_GEMINI_MODEL}:embedContent"
# batchEmbedContents (Aug 2026) -- verified live before relying on it
# (this project's own convention throughout, see ROADMAP.md): a real
# 3-text request against this exact endpoint returned
# {"embeddings": [{"values": [...]}, ...], "usageMetadata": {...}},
# values in the same order as the requests -- exactly the documented
# shape, no surprises, so no defensive re-checking beyond the existing
# KeyError/TypeError guard below.
_GEMINI_BATCH_ENDPOINT = f"https://generativelanguage.googleapis.com/v1beta/models/{_GEMINI_MODEL}:batchEmbedContents"
_GEMINI_KEY_ENV = "GEMINI_API_KEY"


def _gemini_configured() -> bool:
    return bool(os.environ.get(_GEMINI_KEY_ENV))


def _gemini_embed(text: str, task_type: str) -> list[float]:
    key = os.environ.get(_GEMINI_KEY_ENV)
    if not key:
        raise EmbeddingsUnavailable(f"{_GEMINI_KEY_ENV} is not set")

    body = json.dumps({
        "content": {"parts": [{"text": text}]},
        "embedContentConfig": {"taskType": task_type},
    }).encode("utf-8")
    payload = _post_json_with_retry(
        _GEMINI_ENDPOINT, body,
        {"Content-Type": "application/json", "x-goog-api-key": key},
    )
    try:
        return payload["embedding"]["values"]
    except (KeyError, TypeError) as exc:
        raise EmbeddingsUnavailable(f"Unexpected response shape from Gemini embeddings API: {payload}") from exc


def _gemini_embed_batch(texts: list[str], task_type: str) -> list[list[float]]:
    """Up to `_MAX_BATCH_SIZE` texts in ONE HTTP call -- embed_texts_batch
    (below) is what actually chunks a longer list down to that size
    before calling this, so this itself does no chunking of its own."""
    key = os.environ.get(_GEMINI_KEY_ENV)
    if not key:
        raise EmbeddingsUnavailable(f"{_GEMINI_KEY_ENV} is not set")

    body = json.dumps({
        "requests": [
            {"model": f"models/{_GEMINI_MODEL}", "content": {"parts": [{"text": t}]}, "taskType": task_type}
            for t in texts
        ]
    }).encode("utf-8")
    payload = _post_json_with_retry(
        _GEMINI_BATCH_ENDPOINT, body,
        {"Content-Type": "application/json", "x-goog-api-key": key},
    )
    try:
        return [e["values"] for e in payload["embeddings"]]
    except (KeyError, TypeError) as exc:
        raise EmbeddingsUnavailable(f"Unexpected response shape from Gemini batch embeddings API: {payload}") from exc


# ---------------------------------------------------------------------
# OpenAI -- PAUSED, see module docstring (key obtained, but blocked on
# account billing/quota before the actual embed call could be verified).
# Commented out rather than left registered with a provider that's known
# not to work yet. Uncomment this block + its line in _PROVIDERS below
# to re-enable.
# ---------------------------------------------------------------------
# text-embedding-3-small over -large: cheaper, and semantic_dedup/
# gap_analysis only ever need relative similarity within one run, not
# maximum absolute embedding quality -- the same "GA, practical default"
# reasoning gemini-embedding-2 was picked for, not a measured comparison
# (no key to measure with). Reconsider once real usage data exists.
# _OPENAI_MODEL = "text-embedding-3-small"
# _OPENAI_ENDPOINT = "https://api.openai.com/v1/embeddings"
# _OPENAI_KEY_ENV = "OPENAI_API_KEY"
#
#
# def _openai_configured() -> bool:
#     return bool(os.environ.get(_OPENAI_KEY_ENV))
#
#
# def _openai_embed(text: str, task_type: str) -> list[float]:
#     # task_type (Gemini's SEMANTIC_SIMILARITY/RETRIEVAL_QUERY/... hint)
#     # has no OpenAI equivalent -- OpenAI's embeddings API takes no
#     # comparable parameter, so it's silently accepted and ignored here
#     # rather than raising, matching how a provider-agnostic caller
#     # shouldn't need to know which providers support the hint.
#     key = os.environ.get(_OPENAI_KEY_ENV)
#     if not key:
#         raise EmbeddingsUnavailable(f"{_OPENAI_KEY_ENV} is not set")
#
#     body = json.dumps({"model": _OPENAI_MODEL, "input": text}).encode("utf-8")
#     req = urllib.request.Request(
#         _OPENAI_ENDPOINT, data=body, method="POST",
#         headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
#     )
#     try:
#         with urllib.request.urlopen(req, timeout=20) as resp:
#             payload = json.loads(resp.read())
#     except urllib.error.HTTPError as exc:
#         detail = exc.read().decode("utf-8", errors="replace")[:500]
#         raise EmbeddingsUnavailable(f"OpenAI embeddings API returned {exc.code}: {detail}") from exc
#     except urllib.error.URLError as exc:
#         raise EmbeddingsUnavailable(f"OpenAI embeddings API unreachable: {exc}") from exc
#     try:
#         return payload["data"][0]["embedding"]
#     except (KeyError, IndexError, TypeError) as exc:
#         raise EmbeddingsUnavailable(f"Unexpected response shape from OpenAI embeddings API: {payload}") from exc


# ---------------------------------------------------------------------
# Voyage AI -- PAUSED, see module docstring. No live check at all yet,
# key or no key. Commented out rather than left registered untested.
# Uncomment this block + its line in _PROVIDERS below to re-enable.
# ---------------------------------------------------------------------
# _VOYAGE_MODEL = "voyage-3.5"
# _VOYAGE_ENDPOINT = "https://api.voyageai.com/v1/embeddings"
# _VOYAGE_KEY_ENV = "VOYAGE_API_KEY"
#
#
# def _voyage_configured() -> bool:
#     return bool(os.environ.get(_VOYAGE_KEY_ENV))
#
#
# def _voyage_embed(text: str, task_type: str) -> list[float]:
#     key = os.environ.get(_VOYAGE_KEY_ENV)
#     if not key:
#         raise EmbeddingsUnavailable(f"{_VOYAGE_KEY_ENV} is not set")
#
#     # Voyage's `input` is a batch (list), even for a single string.
#     body = json.dumps({"model": _VOYAGE_MODEL, "input": [text]}).encode("utf-8")
#     req = urllib.request.Request(
#         _VOYAGE_ENDPOINT, data=body, method="POST",
#         headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
#     )
#     try:
#         with urllib.request.urlopen(req, timeout=20) as resp:
#             payload = json.loads(resp.read())
#     except urllib.error.HTTPError as exc:
#         detail = exc.read().decode("utf-8", errors="replace")[:500]
#         raise EmbeddingsUnavailable(f"Voyage embeddings API returned {exc.code}: {detail}") from exc
#     except urllib.error.URLError as exc:
#         raise EmbeddingsUnavailable(f"Voyage embeddings API unreachable: {exc}") from exc
#     try:
#         return payload["data"][0]["embedding"]
#     except (KeyError, IndexError, TypeError) as exc:
#         raise EmbeddingsUnavailable(f"Unexpected response shape from Voyage embeddings API: {payload}") from exc


# ---------------------------------------------------------------------
# Provider registry + dispatch. Every caller in this project (
# semantic_dedup.py, gap_analysis.py, web/app.py) goes through these
# three functions, never the per-provider helpers above directly.
#
# Only Gemini registered right now -- openai/voyage are commented out
# above, paused, not deleted (see module docstring). Uncomment their two
# lines below alongside their implementation blocks to re-enable.
# ---------------------------------------------------------------------
_PROVIDERS = {
    "gemini": {"configured": _gemini_configured, "embed": _gemini_embed,
               "embed_batch": _gemini_embed_batch,
               "model_name": _GEMINI_MODEL, "key_env": _GEMINI_KEY_ENV, "verified_live": True},
    # "openai": {"configured": _openai_configured, "embed": _openai_embed,
    #            "model_name": _OPENAI_MODEL, "key_env": _OPENAI_KEY_ENV, "verified_live": False},
    # "voyage": {"configured": _voyage_configured, "embed": _voyage_embed,
    #            "model_name": _VOYAGE_MODEL, "key_env": _VOYAGE_KEY_ENV, "verified_live": False},
}


def _resolve(provider: str | None) -> dict:
    name = (provider or DEFAULT_PROVIDER).lower()
    if name not in _PROVIDERS:
        raise EmbeddingsUnavailable(
            f"Unknown embeddings provider '{name}' (known: {', '.join(_PROVIDERS)})")
    return _PROVIDERS[name]


def provider_status() -> dict[str, dict]:
    """One row per known provider -- {"configured": bool, "key_env": str,
    "model_name": str, "verified_live": bool} -- for the web UI's status
    display and New Run provider picker, so an operator can see at a
    glance which provider(s) they actually have a key for, and which
    implementations have and haven't been exercised against a real call
    yet (see module docstring)."""
    return {
        name: {"configured": p["configured"](), "key_env": p["key_env"],
               "model_name": p["model_name"], "verified_live": p["verified_live"]}
        for name, p in _PROVIDERS.items()
    }


# The service is external: page texts of the crawled application leave the machine. So it is off unless the run's own
# config says so -- a key in the environment alone turns nothing on -- and the key is the user's own.
def enabled(config: dict) -> bool:
    block = config.get("embeddings")
    if block is None:
        return False
    value = block.get("enabled", False) if isinstance(block, dict) else None
    if not isinstance(value, bool):             # "false" in quotes must not turn it on
        raise redaction.ConfigError('"embeddings" must be {"enabled": true} or {"enabled": false}')
    return value


def require(config: dict) -> None:
    """Before anything starts: a config that turns the service on needs a key for it."""
    if not enabled(config):
        return
    provider = config.get("embeddings_provider") or DEFAULT_PROVIDER
    status = provider_status().get(provider)
    if status is None:
        raise redaction.ConfigError(f'unknown embeddings_provider "{provider}" (known: {", ".join(provider_status())})')
    if not status["configured"]:
        raise redaction.ConfigError(
            f'this config turns embeddings on ("embeddings": {{"enabled": true}}) but {status["key_env"]} is not set: '
            'put your own key in .env.local or the environment, or set "enabled" to false')


def missing_key(config: dict) -> str:
    """The key's name when the config turns the service on and there is none; "" otherwise."""
    if not enabled(config):
        return ""
    status = provider_status().get(config.get("embeddings_provider") or DEFAULT_PROVIDER)
    return "" if status is None or status["configured"] else status["key_env"]


def warn_without_key(config: dict) -> None:
    """Before a crawl: without a key it goes on, and says what it will not do. An unknown provider still stops it."""
    key = missing_key(config)
    if not key:
        require(config)
        return
    print(f"[flowscout] warning: embeddings are on in this config but {key} is not set: similar flows are not marked, "
          f"and nothing is sent", file=sys.stderr)


def record(config: dict) -> dict:
    """What a run says about the service; `texts_sent` grows with every call."""
    if not enabled(config):
        return {"enabled": False}
    provider = config.get("embeddings_provider") or DEFAULT_PROVIDER
    return {"enabled": True, "service": provider, "host": HOSTS.get(provider, ""), "texts_sent": 0}


FREE_TIER_NOTE = "the free Gemini tier may use the texts sent (https://ai.google.dev/gemini-api/terms)"


def note_sent(run, count: int) -> None:
    """Called BEFORE a request: the texts leave with it whether or not the answer is good."""
    if not count:
        return
    if not run.embeddings.get("enabled"):
        run.embeddings = record(run.config)
    if not getattr(run, "_told_sending", False):     # once per command, also for a saved run that had sent before
        run._told_sending = True
        print(f"[flowscout] embeddings: sending page texts to {run.embeddings['service']} "
              f"({run.embeddings['host']})", file=sys.stderr)
        if run.embeddings["service"] == "gemini":
            print(f"[flowscout] embeddings: {FREE_TIER_NOTE}", file=sys.stderr)
    run.embeddings["texts_sent"] += count


def describe(used: dict) -> str:
    if not used:
        return "not recorded (the run was saved before this was)"
    if not used.get("enabled"):
        return "off, no text was sent to an embeddings service"
    return f"{used['service']} ({used['host']}), {used['texts_sent']} text(s) sent"


def api_key_configured(provider: str | None = None) -> bool:
    return _resolve(provider)["configured"]()


def model_name(provider: str | None = None) -> str:
    return _resolve(provider)["model_name"]


def embed_text(text: str, task_type: str = "SEMANTIC_SIMILARITY", provider: str | None = None) -> list[float]:
    return _resolve(provider)["embed"](redaction.shown(text), task_type)


def embed_texts_batch(texts: list[str], task_type: str = "SEMANTIC_SIMILARITY",
                       provider: str | None = None) -> list[list[float]]:
    """Batched counterpart to embed_text() -- same one vector per text,
    far fewer HTTP round-trips. Chunks `texts` into groups of at most
    `_MAX_BATCH_SIZE` before calling the provider's own batch
    implementation once per chunk (rather than trusting an unverified
    per-call limit on the API side) -- order of the returned vectors
    matches `texts` exactly, across chunk boundaries. Falls back to one
    call per text for a provider that hasn't implemented batching (none
    registered today lack it, but a future one might) rather than
    failing outright. Empty input returns an empty list without making
    any call at all -- callers building a {key: text} dict from
    something that turned out empty (a run with nothing to diagnose,
    say) shouldn't need their own guard for it."""
    if not texts:
        return []
    texts = [redaction.shown(t) for t in texts]          # an outside service: never a credential value
    resolved = _resolve(provider)
    batch_fn = resolved.get("embed_batch")
    if batch_fn is None:
        return [resolved["embed"](t, task_type) for t in texts]
    out: list[list[float]] = []
    for i in range(0, len(texts), _MAX_BATCH_SIZE):
        out.extend(batch_fn(texts[i:i + _MAX_BATCH_SIZE], task_type))
    return out


def cosine_similarity(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = sum(x * x for x in a) ** 0.5
    norm_b = sum(y * y for y in b) ** 0.5
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)
