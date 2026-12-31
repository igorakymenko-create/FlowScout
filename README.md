# FlowScout

FlowScout helps you find what your tests do not cover: it crawls a web app, lists the functions it finds, and shows
the ones that none of your test cases seems to test.

It does not find every gap. The report says what the crawl did not open. A function marked as tested was matched to your
case by its text: the case was not run.

It works without an AI key, except for matching test cases to functions. Without a key the functions are listed under
their control names, not grouped, and flows that look alike are not marked.

FlowScout does **not** invent expected results and does **not** assert
anything about data correctness. It only reports what it saw while
exploring the app: the flows it walked, which of your TCMS test cases
match them by text, and for which it found none. That's a narrower
promise than "AI writes your tests for you" — and a more honest one.

One more honest boundary, worth stating up front rather than letting a
report imply otherwise: a `not_found`/`gap` result means a TCMS item
didn't match anything *this crawl found* — not that the described
behavior doesn't exist in the app. Permissions, feature flags,
per-customer customization, and undocumented business process can all
gate a real workflow behind something FlowScout was never told to look
for; see `ROADMAP.md`'s "undiscovered vs. uncovered" entry for the
full reasoning. FlowScout amplifies how much of an app a human can
verify quickly — it doesn't replace knowing what to point it at.

## What it does

- **Crawls** a site with Playwright (DFS, isolated browser context per
  path), classifying every clickable action as `safe` / `mutating` /
  `destructive` before ever touching it. Destructive actions (logout,
  leaving the allowed domain, an excluded page) are never followed.
  Mutating ones (checkout, submit, delete...) only run if you opt in.
- **Recognizes a CAPTCHA/challenge page** for what it is (reCAPTCHA,
  hCaptcha, Cloudflare Turnstile, Cloudflare's own challenge
  interstitial) and reports it as a Blocked flow naming which marker
  was found — never attempts to solve or bypass it. A real test
  environment should disable CAPTCHA entirely or use the vendor's own
  test sitekeys; that's a target-site configuration choice, not
  something this crawler does for you.
- **Dedupes** flows three ways: structural (same normalized action
  sequence), state-convergence (different paths landing on the same
  application state), and — optionally, with an external embeddings service
  you turn on and your own API key, off by default — semantic (different
  steps, same intent): such flows are only marked as similar, never merged
  or removed.
- **Compares against your TCMS** (a CSV export from TestRail, Zephyr,
  Xray, qTest, or similar) and reports each flow as covered (only what you
  have confirmed), similar in text to a case (not coverage), or with no test found — plus which of your test cases
  it found nothing for.
- **Points out test cases that look redundant**: when several of your
  test cases matched one and the same action the crawl performed, the
  report groups them as "review together" -- a prompt, not a verdict
  (distinct checks of one action land there too).
- **Generates test-case drafts** (Markdown) and
  runnable `pytest-playwright` specs from what it found.
- **Tracks changes across runs** for the same project, so a second
  crawl can tell you what's new, what disappeared, and what moved —
  scoped by `"variant"` (a customer/tenant, feature-flag set, or
  environment), so two configurations sharing one entry point never get
  diffed against each other.
- **States its own preconditions** in every report: which personas,
  which configuration, which seeded URLs, which limits. A `not_found`
  is always relative to those, and the report says so on its face.
- **Multi-persona**: crawl the same site as multiple logged-in users
  (sequentially — see `ROADMAP.md` for why not in parallel) into one
  report, so admin-only flows and standard-user flows don't collapse
  into each other.
- **Resumes what a budget cut short**, without a full re-crawl: a flow
  truncated by `max_depth`, or dead-ended by risk policy, can be
  continued on its own with adjusted limits ("Resume this flow"), or
  every currently-resumable flow can be continued in one click
  ("Resume all blocked flows") — sequentially, since they share one
  state graph. A flow that's genuinely carried further this way
  changes its own status instead of sitting there stale forever. A path keeps
  the number it was shown under; the new ones get new numbers and the mark
  "new", and the page says how far the run has got while it continues.
- **Folds a path that is only the beginning of a longer one** under that
  path ("Part of path #19"). The report only: the run's data, identities and
  baselines are unchanged. A long address is shown as host and path, the
  query as "?...", the whole of it on hover.
- **Lets an operator hand over a specific parameter combination** the
  crawler can't find on its own: several checkboxes/radios/selects set
  *together* can gate content no single-action DFS pass will ever
  reach (see `ROADMAP.md`'s "conjunctive multi-parameter gating"
  entry) — pick the values, and exploration continues automatically
  from whatever that combination reveals. Or skip picking by hand
  entirely: **"Test all pairwise combinations"** generates and runs a
  covering set automatically (every *pair* of values across every pair
  of parameters, not the full cross-product — 11 combinations instead
  of 81 on a real 4-parameter test case), the standard technique for
  catching most real interaction bugs without exponential cost.
- **Seeds additional entry points** the DFS can't click its way to on
  its own: a `sitemap.xml` URL (fetched and parsed automatically,
  including a sitemap index of child sitemaps) and/or an explicit list
  of known URLs. Each one is explored with the crawler's full normal
  logic from there onward, not just visited once — finding pages with
  no inbound link anywhere in the crawled UI (a deep-linked SPA route,
  an old landing page delisted from navigation).
- **Starts already authenticated** via `"storage_state"` (a Playwright
  storage-state file from a manual login, or the state inline) — every
  context, including seed URLs, begins logged in, so auth-walled pages
  never redirect to a login screen instead of the real content.
- **Does not leave the app.** After every press it checks where the browser went. A host that is neither in
  `allowed_domains` nor in `excursion_domains` is recorded as "Leads to <host>": one path, nothing of that page is
  read or pressed, and the same control is not pressed again. With change data off the navigation is aborted, so the
  outside page is not loaded; a server's redirect is followed by the browser and only then left unread. A run that
  changes data intercepts no requests, so there the page is loaded and left unread. A sign-in that passes through
  another host by redirects works; one that goes there by a script, a link or a form needs that host in
  `excursion_domains`.
