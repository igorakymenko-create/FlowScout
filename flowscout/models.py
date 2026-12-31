"""Core data model for a FlowScout crawl run.

Deliberately plain dataclasses (no ORM) -- the run's full result is
serialized to a single flows.json at the end, which is the source of
truth consumed by report.py.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from enum import Enum
from typing import Optional

from . import redaction, urlscrub


class Risk(str, Enum):
    SAFE = "safe"
    MUTATING = "mutating"
    DESTRUCTIVE = "destructive"


class FlowStatus(str, Enum):
    UNIQUE = "unique"
    DUPLICATE = "duplicate"
    BLOCKED = "blocked"


@dataclass
class ElementCandidate:
    """A clickable candidate discovered on a state (link/button/submit)."""

    signature: str          # stable id used for dedup/visited-tracking, e.g. data-test attr or role+name
    norm_signature: str     # signature with data-specific tokens generalized (structural dedup key)
    label: str              # human readable text used in reports
    selector: str            # playwright selector to (re-)locate this element
    risk: Risk
    risk_reason: str = ""
    # "markup" (matched the a/button/[role=button] selector) or "handler"
    # (a div-as-button style element promoted after CDP confirmed a real
    # click listener on it -- see actions.py's coverage-delta rewrite,
    # Aug 2026). Purely informational, but worth knowing which candidates
    # came from the newer, less-tested detection path.
    discovered_via: str = "markup"
    # True for an action that picks one of several mutually-exclusive
    # alternatives (a <select> option, a wizard "choice card") --
    # deliberately independent of `risk`: picking a sort order or a
    # plan type has no state-changing consequence worth gating behind
    # allow_mutating, but which alternative was picked is exactly the
    # kind of thing that should keep two flows distinct instead of
    # collapsing into one (see identity.py's mutating_signature_set,
    # which this feeds alongside risk == MUTATING).
    is_choice: bool = False
    # Inside a `data_regions` selector of the config (regions.py): not part of the state's fingerprint, explored last.
    in_data_region: bool = False
    # True when this candidate's href is a fragment-only or same-document
    # link (e.g. "#topic-name") whose target -- an element with a matching
    # id or name attribute -- does NOT exist anywhere in the current DOM.
    # A dangling in-page anchor is fingerprint-identical to a working one
    # (fragments are always stripped by fingerprint.py's normalize_url,
    # and clicking it causes no navigation either way), so without this
    # flag the two are completely indistinguishable in the report. Checked
    # once, at discovery time, in the same JS pass that reads href --
    # cheap (a single getElementById/getElementsByName lookup) and purely
    # structural, not a guess: it doesn't assert the link is "wrong", only
    # that its target doesn't exist right now. Deliberately excludes a
    # literal href="#" (empty fragment) -- that's an extremely common,
    # legitimate idiom for a JS-driven button/toggle, not a broken link;
    # flagging it would be near-total noise. Motivated directly by a real
    # anecdote (a bank FAQ page whose topic link had no matching anchor
    # and silently "led to itself").
    anchor_target_missing: bool = False
    # Whether the page showed this control already picked when it was read; None: it cannot be told. Data only.
    preselected: Optional[bool] = None
    # Where the elements of this signature sit on the page (actions._PLACE_FN_JS), the first one first; a description,
    # read by no identity. None: the run did not record places. [{}]: recorded, nothing names the place.
    places: Optional[list] = None
    # Non-empty only when is_choice is True: identifies WHICH underlying
    # control this is an option of (a <select>'s own dataTest/id, a
    # radio group's name, a checkbox's own dataTest/id) -- the same
    # "base" identity normalize_signature already folds into
    # norm_signature, just surfaced as its own field instead of staying
    # locked inside a JSON blob only Python code parses. Added
    # specifically so the report/web UI can GROUP candidates by which
    # real-world control they belong to (radio/select options that
    # share a choice_group are mutually exclusive alternatives; a
    # checkbox's choice_group has exactly one member, itself) --
    # needed to let an operator hand FlowScout a specific combination
    # of values to try together (see explore_combination() in
    # crawler.py) without the UI having to re-parse `selector` JSON
    # just to answer "which of these options go together".
    choice_group: str = ""


@dataclass
class StateNode:
    fingerprint: str
    url_pattern: str
    raw_url: str
    title: str
    candidates: list[ElementCandidate] = field(default_factory=list)
    discovered_by_flow: Optional[int] = None
    # Elements CDP couldn't verify one way or the other (its own session
    # failed, or -- extremely rare on Chromium -- getEventListeners was
    # unavailable): a fallback list built from the old cursor/role/
    # tabindex guess, kept only so a CDP failure degrades to previously-
    # shipped behavior instead of silently promoting nothing. Expected to
    # be empty on a normal Chromium run. Each dict has tag/className/text/count.
    unclassified_interactive: list[dict] = field(default_factory=list)
    # Elements CDP confirmed have a real click listener but that are
    # currently disabled (aria-disabled, a disabled-looking class, or
    # pointer-events:none) -- a real control, correctly never clicked,
    # but worth surfacing (e.g. Site B's "Option C" wizard card was
    # disabled pending an unrelated selection). Each dict has
    # tag/className/text/count.
    disabled_interactive: list[dict] = field(default_factory=list)
    # "" if this state shows no CAPTCHA/challenge marker, otherwise each
    # one joined by "; " -- see Transition.captcha_detected's own
    # docstring for what's detected. Stored on the STATE, not just the
    # one Transition that happened to discover it first: a captcha state
    # reached again later by a DIFFERENT action path is still a captcha
    # state, and every flow ending there should read as blocked for that
    # reason -- not just the one that discovered it. Checked by
    # crawler.py on every revisit, not only on first discovery.
    captcha_detected: str = ""
    # "" for an ordinary state (its own domain is in allowed_domains),
    # else the domain this state was actually reached on -- a third-
    # party integration (payment, OAuth/SSO) explicitly approved via
    # config["excursion_domains"] (see risk.classify). Set once, at
    # discovery, from the same normalize_url()/current_domain() logic
    # already used everywhere else -- never guessed from the label or
    # candidate content. Lets the report mark exactly which steps
    # happened on a third party's own site, not this app, and lets
    # gap_analysis.py exclude them from TCMS matching (a customer's own
    # test case describing "the checkout page" should never accidentally
    # match Stripe's own hosted UI text).
    external_domain: str = ""
    # The visible fields of the state as first seen: tag, type, label, labelled_by, required, required_by, prefilled
    # (yes/no), form. Never a value.
    # Read by no identity. None: the run did not record fields, which is not "no fields".
    fields: Optional[list] = None
    fields_left_out: int = 0


@dataclass
class Transition:
    from_fp: str
    to_fp: Optional[str]     # None if the action was skipped (risk/limit) or errored
    action_label: str
    action_norm_signature: str
    risk: Risk
    risk_reason: str = ""
    outcome: str = "ok"       # ok | revisit | skipped | error | blocked | rejected | no-effect
    detail: str = ""
    replay_meta: str = ""      # JSON descriptor of the element, used to relocate it on replay
    # Set when only the element's text could find it (actions.locate): {"by": "role"|"tag", "kind",
    # "matches", "index"}. More than one match makes the step positional. None: found by an attribute,
    # or a run saved before this was kept.
    located: Optional[dict] = None
    # The element could not be scrolled to (a skip link parked off-screen) and got focus before the click.
    focused_first: bool = False
    # This press led on in a wizard, and what its block showed before it (wizard.py). Declared so a copy of a step
    # keeps them; `_written` leaves them out of run.json.
    wizard: bool = field(default=False, repr=False, compare=False)
    block_before: str = field(default="", repr=False, compare=False)
    # A value chosen only so that the press after it could be tried (a wizard's passes): no step of max_depth.
    before_forward: bool = field(default=False, repr=False, compare=False)
    # Click to stable of the execution that was observed (actions.ActionOutcome.click_ms); None: not clicked.
    ms: Optional[int] = None
    # Where the element that was pressed sits (actions._PLACE_FN_JS). None: not recorded; {}: nothing names it.
    place: Optional[dict] = None
    # What the step left behind besides requests (effects.py); None: not recorded. `storage_changed`: names of the
    # cookie and storage keys, never a value. `download`: {"name" (pattern), "type"}, {} when there was none.
    # `selection`, a choice only: {"preselected": bool or None, "among": [texts], and for a select or radio group
    # "default": the text picked on load}. Read by no identity.
    storage_changed: Optional[list] = None
    download: Optional[dict] = None
    selection: Optional[dict] = None
    # Field NAMES only (e.g. "user-name", "password") when this step filled
    # and submitted a form -- never values. action_label's own fill summary
    # masks password values for display and doesn't even store real ones for
    # synthetic fields, so it can't be parsed back into a working .fill()
    # call; this is what M4 codegen uses instead, pairing each name with an
    # env-var convention rather than ever inlining a value into generated
    # code (see ROADMAP.md M4).
    form_fields: list[str] = field(default_factory=list)
    made_up_fields: list[str] = field(default_factory=list)  # a guest's sign-in form (personas.py)
    # Copied from the ElementCandidate this transition was built from --
    # see ElementCandidate.is_choice.
    is_choice: bool = False
    # The main-document HTTP response status for whatever navigation this
    # click actually caused, if any (see actions.py's perform_action) --
    # None for the common case of a click that didn't navigate at all
    # (a menu toggle, an in-page JS action) or a <select> that didn't
    # either. Never stops the crawl or changes what gets explored --
    # FlowScout still walks whatever a 404/500 page itself offers, same
    # as any other page -- this is purely a visibility signal: state the
    # fact, let the operator decide (same principle as change_detection's
    # "missing" and gap_analysis's "not_found"). Found worth adding
    # directly from a live question: a same-domain link landing on a 404
    # was previously indistinguishable from a normal page in every way.
    response_status: Optional[int] = None
    # Copied from the ElementCandidate this transition was built from --
    # see ElementCandidate.anchor_target_missing. Known before the click
    # even happens (it's a fact about the DOM at discovery time, not about
    # what the click did), unlike response_status which only exists after.
    anchor_target_missing: bool = False
    # "" if this action didn't trigger a native alert()/confirm()/
    # prompt()/beforeunload dialog; otherwise each one's "type: message"
    # joined by "; " (see actions.py's _capture_dialog -- every dialog
    # is accepted, not silently dismissed, since risk classification and
    # allow_mutating already decided whether this action was worth
    # performing at all before the click ever happened). Found worth
    # adding directly from a live question: a "Delete" button gated
    # behind confirm() previously looked exactly like an ordinary,
    # inert click -- Playwright's own default (auto-dismiss with no
    # listener) meant the confirm always resolved to Cancel, with
    # nothing anywhere recording that a real, consequential dialog had
    # even appeared.
    dialog_message: str = ""
    # The URL of a new tab/page this action spawned (a target="_blank"
    # link, window.open()), or None if it didn't (see actions.py's
    # _capture_new_page). Purely observational -- the crawler still
    # only ever explores the ONE page it started this replay with;
    # this exists so a spawned tab's entire existence isn't silently
    # invisible, recorded as an ordinary "revisit" indistinguishable
    # from a genuinely inert click just because the ORIGINAL page's
    # own fingerprint never changed.
    opened_new_page: Optional[str] = None
    # "" if the page shows no validation-error signal after this action,
    # otherwise each one joined by "; " -- see actions.py's _DISCOVER_JS
    # ("validationSignals") for exactly what's detected: [aria-invalid=
    # "true"] fields, non-empty [role="alert"]/aria-live regions, and
    # native HTML5 constraint failures via :user-invalid (deliberately
    # NOT plain :invalid, which flags an empty `required` field from the
    # very first page load, before any submit attempt -- verified live:
    # :invalid stayed at the same nonzero count before AND after
    # submitting, pure noise, while :user-invalid only ever went from 0
    # to nonzero after a real submit attempt). Fed into state_fingerprint()
    # (crawler.py's _discover_state()) alongside the ordinary candidate
    # signatures -- without this, a validation-error state and its
    # pre-submit state are IDENTICAL by url+candidate-set (same fields,
    # same submit button, same URL), so the crawler read a rejected
    # submission as a plain revisit and never explored past it: an
    # entire class of negative scenarios (bad input, duplicate values,
    # required-field misses) was structurally invisible, not merely
    # deprioritized.
    validation_errors: str = ""
    # "" if no CAPTCHA/challenge marker was found on the page reached after
    # this action, otherwise each one joined by "; " -- see actions.py's
    # _DISCOVER_JS ("captchaSignals") for exactly what's detected (a
    # reCAPTCHA/hCaptcha/Cloudflare Turnstile iframe or widget container,
    # or Cloudflare's own challenge-interstitial script). Unlike
    # validation_errors, NOT fed into state_fingerprint() -- the crawler
    # doesn't want to keep exploring a CAPTCHA state at all, so
    # crawler.py forces this transition's flow to FlowStatus.BLOCKED
    # instead, with this field naming why in the flow's own reason text.
    # Added directly from a live question: without this, a CAPTCHA/
    # challenge page was explored like any other state -- its own
    # candidates (if any) discovered and potentially clicked, its
    # occurrence never surfaced anywhere in the report.
    captcha_detected: str = ""
    # The XHR/fetch requests this action caused (see api_calls.py): each
    # {"method", "path" (normalized, ids -> "{id}"), "status", "count"}
    # plus optional "failed"/"pending"/"operation" (a GraphQL operation
    # NAME, nothing else from a body). None means NOT RECORDED (recording
    # off, an older flows.json, a step that wasn't the recorded one);
    # [] means recorded and the action caused none -- the report must not
    # confuse the two ("no backend call" is a claim, "not recorded" isn't).
    # Method/path/status only (plus `trace_ids`, at most 10 random 32-hex ids
    # of the requests the entry stands for, when otel_propagation is on):
    # never a query string, header, cookie or
    # body. Feeds no fingerprint, dedup, identity or change detection
    # (those read action_norm_signature only). Recording is not entirely
    # free of side effects on the crawl: the final step of a replay waits,
    # bounded, for its own tracked requests (see actions._wait_for_api_calls).
    api_calls: Optional[list] = None
    # True when the per-step entry cap (or the raw-request cap) dropped
    # some calls, so a polling page can't bloat flows.json.
    api_calls_truncated: bool = False
    # W3C trace ids of the requests this action caused, when "otel_propagation"
    # is on (see trace_propagation.py): the id FlowScout generated for this
    # step, or the app's own where it already sent a sampled traceparent.
    # None = propagation wasn't on for this step; [] = on, nothing was tagged.
    # Random per execution, so -- like api_calls -- it feeds no fingerprint,
    # dedup, identity or change detection.
    trace_ids: Optional[list] = None
    # How the context was supplied: "injected", "app-sampled" (the app's own
    # sampled traceparent kept) and/or "app-unsampled-replaced". Shown in the
    # report because a replaced or kept header is something the operator
    # should be able to see, not infer.
    trace_note: str = ""
    # The FIRST id FlowScout itself generated for this step (one per tagged
    # request since the per-call trace ids), "" when none of the tagged
    # requests carried it (the app's own ids were kept instead). One of
    # trace_ids when set -- the others are the app's or FlowScout's later ones;
    # which call carried which is in api_calls[].trace_ids.
    injected_trace_id: str = ""
    # What the trace backend says this step touched (otel.py): services, db
    # systems, messaging, span/error counts, plus "status" (complete /
    # partial / not_found) and how many of the step's traces were found.
    # None = never read (no "otel_backend", or the step has no trace ids).
    # Like trace_ids it is random-per-execution data and feeds no fingerprint,
    # dedup, identity or change detection.
    backend_footprint: Optional[dict] = None
    # The requests the network guard aborted during this step (network_guard.py): each {"method", "host", "path"
    # (normalized), "count"}. Never a query string, header or body. None = not recorded (an older flows.json, a
    # step that was not the observed one); [] = observed, nothing was blocked.
    blocked_requests: Optional[list] = None
    # The step sent data to the application, or tried to, whatever its name says (background requests left out).
    sent_data: bool = False


@dataclass
class Flow:
    id: int
    status: FlowStatus
    duplicate_of: Optional[int]
    dedup_reason: str
    transitions: list[Transition] = field(default_factory=list)
    end_state_fp: str = ""
    # Which configured persona (logged-in user) walked this flow. A
    # single-credentials config produces one persona named "default", so
    # this is "default" for every pre-multi-persona run and config.
    # Part of every dedup and identity key (see identity.py) -- two
    # personas reaching the same page having done the same things are
    # NOT the same flow, since what they were *allowed* to do getting
    # there is the thing being tested.
    persona: str = "default"
    # Set by the embeddings tier: the flow this one reads like. Both stay what they are.
    similar_to: Optional[int] = None
    similar_note: str = ""
    # True only for BLOCKED flows cut short by a budget anchored to THIS
    # flow's own path (max_depth, or a dead end from risk-policy/repeat-
    # cap withholding) -- see crawler.py's emit_flow(). Deliberately
    # False for max_states/max_flows truncation: those are whole-run
    # budgets, not tied to any one flow, so "resume just this flow with
    # a bigger number" wouldn't address what actually blocked it -- the
    # honest fix there is a full re-crawl with a higher limit, not a
    # targeted continuation. Also False for a genuine error ("Terminated:
    # action ... raised an error") -- the action itself failed, more
    # budget doesn't fix that.
    resumable: bool = False
    # Empty for a flow discovered during a normal crawl pass -- set to a
    # short human-readable note only for a flow an operator action
    # produced afterward (resume_flow(), resume_all_blocked_in_run(), or
    # explore_combination()), e.g. "Resumed from flow #5" or "Continued
    # after testing a parameter combination". Purely informational (like
    # dedup_reason) -- added directly from a live report: an operator ran
    # "Resume all blocked flows" on 12 flows, it genuinely worked (98 new
    # flows, 11 of them newly unique), but nothing in the report said
    # WHICH flows were the result, so from the outside it looked
    # indistinguishable from having done nothing at all. This is what a
    # reader actually needs to find them again without re-deriving which
    # ids are new from a diff.
    origin_note: str = ""
    # The number the report has shown this path under; 0: not fixed yet. Fixed before a run is continued, so that a
    # number once seen keeps meaning the same path (report.keep_numbers).
    number: int = 0

    def action_sequence(self) -> list[str]:
        return [t.action_norm_signature for t in self.transitions]

    @property
    def by_shorter_path(self) -> bool:
        """Added after the walk by a route the walk did not take. Where one of several flows is chosen to stand for
        them, such a flow yields to every other one, so adding it changes none of the choices made without it."""
        return self.origin_note == SHORTER_ROUTE_NOTE

    @property
    def stopped_at_depth(self) -> bool:
        """BLOCKED only because max_depth ended the walk here: every step passed. Such a flow is a test candidate
        like a unique one (RunResult.testable_flows), labelled STOPS_AT_DEPTH; a flow with a failed step is not."""
        return (self.status == FlowStatus.BLOCKED and self.dedup_reason.startswith(DEPTH_STOP)
                and bool(self.transitions) and all(t.outcome in ("ok", "revisit") for t in self.transitions))


# The two limits that cut a walk by how far it got, not by what it was asked to cover (max_depth, breadth and
# the excursion caps are scope). What the crawler writes when one of them stops it: budget_stops() reads it
# back, also from a run saved before the two were named here.
MAX_FLOWS_STOP = "Crawl stopped early: max_flows limit"
MAX_STATES_SKIP = "max_states limit reached"
SAME_DIALOG = "Same dialog"          # a path that only opens a dialog already walked from another page
SAME_OPENING = "Opens the same"      # the same, for a button of the page's frame that opens no dialog
INCOMPLETE_RUN = "incomplete run — missing flows were not checked"
MAX_FLOWS_SKIP = "max_flows limit reached"        # a control still queued when max_flows ended the walk
DEPTH_STOP = "Truncated: max_depth limit reached"   # the start of the reason of a flow max_depth cut
STOPS_AT_DEPTH = "stops at the crawler's depth limit"
# Flow.origin_note of the second pass's clicks on pages at max_depth
SHORTER_ROUTE_NOTE = "second pass: reached by a shorter path than the page was first found by, tried once"


@dataclass
class Checkpoint:
    kind: str   # blocked | error | ambiguous | warning
    flow_id: Optional[int]
    state_fp: Optional[str]
    message: str
    detail: str = ""


def _written(flow: dict) -> dict:
    """A flow as run.json holds it: without the marks a wizard's steps carry during the walk."""
    for transition in flow["transitions"]:
        del transition["wizard"], transition["block_before"], transition["before_forward"]
        if not transition["sent_data"]:
            del transition["sent_data"]
    return flow


