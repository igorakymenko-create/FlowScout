from __future__ import annotations

import argparse
from collections import Counter
import json
import os
import sys
import traceback
from pathlib import Path

from . import locales as locales_module
from . import urlscrub
from . import scenario_model, scenarios as scenarios_module
from . import ways as ways_module
from . import blast, build_info, codegen, embeddings, heat, project_state, redaction, rerun, state_rebase
from . import links as links_module
from . import paths as paths_module
from .run_loading import load_run
from .unreached import never_pressed
from .change_detection import detect_changes
from .crawler import StartPageNotLoaded, crawl, run_footprint_pass, run_handoff_scenario
from .dotenv import load_dotenv
from .gap_analysis import DEFAULT_THRESHOLD, analyze_gaps
from . import run_notes
from . import verify as verify_mod
from .models import INCOMPLETE_RUN, ChangeReport, GapAnalysis, RunResult
from .report import render_html
from .tcms import TcmsFileError, load_tcms_csv


def _run_gap_analysis(run: RunResult, tcms_path: str, threshold: float, encoding: str | None = None) -> GapAnalysis:
    tcms_items = load_tcms_csv(tcms_path, encoding)
    print(f"[flowscout] gap analysis: {len(tcms_items)} TCMS items from {tcms_path} ...", file=sys.stderr)
    state = project_state.load(run.project, project_state.variant_of(run.config), run.masker)
    gap = analyze_gaps(run, tcms_items, tcms_source=tcms_path, threshold=threshold, project_state=state)
    print(f"[flowscout] gap analysis: {gap.status}", file=sys.stderr)
    return gap


def _write_outputs(run: RunResult, out_dir: Path, gap: GapAnalysis | None,
                    changes: ChangeReport | None = None, refresh_blast: bool = True, order: str = "heat") -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    if run.blast and refresh_blast:
        # Derived from the footprints and the heat in this same run: whatever
        # command rewrote either (footprint, heat) must not leave it stale.
        try:
            run.blast = blast.analyze(run)
        except Exception as exc:               # a stored estimate must never stop the command that is rewriting the run
            print(f"[flowscout] blast radius dropped from this report ({type(exc).__name__}: {exc}); "
                  "run `flowscout blast` to see why", file=sys.stderr)
            run.blast = None
    (out_dir / "flows.json").write_text(json.dumps(run.to_json(), indent=2), encoding="utf-8")
    if gap is not None:
        (out_dir / "gap_analysis.json").write_text(json.dumps(run.masked(gap.to_json()), indent=2), encoding="utf-8")
    if changes is not None:
        (out_dir / "change_report.json").write_text(json.dumps(run.masked(changes.to_json()), indent=2), encoding="utf-8")
    (out_dir / "report.html").write_text(render_html(run, gap, changes, order=order,
                                                     scenarios=scenarios_module.stored(run, out_dir)), encoding="utf-8")
    print(f"[flowscout] wrote {out_dir / 'flows.json'}"
          + (f", {out_dir / 'gap_analysis.json'}" if gap is not None else "")
          + (f", {out_dir / 'change_report.json'}" if changes is not None else "")
          + f", {out_dir / 'report.html'}", file=sys.stderr)


# Exit codes of `crawl` besides 0 (finished) and 2 (could not run): 3 the run was cut short or never reached the
# application; 7 the short locale check of the other locales failed (the crawl itself is fine); 8 the primary locale of
# this run is not the baseline's, so nothing was compared; 9 a flow of the baseline failed: its path was tried and a
# step raised. 3 wins over 8, 8 over 9, 9 over 7.
EXIT_LOCALE_CHECK = 7
EXIT_OTHER_LOCALE = 8
EXIT_FAILED_FLOWS = 9


def _finish_run(run: RunResult, args) -> None:
    run.built_by = build_info.describe(browser_version=getattr(run, "browser_version", ""))
    s = run.summary()
    print(f"[flowscout] done: {s['states_discovered']} states, {s['flows_total']} flows "
          f"({s['flows_unique']} unique / {s['flows_duplicate']} duplicate / {s['flows_blocked']} blocked), "
          f"{s['checkpoints']} checkpoints, {s['skipped_candidates']} actions withheld", file=sys.stderr)
    if getattr(run, "second_pass", None):
        left = run.second_pass.get("left", [])
        why = Counter(s["reason"].split(":")[0] for s in left)
        print(f"[flowscout] second pass: {run.second_pass.get('taken', 0)} control(s) cut by the breadth limit "
              f"clicked, {len(left)} left untried"
              + (" (" + ", ".join(f"{reason} {n}" for reason, n in why.most_common()) + ")" if why else ""),
              file=sys.stderr)
        shorter = run.second_pass.get("shorter")
        if shorter:
            print(f"[flowscout] second pass, pages at max_depth: {shorter['tried']} control(s) clicked by a shorter "
                  f"path, {shorter['elsewhere']} not pressed because the path led to another page state, "
                  f"{shorter['new_states']} new state(s), {shorter['ms'] / 1000:.0f} s", file=sys.stderr)
    found = never_pressed(run)
    if found:
        print(f"[flowscout] NEVER PRESSED because of a limit: {len(found)} submit or state-changing control(s)",
              file=sys.stderr)
        for e in found:
            print(f"[flowscout]   {e['control']} on {e['page']} ({', '.join(e['limits'])})", file=sys.stderr)
    if getattr(run, "in_place", None):
        print(f"[flowscout] page already in place: {run.in_place.get('reused', 0)} time(s), "
              f"{run.in_place.get('steps_not_replayed', 0)} step(s) not replayed, "
              f"{run.in_place.get('differed', 0)} differed and were replayed", file=sys.stderr)
    if run.regions:
        from .regions import unmatched
        for kind, items in run.regions.items():
            print(f"[flowscout] {kind}: " + "; ".join(f"{r['selector']!r} matched {r['matched']}, {r['controls']} controls "
                                                       f"in {r['states']} states" for r in items), file=sys.stderr)
        for name in unmatched(run.regions):
            print(f"[flowscout] WARNING: region selector {name!r} matched nothing in this run (or is not a valid "
                  "selector)", file=sys.stderr)
    for line in locales_module.summary_lines(getattr(run, "locales", None)):
        print(line, file=sys.stderr)
    if run.run_status != "complete":
        print(f"[flowscout] RUN DID NOT FINISH -- {run.run_status}", file=sys.stderr)
    if run.unwaited:
        print(f"[flowscout] not waited for after reaching limits.api_wait_ms once: "
              + ", ".join(f"{r['method']} {r['path']}" for r in run.unwaited), file=sys.stderr)
    if run.guard is not None and run.guard.report_line():
        print(f"[flowscout] {run.guard.report_line()}", file=sys.stderr)

    gap = _run_gap_analysis(run, args.tcms, args.gap_threshold, args.tcms_encoding) if args.tcms else None
    print(f"[flowscout] external embeddings: {embeddings.describe(getattr(run, "embeddings", None))}", file=sys.stderr)

    # Must run before record_run() below overwrites what it would compare
    # against. Runs AFTER gap analysis (Aug 2026) so a brand-new flow that
    # happens to match a TCMS item this same run gets linked in the change
    # report too -- see detect_changes()'s own gap parameter.
    # An interrupted run is neither compared with earlier ones nor remembered:
    # the next complete run would otherwise be measured against a fraction.
    stopped = run.run_status != "complete"
    no_state = bool(getattr(args, "no_state", False))
    state_readonly = bool(args.state_readonly)         # no default: a missing flag must fail, not quietly record
    if run.budget_stops():
        print(f"[flowscout] {INCOMPLETE_RUN.upper()} (stopped at {' and '.join(run.budget_stops())})", file=sys.stderr)
    changes = None if stopped or no_state else detect_changes(run, gap)
    if changes is not None and state_readonly:
        changes.state_recorded = False
    if stopped:
        print("[flowscout] change detection and project state skipped: the run did not finish", file=sys.stderr)
    elif no_state:
        print("[flowscout] change detection and project state skipped: --no-state (a check run: nothing is compared "
              "with the baseline and nothing is recorded into it)", file=sys.stderr)
    elif changes.not_compared:
        print(f"[flowscout] change detection: NOT COMPARED: {changes.not_compared}", file=sys.stderr)
    elif changes.baseline:
        print("[flowscout] change detection: baseline run, nothing to compare against yet", file=sys.stderr)
    else:
        cs = changes.summary()
        failed = [e for e in changes.events if e.kind == "failed"]
        if failed:                       # first, and each by name: louder than the counts below
            print(f"[flowscout] FAILED: {len(failed)} flow(s) of the baseline could not be walked, "
                  f"{cs['failed_confirmed']} of them confirmed test cases", file=sys.stderr)
            for e in failed:
                print(f"[flowscout]   FAILED {e.tcms_id or e.identity}: {e.summary} -- {e.error}", file=sys.stderr)
        print(f"[flowscout] change detection: {cs['new']} new ({cs['new_matched']} already match a "
              f"test case), {cs['changed']} changed ({cs['changed_confirmed']} confirmed), "
              + (f"{cs['not_reached']} not reached ({cs['not_reached_confirmed']} confirmed)" if changes.incomplete
                 else f"{cs['missing']} missing ({cs['missing_confirmed']} confirmed)"
                 + (f", {cs['not_reached']} not reached by a limit ({cs['not_reached_confirmed']} confirmed)"
                    if cs["not_reached"] else ""))
              + (f", {cs['failed']} failed, a step raised an error ({cs['failed_confirmed']} confirmed)"
                 if cs["failed"] else "")
              + (f" -- {changes.environment_mismatch}" if changes.environment_mismatch else ""), file=sys.stderr)
    if changes is not None and changes.builder_note:
        print(f"[flowscout] change detection: NOTE: {changes.builder_note}", file=sys.stderr)
    if changes is not None and changes.locale_note:
        print(f"[flowscout] change detection: NOTE: {changes.locale_note}", file=sys.stderr)
    if changes is not None and changes.baseline_build_note:
        print(f"[flowscout] change detection: info: {changes.baseline_build_note}", file=sys.stderr)

    if changes is not None and changes.restored_from_orphans:
        print(f"[flowscout] change detection: restored from orphans: {changes.restored_from_orphans} "
              "(the same flow identity is back, with its confirmation)", file=sys.stderr)
    if changes is not None and changes.awaiting_resolution:
        print(f"[flowscout] change detection: {changes.awaiting_resolution} confirmations await resolution "
              "(a rebase could not find their flows again): flowscout state orphans --project "
              f"{run.project}" + (f" --variant {project_state.variant_of(run.config)}"
                                  if project_state.variant_of(run.config) else ""), file=sys.stderr)

    out_dir = Path(args.out)
    if changes is not None and not changes.not_compared and state_readonly:
        print("[flowscout] project state: NOT recorded (--state-readonly: compared with the baseline, nothing in the "
              "project folder was written)", file=sys.stderr)
    elif changes is not None and not changes.not_compared:
        state = project_state.record_run(run, run_id=out_dir.name)
        print(f"[flowscout] project state: {len(state.flows)} known flow identities "
              f"({project_state.state_path(run.project, project_state.variant_of(run.config))})", file=sys.stderr)

    _write_outputs(run, out_dir, gap, changes)
    if stopped:
        sys.exit(3)         # reports were written; a CI job still has to see that the run was cut short
    if changes is not None and changes.locale_mismatch:
        print(f"[flowscout] PRIMARY LOCALE DIFFERS FROM THE BASELINE'S -- exit code {EXIT_OTHER_LOCALE}", file=sys.stderr)
        sys.exit(EXIT_OTHER_LOCALE)
    if changes is not None and changes.not_compared:
        # The start page never loaded: the run did not take place, whatever the empty report looks like.
        print("[flowscout] RUN DID NOT REACH THE APPLICATION -- exit code 3", file=sys.stderr)
        sys.exit(3)
    if changes is not None and changes.summary()["failed"] and not getattr(run, "handoff_stop", None):   # a handoff has its own codes
        print(f"[flowscout] FAILED FLOWS -- exit code {EXIT_FAILED_FLOWS}", file=sys.stderr)
        sys.exit(EXIT_FAILED_FLOWS)
    if locales_module.failures(getattr(run, "locales", None)):
        print(f"[flowscout] LOCALE CHECK FAILED -- exit code {EXIT_LOCALE_CHECK}", file=sys.stderr)
        sys.exit(EXIT_LOCALE_CHECK)


