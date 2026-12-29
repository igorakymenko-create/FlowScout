"""Keys: a short, stable name for a step, a route and a flow (step 2a of the integration plan).

A STEP is (the page's url pattern, the action's normalised signature); a ROUTE is the ordered keys of the steps it
shows (a click that only goes back is not a step, as on the map); a FLOW is its behaviour identity
(`identity.flow_identity`, which state, `confirm` and `--approve` already use) plus a hash of its persona and ordered
signatures, because the identity alone is not unique per flow (measured: 87 unique flows / 77 identities on the-internet,
51 / 38 on saucedemo, 17 / 13 on the private site) while persona + signatures is. The map's own ids (`s3`, `r1`) are positions and
change when a step is added; the keys do not.

A leaf module (it imports only `identity`): `heat` and `routes` both need it, and `routes` imports `heat`.
"""
from __future__ import annotations

import hashlib

from .identity import flow_identity

ENTRY_PAGE = "(entry: direct URL)"


def page_of(run, from_fp: str) -> str:
    """The page a step starts on, as the map names it: the url pattern of its starting state, or the entry by address."""
    node = run.states.get(from_fp)
    return node.url_pattern if node else ENTRY_PAGE


def _digest(*parts: str, n: int) -> str:
    return hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()[:n]


def step_key(page: str, signature: str) -> str:
    """10 hex: the same step on the same page is the same key in every run, map and file."""
    return _digest(page or "", signature or "", n=10)


def route_key(step_keys) -> str:
    """10 hex over the ordered keys of the steps a route shows."""
    return _digest(*step_keys, n=10)


def flow_key(flow, states: dict, masker=None) -> str:
    """`<flow identity>.<6 hex of persona + ordered signatures>`: unique per unique flow, and its first part is the
    identity that state records, `confirm` and `--approve` use. A changed path (a renamed button) changes the second
    part and may leave the first."""
    path = _digest(flow.persona, *(t.action_norm_signature or "" for t in flow.transitions), n=6)
    return f"{flow_identity(flow, states, masker)}.{path}"
