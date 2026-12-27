"""`flowscout scenarios`: what a user can do on the site, and which of it has no test. Code decides what a user can
do (changes something, or a button that was not pressed, or a way in that needs sign-in); the model groups it, names it
and places the test cases. The site is never opened. A view: nothing in the crawler reads it, and no state or baseline
is touched."""
from __future__ import annotations

import html
import json
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from . import blast, draft_text, observed, paths, scenario_model, testcase_draft
from .models import Risk, RunResult

FILE, CACHE = "scenarios.json", "scenarios_cache"
ROLES = {"test": "tests it", "check": "only checks its result", "way_in": "only leads to it"}


# ---- what a user can do, decided from the run ------------------------------------------------------------------------

def _stopped(t) -> bool:
    return t.outcome == "blocked" or any(c.get("method", "GET") != "GET" for c in (t.blocked_requests or []))


def changes_something(run: RunResult, t) -> bool:
    """Whether a performed step changes something. Opening a page, a menu, an accordion or a tab never does."""
    kept = None if t.storage_changed is None else [k for k in t.storage_changed if k not in run.noise_keys]
    if _stopped(t) or t.form_fields or t.is_choice or t.download:
        return True
    if any(c.get("method", "GET").upper() not in ("GET", "HEAD", "OPTIONS") for c in (t.api_calls or [])):
        return True
    url = lambda fp: run.states[fp].url_pattern.split("#")[0] if fp in run.states else None
    link = draft_text.meta(t).get("tag") == "a"
    stays = bool(t.to_fp) and url(t.from_fp) == url(t.to_fp)
    # something kept in the browser changed; a link that opens another page may note that, and changes nothing by it
    if kept and (stays or not link):
        return True
    # a run that did not record the storage: the risk word, on a button that stays on the page
    return kept is None and t.risk == Risk.MUTATING and not link and stays


def sign_in_links(run: RunResult) -> dict:
    """{label: page} of links that lead to a form that signs in and carry the address to come back to."""
    meta = lambda c: json.loads(c.selector) if c.selector else {}
    sends = {urlsplit(s.url_pattern).path for s in run.states.values()
             if any(meta(c).get("formKind") == "post" for c in s.candidates)}
    found = {}
    for s in run.states.values():
        for c in s.candidates:
            parts = urlsplit(meta(c).get("href") or "")
            if parts.path in sends and any(v.startswith("/") for _k, v in parse_qsl(parts.query)):
                found[f'Open "{c.label}"'] = _page(run, s)
    return found


def _page(run: RunResult, state) -> str:
    return state.url_pattern.split("//")[-1]


def seen_after(run: RunResult, run_dir) -> dict:
    """{action label: [what a replay saw after it]} from paths.json; {} when there is none."""
    doc, _problem = paths.load(run, run_dir)
    found: dict = {}
    for entry in (doc or {}).get("flows", {}).values():
        refs, readings = entry.get("path"), entry.get("observed")
        path = paths.resolve(run, refs) if refs else None
        if not path or not readings or len(path) != len(readings) or any("after" not in r for r in readings):
            continue
        for t, line in zip(path, observed.path_words(readings, [bool(t.is_choice) for t in path])):
            if not _stopped(t) and line != "Stays on the page":
                found.setdefault(t.action_label, {}).setdefault(line, 0)
                found[t.action_label][line] += 1
    return {label: sorted(lines, key=lambda x: (-lines[x], x))[:1] for label, lines in found.items()}


def confirmed_paths(run: RunResult, run_dir, found: dict, add) -> None:
    """What the replays of `paths.json` saw change at a step and the crawl did not: an order finished with something
    in the cart. Such an action keeps the way it was seen on, and is marked."""
    doc, _problem = paths.load(run, run_dir)
    if not doc:
        return
    entries = [(e, "stitched") for e in doc.get("stitched", []) if e.get("status") == "confirmed"]
    entries += [(e, "replayed") for e in doc.get("flows", {}).values()]
    for entry, kind in entries:
        steps = paths.resolve(run, entry.get("path")) if entry.get("path") else None
        readings = entry.get("observed")
        if not steps or not readings or len(steps) != len(readings):
            continue
        adder = next((s.action_label for s, r in zip(steps, readings)
                      if entry.get("item") and r.get("item") == entry["item"] and paths.changing(s)), None)
        for i, (t, r) in enumerate(zip(steps, readings)):
            if t.from_fp not in run.states:
                continue
            link = draft_text.meta(t).get("tag") == "a"
            stays = r.get("url_before") == r.get("url_after")
            changed = [k for k in r.get("storage") or [] if k not in run.noise_keys]
            if not (r.get("download") or (changed and (stays or not link))):
                continue
            a = found.get(t.action_label)
            if a is None:
                a = add(t.action_label, _page(run, run.states[t.from_fp]), pressed=True, confirmed=kind,
                        way=[draft_text.step_text(s).replace("**", "") for s in steps[:i + 1]])
                if adder and adder in [s.action_label for s in steps[:i]]:
                    a["after_adding"] = adder
            if r.get("download"):
                a["file"] = r["download"]


