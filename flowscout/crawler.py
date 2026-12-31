"""DFS crawler with reset+replay backtracking.

Design notes (why it's built this way, not the naive way):

* Backtracking is done by *replaying the recorded action path from a
  fresh browser context* -- not browser-back, and not just re-navigating
  an existing page. Browser history is unreliable once forms/SPAs are
  involved; and reusing one context across branches lets storage state
  (cart contents, tokens, anything in localStorage/cookies) leak between
  unrelated flows, which silently corrupts fingerprints and produces
  false "the app is non-deterministic" symptoms. A brand-new context per
  path execution is slower but genuinely deterministic and auditable --
  every flow is something we can replay in isolation and get the same
  answer.
* The DFS is explicit (a stack of frames), not recursive, so a frame
  can be re-entered after a full reset without fighting Python's call
  stack / Playwright's page lifecycle.
* Every candidate is risk-classified *before* it is ever clicked
  (see risk.py). Destructive candidates are never followed; mutating
  ones are followed only if the config opts in.
"""
from __future__ import annotations

import json
import re
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass, field
from typing import NamedTuple
from fnmatch import fnmatch
from urllib.parse import urljoin, urlsplit

from . import embeddings, redaction
from .api_calls import ApiCallRecorder
from . import otel
from .identity import flow_identity
from .link_clusters import cluster_options, cluster_tail, fingerprint_signatures
from .regions import Regions
from . import locales as locales_module
from . import urlscrub
from . import timing
from . import progress
from .trace_propagation import TraceInjector, new_run_id, step_key
from .effects import StepEffects, evidence
from .actions import (Waits, api_wait_ms_from, load_and_wait, stable_quiet_ms_from, discover_candidates, perform_action, current_domain, describe_action,
                      _wait_for_render, step_meta)
from .combinatorics import generate_pairwise_combinations
from .fingerprint import normalize_url, state_fingerprint
from .defaults import (ACTION_TIMEOUT_MS, EXCURSION_MAX_BREADTH, EXCURSION_MAX_DEPTH, MAX_ACTION_REPEAT,
                       MAX_BREADTH_PER_STATE, MAX_DEPTH, MAX_FLOWS, MAX_SEED_URLS, MAX_STATES, allows_mutating,
                       mutating_text, record_mutating)
from .network_guard import blocking, parse_allow, guard_of, new_context as guarded_context, run_guard_for, key_of as _blocked_key
from .models import (
    MAX_FLOWS_SKIP, MAX_FLOWS_STOP, MAX_STATES_SKIP, SAME_DIALOG, SAME_OPENING, SHORTER_ROUTE_NOTE, Checkpoint, ElementCandidate, Flow, FlowStatus,
    Risk, RunResult, StateNode, Transition,
)
from .risk import _MUTATING_KEYWORDS, domain_allowed
from . import choice_proof
from . import sections
from . import wizard
from . import personas as personas_module
from .step_effect import SubmitWatch, classify, redact
from .semantic_dedup import DEFAULT_THRESHOLD, apply_semantic_dedup


def _excursion_eligible(candidate: ElementCandidate) -> bool:
    """Whether a candidate is worth trying while OFF allowed_domains
    (see StateNode.external_domain) -- deliberately narrow, since
    excursion mode exists specifically to avoid wandering into a third
    party's own marketing/nav pages instead of completing the actual
    integration (a payment, an OAuth/SSO login) and returning. Eligible
    if either:
    - it's inside a real <form> (`inForm` in the same el_meta
      fill_enclosing_form already reads) -- checkout/login forms are
      almost universally form-based, and
    - its label matches the SAME _MUTATING_KEYWORDS list risk.py
      already uses to recognize a progression-like action (pay,
      confirm, continue, submit...) -- reused as-is rather than
      inventing a second, parallel keyword list.
    Anything else (a header logo, a footer link, "About us") is
    withheld -- not DESTRUCTIVE (the domain itself was already approved
    by risk.classify()), just out of scope for what this excursion is
    for, recorded in skipped_candidates like any other withheld action."""
    try:
        el_meta = json.loads(candidate.selector)
    except Exception:
        el_meta = {}
    # A plain <a> is NEVER eligible, via either check below -- found
    # live, not assumed, on two separate false positives in the same
    # fixture: (1) closestFormLike's own loose fallback (actions.py,
    # "closest ancestor CONTAINING a real input/select/textarea", capped
    # at 200 descendants) marked a sibling link on the same simple page
    # as an unrelated <form> as inForm too, since both were direct
    # children of <body> and <body> itself "contains" the form; (2) a
    # link reading "Fake-Pay Home" matched the _MUTATING_KEYWORDS
    # substring "pay" via the third party's own BRAND NAME, not an
    # actual pay/submit action -- a real risk for any payment/identity
    # provider whose name itself contains a keyword (PayPal, GPay,
    # Razorpay...). A nav/footer/homepage link is virtually always an
    # <a>; a real progression control (submit a payment, click
    # "Continue"/"Authorize") is virtually always a button or input
    # (native or ARIA), regardless of styling framework -- so this
    # excludes every <a> outright rather than trying to patch either
    # signal into being precise enough for THIS specific decision.
    if el_meta.get("tag") == "a":
        return False
    if el_meta.get("inForm"):
        return True
    label = (candidate.label or "").lower()
    return any(kw in label for kw in _MUTATING_KEYWORDS)


def _local_tag(tag: str) -> str:
    """Strips a namespace prefix off an XML tag ('{http://...}loc' ->
    'loc') -- sitemap.xml is supposed to declare the sitemaps.org
    namespace, but real-world sitemaps generating tools sometimes omit
    it. Matching on the local name only handles both without needing
    two separate code paths."""
    return tag.rsplit("}", 1)[-1]


def _fetch_sitemap_urls(sitemap_url: str, _depth: int = 0, _max_depth: int = 2) -> list[str]:
    """Fetches and parses a sitemap.xml: either a plain <urlset> of
    <url><loc> page entries, or a <sitemapindex> of <sitemap><loc>
    entries each pointing at a CHILD sitemap (the standard way a large
    site splits its sitemap into per-section files) -- recursed up to
    `_max_depth` levels. Stdlib-only (urllib.request + xml.etree),
    matching this project's existing convention (see embeddings.py's
    own urllib.request usage) rather than adding a new HTTP dependency
    for this one feature. Raises on a genuinely unreachable/malformed
    sitemap -- the caller (_resolve_seed_urls) is the one that decides
    that's non-fatal to the crawl as a whole and records why."""
    with urllib.request.urlopen(sitemap_url, timeout=10) as resp:
        raw = resp.read()
    root = ET.fromstring(raw)
    locs = [el.text.strip() for el in root.iter() if _local_tag(el.tag) == "loc" and el.text]
    if _local_tag(root.tag) == "sitemapindex" and _depth < _max_depth:
        urls: list[str] = []
        for child_sitemap in locs:
            try:
                urls.extend(_fetch_sitemap_urls(child_sitemap, _depth + 1, _max_depth))
            except Exception:
                continue  # one broken child sitemap shouldn't sink the whole resolution
        return urls
    return locs


def _resolve_seed_urls(config: dict, allowed_domains: list[str], run: RunResult) -> list[str]:
    """Direct-URL seeding (Sep 2026): the crawler otherwise only ever
    finds what it can DFS its way to by clicking from start_url -- a
    page with no inbound link anywhere in the crawled UI (a deep-linked
    SPA route, an old promo landing page still live but delisted from
    navigation) is structurally unreachable no matter how thoroughly
    the rest of the app is explored. `config["seed_urls"]` (an explicit
    list) and/or `config["sitemap_url"]` (fetched and parsed
    automatically) name known URLs to treat as ADDITIONAL entry points,
    each explored with the crawler's full normal DFS machinery from
    there onward -- not just visited and left alone.

    Filtered the same way ordinary candidate hrefs already are (see
    risk.classify): dropped if its domain isn't in `allowed_domains`
    (an external sitemap entry is exactly as out-of-scope as an
    external link would be) or its path matches an exclude_pattern.
    Also dropped if it normalizes to the same state as start_url
    itself -- nothing new to seed there. Capped at
    `config.get("max_seed_urls")` (defaults.MAX_SEED_URLS), applied AFTER filtering, since a
    real sitemap can easily list thousands of URLs and this crawler's
    per-seed exploration cost is the same as crawling an entire extra
    site; the operator raises the cap deliberately, not by accident.

    A sitemap fetch/parse failure is recorded as a checkpoint (not
    raised) -- seeding is additive to an otherwise-normal crawl, so one
    unreachable/malformed sitemap shouldn't take down the whole run,
    the same "degrade, don't abort" principle skipped_candidates and
    every other soft-failure path in this project already follows."""
    urls: list[str] = list(config.get("seed_urls", []))
    sitemap_url = config.get("sitemap_url")
    if sitemap_url:
        try:
            urls.extend(_fetch_sitemap_urls(sitemap_url))
        except Exception as exc:
            run.checkpoints.append(Checkpoint(
                kind="blocked", flow_id=None, state_fp=None,
                message="Could not fetch/parse sitemap_url -- direct-URL seeding skipped for it",
                detail=str(exc)[:500],
            ))

    exclude_patterns = config.get("exclude_patterns", [])
    start_domain = current_domain(config["start_url"])
    start_norm = normalize_url(config["start_url"])
    max_seed_urls = config.get("max_seed_urls", MAX_SEED_URLS)

    filtered: list[str] = []
    seen: set[str] = set()
    for u in urls:
        if u in seen:
            continue
        seen.add(u)
        if normalize_url(u) == start_norm:
            continue
        domain = current_domain(u)
        if domain and not domain_allowed(domain, allowed_domains) and domain != start_domain:
            continue
        path = urlsplit(u).path or u
        if any(fnmatch(path, p) for p in exclude_patterns):
            continue
        filtered.append(u)
        if len(filtered) >= max_seed_urls:
            break
    return filtered


@dataclass
class _Frame:
    fp: str
    path: list[Transition] = field(default_factory=list)
    order: list[int] = field(default_factory=list)   # indices into node.candidates, priority-capped
    pos: int = 0
    any_followed: bool = False
    any_risk_skipped: bool = False
    any_repeat_skipped: bool = False
    any_excursion_capped: bool = False
    any_no_credentials: bool = False
    # How many CONSECUTIVE steps this path has just taken outside
    # allowed_domains (see StateNode.external_domain) -- 0 for an
    # ordinary in-app frame, reset to 0 the moment a step lands back in
    # allowed_domains. Capped against config["excursion_max_depth"] in
    # _run_dfs's own main loop, independently of the ordinary max_depth
    # budget: a real integration excursion (payment, OAuth/SSO) is
    # typically 2-5 screens, not worth the same budget as the app itself.
    excursion_depth: int = 0
    # (choice, button) indices still to press one after the other, once `order` is done: see _pairs_after.
    pairs: list = field(default_factory=list)
    # Tabs already opened on the way here: each is opened once, not again after the others (_tabs_beside).
    closed: frozenset = frozenset()
    # Keys of the dialogs of the page's frame this frame is inside of (_dialog_key): given up if a limit cuts it.
    dialogs: tuple = ()


def _is_same_page_anchor(href: str, page_url: str) -> bool:
    """`href` names a place on the page at `page_url`. A bare "#" is a script's button, and a fragment with a "/"
    is a route of a hash-routed app: neither is an anchor."""
    fragment = href.partition("#")[2] if href else ""
    if not fragment or "/" in fragment:
        return False
    return normalize_url(urljoin(page_url, href)) == normalize_url(page_url)


def _anchor_changed_nothing(t: Transition, result: "PathResult", page_url: str) -> bool:
    """A click on a same-page anchor after which there is nothing to tell: the same state, no navigation answer,
    no request of its own, no dialog, no new page. A link to a target that does not exist is a finding, and stays."""
    return (result.fp == t.from_fp and not t.anchor_target_missing
            and _is_same_page_anchor(json.loads(t.replay_meta).get("href", ""), page_url)
            and result.response_status is None and not result.api_calls and not result.blocked_requests
            and not result.dialog_message and not result.opened_new_page and not result.captcha_detected)


def _dialog_key(persona: str, trial: Transition, el_meta: dict, before: dict, after: dict, candidates: list):
    """What makes two dialogs one: a control of the page's frame that opens, over a page without a dialog, a dialog
    with the same controls. None: not such a press."""
    if not el_meta.get("frame") or not after.get("dialog") or before.get("dialog"):
        return None
    return persona, trial.action_norm_signature, frozenset((c.norm_signature, c.label) for c in candidates)


def _frame_control(c: ElementCandidate) -> dict | None:
    """The description of a control of the page's frame that neither changes data nor chooses; None for any other."""
    if c.is_choice or c.risk != Risk.SAFE:
        return None
    meta = json.loads(c.selector)
    return meta if meta.get("frame") else None


def _since(path: list) -> int | None:
    """The last step of the path that SENT data (or tried to), as it was taken; None: none did. What a step only keeps
    in the browser (an answer in localStorage, a tab) resets nothing, whatever its label says."""
    for t in reversed(path):
        if t.sent_data:
            return id(t)
    return None


def _says_nothing(href: str) -> bool:
    """A link whose address does not say where it goes: "#" or a script."""
    return href.strip() == "#" or href.strip().lower().startswith("javascript:")


def _same_address(one: str, other: str) -> bool:
    return one.rstrip("#").rstrip("/") == other.rstrip("#").rstrip("/")


def _settle_same(run: RunResult) -> None:
    """Numbers the paths that only open what is walked elsewhere, now that the walks are over. One whose opening no
    path went through (a limit stopped the walk first) is a path of its own."""
    pending, run.pending_same = run.pending_same, []
    for flow, opening, said in pending:
        through = [f for f in run.flows if f is not flow and any(t is opening for t in f.transitions)]
        first = next((f for f in through if f.status != FlowStatus.DUPLICATE), None) or next(iter(through), None)
        if first is None:
            flow.status, flow.dedup_reason = FlowStatus.UNIQUE, "New normalized action sequence"
        else:
            flow.duplicate_of, flow.dedup_reason = first.id, f"{said} as flow #{first.id}: walked there"


def _password_shown(t: Transition, result: "PathResult", before: dict, node: StateNode) -> bool:
    """The press only showed (or hid) what a password field holds: the same page and fields, the number of them that
    hide their text changed, at most one control renamed, and nothing sent or answered."""
    after = result.facts or {}
    if (after.get("passwords") == before.get("passwords") or after.get("inputs") != before.get("inputs")
            or result.url_pattern != node.url_pattern):
        return False
    was, now = sorted(c.norm_signature for c in node.candidates), sorted(c.norm_signature for c in result.candidates)
    return (len(was) == len(now) and sum((Counter(was) - Counter(now)).values()) <= 1
            and result.response_status is None and not result.api_calls and not result.blocked_requests
            and not result.dialog_message and not result.opened_new_page and not result.captcha_detected)


def _tabs_beside(node: StateNode, pressed: ElementCandidate) -> frozenset:
    """The signatures of the tabs of the tab list `pressed` is a tab of, itself included; empty for another control."""
    if not pressed.is_choice or json.loads(pressed.selector).get("tag") != "role-tab":
        return frozenset()
    return frozenset(c.norm_signature for c in node.candidates
                     if c.choice_group == pressed.choice_group and json.loads(c.selector).get("tag") == "role-tab")


COVERED = "obstructed by another element"
COVER_WAIT_S = 5


def _discover_state(page, allowed_domains, run: RunResult
                     ) -> tuple[str, str, str, str, list[ElementCandidate], list[dict], list[dict], list[str], list[str], str]:
    raw_url = page.url
    url_pattern = normalize_url(page.url)
    title = page.title()
    domain = current_domain(page.url)
    exclude_patterns = run.config.get("exclude_patterns", [])
    excursion_domains = run.config.get("excursion_domains", [])
    # "" for an ordinary in-app state; the domain itself when this state
    # was reached OUTSIDE allowed_domains -- only possible at all when
    # that domain is also in excursion_domains (an unapproved external
    # domain is DESTRUCTIVE in risk.classify() and never gets clicked in
    # the first place, so discovery never runs against it). See
    # StateNode.external_domain's own docstring for what this is used for.
    external_domain = "" if domain_allowed(domain, allowed_domains) else domain
    block_forms = blocking(run.config)
    _rg = run_guard_for(run, run.config)
    form_allowed = lambda method, url: not _rg.decide(True, method, url)[0]     # does the allow-list name it?
    if run.region_watch is None and (run.config.get("data_regions") or run.config.get("no_click_regions")):
        run.region_watch = Regions.from_config(run.config)
    watch = run.region_watch
    if watch is not None:
        watch.begin()
    fields: list = []
    facts: dict = {}

    def read():
        if watch is not None:
            watch.begin()
        fields.clear()
        facts.clear()
        return discover_candidates(page, domain, allowed_domains, exclude_patterns, excursion_domains,
                                   block_forms=block_forms, form_allowed=form_allowed, regions=watch,
                                   locales=run.locale_watch, fields=fields, facts=facts)

    candidates, occluded, unclassified, disabled, validation_signals, captcha_signals = discover_candidates(
        page, domain, allowed_domains, exclude_patterns, excursion_domains, block_forms=block_forms, form_allowed=form_allowed,
        regions=watch, locales=run.locale_watch, fields=fields, facts=facts)
    if not candidates and not occluded and not unclassified:
        # Found literally nothing at all -- could be a genuinely empty
        # page, or a modern SPA whose own async data-fetch-then-render
        # cycle (see actions._wait_for_render's own docstring) simply
        # hasn't finished yet: verified live on a real production app
        # (OrangeHRM, not a fixture) that showed 0 candidates 200ms
        # after its dashboard's own `load` event, and 34 real ones
        # ~3 seconds later. Retried ONCE, after a bounded network-idle
        # wait, rather than waiting unconditionally on every single
        # discovery regardless of need -- tried that first and reverted
        # it after measuring the real cost live: saucedemo's own
        # ordinary background traffic alone takes ~2.7s to naturally
        # quiet down, and unconditionally paying that on every action
        # made an ALREADY-rendered, already-correct page get re-sampled
        # at a different point in ITS OWN progressive loading (a
        # dynamic-catalog/spinner/lazy-load page, exactly the kind
        # saucedemo already tests) -- multiplying one real state into
        # several spurious ones with different candidate counts each
        # time, confirmed live (inventory.html alone showed up 3 times
        # with 27/29/32 candidates in one run). Confining the extra
        # wait to "found NOTHING at all" means a page with ANY
        # candidates already visible -- including one still mid-way
        # through loading more -- is accepted exactly as before this
        # existed, and only a genuinely blank-so-far page pays this
        # cost, once.
        _wait_for_render(page)
        candidates, occluded, unclassified, disabled, validation_signals, captcha_signals = read()
    # A control under another element (a loading overlay, a toast) may be free a moment later: wait, read once more.
    # A cover that stays (an open menu, a fixed banner) is remembered for its page and not waited for again.
    covers = lambda entries: {o["reason"] for o in entries if o["reason"].startswith(COVERED)}
    waiting = {r for r in covers(occluded) if (url_pattern, r) not in run.cover_stays}
    if waiting:
        began, awaited = time.monotonic(), set(waiting)
        while waiting and time.monotonic() - began < COVER_WAIT_S:
            page.wait_for_timeout(500)
            candidates, occluded, unclassified, disabled, validation_signals, captcha_signals = read()
            waiting &= covers(occluded)
        run.cover_stays.update((url_pattern, r) for r in waiting)
        if run.timing_on:
            spent = int((time.monotonic() - began) * 1000 / len(awaited))
            for reason in awaited:
                row = run.timing.setdefault("covers", {}).setdefault(reason, {"waits": 0, "stayed": 0, "ms": 0})
                row["waits"] += 1
                row["stayed"] += int(reason in waiting)
                row["ms"] += spent
    # validation_signals folded into the fingerprint itself (not just
    # reported afterward, like dialog_message/response_status are) --
    # see actions.py's discover_candidates docstring and Transition.
    # validation_errors for why: without this, a rejected-submission
    # state is byte-for-byte identical (by url+candidate-set) to its own
    # pre-submit state, so the crawler read it as a plain revisit and
    # never explored past it. captcha_signals is deliberately NOT folded
    # in here -- see Transition.captcha_detected's own docstring.
    fp = state_fingerprint(url_pattern, fingerprint_signatures(candidates, run.config, occluded),
                           run.masker, validation_signals)
    run.seen_fields.setdefault(fp, fields)
    run.seen_facts.setdefault(fp, dict(facts))
    run.last_facts = dict(facts)
    for o in occluded:
        run.skipped_candidates.append({
            "state_fp": fp, "label": o["label"], "reason": o["reason"], "risk": "n/a",
            **({"places": o["places"]} if "places" in o else {}),
        })
    if watch is not None:
        watch.end(fp)
        run.regions = watch.summary()
    lw = run.locale_watch
    if lw is not None and lw.locale_of(raw_url) in ("", lw.primary):     # a page the crawl is about to leave counts nothing
        for o in occluded:
            if o.get("locale"):
                run.locale_watch.note_not_followed(fp, o["label"], o["locale"])
    return fp, url_pattern, raw_url, title, candidates, unclassified, disabled, validation_signals, captcha_signals, external_domain


_CLOCK_DURATION_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([smhd])$", re.I)
_CLOCK_UNIT_MS = {"s": 1000, "m": 60_000, "h": 3_600_000, "d": 86_400_000}


def _parse_clock_duration(value):
    """Accepts a plain number (milliseconds, passed straight to
    Playwright's own clock.fast_forward()), a friendly "<N><unit>"
    string (s/m/h/d, e.g. "30d", "90s") converted to milliseconds here
    since Playwright's own fast_forward() has no such shorthand, or
    Playwright's own native "HH:MM:SS"/"MM:SS"/"SS" string form,
    returned unmodified for Playwright itself to parse."""
    if isinstance(value, (int, float)):
        return value
    text = str(value).strip()
    m = _CLOCK_DURATION_RE.match(text)
    if m:
        amount, unit = m.groups()
        return int(float(amount) * _CLOCK_UNIT_MS[unit.lower()])
    return text


class PathResult(NamedTuple):
    """What _run_path() returns for the state reached after the last step
    of a path -- named fields (previously a bare 15-tuple unpacked
    positionally in seven places, where a swapped pair of same-typed
    fields would never have been caught by a test). Field order and
    meaning are unchanged; see _run_path's docstring for each one."""
    fp: str
    url_pattern: str
    raw_url: str
    title: str
    candidates: list
    fill_summary: dict | None
    unclassified: list
    disabled: list
    choice_state: dict
    response_status: int | None
    dialog_message: str
    opened_new_page: str | None
    validation_errors: str
    captcha_detected: str
    external_domain: str
    # XHR/fetch calls the FINAL step caused (api_calls.py): None = not
    # recorded (record_api_calls off), [] = recorded, none fired.
    api_calls: list | None = None
    api_calls_truncated: bool = False
    # W3C trace ids of the final step (trace_propagation.py): None = not on.
    trace_ids: list | None = None
    trace_note: str = ""
    injected_trace_id: str = ""
    # What the network guard aborted during the FINAL step (network_guard.py): None = no guard on this context.
    blocked_requests: list | None = None
    # The verdict on the final step's form submission (step_effect.py): "" = keeps its usual outcome.
    verdict: str = ""
    verdict_detail: str = ""
    fields_kept: int = 0
    located: dict | None = None
    focused_first: bool = False
    click_ms: int | None = None
    place: dict | None = None          # of the final step's pressed element (actions._PLACE_FN_JS)
    storage_changed: list | None = None  # of the final step (effects.py): key names, a download, a choice
    download: dict | None = None
    selection: dict | None = None
    made_up: list | None = None        # of the final step (ActionOutcome.made_up)
    facts: dict | None = None          # of the page reached (actions: a dialog over it, its password fields)
    sent_data: bool = False            # the final step sent data or tried to (step_effect.Effect.data)
    left: str = ""                     # the outside host the final step led to: that page was not read