@dataclass
class RunResult:
    project: str
    start_url: str
    config: dict
    states: dict[str, StateNode] = field(default_factory=dict)
    flows: list[Flow] = field(default_factory=list)
    checkpoints: list[Checkpoint] = field(default_factory=list)
    skipped_candidates: list[dict] = field(default_factory=list)
    # Clicks on same-page anchors that changed nothing: no flow of their own ({"state_fp", "label"}).
    anchor_clicks: list[dict] = field(default_factory=list)
    # Clicks that only showed or hid a password: no path of their own ({"state_fp", "label"}).
    password_reveals: list[dict] = field(default_factory=list)
    # The states that show a password field: what tells a sign-in that worked from one that did not (personas.py).
    # None: the run did not record it, which is not "no such page".
    sign_in_pages: Optional[list] = None
    # Presses of the page's frame left out because the same one had been made (crawler._frame_control):
    # [{"state_fp", "label"}], each a control seen there and pressed elsewhere.
    menu_seen: list[dict] = field(default_factory=list)
    # Runtime only, of the walk: where each frame link was pressed and from how deep, and the paths that wait for the
    # number of the one that walked what they open.
    frame_done: dict = field(default_factory=dict, repr=False, compare=False)
    pending_same: list = field(default_factory=list, repr=False, compare=False)
    tried_to_send: set = field(default_factory=set, repr=False, compare=False)  # released buttons that did
    left_by: dict = field(default_factory=dict, repr=False, compare=False)      # a control that leads outside -> where
    # Pages a start page's own presses led to, not yet walked: (frame, node, step). Each will be at least one path,
    # so each holds a place under max_flows.
    waiting: list = field(default_factory=list, repr=False, compare=False)
    # The walk's trials that started on the page already open: {"reused", "steps_not_replayed", "differed"}
    # ("differed": the open page no longer matched the fork, and the path was replayed).
    in_place: dict = field(default_factory=dict)
    # The second pass (limits.second_pass): {"taken": n, "left": [{"state_fp", "label", "reason"}]}.
    second_pass: dict = field(default_factory=dict)
    # Whether steps that change data were allowed, and whether by default (defaults.record_mutating). {} = a run made
    # before this was recorded.
    mutating: dict = field(default_factory=dict)
    # Where the run's time went (timing.py): totals and one row per step, replays included. {} = not recorded.
    timing: dict = field(default_factory=dict)
    # Requests that once reached the ceiling of a wait, [{"method", "path"}]: not waited for again in this run.
    unwaited: list = field(default_factory=list)
    # Every step that raised an error, wherever it was on its path: {"path": [labels up to and including it],
    # "state_fp": where it was tried, "label", "detail"}. A replay can fail a step of a path's prefix, and the second
    # pass can fail a route without leaving a flow, so the flows alone do not tell.
    failed_steps: list = field(default_factory=list)
    # Sections of a sitemap (sections.py) that the limit of paths left without one turn.
    sections_left_out: list = field(default_factory=list)
    timing_on: bool = field(default=False, repr=False, compare=False)          # runtime only: crawl() is running
    # Runtime only: {state_fp: fields of its first read}, put on the states when the run is written or finished.
    seen_fields: dict = field(default_factory=dict, repr=False, compare=False)
    # For the second pass while the crawl runs, never written: {state_fp: [candidate indices cut by breadth]} and
    # the normalized signatures clicked, of the persona being walked.
    cut_controls: dict = field(default_factory=dict)
    tried_signatures: set = field(default_factory=set)
    # Runtime only: {address: keys a plain load of it changes} (effects.noisy_keys).
    noisy_keys: dict = field(default_factory=dict)
    # What those extra loads cost: {"addresses", "loads", "ms", "pages_not_kept"}. {} = none were made.
    plain_loads: dict = field(default_factory=dict)
    # The names of the keys a plain load changed, anywhere in the run: no evidence of any step.
    noise_keys: set = field(default_factory=set)
    depth_controls: dict = field(default_factory=dict)      # state -> controls max_depth kept the walk from
    # Runtime only: what each state's first reading said beyond its controls, what the latest reading said, and the
    # dialogs already walked ({(persona, control, their controls): path number}).
    seen_facts: dict = field(default_factory=dict, repr=False, compare=False)
    last_facts: dict = field(default_factory=dict, repr=False, compare=False)
    walked_dialogs: dict = field(default_factory=dict, repr=False, compare=False)
    started_at: str = ""
    finished_at: str = ""
    semantic_dedup_status: str = "not run"
    # Opaque random id sent in the `baggage` header when "otel_propagation"
    # is on (not the web UI's directory name, which carries the project
    # name). Empty until propagation is first used, so a run that never
    # used it serializes exactly as before.
    run_id: str = ""
    # Outcome of the post-crawl footprint pass (otel.read_footprints): "not run",
    # "ok: ...", "incomplete: ...", "unavailable: <reason>", "skipped: ...".
    otel_status: str = "not run"
    # "complete", or why the run stopped early ("stopped: the browser closed
    # ..."). A run that did not finish must not read like one that did.
    run_status: str = "complete"
    start_unchecked: bool = False       # set by a new crawl until the start page has been loaded once; not saved
    # What heat.analyze() made of a production-traffic file (Stage 4): per
    # flow/step request counts, ranks and a confidence. None = never read.
    # Context only: nothing in identity, dedup, fingerprints or change
    # detection reads it.
    production_heat: Optional[dict] = None
    # blast.analyze(): which flows touch each service / database / queue the
    # footprints name -- an upper estimate ("touched", never "depends").
    # None = not computed. Context only, like production_heat.
    blast: Optional[dict] = None
    # Which FlowScout build took this run (build_info.describe()): `state rebase` records it into the baseline,
    # so a run is never taken for the build that happens to run the command. {} = a run saved before it was kept.
    built_by: dict = field(default_factory=dict)
    # What the browser of this run said about itself (`browser.version`), set by the place that launched it and
    # read into `built_by`: it is not known later. "" = not recorded.
    browser_version: str = ""
    # How the wait for the page to stop changing after a step went (actions.note_settle): {"quiet_ms", "steps",
    # "unsettled" (steps that ended at the ceiling with the page still changing), "parts" (which part of the
    # page signature was still changing: url / title / interactive)}. {} = the wait was off.
    # A description of the run's conditions, not of the site: nothing in identity reads it.
    settle: dict = field(default_factory=dict)
    # The network guard of this run (network_guard.RunGuard): what it blocked, let through and saw. Runtime only;
    # `network_guard` below is what is written. {} = the run had no guard (a run saved before it existed).
    guard: object = field(default=None, repr=False, compare=False)
    network_guard: dict = field(default_factory=dict)
    # (state, tile) -> whether pressing its neighbours showed it to be a choice (choice_proof.py). Runtime only.
    choice_proofs: dict = field(default_factory=dict, repr=False, compare=False)
    # fingerprint of a wizard step that needed its block's text -> the plain one (wizard.py). Runtime only.
    wizard_plain: dict = field(default_factory=dict, repr=False, compare=False)
    # Runtime only: covers that stayed on a page, and what kept failing (crawler._walk_stack).
    cover_stays: set = field(default_factory=set, repr=False, compare=False)
    step_failures: dict = field(default_factory=dict, repr=False, compare=False)
    alike_failures: dict = field(default_factory=dict, repr=False, compare=False)
    # What each selector of `data_regions` / `no_click_regions` did (regions.Regions.summary()): {} = none named.
    regions: dict = field(default_factory=dict)
    region_watch: object = field(default=None, repr=False, compare=False)       # runtime only
    # The locale feature (locales.Locales.header()): primary locale, how it was found, the controls not followed and the
    # result of the short check. {} = the config names no locales.
    locales: dict = field(default_factory=dict)
    locale_watch: object = field(default=None, repr=False, compare=False)       # runtime only
    # Keeps credential values out of what is written (redaction.Masker); runtime only. None: there are none.
    masker: object = field(default=None, repr=False, compare=False)
    # The config file the run was made from, as it was given: where a replay takes the credential values from.
    config_file: str = ""
    # What this run sent to an embeddings service (embeddings.record); empty: saved before that was recorded.
    embeddings: dict = field(default_factory=dict)

    def __post_init__(self):
        # Every run whose config holds values has a masker, the scratch runs of a replay included: hashes are taken
        # over the masked text, so two runs of one config must mask alike. None: there is nothing to keep out.
        if self.masker is None:
            self.masker = redaction.from_config(self.config)

    def masked(self, doc):
        """`doc` as it may be written."""
        doc = urlscrub.scrub_doc(doc)            # query values never reach a file (urlscrub.py)
        if self.masker is not None:
            self.masker.names.update(c.label for s in self.states.values() for c in s.candidates)
        return self.masker.mask(doc) if self.masker is not None else doc

    def attach_fields(self, limit: int = 50) -> None:
        """Put the fields of each state's first read on the state. A state never read by this crawl keeps what it has."""
        for fp, node in self.states.items():
            if node.fields is None and fp in self.seen_fields:
                found = self.seen_fields[fp]
                node.fields, node.fields_left_out = found[:limit], max(0, len(found) - limit)

    def to_json(self) -> dict:
        self.attach_fields()
        return self.masked(self._document())

    def _document(self) -> dict:
        return {
            "project": self.project,
            "start_url": self.start_url,
            "config": self.config,
            **({"config_file": self.config_file} if self.config_file else {}),
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "semantic_dedup_status": self.semantic_dedup_status,
            **({"embeddings": self.embeddings} if self.embeddings else {}),
            **({"run_id": self.run_id} if self.run_id else {}),
            **({"otel_status": self.otel_status} if self.otel_status != "not run" else {}),
            **({"run_status": self.run_status} if self.run_status != "complete" else {}),
            **({"production_heat": self.production_heat} if self.production_heat else {}),
            **({"blast": self.blast} if self.blast else {}),
            **({"built_by": self.built_by} if self.built_by else {}),
            **({"browser_version": self.browser_version} if self.browser_version else {}),
            **({"settle": self.settle} if self.settle else {}),
            **({"unwaited": self.unwaited} if self.unwaited else {}),
            **({"network_guard": self.guard.summary()} if self.guard is not None else
               ({"network_guard": self.network_guard} if self.network_guard else {})),
            "states": {fp: asdict(s) for fp, s in self.states.items()},
            "flows": [_written(asdict(f)) for f in self.flows],
            "checkpoints": [asdict(c) for c in self.checkpoints],
            "skipped_candidates": self.skipped_candidates,
            **({"anchor_clicks": self.anchor_clicks} if self.anchor_clicks else {}),
            **({"password_reveals": self.password_reveals} if self.password_reveals else {}),
            **({"sign_in_pages": self.sign_in_pages} if self.sign_in_pages is not None else {}),
            **({"menu_seen": self.menu_seen} if self.menu_seen else {}),
            **({"in_place": self.in_place} if self.in_place else {}),
            **({"plain_loads": self.plain_loads} if self.plain_loads else {}),
            **({"noise_keys": sorted(self.noise_keys)} if self.noise_keys else {}),
            **({"failed_steps": self.failed_steps} if self.failed_steps else {}),
            **({"sections_left_out": self.sections_left_out} if self.sections_left_out else {}),
            **({"second_pass": self.second_pass} if self.second_pass else {}),
            **({"mutating": self.mutating} if self.mutating else {}),
            **({"timing": self.timing} if self.timing else {}),
            **({"regions": self.regions} if self.regions else {}),
            **({"locales": self.locales} if self.locales else {}),
            "summary": self.summary(),
        }

    @classmethod
    def from_json(cls, d: dict) -> "RunResult":
        """Reconstruct a RunResult from a previously-saved flows.json --
        lets the gap-analysis pass (and report re-renders) run against a
        completed crawl without re-crawling."""
        run = cls(project=d["project"], start_url=d["start_url"], config=d["config"])
        run.config_file = d.get("config_file", "")
        run.started_at = d.get("started_at", "")
        run.finished_at = d.get("finished_at", "")
        run.semantic_dedup_status = d.get("semantic_dedup_status", "not run")
        run.embeddings = d.get("embeddings") or {}
        run.run_id = d.get("run_id", "")
        run.otel_status = d.get("otel_status", "not run")
        run.run_status = d.get("run_status", "complete")
        run.production_heat = d.get("production_heat")
        run.blast = d.get("blast")
        run.built_by = d.get("built_by") or {}
        run.settle = d.get("settle") or {}
        run.unwaited = d.get("unwaited") or []
        run.network_guard = d.get("network_guard") or {}
        run.browser_version = d.get("browser_version") or ""
        run.skipped_candidates = d.get("skipped_candidates", [])
        run.anchor_clicks = d.get("anchor_clicks", [])
        run.password_reveals = d.get("password_reveals", [])
        run.sign_in_pages = d.get("sign_in_pages")
        run.menu_seen = d.get("menu_seen", [])
        run.in_place = d.get("in_place") or {}
        run.plain_loads = d.get("plain_loads") or {}
        run.noise_keys = set(d.get("noise_keys") or [])
        run.failed_steps = d.get("failed_steps") or []
        run.sections_left_out = d.get("sections_left_out") or []
        run.second_pass = d.get("second_pass") or {}
        run.mutating = d.get("mutating") or {}
        run.timing = d.get("timing") or {}
        run.regions = d.get("regions") or {}
        run.locales = d.get("locales") or {}
        for fp, s in d.get("states", {}).items():
            # `candidates=[]` here used to be permanent, not a placeholder --
            # every candidate a crawl actually found silently vanished from
            # the States table's outdegree/risk columns on any report
            # regenerated from a saved flows.json (`flowscout gap`,
            # `flowscout confirm`, the web UI's gap re-run) instead of a
            # fresh crawl. Found while extending this exact serialization
            # path, verified against a real regenerated report (outdegree
            # showed 0 for a state with known real candidates) before fixing.
            candidates = [ElementCandidate(**{**c, "risk": Risk(c["risk"])}) for c in s.get("candidates", [])]
            run.states[fp] = StateNode(
                fingerprint=s["fingerprint"], url_pattern=s["url_pattern"], raw_url=s.get("raw_url", ""),
                title=s.get("title", ""), candidates=candidates, discovered_by_flow=s.get("discovered_by_flow"),
                unclassified_interactive=s.get("unclassified_interactive", []),
                disabled_interactive=s.get("disabled_interactive", []),
                captcha_detected=s.get("captcha_detected", ""),
                external_domain=s.get("external_domain", ""),
                fields=s.get("fields"), fields_left_out=s.get("fields_left_out", 0),
            )
        for f in d.get("flows", []):
            transitions = [
                Transition(**{**t, "risk": Risk(t["risk"])}) for t in f["transitions"]
            ]
            run.flows.append(Flow(
                id=f["id"], status=FlowStatus(f["status"]), duplicate_of=f.get("duplicate_of"),
                dedup_reason=f.get("dedup_reason", ""), transitions=transitions,
                end_state_fp=f.get("end_state_fp", ""), persona=f.get("persona", "default"),
                resumable=f.get("resumable", False), origin_note=f.get("origin_note", ""), number=f.get("number", 0),
                similar_to=f.get("similar_to"), similar_note=f.get("similar_note", ""),
            ))
        for c in d.get("checkpoints", []):
            run.checkpoints.append(Checkpoint(**c))
        return run

    def testable_flows(self) -> list[Flow]:
        """The unique flows, then those that only stopped at the depth limit and whose action sequence (of that
        persona) no earlier one of either has. What codegen, gap, paths and the project state work on."""
        unique = [f for f in self.flows if f.status == FlowStatus.UNIQUE]
        taken = {(f.persona, tuple(f.action_sequence())) for f in unique}
        for f in self.flows:
            if f.stopped_at_depth and (f.persona, tuple(f.action_sequence())) not in taken:
                taken.add((f.persona, tuple(f.action_sequence())))
                unique.append(f)
        return sorted(unique, key=lambda f: f.id)

    def budget_stops(self) -> list[str]:
        """Which of max_flows / max_states cut this run, [] when the walk ended on its own."""
        stops = []
        if any(c.message.startswith(MAX_FLOWS_STOP) for c in self.checkpoints):
            stops.append("max_flows")
        if any(s.get("reason") == MAX_STATES_SKIP for s in self.skipped_candidates):
            stops.append("max_states")
        return stops

    def summary(self) -> dict:
        unique = sum(1 for f in self.flows if f.status == FlowStatus.UNIQUE)
        dup = sum(1 for f in self.flows if f.status == FlowStatus.DUPLICATE)
        blocked = sum(1 for f in self.flows if f.status == FlowStatus.BLOCKED)
        similar = sum(1 for f in self.flows if f.similar_to is not None)
        convergence_merges = sum(1 for f in self.flows if f.dedup_reason.startswith("State convergence"))
        states_with_gaps = sum(1 for s in self.states.values() if s.unclassified_interactive)
        unclassified_total = sum(u["count"] for s in self.states.values() for u in s.unclassified_interactive)
        handler_discovered_total = sum(
            1 for s in self.states.values() for c in s.candidates if c.discovered_via == "handler")
        disabled_total = sum(u["count"] for s in self.states.values() for u in s.disabled_interactive)
        # "warning" checkpoints (e.g. trace headers following a redirect) are
        # informational: shown in the Checkpoints list, but not counted as a
        # run that "raised checkpoints" -- nothing was blocked or errored.
        real_checkpoints = sum(1 for c in self.checkpoints if c.kind != "warning")
        warnings = len(self.checkpoints) - real_checkpoints
        summary = {
            "states_discovered": len(self.states),
            "flows_total": len(self.flows),
            "flows_unique": unique,
            "flows_duplicate": dup,
            "flows_blocked": blocked,
            "checkpoints": real_checkpoints,
            **({"checkpoint_warnings": warnings} if warnings else {}),
            "skipped_candidates": len(self.skipped_candidates),
            "similar_flows": similar,
            "convergence_merges": convergence_merges,
            "states_with_coverage_gaps": states_with_gaps,
            "unclassified_interactive_total": unclassified_total,
            # Both new in the Aug 2026 CDP-based control-detection rewrite --
            # see actions.py's _verify_pool.
            "handler_discovered_total": handler_discovered_total,
            "disabled_interactive_total": disabled_total,
        }
        if self.run_status != "complete":
            summary["run_status"] = self.run_status
        return summary