def _one_state_mode(args) -> None:
    if args.no_state and args.state_readonly:
        sys.exit("flowscout: --no-state compares nothing and --state-readonly compares without recording: use one of them")


def cmd_crawl(args) -> None:
    _one_state_mode(args)
    config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    if getattr(args, "tcms", None):
        embeddings.require(config)         # test cases are matched by meaning: said now, not after the crawl
    print(f"[flowscout] crawling {config['start_url']} ...", file=sys.stderr)
    try:
        run = crawl(config)
    except StartPageNotLoaded as exc:
        print(f"[flowscout] error: {exc}. Nothing was crawled and nothing was written.", file=sys.stderr)
        sys.exit(COULD_NOT_RUN)
    run.config_file = args.config
    _finish_run(run, args)


# A plain `handoff` whose scenario did not reach its last step: the exit code says why. 2 is a command that could
# not do its work (usage, config, an error of the program) and 3 a run that did not finish or never reached the
# application. Code 1 means "a step was rejected" and nothing else: a CI job acts on it.
HANDOFF_EXIT = {"rejected": 1, "blocked": 4, "no-effect": 5, "error": 6}
COULD_NOT_RUN = 2


def cmd_handoff(args) -> None:
    try:
        _handoff(args)
    except SystemExit as exc:
        if not isinstance(exc.code, str):
            raise
        print(exc.code, file=sys.stderr)        # sys.exit("message") would leave with 1
        sys.exit(COULD_NOT_RUN)
    except redaction.ConfigError:
        raise                                   # main() says it without a traceback, with the same exit code
    except Exception as exc:                    # an uncaught exception would leave with 1 too
        traceback.print_exc()
        print(f"[flowscout] handoff: could not run: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(COULD_NOT_RUN)


def _handoff(args) -> None:
    _one_state_mode(args)
    config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    print(f"[flowscout] running handoff scenario ({len(config['handoff']['steps'])} step(s)) ...", file=sys.stderr)
    try:
        run = run_handoff_scenario(config)
    except StartPageNotLoaded as exc:
        print(f"[flowscout] error: {exc}. Nothing was crawled and nothing was written.", file=sys.stderr)
        sys.exit(COULD_NOT_RUN)
    run.config_file = args.config
    _finish_run(run, args)
    if run.handoff_stop:
        why = next((f"{c.message}: {c.detail}" for c in reversed(run.checkpoints) if c.kind == "error"), "")
        print(f"[flowscout] handoff: the scenario did not finish ({run.handoff_stop}) {why[:400]}", file=sys.stderr)
        sys.exit(HANDOFF_EXIT[run.handoff_stop])  # reports were written; a CI job must not read it as passed


def cmd_gap(args) -> None:
    flows_path = Path(args.run) / "flows.json"
    run = load_run(args.run)
    gap = _run_gap_analysis(run, args.tcms, args.threshold, args.tcms_encoding)
    # No new crawl happened, so there's no fresh change_report to compute --
    # but if the original crawl already wrote one, regenerating report.html
    # here shouldn't silently drop that section.
    changes = None
    existing = Path(args.run) / "change_report.json"
    if existing.exists():
        data = json.loads(existing.read_text(encoding="utf-8"))
        changes = ChangeReport.from_json(data)
    _write_outputs(run, Path(args.out or args.run), gap, changes, order=getattr(args, "order", "heat"))


def cmd_footprint(args) -> None:
    """Read (or finish reading) the backend footprint of an existing crawl:
    for when traces reached the backend after the crawl ended, or the backend
    was down at the time. A step already complete is left alone."""
    if args.rerun:
        return _footprint_of_rerun(args)
    if not args.run:
        print("[flowscout] footprint: give --run DIR (a crawl) or --rerun FILE (a rerun.json)", file=sys.stderr)
        sys.exit(2)
    out = Path(args.out or args.run)
    run = load_run(args.run)
    block = dict(run.config.get("otel_backend") or {})
    if not block:                 # checked BEFORE the overrides: --url/--wait alone do not make a backend
        print('[flowscout] this run has no "otel_backend" in its config', file=sys.stderr)
        sys.exit(2)
    if args.url:
        block["url"] = args.url
    if args.wait is not None:
        block["max_wait_s"] = args.wait
    # The overrides apply to THIS reading only: they are not written back
    # into the run's stored config (a typo'd --url must not replace the real one).
    previous_status = run.otel_status
    run_footprint_pass(run, {**run.config, "otel_backend": block})
    print(f"[flowscout] footprint: {run.otel_status}", file=sys.stderr)
    failed = run.otel_status.startswith(("unavailable", "error"))
    if failed and previous_status != "not run":
        run.otel_status = previous_status          # keep the good status; per-step data was only ever improved
    gap, changes = _load_siblings(Path(args.run))
    _write_outputs(run, out, gap, changes)
    if failed:
        sys.exit(1)


def _footprint_of_rerun(args) -> None:
    """The same reading for a rerun.json: a step already complete is left alone, a worse reading never
    replaces a better one, so it is safe to repeat. The backend is the one stored in the rerun's header."""
    if args.run:
        print("[flowscout] footprint: --run and --rerun are two different inputs; give one", file=sys.stderr)
        sys.exit(2)
    path = Path(args.rerun)
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        if doc.get("format") != rerun.FORMAT or not isinstance(doc.get("flows"), list):
            raise ValueError(f"not a {rerun.FORMAT} file")
    except (OSError, ValueError) as exc:
        print(f"[flowscout] footprint: cannot read {path}: {exc}", file=sys.stderr)
        sys.exit(2)
    block = dict(doc.get("otel_backend") or {})
    if not block:                 # checked BEFORE the overrides, as for a crawl
        print("[flowscout] footprint: this rerun has no otel_backend (the reference run's config had none)", file=sys.stderr)
        sys.exit(2)
    if args.url:
        block["url"] = args.url
    if args.wait is not None:
        block["max_wait_s"] = args.wait
    previous = doc.get("otel_status", "not run")
    status = rerun.read_footprints_into(doc, block)        # the override is not written back into the header
    print(f"[flowscout] footprint: {status}", file=sys.stderr)
    failed = status.startswith(("unavailable", "error"))
    if failed and previous != "not run":
        doc["otel_status"] = previous
    out = Path(args.out) if args.out else path.parent
    out.mkdir(parents=True, exist_ok=True)
    (out / "rerun.json").write_text(json.dumps(urlscrub.scrub_doc(doc), indent=2, ensure_ascii=False), encoding="utf-8")
    if failed:
        sys.exit(1)


def _load_siblings(run_dir: Path):
    """The gap analysis and change report an earlier pass left next to
    flows.json, so a re-render does not silently drop their sections."""
    gap = changes = None
    gap_path = run_dir / "gap_analysis.json"
    if gap_path.exists():
        gap = GapAnalysis.from_json(json.loads(gap_path.read_text(encoding="utf-8")))
    change_path = run_dir / "change_report.json"
    if change_path.exists():
        data = json.loads(change_path.read_text(encoding="utf-8"))
        changes = ChangeReport.from_json(data)
    return gap, changes


def cmd_heat(args) -> None:
    """Match a production-traffic file (see heat.py for the format) against
    an existing crawl and add the "production heat" section to its report.
    Reads two files, calls nothing, changes no flow."""
    known = []
    try:
        run = load_run(args.run)
        for d in args.known_run or []:
            other = load_run(d)
            known.append((f"the run in {d}", heat.run_windows(other)))
        data = heat.load_heat_file(args.file)
        run.production_heat = heat.analyze(
            run, data, ignore_routes=args.ignore or [], hot_quantile=args.hot_quantile,
            min_count=args.min_count, known_runs=known)
    except (heat.HeatFileError, OSError, ValueError, KeyError, ArithmeticError) as exc:
        print(f"[flowscout] heat: {exc}", file=sys.stderr)
        sys.exit(2)
    ph = run.production_heat
    n_hot = sum(1 for f in ph["flows"] if f["hot"])
    print(f"[flowscout] heat: {len(ph['flows'])} flow(s) matched against {ph['rows']['used']} route(s) "
          f"({n_hot} hot, {ph['unseen_total']} seen in production but not found by the crawl)", file=sys.stderr)
    for w in ph["warnings"]:
        print(f"[flowscout] heat warning: {w}", file=sys.stderr)
    gap, changes = _load_siblings(Path(args.run))
    _write_outputs(run, Path(args.out or args.run), gap, changes, order=getattr(args, "order", "heat"))


def _component_kinds(text: str) -> tuple:
    """The kinds besides routes, which are always counted."""
    from . import traffic, traffic_components
    names = [n.strip() for n in text.split(",") if n.strip()]
    unknown = [n for n in names if n not in ("routes", "sessions", *traffic_components.KINDS)]
    if unknown:
        raise traffic.TrafficError(f"--kinds does not know {unknown[0]!r}: routes, {', '.join(traffic_components.KINDS)}, "
                                   "sessions")
    return tuple(k for k in traffic_components.KINDS if k in names)


def cmd_traffic(args) -> None:
    """Count the requests of a service in a trace backend and write the traffic file `heat` and `map` read. Refuses,
    writing nothing, when the numbers could not be trusted."""
    from . import traffic
    from .otel import OtelBackendError, backend_from_config
    try:
        if args.config:
            block = json.loads(Path(args.config).read_text(encoding="utf-8")).get("otel_backend")
        else:
            block = {"kind": args.backend, "url": args.url}
        cfg = backend_from_config(block)
        if cfg.kind != "tempo":
            raise traffic.TrafficError(f'only Tempo can count requests; the backend is "{cfg.kind}"')
        windows = [w for d in args.exclude_run or [] for w in traffic.run_windows(d)]
        for spec in args.exclude_window or []:
            a, sep, b = spec.partition("/")
            if not sep:
                raise traffic.TrafficError(f"--exclude-window takes FROM/TO, got {spec!r}")
            windows.append(traffic.Window(traffic.epoch(a), traffic.epoch(b, up=True), "operator"))
        opts = traffic.Options(
            service=args.service, start=traffic.epoch(getattr(args, "from")), end=traffic.epoch(args.to, up=True),
            traffic=args.traffic, windows=windows, pad_s=args.pad, check_against=args.check_against or "",
            no_gateway_check=args.no_gateway_check,
            tolerance=args.tolerance, allow_idle=args.allow_idle,
            sampled={"yes": True, "no": False}.get(args.sampled, "unknown"), settle_s=args.settle,
            kinds=_component_kinds(args.kinds), sessions="sessions" in [n.strip() for n in args.kinds.split(",")],
            routes_from=tuple(args.routes_from or ()), session_attribute=args.session_attribute, max_gap=args.max_gap, merge_s=args.merge_s)
        doc, notes = traffic.read(traffic.Tempo(cfg), opts)
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(urlscrub.scrub_doc(doc), indent=1) + "\n", encoding="utf-8")
    except (traffic.TrafficError, OtelBackendError, OSError, ValueError) as exc:
        print(f"[flowscout] traffic: no file written: {exc}", file=sys.stderr)
        sys.exit(2)
    for note in notes:
        print(f"[flowscout] traffic: {note}", file=sys.stderr)
    for name, text in doc["checks"].items():
        print(f"[flowscout] traffic: {name}: {text}", file=sys.stderr)
    print(f"[flowscout] traffic: {sum(r['count'] for r in doc['routes'])} requests in {len(doc['routes'])} row(s), "
          f"{len(doc['excluded_windows'])} window(s) excluded -> {args.out}", file=sys.stderr)
    for kind, why in doc.get("kinds_missing", {}).items():
        print(f"[flowscout] traffic: {kind}: NOT WRITTEN: {why}", file=sys.stderr)
    if "sessions" in doc:
        sec = doc["sessions"]
        print(f"[flowscout] traffic: sessions: {sec['sessions']} session(s), {len(sec['patterns'])} route pattern(s) counted "
              f"over {sec['slices']} exact slice(s); {sec['requests_without_session']} of "
              f"{sec['requests_with_session'] + sec['requests_without_session']} requests carry no session", file=sys.stderr)
        for p in sec["patterns"]:
            print(f"[flowscout] traffic: sessions: {' > '.join(p['calls'])}: {p['sessions']} session(s), {p['walks']} walk(s), "
                  f"{p['merged_requests']} request(s) merged as repeats within {sec['merge_s']:g} s", file=sys.stderr)
    for kind in ("services", "databases", "queues"):
        if kind in doc:
            print(f"[flowscout] traffic: {kind}: {len(doc[kind]['rows'])} counted", file=sys.stderr)
            for e in doc[kind]["excluded"]:
                who = " / ".join(e[k] for k in ("unit", "service") if k in e)
                print(f"[flowscout] traffic: {kind}: left out {who}: {e['why']}", file=sys.stderr)
            bare = doc[kind].get("no_target")
            if bare and bare["total"]:
                print(f"[flowscout] traffic: {kind}: {bare['total']} client spans name no target: {bare['resolved']} "
                      f"attributed by URL host, {bare['unresolved']} unresolved", file=sys.stderr)