@dataclass
class StepObservation:
    """What ONE step of a replay did, for `_run_path(..., step_log=[])` (the replay mode of
    `flowscout rerun`). The crawl itself never fills it: it observes the final step only."""
    label: str
    signature: str
    from_fp: str
    api_calls: list | None = None          # None = not recorded; [] = recorded, none fired
    api_calls_truncated: bool = False
    trace_ids: list | None = None          # None = propagation off
    trace_note: str = ""
    own_trace_id: str = ""
    response_status: int | None = None
    located: dict | None = None
    place: dict | None = None
    # The state the step left the page in (read only in step-log mode, on a throwaway run so
    # no checkpoint of the discovery lands anywhere): the fourth thing `verify` compares.
    state_fp: str = ""
    url_pattern: str = ""
    validation_errors: str = ""
    captcha_detected: str = ""
    state_note: str = ""                   # why the state could not be read, "" when it was
    error: str = ""                        # set only on the step that raised: the replay stops there
    verdict: str = ""                      # blocked / rejected / no-effect (step_effect.py), "" otherwise


def _only_place(candidate) -> dict | None:
    """Where the candidate was discovered, when that is one place."""
    return candidate.places[0] if candidate.places and len(candidate.places) == 1 else None


def _record_observations(t: Transition, result: "PathResult") -> None:
    """Copy what _run_path observed on its FINAL step (API calls, trace
    ids) onto the Transition that step was. One place, so a new observed
    field can't be forgotten at one of the several call sites."""
    t.located, t.focused_first, t.ms = result.located, result.focused_first, result.click_ms
    t.place = result.place
    t.storage_changed, t.download, t.selection = result.storage_changed, result.download, result.selection
    t.api_calls, t.api_calls_truncated = result.api_calls, result.api_calls_truncated
    t.trace_ids, t.trace_note = result.trace_ids, result.trace_note
    t.injected_trace_id = result.injected_trace_id
    t.blocked_requests = result.blocked_requests
    t.sent_data = result.sent_data


def _apply_verdict(t: Transition, result: "PathResult") -> None:
    """A submission is judged by what happened: the verdict replaces "ok"/"revisit", and its detail (or the
    note on an unanswered request) is kept on the step."""
    if result.verdict:
        t.outcome = result.verdict
    if result.verdict_detail:
        t.detail = result.verdict_detail


def _report_propagation_issues(run: RunResult, injector: TraceInjector) -> None:
    """Checkpoints for what trace propagation could not prevent or did to a
    request: a tagged XHR/fetch redirected to a domain outside
    allowed_domains (the header went with it -- unavoidable, so it is
    detected and told), and a document request that had to be aborted.
    De-duplicated: every replay of the same path would otherwise repeat it."""
    for host in injector.redirect_leak_hosts:
        message = f"Trace headers followed an XHR/fetch redirect to {host}"
        if not any(c.message == message for c in run.checkpoints):
            run.checkpoints.append(Checkpoint(
                kind="warning", flow_id=None, state_fp=None, message=message,
                detail="A same-domain XHR/fetch carrying the (opaque) traceparent/baggage headers was redirected "
                       "outside allowed_domains; the browser forwards those headers and they can't be stopped "
                       "mid-redirect. Documents never do this."))
    for err in injector.errors:
        message = f"Trace propagation could not fetch a document request ({err})"
        if not any(c.message == message for c in run.checkpoints):
            run.checkpoints.append(Checkpoint(
                kind="warning", flow_id=None, state_fp=None, message=message,
                detail="Documents are fetched by FlowScout (redirects not followed) while propagation is on. "
                       "A GET falls back to a plain browser request; a non-GET is failed rather than sent twice."))


class BrowserClosed(RuntimeError):
    """The browser process is gone (killed by a CI time limit, the machine
    running out of memory, a crash). Every later replay would fail the same
    way and fill the report with errors that look like findings, so the run
    stops and says so instead."""


def _close_quietly(browser) -> None:
    """Closing a browser that is already gone must not replace the error that says so."""
    try:
        browser.close()
    except Exception:
        pass


def _browser_lost_message(run: RunResult, doing: str) -> str:
    return (f"stopped: the browser closed unexpectedly while {doing}; "
            f"{len(run.flows)} flow(s) were recorded before that and the rest of the run did not happen")


def _raise_if_browser_gone(browser, path: list, run: RunResult, doing: str = "loading the start page") -> None:
    """Called BEFORE the failure is written down as a checkpoint: a dead
    browser is the run's status, not one more finding."""
    if not browser.is_connected():
        raise BrowserClosed(_browser_lost_message(run, doing))


def _kept_redacted(signals: list, outcome) -> list:
    return redact(signals, list((outcome.kept or {}).values()))


def _judge(outcome, signals_after: list, fp: str, t: Transition) -> tuple[str, str]:
    """(verdict, detail) of one step's submission; ("", "") for a step that was not watched."""
    if outcome.effect is None:
        return "", ""
    new = [s for s in signals_after if s not in (outcome.validation_before or [])]
    return classify(outcome.effect, _kept_redacted(new, outcome), bool(t.from_fp) and fp != t.from_fp)


class _OpenPage:
    """The page the walk's last trial ended on, kept open: when the next trial starts from the path just walked,
    there is nothing to replay. Only that case: the walk never navigates this page back to an earlier state."""

    def __init__(self):
        self.context = self.page = None
        self.path: list[Transition] = []

    def is_at(self, path: list[Transition]) -> bool:
        return (self.page is not None and len(path) == len(self.path)
                and all(a is b for a, b in zip(path, self.path)))

    def keep(self, context, page, path: list[Transition]) -> None:
        self.close()
        self.context, self.page, self.path = context, page, list(path)

    def hand_over(self):
        held = self.context, self.page
        self.context = self.page = None
        return held

    def close(self) -> None:
        context, _ = self.hand_over()
        if context is not None:
            try:
                context.close()
            except Exception:
                pass        # a lost browser is told by whatever uses it next; this page is not needed any more


class _Elsewhere:
    """_run_path(arrive_at=...): the route ended on another page state, and the last step was not performed."""

    def __init__(self, fp: str):
        self.fp = fp


def _still_at(open_page: "_OpenPage", config: dict, run: RunResult, fp: str) -> bool:
    """The open page is read again, as after a replay: only the fork's own fingerprint lets the trial start there."""
    try:
        scratch = RunResult(project=run.project, start_url=run.start_url, config=run.config)
        return _discover_state(open_page.page, config["allowed_domains"], scratch)[0] == fp
    except Exception:
        return False


def _note_load(run: RunResult, loaded: dict) -> None:
    """Add one page load's wait (actions.note_settle) to the run's summary, apart from the steps."""
    if not loaded:
        return                                  # the stable check is off
    run.settle.setdefault("quiet_ms", loaded["quiet_ms"])
    run.settle["loads"] = run.settle.get("loads", 0) + 1
    if loaded.get("unsettled"):
        run.settle["loads_unsettled"] = run.settle.get("loads_unsettled", 0) + 1


BACKGROUND_WAIT_MS = 3000       # after the load's own wait: a background request can start late


def _load_without_a_press(browser, context, guard_run, url: str, config: dict, run: RunResult, blocked: list) -> None:
    """The first time a request is blocked after a press: load the page the press led to by its address, in the same
    session, press nothing, and see whether the page sends the request anyway. One load per distinct request."""
    new = [k for k in map(_blocked_key, blocked)
           if k not in guard_run.judged and k not in guard_run.background and guard_run.nameable(k)]
    if not new:
        return
    guard_run.judged.update(new)
    other = None
    try:
        other = guarded_context(browser, config, guard_run, context.storage_state())
        guard = guard_of(other)
        guard.step = "(load without a press)"
        page = other.new_page()
        load_and_wait(page, url, config, run=run)
        page.wait_for_timeout(BACKGROUND_WAIT_MS)
        guard_run.seen_without_a_press(guard.take_blocked())
    except Exception:
        pass                                   # not seen: the request stays the click's effect
    finally:
        if other is not None:
            try:
                other.close()
            except Exception:
                pass


def _run_path(browser, config, path: list[Transition], run: RunResult, credentials: dict,
              step_log: "list[StepObservation] | None" = None,
              open_page: "_OpenPage | None" = None, watch_step=None,
              arrive_at: str | None = None,
              no_credentials: list | None = None) -> "PathResult | _Elsewhere | None":
    """Execute `path` from a fresh, isolated browser context (fresh
    cookies/localStorage -- no leakage between DFS branches). Returns
    (fp, url_pattern, title, candidates, last_fill_summary, unclassified,
    disabled, last_choice_state, last_response_status,
    last_dialog_message, last_opened_new_page, validation_errors,
    captcha_signals, external_domain) for the state reached after the
    last step, or None if some step failed (an error checkpoint is
    recorded, pointing at which step).
    `validation_errors`/`captcha_signals`/`external_domain` describe the
    state reached after the LAST step (see _discover_state/
    Transition.validation_errors/captcha_detected/
    StateNode.external_domain) -- unlike the other `last_*` fields
    below, they describe the state itself, not the
    action that produced it, so they aren't specific to "the final step
    of `path`" in the same way; they're simply whatever _discover_state()
    found there. `last_fill_summary`
    is whatever perform_action returned for the *final* step of `path`
    -- None if that step wasn't a form submission, else the field:value
    summary used to build a readable "Fill form and submit ... (...)"
    label (e.g. which login account was used). `last_choice_state` is
    the radio/checkbox state observed alongside it (see
    actions._read_choice_state) -- label-only, kept separate so it never
    ends up in Transition.form_fields (M4 codegen would try to `.fill()`
    a checkbox otherwise). `last_response_status` is the main-document
    HTTP status of whatever navigation the final step actually caused
    (see actions._capture_nav_status) -- None if it didn't cause one.
    `last_dialog_message`/`last_opened_new_page` are the same
    observational pass-through of actions.perform_action's own dialog/
    new-page capture (see its own docstring) for the final step.
    `credentials` is passed in rather than read from `config` directly
    so each persona's own pass (see crawl()) can supply its own -- the
    only thing that actually differs between two personas walking the
    same replay path.

    `step_log` (default None = off, and then nothing below differs from a
    plain crawl): a list the replay appends one StepObservation per step to,
    observing EVERY step instead of the final one only (API calls, trace
    ids, the answer status), and a last one carrying `error` for the step
    that raised. It is how a rerun sees what each step of a flow reached.

    `watch_step` (default None = off): called as `("before", page, i, t)` and `("after", page, i, t, outcome)` around
    every step; `flowscout paths` reads the page there. It acts on nothing.

    `arrive_at` (default None = off): the fingerprint the page must have before the LAST step is performed. When it
    has another one, that step is not performed and _Elsewhere is returned.

    `config.get("storage_state")` (Sep 2026), when set, seeds every
    fresh context with an already-authenticated session (cookies/
    localStorage) -- either a path to a Playwright storage-state JSON
    file (`context.storage_state(path=...)` after a manual login) or
    the state dict inline; Playwright's own `new_context()` accepts
    either form natively, so it's passed straight through unexamined.
    Found directly from a live question: seed_urls (see crawl()'s own
    seeding loop) visits each URL from a brand-new, unauthenticated
    context -- on an auth-walled app, every single seed just redirects
    to the login page, collapsing what should have been N distinct
    destinations into one indistinguishable "reached the login page"
    flow. credentials alone can't fix this: filling and submitting a
    login form is itself an ACTION this crawler only ever performs by
    exploring to it, not something a bare direct-nav step does on its
    own -- storage_state sidesteps the whole problem by starting every
    context already logged in, root discovery included, so ordinary
    DFS naturally reaches an authenticated app's real content and every
    seed_urls entry lands on its actual destination instead of a login
    redirect. Deliberately NOT "find whichever discovered candidate's
    label contains the word 'login' and replay it before each seed" --
    that's a guess about which candidate is the right one AND an
    English-text-dependent heuristic, the same class of fragility this
    project already rejected once for field_detect.py's own login-
    trigger matching. Loading a bad storage_state (a stale/expired
    session, a typo'd path) fails exactly like any other per-step
    error -- a Checkpoint, this call returns None -- rather than
    crashing the whole crawl or silently falling back to an
    unauthenticated context with no signal that happened at all."""
    progress.look(run)                                 # a stop takes effect before a replay or a press
    storage_state = config.get("storage_state")
    mock_clock = config.get("mock_clock")
    in_place = False                                   # the trial starts on the page the walk already has open
    # (a mock clock is installed per page and advanced once: a run with one replays every time)
    if open_page is not None and path and not mock_clock and open_page.is_at(path[:-1]):
        in_place = _still_at(open_page, config, run, path[-1].from_fp)
        key = "reused" if in_place else "differed"
        run.in_place[key] = run.in_place.get(key, 0) + 1
        if in_place:
            run.in_place["steps_not_replayed"] = run.in_place.get("steps_not_replayed", 0) + len(path) - 1
    try:
        if in_place:
            context, page = open_page.hand_over()
        else:
            if open_page is not None:
                open_page.close()
            load_began = time.monotonic()
            context = guarded_context(browser, config, run_guard_for(run, config), storage_state)
    except Exception as exc:
        _raise_if_browser_gone(browser, path, run, "creating a browser context")
        run.checkpoints.append(Checkpoint(
            kind="error", flow_id=None, state_fp=path[0].from_fp if path else None,
            message="Could not create a browser context with the configured storage_state",
            detail=str(exc)[:1200],
        ))
        return None
    if not in_place:
        page = context.new_page()
    guard = guard_of(context)
    if guard is None:                  # every context of the project is made by network_guard.new_context
        raise RuntimeError("a browser context without its network guard")
    last_blocked: list | None = None
    # config["mock_clock"] (Sep 2026): two INDEPENDENT Playwright Clock
    # API mechanisms, not one unified "just skip forward" behavior --
    # verified live, not assumed, that they don't substitute for each
    # other. "start_at" (-> clock.install(time=...), before the page
    # ever loads) answers a Date.now()/new Date() comparison against an
    # absolute deadline ("available starting <date>"), checked
    # synchronously at load -- confirmed live that fast_forward() alone,
    # called AFTER that same load, does nothing for it, since the check
    # already ran against the ORIGINAL time. "fast_forward" (applied
    # once, right after the page's own initial load below) answers a
    # setTimeout/setInterval-scheduled cooldown ("resend code in 00:30")
    # -- confirmed live that setting "start_at" alone, with no
    # fast_forward, does nothing for it either, since a timer scheduled
    # at load always waits its own full duration from that moment,
    # regardless of what date it thinks it is. Real sites can use
    # either pattern (or both); this doesn't guess which, it exposes
    # both documented primitives and lets the operator pick. Neither
    # touches server-side time-gating (a real timestamp checked in the
    # app's own backend) -- genuinely unreachable from outside the
    # browser, not something any client-side mechanism can address.
    if mock_clock:
        try:
            start_at = mock_clock.get("start_at")
            page.clock.install(time=start_at) if start_at else page.clock.install()
        except Exception as exc:
            _raise_if_browser_gone(browser, path, run, "installing the mock clock")
            run.checkpoints.append(Checkpoint(
                kind="error", flow_id=None, state_fp=path[0].from_fp if path else None,
                message="Could not install the configured mock_clock",
                detail=str(exc)[:1200],
            ))
            return None
    last_fill_summary = None
    block_now = ""                             # what the block of the last pressed control shows (wizard.py)
    last_fields_kept = 0
    last_outcome = None                        # perform_action's answer for the final step
    last_effects = None                        # what the final step left behind (effects.py)
    last_choice_state: dict = {}
    last_response_status: int | None = None
    last_dialog_message = ""
    last_opened_new_page: str | None = None
    last_api_calls: list | None = None
    last_api_calls_truncated = False
    last_trace_ids: list | None = None
    last_trace_note = ""
    last_own_trace_id = ""
    # otel_propagation (default OFF -- unlike recording it changes the
    # requests the app receives): like recording, only the FINAL step is
    # tagged, so each Transition gets exactly one trace.
    otel_propagation = bool(config.get("otel_propagation"))
    # record_api_calls (default on): observed ONLY on the final step of
    # this replay -- the earlier steps are re-executions whose own calls
    # were recorded when they were the final step, so they get no
    # listener and no extra waiting (see api_calls.py).
    record_api_calls = config.get("record_api_calls", True)
    # Not a required config key -- existing configs/*.json written before
    # this existed don't have it, same reasoning as max_action_repeat
    # above. Found necessary on a real production site (a live app,
    # not a local fixture): the previous hard-coded 8000ms wasn't always
    # enough, and there was no way to raise it short of patching code.
    action_timeout_ms = config.get("limits", {}).get("action_timeout_ms", ACTION_TIMEOUT_MS)
    api_wait_ms = api_wait_ms_from(config)
    stable_quiet_ms = stable_quiet_ms_from(config)
    ended_well = False
    try:
        try:
            if not in_place:
                loaded: dict = {}
                load_and_wait(page, config["start_url"], config, settle=loaded, run=run)
                _note_load(run, loaded)
        except Exception as exc:
            timing.add(run, "load_ms", "loads", load_began)          # a load that timed out costs the most
            # Found live, not assumed: this specific page.goto() -- unlike
            # every step inside the loop below -- ran completely outside
            # any try/except until now, so a transient failure here (a
            # slow/flaky network, a public demo server briefly
            # overloaded) crashed the whole crawl() call with an
            # uncaught exception instead of degrading to a checkpoint,
            # every other navigation failure in this codebase's own
            # documented behavior. Every _run_path() call re-visits
            # start_url first (see this function's own docstring), so
            # this one line runs on every single replay, not just root
            # discovery -- the exposure was universal, not an edge case.
            _raise_if_browser_gone(browser, path, run)
            run.checkpoints.append(Checkpoint(
                kind="error", flow_id=None, state_fp=path[0].from_fp if path else None,
                message="Could not load start_url for this replay",
                detail=str(exc)[:1200],
            ))
            return None
        if not in_place:
            timing.add(run, "load_ms", "loads", load_began)
            if run.start_unchecked:
                run.start_unchecked = False
                _check_where_the_start_page_is(page, config, run)
        if mock_clock and mock_clock.get("fast_forward"):
            try:
                page.clock.fast_forward(_parse_clock_duration(mock_clock["fast_forward"]))
            except Exception as exc:
                _raise_if_browser_gone(browser, path, run, "fast-forwarding the mock clock")
                run.checkpoints.append(Checkpoint(
                    kind="error", flow_id=None, state_fp=path[0].from_fp if path else None,
                    message="Could not fast-forward the configured mock_clock",
                    detail=str(exc)[:1200],
                ))
                return None
        for i, t in enumerate(path):
            if in_place and i < len(path) - 1:
                continue                               # already done: the page is where they led
            el_meta = step_meta(t.replay_meta, t.place, config)
            if arrive_at is not None and i == len(path) - 1:
                try:
                    scratch = RunResult(project=run.project, start_url=run.start_url, config=run.config)
                    here = _discover_state(page, config["allowed_domains"], scratch)[0]
                except Exception as exc:
                    _raise_if_browser_gone(browser, path, run, f"reading the page before {t.action_label!r}")
                    here = ""                              # a page that cannot be read is not the one asked for
                if here != run.wizard_plain.get(arrive_at, arrive_at):
                    return _Elsewhere(here)
            try:
                is_final = i == len(path) - 1
                # step_log: every step, not the final one only. arrive_at: the page is read after the step before
                # the last one, so that step waits for its own requests as a final one does.
                observe = is_final or step_log is not None or (arrive_at is not None and i == len(path) - 2)
                # The recorder doubles as the "wait for this step's own requests"
                # mechanism, so it also runs when only propagation is on
                # (its result is then discarded): otherwise a request that
                # fires a moment after the click would go out untagged. And when a reader looks at the page after every
                # step (`watch_step`, paths): each step waits for its own requests, or a late answer is read as missing.
                recorder = (ApiCallRecorder(config.get("allowed_domains", []), config.get("graphql_paths"),
                                           telemetry_paths=config.get("telemetry_paths"),
                                           ignored_content_types=config.get("api_ignore_content_types"),
                                           ignored_extensions=config.get("api_ignore_extensions"))
                            if (record_api_calls or otel_propagation or step_log is not None) and observe
                            or watch_step is not None else None)
                if otel_propagation and observe and not run.run_id:
                    run.run_id = new_run_id()
                injector = (TraceInjector(config.get("allowed_domains", []), run.run_id,
                                          step_key(t.from_fp, t.action_norm_signature, run.masker),
                                          fetch_timeout_ms=action_timeout_ms,
                                          telemetry_paths=config.get("telemetry_paths"))
                            if otel_propagation and observe else None)
                if guard is not None:
                    earlier = guard.take_blocked()                           # not this step's
                    if i == 0:
                        guard.run.seen_without_a_press(earlier)              # sent by the page load: nothing was pressed
                    guard.step = t.action_label
                progress.press(run, t)
                if guard is not None:
                    guard.left = ""
                    guard.armed = not t.action_norm_signature.startswith("direct-nav:")
                if watch_step is not None:
                    watch_step("before", page, i, t)
                looking = wizard.Watch(page, el_meta) if is_final else None
                step_began = time.monotonic()
                effects = StepEffects(choice=bool(t.is_choice)) if is_final or watch_step is not None else None
                try:
                    outcome = perform_action(page, el_meta, credentials, timeout_ms=action_timeout_ms, api_wait_ms=api_wait_ms,
                                             api_recorder=recorder, trace_injector=injector,
                                             stable_quiet_ms=stable_quiet_ms, settle=run.settle if stable_quiet_ms else None,
                                             watch=SubmitWatch(config, guard.run.is_background) if observe else None,
                                             waits=Waits(config, run), effects=effects)
                except Exception:
                    timing.step(run, t, el_meta, step_began, None, failed=True)
                    raise
                finally:
                    if injector is not None:
                        _report_propagation_issues(run, injector)
                timing.step(run, t, el_meta, step_began, outcome.click_ms)
                if looking is not None:
                    shown = looking.result(bool(_steps(path[:i])))
                    t.wizard = bool(shown and shown[0])                 # runtime only: not written to run.json
                    t.block_before = wizard.signature(shown[1], run.masker) if shown else ""
                    block_now = wizard.signature(shown[2], run.masker) if shown else ""
                if watch_step is not None:
                    watch_step("after", page, i, t, outcome._replace(left=effects))
                if step_log is not None:
                    away = guard.run.outside(page.url)
                    seen = StepObservation(
                        label=t.action_label, signature=t.action_norm_signature, from_fp=t.from_fp,
                        api_calls=outcome.api_calls, api_calls_truncated=outcome.api_calls_truncated,
                        trace_ids=outcome.trace_ids, trace_note=outcome.trace_note,
                        own_trace_id=outcome.own_trace_id, response_status=outcome.response_status,
                        located=outcome.located, place=outcome.place)
                    try:                # on a throwaway run: a discovery checkpoint must not land in the caller's
                        if away:
                            raise RuntimeError(f"it led to {run.masked(away)}: that page is not read")
                        scratch = RunResult(project=run.project, start_url=run.start_url, config=run.config)
                        found = _discover_state(page, config["allowed_domains"], scratch)
                        seen.state_fp, seen.url_pattern = found[0], found[1]
                        seen.validation_errors, seen.captcha_detected = "; ".join(_kept_redacted(found[7], outcome)), "; ".join(found[8])
                        seen.verdict = _judge(outcome, found[7], found[0], t)[0]
                    except Exception as exc:
                        _raise_if_browser_gone(browser, path, run, f"reading the state after {t.action_label!r}")
                        seen.state_note = f"could not read the state: {str(exc)[:200]}"
                    step_log.append(seen)
                if is_final:
                    if guard is not None:
                        last_blocked = guard.take_blocked()
                    last_trace_ids, last_trace_note = outcome.trace_ids, outcome.trace_note
                    last_own_trace_id = outcome.own_trace_id
                    if record_api_calls:
                        last_api_calls = outcome.api_calls
                        last_api_calls_truncated = outcome.api_calls_truncated
                    last_outcome = outcome
                    last_effects = effects
                    last_fill_summary = outcome.fill_summary
                    last_choice_state = outcome.choice_state
                    last_response_status = outcome.response_status
                    last_dialog_message = outcome.dialog_message
                    last_opened_new_page = outcome.opened_new_page
            except Exception as exc:
                where = "final step" if i == len(path) - 1 else f"replay step {i + 1}/{len(path)}"
                _raise_if_browser_gone(browser, path, run, f"replaying {t.action_label!r}")
                if no_credentials is not None and isinstance(exc, personas_module.NoCredentials) and i == len(path) - 1:
                    no_credentials.extend(exc.fields)     # not a failed step: the control was not pressed
                    return None
                if step_log is not None:
                    step_log.append(StepObservation(
                        label=t.action_label, signature=t.action_norm_signature, from_fp=t.from_fp,
                        error=(_not_found_on_replay_note(exc) + str(exc))[:1200]))
                run.checkpoints.append(Checkpoint(
                    kind="error", flow_id=None, state_fp=t.from_fp,
                    message=f"Action '{t.action_label}' raised an error ({where})",
                    detail=(_not_found_on_replay_note(exc) + str(exc))[:1200],
                ))
                run.failed_steps.append({"path": [s.action_label for s in path[:i + 1]], "state_fp": t.from_fp,
                                         "label": t.action_label,
                                         "detail": (_not_found_on_replay_note(exc) + str(exc))[:300]})
                return None
        away = ""
        if path and not path[-1].action_norm_signature.startswith("direct-nav:"):
            popup = last_outcome.opened_new_page if last_outcome is not None else None
            away = guard.left or guard.run.outside(page.url) or guard.run.outside(popup or "")
        if away:                              # a site nobody named: nothing of it is read and nothing is pressed
            return PathResult(
                fp="", url_pattern="", raw_url="", title="", candidates=[], fill_summary=last_fill_summary,
                unclassified=[], disabled=[], choice_state=last_choice_state, response_status=last_response_status,
                dialog_message=last_dialog_message, opened_new_page=None, validation_errors="", captcha_detected="",
                external_domain=away, api_calls=last_api_calls, api_calls_truncated=last_api_calls_truncated,
                trace_ids=last_trace_ids, trace_note=last_trace_note, injected_trace_id=last_own_trace_id,
                blocked_requests=last_blocked, left=away,
                click_ms=last_outcome.click_ms if last_outcome is not None else None,
                place=last_outcome.place if last_outcome is not None else None,
                sent_data=bool(last_outcome is not None and last_outcome.effect is not None and last_outcome.effect.data))
        try:
            read_began = time.monotonic()
            (fp, url_pattern, raw_url, title, candidates, unclassified, disabled, validation_signals,
             captcha_signals, external_domain) = _discover_state(page, config["allowed_domains"], run)
            timing.add(run, "read_ms", "reads", read_began)
        except Exception as exc:
            # Same "was outside any try/except until now" gap as the
            # initial page.goto() above, for the SAME reason: nothing
            # here is tied to one specific Transition (this runs once
            # per replay, after every step already succeeded), so a
            # discovery-time failure (e.g. a CDP session dying mid-
            # crawl) previously crashed the whole crawl uncaught instead
            # of degrading to a checkpoint like everything else.
            _raise_if_browser_gone(browser, path, run, "reading the page reached by the last step")
            run.checkpoints.append(Checkpoint(
                kind="error", flow_id=None, state_fp=path[-1].to_fp if path else None,
                message="Could not discover the state reached after this replay",
                detail=str(exc)[:1200],
            ))
            return None
        fp = _wizard_fp(run, path, fp, block_now)
        if last_blocked:
            _load_without_a_press(browser, context, guard.run, raw_url, config, run, last_blocked)
            last_blocked = [e for e in last_blocked if _blocked_key(e) not in guard.run.background]
            if last_outcome is not None and last_outcome.effect is not None:
                effect = last_outcome.effect
                effect.blocked = [b for b in effect.blocked if b.get("key") not in guard.run.background]
                effect.data = [k for k in effect.data if k not in guard.run.background]
        verdict, verdict_detail = "", ""
        if last_outcome is not None:
            verdict, verdict_detail = _judge(last_outcome, validation_signals, fp, path[-1])
            last_fields_kept = len(last_outcome.kept or {})
            validation_signals = _kept_redacted(validation_signals, last_outcome)
        validation_errors = "; ".join(validation_signals)
        captcha_detected = "; ".join(captcha_signals)
        storage = download = selection = None
        looked_apart = False
        if last_effects is not None and last_effects.storage is not None:
            storage, looked_apart = evidence(browser, context, page, config, run, last_effects.storage)
            download, selection = last_effects.download or {}, last_effects.selection
        ended_well = True
        return PathResult(
            fp=fp, url_pattern=url_pattern, raw_url=raw_url, title=title, candidates=candidates,
            facts=dict(run.last_facts),
            fill_summary=last_fill_summary, unclassified=unclassified, disabled=disabled,
            choice_state=last_choice_state, response_status=last_response_status,
            dialog_message=last_dialog_message, opened_new_page=last_opened_new_page,
            validation_errors=validation_errors, captcha_detected=captcha_detected,
            external_domain=external_domain, api_calls=last_api_calls,
            api_calls_truncated=last_api_calls_truncated, trace_ids=last_trace_ids,
            trace_note=last_trace_note, injected_trace_id=last_own_trace_id, blocked_requests=last_blocked,
            verdict=verdict, verdict_detail=verdict_detail, fields_kept=last_fields_kept,
            located=last_outcome.located if last_outcome is not None else None,
            focused_first=last_outcome.focused_first if last_outcome is not None else False,
            click_ms=last_outcome.click_ms if last_outcome is not None else None,
            place=last_outcome.place if last_outcome is not None else None,
            made_up=last_outcome.made_up if last_outcome is not None else None,
            storage_changed=storage, download=download, selection=selection,
            sent_data=bool(last_outcome is not None and last_outcome.effect is not None and last_outcome.effect.data))
    finally:
        try:
            # after an extra look at this page the server has been asked for it again with the walk's own session:
            # nothing is pressed on the page that is open, the next trial replays from a session of its own
            if open_page is not None and ended_well and not looked_apart:
                open_page.keep(context, page, path)
            else:
                if open_page is not None and ended_well:
                    run.plain_loads["pages_not_kept"] = run.plain_loads.get("pages_not_kept", 0) + 1
                context.close()
        except Exception:
            # A context that cannot be closed because the BROWSER is gone must not replace what this call was doing
            # (it would turn an interrupted run into a plain exception, or into a normal-looking return); with the
            # browser alive a failed close is no finding and is dropped.
            _raise_if_browser_gone(browser, path, run, "closing the page's context")