@dataclass
class FlowCoverage:
    """One discovered (unique) flow's coverage verdict against the TCMS.

    Matching is action-level, not flow-level (see gap_analysis.py):
    each of the flow's mutating actions gets its own independent verdict
    against the TCMS, and this flow's overall status is derived from
    them -- "covered" only when every action matched something,
    "partial" when some did and some didn't (see action_matches for
    exactly which), "gap" when none did, "navigation" for flows with no
    mutating actions at all (pure browsing -- not compared, same
    shared-step/precondition signal M4's codegen already uses),
    "external" for a flow whose end state was reached on an operator-
    approved excursion domain (see StateNode.external_domain) --
    deliberately excluded from ordinary matching, not just left
    unscored: a TCMS item describing "the app's own checkout page"
    should never accidentally match a third party's own hosted UI text,
    and never counted toward tcms_not_found either, since the app-side
    TCMS item this flow might otherwise have satisfied was never really
    tested against the app's own behavior at all."""
    flow_id: int
    status: str  # "covered" (a person confirmed it) | "similar" (a text is, nothing checked) | "gap" | "navigation" | "external" | "not_compared" (embeddings off)
    # Quick-glance single match: the highest-scoring entry in
    # action_matches below. For the common single-action flow this IS
    # the whole story; for a multi-action flow, check action_matches for
    # the per-action breakdown rather than trusting this alone.
    matched_tcms_id: Optional[str]
    matched_tcms_title: Optional[str]
    score: float
    # identity.flow_identity(flow, states) -- the cross-run-stable handle
    # an operator passes to `flowscout confirm` to make this pairing
    # permanent. Empty when not computed (e.g. no project_state supplied).
    identity: str = ""
    # True when this verdict came from a project_state-recorded operator
    # confirmation, not a fresh embedding guess -- score is then 1.0 by
    # convention, not a real cosine similarity. A confirmation is about
    # the whole flow, so it marks every one of its actions covered too.
    confirmed: bool = False
    # Every mutating action this flow actually performed (identity.
    # mutating_signature_set, sorted). Kept alongside action_matches as a
    # plain name list for callers (e.g. M4 codegen) that just need "what
    # does this flow do", not the coverage detail.
    mutating_actions: list[str] = field(default_factory=list)
    # Per-action breakdown: [{"action", "matched_tcms_id",
    # "matched_tcms_title", "score", "covered"}, ...] -- one entry per
    # mutating_actions entry, empty for "navigation" flows.
    action_matches: list[dict] = field(default_factory=list)