def shown_picked(run: RunResult, found: dict) -> None:
    """"preselected" from the first reading of the page that offered the control: a later one may show a press."""
    first: dict = {}
    for s in run.states.values():
        for c in s.candidates:
            if c.preselected is not None:
                first.setdefault(c.label, c.preselected)
    for label, a in found.items():
        for name in (label, f'Click "{label}"'):
            shown = first.get(name, first.get(label.split('"')[1] if label.count('"') >= 2 else label))
            if shown is not None:
                a["preselected"] = shown
                break


def empty_handed(run: RunResult, actions: dict) -> list[str]:
    """A purchase that also goes through with nothing added: no scenario of its own, a finding."""
    found = []
    url = lambda fp: run.states[fp].url_pattern if fp in run.states else None
    for a in actions.values():
        adder = a.get("after_adding")
        if not adder:
            continue
        for f in run.flows:
            labels = [t.action_label for t in f.transitions]
            if any(t.action_label == a["label"] and t.outcome in ("ok", "revisit") and t.storage_changed == []
                   and url(t.from_fp) != url(t.to_fp) and adder not in labels[:i]
                   for i, t in enumerate(f.transitions)):
                found.append(f"An order can be placed with an empty cart: {_names([a['label']])} also goes through "
                             f"when {_names([adder])} was not pressed first. Check that this is intended.")
                break
    return found


def actions_of(run: RunResult, run_dir) -> dict:
    """{id: {label, pages, pressed, blocked, needs_sign_in, seen}, and when recorded "file", "preselected",
    "among", "default"} in the order they are first met."""
    seen, found = seen_after(run, run_dir), {}

    def add(label, where, **more):
        a = found.setdefault(label, {"label": label, "pages": [], "pressed": False, "blocked": False,
                                     "needs_sign_in": False, "seen": [], **more})
        if where not in a["pages"]:
            a["pages"].append(where)
        return a

    for f in run.flows:
        for t in f.transitions:
            if t.from_fp in run.states and changes_something(run, t):
                a = add(t.action_label, _page(run, run.states[t.from_fp]), pressed=True)
                a["blocked"] = a["blocked"] or _stopped(t)
                a["seen"] = [] if a["blocked"] else seen.get(t.action_label, [])
                if t.download:
                    a["file"] = t.download
                picked = t.selection or {}
                if picked.get("preselected"):
                    a["preselected"] = True
                if picked.get("among"):
                    a["among"] = picked["among"]
                if picked.get("default"):
                    a["default"] = picked["default"]
    confirmed_paths(run, run_dir, found, add)
    for (where, _signature), (c, _states) in testcase_draft._withheld_submits(run).items():
        add(f'Click "{c.label}"', where)
    for s in run.skipped_candidates:
        state = run.states.get(s.get("state_fp"))
        if state is None:
            continue
        option = any(c.is_choice and c.label and c.label in s["label"] and c.risk == Risk.MUTATING
                     for c in state.candidates)
        if s["reason"].startswith("matches destructive keyword") or (option and s["reason"].startswith("mutating")):
            add(s["label"], _page(run, state))
    for label, where in sign_in_links(run).items():
        add(label, where, needs_sign_in=True)                       # one already listed stays as it is
    shown_picked(run, found)
    return {f"A{i}": a for i, a in enumerate(found.values(), 1)}