def _steps(path: list) -> list:
    """The steps of a wizard among the path's presses."""
    return [t for t in path if getattr(t, "wizard", False)]


def _depth(path: list) -> int:
    """A wizard's steps count as one step of max_depth, and a value chosen on the way to one of them as none."""
    return (len(path) - max(0, len(_steps(path)) - 1)
            - sum(1 for t in path if getattr(t, "before_forward", False)))


def _pairs_after(node: StateNode, order: list[int], button: int, led_on: bool, nothing: bool,
                 risk: Risk) -> list[tuple[int, int]]:
    """A wizard's two passes, for the button that follows the choices (`afterChoices`). The walk has pressed it with
    nothing chosen. If that led to a new step (`led_on`), each choice is now tried followed by the same button. If it
    did `nothing`, the first choice is tried before it: the page asks for one. A button that changes data is not
    pressed again for doing nothing."""
    choices = [i for i in order if node.candidates[i].is_choice
               and json.loads(node.candidates[i].selector).get("type") != "select-option"]
    if led_on:
        return [(i, button) for i in choices]
    if nothing and risk == Risk.SAFE:
        return [(i, button) for i in choices[:1]]
    return []


def _wizard_fp(run: RunResult, path: list, fp: str, block: str) -> str:
    """The fingerprint the walk uses for the page reached: the plain one, unless an earlier step of the path had the
    same and showed another block."""
    if not block:
        return fp
    for t in _steps(path):                     # the first block seen under a fingerprint keeps the plain one
        if run.wizard_plain.get(t.from_fp, t.from_fp) == fp:
            if t.block_before == block:
                return fp
            chained = wizard.chain_fingerprint(fp, block)
            run.wizard_plain[chained] = fp
            return chained
    return fp


def _not_found_on_replay_note(exc: Exception) -> str:
    """A replay that times out waiting for a locator is either a broken
    locator or an element that is simply not on the page this time (a
    "recommended for you" block that changes on every load). The two look
    alike in the log; this says which one the log actually shows. It cannot
    tell them apart on its own, so it names the evidence, not a verdict."""
    text = str(exc)
    # Playwright's log says "locator resolved to <element>" once the element
    # exists; a timeout after that is about the element's state (covered,
    # disabled, moving), not about its absence.
    if (type(exc).__name__ == "TimeoutError" and "waiting for " in text and "resolved to" not in text
            and ("locator(" in text or "get_by_" in text)):
        return ("[the element recorded when this page was first seen was not found again on replay; "
                "if the page shows different content on each load (recommendations, ads), that is why]\n")
    return ""


def _ubiquitous_nav_signatures(node: StateNode, run: RunResult) -> set[str]:
    """Signatures that look like global chrome (a header/footer nav
    repeated identically on every page) rather than this page's own
    content -- see ROADMAP.md's "Candidate priority still starves
    page-unique content behind repeated header nav" entry (Aug 2026):
    a site's header (logo + nav links + language switchers) appears on
    every state and, being earlier in the DOM, fills the whole
    max_breadth_per_state budget before a page's own primary element
    ever gets a turn.

    Recomputed fresh from `run.states` on every call (cheap relative to
    a page load -- states/candidates per run are small) rather than
    maintained as an incremental counter, so it stays correct for every
    caller (crawl's own DFS, resume_flow, explore_combination, a
    handoff step) without each one remembering to update a separate
    running tally.

    Needs a real sample before it says anything: fewer than 3 OTHER
    already-discovered states (this node itself excluded -- otherwise
    every one of its own signatures trivially "appears on a state",
    itself) returns empty, so the first few pages of any crawl are
    never penalized for looking similar by coincidence. A signature
    counts as ubiquitous once it's present on at least
    max(3, 80% of those other states) -- a high bar on purpose: this
    is a structural signal ("this exact same nav item shows up nearly
    everywhere"), not a guess about *which* labels look like navigation
    (a language-dependent heuristic this project has avoided
    elsewhere, e.g. field_detect.py's login-trigger matching)."""
    others = [st for st in run.states.values() if st.fingerprint != node.fingerprint]
    if len(others) < 3:
        return set()
    counts: Counter = Counter()
    for st in others:
        for sig in {c.norm_signature for c in st.candidates}:
            counts[sig] += 1
    threshold = max(3, round(0.8 * len(others)))
    return {sig for sig, n in counts.items() if n >= threshold}


DEFAULT_CHOICE_GROUP_LIMIT = 6      # a <select> with more options than this is sampled
DEFAULT_CHOICE_GROUP_SAMPLES = 3    # ...down to this many representatives


def _choice_sampling_options(config: dict) -> tuple[int, int]:
    """(limit, samples) from `choice_group_limit` / `choice_group_samples`.
    A limit of 0 turns sampling off. Anything that is not a whole number
    (or is negative, or samples < 1) is refused at once, not guessed at."""
    values = []
    for key, default, minimum in (("choice_group_limit", DEFAULT_CHOICE_GROUP_LIMIT, 0),
                                  ("choice_group_samples", DEFAULT_CHOICE_GROUP_SAMPLES, 1)):
        value = config.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
            raise ValueError(f"{key} must be a whole number >= {minimum}, got {value!r}")
        values.append(value)
    return values[0], values[1]


def _sample_choice_groups(node: StateNode, idxs: list[int], run: RunResult) -> list[int]:
    """A long <select> (a currency or country list) offers dozens of
    options that all do the same kind of thing, and tried one by one they
    fill the breadth budget of every page ahead of the page's own
    content. A list longer than `choice_group_limit` is cut to
    `choice_group_samples` representatives: the first, middle and last of
    the options that are NOT already selected (picking the shown value
    changes nothing, and a first option is often a placeholder).
    Everything left out is written to skipped_candidates saying so, and
    the report's run conditions say it as well: it changes what a crawl
    tries, so a run before and after this setting differs for that reason
    alone. Only native <select> options are sampled; radios and
    checkboxes are left alone."""
    limit, samples = _choice_sampling_options(run.config)
    if not limit:
        return idxs
    groups: dict[str, list[int]] = {}
    for i in idxs:
        c = node.candidates[i]
        meta = json.loads(c.selector) if c.is_choice else {}
        if meta.get("tag") == "select":
            # Not c.choice_group: for a <select> without data-test/id that is
            # the option's own text, so every option would be a group of one.
            # Not the data-test/id either when the position is known: a header
            # and a footer switcher often share one, and are two controls.
            key = (f"select#{meta['selectOrdinal']}" if "selectOrdinal" in meta
                   else meta.get("dataTest") or meta.get("id") or (
                       f"name:{meta['selectName']}#{meta.get('selectNameIndex', 0)}" if meta.get("selectName") else ""))
            if key:
                groups.setdefault(key, []).append(i)
    dropped: set[int] = set()
    for group, members in groups.items():
        if len(members) <= limit:
            continue
        shown = [i for i in members if json.loads(node.candidates[i].selector).get("selectedOption")]
        pool = [i for i in members if i not in shown]
        if len(pool) > samples:
            picks = sorted({round(k * (len(pool) - 1) / (samples - 1)) for k in range(samples)} if samples > 1 else {0})
            keep = {pool[k] for k in picks}
        else:
            keep = set(pool)
        for i in members:
            if i in keep:
                continue
            dropped.add(i)
            c = node.candidates[i]
            entry = {
                "state_fp": node.fingerprint, "label": describe_action(json.loads(c.selector), None),
                "reason": (f"choice group sampled: {len(members)} options, {len(keep)} tried "
                           f"(choice_group_limit={limit}, choice_group_samples={samples})"
                           + ("; this is the value already shown" if i in shown else "")),
                "risk": c.risk.value, "sampled_group": group,
            }
            # _order_for runs again for the same state when a flow is resumed
            if entry not in run.skipped_candidates:
                run.skipped_candidates.append(entry)
    return [i for i in idxs if i not in dropped]


MAX_PROMOTED_SUBMITS = 2


def _promoted_first(node: StateNode, idxs: list[int], breadth: int, revisit_history: set[str],
                    submits: bool, allow_mutating: bool) -> list[int]:
    """A button the breadth limit would cut takes the place of the last other control kept, at most
    MAX_PROMOTED_SUBMITS per page: a state-changing submit of a <form> (`submits`: the run may press those), or the
    button that follows a choice group in its block, where safety lets it be pressed. Nothing else moves. One per
    normalized action, none that is already kept, is in a data region or is known to lead nowhere new."""
    def submit(i: int) -> bool:
        c = node.candidates[i]
        if c.is_choice:
            return False
        meta = json.loads(c.selector)
        if submits and c.risk == Risk.MUTATING and meta.get("submits"):
            return True
        return bool(meta.get("afterChoices")) and _withheld_by_safety(c, allow_mutating) is None

    kept, over = idxs[:breadth], idxs[breadth:]
    have = {node.candidates[i].norm_signature for i in kept if submit(i)}
    promoted = 0
    for i in list(over):
        c = node.candidates[i]
        if promoted == MAX_PROMOTED_SUBMITS:
            break
        if not submit(i) or c.in_data_region or c.norm_signature in have or c.norm_signature in revisit_history:
            continue
        place = next((j for j in range(len(kept) - 1, -1, -1) if not submit(kept[j])), None)
        if place is None:
            break
        over[over.index(i)], kept[place] = kept[place], i
        have.add(c.norm_signature)
        promoted += 1
    return kept + over


def _withheld_by_safety(candidate, allow_mutating: bool) -> tuple[str, str] | None:
    """(reason, risk) when safety would never press this control, None when it may. Asked before a limit is named:
    where both apply, safety is the reason, since raising the limit would not get the control pressed."""
    if candidate.risk == Risk.DESTRUCTIVE:
        return candidate.risk_reason, "destructive"
    if candidate.risk == Risk.MUTATING and not allow_mutating:
        why = f": {candidate.risk_reason}" if candidate.risk_reason else ""
        return f"mutating action withheld (allow_mutating=false){why}", "mutating"
    return None


def _skip(candidate, fp: str, limit_reason: str, allow_mutating: bool) -> dict:
    """The record of a control that was not pressed because of `limit_reason`, or because of safety where that too
    applies."""
    reason, risk = _withheld_by_safety(candidate, allow_mutating) or (limit_reason, candidate.risk.value)
    return {"state_fp": fp, "label": describe_action(json.loads(candidate.selector), None),
            "reason": reason, "risk": risk}


def _order_for(node: StateNode, max_breadth: int, run: RunResult, revisit_history: set[str],
                excursion_max_breadth: int | None = None, allow_mutating: bool | None = None,
                closed: frozenset = frozenset()) -> list[int]:
    """`excursion_max_breadth` (Sep 2026): when `node.external_domain`
    is set (this state was reached on an operator-approved third-party
    integration domain -- see StateNode.external_domain), candidates
    are first narrowed to `_excursion_eligible()` ones (form-contained,
    or matching the same progression-keyword list risk.py's own
    MUTATING classification uses) before anything else runs, and
    `max_breadth` itself is overridden by this, much smaller, cap --
    defaulting effectively to 1 so the walk follows a SINGLE path
    through the third party's flow instead of branching into their own
    marketing/nav pages. An ordinary in-app state (`external_domain ==
    ""`) is completely unaffected -- this parameter is only ever
    consulted for the off-domain case.

    `revisit_history`: norm_signatures already confirmed, earlier in
    THIS persona's own pass, to lead to a state already in run.states --
    see crawl()'s own comment at the revisit branch for how it's built.
    A stable sort moves known-revisit signatures to the back before
    breadth truncation runs, so a forced cut preferentially drops actions
    already confirmed to lead nowhere new, not ones that might. Learned
    live, not guessed from labels: measured on a real saucedemo run
    (before this existed) that the actual revisit-producing signatures
    are dominated by ordinary mutating actions converging on a shared end
    state -- add-to-cart, checkout, remove, cancel -- not UI-chrome
    toggles a label heuristic (open/close, expand/collapse) would catch;
    that heuristic was considered and dropped for exactly this reason,
    on top of already being a language-dependent guess (the same class
    of bug field_detect.py's login-trigger matching hit earlier this
    project, fixed by matching structure instead of English text).

    `is_choice` candidates are exempt from this deprioritization no
    matter what revisit_history says -- caught live, not assumed safe:
    picking a `<select>` option changes display order, not the candidate
    *set*, so state_fingerprint() (deliberately) doesn't change and
    EVERY select/radio/checkbox choice reads as a "revisit" the very
    first time any one of them is tried anywhere in the run, regardless
    of which option. Without this exemption, that flags the whole choice
    group as a revisit-producer almost immediately and buries it under
    max_breadth_per_state everywhere else -- confirmed on saucedemo's own
    sort dropdown (TC-10 in the M2 gap-analysis calibration, a real,
    valued capability): found via breadth=20 but silently missing at the
    realistic default breadth=10, the exact regression the is_choice
    mechanism exists to prevent elsewhere (gap_analysis.py, shared_steps.
    py, testcase_draft.py all already special-case it for the same
    reason -- this file just hadn't caught up yet).

    Global-nav deprioritization (Sep 2026, see
    _ubiquitous_nav_signatures's own docstring): a SECONDARY sort key,
    weaker than a confirmed revisit_history dead end -- a signature
    that's both a confirmed dead end AND ubiquitous still sorts to the
    very back, but page-unique candidates are tried before merely-
    ubiquitous ones even when neither has been confirmed a dead end
    yet. Unlike revisit_history this key applies to is_choice candidates
    too (Dec 2026): the exemption above exists because choosing an option
    leaves the state fingerprint unchanged, which makes every option look
    like a revisit; "this exact option is present on nearly every page"
    is a structural count and has no such problem, and a currency
    switcher repeated on every page is exactly global chrome."""
    idxs = [i for i, c in enumerate(node.candidates) if c.norm_signature not in closed]
    effective_breadth = max_breadth
    if allow_mutating is None:                       # a resumed walk may override what the run's config says
        allow_mutating = allows_mutating(run.config)
    if node.external_domain and excursion_max_breadth is not None:
        eligible = [i for i in idxs if _excursion_eligible(node.candidates[i])]
        for i in idxs:
            if i not in eligible:
                c = node.candidates[i]
                run.skipped_candidates.append(_skip(
                    c, node.fingerprint, f"outside excursion scope (not a form field/submit or a progression-"
                                         f"like action on {node.external_domain})", allow_mutating))
        idxs = eligible
        effective_breadth = excursion_max_breadth
    idxs = _sample_choice_groups(node, idxs, run)
    nav_signatures = _ubiquitous_nav_signatures(node, run)
    tail = cluster_tail(node.candidates, run.config)      # empty unless collapse_link_clusters is on
    idxs.sort(key=lambda i: (
        node.candidates[i].in_data_region,           # data regions (regions.py) after everything else, whatever else holds
        not node.candidates[i].is_choice and node.candidates[i].norm_signature in revisit_history,
        i in tail,
        node.candidates[i].norm_signature in nav_signatures,
    ))
    # A control of the frame takes none of the page's places: it is pressed once for the site, not once per page.
    framed = [] if node.external_domain else [i for i in idxs if _frame_control(node.candidates[i]) is not None]
    in_order = list(idxs)
    if framed:
        idxs = [i for i in idxs if i not in framed]
    if len(idxs) > effective_breadth:
        if not node.external_domain:
            idxs = _promoted_first(node, idxs, effective_breadth, revisit_history,
                                   allows_mutating(run.config), allow_mutating)
        overflow = idxs[effective_breadth:]
        run.cut_controls[node.fingerprint] = [i for i in overflow if i not in tail]
        for i in overflow:
            c = node.candidates[i]
            run.skipped_candidates.append(_skip(c, node.fingerprint, BREADTH_SKIP, allow_mutating))
        idxs = idxs[:effective_breadth]
    if framed:                                       # back in the order sorted above, the frame's among the page's
        kept = set(idxs) | set(framed)
        idxs = [i for i in in_order if i in kept]
    return idxs