@dataclass
class TcmsCoverage:
    """One TCMS test case's verdict against the discovered flows -- did
    the crawl find *anything* resembling what this test describes.
    Matched against individual actions now, not whole flow transcripts
    (see gap_analysis.py); matched_flow_id is one flow that performs the
    matching action, picked for the operator to have somewhere concrete
    to look, not necessarily the only one that does."""
    tcms_id: str
    tcms_title: str
    status: str  # "covered" (confirmed) | "similar" | "not_found" | "not_compared" (embeddings off: never read it as not found)
    matched_flow_id: Optional[int]
    score: float
    confirmed: bool = False
    # Only meaningful when status == "not_found" -- see
    # gap_analysis.py's _diagnose_not_found(). Turns a bare "not found"
    # into a specific, grounded reason using data the crawl already
    # collected (skipped_candidates, error checkpoints) -- never new
    # browsing, never a guess about intent. None means neither matched:
    # could be a stale test case, a reachable path this crawl never got
    # close to, or a precondition (already-logged-in admin, an item
    # already in the cart) this crawl's clean-slate-per-path model
    # doesn't produce -- the report says so honestly rather than
    # picking one.
    diagnosis: Optional[str] = None         # "withheld" | "errored" | "discovered_not_walked" | None
    diagnosis_detail: Optional[str] = None  # human-readable, ready for the report
    # What this test case matched ON -- "action:<signature>" for a
    # mutating action, "nav:<flow id>" for a navigation flow -- plus a
    # human-readable label of it. Several test cases landing on the
    # SAME action are a "review these together" signal (see
    # GapAnalysis.overlap_groups; navigation keys are recorded but not
    # grouped); matched_flow_id above can't serve as
    # that key, since it's only one of possibly many flows performing
    # the same action. None for confirmed (human-decided) pairings and
    # for anything not_found.
    match_group: Optional[str] = None
    match_label: Optional[str] = None