def cmd_map(args) -> None:
    """One HTML page: UI steps -> services -> databases and queues from the footprints, with heat, blast and verify
    layers. Reads files only: no browser, no network."""
    from . import flow_map
    try:
        runs, labels = [], set()
        for spec in args.run:
            path, _, label = spec.partition("=")
            run = flow_map.load_run(path)
            label = label.strip() or flow_map.default_label(run)
            base, n = label, 2
            while label in labels:                    # two runs of one kind: told apart by a number, never by a path
                label, n = f"{base} {n}", n + 1
            labels.add(label)
            runs.append((label, run, path))
        data = flow_map.write(args.out, runs, verifies=args.verify or [], heat_file=args.heat, name=args.name or "")
    except (flow_map.MapError, heat.HeatFileError, OSError, ValueError) as exc:
        print(f"[flowscout] map: {exc}", file=sys.stderr)
        sys.exit(2)
    print(f"[flowscout] map: {len(data['steps'])} step(s), {len(data['components'])} component(s), "
          f"no backend data for {data['no_backend_data']} step(s) -> {args.out}", file=sys.stderr)


def cmd_blast(args) -> None:
    """Which flows touch each service, database and queue the footprints
    name (an upper estimate; what a flow really needs is shown by a run with
    the component broken). Reads flows.json only: no browser, no network."""
    try:
        run = load_run(args.run)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"[flowscout] blast: cannot read {args.run}/flows.json: {exc!r}", file=sys.stderr)
        sys.exit(2)
    try:
        run.blast = blast.analyze(run)
        detail = blast.component_detail(run.blast, args.component) if args.component else None
        flow_set = (blast.flow_set(run, args.component, args.negatives, args.seed) if args.component else None)
    except blast.BlastError as exc:
        print(f"[flowscout] blast: {exc}", file=sys.stderr)
        sys.exit(2)
    b = run.blast
    print(f"[flowscout] blast radius (an UPPER estimate: 'touched' is not 'needed'): {len(b['components'])} component(s) "
          f"over {b['flows']} flow(s); {b['steps_reliable']} of {b['steps']} steps were read completely", file=sys.stderr)
    for c in b["components"][:15]:
        weight = "-" if c["weight"] is None else str(c["weight"])
        flags = (" ubiquitous" if c["ubiquitous"] else "") + (" (coarse: no address in spans)" if c["coarse"] else "")
        print(f"[flowscout]   {c['id']}: touched {c['touched_total']}, unknown {c['unknown_total']}, "
              f"not touched {c['untouched_total']}, heat {weight}{flags}", file=sys.stderr)
    out = Path(args.out or args.run)
    if detail is not None:
        out.mkdir(parents=True, exist_ok=True)
        (out / "blast.json").write_text(json.dumps(run.masked({"format": blast.FORMAT, "run": str(args.run), "component": detail,
                                                    "set": flow_set}), indent=2), encoding="utf-8")
        neg = flow_set["negatives"]
        print(f"[flowscout] blast: {args.component}: touched {len(flow_set['touched'])}, unknown {len(flow_set['unknown'])}, "
              f"negatives {len(neg['flows'])} of {neg['requested']} asked (seed {neg['seed']}, "
              f"{neg['available']} eligible) -> {out / 'blast.json'}", file=sys.stderr)
        if neg.get("note"):
            print(f"[flowscout] blast: {neg['note']}", file=sys.stderr)
    gap, changes = _load_siblings(Path(args.run))
    _write_outputs(run, out, gap, changes, refresh_blast=False)         # analysed just above