def _apply_result(trial: Transition, el_meta: dict, result: "PathResult", run: RunResult) -> None:
    """What a click did, written onto its transition."""
    # choice_state (radio/checkbox selections observed at submit time) is
    # merged into the label for human/gap-analysis visibility only -- it
    # must never reach trial.form_fields, since M4's codegen turns that
    # into .fill() calls and .fill() raises on a radio/checkbox input.
    label_fields = {**(result.fill_summary or {}), **(result.choice_state or {})}
    trial.action_label = describe_action(el_meta, label_fields if label_fields or result.fields_kept else None,
                                         result.fields_kept)
    if result.fill_summary:
        trial.form_fields = list(result.fill_summary.keys())
    trial.made_up_fields = list(result.made_up or [])
    trial.to_fp = result.fp
    trial.outcome = "revisit" if result.fp in run.states else "ok"
    _apply_verdict(trial, result)
    trial.response_status = result.response_status
    _record_observations(trial, result)
    trial.dialog_message = result.dialog_message
    trial.opened_new_page = result.opened_new_page
    trial.validation_errors = result.validation_errors
    trial.captcha_detected = result.captcha_detected


def _leads_to(run: RunResult, host: str) -> str:
    return (f"Leads to {run.masked(host)}: not opened (a site the config does not name). If this is your sign-in or "
            "payment service, add it under Outside services to walk through")


def _went_outside(trial: Transition, result: "PathResult", run: RunResult) -> None:
    """The press left the app: the step is recorded, and no page is."""
    trial.outcome, trial.detail = "blocked", ""
    trial.response_status = result.response_status
    _record_observations(trial, result)


BREADTH_SKIP = "breadth limit exceeded"
SECOND_PASS_NOTE = "second pass: cut by the breadth limit, tried once"
SHORTER_ROUTES = 3                       # routes tried before a control is left


def _shorter_routes(run: RunResult, persona_name: str, fp: str, max_depth: int,
                    limit: int = SHORTER_ROUTES) -> list[list[Transition]]:
    """Up to `limit` routes to `fp` of fewer than max_depth steps, shortest first, made of steps this persona's flows
    performed successfully. A route may join steps of different flows; _run_path(arrive_at=fp) checks where it leads."""
    firsts: dict = {}
    onward: dict = {}
    for flow in run.flows:
        if flow.persona != persona_name:
            continue
        for i, t in enumerate(flow.transitions):
            if t.outcome not in ("ok", "revisit") or not t.to_fp:
                break
            key = (t.from_fp, t.action_norm_signature, t.to_fp)
            if i == 0:
                firsts.setdefault(key, t)
            onward.setdefault(t.from_fp, {}).setdefault(key, t)
    routes: list = []
    reached: Counter = Counter()
    queue = [[t] for t in firsts.values()]
    while queue and len(routes) < limit:
        route = queue.pop(0)                             # first in, first out: shortest first
        if len(route) >= max_depth:
            continue
        end = route[-1].to_fp
        if reached[end] >= limit:
            continue
        reached[end] += 1
        if end == fp:
            routes.append(route)
        queue.extend(route + [t] for t in onward.get(end, {}).values())
    return routes


def _shorten(browser, config: dict, run: RunResult, credentials: dict, persona_name: str) -> None:
    """The walk goes down one branch before the next, so a page can be walked first from a long way (through a panel
    of the header) although a shorter one was recorded later. The path kept for each identity takes the shorter
    recorded way, if it does the same data-changing and choosing steps, leaves no control that no path presses any
    more, and a replay ends on the same page state."""
    groups: dict = {}
    for flow in run.testable_flows():
        if flow.persona == persona_name:
            groups.setdefault(flow_identity(flow, run.states, run.masker), []).append(flow)
    done = lambda steps: [t.action_norm_signature for t in steps
                          if t.risk == Risk.MUTATING or t.is_choice or t.sent_data]
    for flows in groups.values():
        flow = min(flows, key=lambda f: (len(f.transitions), f.id))
        steps = flow.transitions
        if _steps(steps) or any(getattr(t, "before_forward", False) for t in steps):
            continue                                  # a wizard's length is not its number of presses
        pressed = Counter((t.from_fp, t.action_norm_signature) for f in run.flows for t in f.transitions)
        ways = []
        for i in range(2, len(steps)):
            for route in _shorter_routes(run, persona_name, steps[i].from_fp, i):
                way = route + steps[i:]
                gone = Counter((t.from_fp, t.action_norm_signature) for t in steps)
                gone -= Counter((t.from_fp, t.action_norm_signature) for t in way)
                if done(way) == done(steps) and all(pressed[key] > n for key, n in gone.items()):
                    ways.append(way)
        for way in sorted(ways, key=len)[:SHORTER_ROUTES]:
            checkpoints, failed = len(run.checkpoints), len(run.failed_steps)
            result = _run_path(browser, config, way, run, credentials)
            del run.checkpoints[checkpoints:]          # a way that no longer works is not the run's failure
            del run.failed_steps[failed:]
            if result is not None and result.fp == flow.end_state_fp:
                flow.transitions = list(way)
                break


def second_pass_from(config: dict) -> bool:
    """limits.second_pass, default off."""
    value = (config.get("limits") or {}).get("second_pass", False)
    if not isinstance(value, bool):
        raise ValueError(f"limits.second_pass must be true or false, not {value!r}")
    return value


def _second_pass(browser, config: dict, run: RunResult, credentials: dict, persona_name: str,
                 next_flow_id: list[int], seq_to_flow_id: dict[tuple, int], max_depth: int, max_states: int,
                 max_flows: int, max_action_repeat: int, allow_mutating: bool,
                 states_before: int, flows_before: int) -> None:
    """After a persona's walk: each control that max_breadth_per_state cut and that was clicked nowhere in the
    pass is tried once, by replaying the way to its page. The page a click reaches is not expanded. Every cut
    control that is not clicked is listed with the reason (run.second_pass["left"]).

    Then each never-tried control of a page the walk first found at max_depth is tried once by a shorter known route
    (_shorter_routes), if the page at its end has the same fingerprint (run.second_pass["shorter"])."""
    tally = run.second_pass
    tally.setdefault("taken", 0)
    left = tally.setdefault("left", [])
    seen: set[str] = set()

    def emit(path: list[Transition], end_fp: str, status: "FlowStatus | None" = None, reason: str = "",
             note: str = SECOND_PASS_NOTE) -> None:
        seq = tuple(t.action_norm_signature for t in path)
        duplicate_of = None
        if status is None:
            duplicate_of = seq_to_flow_id.get(seq)
            if duplicate_of is None:
                status, reason = FlowStatus.UNIQUE, note
                seq_to_flow_id[seq] = next_flow_id[0]
            else:
                status = FlowStatus.DUPLICATE
                reason = f"Same normalized action sequence as flow #{duplicate_of}"
        run.flows.append(Flow(id=next_flow_id[0], status=status, duplicate_of=duplicate_of, dedup_reason=reason,
                              transitions=list(path), end_state_fp=end_fp, persona=persona_name,
                              origin_note=note))
        next_flow_id[0] += 1

    deeper: list[tuple[str, int]] = []                   # controls of a page at max_depth, tried after the others
    # A control not reached from one page at max_depth may be offered by another: listed only if no page got it.
    missed: dict = {}                                    # signature -> (entry, the route went elsewhere)

    def attempt(fp: str, i: int, shorter: bool) -> None:
        node = run.states[fp]
        candidate = node.candidates[i]
        signature = candidate.norm_signature
        if signature in run.tried_signatures or signature in seen:
            return
        el_meta = json.loads(candidate.selector)
        label = describe_action(el_meta, None)
        note = SHORTER_ROUTE_NOTE if shorter else SECOND_PASS_NOTE

        def leave(reason: str) -> None:
            seen.add(signature)
            missed.pop(signature, None)
            left.append({"state_fp": fp, "label": label, "reason": reason})

        def miss(reason: str, elsewhere: bool = False) -> None:
            if signature not in missed or (elsewhere and not missed[signature][1]):
                missed[signature] = ({"state_fp": fp, "label": label, "reason": reason}, elsewhere)

        def clicked() -> None:
            seen.add(signature)
            missed.pop(signature, None)
            if shorter:
                tally["shorter"]["tried"] += 1
                withheld = (BREADTH_SKIP, "max_depth limit reached")
            else:
                tally["taken"] += 1
                withheld = (BREADTH_SKIP,)
            for entry in list(run.skipped_candidates):        # no longer withheld: it was clicked after all
                if (entry.get("state_fp"), entry.get("label")) == (fp, label) and entry.get("reason") in withheld:
                    run.skipped_candidates.remove(entry)
                    if not shorter:
                        break

        if node.external_domain:
            leave("third-party page: left to the excursion rules")
            return
        if candidate.risk == Risk.DESTRUCTIVE:
            leave(f"risk: {candidate.risk_reason or 'destructive'}")
            return
        if candidate.risk == Risk.MUTATING and not allow_mutating:
            leave("risk: mutating, and allow_mutating is false")
            return
        if shorter:
            routes = _shorter_routes(run, persona_name, fp, max_depth)
            if not routes:
                miss("depth: the page is at max_depth")
                return
        else:
            try:
                path = _path_to_state(run, fp)
            except ValueError:
                leave("no way to the page is recorded")
                return
            if len(path) >= max_depth:
                deeper.append((fp, i))           # not marked seen: a page above max_depth may still offer it
                return
            routes = [path]
        routes = [r for r in routes
                  if sum(1 for t in r if t.action_norm_signature == signature) < max_action_repeat]
        if not routes:
            (miss if shorter else leave)(f"repeat cap (max_action_repeat={max_action_repeat})")
            return
        if len(run.flows) - flows_before >= max_flows:
            leave("budget: max_flows")
            return
        if len(run.states) - states_before >= max_states:
            leave("budget: max_states")
            return
        trial = Transition(from_fp=fp, to_fp=None, action_label=label, action_norm_signature=signature,
                           risk=candidate.risk, risk_reason=candidate.risk_reason, replay_meta=candidate.selector, place=_only_place(candidate),
                           is_choice=candidate.is_choice, anchor_target_missing=candidate.anchor_target_missing)
        result, elsewhere, gaps = None, 0, []
        for path in routes:
            result = _run_path(browser, config, path + [trial], run, credentials,
                               arrive_at=fp if shorter else None, no_credentials=gaps)
            if gaps:
                break                              # a sign-in form this persona cannot fill: no other route helps
            if isinstance(result, _Elsewhere):
                elsewhere += 1
                continue
            if result is None:
                failed = run.checkpoints[-1] if run.checkpoints else None
                if failed is None or "(final step)" not in failed.message:
                    continue                       # this route no longer works: the next one
            break
        if gaps:
            leave(personas_module.NO_CREDENTIALS)
            return
        if isinstance(result, _Elsewhere) or (result is None and elsewhere and "(final step)" not in
                                              (run.checkpoints[-1].message if run.checkpoints else "")):
            miss(f"depth: the page is at max_depth, and {elsewhere} shorter route(s) arrived at a different page "
                 f"state: nothing was pressed", elsewhere=True)
            return
        if result is None:
            failed = run.checkpoints[-1] if run.checkpoints else None
            message, detail = (failed.message, failed.detail) if failed else ("", "")
            if "(final step)" not in message:
                if shorter:
                    miss("depth: the page is at max_depth, and no shorter route could be walked again")
                else:
                    leave("the page could not be reached again")
            elif detail.startswith("[the element recorded") or "not found" in detail.split("\n")[0]:
                leave("no longer on the page")
            else:                                  # it was tried and failed: a blocked flow, as in the walk
                clicked()
                trial.outcome, trial.detail = "error", detail
                emit(path + [trial], fp, FlowStatus.BLOCKED,
                     f"Terminated: action '{label}' raised an error", note)
            return
        clicked()
        if result.left:
            _went_outside(trial, result, run)
            emit(path + [trial], fp, FlowStatus.BLOCKED, _leads_to(run, result.left), note)
            return
        if _anchor_changed_nothing(trial, result, node.raw_url):
            run.anchor_clicks.append({"state_fp": fp, "label": label})
            return
        _apply_result(trial, el_meta, result, run)
        locale = run.locale_watch
        there = locale.locale_of(result.raw_url) if locale is not None and locale.primary else None
        if there and there != locale.primary:
            locale.leaked += 1
            trial.outcome, trial.detail = "blocked", ""
            emit(path + [trial], result.fp, FlowStatus.BLOCKED,
                 f"Left the primary locale for {there}: not followed (name this control in "
                 f"locales.switcher_labels)", note)
            leave(f"out of locale: it led to {there}")
            return
        if result.fp not in run.states:
            if shorter:
                tally["shorter"]["new_states"] += 1
            run.states[result.fp] = StateNode(
                fingerprint=result.fp, url_pattern=result.url_pattern, raw_url=result.raw_url,
                title=result.title, candidates=result.candidates, discovered_by_flow=next_flow_id[0],
                unclassified_interactive=result.unclassified, disabled_interactive=result.disabled,
                captcha_detected=result.captcha_detected, external_domain=result.external_domain)
        if result.captcha_detected:
            trial.outcome, trial.detail = "blocked", ""
            emit(path + [trial], result.fp, FlowStatus.BLOCKED,
                 f"Blocked by a CAPTCHA/challenge page ({result.captcha_detected})", note)
        else:
            emit(path + [trial], result.fp, note=note)

    for fp, indices in list(run.cut_controls.items()):
        for i in indices:
            attempt(fp, i, shorter=False)
    deeper += [(fp, i) for fp, indices in run.depth_controls.items() for i in indices]
    if deeper:
        figures = tally.setdefault("shorter", {"tried": 0, "elsewhere": 0, "new_states": 0, "ms": 0})
        began = time.monotonic()
        for fp, i in deeper:
            attempt(fp, i, shorter=True)
        left.extend(entry for entry, _ in missed.values())
        figures["elsewhere"] += sum(1 for _, elsewhere in missed.values() if elsewhere)
        figures["ms"] += int((time.monotonic() - began) * 1000)


def _run_dfs(*args, **kwargs) -> "str | None":
    """_walk_stack (the DFS) with one page it may keep open between a trial and the next one below it."""
    open_page = _OpenPage()
    try:
        return _walk_stack(*args, open_page=open_page, **kwargs)
    finally:
        open_page.close()


def _note_stopped_wizard(run: RunResult, fp: str, label: str, steps: int) -> None:
    message = f"A wizard stopped after {steps} step(s): {label} was not pressed"
    if not any(c.state_fp == fp and c.message == message for c in run.checkpoints):
        run.checkpoints.append(Checkpoint(
            kind="blocked", flow_id=None, state_fp=fp, message=message,
            detail="The step asks for text or a file outside a <form>, so it cannot be told from a contact form: with "
                   "allow_mutating false it is not sent. The later steps were not seen.",
        ))


