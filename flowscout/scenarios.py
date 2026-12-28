"""`flowscout scenarios`: which functions of the site have no test. Code decides what a user can do (changes
something, or a button that was not pressed, or a way in that needs sign-in); the model groups it into functions, names
them and places the test cases, in one request. The site is never opened. A view: nothing in the crawler reads it, and no state or baseline
is touched."""
from __future__ import annotations

import html
import json
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from . import blast, draft_text, observed, paths, scenario_model, testcase_draft
from .models import Risk, RunResult

FILE, CACHE = "scenarios.json", "scenarios_cache"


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


def signed_in(run: RunResult) -> bool | None:
    """By what the crawl did. True: it sent a password form and the page that followed has none. False: it sent none and
    was given no saved session. None: it cannot be told (the form stayed, the fields were not recorded, or a saved
    session was given and nothing shows whether it was good)."""
    def password_form(fp):
        fields = run.states[fp].fields if fp in run.states else None
        return None if fields is None else any(f.get("type") == "password" for f in fields)

    sent = [t for f in run.flows for t in f.transitions if t.outcome in ("ok", "revisit")
            and any(word in name.lower() for name in t.form_fields or [] for word in ("pass", "pwd"))]
    if any(password_form(t.to_fp) is False for t in sent):
        return True
    session = any(p.get("storage_state") for p in [run.config] + list(run.config.get("personas") or []))
    return None if sent or session else False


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
                a = add(t.action_label, _page(run, run.states[t.from_fp]), pressed=True, confirmed=kind)
                if adder and adder in [s.action_label for s in steps[:i]]:
                    a["after_adding"] = adder
            if r.get("download"):
                a["file"] = r["download"]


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
    """{id: {label, pages, pressed, blocked, needs_sign_in, seen}, and when recorded "file"} in the order they are
    first met."""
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
    confirmed_paths(run, run_dir, found, add)
    for c, states in testcase_draft._withheld_submits(run).values():
        add(f'Click "{c.label}"', _page(run, run.states[states[0]]))        # the page as every other entry names it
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
    return {f"A{i}": a for i, a in enumerate(found.values(), 1)}


# ---- the model's reading ---------------------------------------------------------------------------------------------

def group_request(run: RunResult, actions: dict, cases: list[dict]) -> str:
    payload = {"actions": {k: {"label": a["label"], "pages": a["pages"], "pressed": a["pressed"], "seen_after": a["seen"],
                               **({"needs_sign_in": True} if a["needs_sign_in"] else {}),
                               **({"produces_a_file": True} if a.get("file") else {})} for k, a in actions.items()},
               "test_cases": cases}
    return scenario_model.GROUP + "\n" + json.dumps(run.masked(payload), ensure_ascii=False)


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


def analyze(run: RunResult, run_dir, cases: list[dict], settings, **transport) -> dict:
    """The scenarios.json document. `state`: "grouped"; "no model"; "not grouped" (the model could not answer: the
    plain list is shown, never a table with a part of its reading missing)."""
    actions = actions_of(run, run_dir)
    doc = {"run_structure_sha256": blast.structure_hash(run), "state": "no model", "message": "", "actions": actions,
           "cases": [{"id": c["id"], "title": c["title"]} for c in cases], "model": None,
           "recorded": any(t.storage_changed is not None for f in run.flows for t in f.transitions),
           "findings": empty_handed(run, actions), "signed_in": signed_in(run)}
    if settings is None or not actions:
        return doc
    cache, by_id, answered = Path(run_dir) / CACHE, {c["id"]: c for c in cases}, []
    try:
        reply, model = scenario_model.ask(settings, group_request(run, actions, cases), cache, **transport)
        answered.append(model)
        rows, rejected = rows_of(reply, actions, set(by_id))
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


def _link(run: RunResult, page: str) -> str:
    """The page as a link to the first address it was seen at."""
    url = next((s.raw_url for s in run.states.values() if _page(run, s) == page), "")
    shown = _esc(page.split("?")[0])
    return f'<a href="{_esc(url)}">{shown}</a>' if url.startswith(("http://", "https://")) else shown


STYLE = ("<style>.sc table{border-collapse:collapse;width:100%;font-size:13.5px}.sc td,.sc th{border:1px solid "
         "var(--border);padding:6px 9px;vertical-align:top;text-align:left}.sc tr.sc-none td{background:"
         "var(--sem-mutating-bg)}.sc-quiet{color:var(--text-tertiary);font-size:12.5px}"
         ".sc-warn{color:var(--sem-destructive);font-size:12.5px}</style>")
NOT_YET = ("Not recorded in this run, so not listed: a file that is downloaded, and a change kept only in the browser "
           "(for example, an order finished without sending a form).")


def _findings(doc: dict) -> str:
    return "".join(f"<p class='sc-warn'><b>{_esc(x)}</b></p>" for x in doc.get("findings") or [])


def _signed_in_line(doc: dict) -> str:
    said = {False: "Not signed in: functions behind sign-in are not listed.",
            None: "Sign-in not confirmed: functions behind sign-in may not be listed."}.get(doc.get("signed_in", True))
    return f"<p class='sc-quiet'>{said}</p>" if said else ""