def cmd_rerun(args) -> None:
    """Replay the flows a blast file selected against the live app and record what every step did.
    Records only: the verdicts are `verify`'s (Stage 5c). Mutating steps run only with --include-mutating."""
    from .actions import api_wait_ms_from
    try:
        run = load_run(args.run, config_path=args.config, require="rerun")
    except redaction.MissingValues as exc:
        print(f"[flowscout] {exc}", file=sys.stderr)
        sys.exit(2)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"[flowscout] rerun: cannot read {args.run}/flows.json: {exc!r}", file=sys.stderr)
        sys.exit(2)
    try:
        wait_ms = api_wait_ms_from({"limits": {"api_wait_ms": args.wait_ms}})
        blast_doc = rerun.load_blast(args.blast)
        rerun.check_reference(run, blast_doc)
    except (ValueError, rerun.RerunError) as exc:
        print(f"[flowscout] rerun: {exc}", file=sys.stderr)
        sys.exit(2)
    flags_at_run = None
    if args.flagd_file:
        try:
            flags_at_run = run_notes.read_flags(args.flagd_file)
        except (OSError, run_notes.NotesError) as exc:
            print(f"[flowscout] rerun: {exc}", file=sys.stderr)
            sys.exit(2)
    from playwright.sync_api import sync_playwright

    def footprint_pass(doc: dict) -> None:
        if args.no_footprint:
            doc["otel_status"] = "skipped: --no-footprint (read it later with `flowscout footprint --rerun`)"
            return
        block = dict(doc.get("otel_backend") or {})
        if block and args.footprint_url:
            block["url"] = args.footprint_url
        if block and args.footprint_wait is not None:
            block["max_wait_s"] = args.footprint_wait
        rerun.read_footprints_into(doc, block)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            doc = rerun.rerun(run, args.run, blast_doc, args.blast, args.label, args.include_mutating, wait_ms,
                              rerun.real_runner(browser), browser_version=browser.version, progress=lambda t: print(f"[flowscout] rerun: {t}", file=sys.stderr),
                              footprint=footprint_pass, handoff_runner=rerun.real_handoff_runner(browser),
                              flags_at_run=flags_at_run, condition=args.condition,
                              fault_kind=args.fault_kind)
        except rerun.RerunError as exc:
            print(f"[flowscout] rerun: {exc}", file=sys.stderr)
            sys.exit(2)
        finally:
            browser.close()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "rerun.json").write_text(json.dumps(run.masked(doc), indent=2, ensure_ascii=False), encoding="utf-8")
    counts: dict[str, int] = {}
    for f in doc["flows"]:
        for st in f["steps"]:
            counts[st["status"]] = counts.get(st["status"], 0) + 1
    print(f"[flowscout] rerun ({args.label}): {len(doc['flows'])} flow(s), steps: "
          + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())) + f" -> {out / 'rerun.json'}", file=sys.stderr)
    for note in doc["notes"]:
        print(f"[flowscout] rerun: note: {note}", file=sys.stderr)
    for line in rerun.cut_short_lines(doc["cut_short"]):
        print(f"[flowscout] rerun: {line}", file=sys.stderr)
    print(f"[flowscout] rerun: footprint: {doc['otel_status']}", file=sys.stderr)
    if doc["run_status"] != "complete":
        print(f"[flowscout] rerun: {doc['run_status']}", file=sys.stderr)
        sys.exit(3)
    if doc["otel_status"].startswith(("unavailable", "error")):
        sys.exit(1)             # the replay is recorded; the footprint can be read later: `flowscout footprint --rerun`


def cmd_verify(args) -> None:
    """Compare a fault rerun with control reruns, per flow, against what the blast estimate predicted."""
    unknown = [v for v in args.fail_on if v not in verify_mod.VERDICTS]
    if unknown:
        print(f"[flowscout] verify: --fail-on: not a verdict: {', '.join(unknown)} (one of {', '.join(verify_mod.VERDICTS)})", file=sys.stderr)
        sys.exit(2)
    try:
        doc = verify_mod.verify([verify_mod.load(p) for p in args.control], verify_mod.load(args.fault))
    except verify_mod.VerifyError as exc:
        print(f"[flowscout] verify: {exc}", file=sys.stderr)
        sys.exit(2)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "verify.json").write_text(json.dumps(urlscrub.scrub_doc(doc), indent=2, ensure_ascii=False), encoding="utf-8")
    for line in verify_mod.render(doc):
        print(f"[flowscout] {line}", file=sys.stderr)
    print(f"[flowscout] verify -> {out / 'verify.json'}", file=sys.stderr)
    hit = [v for v in args.fail_on if doc["summary"]["verdicts"][v]]
    if hit:
        print(f"[flowscout] verify: --fail-on: {', '.join(hit)}", file=sys.stderr)
        sys.exit(1)