def way_to(run: RunResult, row: dict, actions: dict) -> list[str]:
    """The steps to the last thing this row does; the way to its page when nothing of it was pressed."""
    def shortest(reaches):
        best = None
        for f in run.flows:
            for i, t in enumerate(f.transitions):
                if reaches(t) and (best is None or i + 1 < len(best)):
                    best = f.transitions[:i + 1]
        return [draft_text.step_text(t).replace("**", "") for t in best] if best else []

    if way := actions.get(row.get("last_action"), {}).get("way"):
        return way
    last = actions.get(row.get("last_action"), {}).get("label")
    for label in [last] + [actions[a]["label"] for a in row["actions"]]:
        if steps := shortest(lambda t: t.action_label == label):
            return steps
    for a in row["actions"]:
        where = actions[a]["pages"][0]
        if steps := shortest(lambda t: t.to_fp in run.states and _page(run, run.states[t.to_fp]) == where):
            return steps
    return []


# ---- the model's reading ---------------------------------------------------------------------------------------------

def value_of(action: dict) -> str | None:
    """The value this choice picks: the longest of its group's texts that its label names."""
    return max((v for v in action.get("among") or [] if v in action["label"]), key=len, default=None)


def preselected_values(actions: list[dict]) -> set:
    return ({value_of(a) or a["label"] for a in actions if a.get("preselected")}
            | {a.get("default") for a in actions}) - {None}


def could_also(row: dict, actions: dict) -> str:
    """One short item per group of values this row offers: those no case of it names and the page does not preselect."""
    mine = [actions[a] for a in row["actions"]]
    taken = preselected_values(list(actions.values()))
    taken |= {value_of(actions[a]) for a in row.get("named") or [] if a in actions}
    groups = dict.fromkeys(tuple(a["among"]) for a in mine if value_of(a))
    items = []
    for among in groups:
        left = [v for v in among if v not in taken]
        if left and len(among) > 1:
            items.append(", ".join(left) if len(left) <= 3 else f"{', '.join(left[:2])} and {len(left) - 2} more")
    return "; ".join(items)


def group_request(run: RunResult, actions: dict, cases: list[dict]) -> str:
    payload = {"actions": {k: {"label": a["label"], "pages": a["pages"], "pressed": a["pressed"], "seen_after": a["seen"],
                               **({"needs_sign_in": True} if a["needs_sign_in"] else {}),
                               **({"produces_a_file": True} if a.get("file") else {})} for k, a in actions.items()},
               "preselected_on_the_page": sorted(preselected_values(list(actions.values()))), "optional": "",
               "test_cases": cases}
    return scenario_model.GROUP + "\n" + json.dumps(run.masked(payload), ensure_ascii=False)


def second_request(run: RunResult, rows: list[dict], actions: dict, cases: list[dict]) -> str:
    asked = [{"row": f"R{i}", "what": r["name"], "does": [actions[a]["label"] for a in r["actions"]]}
             for i, r in enumerate(rows, 1)]
    return scenario_model.SECOND + "\n" + json.dumps(run.masked({"ROWS": asked, "CASES": cases}), ensure_ascii=False)


def rows_of(reply: dict, actions: dict, case_ids: set) -> tuple[list[dict], int]:
    """The rows that cite only given ids, and how many did not. A way in that needs sign-in is always its own row."""
    rows, rejected = [], 0
    for r in reply.get("scenarios") or []:
        cited = r.get("cases") or [] if isinstance(r, dict) else []
        if (not isinstance(r, dict) or not r.get("name") or not r.get("actions")
                or any(a not in actions for a in r["actions"]) or any(c.get("id") not in case_ids for c in cited)):
            rejected += 1
            continue
        r = {**r, "cases": [dict(c) for c in cited]}
        signs = [a for a in r["actions"] if actions[a]["needs_sign_in"]]
        if signs and len(signs) < len(r["actions"]):
            r["actions"] = [a for a in r["actions"] if a not in signs]
            rows.append({"name": actions[signs[0]]["label"].split('"')[1], "actions": signs, "cases": [],
                         "last_action": signs[0]})
        rows.append(r)
    return rows, rejected


def _quoted_in(quote, case: dict) -> bool:
    squash = lambda x: " ".join(str(x).split()).lower()
    return bool(quote) and squash(quote) in squash(case["title"] + " " + case["steps"])