ONLY = {"part": "only part of", "way_in": "only leads to", "check": "only checks"}


def _cases_under(doc: dict) -> str:
    """The cases that are in no row, each once with why; then what the page does not account for: a case of the file
    that is shown nowhere, and one that is shown in two rows."""
    rows = doc["rows"]
    tested = [x for r in rows for x in sorted({c["id"] for c in r["cases"] if c.get("role") == "test"})]
    why: dict = {}
    for r in rows:
        for c in r["cases"]:
            if c["id"] not in tested:
                said = f"{ONLY.get(c.get('role'), 'no test of')} {r['name']}"
                if said not in why.setdefault(c["id"], []):
                    why[c["id"]].append(said)
    why = {i: " and ".join(said) for i, said in why.items()}
    for x in doc.get("content_only") or []:
        if x["id"] not in tested:
            why.setdefault(x["id"], "only opens pages")
    for x in doc.get("unseen") or []:
        if x["id"] not in tested:
            # a case that needs sign-in says so of any run; it is why the case is missing only when the run had none
            hidden = x.get("needs_sign_in") is True and doc.get("signed_in", True) is not True
            why.setdefault(x["id"], "behind sign-in" if hidden else "about something not found here")
    html_out = ""
    if why:
        parts = [f"{', '.join(sorted(i for i in why if why[i] == w))}: {w}"
                 for w in dict.fromkeys(why[i] for i in sorted(why))]
        html_out += f"<p class='sc-quiet'>Test cases that test no function here. {_esc('; '.join(parts))}.</p>"
    missing = sorted({c["id"] for c in doc["cases"]} - set(tested) - set(why))
    if missing:
        html_out += f"<p class='sc-warn'>Missing from this page, please check: {_esc(', '.join(missing))}</p>"
    twice = sorted({i for i in tested if tested.count(i) > 1})
    if twice:
        html_out += f"<p class='sc-warn'>Shown in more than one row: {_esc(', '.join(twice))}</p>"
    return html_out


def _table(heads: list[str], rows: list[tuple[bool, list[str]]]) -> str:
    body = "".join(f"<tr class='{'sc-none' if marked else ''}'>{''.join(f'<td>{x}</td>' for x in cells)}</tr>"
                   for marked, cells in rows)
    return f"<table><tr>{''.join(f'<th>{h}</th>' for h in heads)}</tr>{body}</table>"


def section(run: RunResult, doc: dict | None) -> str:
    """The part of report.html; "" when there is nothing stored."""
    if not doc:
        return ""
    actions = doc["actions"]
    sign_in = lambda ids: "needs sign-in" if all(actions[a]["needs_sign_in"] for a in ids) else ""
    limits = "" if doc.get("recorded") else f"<p class='sc-quiet'>{NOT_YET}</p>"
    if doc["state"] != "grouped":
        why = (f"Not grouped and not compared with tests: {_esc(doc['message'])}" if doc["message"]
               else "No AI model is set up: not grouped into functions and not compared with tests.")
        items = [(False, [_esc(a["label"]), _link(run, a["pages"][0]), sign_in([k])]) for k, a in actions.items()]
        table = _table(["What changes something", "Page", ""], items) if items else "<p>Nothing was found.</p>"
        return (f"{STYLE}<section class='sc'><h2>Functions of the site</h2><p class='sc-warn'>{why}</p>"
                f"{_findings(doc)}{table}{_signed_in_line(doc)}{limits}</section>")

    with_cases = bool(doc["cases"])
    tests = lambda r: sorted(c["id"] for c in r["cases"] if c.get("role") == "test")
    items = []
    for r in sorted(doc["rows"], key=lambda r: (with_cases and bool(tests(r)), r["name"].lower())):
        last = r.get("last_action") if r.get("last_action") in r["actions"] else r["actions"][0]
        cells = [_esc(r["name"]), _link(run, actions[last]["pages"][0])]
        if with_cases:
            cells.append(_esc(", ".join(tests(r))) or "<b>NO TEST</b>")
        cells.append(sign_in(r["actions"]))
        items.append((with_cases and not tests(r), cells))
    title = (f"Functions with no test: {sum(marked for marked, _ in items)} of {len(items)}" if with_cases
             else f"Functions of the site: {len(items)}")
    asked, answered = doc["model"]["asked"], ", ".join(doc["model"]["answered"])
    by = answered if answered == asked else f"asked {asked}, answered by {answered}"
    who = (f"<p class='sc-quiet'>Only what changes something is listed. Names{' and test matching' if with_cases else ''}"
           f" by an AI model ({_esc(by)}), not checked by a person.</p>")
    tail = _signed_in_line(doc) + (_cases_under(doc) if with_cases else "")
    if doc.get("unused"):
        tail += f"<p class='sc-warn'>Found on the site but in no row: {_esc(_names(doc['unused']))}</p>"
    if doc.get("rejected"):
        tail += f"<p class='sc-warn'>Rows of the model that cited something not given, left out: {doc['rejected']}</p>"
    heads = ["Function", "Page"] + (["Test"] if with_cases else []) + [""]
    return (f"{STYLE}<section class='sc'><h2>{title}</h2>{_findings(doc)}{_table(heads, items)}{tail}{who}{limits}"
            f"</section>")
