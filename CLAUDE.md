# Working on FlowScout: rules for any agent or contributor

These come from the review of this project; each one exists because it was broken once.

## Runs
- **Check runs use `--no-state`.** Any `crawl` / `handoff` on a real project config (not a test fixture) that is not a deliberate baseline (re)take must be run with `--no-state`; otherwise it is compared with and recorded into `projects/<slug>/state.json` and moves the real baseline. A rule kept only in someone's memory was broken twice.
- **Verification runs use `--state-readonly`.** A run that checks a baseline (after a merge, after a crawler change) compares with `projects/<slug>/state.json` and writes nothing into the project folder. `--no-state` compares nothing, so it cannot verify a baseline. Only a deliberate (re)take records into the state.
- Re-taking a baseline is not "run once more": the state is cumulative. Keep a byte-for-byte copy of `state.json` before touching one. Never delete a state that holds confirmed TCMS links or approvals without saying so.
- A run on a live site changes with the site: say what was measured, on which commit, and whether the site was healthy (a slow or unreachable demo is not a result).

## Process
- **Design first, in writing, then code.** For anything non-trivial: send the design (with what the operator will see) and wait for the reviewer's answer before implementing. Write expectations BEFORE an acceptance run, results after.
- **Tests are not decoration:** after writing tests, mutate the new branches and check the tests fail; red tests never get committed (`git config core.hooksPath .githooks`: the pre-commit hook runs the whole suite, in parallel, for anything but `.md` files).
- **A test that failed is looked into, never just run again:** keep the log, say what failed in the answer and in `ROADMAP.md`, find the cause.
- **Check a crawler change on runs that end by themselves AND on the standard config**, changing one thing at a time (see ROADMAP.md, "How a change of the crawler is checked"): under a flow cap any change that spends the budget differently changes which pages fit; a run that hits its cap is not evidence about coverage.
- Report outcomes as they are: a failed step, a skipped step, your own mistake, goes into the answer and into `ROADMAP.md`, not around it.

## Git
- **Merge with a merge commit only** (no squash, no rebase): `ROADMAP.md` cites commits by hash. The agent never merges a PR and pushes only when the user says so.
- Branch from `main`, not from an unmerged branch.
- After a merge: run `python -m flowscout.build_info --check` from `main` (it compares `build_info.crawl_hash()`, the hash of the crawler side without the view modules, with `verified_builds.json` at the root). The demo shop is a fourth project (`configs/otel-demo-shop.json`, project `otel-demo-shop-regions`): it is verified when its demo is running, and a run counts only if its "Place Order" was accepted by the server. When the demo is not running, the entry lists it under `not_checked` with the reason and `ROADMAP.md` says "not checked", never "checked". "Verified": no run, and `ROADMAP.md` gets "code hash unchanged at merge commit X". "Differs": make one verification run per project from a clean worktree with `--state-readonly` (byte copy of the project folder first anyway); then add an entry to `verified_builds.json` (crawl hash, commit, date, counts per project) in the same commit as the `ROADMAP.md` line, and rebase a baseline only if the differences, once analysed, call for it. The line reads "baselines rebased at merge commit X", "baselines checked, no rebase, at merge commit X" or "code hash unchanged at merge commit X". A verification run that shows differences is never discarded and re-run: the differences are investigated and written to `ROADMAP.md` together with any repeat run. A baseline's `last_built_by` is not touched by this check; it moves only when a run is deliberately recorded into it.
- **The post-merge verification line is not its own branch or PR.** It goes in as the first commit of the next task branch (cherry-pick it from the scratch branch, then delete that branch). If the next task is not known yet, keep the commit local until it is.