def cmd_scenarios(args) -> None:
    run_dir = Path(args.run)
    run = load_run(args.run, args.config or "", require="scenarios")
    config = json.loads(Path(args.config).read_text(encoding="utf-8")) if args.config else run.config
    try:
        settings = scenario_model.settings(config)
        by_hand = scenarios_module.assignments(config)
        cases = [{"id": i.id, "title": i.title, "steps": i.steps}
                 for i in load_tcms_csv(args.cases, args.encoding)] if args.cases else []
    except (OSError, ValueError) as exc:
        print(f"[flowscout] {exc}", file=sys.stderr)
        sys.exit(COULD_NOT_RUN)
    if args.show_request:
        if settings is None:
            print('[flowscout] nothing would be sent: "scenarios" is not switched on in the config', file=sys.stderr)
            return
        target = run_dir / "scenarios_request.txt"
        text = scenarios_module.group_request(run, scenarios_module.actions_of(run, run_dir), cases)
        target.write_text(text, encoding="utf-8")
        print(f"[flowscout] nothing was sent. What would be sent is in {target}", file=sys.stderr)
        return
    if settings is None:
        print('[flowscout] no model: add "scenarios": {"enabled": true, "provider": "gemini"} to the config',
              file=sys.stderr)
    elif not settings.key:
        print(f"[flowscout] no model: {settings.key_env} is not set", file=sys.stderr)
    else:
        print(f"[flowscout] sending what changes something (names, page paths, what was seen after a step; no typed "
              f"values) and the cases to {settings.provider} {settings.model}; a free tier may use what is sent",
              file=sys.stderr)
    doc = scenarios_module.analyze(run, run_dir, cases, settings)
    scenarios_module.assign_by_hand(doc, by_hand)
    if args.routes:
        wanted = scenarios_module.wanted_ways(doc)
        print(f"[flowscout] replaying a way to {len(wanted)} thing(s) in a browser; the last control is not pressed",
              file=sys.stderr)
        doc["routes"] = ways_module.build(run, run_dir, doc["actions"], wanted,
                                            lambda line: print(f"[flowscout]   {line}", file=sys.stderr))
    else:
        doc["routes"] = ways_module.stored(run, run_dir)
    scenarios_module.save(run, run_dir, doc)
    gap, changes = _load_siblings(run_dir)
    (run_dir / "report.html").write_text(render_html(run, gap, changes, scenarios=run.masked(doc)), encoding="utf-8")
    if doc["state"] == "grouped":
        for row in doc["rows"]:
            ids = [c["id"] for c in row["cases"] if c.get("role") == "test"]
            print(f"[flowscout]   {row['name']}" + (f": {', '.join(ids) or 'no test found'}" if cases else ""),
                  file=sys.stderr)
    else:
        print(f"[flowscout] {len(doc['actions'])} thing(s) that change something, not grouped. {doc['message']}".rstrip(),
              file=sys.stderr)
    print(f"[flowscout] wrote {run_dir / 'scenarios.json'}, {run_dir / 'report.html'}", file=sys.stderr)


def cmd_flags(args) -> None:
    """Record, next to a run, which fault flags were on when it was taken (run this BEFORE taking a reference)."""
    try:
        notes = run_notes.record_flags(args.run, args.flagd_file)
    except (OSError, run_notes.NotesError) as exc:
        print(f"[flowscout] flags: {exc}", file=sys.stderr)
        sys.exit(2)
    state = notes["flags"]
    for a in state["active"]:
        print(f"[flowscout] flags: ON  {a['flag']} = {a['variant']}", file=sys.stderr)
    for u in state["unevaluated"]:
        print(f"[flowscout] flags: ??  {u['flag']}: {u['why']}", file=sys.stderr)
    print(f"[flowscout] flags: {state['flags_checked']} checked, "
          + ("all off" if state["all_off"] else f"{len(state['active'])} on, {len(state['unevaluated'])} not evaluated")
          + f" -> {Path(args.run) / run_notes.FILE}", file=sys.stderr)
    if not state["all_off"]:
        sys.exit(1)


def cmd_confirm(args) -> None:
    # --variant must match whatever the crawl ran under, or this writes
    # a confirmation into the wrong (or a brand-new) state file --
    # see project_state.state_path for why the variant is part of the key.
    state = project_state.load(args.project, (args.variant or "").strip())
    if args.tcms_id:
        rec = state.confirm_tcms_link(args.identity, args.tcms_id)
        print(f"[flowscout] confirmed: flow identity {args.identity} -> TCMS {args.tcms_id}", file=sys.stderr)
    if args.approve or args.unapprove:
        rec = state.set_approved(args.identity, approved=bool(args.approve))
        print(f"[flowscout] approved_for_codegen = {rec.approved_for_codegen} for {args.identity}", file=sys.stderr)
    project_state.save(state)


def cmd_state_rebase(args) -> None:
    flows_path = Path(args.from_run) / "flows.json"
    if not flows_path.exists():
        print(f"[flowscout] {flows_path} not found: --from-run takes the directory of a finished crawl", file=sys.stderr)
        sys.exit(2)
    try:
        run = load_run(args.from_run, config_path=args.config, require="state rebase")
    except redaction.MissingValues as exc:
        print(f"[flowscout] {exc}", file=sys.stderr)
        sys.exit(2)
    variant = project_state.variant_of(run.config)
    state = project_state.load(run.project, variant, run.masker)
    exists = project_state.state_path(run.project, variant).exists()
    matches, note = {}, ""
    if args.tcms:
        matches, note = state_rebase.tcms_matches_for(run, load_tcms_csv(args.tcms, args.tcms_encoding), args.gap_threshold)
    plan = state_rebase.make_plan(
        state, run, args.from_run, state_exists=exists, tcms_matches=matches, tcms_note=note,
        allow_other_start_url=args.allow_other_start_url, allow_other_personas=args.allow_other_personas,
        allow_other_locale=args.allow_other_locale,
        allow_unknown_build=args.allow_unknown_build)
    print(plan.render(), file=sys.stderr)
    if plan.refused:
        sys.exit(2)
    if not args.apply:
        print("[flowscout] nothing written: this is the plan; add --apply to make it the baseline", file=sys.stderr)
        return
    backup = state_rebase.apply_plan(plan, state)
    path = project_state.state_path(run.project, variant)
    print(f"[flowscout] baseline written: {path}" + (f" (the old file, byte for byte: {backup})" if backup else ""),
          file=sys.stderr)
    if plan.orphaned:
        print(f"[flowscout] {len(plan.orphaned)} confirmations await your decision: flowscout state orphans "
              f"--project {run.project}" + (f" --variant {variant}" if variant else ""), file=sys.stderr)


def cmd_state_orphans(args) -> None:
    state = project_state.load(args.project, (args.variant or "").strip())
    if not state.orphans:
        print("[flowscout] no orphaned confirmations", file=sys.stderr)
        return
    for rec in state.orphans.values():
        print(f"{state_rebase._orphan_line(rec)}" + chr(10) + f"    orphaned by run {rec.orphaned_by} at {rec.orphaned_at}", file=sys.stderr)
        for c in rec.candidates or []:
            print(f"    candidate {c['identity']}: {c['detail']} [{c['source']}]", file=sys.stderr)
        if not rec.candidates:
            print("    candidates: none", file=sys.stderr)
    print("[flowscout] settle one with: flowscout state resolve --project P --identity OLD (--to NEW | --drop)", file=sys.stderr)


def cmd_state_resolve(args) -> None:
    state = project_state.load(args.project, (args.variant or "").strip())
    try:
        msg = state_rebase.resolve(state, args.identity, to=args.to, drop=args.drop)
    except ValueError as exc:
        print(f"[flowscout] {exc}", file=sys.stderr)
        sys.exit(2)
    project_state.save(state)
    print(f"[flowscout] {msg}", file=sys.stderr)