- **Walks a bounded excursion into an approved third-party integration**
  (a payment gateway, an OAuth/SSO provider) via `"excursion_domains"` —
  ordinary external links stay destructive and are never followed, but
  a named domain gets a narrow, separate budget (breadth capped to 1,
  depth capped independently of the app's own limits) that follows the
  real integration through to completion instead of wandering into the
  third party's own marketing pages, then resumes ordinary exploration
  the moment it returns.
- **Completes a real hosted checkout gateway's own sandbox flow** —
  "Payment sandbox testing" groups a domain (the gateway's own
  `excursion_domains` entry) with card/billing data (matched into
  `credentials` the exact same field-name way a login is) behind one
  checkbox. Provider-agnostic — FlowScout has no built-in knowledge of
  Stripe/PayPal/any specific gateway's own test-mode conventions, just
  whatever field values that sandbox expects. Works for a gateway's
  own hosted, redirect-based checkout page; an iframe-embedded widget
  on the merchant's own page (Stripe Elements and similar) isn't
  reachable this way — the card field lives in a separate document
  the form-filling mechanism can't cross into, disclosed directly in
  the UI rather than silently failing unexplained.
- **Gets past a client-side time-gated control** (a "resend code in
  00:30" cooldown, an "available starting &lt;date&gt;" check) via
  `"mock_clock"` — `start_at` answers an absolute-deadline check made
  at page load, `fast_forward` answers a `setTimeout`/`setInterval`
  cooldown; the two don't substitute for each other (verified live),
  so both are exposed rather than guessing which one a given site
  needs. Only ever touches client-side JavaScript timing — a real
  server-side timestamp check is unreachable from outside the browser.
- **Records which backend calls each UI step makes** (on by default,
  `"record_api_calls": false` to turn off) — for every action, the
  same-domain XHR/fetch requests it caused, as method + normalized path
  (`/api/orders/{id}`) + status, shown per step in the report and as a
  run-level "API endpoints by UI step" table. Never stores a query
  string, header, cookie or request/response body. A GraphQL call shows
  its operation *name* only (`"graphql_paths"` lists endpoints whose URL
  doesn't contain "graphql"); other RPC-style protocols collapse into one
  endpoint. It never changes which actions are explored; its one effect on the crawl is a
  short, bounded wait (≤1.5 s, only when a step made a tracked request) on the final step of
  each replay, so the page is a little more settled when it is fingerprinted.
- **Optionally tags each step's requests for a trace backend**
  (`"otel_propagation": true`, off by default) — on the final step of each
  replay, same-domain document/XHR/fetch requests carry a W3C
  `traceparent` (sampled) and an opaque `baggage`, and the trace ids are
  stored on the step, so a later stage can ask an OpenTelemetry backend
  "what did this step do". Needs no OTel package. It changes the requests
  the app receives and turns off the browser cache and CORS preflight
  while a step runs, so it is opt-in; what it can and can't promise
  (headers on an XHR redirect, the app's own `traceparent`) is stated in
  the report's "Run conditions" and in `ROADMAP.md`. An app's own
  OpenTelemetry export (a non-GET to `.../v1/traces|metrics|logs`) is never
  tagged and never listed as an API call (the path must have no prefix or one
  naming otlp/otel/telemetry, so `POST /api/v1/logs` stays a normal call);
  `"telemetry_paths"` (fnmatch patterns) names any other such endpoint.
  Assets the page fetches with `fetch()`/XHR (images, fonts, audio, video: by the
  response's content type) are not listed as API calls either;
  `"api_ignore_content_types"` (a list of content-type prefixes, `[]` = list everything) replaces that default.
  A request the browser cancelled (a click navigated away) has no response and so no content type: it is an
  asset by the extension of its path (images, fonts, audio, video); `"api_ignore_extensions"` (a list such as
  `[".jpg", ".woff2"]`, `[]` = keep them all) replaces that list.
- **Optionally reads what each step touched in the backend**
  (`"otel_backend": {"kind": "jaeger"|"tempo", "url": ...}`) — after the crawl,
  the trace ids of each step are looked up in Jaeger v2 or Tempo and reduced to
  the services, database systems and message queues involved, plus span and
  error counts (no URLs, statements or error text are kept). Needs
  `otel_propagation`, and no package beyond Python's standard library; a
  bearer/basic secret comes from the environment variable named in
  `"secret_env"` (e.g. via `.env.local`), never from the config. An
  unreachable backend ends the pass as a status in the report, not a failed
  crawl; `flowscout footprint --run DIR` finishes the reading later, for
  traces the backend had not ingested yet, and never replaces a better
  reading with a worse one.
- **Estimates what a failing backend component would reach, and checks the
  estimate against a real fault** (needs the footprint above).
  `flowscout blast --run DIR --component service:payment` lists, per component,
  the flows whose steps touched it (an UPPER estimate: touching is not
  depending) and picks the replay set: the touched flows, the ones whose
  footprint could not be read, and a few that did not touch it, as negatives.
  `flowscout rerun` replays that set against the live system and records what
  every step did (`--label control` with nothing broken, `--label fault` with the
  component broken; `--include-mutating` for steps that change data; handoff
  scenarios are replayed too). `flowscout verify --control A --control B --fault F`
  then says, per flow, whether the estimate held: `confirmed` (touched and it
  changed), `silent` (touched, nothing changed), `unexpected` (not predicted,
  changed), `consistent`, `discovered`, `no_effect`, or `unknown` when the
  steps could not be observed; every changed flow carries an impact, `broken`,
  `degraded` or `backend_only` (e.g. the order is placed but the confirmation
  never sent: invisible to UI testing, visible in the footprint). `broken` means
  the action was not carried out; a page that only looks different is
  `degraded`. Two controls
  are needed to tell the system's own variance from an effect; runs of
  different FlowScout code (a hash of its source files: a commit that only
  touches the docs does not count) or different Playwright / browser versions,
  or a reference taken while a fault flag was on
  (`flowscout flags --flagd-file F --run DIR` records that), are refused.
  **Limits:** an asynchronous consumer that starts a new trace (a Kafka
  consumer) is outside the footprint, so a fault there is never predicted; the
  procedure and the live acceptance run on the OpenTelemetry demo are in
  `ROADMAP.md` ("Backend footprint and production heat via OpenTelemetry").
- **Counts production traffic from a trace backend** (Tempo only for now):
  `flowscout traffic --url http://tempo:3200 --from T --to T --traffic "load
  generator" --out heat.json` writes the file `heat` and `map` read. One request
  is counted once even when a service records two server spans for it (full
  traces show which instrumentation only makes nested ones); the counts are
  checked against the gateway: the one service that calls it in the traces (browser
  telemetry does not count; with several, name it with `--check-against`); `--exclude-run DIR` leaves out the time a FlowScout run
  took. It writes **no file** when the numbers cannot be trusted: spans stored
  twice, a minute with no data, parts that do not add up to the total, too small a sample, a route that differs from the
  gateway. `--no-gateway-check` writes it anyway, and the header says requests
  may be counted twice. **Limits:** the copy check and the sample are samples,
  not guarantees; the traffic of other clients during an excluded time is left
  out with it.
- **Drafts are named by a flow key, not a number.** `drafts.md` heads each draft with its title and a `Flow key`
  (`<identity>.<6 hex>`; the part before the dot is what `confirm --identity` takes), the pytest file names each test
  `test_<identity>_<suffix>_<short title>` and repeats the key in its docstring. There is no `drafts.csv` any more
  (nothing read it; a TCMS export will be built against a real import template), and `codegen --id-prefix` is gone
  with the numbers. Steps are worded from the element the crawler clicked, not from the stored label: a cart badge is
  named by its accessible name, a `Cancel` in a filled form is "click", not "submit", and a title is never cut inside
  the quotes. An old output folder keeps a `drafts.csv` from an earlier version; `codegen` neither reads nor deletes it.
- **One draft per result, with what a tester needs before step 1.** Flows with one identity are one draft: the
  shortest recorded path is written, the others are listed in one line, and every flow key stays on it. The variants of
  one `<select>` on one page (a sort order) are one draft with a table of the options and one parametrized test.
  Each draft lists its preconditions (a new session at the start URL; the sign-in, with credentials by config
  reference and never by value; an empty cart only when the recorded page says so) and its test data. Titles say what
  is done and on which page, and no two are equal. "Expected result" is left for the tester.
- **Where `allow_mutating: false` stopped, the draft ends there and says so.** A button that would send a form and was
  never pressed gets a draft: the recorded way to its page, then "**Not performed by FlowScout: do it by hand on a test
  environment.**" The choices of one form are one draft with a table, and so are buttons that carry an amount of money
  (with "This may charge real money."). A press whose request the network guard blocked ends the same way and says it
  was pressed. The pytest version of such a draft is marked `skip` and never performs the last step. No field name or
  value is invented. `codegen --approved-only` leaves these drafts out. **Limits:** `gap` and the project state do not
  see them, so their keys (they contain `~`) cannot be linked to a test case yet; a control outside any form that only
  its wording marks as dangerous gets no draft.
- **`flowscout paths --run DIR` replays the paths and makes the drafts shorter and fuller.** It opens the live site and
  takes only steps the crawl itself took. A path is shortened only on the way: every state-changing step, in order, and
  the last step stay as recorded, and the short path is kept when its replay shows the same change at each of them and
  ends on the same page. It also joins recorded steps into an ending that was only reached without something (check out
  with an item in the cart): such a path is written only when the item is seen in the cart and on the last page before
  the final step. It writes `paths.json` into the run; `codegen` then adds an "Observed" column (what the replay saw, not a
  check), "item order changed / did not change" for sort options, and which fields the page marks `required`. It
  changes data on the site exactly where the crawl did. Without `paths.json` the drafts are the recorded paths.
- **Orders gap, drafts and the report by production traffic.** When a run holds production heat
  (`flowscout heat --run DIR --file heat.json` stores it in the run), `codegen` writes `drafts.md` and the
  pytest file with the flows whose last step is called most often first, and the report's gap section lists its gap and
  similar-text flows the same way. Only the ORDER changes: a draft is named by its flow key (see below), which does not depend on
  the order, and gap analysis decides what it always decided. Every count is shown with what it is:
  the calls of the flow's last step, a weak estimate of how often the flow is walked; a flow with no usable count
  (shared call, page route only, not in the file) follows the counted ones in crawl order and says why. The header names
  the traffic file and its period and repeats the file's warnings (sampled, not checked against a gateway).
  `--order crawl` (on `codegen`, `gap` and `heat`) opts out. Without heat every output is exactly what it was.
- **Counts how often a route is walked, in sessions** (same command; `--kinds routes,sessions --routes-from DIR`,
  not in the default kinds). A route's pattern is the own requests of its steps, in order; a session walked it when its
  requests contain the pattern in order (anything between; `--max-gap SECONDS` bounds the time between two of them). The
  map shows "N visitors (sessions) walked it, W times in total, of which F failed (status 400 or more)" (3xx are
  counted apart as redirected; a route whose last step makes no request of its own says the success is not checked). The session is the value of `session.id` (`--session-attribute`) on the
  service's server spans, read by trace search; **every slice is exact or the section is refused**: the spans read must
  equal the metrics count of the same selector (a second in which Tempo's search is short, because it keeps one part of a
  trace stored in several blocks, is read from the whole traces). Session ids stay in memory: the file holds counts, and
  the ids and start times of the runs the patterns came from (the map refuses numbers from other runs). Requests without
  a session are counted per call (a route whose call has some says "at least"); a route with no request of its own gets
  no number, with the reason; routes with one pattern say that traffic cannot tell them apart and that the number is the pattern's. A click that only
  goes back to an earlier state of the same page is not a step of a route; steps read "Open page /cart" / "Click Add To Cart";
  a link with no name is named by its address. **Limits:** a session counts on
  every route it matches; a walk counts only inside the period; the order of requests that start within 5 ms of each other
  (one page load) is the clock's; in generated load a session is the generator's user, not a visit.
- **Counts the load of services, databases and queues** (same command; `--kinds
  routes,services,databases,queues`, all by default): requests each service
  handled (checked against the client spans of the services that call it; the
  callers are found from metrics, so a caller of one request counts as surely as one of ten
  thousand, and calls that cannot be attributed to a service are listed as unresolved,
  with their count; requests with no parent span are a named line and stay in the
  total, and a difference inside the tolerance is named in the row),
  calls to each database (`db:system@address`, per calling service; no
  independent check) and messages published and consumed per queue. A client span
  that names no target is attributed to the host of its URL; what has no host is
  shown as unresolved. A count that cannot be established is left out and the
  file says why. **Limits:** a service whose callers cannot be told apart in the
  metrics, or whose callers' spans do not add up to its requests, is left out (on
  the demo: `flagd`); a service called only from outside the application has nothing to be
  checked against. `map --heat` shows each component's load in words with its
  rank (entry services say "entry"; the rest are ranked among themselves), a
  neutral bar, every caller with its count inside a database box, the gateway
  marked, a line for every database call and for every queue from its producers
  and to its readers, and, as a group of its own on the map, what has traffic and
  no crawled step reaches. The lines from the steps to the services every page
  uses are hidden until a button shows them. The busiest service after the entry
  services, the busiest database and the unreached services are the first key
  findings.
- **Runs scripted multi-actor scenarios** (`flowscout handoff`, or the
  step-by-step builder in the local UI) for workflows no single
  autonomous persona can complete alone — an admin
  approving a request a different, ordinary user just submitted, then
  that SAME user (same live session, not just the same persona name)
  continuing on into whatever the approval unlocked. Each step names
  its persona and either a direct URL or a bounded, genuinely
  autonomous search for a state matching some text (exercising the
  admin's own real navigation, not told the destination); a value
  captured from one step's URL (e.g. a request id) can be substituted
  into a later step, and a step can hand off into full, ordinary
  crawling from wherever it lands. **Known limitation:** nothing in
  this reads an email inbox — a flow gated behind "click the link we
  emailed you" cannot be automated by this or any part of FlowScout;
  it stalls there and reports it honestly (a checkpoint) rather than
  faking success. See `ROADMAP.md`'s "Multi-actor handoff scenarios"
  entry.
- A **local operator UI** (FastAPI + vanilla JS, no build step) to
  configure and run crawls, attach a TCMS export, and browse reports —
  or drive all of this from the CLI / a CI job instead.

## Install

**Not yet published to PyPI** — install from source:

```bash
git clone https://github.com/igorakymenko-create/FlowScout.git
cd FlowScout
pip install -e ".[dev]"
playwright install chromium
```

The `playwright install` step downloads a Chromium build (~150 MB) —
it's a one-time setup, not a FlowScout-specific quirk, but it's easy to
miss and the first run will fail without it.

## Try it in 30 seconds

No config to write, no site to pick — this repo already ships a
working example against [saucedemo.com](https://www.saucedemo.com/), a
public practice site built for QA automation, plus a real 10-case TCMS
export for it (`fixtures/tcms_saucedemo.csv`: login, add-to-cart,
checkout, sort, logout, an invalid-login negative case, and more):

No key is needed: this config leaves
[embeddings](#embeddings-off-by-default) off, so the crawl runs entirely
locally and the test cases are **not compared** by meaning (the report says so
for each one). To see them matched, put your own `GEMINI_API_KEY` in
`.env.local` and set `"embeddings": {"enabled": true}` in the config.

```bash
flowscout crawl --config configs/saucedemo.json --out runs/demo \
  --tcms fixtures/tcms_saucedemo.csv
```

Open `runs/demo/report.html` when it finishes — the flows the crawler
found; with embeddings on, each one matched against those 10 test
cases and marked similar in text (not coverage) or listed with no test found; only what you confirm is covered.

## `handoff` exit codes

| Code | Meaning |
|---|---|
| 0 | Every step of the scenario was carried out. What an `explore` crawl finds after a step does not change the code |
| 1 | A step was **rejected** (by the browser, the page or the server), and nothing else |
| 2 | The command could not do its work: bad arguments, an unreadable or invalid config or `.env` file, or an error of FlowScout itself (before the scenario or while writing the reports) |
| 3 | The run did not finish (the browser closed), or never reached the application |
| 4 | A step was **blocked** by the network guard |
| 5 | A step had **no effect** |
| 6 | A step **errored**: its page or button was not found, `capture` or a captured session failed, an unknown persona, or an exception |

With 1, 4, 5 and 6 the scenario stops at that step and the reports are written.

## `crawl` exit codes

| Code | Meaning |
|---|---|
| 0 | The run finished and, if `locales` is configured, the locale check passed |
| 2 | The command could not do its work (bad arguments or config, an error of FlowScout itself) |
| 3 | The run did not finish (the browser closed, a stop), or never reached the application |
| 7 | The run finished, and the short **locale check** failed (see "Locales" below); the crawl itself is fine |
| 8 | The run's primary locale is not the one the baseline was taken in: **nothing was compared** and the state was not changed |
| 9 | A flow of the baseline **failed**: its recorded path was tried and a step raised (see "failed" above). `handoff`'s own codes win over it |

`missing`, `changed` and `new` do not change the exit code (0): read them in `change_report.json`. A script that
counted only `summary.missing` should count `summary.failed` too. With `--no-state` nothing is compared, so there is
no 9. A control that is gone from its page is never tried, so it reads `missing`, not `failed`.

3 wins over 8, 8 over 9 and 9 over 7. A run with `--no-state` still gives 7.

## Locales

A site with `/en`, `/ua`, `/ru` pages is three sites to a crawler. One locale is crawled in full; the others get a
short check only:

```json
"locales": {
  "patterns": {"en": "/en", "ua": "/ua", "ru": "/ru"},
  "primary": "en",
  "switcher_labels": {"ua": "UA", "ru": {"label": "RU", "role": "button", "selector": "header"}}
}
```

- `patterns`: the path prefix of each locale (at least two). `primary` is optional: without it the crawl uses the
  locale the start page opens in for a first-time visitor (the report says which, and the browser language); with it the
  crawl is **pinned** there, starting at that locale's prefix.
- A link whose URL is in another locale is not followed. A control that is not a link (a button that switches the
  language) is not followed when it is named in `switcher_labels`, and **only** then: the label is matched together with
  the element's role (`button` and/or `link`, both by default), never as plain text, and exactly. `selector` (optional, a
  CSS selector, per locale) limits it to the elements inside it, for a label that appears twice. A control that leads out
  of the primary locale and is not named is counted, not followed, and the console and the report say so: name it.
- URLs with no locale prefix (`/contact`) are crawled as usual.
- **The check** (at the end of a finished crawl, in an anonymous browser context under the same network guard, GET only):
  for each page of the primary locale that opens without signing in, the same path in each other locale must answer 2xx
  and stay in that locale (a failure), or land on another path of it (a warning); the switcher of every other locale is
  pressed on the start page and one more page, and must be found exactly once and lead into that locale. A switch that worked only on a second click is reported ("needed a second click": a visitor who clicks early sees the same nothing); it is a warning, not a failure. `hreflang`
  alternates that disagree with the patterns are listed (a hint, not a failure). Pages behind a sign-in are listed as not
  checked. A failure makes the exit code 7.
- The baseline remembers the primary locale. A run in another one is not compared (exit 8) and `state rebase` refuses it
  unless `--allow-other-locale`. After a rebase, baseline records that end in another locale are dropped with the reason
  kept in the state's `dropped_log` (if one has a TCMS link or an approval it becomes an orphan instead); until then they
  read "not reached (outside the primary locale)", never "missing".

## Query values are not written down

A query value is about a person or a session (`?name=ivan`, `?next=/checkout/<uuid>`, `?token=...`), not about the
application. By default **every value becomes `*`** in URL patterns, `flows.json`, `state.json`, the change report, the HTML
report, drafts and the console. Kept: the value of a key on the allow-list (built in: `tab`, `page`, `sort`, `lang`,
`view`; add yours with `"query_allow": ["filter"]` in the config), and a value that is a path, which says where the page
leads and is kept as a path (`next=/checkout/*`). Short words are not kept: `?name=ivan` is personal data. Your own
`start_url` and the `config` block stay as you wrote them. A value that changes at every request therefore no longer makes a
new state each time; and a key whose values are really different pages (`?section=...`) has to be named in `query_allow`.
(`page` is on the list, so the pages of a pager are separate states, up to the limits.)

## Baseline and check runs (`--no-state`)

Every `crawl` / `handoff` is compared with the previous runs of the same
project and then **recorded into** `projects/<project>/state.json`: that
file is the baseline for change detection (and holds confirmed TCMS links
and approvals). A run you only use to *look* (trying FlowScout on a real
configuration, a trial run in CI, checking a fix) must not move it:

```bash
flowscout crawl --config configs/my-app.json --out runs/check --no-state
```

`--no-state` compares nothing with the baseline and records nothing into
it. Without it, a trial run on a real config changes the baseline for good.

Two related behaviours: a run whose start page never loaded is reported as
NOT COMPARED, is not recorded, and exits with code 3 (like an interrupted
run); and when the previous recorded run was made by another FlowScout, change
detection says so, because some of the differences may then come from the
crawler and not from the application. "Another" means different CODE of the
crawler side (`crawl_hash`: a hash of the package's source files without the
modules that only show a finished run: the map, the report, generated tests;
the whole-package `code_hash` is recorded next to it): a commit that only
touches `ROADMAP.md`, `README.md` or one of those view modules raises nothing.
A record written before `crawl_hash` is compared by the whole `code_hash` and
the note says "an older record, compared by the whole code". A
different Playwright or browser version is reported on its own ("the browser
differs"). The baseline's own build is kept apart (`baseline_built_by`, set by
`state rebase` or by a project's first run) and named in a separate
information line when it differs. A record written before the hash is
compared by commit and says so.

### Re-taking a baseline without losing your confirmations

After a crawler fix (or a big application change) the old baseline compares
badly. Deleting `state.json` also deletes your confirmed TCMS links and
approvals; `state rebase` does not:

```bash
flowscout crawl --config configs/my-app.json --out runs/check --no-state   # 1. a check run, baseline untouched
# 2. read runs/check/report.html: is it a normal run? (a slow or unreachable server is not)
flowscout state rebase --from-run runs/check                               # 3. the PLAN: nothing is written
flowscout state rebase --from-run runs/check --apply                       # 4. make it the baseline
```

The plan says what is kept, what is dropped (with examples) and what is
**orphaned**: a confirmation or approval whose flow this run did not find
again. Orphans are never deleted silently. `flowscout state orphans --project P`
lists them with suggested flows (from gap analysis if you pass `--tcms`, from
the same end page and actions, or from similar text); settle each with
`flowscout state resolve --project P --identity OLD --to NEW` or `--drop`.
`--apply` first copies the old file byte for byte (`state.json.before-rebase-...`).
A run that did not finish, found no page, belongs to another project or
start URL, or used other personas than the baseline is refused (flags override
the last two); narrower limits are shown as the first line of the plan.

## Quickstart

Write a run config (see `configs/saucedemo.json` for a working
example against the public saucedemo.com practice site):

```json
{
  "project": "my-app",
  "start_url": "https://example.com/",
  "credentials": { "user-name": "standard_user", "password": "secret_sauce" },
  "limits": { "max_depth": 6, "max_breadth_per_state": 8, "max_states": 60, "max_flows": 60 },
  "allow_mutating": true,
  "allowed_domains": ["example.com"]
}
```

### Who signs in, and who is a guest

A persona (an entry of `personas`) needs a value for each of its credentials, or has to say it is a guest:

```json
"personas": [ { "name": "admin", "credentials": { "password": "${ADMIN_PASSWORD}" } },
              { "name": "visitor", "guest": true } ]
```

A named persona with no credentials or with an empty value stops the run before a browser starts. A guest with
credentials is an error too. A config without `personas` is one unnamed persona and runs as before; `"guest": true`
at the top of the config declares it.

A form with a password field is a sign-in form. Nobody sends it with made-up values unless the persona is a declared
guest: where a value is missing, the control is listed as not pressed, "no credentials for this persona". A guest's
step says which fields got made-up values. Other forms (search, contact, checkout) are filled as before.

### Credentials are not written down

A value under `credentials` (also `personas[].credentials`, `payment_sandbox.fields`) is typed into the page and
never written to a report, `flows.json`, `state.json`, a test draft or the console, nor sent to the embeddings
provider. A marker stands in its place, and step labels name fields only. For a real site, do not put the secret
in the config at all: name an environment variable (set in the shell or in `.env.local`).

```json
"credentials": { "user-name": "${SITE_USER}", "password": "${SITE_PASSWORD}" }
```

`rerun`, `state rebase` and the web UI's resume take the values from the config file `flows.json` names, or from
`--config`; without them they stop and say which are missing.

A short plain value (`Admin`, a CVV) is replaced only in URLs, dialogs and error messages, because it is also an
ordinary word of the page; a value of one or two characters only in the config. Screens or titles that show such a
value keep it.

Then either:

```bash
flowscout crawl --config configs/my-app.json --out runs/my-app \
  --tcms my_export.csv
```

The export is read as UTF-8 (in Excel: Save As, "CSV UTF-8"); for any other encoding name it with
`--tcms-encoding cp1251` (web API: `tcms_encoding`). Commas, semicolons or tabs are read; which one is told by the
header line. A file that cannot be decoded, or with one case id on two rows, is refused with the reason before the
crawl starts, never read as broken text.

A case or a flow is **covered** only when you have confirmed it (`flowscout confirm`). With embeddings on, close wording
is shown as **similar**: not checked, and not coverage.

...or start the local UI and do the same thing through a form:

```bash
flowscout serve
# http://127.0.0.1:8787
```

The page runs what is saved, shows how far the run is, and has a Stop button. Closing the page stops nothing. A run
that was stopped, failed or was interrupted by the server closing is never recorded into the baseline. One run of a
project goes on at a time (the command line is not part of this: do not run the same project there meanwhile).

In the UI a password is never typed: the field takes the **name** of a variable (`SITE_PASSWORD`), and the value goes
into `.env.local`, which is read again at each run. A saved config that still holds a plain value keeps it in the file;
it is not sent to the page. A setting the form has no field for is kept when a config is loaded, started and saved.
"Saved baseline" decides whether a run only compares with the project's baseline (the default on the page) or replaces
what later runs are compared with; a project with no baseline takes its first run. The server answers only its own page;
a script sends no `Origin` header and is answered as before, but it too gives variable names, not passwords, and
records its run unless it asks for `?baseline=check`. Everything in `configs/` is ignored by git except the public demo
configs.

The UI is a **local, single-operator tool by design** — no auth, no
multi-tenant isolation, reads/writes files on the machine it runs on.
It is not meant to be exposed on a public network; see `ROADMAP.md`.

### How a replay finds what was clicked

An element with a `data-test`, id, link target, `alt`, `aria-label` or title is
found by it. One known only by the text it shows is found by its role and name
(button "Login"), else by that text inside an element of the tag that was
clicked. A heading with the same words is never clicked in its place; if nothing
of that kind is there, the step fails as "not found". When several elements of
the kind show the text, the replay takes the one at the recorded position, and
the report and the drafted test mark the step "positional": adding such an
element to the page can move the click.

## Verifying a baseline: `--state-readonly`

`flowscout crawl --state-readonly` (also `handoff`) compares the run with the project baseline, writes the change
report (`state_recorded: false`) and records nothing: every file of `projects/<slug>/` stays byte for byte as it was.
It cannot be combined with `--no-state` (which compares nothing).

## A run that a limit cut

When `max_flows` or `max_states` stops the walk, the run is incomplete and every
report of it says so: "incomplete run — missing flows were not checked".
Baseline flows it did not find are `not_reached`, never `missing`. Raise the limit
until the walk ends on its own.

A flow absent because of any other limit (`max_breadth_per_state`, `max_depth`,
`max_states`, the excursion depth, the sampling of a long choice group, the repeat
cap) is `not_reached` as well, named with the limit. It is decided from what the run
recorded as withheld, not guessed: the baseline flow's steps are walked along what the
run did, and the first step it did not take must have been withheld because of a
limit. A flow the site no longer offers, or one withheld for another reason (a
mutating action, an excluded pattern), stays `missing`. `state rebase` keeps what a
run did not reach, with its TCMS link, instead of dropping it.

A baseline flow whose recorded path was tried and **failed** (a step raised: the control was not there on the replay,
a click did not go through) reads as `failed`, with the step and the error: never `not_reached`, `changed` or
`missing`. Nothing says the application changed, so the baseline keeps the flow as it was, also when another path to the
same result stood in for it, and `state rebase` does not drop it. A feature that broke for good reads `failed` on every
run: the console line counts these, and how many are confirmed test cases.

## What a state is, and what gets clicked

A state is the page's address and the controls on it, wherever the page happens to
be scrolled. A control covered by something else (an open menu panel, a pinned bar)
still counts; only a full-page overlay takes what is behind it out. Whether a
control is **clicked** is a separate question: if it is covered where it stands, it
is scrolled to the middle and judged there, and listed as obstructed only if it is
still covered. Content that appears only after scrolling (lazy or infinite loading)
is not covered by this.

`limits.second_pass: true` (default off) adds a pass after the walk: each control
that `max_breadth_per_state` cut and that was clicked nowhere in the run is tried
once, on a replay of the way to its page; the page it leads to is not expanded.
The same rules apply as in the walk (risk, depth, locale, network guard,
`max_flows`, `max_states`). The report's "Left untried" block names every cut
control that was not clicked, with the reason.

The same pass then takes the pages the walk first found at `max_depth` and never
expanded. Each untried control there is tried once by the shortest known route of
fewer than `max_depth` steps (made of steps that already passed, up to three
routes), and only if the page at the end of the route has the same fingerprint as
the one the control was seen on; otherwise nothing is pressed and the reason is
listed. A fingerprint describes a page's structure, not its contents: a cart with
other items in it counts as the same page. The flow records the route walked and
is marked as reached by a shorter path.

With `allow_mutating`, a page's submit button that changes something is not cut in
favour of links: up to two per page take the place of the last other controls kept
(the browser's own `button.type` decides, so a `<button>` with no type inside a form
counts). Whatever limit stopped it, a submit or state-changing control that was never
pressed anywhere is named at the top of the report and in the console. Controls
withheld for safety are not in that list; the safety register has them.

A flow that `max_depth` cut after every step passed **stops at the crawler's depth
limit**: it stays `blocked`, and is still drafted by `codegen`, compared by `gap`,
replayed by `paths` and recorded in the project state (marked `stops_at`). A flow with
a failed step is none of these.

Every run records where its time went. `flows.json` has `ms` on each clicked step
(from the click until the page stopped changing, the `stable_quiet_ms` window
included) and a `timing` block with the totals and one row per step, replays
included. The report's "Slowest steps" block shows the ten slowest.

**One wait, everywhere.** After every page load and every step, replayed or final, the crawler waits until the
requests it started (XHR and fetch to `allowed_domains`) are answered and the page has stopped changing
(`limits.stable_quiet_ms`), at most `limits.api_wait_ms`. Event streams, websockets, other hosts and the app's own
telemetry are not waited for. A request still unanswered when the ceiling is reached is not waited for again in that
run (by method and path template), and the console and the report name it.

**Fields and places.** `flows.json` also records, for each state, the visible form fields (`fields`: type, label,
required, form; never a value, no hidden inputs, none inside a `data_regions` block) and, for each control and each
pressed step, where it sits (`places` / `place`: landmark, nearest heading, configured regions). They describe the page
and change no identity. A draft of a form that was never filled names its fields. In a run made before this they are
`null`, which means "not recorded".

## What no test was found for

```
flowscout scenarios --run runs/shop --cases cases.csv --config configs/shop.json
```

Lists the functions the crawl found, at the top of `report.html`, and with your cases the ones no test was found for:
one row per function, with its page (a link), the ids of the test cases that seem to test it or **no test found**, and
"needs sign-in" where that is so. A function is what
changes something: code decides what is listed, an AI model groups it, names it and places your cases in one request,
and nobody has checked that reading. No case is run. A case that only checks a result, only leads there or stops before the last step
does not count as a test. Under the table: every case that tests nothing, once, with why, so that all your cases are on
the page (one that is not is named as missing), and, unless the crawl is seen to have signed in, a line saying so.
Without `--cases` there is no test column. The site is not opened, unless you ask for routes.

Under the table, always: what the crawl did not open (how many controls, cut by which limit, in which parts of the
site) and, by name, the controls withheld by a safety word. So the table is never the whole site.

`--routes` (off by default; **experimental, unreliable on large sites or shared data**) opens a browser and, for each
function with no test found, replays one short way to it and adds it to the table. A way is shown only after it was
walked again; a row without one has the page link only, and a line under the table says how many were verified.

A case you know tests a function can be set by hand; the row then says "(by hand)":

```json
"scenarios": {"assign": [{"case": "TC-7", "control": "Save", "heading": "Edit Profile"}]}
```

The model is off until the config says `"scenarios": {"enabled": true, "provider": "gemini"}` (optional: `model`,
`api_key_env`; the key is `GEMINI_API_KEY`). It is sent the names of what changes something, page paths, what was seen
after a step (configured values masked, typed values never) and your cases; a free tier may use what is sent.
`--show-request` writes it to a file and sends nothing. Without a model or a key you get the plain list, ungrouped. When
the model cannot answer, for example at its daily limit, no table is shown. An answer received is kept and not asked
again.

The crawl records on each step what it needs for this: the names of the cookie and storage keys the step changed (never
a value; a key that any load of the page rewrites is left out. For that, an address where something was stored is loaded
twice more in a separate browser context holding a copy of the session, with GET requests only), a downloaded file's
name pattern and type (the file is not kept), and whether a choice was already picked when the page loaded. With a
`paths.json` in the run folder, what its replays saw change is read too, so an order that also goes through with an
empty cart is named as a finding; without one that finding cannot appear. A run made before the recording existed says
so on the page. Not listed: a change that leaves nothing in a request, in the browser's storage or in a file.

## Regions of a page that hold data

A feed, other visitors' records, a block the site picks at random: such controls
change from one visit to the next, take places of `max_breadth_per_state` and split
one page into many states. Name them by hand, with CSS selectors (never guessed):

```json
"data_regions": ["#activity-feed", ".recommended"],
"no_click_regions": ["table.records"]
```

The two settings are separate, and one does not imply the other.

- `data_regions`: the controls inside stay **out of the fingerprint**, and are
  explored **after every other control** of their state. They are still clicked
  (a record opened from a list is still a flow).
- `no_click_regions`: the controls inside are **not clicked**, and are listed as
  skipped with that reason. They stay part of the fingerprint, unless they are in a
  data region too. This loses coverage; say it only when you mean it.

The report and the console say how many elements each selector matched and how many
controls it took, and warn about a selector that matched nothing in the whole run (or
is not valid CSS). Without these keys nothing changes.

`flowscout paths` reads `data_regions` too: what stands inside them is not compared
between two replays and not listed as having appeared or gone, and an item seen only
there is no proof that a path carried it (a recommended product is not a bought one).
A UUID, such as an order id, is compared as "a UUID". Other ids that change on every
load, such as a numeric order number, are not recognised: a path whose page shows one
is not confirmed.

## A login check, where a baseline cannot hold

Some sites change what a crawl finds by themselves: `configs/orangehrm-demo.json`
points at a public demo that every visitor edits, and two runs of the same build
list different flows. Such a site is checked, not baselined:

```bash
flowscout crawl --config configs/orangehrm-demo.json --out runs/orangehrm-check --no-state
python checks/login_reached.py runs/orangehrm-check --config configs/orangehrm-demo.json
```

The config's `login_check` names the form's button and the pages that must be
reached after signing in. Exit 0 is a pass, 1 a failure (the form was not
submitted, the run stayed on the sign-in page, or a page was not reached), 2 no
result (the start page was never read). Keep `--no-state`: this project's state
is not a baseline.

## Checking links (`flowscout links`)

```bash
flowscout links --run runs/my-crawl
```

Asks for every link of the site that the crawl recorded, by GET, and writes `links.json` into the run. It clicks
nothing and changes no baseline. Reported apart: **broken**; **works by click, fails when opened directly** (the crawl
did reach that address inside the app, but a bookmark or a shared link gets an error); refused (401/403); no answer.
Five or more links of one folder with the same verdict are printed as one line (`/download/*: 38 links`);
`links.json` keeps every one.

It does not ask for: links leading off the site, addresses under an `exclude_patterns` entry, links the crawl itself
would not follow, addresses that look like signing out or deleting, and addresses with a query value the run did not
record. A GET can still act on a badly built site: the same is true of the crawl.

Defaults: 2 requests per second (`--rate`), at most 200 links (`--max`), 15 s per request; a 429 answer stops the
check and the rest is listed as not asked. Redirects are followed and are further requests. The session is the config's
`storage_state`, else the run's own sign-in step is repeated (first persona); the output says which, or that it was not
signed in. The links are those the crawl saw: on a site whose content changes, a link may be gone by the time of the
check.

## Wizards on one address

A wizard that changes its content and keeps its URL is walked by what happens, not by words. A press is a step when the
address stays, the control is no link, and the heading or the choices of its block are replaced while there is still
something to choose or write; a menu that opens or a button that renames itself is not. All steps count as one step of
`max_depth`; the control that led on may be pressed again at each step and is not cut by `max_breadth_per_state`;
`limits.max_wizard_steps` (12) bounds them, and a step seen before ends the chain. Two steps built alike have one
fingerprint (the question is text), so where that happens the later step's also takes its headings and control labels,
masked; text that changes by itself is read twice and left out. No other fingerprint changes.

Before any press, place says which button may lead on: on a page with a choice group (two or more radios,
checkboxes, tabs or choice tiles; not a dropdown), a button that follows the group in its block is kept under
`max_breadth_per_state` the way a form's submit is (it takes the last kept place, at most two per page). Links and menu
buttons never are, and nothing safety withholds is.

A step is walked twice. First as the page is: the button is pressed with nothing chosen. If that led to a new step,
each choice is then tried followed by the same button; if it did nothing, the first choice is chosen and the button
pressed again (never for a button that changes data). A value chosen on the way is no step of `max_depth`, but every
such pair is one more flow.

Limits: steps that differ only in plain text are still one state; a required choice the
page does not mark as `required` is not chosen before the press.

## `allow_mutating: false` and the network guard

**`allow_mutating` is `false` unless the config says `true`.** This changed on 2026-12-28: before, a config without the
key was run as `true`, with the guard off, although this section promised the opposite. A config that relies on the
old behaviour has to say `"allow_mutating": true`. The console and the report say which value was used, and when it was
the default; a run saved earlier keeps showing what was true for it. The default of `limits.max_depth` is 6, for the
command line and the web form alike (the form used to fill in 4).

With `"allow_mutating": false` nothing that can change data leaves the browser. This is enforced at the network, not
by reading button labels (a label is in any language): every request whose method is not GET, HEAD or OPTIONS is
aborted, to any host, whatever sent it (a form submitted by navigation, `fetch`, a beacon). Service workers are
bypassed. Each blocked request is recorded in the run (`network_guard` in `flows.json`, and `blocked_requests` on
the step): method, host and path template, how often, in which step; never a query string, a header or a body.
A step whose own request to the app's domains was stopped reads `blocked`, whatever was clicked: a form's button or any
other (a `ping` or a telemetry export does not count). The request is the one seen while the step was waited for, so a
background POST of the page that happens to fall into that window is counted to the step.
A second layer, by structure (not words), does not click what may send data: a button of a `<form>` is safe only if
the form says `method="get"`; with no method, `post`, `dialog` or anything else it is withheld, and so is a button of
a form-like container the page built itself. An allow-list entry opens a `<form>` (for one with no method, name
`POST` and its action or the page's path); it does not open a form-like container, whose endpoint cannot be told from
the page. A block outside a `<form>` that asks only to choose (radios, checkboxes, selects: no field to write or
attach, here or around it) is not taken for a sender: its button, a wizard's "Next", is pressed, with the network guard
on. **The guard does not cover WebSockets**, so a page that sends over one is not stopped there. Before a press, a
required checkbox is ticked and a required radio group gets its first option; the step's name says "ticked by
FlowScout", a consent box among them. So search and filter forms without `method="get"` are not submitted either. WebSockets are not governed by the method: the connections that were
opened (host and path) are listed in the summary, not blocked.

Words are still read as a third check: a control named "pay", "delete", "add to cart" and the like is not pressed.
On a plain link of the site the words for getting something ("buy", "pay", "purchase", "subscribe", "donate",
"upgrade", "checkout") name the page it opens, so the link is followed ("Sign in to buy"); the words of acting on data
withhold a link too. A card or a tile inside a `<form>` that shows its own send button is pressed as a choice: the
form is not filled in for it and it is not recorded as a submit.
A word does not withhold a value of a group. A radio button or a tab is one by its role. A plain tile has to show it:
before the walk skips it for a word, a copy of the page presses two of its neighbours that no word withholds, and the
second press must take the mark off the first, leave the others as they were, send nothing and stay on the page. A
group of two cannot be shown so and stays withheld. "Log out" and "unsubscribe" stay withheld whatever they are.

A read-only `POST` (GraphQL, a flag evaluation, a search) is blocked too and loses its flows. Open one endpoint at a
time in the config; every entry names ONE method, ONE host and ONE path template (as the run record shows it, ids
as `{id}`), a wildcard is refused when the run starts, and the run summary says how many requests each entry let
through:

```json
"network_guard": { "allow": [
  { "method": "POST", "host": "localhost:8080", "path": "/flagservice/flagd.evaluation.v1.Service/ResolveAll" }
] }
```

The entries are for the whole run, not for one step. A login is a POST: either list its endpoint, or log in once and
pass a `storage_state`.

## Embeddings (off by default)

Semantic dedup and TCMS gap-matching compare texts by meaning through an
**external** service. It is off unless the run's config says otherwise:

```json
"embeddings": { "enabled": true }
```

**On the free Gemini tier, the texts sent may be used by Google** to improve its products, and human reviewers may
read them ([Gemini API terms](https://ai.google.dev/gemini-api/terms); other rules apply in the EEA, Switzerland and
the UK). Turn the switch on only for texts that may be used that way, or use a key with billing enabled. The console
says so when a command first sends texts.

A key in the environment alone turns nothing on. The key is **your own**: copy
`.env.example` to `.env.local` and set `GEMINI_API_KEY=...`. With the switch on
and no key, a crawl goes on and says that flows were not compared by meaning; a command that has to match test
cases (`gap`, `--tcms`) stops before a browser starts.

**To whom:** Google Gemini (`generativelanguage.googleapis.com`,
`batchEmbedContents`), under the terms of your key. Gemini is the only provider
active; OpenAI and Voyage AI support is in the code but paused, never verified
against a real call.

**What is sent:** for dedup, each unique flow as "On <page name>: <action
label>" chains. For gap analysis, the action and navigation texts, labels of
controls the crawl skipped or never reached, error messages, and the titles and
steps of your TCMS export. Labels carry the application's own words (buttons,
links, product names, options), so **page texts of the crawled application
leave the machine**. Configured credential values are replaced first; other
personal data shown on a page is not.

**What is lost when off:** flows that mean the same but end in different states
stay separate unique flows (against a baseline taken with embeddings on they can
show up as new), and TCMS test cases are not matched by meaning: flows and test
cases are reported as **not compared (embeddings off)**, never as gaps or as not
found, and their counts are empty rather than zero (confirmed links are kept). Structural and state-convergence dedup are local and always available.

The switch is read from the run's config, saved in `flows.json`: `gap`,
`codegen --tcms` and the web upload on a run made with it off send nothing. The
report header says whether the service was used, which one, and how many texts
went to it (`codegen --tcms` and `state rebase` do not rewrite the run; they
say so on the console). `semantic_dedup.enabled: false` still turns off dedup
alone.

## Settings: what the page's hints do not say

The web page gives every setting a short hint. These are the details behind some of them.

- **`allowed_domains`**: an entry without a port (`localhost`, `example.com`) allows that host on any port; an entry
  with one (`localhost:8080`) allows exactly that. `exclude_patterns` are matched against page addresses, not against
  anchors inside a page (`#faq`).
- **Filling forms**: a name under `credentials` matches a field whose `name`, `id`, `placeholder`, `data-test` or
  `data-testid` contains it, whatever the letter case. `user` matches `user-name`, but `user-name` does not match
  `username`. A field nothing matches gets a made-up value (not in a sign-in form, see "Who signs in").
- **"breadth limit exceeded"** in a report: the page had more buttons and links than
  `limits.max_breadth_per_state`. Links and buttons of the header, navigation and footer that neither change data nor
  choose a value are not counted against it.
- **Questionnaires without a form** (`allow_mutating` off): a button whose form is sent by a script is normally held.
  It is pressed on a step-through page: two buttons that move between parts (next, previous), or a progress mark and two
  such buttons; the fields beside it empty, no file chosen, no password or payment field, no open WebSocket. Nothing is
  typed, the guard stops whatever tries to send, and the report lists these buttons.
- **Header, navigation and footer**: a link there with an address is pressed once, and once more after a step that
  sent data (an answer the app only keeps in the browser starts nothing again; again if the walk later meets it on a shorter way); a link to the page it stands on is not pressed. A
  button there is pressed on each page, and what it opens is walked once per set of controls. Everything the start page
  offers is pressed before any of it is walked further. The report lists the presses that were not repeated.
- **Users**: each persona has the page and path budget to itself; one does not use up another's.
- **Handoff steps**: a value captured from an address (`capture`, for example `/requests/(\d+)/done`) is written as
  `{name}` in a later step's address or search text; `storage_state: "{name}"` resumes the session an earlier step
  saved with `capture_session`. `action` is the exact label of the control to press.
- **`mock_clock.fast_forward`** takes `90s`, `30m`, `2h`, `30d`, a number of milliseconds or `HH:MM:SS`.
- **Outside services** (`excursion_domains`): wildcards are allowed (`*.stripe.com`). There only form controls and
  buttons that move a flow on (pay, continue, confirm) are pressed, not plain links.

## The map: two views in one file

`flowscout map` writes one HTML file with two tabs. **Routes** (opens first) answers "what paths does the application have":
every route the crawler found as a row of steps, left to right, with the services each step touches (by name), its own
production number, its fault colour, and the sessions that walked the route where traffic can tell. **Architecture &
load** answers "what carries the load": services, databases and queues in layers by call direction (entry on the left),
the load of each in words, who calls whom, the fault test made on each component, and the services seen in traffic that
no crawled step reaches. Clicking a component lists the routes and steps that touch it and opens Routes with those steps
lit; clicking a step lists its services and opens Architecture with them lit. The tab and the selection are kept in the
address (`#arch/service:cart`). A line `A → B` means A calls B, so A depends on B (to a database or queue: A uses it). Services are plain boxes, databases cylinders marked "database", queues rounded boxes with slots. Selecting a component lights every line of it, also to the services seen only in traffic, and its panel lists them; the count of a selected line is drawn where no box covers it. Nothing is scaled down: the page scrolls sideways when a view is wider than the window.

**What if X fails.** The map opens with no failure shown: no fault colour, no outline, no ranking of routes. The panel of every component in Architecture has "Simulate failure of X". It marks what *can* be
affected, never what will: a dashed violet outline (no fill: filled colours are what a fault test showed) on the boxes
that depend on X, tagged "direct", "one hop further" or "two or more hops", the lines that carry the failure, and, in
Routes, the steps whose footprint holds X and the routes with such a step. The graph is the map's own lines: if B fails,
everything that calls or uses B can be affected, and what depends on that; a queue decouples (a failed consumer affects
nobody upstream; a failed queue affects its producers and its consumers). A step is marked only when its footprint holds
the failed component, or when a call its page made leads to it ("via page data", dotted); a step with no backend request (counts as not affected) and a step whose
footprint was not read is said apart ("expected to keep working, except K steps whose footprint could not be read"). A route with no step that reaches the component says "expected to keep working". The failure panel also names the failed component's own dependencies as not affected. The page says when the graph may be incomplete
(client calls that could not be attributed to a service). One failure at a time, kept in the address (`&fail=...`); a
component that was also fault-tested shows the prediction against the test: predicted and confirmed, predicted but not
affected, affected but not predicted, not testable.

## Accepted maps: keep the runs behind them

A map is drawn from runs and a traffic file; a map drawn from other ones shows other steps. Its header ("run details")
says which runs (kind, project, run id, start, flow count) and which traffic file (name, sha256, whose requests, how it
was read) it was drawn from, and the same is in the page's data (`inputs`).

When a map is **accepted**, keep what it is drawn from in `accepted-maps/<name>/`, not in a temporary folder:
the run folders (`crawl/`, `handoff/`), `traffic/<file>.json`, the map's `.html` and `.png`, and a `MANIFEST.md` that lists
every run (project, run id, start, flows, sha256 of its `flows.json`), the traffic file (sha256, the read command) and the
`flowscout map` command that drew it. Everything in the folder is git-ignored except `MANIFEST.md`. The newest folder
whose manifest says "current accepted map" is the one to compare a rebuilt map with: draw the new map from the same
`--run` folders, and the steps must be the same. Current: `accepted-maps/otel-demo-c7/`.

**These folders are local only.** Git tracks nothing but `MANIFEST.md`; the run folders, the traffic file and the map
files exist only on the machine that made them, so they need their own backup (copy `accepted-maps/` somewhere that is
not this checkout). The manifest's sha256 values tell you whether a restored copy is the one the map was drawn from.

## Project layout

```
flowscout/         crawler, risk classification, dedup, gap analysis,
                    codegen, report rendering, web UI
                    (`routes.py` builds the routes both the map and the traffic
                    reader use; `keys.py` names a step, a route and a flow)
configs/            example run configs (start here: configs/saucedemo.json)
tests/              pytest suite
ROADMAP.md          the actual engineering log: what's built, real bugs
                    found and fixed via live verification, what's
                    deliberately not built and why
```

`ROADMAP.md` is not a marketing roadmap — it's a running record of
design decisions, live experiments, and real bugs caught by testing
against actual sites (saucedemo.com, httpbin.org, quotes.toscrape.com,
and others) rather than reasoned about in the abstract. If you want to
know *why* something works the way it does, that file has the answer
before the source code does.

## Status

Alpha. Built and verified against public demo/practice sites
(saucedemo.com, httpbin.org, quotes.toscrape.com) and one real,
unaffiliated third-party site during development (referred to as
"Site B" throughout `ROADMAP.md` — not named here since it wasn't a
demo site built for this kind of testing). No test suite existed for
most of this project's history — live verification against real sites
was the primary correctness discipline instead (see `ROADMAP.md`);
`tests/` now covers the parts of that discipline that fit a
deterministic, offline test.

## License

Apache-2.0 — see `LICENSE`.