@dataclass
class GapAnalysis:
    tcms_source: str
    threshold: float
    status: str
    flow_coverage: list[FlowCoverage] = field(default_factory=list)
    tcms_coverage: list[TcmsCoverage] = field(default_factory=list)

    def overlap_groups(self) -> list[tuple[str, list["TcmsCoverage"]]]:
        """Groups of 2+ similar (not human-confirmed) test
        cases that matched the SAME mutating action, largest group
        first, as (label, members). Navigation-flow matches are
        deliberately NOT grouped: a navigation flow is a whole path
        (log in, then open a product...), so several clearly different
        tests legitimately match it -- measured on a real run, "Login
        with valid credentials" and "View a product's detail page"
        both matched the same navigation flow, a misleading group.
        A single action is a far tighter unit. A "review these together"
        signal, NOT a duplicate verdict: matching is against the
        discovered behavior, so several tests exercising one action
        (valid input, empty input, repeat...) group here too even
        though each is a different, legitimate check -- see the report's
        own wording. Confirmed pairings are left out: a human already
        decided what those mean."""
        groups: dict[str, list[TcmsCoverage]] = {}
        labels: dict[str, str] = {}
        for x in self.tcms_coverage:
            if x.status == "similar" and not x.confirmed and (x.match_group or "").startswith("action:"):
                groups.setdefault(x.match_group, []).append(x)
                labels.setdefault(x.match_group, x.match_label or x.match_group)
        out = [(labels[k], sorted(v, key=lambda c: -c.score)) for k, v in groups.items() if len(v) >= 2]
        return sorted(out, key=lambda g: (-len(g[1]), g[0]))

    def summary(self) -> dict:
        overlaps = self.overlap_groups()
        not_compared_flows = sum(1 for x in self.flow_coverage if x.status == "not_compared")
        not_compared_tests = sum(1 for x in self.tcms_coverage if x.status == "not_compared")
        nothing_compared = bool(not_compared_flows or not_compared_tests)
        out = {
            "tcms_overlap_groups": len(overlaps),
            "tcms_in_overlap_groups": sum(len(m) for _, m in overlaps),
            "flows_covered": sum(1 for x in self.flow_coverage if x.status == "covered"),
            "flows_similar": sum(1 for x in self.flow_coverage if x.status == "similar"),
            "flows_gap": sum(1 for x in self.flow_coverage if x.status == "gap"),
            "flows_navigation": sum(1 for x in self.flow_coverage if x.status == "navigation"),
            "flows_external": sum(1 for x in self.flow_coverage if x.status == "external"),
            "flows_confirmed": sum(1 for x in self.flow_coverage if x.confirmed),
            "tcms_covered": sum(1 for x in self.tcms_coverage if x.status == "covered"),
            "tcms_similar": sum(1 for x in self.tcms_coverage if x.status == "similar"),
            "tcms_not_found": sum(1 for x in self.tcms_coverage if x.status == "not_found"),
            "tcms_not_found_withheld": sum(1 for x in self.tcms_coverage if x.diagnosis == "withheld"),
            "tcms_not_found_errored": sum(1 for x in self.tcms_coverage if x.diagnosis == "errored"),
            "tcms_not_found_discovered_not_walked": sum(
                1 for x in self.tcms_coverage if x.diagnosis == "discovered_not_walked"),
            "flows_not_compared": not_compared_flows,
            "tcms_not_compared": not_compared_tests,
        }
        if nothing_compared:                    # a count that was not taken is null, not 0
            for key in ("flows_similar", "flows_gap", "tcms_similar", "tcms_not_found", "tcms_not_found_withheld",
                        "tcms_not_found_errored", "tcms_not_found_discovered_not_walked"):
                out[key] = None
        return out

    def to_json(self) -> dict:
        return {
            "tcms_source": self.tcms_source,
            "threshold": self.threshold,
            "status": self.status,
            "flow_coverage": [asdict(x) for x in self.flow_coverage],
            "tcms_coverage": [asdict(x) for x in self.tcms_coverage],
            "summary": self.summary(),
        }

    @classmethod
    def from_json(cls, d: dict) -> "GapAnalysis":
        """Reconstruct from a saved gap_analysis.json -- both member
        dataclasses (FlowCoverage, TcmsCoverage) are flat JSON-safe
        fields already, so a plain **kwargs unpack is enough (unlike
        RunResult.from_json's states/flows, which need real
        reconstruction for their own nested types). Used when
        re-rendering a report after resume_flow() extends a run's flows
        without a fresh TCMS upload -- keeps whatever gap analysis
        already existed visible rather than silently dropping it, even
        though it's now stale relative to the newly-added flows (see
        web/runs.py's own note on this at the resume call site)."""
        return cls(
            tcms_source=d["tcms_source"], threshold=d["threshold"], status=d["status"],
            flow_coverage=[FlowCoverage(**x) for x in d.get("flow_coverage", [])],
            tcms_coverage=[TcmsCoverage(**x) for x in d.get("tcms_coverage", [])],
        )