def cmd_codegen(args) -> None:
    flows_path = Path(args.run) / "flows.json"
    run = load_run(args.run)
    flows, note = codegen.select_candidate_flows(
        run, args.tcms, args.threshold, approved_only=args.approved_only)
    print(f"[flowscout] codegen: {note}", file=sys.stderr)
    order = getattr(args, "order", "heat")
    replayed, why = paths_module.load(run, args.run)
    if replayed is None:
        print(f"[flowscout] codegen: paths not confirmed, the recorded ones are written: {why}", file=sys.stderr)
    elif args.approved_only:
        replayed["stitched"] = []                    # nobody has approved a composed path
    summary = codegen.generate(run, flows, Path(args.out), order=order, paths=replayed,
                               end_drafts=not args.approved_only)
    if summary["order"]:
        print(f"[flowscout] codegen: {heat.summary_text(summary['order'])}", file=sys.stderr)
        for w in summary["order"]["warnings"]:
            print(f"[flowscout] codegen: traffic file warning: {w}", file=sys.stderr)
    elif run.production_heat and order == "crawl":
        print("[flowscout] codegen: crawl order (--order crawl); the production traffic in this run is not used",
              file=sys.stderr)
    print(f"[flowscout] codegen: {summary['test_worthy']} test-worthy "
          f"({summary['not_worthy']} filtered as shared-step-only/no state change), "
          f"{summary['shared_prefix_steps']}-step shared prologue, "
          f"{summary['fragile_tests']} generated test(s) have a fragile (text-based) locator", file=sys.stderr)
    print(f"[flowscout] wrote {args.out}/drafts.md, "
          f"{args.out}/test_flowscout_drafts.py", file=sys.stderr)


def cmd_paths(args) -> None:
    """Shorten and stitch the recorded paths and confirm each by replaying it on the live app. Only steps the crawl
    itself took are replayed. Writes `paths.json` into the run; `codegen` reads it."""
    try:
        run = load_run(args.run, config_path=args.config, require="paths")
    except redaction.MissingValues as exc:
        print(f"[flowscout] {exc}", file=sys.stderr)
        sys.exit(2)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"[flowscout] paths: cannot read {args.run}/flows.json: {exc!r}", file=sys.stderr)
        sys.exit(2)
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            doc = paths_module.build(run, paths_module.real_runner(run, browser),
                                     progress=lambda text: print(f"[flowscout] paths: {text}", file=sys.stderr))
        finally:
            browser.close()
    written = paths_module.write(run, args.run, doc)
    for line in paths_module.summary_lines(doc):
        print(f"[flowscout] paths: {redaction.shown(line)}", file=sys.stderr)
    print(f"[flowscout] wrote {written}", file=sys.stderr)


def cmd_links(args) -> None:
    """Ask for each recorded link of the site by GET and write `links.json` into the run. Clicks nothing."""
    try:
        run = load_run(args.run, config_path=args.config, require="links")
    except redaction.MissingValues as exc:
        print(f"[flowscout] {exc}", file=sys.stderr)
        sys.exit(2)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"[flowscout] links: cannot read {args.run}/flows.json: {exc!r}", file=sys.stderr)
        sys.exit(2)
    if args.rate <= 0 or args.max < 1:
        print("[flowscout] links: --rate must be above 0 and --max at least 1", file=sys.stderr)
        sys.exit(2)
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            doc = links_module.check(run, browser, per_second=args.rate, at_most=args.max)
        finally:
            browser.close()
    written = links_module.write(run, args.run, doc)
    for line in links_module.summary_lines(doc):
        print(f"[flowscout] links: {line}", file=sys.stderr)
    print(f"[flowscout] wrote {written}", file=sys.stderr)