def _walk_by_sections(walk, run: RunResult, root: _Frame, seeded: list[tuple[str, _Frame]], max_states: int,
                      max_flows: int, states_before: int, flows_before: int) -> None:
    """One walk per start page instead of one stack for all of them (where the last address of a sitemap was walked
    first and could use up the whole budget). The start page is walked first, then the sections in their listed order,
    the pages of a section in theirs. Each gets an equal share of what is left, so every section has at least one
    turn before any has a second; what one does not use goes to the next, and pages that were set aside are taken up
    again. `walk(stack, until)` is the DFS over one stack."""
    order: dict[str, list[list[_Frame]]] = {"": [[root]]}
    for name, (_, frame) in zip(sections.names([url for url, _ in seeded]), seeded):
        order.setdefault(name, []).append([frame])
    begun: set[str] = set()
    while len(run.flows) - flows_before + len(run.waiting) < max_flows:
        live = [(name, [s for s in stacks if s]) for name, stacks in order.items()]
        live = [(name, stacks) for name, stacks in live if stacks]
        if not live:
            break
        for i, (name, stacks) in enumerate(live):
            flows_left = max_flows - (len(run.flows) - flows_before) - len(run.waiting)
            if flows_left <= 0:
                break
            states_left = max_states - (len(run.states) - states_before)
            flows_end = len(run.flows) + len(run.waiting) + max(1, flows_left // (len(live) - i))
            # with no new page left to find, a walk goes on pressing what leads to known ones
            states_end = len(run.states) + max(1, states_left // (len(live) - i)) if states_left > 0 else 10 ** 9
            begun.add(name)
            for j, stack in enumerate(stacks):
                room = flows_end - len(run.flows) - len(run.waiting)
                if room <= 0 or len(run.states) >= states_end:
                    break
                walk(stack, (len(run.flows) + len(run.waiting) + max(1, room // (len(stacks) - j)), states_end))
    left = [frame for stacks in order.values() for stack in stacks for frame in stack]
    if left:
        walk(left, None)                        # the budget is spent: this names what was never pressed
    for name in order:
        if name not in begun and name not in run.sections_left_out:
            run.sections_left_out.append(name)


def _page_of(url_pattern: str) -> str:
    """The page an address is, without what its query says."""
    return url_pattern.split("?")[0]


STEP_FAILURES = 3        # replays that failed on one control, or failed presses among look-alike controls of a page


def _alike(fp: str, el_meta: dict) -> "tuple | None":
    """Controls of one page that look the same (tag, type, class): the rows' checkboxes, the items of one list."""
    name = el_meta.get("className") or ""
    return (fp, el_meta.get("tag"), el_meta.get("type"), name) if name else None


def _walk_stack(browser, config: dict, run: RunResult, credentials: dict, persona_name: str,
             stack: list[_Frame], next_flow_id: list[int],
             max_depth: int, max_breadth: int, max_states: int, max_flows: int,
             max_action_repeat: int, allow_mutating: bool,
             states_before: int, flows_before: int, show_persona_suffix: bool,
             seq_to_flow_id: dict[tuple, int], revisit_history: set[str],
             origin_note: str = "", stop_when=None, open_page: "_OpenPage | None" = None,
             until: "tuple[int, int] | None" = None) -> "str | None":
    """The DFS loop itself -- extracted (Aug 2026) so crawl()'s own
    per-persona pass and resume_flow()'s targeted continuation from a
    single already-BLOCKED flow can share it instead of duplicating the
    loop. Mutates `run` in place (states/flows/checkpoints/
    skipped_candidates); `stack` is drained in place, LIFO, exactly like
    before this was split out -- this function doesn't care whether it
    was seeded with one fresh root frame or one frame resuming a
    specific blocked path, the algorithm is identical either way, only
    the starting point differs.

    `states_before`/`flows_before`: baseline the max_states/max_flows
    budgets count *up from* -- computed fresh at call time by the
    caller, so a resumed continuation gets its own full budget starting
    at 0, not the remainder of whatever the original pass had already
    spent.

    `origin_note`: stamped onto every Flow this call emits (see
    Flow.origin_note's own docstring) -- empty for crawl()'s own normal
    pass, a short note identifying which operator action produced these
    flows for resume_flow()/explore_combination()'s calls.

    `stop_when` (Sep 2026, multi-actor handoff scenarios --
    run_handoff_scenario()'s own "find" step): an optional
    `StateNode -> bool` predicate, checked once for every genuinely NEW
    state right after it's discovered and added to `run.states`. The
    first state it accepts stops the whole DFS immediately (a normal
    flow is still emitted reaching it, and a checkpoint records that
    the search stopped early, naming how much was left unexplored --
    same "state what happened, don't just look identical to a normal
    finish" discipline `max_flows` truncation already established) and
    its fingerprint is returned. Returns `None` if the stack drains (or
    a budget is hit) without `stop_when` ever accepting anything --
    this is itself a real, reportable finding for a handoff's "find"
    step (the target persona genuinely can't reach a state matching
    the target within the given search budget), not a tool failure.
    `None` (the default) preserves this function's exact original
    behavior for every existing caller (crawl()/resume_flow()/
    explore_combination(), none of which pass it or read a return
    value) -- this parameter is purely additive."""
    def emit_flow(path: list[Transition], end_fp: str, forced_status: FlowStatus | None = None,
                  extra_reason: str = "", resumable: bool = False) -> Flow:
        seq = tuple(t.action_norm_signature for t in path)
        status = forced_status
        dup_of = None
        reason = extra_reason
        if status is None:
            if seq in seq_to_flow_id:
                status = FlowStatus.DUPLICATE
                dup_of = seq_to_flow_id[seq]
                reason = "Same normalized action sequence as flow #%d (structural dedup: same steps, different data)" % dup_of
            else:
                status = FlowStatus.UNIQUE
                seq_to_flow_id[seq] = next_flow_id[0]
                reason = extra_reason or "New normalized action sequence"
        flow = Flow(
            id=next_flow_id[0], status=status, duplicate_of=dup_of, dedup_reason=reason,
            transitions=list(path), end_state_fp=end_fp, persona=persona_name,
            # Only meaningful (and only ever True) for a forced BLOCKED
            # status -- a flow that completed normally or deduped has
            # nothing to "resume". See Flow.resumable's own docstring
            # for which BLOCKED reasons qualify and why.
            resumable=resumable and status == FlowStatus.BLOCKED,
            origin_note=origin_note,
        )
        next_flow_id[0] += 1
        run.flows.append(flow)
        return flow

    # Deliberately much smaller than the ordinary max_depth/max_breadth
    # budgets above -- see risk.classify's own docstring and
    # _order_for's excursion-mode filtering. A real integration
    # (payment, OAuth/SSO) is typically 2-5 screens; walking it with the
    # SAME budget as the app itself risks wandering into the third
    # party's own marketing/nav pages instead of completing it.
    excursion_max_depth = config.get("excursion_max_depth", EXCURSION_MAX_DEPTH)
    excursion_max_breadth = config.get("excursion_max_breadth", EXCURSION_MAX_BREADTH)

    def enter(child: _Frame, node: StateNode, trial: Transition) -> None:
        node.discovered_by_flow = next_flow_id[0]             # the next path to end goes through this page
        child.order = _order_for(node, max_breadth, run, revisit_history, excursion_max_breadth, allow_mutating,
                                 closed=child.closed)
        if getattr(trial, "wizard", False):            # the wizard's way forward is not cut by breadth
            child.order += [i for i, c in enumerate(node.candidates)
                            if c.norm_signature == trial.action_norm_signature and i not in child.order][:1]
        # _order_for already recorded WHY each ineligible candidate was
        # withheld in skipped_candidates; this only flags it on the
        # frame itself so the dead-end message below (if every
        # candidate got filtered out) names excursion scope instead of
        # falling through to a generic "New normalized action sequence".
        if node.external_domain and node.candidates and not child.order:
            child.any_excursion_capped = True
        stack.append(child)

    def record_waiting(why: str) -> None:
        """A limit or a stop: what a start page's presses led to was walked there and no further. Each is a path."""
        while run.waiting:
            child, node, _ = run.waiting.pop(0)
            node.discovered_by_flow = next_flow_id[0]
            order = _order_for(node, max_breadth, run, revisit_history, excursion_max_breadth, allow_mutating,
                               closed=child.closed)
            if not order:
                emit_flow(child.path, child.fp)
                continue
            for i in order:
                run.skipped_candidates.append(_skip(node.candidates[i], child.fp, MAX_FLOWS_SKIP, allow_mutating))
            emit_flow(child.path, child.fp, forced_status=FlowStatus.BLOCKED,
                      extra_reason=f"Truncated: {why} before this page was walked, with {len(order)} action(s) "
                                   f"available from here, never tried", resumable=True)

    while stack:
        if until is not None and (len(run.flows) + len(run.waiting) >= until[0] or len(run.states) >= until[1]):
            return None                 # this start page's share is used: its stack is set aside, not cut
        if len(run.flows) - flows_before + len(run.waiting) >= max_flows:
            # Silent truncation, until Aug 2026: this used to just
            # `break`, abandoning every remaining stack frame with no
            # record anywhere -- no blocked flow, no skipped
            # candidate, no checkpoint. A run that stopped here looked
            # byte-for-byte like a run that finished naturally.
            # Found while measuring depth budgets: raising max_depth
            # past 14 changed nothing on saucedemo, because max_flows
            # (not depth) had silently become the binding constraint
            # and nothing said so. Same fix as max_depth truncation
            # above -- a checkpoint (not a flow, since the abandoned
            # frames aren't paths anyone walked) naming exactly how
            # much was left unexplored.
            unexplored_states = len(stack)
            unexplored_actions = sum(len(f.order) - f.pos for f in stack)
            for f in stack:                          # named, so what was never pressed can say which limit
                for i in f.order[f.pos:]:
                    c = run.states[f.fp].candidates[i]
                    run.skipped_candidates.append(_skip(c, f.fp, MAX_FLOWS_SKIP, allow_mutating))
            run.checkpoints.append(Checkpoint(
                kind="blocked", flow_id=None, state_fp=None,
                message=f"{MAX_FLOWS_STOP} ({max_flows}) reached"
                        + (f" for persona '{persona_name}'" if show_persona_suffix else ""),
                detail=f"{unexplored_states} state(s) were still queued for exploration, with "
                       f"{unexplored_actions} candidate action(s) never tried. Raise max_flows to "
                       f"continue past this point -- the flows reported here are a prefix of what "
                       f"this config would eventually find, not the complete picture.",
            ))
            record_waiting("the max_flows limit was reached")
            break
        frame = stack[-1]
        node = run.states[frame.fp]

        too_deep = (_depth(frame.path) >= max_depth
                    or len(_steps(frame.path)) >= config.get("limits", {}).get("max_wizard_steps", wizard.MAX_STEPS))
        finished = frame.pos >= len(frame.order) and not frame.pairs
        if finished and not frame.path and run.waiting:
            enter(*run.waiting.pop(0))
            continue
        if finished or too_deep or frame.excursion_depth >= excursion_max_depth:
            if not finished:                          # cut by a limit: another page may still walk the dialog whole
                for key in frame.dialogs:
                    run.walked_dialogs.pop(key, None)
            # Two genuinely different situations used to collapse into
            # one -- "ran out of things to try" (frame.pos exhausted,
            # a real dead end) and "there were more candidates, but
            # max_depth was hit before trying them" (budget, not a
            # dead end) produced the exact same flow status and the
            # exact same generic "New normalized action sequence"
            # reason, with nothing anywhere recording which one
            # happened. A user had no way to tell "this flow is
            # complete" from "this flow was cut short and might have
            # continued" -- found by a user asking exactly that
            # question about a real run. depth_truncated distinguishes
            # them the same way max_states truncation already does
            # below: forced BLOCKED status, an explicit "Truncated"
            # reason, and the untried candidates recorded in
            # skipped_candidates so the report's Safety register shows
            # precisely what was never even attempted, not just that
            # something was.
            depth_truncated = too_deep and frame.pos < len(frame.order)
            # Same distinction, for the SEPARATE excursion-depth budget
            # (see StateNode.external_domain/_order_for's own docstring)
            # -- checked only once depth_truncated already didn't fire,
            # since a frame can't be truncated for two different reasons
            # in the same visit.
            excursion_capped = (not depth_truncated and frame.excursion_depth >= excursion_max_depth
                                 and frame.pos < len(frame.order))
            if frame.path:
                if depth_truncated:
                    remaining = frame.order[frame.pos:]
                    run.depth_controls[frame.fp] = list(remaining)      # the second pass may reach them another way
                    for i in remaining:
                        c = node.candidates[i]
                        run.skipped_candidates.append(_skip(c, frame.fp, "max_depth limit reached", allow_mutating))
                    steps = len(_steps(frame.path))
                    limit = (f"the questionnaire was walked for {steps} steps, the limit of one (max_wizard_steps),"
                             if steps >= config.get("limits", {}).get("max_wizard_steps", wizard.MAX_STEPS)
                             else "max_depth limit reached")
                    emit_flow(frame.path, frame.fp, forced_status=FlowStatus.BLOCKED,
                              extra_reason=f"Truncated: {limit} with "
                                           f"{len(remaining)} further action(s) available from here, "
                                           f"never tried",
                              resumable=True)
                elif excursion_capped:
                    remaining = frame.order[frame.pos:]
                    for i in remaining:
                        c = node.candidates[i]
                        run.skipped_candidates.append(_skip(
                            c, frame.fp, f"excursion depth limit reached (excursion_max_depth={excursion_max_depth})",
                            allow_mutating))
                    emit_flow(frame.path, frame.fp, forced_status=FlowStatus.BLOCKED,
                              extra_reason=f"Truncated: excursion depth limit reached "
                                           f"({frame.excursion_depth} consecutive step(s) outside "
                                           f"allowed_domains) with {len(remaining)} further action(s) "
                                           f"available from here, never tried",
                              resumable=True)
                elif not frame.any_followed and (frame.any_risk_skipped or frame.any_repeat_skipped
                                                  or frame.any_excursion_capped or frame.any_no_credentials):
                    # Same "name what actually happened" discipline as
                    # depth/max_flows truncation above -- a dead end
                    # reached only because policy withheld every
                    # remaining action reads identically to a genuine
                    # dead end unless the reason is spelled out, and
                    # the withholding reasons are independent enough
                    # that a frame can hit more than one at once.
                    withheld_by = []
                    if frame.any_risk_skipped:
                        withheld_by.append("risk policy (destructive, or mutating with allow_mutating=false)")
                    if frame.any_no_credentials:
                        withheld_by.append(f"{personas_module.NO_CREDENTIALS} (a sign-in form is not filled with "
                                           f"made-up values)")
                    if frame.any_repeat_skipped:
                        withheld_by.append(f"the action-repeat cap (max_action_repeat={max_action_repeat})")
                    if frame.any_excursion_capped:
                        withheld_by.append("excursion scope (see Safety register for which domain/candidates)")
                    emit_flow(frame.path, frame.fp, forced_status=FlowStatus.BLOCKED,
                              extra_reason="Dead end: remaining actions were withheld by "
                                           + " and ".join(withheld_by),
                              resumable=True)
                else:
                    emit_flow(frame.path, frame.fp)
            stack.pop()
            continue

        choice_idx = None
        if frame.pos < len(frame.order):
            cand_idx = frame.order[frame.pos]
            frame.pos += 1
        else:
            choice_idx, cand_idx = frame.pairs.pop(0)
        candidate = node.candidates[cand_idx]

        if (not allow_mutating and choice_proof.may_be_tile(candidate)
                and choice_proof.behaves_as_choice(browser, config, run, frame.path, frame.fp, candidate, credentials)):
            candidate.risk, candidate.risk_reason = Risk.SAFE, ""     # a value of a group: its word acts on nothing
        withheld = _withheld_by_safety(candidate, allow_mutating)
        if withheld and _steps(frame.path) and "that a script sends" in candidate.risk_reason:
            _note_stopped_wizard(run, frame.fp, describe_action(json.loads(candidate.selector), None),
                                 len(_steps(frame.path)))
        if withheld:
            frame.any_risk_skipped = True
            run.skipped_candidates.append({
                "state_fp": frame.fp, "label": describe_action(json.loads(candidate.selector), None),
                "reason": withheld[0], "risk": withheld[1],
            })
            continue

        # Repeat-action cap: how many times has THIS normalized action
        # already been performed earlier in this same path (not
        # per-state -- across the whole walk from root)? Targets the
        # actual combinatorial-growth case directly: repeatedly
        # clicking "add-to-cart-*" on different products all
        # normalize to the same signature (known_prefixes in
        # fingerprint.py), and each one opens a genuinely new state
        # (the cart's own candidate list includes the item), so
        # nothing else already caps this growth at its source --
        # max_depth only bounds it indirectly, by being high enough
        # to *tolerate* the blow-up before reaching anything past
        # it. is_choice actions (select/radio/checkbox) are
        # unaffected in practice: their norm_signature is kept
        # maximally distinct per option specifically so it's never
        # generalized (see fingerprint.py's "choice-" early return),
        # so the same one only ever repeats if a path genuinely
        # revisits the identical option, which this cap correctly
        # still allows twice before withholding.
        repeat_count = sum(1 for t in frame.path                # "Next" that leads to a new step each time repeats nothing
                           if t.action_norm_signature == candidate.norm_signature and not getattr(t, "wizard", False))
        if repeat_count >= max_action_repeat:
            frame.any_repeat_skipped = True
            run.skipped_candidates.append({
                "state_fp": frame.fp, "label": describe_action(json.loads(candidate.selector), None),
                "reason": f"action-repeat cap reached ({repeat_count}x '{candidate.norm_signature}' "
                          f"already performed earlier in this path)",
                "risk": candidate.risk.value,
            })
            continue

        el_meta = json.loads(candidate.selector)
        trial = Transition(from_fp=frame.fp, to_fp=None, action_label=describe_action(el_meta, None),
                            action_norm_signature=candidate.norm_signature, risk=candidate.risk,
                            risk_reason=candidate.risk_reason, replay_meta=candidate.selector,
                            place=_only_place(candidate), is_choice=candidate.is_choice,
                            anchor_target_missing=candidate.anchor_target_missing)
        lead = []                                   # the value chosen first, when this is one of a wizard's passes
        if choice_idx is not None:
            chosen = node.candidates[choice_idx]
            if _withheld_by_safety(chosen, allow_mutating):
                continue
            meta = json.loads(chosen.selector)
            lead = [Transition(from_fp=frame.fp, to_fp=frame.fp, action_label=describe_action(meta, None),
                               action_norm_signature=chosen.norm_signature, risk=chosen.risk,
                               risk_reason=chosen.risk_reason, replay_meta=chosen.selector, outcome="revisit",
                               place=_only_place(chosen), is_choice=True, before_forward=True)]
        def not_pressed(why: str) -> None:
            entry = {"state_fp": frame.fp, "label": trial.action_label, "reason": why, "risk": candidate.risk.value}
            if entry not in run.skipped_candidates:
                run.skipped_candidates.append(entry)

        def broken(steps):
            return next((s for s in steps
                         if run.step_failures.get((s.from_fp, s.action_norm_signature), 0) >= STEP_FAILURES), None)

        alike = _alike(frame.fp, el_meta)
        if alike and run.alike_failures.get(alike, 0) >= STEP_FAILURES:
            not_pressed(f"{STEP_FAILURES} controls like this one failed on this page")
            continue
        if el_meta.get("opensForm") and any(s.form_fields and s.from_fp in run.states
                                            and _page_of(run.states[s.from_fp].url_pattern) == _page_of(node.url_pattern)
                                            for s in frame.path):
            not_pressed("mutating action withheld (allow_mutating=false): a field of its form was filled on the way")
            continue
        arrive_at, way = None, frame.path
        if broken(frame.path):
            # another recorded way to this page, if one arrives at the same state
            others = [r for r in _shorter_routes(run, persona_name, frame.fp, max_depth + 1, limit=10) if not broken(r)]
            if not others:
                not_pressed(f"the way to this page failed {STEP_FAILURES} times at {broken(frame.path).action_label}")
                continue
            arrive_at, way = frame.fp, others[0]
        # A link of the frame is pressed once for the site and persona, and once more after each step that changed
        # data; one that leads to the page it stands on is not pressed. From a shorter way it is pressed again.
        once = None
        framed = _frame_control(candidate) if choice_idx is None else None
        href = (framed or {}).get("href") or ""
        if href and not _says_nothing(href):              # "#" and a script's address name no page: pressed each time
            address = urljoin(node.raw_url, href)
            once = (persona_name, candidate.norm_signature, address, _since(frame.path))
            if _same_address(address, node.raw_url) or run.frame_done.get(once, max_depth + 1) <= len(frame.path):
                entry = {"state_fp": frame.fp, "label": trial.action_label}
                if entry not in run.menu_seen:
                    run.menu_seen.append(entry)
                continue
        if el_meta.get("released") and candidate.norm_signature in run.tried_to_send:
            not_pressed("tried to send when it was pressed: not pressed again")
            continue
        away = run.left_by.get((persona_name, candidate.norm_signature, trial.action_label))
        if away:
            not_pressed(f"it leads to {run.masked(away)}: pressed once, not again")
            continue
        gaps: list = []
        failed_before = len(run.failed_steps)
        try:
            result = _run_path(browser, config, way + lead + [trial], run, credentials, open_page=open_page,
                               no_credentials=gaps, arrive_at=arrive_at)
        except (progress.Stopped, BrowserClosed):
            record_waiting("the run ended")
            raise
        if isinstance(result, _Elsewhere):
            not_pressed("another way to this page arrived at a different page state")
            continue
        if arrive_at is not None:
            frame.path = way
        if result is None and len(run.failed_steps) > failed_before:
            failed = run.failed_steps[-1]
            full = way + lead + [trial]
            if len(failed["path"]) < len(full):               # an earlier step: this control was never pressed
                step = full[len(failed["path"]) - 1]
                key = (step.from_fp, step.action_norm_signature)
                run.step_failures[key] = run.step_failures.get(key, 0) + 1
                not_pressed(f"the way to this page failed at {failed['label']}")
                continue
            if alike:
                run.alike_failures[alike] = run.alike_failures.get(alike, 0) + 1
        if gaps:
            frame.any_no_credentials = True
            entry = {"state_fp": frame.fp, "label": trial.action_label, "reason": personas_module.NO_CREDENTIALS,
                     "risk": candidate.risk.value}
            if entry not in run.skipped_candidates:
                run.skipped_candidates.append(entry)
            continue
        run.tried_signatures.add(candidate.norm_signature)
        if result is not None and result.left:
            run.left_by[(persona_name, candidate.norm_signature, trial.action_label)] = result.left
            _went_outside(trial, result, run)
            frame.any_followed = True
            emit_flow(frame.path + lead + [trial], end_fp=frame.fp, forced_status=FlowStatus.BLOCKED,
                      extra_reason=_leads_to(run, result.left))
            continue
        if result is not None and el_meta.get("released") and result.blocked_requests:
            run.tried_to_send.add(candidate.norm_signature)              # the guard stopped it
        if result is not None and once is not None:
            run.frame_done[once] = min(len(frame.path), run.frame_done.get(once, len(frame.path)))
        if result is not None and _anchor_changed_nothing(trial, result, node.raw_url):
            # No flow: it would only repeat the page's own. The click was made, and is listed in the report.
            run.anchor_clicks.append({"state_fp": frame.fp, "label": trial.action_label})
            revisit_history.add(candidate.norm_signature)        # as any click that showed nothing new
            continue
        if result is not None and _password_shown(trial, result, run.seen_facts.get(frame.fp, {}), node):
            run.password_reveals.append({"state_fp": frame.fp, "label": trial.action_label})
            continue
        frame.any_followed = True

        if result is None:
            # Found while building gap_analysis.py's action-pool
            # broadening (Aug 2026): trial.outcome was never set
            # here at all, silently staying at its dataclass
            # default "ok" -- meaning report.py's own `elif
            # t.outcome == "error":` rendering (a red step-error
            # note with the exception detail) was dead code, and
            # a flow's failed final step rendered identically to
            # a normal successful one. _run_path() always appends
            # exactly one Checkpoint right before returning None
            # (its only return-None path), so this is always the
            # matching detail, not a guess.
            trial.outcome = "error"
            trial.detail = run.checkpoints[-1].detail if run.checkpoints else ""
            emit_flow(frame.path + lead + [trial], end_fp=frame.fp, forced_status=FlowStatus.BLOCKED,
                      extra_reason=f"Terminated: action '{trial.action_label}' raised an error")
            continue

        new_fp, url_pat, raw_url, title = result.fp, result.url_pattern, result.raw_url, result.title
        new_candidates, new_unclassified, new_disabled = result.candidates, result.unclassified, result.disabled
        captcha_detected, external_domain = result.captcha_detected, result.external_domain
        _apply_result(trial, el_meta, result, run)
        new_path = frame.path + lead + [trial]
        if choice_idx is None and el_meta.get("afterChoices"):
            frame.pairs += _pairs_after(node, frame.order, cand_idx, trial.wizard and new_fp not in run.states,
                                        new_fp == frame.fp, candidate.risk)

        watch_locales = run.locale_watch
        if watch_locales is not None and watch_locales.primary:
            there = watch_locales.locale_of(raw_url)
            if there and there != watch_locales.primary:
                # A control the config does not name led into another locale: the crawl stays in the primary one, so
                # this is counted and not followed, and the operator is told to name it.
                watch_locales.leaked += 1
                trial.outcome, trial.detail = "blocked", ""
                emit_flow(new_path, end_fp=new_fp, forced_status=FlowStatus.BLOCKED,
                          extra_reason=f"Left the primary locale for {there}: not followed (name this control in "
                                       f"locales.switcher_labels)")
                continue

        if new_fp in run.states:
            # Learned live, for _order_for()'s benefit on every node
            # discovered from here on in this persona's pass: this
            # exact action, taken from this exact state, produced no
            # new information. Recorded by norm_signature (not tied
            # to this one state) because the same signature reaching
            # an already-known state once is real evidence it's
            # likely to again -- confirmed on real data before this
            # existed (add-to-cart/checkout/remove/cancel all showed
            # up as revisit-producers, not just UI-chrome toggles).
            if choice_idx is None:          # another value that leads where the first did says nothing of the button
                revisit_history.add(candidate.norm_signature)
            if captcha_detected:
                # Found live, not assumed: a DIFFERENT action path can
                # reach the SAME captcha state that some earlier branch
                # already discovered (e.g. a normal click lands on the
                # exact page a seed URL was ALSO seeded at) -- captcha_
                # detected here is _discover_state()'s own fresh re-check
                # for THIS replay, not a cached value, so it's just as
                # reliable as the first-discovery case above. Without
                # this, only the flow that happened to discover the
                # state FIRST got marked blocked; every later one reading
                # the exact same challenge page read as an ordinary,
                # unremarkable "unique"/"duplicate" flow instead.
                trial.outcome, trial.detail = "blocked", ""
                emit_flow(new_path, end_fp=new_fp, forced_status=FlowStatus.BLOCKED,
                          extra_reason=f"Blocked by a CAPTCHA/challenge page ({captcha_detected}) "
                                       f"-- never explored further")
            else:
                emit_flow(new_path, end_fp=new_fp)
            continue

        if captcha_detected:
            # A genuinely NEW state, but one behind a CAPTCHA/challenge
            # marker (see actions.py's discover_candidates docstring) --
            # recorded (unlike the max_states-truncation branch below,
            # this state IS worth keeping as evidence of exactly where
            # the crawl got challenged) but never explored further: there
            # is nothing legitimate to click on a challenge page, and
            # trying would risk interacting with the CAPTCHA widget
            # itself rather than the app under test. trial.outcome was
            # set to "ok"/"revisit" above -- overwritten here since
            # neither is accurate for what actually happened.
            trial.outcome, trial.detail = "blocked", ""
            run.states[new_fp] = StateNode(
                fingerprint=new_fp, url_pattern=url_pat, raw_url=raw_url, title=title,
                candidates=new_candidates, discovered_by_flow=next_flow_id[0],
                unclassified_interactive=new_unclassified, disabled_interactive=new_disabled,
                captcha_detected=captcha_detected, external_domain=external_domain,
            )
            emit_flow(new_path, end_fp=new_fp, forced_status=FlowStatus.BLOCKED,
                      extra_reason=f"Blocked by a CAPTCHA/challenge page ({captcha_detected}) "
                                   f"-- never explored further")
            continue

        if len(run.states) - states_before >= max_states:
            run.skipped_candidates.append({
                "state_fp": frame.fp, "label": trial.action_label,
                "reason": MAX_STATES_SKIP, "risk": candidate.risk.value,
            })
            emit_flow(new_path, end_fp=new_fp, forced_status=FlowStatus.BLOCKED,
                      extra_reason="Truncated: max_states limit reached before this state could be explored")
            continue

        new_node = StateNode(fingerprint=new_fp, url_pattern=url_pat, raw_url=raw_url,
                              title=title, candidates=new_candidates,
                              discovered_by_flow=next_flow_id[0],
                              unclassified_interactive=new_unclassified,
                              disabled_interactive=new_disabled,
                              external_domain=external_domain)
        run.states[new_fp] = new_node
        if stop_when is not None and stop_when(new_node):
            emit_flow(new_path, end_fp=new_fp)
            return new_fp
        dialog = _dialog_key(persona_name, trial, el_meta, run.seen_facts.get(frame.fp, {}), result.facts or {},
                             new_candidates)
        said = SAME_DIALOG
        if dialog is None and not href and choice_idx is None and _frame_control(candidate) is not None:
            said = SAME_OPENING                    # pressed on each page, walked once per set of controls it opens
            dialog = (persona_name, trial.action_norm_signature, _since(frame.path),
                      frozenset((c.norm_signature, c.label) for c in new_candidates))
        if dialog in run.walked_dialogs:
            flow = emit_flow(new_path, end_fp=new_fp, forced_status=FlowStatus.DUPLICATE, extra_reason=said)
            run.pending_same.append((flow, run.walked_dialogs[dialog], said))
            continue
        child = _Frame(fp=new_fp, path=new_path)
        child.closed = frame.closed | _tabs_beside(node, candidate)
        child.dialogs = frame.dialogs
        if dialog is not None:
            run.walked_dialogs[dialog] = trial                   # the paths through this step are what walks it
            child.dialogs += (dialog,)
        # Consecutive, not cumulative -- resets to 0 the moment a step
        # lands back in allowed_domains, so returning from a completed
        # integration resumes ordinary exploration with the ordinary
        # budget, exactly as if the excursion never happened.
        child.excursion_depth = frame.excursion_depth + 1 if external_domain else 0
        if frame.path or not new_candidates:
            enter(child, new_node, trial)
        else:                       # a start page: everything it offers is pressed before any of it is walked further
            run.waiting.append((child, new_node, trial))

    if stop_when is not None:
        # The stack drained (or a budget truncated it) without ever
        # finding a state stop_when accepted -- itself a real,
        # reportable finding for a handoff's "find" step (see this
        # function's own docstring), not silently identical to an
        # ordinary finished crawl.
        run.checkpoints.append(Checkpoint(
            kind="blocked", flow_id=None, state_fp=None,
            message="Search stopped without finding a matching state"
                    + (f" for persona '{persona_name}'" if show_persona_suffix else ""),
            detail=f"Explored {len(run.states) - states_before} new state(s) and "
                   f"{len(run.flows) - flows_before} flow(s) within budget; none matched.",
        ))
    return None


def _apply_payment_sandbox(config: dict) -> dict:
    """Merges `config["payment_sandbox"]` into the two EXISTING
    mechanisms that already do the actual work -- `excursion_domains`
    (approves following a real payment gateway off allowed_domains --
    see risk.classify()'s own docstring) and `credentials`
    (actions.py's `_synth_value()` field-name matching, already used
    for login fields) -- rather than inventing a third, parallel
    concept. Deliberately provider-agnostic: FlowScout has no built-in
    knowledge of Stripe, PayPal, or any other gateway's own test-mode
    conventions (a Stripe test card, a Braintree one, and a plain
    "Visa test card" number are all just field values an operator
    supplies, matched the same field-name-substring way a login
    username/password already is) -- this is a UI/config grouping for
    a specific task, not new matching logic.

    A no-op (returns `config` itself, unchanged) when `payment_sandbox`
    is absent or not enabled -- every existing config keeps working
    exactly as before this existed. Returns a NEW dict when enabled
    (config and its own "personas" list are never mutated in place) --
    callers elsewhere (the web UI's saved-config JSON, an in-memory
    config dict a caller still holds a reference to) are never
    surprised by a mutation they didn't ask for.

    Sandbox fields fill in ONLY behind whatever a persona's/the
    top-level credentials dict already defines -- an operator's own
    explicit login credential always wins a same-named collision
    (unlikely in practice, but an existing config should never be
    silently overridden by a newer, unrelated feature)."""
    sandbox = config.get("payment_sandbox")
    if not sandbox or not sandbox.get("enabled"):
        return config
    domains = sandbox.get("domains") or []
    fields = sandbox.get("fields") or {}
    if not domains:
        raise ValueError("payment_sandbox is enabled but has no domains -- nothing would ever be approved "
                          "to follow off allowed_domains")
    if not fields:
        raise ValueError("payment_sandbox is enabled but has no fields -- nothing would ever be filled "
                          "into the gateway's own form")

    merged_excursion = list(config.get("excursion_domains", []))
    for d in domains:
        if d not in merged_excursion:
            merged_excursion.append(d)

    new_config = {**config, "excursion_domains": merged_excursion}
    if config.get("personas"):
        new_config["personas"] = [
            {**p, "credentials": {**fields, **p.get("credentials", {})}}
            for p in config["personas"]
        ]
    else:
        new_config["credentials"] = {**fields, **config.get("credentials", {})}
    return new_config


def run_footprint_pass(run: RunResult, config: dict) -> None:
    """Post-crawl: ask the configured trace backend what each traced step
    touched (otel.read_footprints). Never fails a crawl: a bad config, an
    unreachable backend or a bug ends as an `otel_status` the report shows.
    A no-op without "otel_backend" -- then nothing about the run changes."""
    block = config.get("otel_backend")
    if not block:
        return
    try:
        backend = otel.backend_from_config(block)
        run.otel_status = otel.read_footprints(run, backend)
    except otel.OtelBackendError as exc:
        run.otel_status = f"unavailable: {exc}"
    except Exception as exc:                       # same rule as the semantic-dedup pass
        run.otel_status = f"error: {type(exc).__name__}"


class StartPageNotLoaded(Exception):
    """Nothing was crawled because the start page did not load. No run comes of it."""


class StartElsewhere(StartPageNotLoaded):
    """The start page sent the browser to a site nobody named. Nothing is crawled: every page would read as external."""


def _entry(url: str) -> str:
    """The `allowed_domains` entry for this address: its host, with the port only when it is not the usual one."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    usual = {"http": 80, "https": 443}.get(parts.scheme)
    return f"{host}:{parts.port}" if host and parts.port not in (None, usual) else host


def _completed(config: dict) -> dict:
    """The config as the run uses and records it: the start page's own host is always allowed, and a config that says
    nothing about limits or other addresses has none. Called once, before anything reads them. `config`: a copy of the
    caller's (redaction.resolve_env), so neither the caller's nor the saved file is changed."""
    config.setdefault("limits", {})
    allowed = config["allowed_domains"] = list(config.get("allowed_domains") or [])
    start = config.get("start_url") or ""
    if urlsplit(start).hostname and not domain_allowed(current_domain(start), allowed):
        allowed.append(_entry(start))
    return config


def _check_where_the_start_page_is(page, config: dict, run: RunResult) -> None:
    """After the first load of the start page. A redirect between a host and its "www." form allows both; to any other
    host that was not named, the run ends here."""
    landed = urlsplit(page.url)
    if landed.scheme not in ("http", "https") or domain_allowed(landed.netloc, config["allowed_domains"]):
        return
    if any(fnmatch(landed.netloc, pattern) for pattern in config.get("excursion_domains") or []):
        return
    if _entry(page.url).removeprefix("www.") == _entry(config["start_url"]).removeprefix("www."):
        config["allowed_domains"].append(_entry(page.url))          # the same list the run records
        return
    raise StartElsewhere(f"The address opens another site: {run.masked(landed.netloc.rpartition('@')[2])}. If it is "
                         "yours, add it under Other addresses it may visit")


def _note_mutating(run: RunResult) -> None:
    """Said before the first click, and kept with the run."""
    run.mutating = record_mutating(run.config)
    print(f"[flowscout] steps that change data: {mutating_text(**run.mutating)}", file=sys.stderr)


def _after_walk(run: RunResult, config: dict, what: str) -> None:
    """Semantic dedup and the footprint pass. Neither is run for a run that was stopped: the operator asked for
    it to end, and both can take long."""
    if run.run_status == progress.STOPPED:
        run.semantic_dedup_status = "skipped: the run was stopped"
        return
    progress.stage(progress.COMPARING, run)
    sem_cfg = config.get("semantic_dedup", {})
    if sem_cfg.get("enabled", True):
        try:
            apply_semantic_dedup(run, threshold=sem_cfg.get("threshold", DEFAULT_THRESHOLD))
        except Exception as exc:  # never let a dedup-pass bug take down a completed run
            run.semantic_dedup_status = f"error: {exc}"
    else:
        run.semantic_dedup_status = "skipped: disabled in config"
    run_footprint_pass(run, config)


def crawl(config: dict) -> RunResult:
    urlscrub.configure(config)             # a bad "query_allow" stops the run here; the allow-list of query keys
    _choice_sampling_options(config)       # a bad setting stops the run before any browser starts
    cluster_options(config)
    api_wait_ms_from(config)
    stable_quiet_ms_from(config)
    second_pass = second_pass_from(config)
    parse_allow(config)                    # a network_guard entry that names too much stops the run here
    locale_watch = locales_module.Locales.from_config(config)        # a bad "locales" stops the run before any browser
    embeddings.warn_without_key(config)             # on without a key: said now, not after the crawl
    config, env_refs = redaction.resolve_env(config)
    config = _completed(config)
    personas_module.check(config)                          # before the sandbox's card fields are added to anyone
    config = _apply_payment_sandbox(config)
    from playwright.sync_api import sync_playwright

    limits = config["limits"]
    max_depth = limits.get("max_depth", MAX_DEPTH)
    max_breadth = limits.get("max_breadth_per_state", MAX_BREADTH_PER_STATE)
    max_states = limits.get("max_states", MAX_STATES)
    max_flows = limits.get("max_flows", MAX_FLOWS)
    # Not a required key like the four above -- existing configs/*.json
    # written before this existed don't have it, and a plain limits[...]
    # index would KeyError every one of them the moment the CLI loaded
    # the file (unlike the web UI's config.setdefault(), the CLI passes
    # the JSON straight through). See ROADMAP.md "Parked -- smart limits":
    # the direct fix for the actual combinatorial-growth case (an N-item
    # cart is up to 2^N reachable states) -- a third add-to-cart click
    # within one DFS path teaches the crawler nothing a second one didn't
    # already show, so 2 is the default: enough to see "one item" and
    # "two items" behavior, not enough to keep multiplying.
    max_action_repeat = limits.get("max_action_repeat", MAX_ACTION_REPEAT)
    allow_mutating = allows_mutating(config)
    allowed_domains = config.get("allowed_domains", [])
    # Same default as _run_dfs's own read of this -- root/seed states are
    # never actually off-domain by construction (start_url and every
    # resolved seed_urls entry are already checked against
    # allowed_domains elsewhere), so this is a no-op safety net here,
    # not something expected to fire; kept for consistency rather than
    # assuming that invariant holds forever.
    excursion_max_breadth = config.get("excursion_max_breadth", EXCURSION_MAX_BREADTH)

    # Multiple personas (named credential sets) walk the same config
    # sequentially into ONE RunResult -- one report, one change-report,
    # one CI exit code. `credentials` (singular) is still accepted as
    # shorthand for a single persona named "default", so every config
    # written before this existed keeps working unchanged.
    #
    # Sequential, not parallel -- deliberately (see ROADMAP.md "Multi-
    # persona crawling"): personas can corrupt each other's results
    # through shared server-side state (one persona's "Reset App State"
    # mid-crawl would silently invalidate whatever another persona was
    # mid-flow doing at that moment), the same class of cross-run
    # non-determinism M5 already had to document for Site B -- just
    # within a single run instead of across two.
    #
    # max_states/max_flows apply *per persona*, not to the run as a
    # whole -- each persona gets the same budget config would give it as
    # a standalone crawl, rather than later personas silently starving
    # because earlier ones used up a shared cap. States a later persona
    # reaches that an earlier one already discovered (the state graph is
    # shared and reused across personas -- see below) don't count against
    # its budget at all, only genuinely new ones do.
    personas = personas_module.of(config)

    run = RunResult(project=config["project"], start_url=config["start_url"], config=config)
    _note_mutating(run)
    began = time.monotonic()
    timing.start(run)
    run.masker = redaction.from_config(config, env_refs)
    run.locale_watch = locale_watch
    run.embeddings = embeddings.record(config)
    run.start_unchecked = True
    run.started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    # Direct-URL seeding (see _resolve_seed_urls's own docstring) --
    # resolved once up front, before the browser even launches, same as
    # every other config-level decision (limits, personas) above.
    seed_urls = _resolve_seed_urls(config, allowed_domains, run)

    next_flow_id = [1]

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        run.browser_version = browser.version          # recorded with the build: the stack is not known later
        if locale_watch is not None:
            # Where the start page opens for a first-time visitor decides the primary locale (or the pin does).
            locales_module.probe(browser, config, run, locale_watch)
            run.locales = locale_watch.header()
        root_fp: str | None = None
        # Discovered once (by the first persona), reused by every later
        # one -- same reasoning as root_fp: a direct-nav transition
        # ignores `credentials` entirely (see actions.py's perform_action,
        # tag == "direct-nav"), so what a seed URL shows depends only on
        # the URL itself, never on which persona is walking, exactly like
        # the empty-path root state above.
        seed_fps: dict[str, tuple[str, str]] = {}  # url -> (fingerprint, captcha_detected)

        try:
            for persona in personas:
                persona_name = persona.get("name", "default")
                credentials = persona.get("credentials", {})

                # Fresh per persona, not shared: a structural-dedup match
                # against another persona's identical-looking action sequence
                # is NOT the same flow (see identity.py's flow_identity) --
                # what a persona is *allowed* to do getting there is exactly
                # the thing multi-persona crawling exists to tell apart.
                seq_to_flow_id: dict[tuple, int] = {}

                # Same "fresh per persona" reasoning as seq_to_flow_id above:
                # a norm_signature converging on an already-known state for
                # one persona doesn't mean it will for another -- personas can
                # legitimately reach different states from the same action
                # (that's the whole point of multi-persona crawling). See
                # _order_for()'s own docstring for what this is used for.
                revisit_history: set[str] = set()
                run.cut_controls.clear()
                run.depth_controls.clear()
                run.tried_signatures.clear()

                if root_fp is None:
                    # Only the very first persona actually visits start_url --
                    # an empty path never calls perform_action at all, so this
                    # state provably never depends on credentials and is safe
                    # (and cheaper) to reuse for every later persona rather
                    # than re-discovering it once per persona.
                    root = _run_path(browser, config, [], run, credentials)
                    if root is None:
                        # Nothing was crawled: an error, not a run with no pages.
                        failed = next((c for c in run.checkpoints
                                       if c.message.startswith("Could not load start_url")), None)
                        said = (failed.detail or "").splitlines()[0][:200] if failed else "it could not be read"
                        raise StartPageNotLoaded(f"the start page did not load: "
                                                 f"{run.masked(config['start_url'])}: {run.masked(said)}")
                    root_fp, root_url_pat, root_title = root.fp, root.url_pattern, root.title
                    root_candidates = root.candidates
                    root_unclassified, root_disabled = root.unclassified, root.disabled
                    root_captcha, root_external_domain = root.captcha_detected, root.external_domain
                    run.states[root_fp] = StateNode(
                        fingerprint=root_fp, url_pattern=root_url_pat, raw_url=config["start_url"],
                        title=root_title, candidates=root_candidates,
                        unclassified_interactive=root_unclassified, disabled_interactive=root_disabled,
                        captcha_detected=root_captcha, external_domain=root_external_domain,
                    )
                    if root_captcha:
                        # start_url itself is behind a CAPTCHA/challenge --
                        # there's no Transition/Flow to attach this to (an
                        # empty path never goes through emit_flow, same
                        # reasoning _path_to_state's own docstring gives for
                        # the root state), so this is a checkpoint, not a
                        # blocked flow. Nothing past here is explorable for
                        # ANY persona (root is shared across all of them), so
                        # stop the crawl entirely rather than let every
                        # persona separately "explore" a challenge page's own
                        # incidental candidates.
                        run.checkpoints.append(Checkpoint(
                            kind="blocked", flow_id=None, state_fp=root_fp,
                            message="start_url is itself behind a CAPTCHA/challenge page -- "
                                    "crawl stopped, nothing else is explorable",
                            detail=root_captcha,
                        ))
                        run.finished_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                        run.attach_fields()
                        _close_quietly(browser)
                        timing.finish(run, began)
                        return run

                root_node = run.states[root_fp]
                root_frame = _Frame(fp=root_fp)
                root_frame.order = _order_for(root_node, max_breadth, run, revisit_history, excursion_max_breadth)
                stack: list[_Frame] = [root_frame]
                seeded: list[tuple[str, _Frame]] = []

                # One additional root-like frame per seed URL -- each starts
                # its own full DFS exploration from wherever that URL lands,
                # exactly like root_frame does from start_url. Built fresh
                # per persona (a fresh Transition instance each time, not
                # shared/mutated across personas) since to_fp/response_status/
                # etc. get written onto it below and a later persona must not
                # see an earlier persona's own values there.
                for seed_url in seed_urls:
                    # "text" is just for a shorter, readable label (the path,
                    # not the whole absolute URL) -- perform_action's own
                    # direct-nav replay only ever reads "href".
                    seed_el_meta = {"tag": "direct-nav", "href": seed_url,
                                     "text": urlsplit(seed_url).path or seed_url}
                    seed_trial = Transition(
                        from_fp="", to_fp=None,
                        action_label=describe_action(seed_el_meta, None),
                        action_norm_signature=f"direct-nav:{normalize_url(seed_url)}",
                        risk=Risk.SAFE, risk_reason="operator-specified seed URL",
                        replay_meta=json.dumps(seed_el_meta),
                    )
                    if seed_url not in seed_fps:
                        seed_result = _run_path(browser, config, [seed_trial], run, credentials)
                        if seed_result is None:
                            # Already recorded as a checkpoint by _run_path
                            # itself (an error, not a warning) -- this seed
                            # URL just isn't explorable, nothing more to do.
                            continue
                        seed_fp, seed_url_pat, seed_title = seed_result.fp, seed_result.url_pattern, seed_result.title
                        seed_candidates = seed_result.candidates
                        seed_unclassified, seed_disabled = seed_result.unclassified, seed_result.disabled
                        seed_status, seed_dialog = seed_result.response_status, seed_result.dialog_message
                        seed_new_page, seed_validation = seed_result.opened_new_page, seed_result.validation_errors
                        seed_captcha, seed_external_domain = seed_result.captcha_detected, seed_result.external_domain
                        seed_trial.response_status = seed_status
                        _record_observations(seed_trial, seed_result)
                        seed_trial.dialog_message = seed_dialog
                        seed_trial.opened_new_page = seed_new_page
                        seed_trial.validation_errors = seed_validation
                        if seed_fp not in run.states:
                            run.states[seed_fp] = StateNode(
                                fingerprint=seed_fp, url_pattern=seed_url_pat, raw_url=seed_url,
                                title=seed_title, candidates=seed_candidates,
                                unclassified_interactive=seed_unclassified, disabled_interactive=seed_disabled,
                                captcha_detected=seed_captcha, external_domain=seed_external_domain,
                            )
                        # Cached as (fp, captcha) together, not just fp --
                        # otherwise a LATER persona reusing this seed_url
                        # would skip straight to pushing an ordinary frame
                        # for it, silently losing the captcha finding this
                        # first persona already made.
                        seed_fps[seed_url] = (seed_fp, seed_captcha)

                    seed_fp, seed_captcha = seed_fps[seed_url]
                    seed_trial.to_fp = seed_fp
                    seed_trial.captcha_detected = seed_captcha
                    if seed_captcha:
                        # Same reasoning as the main DFS loop's own captcha
                        # branch: a real Flow here (not just a checkpoint),
                        # since a seed URL's own arrival -- unlike root's --
                        # already has a non-empty path/action_label worth
                        # reporting as its own "Blocked" card. Built directly
                        # rather than through _run_dfs's own emit_flow closure
                        # (not in scope here) -- same pattern
                        # explore_combination() already uses for its own
                        # one-off Flow construction outside that closure.
                        seed_trial.outcome = "blocked"
                        run.flows.append(Flow(
                            id=next_flow_id[0], status=FlowStatus.BLOCKED, duplicate_of=None,
                            dedup_reason=f"Blocked by a CAPTCHA/challenge page ({seed_captcha}) "
                                         f"-- never explored further",
                            transitions=[seed_trial], end_state_fp=seed_fp, persona=persona_name,
                        ))
                        next_flow_id[0] += 1
                        continue
                    seed_node = run.states[seed_fp]
                    seed_frame = _Frame(fp=seed_fp, path=[seed_trial])
                    seed_frame.order = _order_for(seed_node, max_breadth, run, revisit_history, excursion_max_breadth)
                    seeded.append((seed_url, seed_frame))

                states_before = len(run.states)
                flows_before = len(run.flows)
                progress.counting_from(states_before)
                progress.stage(progress.WALKING)

                def walk(stack, until=None):
                    _run_dfs(browser, config, run, credentials, persona_name, stack, next_flow_id,
                             max_depth, max_breadth, max_states, max_flows, max_action_repeat, allow_mutating,
                             states_before, flows_before, len(personas) > 1,
                             seq_to_flow_id, revisit_history, until=until)

                if seeded:
                    _walk_by_sections(walk, run, root_frame, seeded, max_states, max_flows, states_before,
                                      flows_before)
                else:
                    walk(stack)
                if second_pass:
                    progress.stage(progress.SECOND_LOOK)
                    _second_pass(browser, config, run, credentials, persona_name, next_flow_id, seq_to_flow_id,
                                 max_depth, max_states, max_flows, max_action_repeat, allow_mutating,
                                 states_before, flows_before)
                _settle_same(run)                       # an identity is known once every path's status is
                _shorten(browser, config, run, credentials, persona_name)

        except progress.Stopped:
            run.run_status = progress.STOPPED
        except BrowserClosed as exc:
            run.run_status = str(exc)
        except StartPageNotLoaded:
            _close_quietly(browser)             # nothing is crawled: the error goes up
            raise
        except Exception:
            if browser.is_connected():
                raise
            run.run_status = _browser_lost_message(run, "exploring")
        if locale_watch is not None and locale_watch.primary:
            # The short check of the other locales (locales.py): its own result, not flows.
            try:
                if run.run_status == "complete":
                    progress.stage(progress.LANGUAGES)
                    locales_module.run_check(browser, config, run, locale_watch)
            except progress.Stopped:
                run.run_status = progress.STOPPED
            except Exception as exc:
                locale_watch.check = {"error": f"the locale check could not run: {str(exc).splitlines()[0][:160]}",
                                      "failures": 1, "pages": [], "skipped": [], "switcher": []}
        if locale_watch is not None:
            run.locales = locale_watch.header()
        try:
            _close_quietly(browser)
        except Exception:
            pass

    _settle_same(run)
    _after_walk(run, config, "crawl")
    run.sign_in_pages = personas_module.sign_in_pages(run)
    run.finished_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    run.attach_fields()
    timing.finish(run, began)
    return run


def resume_flow(run: RunResult, flow: Flow, limit_overrides: dict, credentials: dict,
                 run_semantic_dedup: bool = True) -> None:
    """Continue exploring from where one specific BLOCKED flow left off,
    instead of re-crawling the whole config from start_url. Mutates
    `run` in place -- new states/flows/checkpoints/skipped_candidates
    get appended, exactly as if the original DFS stack had kept going
    past this one flow's stopping point instead of stopping there.

    Only meaningful for `flow.resumable` flows -- see its own docstring
    for exactly which BLOCKED reasons qualify (max_depth truncation, or
    a dead end from risk-policy/repeat-cap withholding: both anchored to
    THIS flow's own path). max_states/max_flows truncation isn't tied to
    any one flow, so there's nothing here to resume for those -- the
    honest fix is a full re-crawl with a higher limit.

    `run_semantic_dedup` (Aug 2026): set False by resume_all_blocked_in_run's
    own batch loop -- semantic dedup re-embeds EVERY currently-unique
    flow from scratch on each call (see semantic_dedup.py, no caching
    across calls), so resuming 12 flows in a row with this left True
    would redundantly re-embed an ever-growing flow list up to 12 times
    in a row for one button click, wasting most of the free-tier
    embeddings quota on repeat work before ever reaching real analysis.
    Single-flow resume (the individual "Resume this flow" button) keeps
    the default True -- there's exactly one call there, nothing to
    batch up.

    `limit_overrides`: a partial `limits` dict (e.g. just
    `{"max_depth": 12}`) merged over the run's own original limits, plus
    an optional `"allow_mutating"` key (not nested under `limits` in the
    config schema -- see crawl() -- accepted the same way here, applied
    to a top-level override instead). Reuses the exact replay mechanism
    backtracking already relies on: `flow.transitions` already carries
    each step's `replay_meta`, and `run.states[flow.end_state_fp]` (from
    the original crawl) is reused as-is, not re-discovered -- the same
    "trust what's already known, don't re-earn it" reasoning
    `_run_path()`'s own replay-from-root already runs on for every DFS
    step, just anchored at a later point instead of the root."""
    embeddings.warn_without_key(run.config)
    if not flow.resumable:
        raise ValueError(f"flow #{flow.id} is not resumable (status={flow.status.value}: {flow.dedup_reason})")
    node = run.states.get(flow.end_state_fp)
    if node is None:
        raise ValueError(f"flow #{flow.id}'s end state is missing from this run's state graph")

    from playwright.sync_api import sync_playwright

    limits = {**run.config.get("limits", {}), **{k: v for k, v in limit_overrides.items() if k != "allow_mutating"}}
    max_depth = limits.get("max_depth", MAX_DEPTH)
    max_breadth = limits.get("max_breadth_per_state", MAX_BREADTH_PER_STATE)
    max_states = limits.get("max_states", MAX_STATES)
    max_flows = limits.get("max_flows", MAX_FLOWS)
    max_action_repeat = limits.get("max_action_repeat", MAX_ACTION_REPEAT)
    allow_mutating = limit_overrides.get("allow_mutating", allows_mutating(run.config))
    excursion_max_breadth = run.config.get("excursion_max_breadth", EXCURSION_MAX_BREADTH)

    # Local only -- run.config stays an honest record of how the
    # original crawl was actually configured; a resume's own
    # (potentially different) limits are never written back into it.
    config = {**run.config, "limits": limits, "allow_mutating": allow_mutating}

    next_flow_id = [max((f.id for f in run.flows), default=0) + 1]
    seq_to_flow_id: dict[tuple, int] = {}
    revisit_history: set[str] = set()

    flow_ids_before = {f.id for f in run.flows}

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            frame = _Frame(fp=flow.end_state_fp, path=list(flow.transitions))
            # Reconstructed, not assumed 0: the flow being resumed may
            # already have ended mid-excursion (truncated by the
            # ordinary max_depth, not excursion_max_depth, before this
            # feature existed to tell the two apart) -- counted from the
            # trailing run of off-domain states its own transitions
            # actually reached, using each StateNode's own recorded
            # external_domain rather than re-deriving it from scratch.
            for t in reversed(flow.transitions):
                st = run.states.get(t.to_fp)
                if st and st.external_domain:
                    frame.excursion_depth += 1
                else:
                    break
            frame.order = _order_for(node, max_breadth, run, revisit_history, excursion_max_breadth, allow_mutating)
            stack: list[_Frame] = [frame]

            states_before = len(run.states)
            flows_before = len(run.flows)

            _run_dfs(browser, config, run, credentials, flow.persona, stack, next_flow_id,
                     max_depth, max_breadth, max_states, max_flows, max_action_repeat, allow_mutating,
                     states_before, flows_before, False, seq_to_flow_id, revisit_history,
                     origin_note=f"Resumed from flow #{flow.id}")
            _settle_same(run)
        finally:
            _close_quietly(browser)

    # Reclassify the original blocked flow itself (Aug 2026), not just
    # append new ones alongside it -- asked directly after a live
    # report: a flow that's genuinely been continued past its own
    # truncation point staying marked BLOCKED forever, still counted in
    # "N blocked"/"Resume all" totals, read as if the resume had done
    # nothing even when it demonstrably had (see ROADMAP.md). Reuses
    # the EXISTING duplicate mechanism rather than inventing a new
    # status: a truncated 3-step prefix is genuinely redundant once a
    # fuller 5-step continuation exists, the same relationship
    # `_apply_state_convergence` already expresses for unrelated
    # reasons. `resumable=False` here is what actually drops it out of
    # future "N blocked"/"Resume all" counts (both read live off
    # run.flows, not a separate cached figure) -- only when THIS resume
    # produced at least one real result; a resume that itself
    # immediately re-blocked or errored leaves the original genuinely
    # still blocked, nothing to claim otherwise.
    new_flows = [f for f in run.flows if f.id not in flow_ids_before]
    if new_flows:
        best = max(new_flows, key=lambda f: len(f.transitions))
        ids_str = ", ".join(f"#{f.id}" for f in sorted(new_flows, key=lambda f: f.id))
        flow.status = FlowStatus.DUPLICATE
        flow.duplicate_of = best.id
        flow.resumable = False
        flow.dedup_reason = (
            f"Resumed and superseded: continuing further produced {len(new_flows)} new flow(s) "
            f"({ids_str}) -- this shorter, truncated path is redundant now that the fuller "
            f"exploration exists"
        )

    sem_cfg = run.config.get("semantic_dedup", {})
    if run_semantic_dedup and sem_cfg.get("enabled", True):
        try:
            apply_semantic_dedup(run, threshold=sem_cfg.get("threshold", DEFAULT_THRESHOLD))
        except Exception as exc:  # never let a dedup-pass bug take down an otherwise-successful resume
            run.semantic_dedup_status = f"error on resume: {exc}"


def _path_to_state(run: RunResult, state_fp: str) -> list[Transition]:
    """The sequence of already-walked transitions that reaches
    `state_fp`, derived from StateNode.discovered_by_flow rather than
    guessed or re-derived: the exact flow that first discovered this
    state necessarily has a transition landing on it somewhere along
    its OWN path (_run_dfs keeps extending the same path deeper before
    ever calling emit_flow() for it -- discovery and flow-emission are
    not the same moment), so truncating that flow's transitions at the
    first one whose to_fp matches is exact, not approximate.

    Empty list for the root state -- discovered_by_flow is None only
    for the very first state (see crawl()'s own root-discovery special
    case, which sets up StateNode directly and never goes through
    _run_dfs's normal `discovered_by_flow=next_flow_id[0]` assignment)."""
    node = run.states.get(state_fp)
    if node is None:
        raise ValueError(f"state {state_fp} not found in this run")
    if node.discovered_by_flow is None:
        return []
    flow = next((f for f in run.flows if f.id == node.discovered_by_flow), None)
    if flow is None:
        raise ValueError(f"state {state_fp}'s discovering flow (#{node.discovered_by_flow}) not found")
    for i, t in enumerate(flow.transitions):
        if t.to_fp == state_fp:
            return list(flow.transitions[:i + 1])
    raise ValueError(f"state {state_fp}'s own discovering flow (#{flow.id}) doesn't actually reach it "
                      f"-- this would be a data inconsistency, not a normal error")


def _apply_one_combination(browser, run: RunResult, config: dict, credentials: dict, persona_name: str,
                            path_to_state: list[Transition], state_fp: str, node: "StateNode",
                            candidate_indices: list[int], next_flow_id: list[int],
                            seq_to_flow_id: dict[tuple, int], revisit_history: set[str],
                            max_depth: int, max_breadth: int, max_states: int, max_flows: int,
                            max_action_repeat: int, allow_mutating: bool, excursion_max_breadth: int,
                            combo_note: str, origin_note: str) -> str:
    """The actual body of applying ONE candidate combination and
    continuing DFS from wherever it lands -- extracted from
    explore_combination() (Sep 2026) so explore_combinations_pairwise()
    can call this in a loop, inside ONE shared browser/Playwright
    session and with semantic dedup run ONCE at the very end, instead
    of paying the launch-a-browser-and-call-an-embeddings-API cost once
    per generated combination (a pairwise plan can easily be 10-20+
    combinations -- see combinatorics.py's own numbers -- and this
    project has already hit real embeddings rate limits from far fewer
    calls than that, see ROADMAP.md's Gemini batching entry).

    Returns a short outcome tag ('new' / 'revisit' / 'blocked') for the
    caller's own per-combination reporting -- explore_combination()
    itself doesn't need this (it reports via the run-level delta
    instead) but explore_combinations_pairwise() wants to say which
    combinations actually found something new, not just a final total.
    Every other behavior (safety checks, which state/flow gets
    recorded, when DFS continues) is byte-for-byte identical to what
    explore_combination() did inline before this was extracted."""
    combo_path = list(path_to_state)
    for idx in candidate_indices:
        if idx < 0 or idx >= len(node.candidates):
            raise ValueError(f"candidate index {idx} out of range for state {state_fp}")
        candidate = node.candidates[idx]
        if candidate.risk == Risk.DESTRUCTIVE:
            raise ValueError(f"candidate '{candidate.label}' is destructive -- never walked, "
                              f"in a combination or otherwise")
        if candidate.risk == Risk.MUTATING and not allow_mutating:
            raise ValueError(f"candidate '{candidate.label}' is mutating and allow_mutating is false")
        el_meta = json.loads(candidate.selector)
        trial = Transition(from_fp=state_fp, to_fp=None, action_label=describe_action(el_meta, None),
                            action_norm_signature=candidate.norm_signature, risk=candidate.risk,
                            risk_reason=candidate.risk_reason, replay_meta=candidate.selector,
                            place=_only_place(candidate), is_choice=candidate.is_choice,
                            anchor_target_missing=candidate.anchor_target_missing)
        combo_path.append(trial)

    result = _run_path(browser, config, combo_path, run, credentials)
    if result is None:
        raise RuntimeError("the combination failed to apply -- see this run's checkpoints for which step and why")
    new_fp, url_pat, raw_url, title = result.fp, result.url_pattern, result.raw_url, result.title
    new_candidates, fill_summary = result.candidates, result.fill_summary
    new_unclassified, new_disabled = result.unclassified, result.disabled
    choice_state, response_status = result.choice_state, result.response_status
    dialog_message, opened_new_page = result.dialog_message, result.opened_new_page
    validation_errors, captcha_detected = result.validation_errors, result.captcha_detected
    external_domain = result.external_domain

    last = combo_path[-1]
    label_fields = {**(fill_summary or {}), **(choice_state or {})}
    last.action_label = describe_action(json.loads(last.replay_meta),
                                        label_fields if label_fields or result.fields_kept else None, result.fields_kept)
    if fill_summary:
        last.form_fields = list(fill_summary.keys())
    last.made_up_fields = list(result.made_up or [])
    last.to_fp = new_fp
    last.response_status = response_status
    _record_observations(last, result)
    last.dialog_message = dialog_message
    last.opened_new_page = opened_new_page
    last.validation_errors = validation_errors
    last.captcha_detected = captcha_detected

    if new_fp in run.states and not captcha_detected:
        last.outcome = "revisit"
        _apply_verdict(last, result)
        flow = Flow(
            id=next_flow_id[0], status=FlowStatus.UNIQUE, duplicate_of=None,
            dedup_reason=f"{combo_note} -- reached an already-known state",
            transitions=combo_path, end_state_fp=new_fp, persona=persona_name,
            origin_note=origin_note,
        )
        run.flows.append(flow)
        return "revisit"

    if captcha_detected:
        last.outcome, last.detail = "blocked", ""
        if new_fp not in run.states:
            run.states[new_fp] = StateNode(
                fingerprint=new_fp, url_pattern=url_pat, raw_url=raw_url, title=title,
                candidates=new_candidates, discovered_by_flow=next_flow_id[0],
                unclassified_interactive=new_unclassified, disabled_interactive=new_disabled,
                captcha_detected=captcha_detected, external_domain=external_domain,
            )
        flow = Flow(
            id=next_flow_id[0], status=FlowStatus.BLOCKED, duplicate_of=None,
            dedup_reason=f"Blocked by a CAPTCHA/challenge page ({captcha_detected}) -- never explored further",
            transitions=combo_path, end_state_fp=new_fp, persona=persona_name,
            origin_note=origin_note,
        )
        run.flows.append(flow)
        next_flow_id[0] += 1
        return "blocked"

    last.outcome = "ok"
    _apply_verdict(last, result)
    new_node = StateNode(
        fingerprint=new_fp, url_pattern=url_pat, raw_url=raw_url, title=title,
        candidates=new_candidates, discovered_by_flow=next_flow_id[0],
        unclassified_interactive=new_unclassified, disabled_interactive=new_disabled,
        external_domain=external_domain,
    )
    run.states[new_fp] = new_node
    flow = Flow(
        id=next_flow_id[0], status=FlowStatus.UNIQUE, duplicate_of=None,
        dedup_reason=f"{combo_note} -- newly discovered state",
        transitions=combo_path, end_state_fp=new_fp, persona=persona_name,
        origin_note=origin_note,
    )
    run.flows.append(flow)
    next_flow_id[0] += 1

    frame = _Frame(fp=new_fp, path=combo_path)
    for t in reversed(combo_path):
        st = run.states.get(t.to_fp)
        if st and st.external_domain:
            frame.excursion_depth += 1
        else:
            break
    frame.order = _order_for(new_node, max_breadth, run, revisit_history, excursion_max_breadth, allow_mutating)
    stack: list[_Frame] = [frame]
    states_before = len(run.states) - 1
    flows_before = len(run.flows) - 1

    _run_dfs(browser, config, run, credentials, persona_name, stack, next_flow_id,
             max_depth, max_breadth, max_states, max_flows, max_action_repeat, allow_mutating,
             states_before, flows_before, False, seq_to_flow_id, revisit_history,
             origin_note=origin_note)
    _settle_same(run)
    return "new"


def explore_combination(run: RunResult, state_fp: str, candidate_indices: list[int],
                         limit_overrides: dict, credentials: dict, persona_name: str = "default") -> None:
    """Apply several is_choice candidates from ONE already-known state
    TOGETHER, in a single replay, then keep exploring normally from
    whatever that combination reaches. The direct answer to a real,
    verified limitation (see ROADMAP.md "Known limitation --
    conjunctive multi-parameter gating is invisible to DFS"): the
    crawler can only ever change one such candidate at a time on its
    own, because picking one that doesn't itself alter the visible
    candidate set reads as an ordinary "revisit" and _run_dfs's own
    main loop stops the branch right there (see its comment at
    `if new_fp in run.states:`). A page gated behind several
    parameters set TOGETHER is structurally invisible to autonomous
    exploration -- FlowScout doesn't guess the right combination (that
    would mean inventing an expected result, which this project
    deliberately never does), so this lets a human who already knows
    the right combination hand it over directly instead.

    Deliberately does NOT create a separate StateNode for "1 of N set",
    "2 of N set", etc. -- those intermediate states are exactly the
    ordinary revisits DFS already can't get past on its own (same
    fingerprint as before, no new candidates yet), so recording them
    would be noise, not signal. Only the FINAL combined state -- after
    every selected candidate has been applied, in order -- is
    discovered and recorded: the one piece of information a human
    actually wanted when they built this combination.

    `state_fp` must already be in run.states (from a prior crawl --
    this is deliberately NOT usable "cold" against a site that hasn't
    been crawled at all: `candidate_indices` resolve against that
    state's own already-discovered `node.candidates`, never
    user-authored CSS/locators FlowScout hasn't itself verified).
    `candidate_indices`: positions into `run.states[state_fp].candidates`,
    applied in the given order -- the caller's own choice of which
    control to set first/last is respected, the same way a real person
    filling in a form top-to-bottom would. Mutates `run` in place,
    exactly like resume_flow()."""
    embeddings.warn_without_key(run.config)
    node = run.states.get(state_fp)
    if node is None:
        raise ValueError(f"state {state_fp} not found in this run")
    if not candidate_indices:
        raise ValueError("at least one candidate must be selected")

    path_to_state = _path_to_state(run, state_fp)

    from playwright.sync_api import sync_playwright

    limits = {**run.config.get("limits", {}), **{k: v for k, v in limit_overrides.items() if k != "allow_mutating"}}
    max_depth = limits.get("max_depth", MAX_DEPTH)
    max_breadth = limits.get("max_breadth_per_state", MAX_BREADTH_PER_STATE)
    max_states = limits.get("max_states", MAX_STATES)
    max_flows = limits.get("max_flows", MAX_FLOWS)
    max_action_repeat = limits.get("max_action_repeat", MAX_ACTION_REPEAT)
    allow_mutating = limit_overrides.get("allow_mutating", allows_mutating(run.config))
    excursion_max_breadth = run.config.get("excursion_max_breadth", EXCURSION_MAX_BREADTH)

    # Local only -- run.config stays an honest record of how the
    # original crawl was actually configured, same reasoning as
    # resume_flow()'s own identical line.
    config = {**run.config, "limits": limits, "allow_mutating": allow_mutating}

    next_flow_id = [max((f.id for f in run.flows), default=0) + 1]
    # Fresh, not pre-populated from run.flows -- same convention
    # resume_flow() already uses for its own seq_to_flow_id/
    # revisit_history: a combination's own new branches are deduped
    # against each other, not against the entire pre-existing run.
    seq_to_flow_id: dict[tuple, int] = {}
    revisit_history: set[str] = set()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            _apply_one_combination(
                browser, run, config, credentials, persona_name, path_to_state, state_fp, node,
                candidate_indices, next_flow_id, seq_to_flow_id, revisit_history,
                max_depth, max_breadth, max_states, max_flows, max_action_repeat, allow_mutating,
                excursion_max_breadth, combo_note="Set via a user-specified parameter combination",
                origin_note="Continued after testing a parameter combination")
        finally:
            _close_quietly(browser)

    sem_cfg = run.config.get("semantic_dedup", {})
    if sem_cfg.get("enabled", True):
        try:
            apply_semantic_dedup(run, threshold=sem_cfg.get("threshold", DEFAULT_THRESHOLD))
        except Exception as exc:  # never let a dedup-pass bug take down an otherwise-successful combination
            run.semantic_dedup_status = f"error on combination: {exc}"


def explore_combinations_pairwise(run: RunResult, state_fp: str, limit_overrides: dict,
                                   credentials: dict, persona_name: str = "default") -> dict:
    """Automated answer to ROADMAP.md's "Known limitation -- conjunctive
    multi-parameter gating is invisible to DFS" entry, one level up from
    explore_combination(): instead of a human hand-picking ONE
    combination at a time, this finds EVERY distinct is_choice group at
    `state_fp` and generates a PAIRWISE covering set of combinations
    (see combinatorics.py's own docstring) -- covering every pair of
    values across every pair of groups at least once, catching the
    large majority of real conjunctive-gating bugs at roughly quadratic
    cost instead of the exponential cost a full cross-product would
    need. Not a new exploration mechanism -- every combination is
    applied via the exact same `_apply_one_combination()` body
    explore_combination() itself uses, just looped, inside one shared
    browser session with semantic dedup deferred to the very end
    (see `_apply_one_combination`'s own docstring for why that matters
    at this scale).

    `state_fp` must already be in run.states, same requirement as
    explore_combination() -- this never invents locators, only
    recombines candidates the crawl already discovered. Raises
    ValueError if the state has fewer than 2 distinct is_choice groups
    (nothing to combine) or if the parameter space is too large to
    cover pairwise at all (see combinatorics.py's own
    MAX_FULL_FACTORIAL guard).

    Returns a summary dict -- {"groups": [...], "group_sizes": [...],
    "full_factorial_size": int, "combinations_tried": int, "results":
    [{"candidate_indices": [...], "outcome": "new"|"revisit"|"blocked"}]}
    -- so a caller (the web API, a report) can show not just "done" but
    HOW MUCH was covered and what each specific combination actually
    found, not just a final aggregate."""
    embeddings.warn_without_key(run.config)
    node = run.states.get(state_fp)
    if node is None:
        raise ValueError(f"state {state_fp} not found in this run")

    groups: dict[str, list[int]] = {}
    for i, c in enumerate(node.candidates):
        if c.is_choice and c.choice_group:
            groups.setdefault(c.choice_group, []).append(i)
    if len(groups) < 2:
        raise ValueError(f"state {state_fp} has fewer than 2 distinct choice groups -- nothing to combine")

    # Stable order (sorted group names) so the SAME state always
    # produces the SAME combination plan across repeated calls --
    # matches generate_pairwise_combinations()'s own determinism, not
    # undermined by an unstable dict/set iteration order here.
    group_names = sorted(groups)
    group_indices = [groups[name] for name in group_names]
    group_sizes = [len(idxs) for idxs in group_indices]
    combos = generate_pairwise_combinations(group_sizes)
    real_combos = [
        [group_indices[g][offset] for g, offset in enumerate(combo)]
        for combo in combos
    ]
    full_factorial = 1
    for s in group_sizes:
        full_factorial *= s

    path_to_state = _path_to_state(run, state_fp)

    from playwright.sync_api import sync_playwright

    limits = {**run.config.get("limits", {}), **{k: v for k, v in limit_overrides.items() if k != "allow_mutating"}}
    max_depth = limits.get("max_depth", MAX_DEPTH)
    max_breadth = limits.get("max_breadth_per_state", MAX_BREADTH_PER_STATE)
    max_states = limits.get("max_states", MAX_STATES)
    max_flows = limits.get("max_flows", MAX_FLOWS)
    max_action_repeat = limits.get("max_action_repeat", MAX_ACTION_REPEAT)
    allow_mutating = limit_overrides.get("allow_mutating", allows_mutating(run.config))
    excursion_max_breadth = run.config.get("excursion_max_breadth", EXCURSION_MAX_BREADTH)
    config = {**run.config, "limits": limits, "allow_mutating": allow_mutating}

    next_flow_id = [max((f.id for f in run.flows), default=0) + 1]
    seq_to_flow_id: dict[tuple, int] = {}
    revisit_history: set[str] = set()

    results = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            for i, candidate_indices in enumerate(real_combos):
                try:
                    outcome = _apply_one_combination(
                        browser, run, config, credentials, persona_name, path_to_state, state_fp, node,
                        candidate_indices, next_flow_id, seq_to_flow_id, revisit_history,
                        max_depth, max_breadth, max_states, max_flows, max_action_repeat, allow_mutating,
                        excursion_max_breadth,
                        combo_note=f"Set via an automatic pairwise combination ({i + 1}/{len(real_combos)})",
                        origin_note="Continued after an automatic pairwise combination")
                except (ValueError, RuntimeError) as exc:
                    # A single generated combination failing (e.g. a
                    # candidate that's since become destructive/mutating-
                    # withheld, or a genuine replay error) shouldn't
                    # abandon the rest of the plan -- recorded per-combo,
                    # same "a partial failure doesn't read as a silent
                    # whole-batch no-op" discipline resume_all already
                    # established.
                    results.append({"candidate_indices": candidate_indices, "outcome": f"error: {exc}"})
                    continue
                results.append({"candidate_indices": candidate_indices, "outcome": outcome})
        finally:
            _close_quietly(browser)

    sem_cfg = run.config.get("semantic_dedup", {})
    if sem_cfg.get("enabled", True):
        try:
            apply_semantic_dedup(run, threshold=sem_cfg.get("threshold", DEFAULT_THRESHOLD))
        except Exception as exc:  # never let a dedup-pass bug take down an otherwise-successful pass
            run.semantic_dedup_status = f"error on pairwise combinations: {exc}"

    return {
        "groups": group_names, "group_sizes": group_sizes,
        "full_factorial_size": full_factorial, "combinations_tried": len(real_combos),
        "results": results,
    }


_PLACEHOLDER_RE = re.compile(r"\{(\w+)\}")


def _substitute(text: str, values: dict) -> str:
    """Replaces every `{name}` in `text` with `values[name]`
    (str-coerced). Raises `KeyError(name)` for a placeholder never
    captured by an earlier step -- run_handoff_scenario() turns this
    into a precise checkpoint naming exactly which one, rather than
    silently leaving the literal `{name}` in a URL/search target."""
    def repl(m):
        name = m.group(1)
        if name not in values:
            raise KeyError(name)
        return str(values[name])
    return _PLACEHOLDER_RE.sub(repl, text)


def _handoff_direct_step(browser, config: dict, credentials: dict, seed_url: str,
                          action_label: str | None, run: RunResult):
    """One handoff step's "seed_url" mode: a direct-nav to `seed_url`
    (the exact same mechanism crawl()'s own seed_urls uses), and, if
    `action_label` is given, finding a candidate matching it there
    (case-insensitive exact label match -- not a position, which would
    silently point at the wrong control if the page's layout ever
    shifts between runs) and replaying both steps together. Returns
    (result_tuple_from_run_path_or_None, path_so_far, error_or_None)."""
    seed_el_meta = {"tag": "direct-nav", "href": seed_url, "text": urlsplit(seed_url).path or seed_url}
    seed_trial = Transition(
        from_fp="", to_fp=None, action_label=describe_action(seed_el_meta, None),
        action_norm_signature=f"direct-nav:{normalize_url(seed_url)}",
        risk=Risk.SAFE, risk_reason="handoff step seed URL",
        replay_meta=json.dumps(seed_el_meta),
    )
    seed_result = _run_path(browser, config, [seed_trial], run, credentials)
    if seed_result is None:
        return None, [seed_trial], f"could not reach seed_url '{seed_url}'"
    seed_fp, seed_url_pat, seed_title = seed_result.fp, seed_result.url_pattern, seed_result.title
    seed_candidates = seed_result.candidates
    seed_unclassified, seed_disabled = seed_result.unclassified, seed_result.disabled
    seed_captcha, seed_external = seed_result.captcha_detected, seed_result.external_domain
    seed_trial.to_fp = seed_fp
    _record_observations(seed_trial, seed_result)
    if seed_fp not in run.states:
        run.states[seed_fp] = StateNode(
            fingerprint=seed_fp, url_pattern=seed_url_pat, raw_url=seed_url, title=seed_title,
            candidates=seed_candidates, unclassified_interactive=seed_unclassified,
            disabled_interactive=seed_disabled, captcha_detected=seed_captcha, external_domain=seed_external,
        )
    if not action_label:
        return seed_result, [seed_trial], None

    match = next((c for c in seed_candidates if c.label.strip().lower() == action_label.strip().lower()), None)
    if match is None:
        return None, [seed_trial], f"no candidate labeled '{action_label}' found at '{seed_url}'"
    el_meta = json.loads(match.selector)
    action_trial = Transition(
        from_fp=seed_fp, to_fp=None, action_label=describe_action(el_meta, None),
        action_norm_signature=match.norm_signature, risk=match.risk, risk_reason=match.risk_reason,
        replay_meta=match.selector, is_choice=match.is_choice,
    )
    full_path = [seed_trial, action_trial]
    result = _run_path(browser, config, full_path, run, credentials)
    if result is None:
        return None, full_path, f"action '{action_label}' failed"
    return result, full_path, None


def _handoff_find_step(browser, config: dict, credentials: dict, persona_name: str, search_from: str,
                        contains: str, action_label: str | None, run: RunResult, next_flow_id: list[int]):
    """One handoff step's "find" mode -- the answer to "how does the
    crawler know where in the admin's own menus a specific request
    lives": a bounded, genuinely autonomous DFS search (see _run_dfs's
    own `stop_when`) from `search_from`, as `persona_name`, for the
    first state whose url_pattern, title, or any candidate's own label
    contains `contains` (case-insensitive) -- never told the exact
    destination, the same way ordinary DFS never is. Everything
    explored along the way (successful or not) is recorded in `run`
    like any other exploration; exhausting the budget without finding
    anything is itself a real, reportable finding (this persona
    genuinely can't reach a state matching the target), not a tool
    failure -- see _run_dfs's own stop_when docstring.

    Returns (result_tuple_from_run_path_or_None, path_so_far,
    error_or_None), same shape as _handoff_direct_step."""
    seed_el_meta = {"tag": "direct-nav", "href": search_from, "text": urlsplit(search_from).path or search_from}
    seed_trial = Transition(
        from_fp="", to_fp=None, action_label=describe_action(seed_el_meta, None),
        action_norm_signature=f"direct-nav:{normalize_url(search_from)}",
        risk=Risk.SAFE, risk_reason="handoff find-step search root",
        replay_meta=json.dumps(seed_el_meta),
    )
    root_result = _run_path(browser, config, [seed_trial], run, credentials)
    if root_result is None:
        return None, [seed_trial], f"could not reach search_from '{search_from}'"
    root_fp, root_url_pat, root_title = root_result.fp, root_result.url_pattern, root_result.title
    root_candidates = root_result.candidates
    root_unclassified, root_disabled = root_result.unclassified, root_result.disabled
    root_captcha, root_external = root_result.captcha_detected, root_result.external_domain
    seed_trial.to_fp = root_fp
    _record_observations(seed_trial, root_result)
    if root_fp not in run.states:
        run.states[root_fp] = StateNode(
            fingerprint=root_fp, url_pattern=root_url_pat, raw_url=search_from, title=root_title,
            candidates=root_candidates, unclassified_interactive=root_unclassified,
            disabled_interactive=root_disabled, captcha_detected=root_captcha, external_domain=root_external,
        )
    root_node = run.states[root_fp]
    contains_lower = contains.lower()

    def self_matches(node: StateNode) -> bool:
        return contains_lower in (node.url_pattern + " " + node.title).lower()

    def matching_candidate(node: StateNode):
        return next((c for c in node.candidates if contains_lower in c.label.lower()), None)

    def matches(node: StateNode) -> bool:
        return self_matches(node) or matching_candidate(node) is not None

    if matches(root_node):
        found_fp, path_to_found = root_fp, [seed_trial]
    else:
        limits = config.get("limits", {})
        frame = _Frame(fp=root_fp, path=[seed_trial])
        frame.order = _order_for(root_node, limits.get("max_breadth_per_state", MAX_BREADTH_PER_STATE), run, set())
        stack = [frame]
        states_before = len(run.states) - 1
        flows_before = len(run.flows)
        found_fp = _run_dfs(
            browser, config, run, credentials, persona_name, stack, next_flow_id,
            limits.get("max_depth", MAX_DEPTH), limits.get("max_breadth_per_state", MAX_BREADTH_PER_STATE),
            limits.get("max_states", MAX_STATES), limits.get("max_flows", MAX_FLOWS),
            limits.get("max_action_repeat", MAX_ACTION_REPEAT), allows_mutating(config),
            states_before, flows_before, False, {}, set(),
            origin_note=f"Handoff: searching for a state matching '{contains}'",
            stop_when=matches,
        )
        if found_fp is None:
            return None, [seed_trial], f"no state found matching '{contains}' within budget"
        # discovered_by_flow is only ever unset for a TRUE crawl root
        # (empty path) -- see _path_to_state's own docstring. This
        # frame's own root is a seed, not that root, but it never goes
        # through emit_flow() either, so the same "empty path" special
        # case would silently misfire for it too if found_fp == root_fp.
        path_to_found = [seed_trial] if found_fp == root_fp else _path_to_state(run, found_fp)

    # "matches" allows a hit on a CANDIDATE's own label (e.g. a listing
    # page's "Review request #482" link) as well as the state's own
    # url/title -- found live: without following that link, "found" was
    # left pointing at the LISTING page, where the requested action_label
    # (e.g. "Approve") never actually lives; it's one hop further, on
    # whatever that specific link leads to. A self-match needs no extra
    # hop; a candidate-only match does.
    found_node = run.states[found_fp]
    if not self_matches(found_node):
        link = matching_candidate(found_node)
        if link is None:
            return None, path_to_found, f"matched '{contains}' but the link it came from is no longer present"
        el_meta = json.loads(link.selector)
        follow_trial = Transition(
            from_fp=found_fp, to_fp=None, action_label=describe_action(el_meta, None),
            action_norm_signature=link.norm_signature, risk=link.risk, risk_reason=link.risk_reason,
            replay_meta=link.selector, is_choice=link.is_choice,
        )
        follow_path = path_to_found + [follow_trial]
        follow_result = _run_path(browser, config, follow_path, run, credentials)
        if follow_result is None:
            return None, follow_path, f"found a link matching '{contains}' but following it failed"
        new_fp, new_url_pat = follow_result.fp, follow_result.url_pattern
        new_raw_url, new_title = follow_result.raw_url, follow_result.title
        new_candidates = follow_result.candidates
        new_unclassified, new_disabled = follow_result.unclassified, follow_result.disabled
        new_captcha, new_external = follow_result.captcha_detected, follow_result.external_domain
        follow_trial.to_fp = new_fp
        _record_observations(follow_trial, follow_result)
        if new_fp not in run.states:
            run.states[new_fp] = StateNode(
                fingerprint=new_fp, url_pattern=new_url_pat, raw_url=new_raw_url, title=new_title,
                candidates=new_candidates, unclassified_interactive=new_unclassified,
                disabled_interactive=new_disabled, captcha_detected=new_captcha, external_domain=new_external,
            )
        found_fp, path_to_found = new_fp, follow_path

    if not action_label:
        # Re-replay the found path once more to read a clean, current
        # result tuple for the caller's own capture/explore handling --
        # same reset+replay principle this whole crawler already
        # relies on for everything else, not a special case.
        result = _run_path(browser, config, path_to_found, run, credentials)
        return result, path_to_found, (None if result else "could not replay to the found state")

    node = run.states[found_fp]
    match = next((c for c in node.candidates if c.label.strip().lower() == action_label.strip().lower()), None)
    if match is None:
        return None, path_to_found, f"found a matching state but no candidate labeled '{action_label}' there"
    el_meta = json.loads(match.selector)
    action_trial = Transition(
        from_fp=found_fp, to_fp=None, action_label=describe_action(el_meta, None),
        action_norm_signature=match.norm_signature, risk=match.risk, risk_reason=match.risk_reason,
        replay_meta=match.selector, is_choice=match.is_choice,
    )
    full_path = path_to_found + [action_trial]
    result = _run_path(browser, config, full_path, run, credentials)
    if result is None:
        return None, full_path, f"action '{action_label}' failed"
    return result, full_path, None


def _record_handoff_step(t: Transition, result: "PathResult") -> None:
    meta = json.loads(t.replay_meta) if t.replay_meta else {}
    if result.fill_summary is not None:
        t.action_label = describe_action(meta, result.fill_summary, result.fields_kept)
        t.form_fields = list(result.fill_summary)
    t.made_up_fields = list(result.made_up or [])
    _apply_verdict(t, result)
    t.response_status = result.response_status
    t.validation_errors = result.validation_errors
    t.captcha_detected = result.captcha_detected
    t.dialog_message = result.dialog_message
    t.opened_new_page = result.opened_new_page


def run_handoff_scenario(config: dict) -> RunResult:
    """Executes a scripted, multi-actor scenario -- `config["handoff"]
    ["steps"]`, an ORDERED list of steps, each performed as a named
    persona (`config["personas"]`). Unlike crawl()'s own autonomous
    DFS, a handoff can never be discovered on its own: correlating
    "the request THIS run's employee persona just created" with "the
    one request an admin persona needs to approve" requires a human to
    say so explicitly -- the same reasoning explore_combination() is
    already built on.

    Each step is EITHER:
    - `"seed_url"` (a direct navigation, `{name}`-templated from an
      earlier step's own `capture`) -- for when the operator already
      knows exactly where this step needs to land, or
    - `"find": {"contains": ..., "search_from": ...}` -- a bounded,
      genuinely autonomous DFS search (see `_run_dfs`'s own
      `stop_when`) for a state whose URL/title/candidate labels
      contain the (also `{name}`-templated) target string, run AS the
      step's own persona from `search_from` (default:
      `config["start_url"]`). This is the answer to "how does the
      crawler know where in the admin's own menus to find this one
      specific request" -- it doesn't need to be told the URL, it
      searches for it the same way DFS already searches for anything
      else, just with an early-stop condition. A search that exhausts
      its budget without finding anything is recorded as its own
      checkpoint -- a real, reportable finding (this persona genuinely
      can't reach anything matching the target), not a tool failure.
      A match can land on the target's OWN url/title, or on a
      CANDIDATE's label sitting on some other state (e.g. a listing
      page's own "Review request #482" link) -- found live: the
      latter needs one more hop, automatically followed, since the
      requested `action` (e.g. "Approve") typically lives on whatever
      that link leads to, not on the listing page itself.

    Either way, an optional `"action"` names a candidate (by LABEL, not
    position -- an index would silently point at the wrong control if
    a page's layout shifts between runs) to click once that step's
    landing state is reached.

    `"storage_state"` on a step is either a literal value (a path/dict,
    exactly like the top-level config's own `storage_state`) or a
    `{name}` reference to an EARLIER step's own `"capture_session"` --
    the mechanism that lets a LATER step resume the exact live session
    an earlier step's persona was using, not just log back in as "the
    same persona" from a fresh, unauthenticated context. Necessary for
    e.g. "the user who just registered and submitted a request needs
    to come back, once approved, as THAT SAME (now-approved) account"
    -- a fresh login wouldn't be wrong exactly, but the whole point of
    a handoff is continuity of the SAME session across steps.

    `"capture": {"from": "url", "pattern": <regex>, "as": <name>}`
    extracts a value from the step's OWN resulting url_pattern via a
    regex capture group, for a LATER step's `seed_url`/`find.contains`
    to reference as `{name}`. Deliberately URL-only, not page text --
    a structural signal, not a fragile text-scrape.

    `"explore": true` hands off into a FULL, ordinary autonomous DFS
    crawl from this step's own landing state (the run's normal limits,
    same persona, same live session) -- the answer to "the approved
    user logs in and just keeps crawling normally", reusing `_run_dfs`
    exactly as `crawl()`'s own per-persona pass and
    `explore_combination()` already do, merging every state/flow it
    finds into this SAME `RunResult` (one report, one gap analysis for
    the whole scenario, not a separate result per step).

    KNOWN, DISCLOSED LIMITATION: nothing in this mechanism can read an
    email inbox. A real-world signup flow gated behind "click the link
    we emailed you" cannot be automated by this or any part of
    FlowScout -- there is no mail access, and inventing one is out of
    scope. A handoff scenario with an email-verification step in the
    middle will stall there (the following step's `seed_url`/`find`
    will simply fail to find what it's looking for, recorded honestly
    as a checkpoint) rather than silently skipping past it or
    fabricating a click that never really happened."""
    urlscrub.configure(config)
    _choice_sampling_options(config)       # refused before any browser starts
    parse_allow(config)
    cluster_options(config)
    embeddings.warn_without_key(config)
    config, env_refs = redaction.resolve_env(config)
    config = _completed(config)
    personas_module.check(config)                          # before the sandbox's card fields are added to anyone
    config = _apply_payment_sandbox(config)
    from playwright.sync_api import sync_playwright

    steps = config["handoff"]["steps"]
    if not steps:
        raise ValueError("handoff.steps must have at least one step")

    creds_by_persona = {p["name"]: p["credentials"] for p in personas_module.of(config)}

    run = RunResult(project=config["project"], start_url=config["start_url"], config=config)
    _note_mutating(run)
    run.start_unchecked = True
    run.masker = redaction.from_config(config, env_refs)
    run.embeddings = embeddings.record(config)
    run.started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    captured_values: dict[str, str] = {}
    captured_sessions: dict[str, dict] = {}
    next_flow_id = [1]
    # Why the scenario ended before its last step, for the exit code (cli.HANDOFF_EXIT): "" when it did not.
    # "error" until proven otherwise, so that a new way out of the loop cannot read as a finished scenario.
    run.handoff_stop = "error"
    where = "handoff"

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        run.browser_version = browser.version
        try:
            progress.stage(progress.WALKING)
            for i, step in enumerate(steps):
                where = f"handoff step {i + 1}/{len(steps)}"
                progress.look(run)
                persona_name = step.get("persona", "default")
                if persona_name not in creds_by_persona:
                    run.checkpoints.append(Checkpoint(
                        kind="error", flow_id=None, state_fp=None,
                        message=f"{where}: unknown persona '{persona_name}'",
                        detail=f"Known personas: {sorted(creds_by_persona)}",
                    ))
                    break
                credentials = creds_by_persona[persona_name]

                storage_state = None
                raw_storage_state = step.get("storage_state")
                if raw_storage_state:
                    m = _PLACEHOLDER_RE.fullmatch(raw_storage_state) if isinstance(raw_storage_state, str) else None
                    if m:
                        session_name = m.group(1)
                        if session_name not in captured_sessions:
                            run.checkpoints.append(Checkpoint(
                                kind="error", flow_id=None, state_fp=None,
                                message=f"{where}: no captured session named '{session_name}'",
                                detail=f"Captured so far: {sorted(captured_sessions)}",
                            ))
                            break
                        storage_state = captured_sessions[session_name]
                    else:
                        storage_state = raw_storage_state
                step_config = {**config, "storage_state": storage_state}

                result = None
                path: list[Transition] = []
                err = None
                try:
                    if "seed_url" in step:
                        seed_url = _substitute(step["seed_url"], captured_values)
                        result, path, err = _handoff_direct_step(
                            browser, step_config, credentials, seed_url, step.get("action"), run)
                    elif "find" in step:
                        find_cfg = step["find"]
                        contains = _substitute(find_cfg["contains"], captured_values)
                        search_from = _substitute(find_cfg.get("search_from", config["start_url"]), captured_values)
                        result, path, err = _handoff_find_step(
                            browser, step_config, credentials, persona_name, search_from, contains,
                            step.get("action"), run, next_flow_id)
                    else:
                        err = f"{where}: needs either 'seed_url' or 'find'"
                except KeyError as exc:
                    err = f"{where}: references {{{exc.args[0]}}}, never captured by an earlier step"

                if err:
                    run.checkpoints.append(Checkpoint(
                        kind="error", flow_id=None,
                        state_fp=next((t.to_fp for t in reversed(path) if t.to_fp), None),
                        message=f"{where} failed", detail=err,
                    ))
                    break

                fp, url_pat, raw_url, title = result.fp, result.url_pattern, result.raw_url, result.title
                candidates = result.candidates
                unclassified, disabled = result.unclassified, result.disabled
                captcha_detected, external_domain = result.captcha_detected, result.external_domain
                # The final step's calls (a handoff's own action step is
                # only ever the last of its replay). Never overwrites a
                # transition that already carries its own recording --
                # a re-replay of an already-recorded path isn't new data.
                if (path and path[-1].api_calls is None and path[-1].trace_ids is None
                        and (result.api_calls is not None or result.trace_ids is not None)):
                    _record_observations(path[-1], result)
                # The step the scenario itself asked for (no `to_fp`: it is not one the search had walked and
                # already described) carries what a crawl's step does, with field names only.
                if path and path[-1].to_fp is None:
                    _record_handoff_step(path[-1], result)
                if fp not in run.states:
                    run.states[fp] = StateNode(
                        fingerprint=fp, url_pattern=url_pat, raw_url=raw_url, title=title, candidates=candidates,
                        discovered_by_flow=next_flow_id[0], unclassified_interactive=unclassified,
                        disabled_interactive=disabled, captcha_detected=captcha_detected,
                        external_domain=external_domain,
                    )
                # Recorded as its own flow so the scenario's report
                # shows every step, not just whatever "explore" finds
                # afterward.
                run.flows.append(Flow(
                    id=next_flow_id[0], status=FlowStatus.UNIQUE, duplicate_of=None,
                    dedup_reason=f"{where}: {' -> '.join(t.action_label for t in path)}",
                    transitions=path, end_state_fp=fp, persona=persona_name,
                    origin_note="Multi-actor handoff scenario",
                ))
                next_flow_id[0] += 1

                if result.verdict:
                    run.checkpoints.append(Checkpoint(
                        kind="error", flow_id=next_flow_id[0] - 1, state_fp=fp,
                        message=f"{where}: the step did not happen ({result.verdict}); the scenario stops here",
                        detail=result.verdict_detail,
                    ))
                    run.handoff_stop = result.verdict
                    break

                capture_cfg = step.get("capture")
                if capture_cfg:
                    # Matched against raw_url (the real, un-normalized
                    # page.url), not url_pat -- normalize_url() collapses
                    # numeric/UUID path segments to "*" for stable state
                    # fingerprinting (see fingerprint.py), which would make
                    # a capture pattern like r"/requests/(\d+)/confirmation"
                    # structurally unable to ever match (found live: the
                    # digits are already gone by the time url_pat exists).
                    m = re.search(capture_cfg["pattern"], raw_url)
                    if not m:
                        run.checkpoints.append(Checkpoint(
                            kind="error", flow_id=None, state_fp=fp,
                            message=f"{where}: capture pattern didn't match the resulting URL",
                            detail=f"pattern={capture_cfg['pattern']!r} url={raw_url!r}",
                        ))
                        break
                    captured_values[capture_cfg["as"]] = m.group(1) if m.groups() else m.group(0)

                session_name = step.get("capture_session")
                if session_name:
                    # Needs a LIVE context -- the one _run_path used
                    # above already closed (fresh-context-per-path is
                    # this whole crawler's own architecture, see this
                    # file's top-of-file docstring), so this replays
                    # the step's OWN path once more in a fresh context
                    # to reach the same logged-in state and saves ITS
                    # storage_state, rather than threading a live
                    # context handle out of _run_path -- which would
                    # break the "every replay is independent, fresh,
                    # closed" invariant every other feature here relies
                    # on.
                    context = guarded_context(browser, config, run_guard_for(run, config), storage_state)
                    page = context.new_page()
                    try:
                        load_and_wait(page, config["start_url"], config, run=run)
                        for t in path:
                            perform_action(page, step_meta(t.replay_meta, t.place, config), credentials,
                                            timeout_ms=config.get("limits", {}).get("action_timeout_ms", ACTION_TIMEOUT_MS),
                                            waits=Waits(config, run))
                        captured_sessions[session_name] = context.storage_state()
                    except Exception as exc:
                        run.checkpoints.append(Checkpoint(
                            kind="error", flow_id=None, state_fp=fp,
                            message=f"{where}: could not capture session '{session_name}'",
                            detail=str(exc)[:1200],
                        ))
                        context.close()
                        break
                    context.close()

                if step.get("explore"):
                    limits = config.get("limits", {})
                    max_depth = limits.get("max_depth", MAX_DEPTH)
                    max_breadth = limits.get("max_breadth_per_state", MAX_BREADTH_PER_STATE)
                    max_states = limits.get("max_states", MAX_STATES)
                    max_flows = limits.get("max_flows", MAX_FLOWS)
                    max_action_repeat = limits.get("max_action_repeat", MAX_ACTION_REPEAT)
                    allow_mutating = allows_mutating(config)
                    node = run.states[fp]
                    frame = _Frame(fp=fp, path=path)
                    frame.order = _order_for(node, max_breadth, run, set())
                    stack = [frame]
                    states_before = len(run.states) - 1
                    flows_before = len(run.flows)
                    _run_dfs(browser, step_config, run, credentials, persona_name, stack, next_flow_id,
                             max_depth, max_breadth, max_states, max_flows, max_action_repeat, allow_mutating,
                             states_before, flows_before, False, {}, set(),
                             origin_note=f"{where}: continued exploring after the handoff")
            else:
                run.handoff_stop = ""
        except progress.Stopped:
            run.run_status = progress.STOPPED
            run.handoff_stop = progress.STOPPED
        except StartElsewhere:
            raise                                   # not a step that failed: nothing to report on
        except BrowserClosed as exc:
            run.run_status = str(exc)
        except Exception as exc:
            if browser.is_connected():
                run.checkpoints.append(Checkpoint(
                    kind="error", flow_id=None, state_fp=None, message=f"{where} failed",
                    detail=f"{type(exc).__name__}: {str(exc)[:1200]}",
                ))
            else:
                run.run_status = _browser_lost_message(run, "running a handoff step")
        finally:
            try:
                _close_quietly(browser)
            except Exception:
                pass

    _after_walk(run, config, "scenario")
    _settle_same(run)
    run.sign_in_pages = personas_module.sign_in_pages(run)
    run.finished_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    run.attach_fields()
    return run