def doubts(rows: list[dict], reply: dict, cases: dict) -> None:
    """The second reading marks a row and changes nothing. A claim without words of the case marks nothing."""
    again = {x.get("row"): x.get("cases") or [] for x in reply.get("rows") or [] if isinstance(x, dict)}
    for i, r in enumerate(rows, 1):
        if f"R{i}" not in again:
            r["doubt"] = ["the second reading skipped this row"]
            continue
        mine = {c["id"]: c.get("role") for c in r["cases"]}
        theirs = {c["id"]: c["role"] for c in again[f"R{i}"]
                  if isinstance(c, dict) and c.get("id") in cases and c.get("role") in ROLES
                  and _quoted_in(c.get("quote"), cases[c["id"]])}
        r["doubt"] = [f"a second reading says {k} {ROLES[theirs[k]]}" for k, role in mine.items()
                      if k in theirs and theirs[k] != role]
        if "test" not in mine.values():
            r["doubt"] += [f"a second reading says {k} tests it" for k, role in theirs.items()
                           if role == "test" and k not in mine]


def analyze(run: RunResult, run_dir, cases: list[dict], settings, **transport) -> dict:
    """The scenarios.json document. `state`: "grouped"; "no model"; "not grouped" (the model could not answer: the
    plain list is shown, never a table with a part of its reading missing)."""
    actions = actions_of(run, run_dir)
    doc = {"run_structure_sha256": blast.structure_hash(run), "state": "no model", "message": "", "actions": actions,
           "cases": [{"id": c["id"], "title": c["title"]} for c in cases], "model": None,
           "recorded": any(t.storage_changed is not None for f in run.flows for t in f.transitions),
           "findings": empty_handed(run, actions),
           "no_paths": None if paths.load(run, run_dir)[0] else str(run_dir)}
    if settings is None or not actions:
        return doc
    cache, by_id, answered = Path(run_dir) / CACHE, {c["id"]: c for c in cases}, []
    try:
        reply, model = scenario_model.ask(settings, group_request(run, actions, cases), cache, **transport)
        answered.append(model)
        rows, rejected = rows_of(reply, actions, set(by_id))
        for r in rows:
            r["doubt"] = []
        if cases and rows:
            second, model = scenario_model.ask(settings, second_request(run, rows, actions, cases), cache, **transport)
            answered.append(model)
            doubts(rows, second, by_id)
    except scenario_model.Unavailable as exc:
        limit = isinstance(exc, scenario_model.DailyLimit)
        doc.update(state="not grouped", message=(
            "The model's daily limit is reached. Answers already received are kept: run the command again after the "
            "limit resets." if limit else str(exc)))
        return doc
    other = {k: [x for x in reply.get(k) or [] if isinstance(x, dict) and x.get("id") in by_id]
             for k in ("content_only", "unseen")}
    placed = {c["id"] for r in rows for c in r["cases"]} | {x["id"] for items in other.values() for x in items}
    doc.update(state="grouped", rows=rows, rejected=rejected, **other,
               model={"asked": settings.model, "answered": sorted(set(answered))},
               nowhere=[c for c in by_id if c not in placed],
               unused=[a["label"] for k, a in actions.items() if not any(k in r["actions"] for r in rows)])
    return doc


def save(run: RunResult, run_dir, doc: dict) -> None:
    Path(run_dir, FILE).write_text(json.dumps(run.masked(doc), ensure_ascii=False, indent=1), encoding="utf-8")


