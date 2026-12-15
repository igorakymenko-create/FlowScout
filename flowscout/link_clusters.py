"""Link clusters in a state's fingerprint (opt-in: `collapse_link_clusters`).

A state's fingerprint is made of its URL pattern and the signatures of its
candidate actions. A product page's "you may also like" block links to five
products that differ on every load, so one page was counted as a new state
every time: 4 loads, 4 fingerprints (OpenTelemetry demo shop), 31 "states" in
an 80-flow crawl, and the crawl never got past the product pages.

With the option on, links to pages of one SHAPE -- `/product/<x>`,
`/category/<x>`, `item.html?id=<x>` -- count once in the fingerprint when
there are at least `link_cluster_min_size` (default 3) different ones. Only
the fingerprint changes: every link stays a separate candidate, so a menu of
`/category/<x>` links is still walked one by one. A shape is read from the
href alone (no label, no language): the last path segment is replaced when
there are at least two, query VALUES are dropped, and a single-segment path
without a query (`/about`) has no shape, because each of those is its own page.
"""
from __future__ import annotations

import json
from urllib.parse import parse_qsl, urlsplit

DEFAULT_MIN_SIZE = 3
DEFAULT_EXPLORE_FIRST = 2
_NOT_PAGES = ("#", "javascript:", "mailto:", "tel:", "data:")


def link_shape(href: str) -> str | None:
    href = (href or "").strip()
    if not href or href.startswith(_NOT_PAGES):
        return None
    try:
        parts = urlsplit(href)
        query = ",".join(sorted({k for k, _ in parse_qsl(parts.query, keep_blank_values=True)}))
    except ValueError:          # a malformed href (`//[oops`) is just not a link we can read a shape from
        return None
    segments = [seg for seg in parts.path.split("/") if seg]
    if len(segments) >= 2:
        segments[-1] = "*"
    elif not query:
        return None
    shape = parts.netloc + "/" + "/".join(segments)
    return f"{shape}?{query}" if query else shape


def cluster_options(config: dict) -> tuple[bool, int, int]:
    """(enabled, min_size, explore_first); anything that is not a bool / a
    whole number >= 2 / a whole number >= 1 is refused, not guessed at."""
    enabled = config.get("collapse_link_clusters", False)
    if not isinstance(enabled, bool):
        raise ValueError(f"collapse_link_clusters must be true or false, got {enabled!r}")
    size = config.get("link_cluster_min_size", DEFAULT_MIN_SIZE)
    if isinstance(size, bool) or not isinstance(size, int) or size < 2:
        raise ValueError(f"link_cluster_min_size must be a whole number >= 2, got {size!r}")
    first = config.get("link_cluster_explore_first", DEFAULT_EXPLORE_FIRST)
    if isinstance(first, bool) or not isinstance(first, int) or first < 1:
        raise ValueError(f"link_cluster_explore_first must be a whole number >= 1, got {first!r}")
    return enabled, size, first


def _anchor_href(candidate) -> str:
    try:
        meta = json.loads(candidate.selector)
    except (TypeError, ValueError):
        return ""
    return (meta.get("href") or "") if meta.get("tag") == "a" else ""


def _clusters(candidates, min_size: int) -> dict[str, dict[str, list[int]]]:
    """shape -> {href: [candidate indices]} for shapes with at least
    `min_size` DIFFERENT hrefs."""
    by_shape: dict[str, dict[str, list[int]]] = {}
    for i, c in enumerate(candidates):
        href = _anchor_href(c)
        shape = link_shape(href)
        if shape:
            by_shape.setdefault(shape, {}).setdefault(href, []).append(i)
    return {shape: members for shape, members in by_shape.items() if len(members) >= min_size}


def cluster_tail(candidates, config: dict) -> set[int]:
    """Indices of the candidates to try AFTER the page's other candidates: in
    each link cluster, everything past the first `link_cluster_explore_first`
    (default 2) different links, in page order. Only with `collapse_link_clusters`
    on, so no order changes for anyone who has not asked for it. A page's
    own primary action (a Place Order button) then no longer waits behind five
    "recommended" links when the breadth limit cuts the list; the later links
    of a cluster are still tried, last, if there is room."""
    enabled, min_size, first = cluster_options(config)
    if not enabled:
        return set()
    tail: set[int] = set()
    for members in _clusters(candidates, min_size).values():
        ordered = sorted(members.items(), key=lambda kv: kv[1][0])        # page order of each distinct link
        for _href, indices in ordered[first:]:
            tail.update(indices)
    return tail


def fingerprint_signatures(candidates, config: dict, occluded=()) -> list[str]:
    """The signatures a state's fingerprint is built from: what can be
    clicked and what is on the page but covered or not clicked (`occluded` entries that
    carry it), without what is in a data region. Never changes `candidates` themselves."""
    candidates = [c for c in candidates if not getattr(c, "in_data_region", False)] \
        + [o["counted"] for o in occluded if o.get("counted")]
    enabled, min_size, _first = cluster_options(config)
    signatures = [c.signature for c in candidates]
    if not enabled:
        return signatures
    by_shape: dict[str, dict[str, str]] = {}          # shape -> {href: signature}
    for c in candidates:
        shape = link_shape(_anchor_href(c))
        if shape:
            by_shape.setdefault(shape, {})[_anchor_href(c)] = c.signature
    clustered = {shape: members for shape, members in by_shape.items() if len(members) >= min_size}
    if not clustered:
        return signatures
    in_cluster = {}
    for shape, members in clustered.items():
        for href in members:
            in_cluster[href] = shape
    out = []
    for c in candidates:
        shape = in_cluster.get(_anchor_href(c))
        if shape is None:
            out.append(c.signature)
    out.extend(f"link-cluster:{shape}" for shape in sorted(clustered))
    return out


def unstable_link_pages(run, min_states: int = DEFAULT_MIN_SIZE) -> list[dict]:
    """Pages (one URL pattern) that were counted as several states which
    differ ONLY in links of ONE shape, each state having at least
    `link_cluster_min_size` of them: the signature of content that changes
    between loads, and exactly what the option would merge. Works whether or
    not the option is on, so a user who has never heard of it is told.
    [{"url_pattern", "states", "shapes"}]"""
    try:
        min_size = cluster_options(run.config)[1]       # (enabled, min_size, explore_first)
    except ValueError:
        min_size = DEFAULT_MIN_SIZE
    by_pattern: dict[str, list] = {}
    for state in run.states.values():
        by_pattern.setdefault(state.url_pattern, []).append(state)
    found = []
    for pattern, states in by_pattern.items():
        if len(states) < min_states:
            continue
        sets = [{c.signature for c in st.candidates} for st in states]
        differing = set.union(*sets) - set.intersection(*sets)
        if not differing:
            continue
        by_signature = {c.signature: c for st in states for c in st.candidates}
        shapes = {link_shape(_anchor_href(by_signature[sig])) for sig in differing}
        if None in shapes or len(shapes) != 1:        # something else differs too, or not one family of links
            continue
        (shape,) = shapes
        if any(len({_anchor_href(c) for c in st.candidates if link_shape(_anchor_href(c)) == shape}) < min_size
               for st in states):                 # the option would not merge states that small
            continue
        found.append({"url_pattern": pattern, "states": len(states), "shapes": sorted(shapes)})
    return sorted(found, key=lambda f: -f["states"])