def cmd_serve(args) -> None:
    import uvicorn
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        os.environ["FLOWSCOUT_ANY_HOST"] = "1"                 # the operator chose to be reached by another name
    print(f"[flowscout] operator UI at http://{args.host}:{args.port}", file=sys.stderr)
    uvicorn.run("flowscout.web.app:app", host=args.host, port=args.port, reload=False)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="flowscout")
    sub = parser.add_subparsers(dest="command", required=True)

    p_crawl = sub.add_parser("crawl", help="run the exploration crawler")
    p_crawl.add_argument("--config", required=True, help="path to a run config JSON")
    p_crawl.add_argument("--out", required=True, help="output directory for flows.json / report.html")
    p_crawl.add_argument("--tcms", help="optional TCMS CSV export to run gap analysis against")
    p_crawl.add_argument("--tcms-encoding", help="encoding of the TCMS export when it is not UTF-8, for example cp1251")
    p_crawl.add_argument("--gap-threshold", type=float, default=DEFAULT_THRESHOLD)
    p_crawl.add_argument("--no-state", action="store_true",
                        help="a check run: do not compare with the project baseline and do not record into it "
                             "(use it for every run on a real config that is not meant to move the baseline)")
    p_crawl.add_argument("--state-readonly", action="store_true",
                        help="a verification run: compare with the project baseline and report the differences, but write "
                             "NOTHING into the project folder (the baseline stays byte for byte as it was)")
    p_crawl.set_defaults(func=cmd_crawl)

    p_handoff = sub.add_parser(
        "handoff", help="run a scripted multi-actor scenario (config's \"handoff\": [{...steps}])")
    p_handoff.add_argument("--config", required=True, help="path to a run config JSON with a \"handoff\" section")
    p_handoff.add_argument("--out", required=True, help="output directory for flows.json / report.html")
    p_handoff.add_argument("--tcms", help="optional TCMS CSV export to run gap analysis against")
    p_handoff.add_argument("--tcms-encoding", help="encoding of the TCMS export when it is not UTF-8, for example cp1251")
    p_handoff.add_argument("--gap-threshold", type=float, default=DEFAULT_THRESHOLD)
    p_handoff.add_argument("--no-state", action="store_true",
                        help="a check run: do not compare with the project baseline and do not record into it "
                             "(use it for every run on a real config that is not meant to move the baseline)")
    p_handoff.add_argument("--state-readonly", action="store_true",
                        help="a verification run: compare with the project baseline and report the differences, but "
                             "write NOTHING into the project folder")
    p_handoff.set_defaults(func=cmd_handoff)

    p_gap = sub.add_parser("gap", help="run gap analysis against an existing crawl (no re-crawl)")
    p_gap.add_argument("--run", required=True, help="directory of a previous crawl (contains flows.json)")
    p_gap.add_argument("--tcms", required=True, help="TCMS CSV export")
    p_gap.add_argument("--tcms-encoding", help="encoding of the TCMS export when it is not UTF-8, for example cp1251")
    p_gap.add_argument("--out", help="output directory (default: overwrite --run in place)")
    p_gap.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    p_gap.add_argument("--order", choices=("heat", "crawl"), default="heat",
                       help="order of the gap section in the report: by production traffic when the run has it "
                            "(default), or in crawl order")
    p_gap.set_defaults(func=cmd_gap)

    p_scen = sub.add_parser("scenarios",
                            help="what a user can do on the site and, with --cases, for which of it no test was found")
    p_scen.add_argument("--run", required=True, help="directory of a previous crawl (contains flows.json)")
    p_scen.add_argument("--cases", help="CSV with id, title and steps; without it the table has no test column")
    p_scen.add_argument("--encoding", help="encoding of the CSV when it is not UTF-8, for example cp1251")
    p_scen.add_argument("--config", help="config to take \"scenarios\" (and configured values to mask) from; "
                                         "default: the one stored in the run")
    p_scen.add_argument("--show-request", action="store_true", help="write what would be sent, and send nothing")
    p_scen.add_argument("--routes", action="store_true",
                        help="experimental, unreliable on large sites or shared data: open a browser and verify one short way "
                             "to each function with no test (without a model: to everything listed); the last control is "
                             "never pressed")
    p_scen.set_defaults(func=cmd_scenarios)

    p_flags = sub.add_parser(
        "flags", help="record which fault flags (a flagd file) are on, next to a run: do it before taking a reference")
    p_flags.add_argument("--flagd-file", required=True, help="the flagd flag file the system is running with")
    p_flags.add_argument("--run", required=True, help="the run directory to write run_notes.json into (created if absent)")
    p_flags.set_defaults(func=cmd_flags)

    p_footprint = sub.add_parser(
        "footprint", help="read the backend footprint (services, databases, queues) of an existing crawl "
                          "from the configured trace backend; safe to repeat")
    p_footprint.add_argument("--run", help="directory of a previous crawl (contains flows.json)")
    p_footprint.add_argument("--rerun", help="a rerun.json instead of a crawl: reads the footprint of its steps "
                                              "(with --out: written there; default: the same directory)")
    p_footprint.add_argument("--out", help="output directory (default: overwrite --run in place)")
    p_footprint.add_argument("--url", help="override the backend URL from the run's config")
    p_footprint.add_argument("--wait", type=float, help="seconds to wait for traces to settle (default 60)")
    p_footprint.set_defaults(func=cmd_footprint)

    p_heat = sub.add_parser(
        "heat", help="add production heat (how often real traffic hits each flow's API call) from a "
                     "traffic file of method,route,count (see flowscout/heat.py); changes no flow")
    p_heat.add_argument("--run", required=True, help="directory of a previous crawl (contains flows.json)")
    p_heat.add_argument("--file", required=True, help="traffic file: .json (flowscout-heat/1) or .csv")
    p_heat.add_argument("--out", help="output directory (default: overwrite --run in place)")
    p_heat.add_argument("--ignore", action="append", metavar="PATTERN",
                        help="route pattern to leave out (fnmatch, repeatable); probes and static files already are")
    p_heat.add_argument("--known-run", action="append", metavar="DIR",
                        help="another crawl whose time window must not be inside the file's counts (repeatable)")
    p_heat.add_argument("--hot-quantile", type=float, default=heat.DEFAULT_HOT_QUANTILE,
                        help="a flow is hot at or above this quantile of the file's route counts (default 0.75)")
    p_heat.add_argument("--min-count", type=int, default=heat.DEFAULT_MIN_COUNT,
                        help="list production routes the crawl did not find only from this count (default 1)")
    p_heat.add_argument("--order", choices=("heat", "crawl"), default="heat",
                     help="order of the gap section in the report it rewrites: by production traffic when the run has it (default), or in crawl order")
    p_heat.set_defaults(func=cmd_heat)

    p_traffic = sub.add_parser(
        "traffic", help="count a service's requests in a trace backend and write a traffic file for `heat` and `map`")
    p_traffic.add_argument("--backend", choices=("tempo",), default="tempo")
    source = p_traffic.add_mutually_exclusive_group(required=True)
    source.add_argument("--url", help="the backend's base URL, no credentials in it")
    source.add_argument("--config", help="a run config whose otel_backend block says where and how to read (auth from "
                                         "the environment variable it names)")
    p_traffic.add_argument("--service", default="frontend", help="the service whose requests are counted")
    p_traffic.add_argument("--from", required=True, help="start of the period, ISO-8601")
    p_traffic.add_argument("--to", required=True, help="end of the period, ISO-8601")
    p_traffic.add_argument("--traffic", required=True, help='whose requests these are, in words ("load generator")')
    p_traffic.add_argument("--exclude-run", action="append", metavar="DIR",
                           help="a crawl, handoff or rerun directory: the time it ran is left out of the period")
    p_traffic.add_argument("--exclude-window", action="append", metavar="FROM/TO", help="another time to leave out")
    p_traffic.add_argument("--pad", type=int, default=10, help="seconds added on both sides of an excluded window")
    gate = p_traffic.add_mutually_exclusive_group()
    gate.add_argument("--check-against", metavar="SERVICE",
                      help="the entry gateway the counts are checked against (default: the service that calls --service "
                           "in the sampled traces)")
    gate.add_argument("--no-gateway-check", action="store_true",
                      help="write the file without that check; its header says requests may be counted twice")
    p_traffic.add_argument("--tolerance", type=float, default=0.02, help="allowed difference to the gateway (0.02 = 2%%)")
    p_traffic.add_argument("--settle", type=int, default=120, metavar="SECONDS",
                           help="refuse a period that ended less than this long ago (its last spans may still be arriving)")
    p_traffic.add_argument("--allow-idle", action="store_true", help="accept minutes without a single request")
    p_traffic.add_argument("--sampled", choices=("yes", "no", "unknown"), default="unknown",
                           help="whether the backend holds only a sample of the traces")
    p_traffic.add_argument("--kinds", default="routes,services,databases,queues",
                           help="what to count besides the routes, which are always counted (default: all)")
    p_traffic.add_argument("--routes-from", action="append", metavar="DIR",
                           help="for --kinds sessions: a crawl or handoff directory whose routes are counted (repeat it); the "
                                "file records which runs these were, and the map must be built from the same ones")
    p_traffic.add_argument("--session-attribute", default="session.id",
                           help="the span attribute that carries the session (default session.id)")
    p_traffic.add_argument("--max-gap", type=float, default=None, metavar="SECONDS",
                           help="for --kinds sessions: calls of one walk may be at most this far apart (default: no bound)")
    p_traffic.add_argument("--merge-s", type=float, default=1.0, metavar="SECONDS",
                           help="for --kinds sessions: identical GET requests (same route, same path) of one session no "
                                "further apart than this are one step of a walk (default 1; 0 = never); writes are never merged")
    p_traffic.add_argument("--out", required=True, help="the traffic file to write")
    p_traffic.set_defaults(func=cmd_traffic)

    p_map = sub.add_parser(
        "map", help="draw the footprints of one or more runs as one HTML page: UI steps -> services -> databases and "
                    "queues, with production heat, blast radius and verify layers")
    p_map.add_argument("--run", action="append", required=True, metavar="DIR[=LABEL]",
                       help="a crawl or handoff directory (flows.json); repeat it to draw several on one map. LABEL "
                            "is the name shown instead of the path (default: 'autonomous crawl' / 'scenario: ...')")
    p_map.add_argument("--name", help="the application's name for the page title (default: what the page titles share, "
                                      "else the host of the start URL)")
    p_map.add_argument("--heat", help="traffic file (as for `flowscout heat`), matched in memory against runs that "
                                      "have no production heat yet; the run's own heat is used otherwise")
    p_map.add_argument("--verify", action="append", help="a verify.json; repeat it; the layer is shown when the component is clicked")
    p_map.add_argument("--out", required=True, help="output HTML file")
    p_map.set_defaults(func=cmd_map)

    p_blast = sub.add_parser(
        "blast", help="which flows touch each service/database/queue (from the footprints in flows.json; an "
                      "upper estimate -- 'touched' is not 'needed'); changes no flow")
    p_blast.add_argument("--run", required=True, help="directory of a previous crawl (contains flows.json)")
    p_blast.add_argument("--component", help='one unit to detail and select, e.g. "service:payment", '
                                             '"db:redis@valkey-cart:6379", "queue:kafka:orders"')
    p_blast.add_argument("--out", help="output directory (default: overwrite --run in place)")
    p_blast.add_argument("--negatives", type=int, default=blast.DEFAULT_NEGATIVES,
                         help="with --component: how many flows read completely as NOT touching it to draw "
                              f"for a rerun's control group (default {blast.DEFAULT_NEGATIVES}); drawn once, "
                              "here, so a control and a fault run replay the same set")
    p_blast.add_argument("--seed", type=int, default=0, help="seed of that draw (default 0)")
    p_blast.set_defaults(func=cmd_blast)

    p_rerun = sub.add_parser(
        "rerun", help="replay the flows a blast file selected and RECORD what every step did (no verdicts: "
                      "that is `verify`); a mutating step runs only with --include-mutating")
    p_rerun.add_argument("--run", required=True, help="the reference run the blast file was drawn from (contains flows.json)")
    p_rerun.add_argument("--config", default="", help="where to take the credential values from, if not the file flows.json names")
    p_rerun.add_argument("--blast", required=True, help="blast.json written by `flowscout blast --component ...`")
    p_rerun.add_argument("--out", required=True, help="output directory (rerun.json)")
    p_rerun.add_argument("--label", required=True, choices=list(rerun.LABELS),
                         help="control (nothing broken) or fault (the component is broken): `verify` pairs one of each")
    p_rerun.add_argument("--include-mutating", action="store_true",
                         help="also replay steps the reference classed as mutating (adds to a cart, places an order); "
                              "without it such a step, and the ones after it, are not run")
    p_rerun.add_argument("--wait-ms", type=int, default=rerun.DEFAULT_WAIT_MS,
                         help=f"ceiling of the wait after each step for the requests it started (default {rerun.DEFAULT_WAIT_MS}; "
                              "ends as soon as nothing is pending)")
    p_rerun.add_argument("--no-footprint", action="store_true",
                         help="do not read the backend footprint at the end (read it later with `flowscout footprint --rerun`)")
    p_rerun.add_argument("--footprint-url", help="override the trace backend URL from the reference run's config, for this read only")
    p_rerun.add_argument("--footprint-wait", type=float,
                         help="seconds to wait for the traces to settle (default: the config's max_wait_s, else 60)")
    p_rerun.add_argument("--flagd-file", help="the flagd flag file as it is NOW: its flag state is written into rerun.json "
                                              "(`verify` refuses a control with a flag on)")
    p_rerun.add_argument("--condition", default="",
                         help="free text: what was done to the system for this run (e.g. \"docker stop email\"); "
                              "recorded in rerun.json, and tells `verify` that a fault run with no flag was a fault")
    p_rerun.add_argument("--fault-kind", default="", choices=("", *rerun.FAULT_KINDS),
                         help="what kind of fault this run was taken under (only with --label fault); `map` names it. "
                              "Never guessed: without it the map says the type was not recorded")
    p_rerun.set_defaults(func=cmd_rerun)

    p_verify = sub.add_parser(
        "verify", help="compare a fault rerun with control reruns and say, per flow, whether the blast estimate held "
                       "(confirmed / silent / unexpected / consistent / discovered / no_effect / unknown)")
    p_verify.add_argument("--control", action="append", required=True,
                          help="a control rerun (rerun.json or its directory); repeat it: with one control, "
                               "the system's own variance cannot be told from an effect")
    p_verify.add_argument("--fault", required=True, help="the fault rerun (rerun.json or its directory)")
    p_verify.add_argument("--out", required=True, help="output directory (verify.json)")
    p_verify.add_argument("--fail-on", default="", type=lambda v: [x for x in v.split(",") if x],
                          help="comma-separated verdicts that make the exit code 1 (e.g. unexpected,discovered); "
                               "by default a finished comparison exits 0, a refusal to compare exits 2")
    p_verify.set_defaults(func=cmd_verify)

    p_state = sub.add_parser("state", help="the project baseline: re-take it from a chosen run, settle orphaned confirmations")
    state_sub = p_state.add_subparsers(dest="state_command", required=True)
    p_rebase = state_sub.add_parser(
        "rebase", help="make a finished run the new baseline, keeping TCMS links and approvals (plan only unless --apply)")
    p_rebase.add_argument("--from-run", required=True,
                          help="directory of the crawl to take the baseline from (take it with --no-state, read its report first)")
    p_rebase.add_argument("--config", default="", help="where to take the credential values from, if not the file flows.json names")
    p_rebase.add_argument("--apply", action="store_true", help="write the baseline (the old file is copied byte for byte first)")
    p_rebase.add_argument("--tcms", help="TCMS CSV: lets gap analysis suggest where an orphaned TCMS link now belongs")
    p_rebase.add_argument("--tcms-encoding", help="encoding of the TCMS export when it is not UTF-8, for example cp1251")
    p_rebase.add_argument("--gap-threshold", type=float, default=DEFAULT_THRESHOLD)
    p_rebase.add_argument("--allow-other-start-url", action="store_true")
    p_rebase.add_argument("--allow-other-personas", action="store_true")
    p_rebase.add_argument("--allow-other-locale", action="store_true",
                          help="take a baseline in another primary locale than the one the state was taken in")
    p_rebase.add_argument("--allow-unknown-build", action="store_true")
    p_rebase.set_defaults(func=cmd_state_rebase)
    p_orph = state_sub.add_parser("orphans", help="list the confirmations a rebase could not find again, with candidates")
    p_orph.add_argument("--project", required=True)
    p_orph.add_argument("--variant", default="")
    p_orph.set_defaults(func=cmd_state_orphans)
    p_res = state_sub.add_parser("resolve", help="move an orphan onto a flow of the baseline, or drop it")
    p_res.add_argument("--project", required=True)
    p_res.add_argument("--variant", default="")
    p_res.add_argument("--identity", required=True, help="the orphan's identity")
    p_res.add_argument("--to", help="identity of the baseline flow it now belongs to")
    p_res.add_argument("--drop", action="store_true", help="delete it (what is lost is printed)")
    p_res.set_defaults(func=cmd_state_resolve)

    p_confirm = sub.add_parser(
        "confirm", help="record an operator decision against a flow identity (survives re-crawls)")
    p_confirm.add_argument("--project", required=True, help="project name (as used in the run config)")
    p_confirm.add_argument("--variant", default="",
                            help="configuration label the crawl ran under (config's \"variant\": a customer/tenant, "
                                 "feature-flag set, or environment) -- must match, or this targets a different state file")
    p_confirm.add_argument("--identity", required=True, help="flow identity, from a gap-analysis or report output")
    p_confirm.add_argument("--tcms-id", help="confirm this flow corresponds to this TCMS case id")
    p_confirm.add_argument("--approve", action="store_true", help="approve this flow for future test-case codegen")
    p_confirm.add_argument("--unapprove", action="store_true", help="revoke a previous --approve")
    p_confirm.set_defaults(func=cmd_confirm)

    p_codegen = sub.add_parser(
        "codegen", help="generate test-case drafts + pytest-playwright specs from a completed crawl")
    p_codegen.add_argument("--run", required=True, help="directory of a previous crawl (contains flows.json)")
    p_codegen.add_argument("--out", required=True, help="output directory for drafts.md / test file")
    p_codegen.add_argument("--tcms", help="TCMS CSV export -- default filter is gap flows only when given")
    p_codegen.add_argument("--tcms-encoding", help="encoding of the TCMS export when it is not UTF-8, for example cp1251")
    p_codegen.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD, help="gap-analysis threshold")
    p_codegen.add_argument("--approved-only", action="store_true",
                            help="only flows explicitly approved via 'flowscout confirm --approve'")
    p_codegen.add_argument("--order", choices=("heat", "crawl"), default="heat",
                     help="order of the drafts (numbers stay crawl-order): by production traffic when the run has it (default), or in crawl order")
    p_codegen.set_defaults(func=cmd_codegen)

    p_paths = sub.add_parser(
        "paths", help="shorten and stitch a run's paths and confirm them by replaying on the live app (for codegen)")
    p_paths.add_argument("--run", required=True, help="directory of a previous crawl (contains flows.json)")
    p_paths.add_argument("--config", default="", help="the run's config, when flows.json does not say where it is")
    p_paths.set_defaults(func=cmd_paths)

    p_links = sub.add_parser("links", help="check a run's recorded links of the site by GET (broken, or 404 only when opened directly)")
    p_links.add_argument("--run", required=True, help="directory of a previous crawl (contains flows.json)")
    p_links.add_argument("--config", default="", help="the run's config, when flows.json does not say where it is")
    p_links.add_argument("--rate", type=float, default=links_module.PER_SECOND, help="requests per second (default %(default)s)")
    p_links.add_argument("--max", type=int, default=links_module.AT_MOST, help="most links to ask for (default %(default)s)")
    p_links.set_defaults(func=cmd_links)

    p_serve = sub.add_parser("serve", help="start the local operator UI")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8787)
    p_serve.set_defaults(func=cmd_serve)

    return parser