@dataclass
class ChangeEvent:
    """One identity's status relative to the *previous* run of this
    project -- see change_detection.py. "missing" is deliberately not
    "broken": FlowScout doesn't know whether an absent flow means the
    feature was removed, a real regression, or just crawl variance
    (breadth/depth budgets and live-site timing are both real, measured
    sources of run-to-run non-determinism on some targets -- see
    ROADMAP.md). The operator decides; the report states the fact."""
    identity: str
    kind: str  # "new" | "changed" | "missing" | "not_reached" (a limit kept the run from getting there) | "failed"
    # For "changed"/"missing": populated when this identity has a
    # confirmed TCMS link from a PRIOR run (project_state, a human's own
    # `flowscout confirm`) -- a certain pairing. For "new" (Aug 2026):
    # populated instead from THIS run's own gap analysis, if one was
    # attached -- a fuzzy embedding match, not a confirmed one, but still
    # the honest difference between "genuinely undocumented new
    # behavior" and "a new capability that already has a matching test
    # case waiting for it". None either way if nothing matched, or no
    # TCMS/gap analysis was available to check against.
    tcms_id: Optional[str] = None
    flow_id: Optional[int] = None       # this run's flow id -- absent for "missing"
    summary: str = ""                   # current (new/changed) or last-known (missing) step text
    previous_summary: str = ""          # only meaningful for "changed"
    limit: str = ""                     # only for "not_reached": the limit that kept the run from getting there
    error: str = ""                     # only for "failed": the step that raised, and what it said