def stored(run: RunResult, run_dir) -> dict | None:
    """The scenarios saved for exactly this run; None when there are none or the run has changed since."""
    try:
        doc = json.loads(Path(run_dir, FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return doc if doc.get("run_structure_sha256") == blast.structure_hash(run) else None


# ---- the page --------------------------------------------------------------------------------------------------------

def _esc(x) -> str:
    return html.escape(str(x))


def _names(labels: list[str]) -> str:
    names = [label.split('"')[1] if label.count('"') >= 2 else label for label in labels]
    shown = ", ".join(f'"{n}"' for n in names[:3])
    return shown + (f" and {len(names) - 3} more" if len(names) > 3 else "")


def _how_far(acts: list[dict]) -> list[str]:
    if all(a["needs_sign_in"] for a in acts):
        return ["Needs sign-in. FlowScout did not look further."]
    notes = []
    left = [a["label"] for a in acts if not a["pressed"]]
    if left:
        notes.append(f"FlowScout did not press {_names(left)}. Check by hand.")
    notes += [f"FlowScout pressed {_names([a['label']])} but did not let the site create anything. "
              "Check the result by hand." for a in acts if a["blocked"]]
    if notes:
        return notes
    again = [a["label"] for a in acts if a.get("confirmed")]
    return [f"{_names(again)}: confirmed by a repeat run."] if again else ["FlowScout did all of it."]


def _what_to_check(row: dict, actions: dict) -> str:
    files = list(dict.fromkeys(f"{f['name']} ({f['type']})" if f["type"] else f["name"]
                               for f in (actions[a].get("file") for a in row["actions"]) if f))
    if files:
        return f"<i>FlowScout saw:</i><br>a file is downloaded: {_esc(', '.join(files))}"
    last = actions.get(row.get("last_action"))
    if last and last["pressed"] and last["seen"]:
        seen = last["seen"][0].replace("the badge", "the counter").replace("appeared:", "new on the page:")
        return f"<i>FlowScout saw:</i><br>{_esc(seen.replace('went:', 'no longer on the page:'))}"
    if row.get("suggested_check"):
        return f"<i>A suggestion, FlowScout did not see this:</i><br>{_esc(row['suggested_check'])}"
    return ""


def _row_html(run: RunResult, row: dict, actions: dict, with_cases: bool) -> str:
    acts = [actions[a] for a in row["actions"]]
    cells = []
    steps = "".join(f"<li>{_esc(s)}</li>" for s in way_to(run, row, actions))
    did = f"<details><summary>What FlowScout did</summary><ol>{steps}</ol></details>" if steps else ""
    cells.append(f"<td><b>{_esc(row['name'])}</b>{did}</td>")
    tested = any(c.get("role") == "test" for c in row["cases"])
    if with_cases:
        named = []
        for c in sorted(row["cases"], key=lambda c: (c.get("role") != "test", c["id"])):
            if c.get("role") == "test":
                named.append(_esc(c["id"]) + (f" (up to {_esc(c['up_to'])})" if c.get("up_to") else ""))
            elif c.get("role") == "check":
                named.append(f"{_esc(c['id'])} checks the result")
            else:
                named.append(f"{_esc(c['id'])} also leads here")
        test = "<br>".join(named) if tested else "<b>NO TEST</b>" + "".join(f"<br><small>{x}</small>" for x in named)
        if row.get("doubt"):
            test += f"<br><span class='sc-doubt'>Check this one: {_esc('; '.join(row['doubt']))}.</span>"
        lacks = []
        if row.get("missing_step") and tested:
            lacks.append(f"<p>Your test leaves out a required step: {_esc(row['missing_step'])}</p>")
        bare = [c for c in row.get("no_expected_result") or []
                if any(x["id"] == c and x.get("role") == "test" for x in row["cases"])]
        if bare:                                                                    # a quiet hint, never a fault
            lacks.append(f"<p class='sc-quiet'>{_esc(', '.join(bare))}: the case does not say what should happen at "
                         "the end.</p>")
        also = could_also(row, actions) if tested else ""
        if also:
            lacks.append(f"<p class='sc-quiet'>Could also be tested: {_esc(also)}</p>")
        cells += [f"<td>{test}</td>", f"<td>{''.join(lacks)}</td>"]
    cells += [f"<td>{_what_to_check(row, actions)}</td>",
              f"<td>{'<br>'.join(map(_esc, _how_far(acts)))}</td>"]
    return f"<tr class='{'sc-none' if with_cases and not tested else ''}'>{''.join(cells)}</tr>"


STYLE = ("<style>.sc table{border-collapse:collapse;width:100%;font-size:13.5px}.sc td,.sc th{border:1px solid "
         "var(--border);padding:6px 9px;vertical-align:top;text-align:left}.sc td p{margin:0 0 6px}"
         ".sc tr.sc-none td{background:var(--sem-mutating-bg)}.sc-quiet{color:var(--text-tertiary);font-size:12.5px}"
         ".sc-doubt{color:var(--sem-destructive);font-size:12.5px}.sc summary{cursor:pointer;font-size:12.5px;"
         "color:var(--text-secondary)}</style>")
NOT_YET = ("Not recorded in this run, so not listed: a file that is downloaded, and a change kept only in the browser "
           "(for example, an order finished without sending a form).")
NOT_SEEN = "Not listed: a change that leaves nothing in a request, in the browser's storage or in a file."


def _limits(doc: dict) -> str:
    more = (f"<p class='sc-doubt'>Longer scenarios may be missing: run <code>flowscout paths --run "
            f"{_esc(doc['no_paths'])}</code>, then this command again.</p>") if doc.get("no_paths") else ""
    return f"{more}<p class='sc-quiet'>{NOT_SEEN if doc.get('recorded') else NOT_YET}</p>"


def _findings(doc: dict) -> str:
    return "".join(f"<p class='sc-doubt'><b>{_esc(x)}</b></p>" for x in doc.get("findings") or [])


def section(run: RunResult, doc: dict | None) -> str:
    """The part of report.html; "" when there is nothing stored."""
    if not doc:
        return ""
    actions, titles = doc["actions"], {c["id"]: c["title"] for c in doc["cases"]}
    intro = ("Only things that change something are listed. FlowScout explored the site by itself; it did not run your "
             "tests. Links were not checked.")
    if doc["state"] != "grouped":
        why = (f"<p class='sc-doubt'>Not grouped and not compared with tests: {_esc(doc['message'])}</p>"
               if doc["message"] else
               "<p>No AI model is set up, so these are not grouped into scenarios and not compared with tests.</p>")
        items = "".join(f"<tr><td>{_esc(a['label'])}</td><td>{_esc(', '.join(dict.fromkeys(x.split('?')[0] for x in a['pages'])))}</td>"
                        f"<td>{'<br>'.join(map(_esc, _how_far([a])))}</td></tr>" for a in actions.values())
        table = (f"<table><tr><th>What changes something</th><th>Page</th><th>How far FlowScout got</th></tr>{items}"
                 "</table>") if items else "<p>Nothing that changes something was found.</p>"
        return (f"{STYLE}<section class='sc'><h2>What a user can do</h2><p class='subhead'>{intro}</p>"
                f"{_findings(doc)}{why}{table}"
                f"{_limits(doc)}</section>")

    with_cases = bool(doc["cases"])
    tested = lambda r: any(c.get("role") == "test" for c in r["cases"])
    rows = sorted(doc["rows"], key=lambda r: (with_cases and tested(r), r["name"].lower()))
    heads = ["What a user can do"] + (["Your test", "What your test does not check"] if with_cases else [])
    heads += ["What to check", "How far FlowScout got"]
    table = (f"<table><tr>{''.join(f'<th>{h}</th>' for h in heads)}</tr>"
             f"{''.join(_row_html(run, r, actions, with_cases) for r in rows)}</table>")
    n_no = sum(not tested(r) for r in rows)
    title = (f"What has no test: {n_no} of {len(rows)}" if with_cases else f"What a user can do: {len(rows)}")
    asked, answered = doc["model"]["asked"], ", ".join(doc["model"]["answered"])
    by = answered if answered == asked else f"asked {asked}, answered by {answered}"
    who = f"The names{' and the matching' if with_cases else ''}: an AI model ({_esc(by)}); nobody has checked them."
    tail = ""
    for key, head in (("content_only", "Test cases that only check what a page shows"),
                      ("unseen", "Test cases about parts of the site FlowScout did not reach")):
        if doc.get(key):
            tail += f"<h3>{head}</h3><ul>" + "".join(
                f"<li>{_esc(x['id'])} {_esc(titles.get(x['id'], ''))}</li>" for x in doc[key]) + "</ul>"
    if doc.get("nowhere"):
        tail += f"<p class='sc-doubt'>Not placed anywhere, please check: {_esc(', '.join(doc['nowhere']))}</p>"
    if doc.get("unused"):
        tail += f"<p class='sc-doubt'>Found on the site but in no row: {_esc('; '.join(doc['unused']))}</p>"
    if doc.get("rejected"):
        tail += f"<p class='sc-doubt'>Rows of the model that cited something not given, left out: {doc['rejected']}</p>"
    return (f"{STYLE}<section class='sc'><h2>{title}</h2><p class='subhead'>{intro} {who}</p>{_findings(doc)}{table}{tail}"
            f"{_limits(doc)}</section>")