class MaskedStream:
    """The console without the credential values of whatever runs this process made or read."""

    def __init__(self, stream):
        self._stream = stream

    def write(self, text: str):
        return self._stream.write(urlscrub.scrub_text(redaction.shown(text, in_field=True)))

    def __getattr__(self, name):
        return getattr(self._stream, name)


def main(argv=None):
    try:
        load_dotenv(".env.local", ".env")  # e.g. GEMINI_API_KEY -- see .env.example
    except (OSError, UnicodeError) as exc:      # before any command has started: never that command's exit code 1
        print(f"[flowscout] cannot read .env.local / .env: {type(exc).__name__}", file=sys.stderr)
        sys.exit(COULD_NOT_RUN)
    args = build_parser().parse_args(argv)
    redaction.ACTIVE.clear()
    urlscrub.configure(None)
    out, err = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = MaskedStream(out), MaskedStream(err)      # the console is run output too (CI keeps it)
    try:
        if getattr(args, "tcms", None):
            load_tcms_csv(args.tcms, args.tcms_encoding)   # before any crawl: a file that cannot be read is told at once
        args.func(args)
    except (TcmsFileError, FileNotFoundError) as exc:
        if isinstance(exc, FileNotFoundError) and exc.filename != getattr(args, "tcms", None):
            raise
        print(f"[flowscout] {exc}", file=sys.stderr)
        sys.exit(COULD_NOT_RUN)
    except redaction.ConfigError as exc:        # the config cannot be used as written: a message, not a traceback
        print(f"[flowscout] {exc}", file=sys.stderr)
        sys.exit(COULD_NOT_RUN)
    finally:
        sys.stdout, sys.stderr = out, err


if __name__ == "__main__":
    main()