@dataclass
class ChangeReport:
    project: str
    baseline: bool                          # True: no prior state existed, nothing to compare against
    environment_mismatch: Optional[str] = None
    events: list[ChangeEvent] = field(default_factory=list)
    # The baseline was taken by another FlowScout than this run (or by one that did not record which): some of the
    # differences can come from the crawler, not the application. A fact, with both builds named.
    builder_note: Optional[str] = None
    # An information line, not a warning: the BASELINE was taken by a FlowScout whose code differs from the one that
    # ran now. Apart from `builder_note`, which compares with the previous recorded run.
    baseline_build_note: Optional[str] = None
    # Why this run was NOT compared with the baseline at all: it never reached the application (the start page could
    # not be loaded), so "everything went missing" would be a statement about the run, not the application.
    not_compared: Optional[str] = None
    # Confirmations / approvals a `state rebase` could not find again and that wait for the operator's decision
    # (`flowscout state orphans`). Not "missing" flows: they are not compared at all until settled.
    awaiting_resolution: int = 0
    # Orphaned confirmations whose identity this run found again: restored, with their confirmation, not "new".
    restored_from_orphans: int = 0
    # False for a `--state-readonly` run: compared with the baseline, and nothing written into the project folder.
    state_recorded: bool = True
    # Set when the run was cut by max_flows / max_states: what it did not find is "not_reached", never "missing".
    incomplete: Optional[str] = None
    # The run's primary locale is not the one the baseline was taken in: not compared (`not_compared` says so), and
    # the exit code is its own (cli.EXIT_OTHER_LOCALE). `locale_note`: the baseline does not record a locale (or this
    # run has none configured): compared as usual, with this said.
    locale_mismatch: bool = False
    locale_note: Optional[str] = None

    @classmethod
    def from_json(cls, data: dict) -> "ChangeReport":
        """Read a saved change_report.json (older files lack the two notes)."""
        return cls(project=data["project"], baseline=data["baseline"],
                   environment_mismatch=data.get("environment_mismatch"),
                   events=[ChangeEvent(**e) for e in data.get("events", [])],
                   builder_note=data.get("builder_note"), baseline_build_note=data.get("baseline_build_note"),
                   not_compared=data.get("not_compared"),
                   awaiting_resolution=int(data.get("awaiting_resolution") or 0),
                   restored_from_orphans=int(data.get("restored_from_orphans") or 0),
                   state_recorded=data.get("state_recorded", True), incomplete=data.get("incomplete"),
                   locale_mismatch=bool(data.get("locale_mismatch")), locale_note=data.get("locale_note"))

    def summary(self) -> dict:
        return {
            "new": sum(1 for e in self.events if e.kind == "new"),
            "changed": sum(1 for e in self.events if e.kind == "changed"),
            "missing": sum(1 for e in self.events if e.kind == "missing"),
            "not_reached": sum(1 for e in self.events if e.kind == "not_reached"),
            "failed": sum(1 for e in self.events if e.kind == "failed"),
            "failed_confirmed": sum(1 for e in self.events if e.kind == "failed" and e.tcms_id),
            "changed_confirmed": sum(1 for e in self.events if e.kind == "changed" and e.tcms_id),
            "missing_confirmed": sum(1 for e in self.events if e.kind == "missing" and e.tcms_id),
            "not_reached_confirmed": sum(1 for e in self.events if e.kind == "not_reached" and e.tcms_id),
            # A "new" event's tcms_id (Aug 2026) comes from THIS run's own
            # gap analysis, not a prior human confirmation the way
            # changed/missing's tcms_id does -- a fuzzy match, not a
            # certain one, so counted separately rather than folded into
            # the same "_confirmed" naming.
            "new_matched": sum(1 for e in self.events if e.kind == "new" and e.tcms_id),
        }

    def to_json(self) -> dict:
        return {
            "project": self.project,
            "incomplete": self.incomplete,
            "baseline": self.baseline,
            "environment_mismatch": self.environment_mismatch,
            "builder_note": self.builder_note,
            "baseline_build_note": self.baseline_build_note,
            "not_compared": self.not_compared,
            **({"locale_mismatch": True} if self.locale_mismatch else {}),
            **({"locale_note": self.locale_note} if self.locale_note else {}),
            "awaiting_resolution": self.awaiting_resolution,
            "restored_from_orphans": self.restored_from_orphans,
            "state_recorded": self.state_recorded,
            "events": [asdict(e) for e in self.events],
            "summary": self.summary(),
        }
