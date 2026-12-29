"""`flowscout scenarios`: which functions of the site have no test. Code decides what a user can do (changes
something, or a button that was not pressed, or a way in that needs sign-in); the model groups it into functions, names
them and places the test cases, in one request. The site is never opened. A view: nothing in the crawler reads it, and no state or baseline
is touched."""
from __future__ import annotations

import html
import json
import re
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from . import blast, draft_text, observed, paths, scenario_model, testcase_draft, ways
from .models import Risk, RunResult
from .risk import domain_allowed

FILE, CACHE = "scenarios.json", "scenarios_cache"


# ---- what a user can do, decided from the run ------------------------------------------------------------------------

def _stopped(t) -> bool:
    return t.outcome == "blocked" or any(c.get("method", "GET") != "GET" for c in (t.blocked_requests or []))


# An address that many actions go to: what one request to it did says nothing of another (network_guard.py).
_SHARED = re.compile(r"(^|/)(\$?rpc|graphql|gql|jsonrpc|json-rpc|trpc)(/|$)", re.I)


_MANY = 3


def _background(run: RunResult) -> set:
    """(method, path) of requests that are no step's doing: the run saw the site send them with nothing pressed
    (network_guard.py), or they were held during steps the crawl still judged "ok" on _MANY different controls
    (statistics a site sends late carry no such mark, and go out from any press; a save goes out from one). An
    address that many actions share (/graphql) says nothing by this."""
    seen = {(b["method"], b["path"]) for b in (run.network_guard or {}).get("blocked", []) if b.get("without_a_press")}
    shared = tuple(run.config.get("graphql_paths") or ())
    from_: dict = {}
    for f in run.flows:
        for t in f.transitions:
            for c in (t.blocked_requests or []) if t.outcome == "ok" else ():
                path = c.get("path", "")
                if not (_SHARED.search(path) or (shared and path.endswith(shared))):
                    from_.setdefault((c.get("method", ""), path), set()).add(t.action_label)
    return seen | {k for k, controls in from_.items() if len(controls) >= _MANY}


# Cloudflare's own cookies, set on whatever request: no sign that a step changed anything.
_NOT_THE_SITES = frozenset({"cookie:__cf_bm", "cookie:_cfuvid"})


def _chrome(place: dict | None) -> bool:
    """A place in the frame of the page (navigation, header, footer), not in what the page is about."""
    return ((place or {}).get("landmark") or "").split(":")[0] in ("nav", "header", "footer")


def _object_heading(place: dict | None) -> str:
    """The heading that names what a control acts on: none for a control of the frame, whose heading is the page's."""
    return "" if _chrome(place) else (place or {}).get("heading") or ""


def _held(run: RunResult, t) -> bool:
    """Whether the guard held something of this step's own: not a request to another site, not one the site sends
    with nothing pressed."""
    if not t.blocked_requests:
        return t.outcome == "blocked"
    allowed = run.config.get("allowed_domains") or []
    return any(c.get("method", "GET") != "GET" and (c["method"], c.get("path")) not in _background(run)
               and (not allowed or not c.get("host") or domain_allowed(c["host"], allowed)) for c in t.blocked_requests)


def changes_something(run: RunResult, t) -> bool:
    """Whether a performed step changes something. Opening a page, a menu, an accordion or a tab never does."""
    kept = None if t.storage_changed is None else [k for k in t.storage_changed
                                                  if k not in run.noise_keys and k not in _NOT_THE_SITES]
    menu = t.is_choice and _chrome(t.place) and draft_text.meta(t).get("tag") == "li"
    if _held(run, t) or t.form_fields or (t.is_choice and not menu) or t.download:
        return True
    if any(c.get("method", "GET").upper() not in ("GET", "HEAD", "OPTIONS")
           and (c.get("method", "").upper(), c.get("path")) not in _background(run) for c in (t.api_calls or [])):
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


def _parts(state) -> list[str]:
    return [p for p in urlsplit(state.url_pattern).path.split("/") if p]


def _common_prefix(run: RunResult) -> int:
    """How many leading parts of the path every page shares ("/web/index.php"): they say nothing of where a page is."""
    paths_ = [_parts(s) for s in run.states.values()]
    n = 0
    while len(paths_) > 1 and all(len(p) > n for p in paths_) and len({p[n] for p in paths_}) == 1:
        n += 1
    return n


def place_of(run: RunResult, state, heading: str) -> tuple[str, str]:
    """(section, page) a control is on. The section is the first part of the path after the common prefix; an
    application with one address has no pages to tell apart, so the heading stands for it."""
    if len({tuple(_parts(s)) for s in run.states.values()}) == 1:
        return heading, ""
    parts = _parts(state)[_common_prefix(run):]
    section = parts[0].rsplit(".", 1)[0] if parts else ""
    return section, "/".join(parts)


def _headings(candidate) -> list[str]:
    """The headings a control was found under; [""] when none was read."""
    found = [_object_heading(p) for p in (candidate.places or [])] if candidate is not None else []
    return list(dict.fromkeys(found)) or [""]


def control_name(label: str) -> str:
    """The control's own name in a step's label, for telling whether two controls are called the same."""
    return (label.split('"')[1] if label.count('"') >= 2 else label).strip().casefold()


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


def confirmed_paths(run: RunResult, run_dir, add) -> None:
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
            a = add(t.action_label, run.states[t.from_fp], _object_heading(t.place))
            if not a["pressed"]:
                a.update(pressed=True, confirmed=kind)
                if adder and adder in [s.action_label for s in steps[:i]]:
                    a["after_adding"] = adder
            if r.get("download"):
                a["file"] = r["download"]


def empty_handed(run: RunResult, actions: dict) -> list[str]:
    """A purchase that also goes through with nothing added: no scenario of its own, a finding."""
    found = []
    url = lambda fp: run.states[fp].url_pattern if fp in run.states else None
    said = set()
    for a in actions.values():
        adder = a.get("after_adding")
        if not adder or a["label"] in said:
            continue
        for f in run.flows:
            labels = [t.action_label for t in f.transitions]
            if any(t.action_label == a["label"] and t.outcome in ("ok", "revisit") and t.storage_changed == []
                   and url(t.from_fp) != url(t.to_fp) and adder not in labels[:i]
                   for i, t in enumerate(f.transitions)):
                said.add(a["label"])
                found.append(f"An order can be placed with an empty cart: {_names([a['label']])} also goes through "
                             f"when {_names([adder])} was not pressed first. Check that this is intended.")
                break
    return found


_COUNTED = re.compile(r"^\d+\s+(comments?|shares?|likes?|replies|reply)$", re.I)


def _no_function(a: dict) -> bool:
    """A control that does nothing of its own, unless the guard held a request of it: a row's unnamed checkbox
    ("Select ..."), "Back", a form left by its "Cancel", and a count that opens what it counts ("0 Comments")."""
    if a["blocked"] or a.get("file"):
        return False
    name = control_name(a["label"]).strip()
    return (name.casefold() == "back" or bool(_COUNTED.match(name))
            or (name.casefold() == "cancel" and a["label"].startswith("Fill form and submit"))
            or (a["label"].startswith("Toggle ") and name.casefold() in ("checkbox", "")))


def actions_of(run: RunResult, run_dir) -> dict:
    """{id: {label, pages, section, heading, pressed, blocked, needs_sign_in, seen, and when recorded "file"}} in the
    order they are first met. One entry is one control on one page under one heading."""
    seen, found = seen_after(run, run_dir), {}

    def add(label, state, heading="", **more):
        section, page = place_of(run, state, heading)
        a = found.setdefault((label, page, heading), {
            "label": label, "pages": [_page(run, state)], "section": section, "page": page, "heading": heading,
            "pressed": False, "blocked": False, "needs_sign_in": False, "seen": [], **more})
        return a

    def framed(a, place):
        a["frame"] = a.get("frame", False) or _chrome(place)
        return a

    def listed(label, state, **more):
        """A control that was not pressed: one entry for each heading of its page it has not been pressed under."""
        same = [c for c in state.candidates if c.label and f'"{c.label}"' in label or c.label == label]
        for heading in _headings(same[0] if same else None):
            a = add(label, state, heading, **more)
            for place in (same[0].places or []) if same else []:
                framed(a, place)

    for f in run.flows:
        for t in f.transitions:
            if t.from_fp in run.states and changes_something(run, t):
                a = framed(add(t.action_label, run.states[t.from_fp], _object_heading(t.place)), t.place)
                a["pressed"] = True
                a["blocked"] = a["blocked"] or _stopped(t)
                a["seen"] = [] if a["blocked"] else seen.get(t.action_label, [])
                a["choice"] = a.get("choice", False) or bool(t.is_choice)
                if t.download:
                    a["file"] = t.download
    confirmed_paths(run, run_dir, add)
    for c, states in testcase_draft._withheld_submits(run).values():
        for fp in states:
            listed(f'Click "{c.label}"', run.states[fp])
    for s in run.skipped_candidates:
        state = run.states.get(s.get("state_fp"))
        if state is None:
            continue
        option = any(c.is_choice and c.label and c.label in s["label"] and c.risk == Risk.MUTATING
                     for c in state.candidates)
        if s["reason"].startswith("matches destructive keyword") or (option and s["reason"].startswith("mutating")):
            listed(s["label"], state)
    for label, where in sign_in_links(run).items():
        state = next(x for x in run.states.values() if _page(run, x) == where)
        if not any(a["label"] == label for a in found.values()):     # one already listed stays as it is
            listed(label, state, needs_sign_in=True)
    return {f"A{i}": a for i, a in enumerate((a for a in found.values() if not _no_function(a)), 1)}


# ---- rows: the object comes from the page and the form, the model only names and groups --------------------------------

def _routes_to(run: RunResult, a: dict) -> list:
    """The recorded ways to an action: the steps before it was pressed, or before its page was first reached."""
    routes, holders = [], set()
    if not a["pressed"]:
        holders = {fp for fp, s in run.states.items() if _page(run, s) in a["pages"]
                   and any(f'"{c.label}"' in a["label"] for c in s.candidates if c.label)}
    for f in run.flows:
        for i, t in enumerate(f.transitions):
            state = run.states.get(t.from_fp)
            if a["pressed"] and t.action_label == a["label"] and state and _page(run, state) in a["pages"]:
                routes.append(f.transitions[:i])
                break
            if not a["pressed"] and t.to_fp in holders:
                routes.append(f.transitions[:i + 1])
                break
    return routes


def steps_of(run: RunResult, actions: dict, ids: list, last: str) -> list:
    """Of one function's actions, those that are only steps towards `last`: a step every recorded way to it takes,
    or a value chosen on the same page (it sends nothing by itself). A step is not a row. Nothing else is folded."""
    routes = _routes_to(run, actions[last])
    found = []
    for i in ids:
        a = actions[i]
        if i == last or not a["pressed"]:
            continue
        value = a.get("choice") and not actions[last].get("choice") and a["page"] == actions[last]["page"]
        if value or routes and all(any(t.action_label == a["label"] for t in r) for r in routes):
            found.append(i)
    return found


def _contradict(a: str, b: str) -> bool:
    return bool(a and b) and a.casefold() != b.casefold()


_VERB = re.compile(r"^(view|add|edit|save|assign|submit|search|define|create|update|delete|remove|apply|configure|purge)"
                   r"(?=[A-Z_\-]|$)")
_ID = re.compile(r"^(\*|%2A|\d+|\{id\}|:id)$", re.I)


def _kind(a: dict) -> tuple[bool, str]:
    """(whether the address is one item's, the action it names) of the page a control is on."""
    address = urlsplit("//" + a["pages"][0])
    parts = [p for p in address.path.split("/") if p]
    named = [p for p in parts if not _ID.match(p)]
    # the last part that names an action: "viewDetails/empNumber/*" names it before the id's own key
    verbs = [m.group(1) for p in named if (m := _VERB.match(p))]
    return bool(address.query) or len(named) < len(parts), verbs[-1] if verbs else ""


def _effects(run: RunResult, a: dict) -> frozenset:
    """What presses of this control were seen to change: keys kept in the browser and requests other than a read."""
    seen = set()
    for f in run.flows:
        for t in f.transitions:
            if (t.action_label != a["label"] or t.from_fp not in run.states
                    or _page(run, run.states[t.from_fp]) not in a["pages"]):
                continue
            seen.update(k for k in t.storage_changed or [] if k not in run.noise_keys and k not in _NOT_THE_SITES)
            seen.update(f"{c['method']} {c.get('path')}" for c in t.api_calls or []
                        if c.get("method", "GET").upper() not in ("GET", "HEAD", "OPTIONS")
                        and (c["method"].upper(), c.get("path")) not in _background(run))
    return frozenset(seen)


def _same_place(run: RunResult, x: list, y: list, actions: dict) -> bool:
    """Whether two controls may be one: both in the frame of the page; or on pages whose addresses name no different
    action, and either of the same kind or seen to change the same thing (a list and one item of it). In doubt they
    are two."""
    if all(actions[i].get("frame") for i in x + y):
        return True
    kinds = {_kind(actions[i]) for i in x + y}
    if len(kinds) == 1:
        return True
    done = {_effects(run, actions[i]) for i in x + y}
    return len({verb for _, verb in kinds}) == 1 and len(done) == 1 and bool(next(iter(done)))


def split_rows(run: RunResult, rows: list, actions: dict) -> tuple[list, list, list]:
    """(rows that hold one object each, the joins made, the steps folded). The model's row is cut by page and
    heading; two of the cuts are one row only when they have a control of the same name, the model names the same
    object for both and their headings do not contradict."""
    parts, folded = [], []
    for r in rows:
        ids = list(dict.fromkeys(r["actions"]))
        last = r.get("last_action") if r.get("last_action") in ids else ids[-1]
        steps = steps_of(run, actions, ids, last)
        folded += [{"row": r["name"], "step": actions[i]["label"], "of": actions[last]["label"]} for i in steps]
        cut: dict = {}
        for i in ids:
            if i not in steps:
                cut.setdefault((actions[i]["page"], actions[i]["heading"]), []).append(i)
        for key, own in cut.items():
            cases = [c for c in r["cases"] if len(cut) == 1 or c.get("action") in own
                     or (c.get("action") in steps and last in own)]
            parts.append({"name": r["name"], "object": str(r.get("object") or "").strip().casefold(), "keys": [key],
                          "actions": own, "cases": cases, "cut": len(cut) > 1,
                          "last_action": last if last in own else own[-1]})
    joined, shared_names = [], {}
    name_of = lambda p: {control_name(actions[i]["label"]) for i in p["actions"]}
    for p in parts:
        into = next((q for q in joined if p["object"] and p["object"] == q["object"] and name_of(p) & name_of(q)
                     and not any(_contradict(x[1], y[1]) for x in p["keys"] for y in q["keys"])
                     and _same_place(run, p["actions"], q["actions"], actions)), None)
        if into is None:
            joined.append(p)
            continue
        shared_names.setdefault(id(into), sorted(name_of(p) & name_of(into))[0])
        into["keys"] += p["keys"]
        into["actions"] += p["actions"]
        into["cases"] += [c for c in p["cases"] if c not in into["cases"]]
    joins = [{"row": p["name"], "control": shared_names[id(p)], "object": p["object"],
              "pages": [f"{k[0]} {k[1]}".strip() for k in p["keys"]]} for p in joined if id(p) in shared_names]
    names = [p["name"] for p in joined]
    for p in joined:
        if names.count(p["name"]) > 1:                       # two rows from one of the model's: say which is which
            page, heading = p["keys"][0]
            p["name"] = f'{p["name"]} ({heading or page or control_name(actions[p["actions"][0]]["label"])})'
    return joined, joins, folded


# ---- the model's reading ---------------------------------------------------------------------------------------------

def in_order(actions: dict) -> dict:
    """{id in the question: id here}: the question numbers what a user can do by what it is, not by when the walk met
    it, so the same set asks the same."""
    ordered = sorted(actions, key=lambda i: (actions[i]["pages"][0], actions[i].get("heading", ""), actions[i]["label"]))
    return {f"A{n}": i for n, i in enumerate(ordered, 1)}


def question_key(run: RunResult, actions: dict, cases: list[dict]) -> str:
    """What a kept answer is for: the cases and the set of functions."""
    return json.dumps(run.masked({"functions": sorted([a["label"], a["pages"][0], a.get("heading", "")]
                                                      for a in actions.values()),
                                  "cases": sorted(cases, key=lambda c: c["id"])}), ensure_ascii=False, sort_keys=True)


def group_request(run: RunResult, actions: dict, cases: list[dict]) -> str:
    actions = {n: actions[i] for n, i in in_order(actions).items()}
    cases = sorted(cases, key=lambda c: c["id"])
    payload = {"actions": {k: {"label": a["label"], "pages": a["pages"], "pressed": a["pressed"], "seen_after": a["seen"],
                               **({"heading": a["heading"]} if a["heading"] else {}),
                               **({"needs_sign_in": True} if a["needs_sign_in"] else {}),
                               **({"produces_a_file": True} if a.get("file") else {})} for k, a in actions.items()},
               "test_cases": cases}
    return scenario_model.GROUP + "\n" + json.dumps(run.masked(payload), ensure_ascii=False)


def renumbered(reply: dict, ids: dict) -> dict:
    """The answer in this run's ids; an id that was not given stays one, and its row is left out."""
    said = lambda x: ids.get(x, f"?{x}") if isinstance(x, str) else x
    rows = []
    for r in reply.get("scenarios") or []:
        if isinstance(r, dict):
            r = dict(r)
            if isinstance(r.get("actions"), list):
                r["actions"] = [said(a) for a in r["actions"]]
            if r.get("last_action"):
                r["last_action"] = said(r["last_action"])
            if isinstance(r.get("cases"), list):
                r["cases"] = [{**c, "action": said(c["action"])} if isinstance(c, dict) and c.get("action") else c
                              for c in r["cases"]]
        rows.append(r)
    return {**reply, "scenarios": rows}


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


def assignments(config: dict) -> list[dict]:
    """"scenarios": {"assign": [{"case": "X-1", "control": "Save", "heading": "Add Employee"}]}; "heading" and "page"
    narrow it. ValueError for anything else."""
    given = (config.get("scenarios") or {}).get("assign") or []
    if not isinstance(given, list) or not all(isinstance(x, dict) and x.get("case") and x.get("control") for x in given):
        raise ValueError('"scenarios.assign" must be a list like [{"case": "X-1", "control": "Save", '
                         '"heading": "Add Employee"}]')
    return given


def assign_by_hand(doc: dict, given: list[dict]) -> None:
    """What the user says tests what: over the model's reading, and without one. What matches nothing is said."""
    actions, known = doc["actions"], {c["id"] for c in doc["cases"]}
    placed, unmatched = {}, []
    for x in given:
        ids = [i for i, a in actions.items()
               if control_name(a["label"]).casefold() == str(x["control"]).casefold()
               and (not x.get("heading") or a.get("heading", "").casefold() == str(x["heading"]).casefold())
               and (not x.get("page") or str(x["page"]) in a["pages"][0])]
        if not ids or x["case"] not in known:
            unmatched.append(f"{x['case']} on {x['control']}" + (f" under {x['heading']}" if x.get("heading") else ""))
            continue
        placed.setdefault(x["case"], []).extend(ids)
    doc["unmatched_by_hand"] = unmatched
    doc["by_hand"] = {}
    for case, ids in placed.items():
        for i in ids:
            doc["by_hand"].setdefault(i, []).append(case)
    if doc["state"] != "grouped":
        return
    for r in doc["rows"]:
        r["cases"] = [c for c in r["cases"] if c["id"] not in placed]
    for case, ids in placed.items():
        for r in doc["rows"]:
            if set(ids) & set(r["actions"]):
                r["cases"].append({"id": case, "role": "test", "by_hand": True})
    for name in ("content_only", "unseen"):
        doc[name] = [x for x in doc.get(name) or [] if x["id"] not in placed]
    doc["nowhere"] = [c for c in doc.get("nowhere") or [] if c not in placed]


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
        reply, model = scenario_model.ask(settings, group_request(run, actions, cases), cache,
                                          kept_for=question_key(run, actions, cases), **transport)
        answered.append(model)
        rows, rejected = rows_of(renumbered(reply, in_order(actions)), actions, set(by_id))
        rows, joins, folded = split_rows(run, rows, actions)
    except scenario_model.Unavailable as exc:
        limit = isinstance(exc, scenario_model.DailyLimit)
        doc.update(state="not grouped", message=(
            "The model's daily limit is reached. Answers already received are kept: run the command again after the "
            "limit resets." if limit else str(exc)))
        return doc
    other = {k: [x for x in reply.get(k) or [] if isinstance(x, dict) and x.get("id") in by_id]
             for k in ("content_only", "unseen")}
    placed = {c["id"] for r in rows for c in r["cases"]} | {x["id"] for items in other.values() for x in items}
    held = {i for r in rows for i in r["actions"]}
    steps = {f["step"] for f in folded}
    doc.update(state="grouped", rows=rows, rejected=rejected, joins=joins, folded=folded, **other,
               model={"asked": settings.model, "answered": sorted(set(answered))},
               nowhere=[c for c in by_id if c not in placed],
               unused=[a["label"] for k, a in actions.items() if k not in held and a["label"] not in steps])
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


def _table(heads: list[str], rows: list[tuple]) -> str:
    """`rows`: (marked, cells) or (marked, cells, section); a section's name is written once, above its rows."""
    body, current = "", None
    for marked, cells, *section in rows:
        if section and section[0] != current:
            current = section[0]
            title = current.replace("-", " ").replace("_", " ").capitalize() or "Start page"
            body += f"<tr><th colspan='{len(heads)}'>{_esc(title)}</th></tr>"
        body += f"<tr class='{'sc-none' if marked else ''}'>{''.join(f'<td>{x}</td>' for x in cells)}</tr>"
    return f"<table><tr>{''.join(f'<th>{h}</th>' for h in heads)}</tr>{body}</table>"


_CUT = (("breadth limit", "the breadth limit"), ("max_depth", "the depth limit"), ("max_flows", "max_flows"),
        ("max_states", "max_states"), ("repeat cap", "the repeat limit"))
_SAFETY = ("matches destructive keyword", "mutating action withheld")


def not_opened(run: RunResult) -> dict:
    """Controls the crawl saw and never pressed, each once for its page: {"cut": {limit: n}, "sections": {name: n},
    "other": n, "withheld": {(page, control name)}}. Links that leave the site are not counted."""
    pressed = {(run.states[t.from_fp].url_pattern, t.action_label) for f in run.flows for t in f.transitions
               if t.from_fp in run.states}
    seen: dict = {}
    for s in run.skipped_candidates:
        state = run.states.get(s.get("state_fp"))
        reason = s.get("reason") or ""
        if state is None or reason.startswith("external navigation"):
            continue
        k = (state.url_pattern, s.get("label") or "")
        if k not in pressed:
            seen.setdefault(k, (state, []))[1].append(reason)
    out = {"cut": {}, "sections": {}, "other": 0, "withheld": set()}
    for (_url, label), (state, reasons) in seen.items():
        if any(r.startswith(_SAFETY) for r in reasons):
            out["withheld"].add((_page(run, state), ways.name_of(label)))
            continue
        limit = next((said for word, said in _CUT if any(word in r for r in reasons)), None)
        if limit is None:
            out["other"] += 1
            continue
        out["cut"][limit] = out["cut"].get(limit, 0) + 1
        name = place_of(run, state, "")[0]
        out["sections"][name] = out["sections"].get(name, 0) + 1
    return out


def _title(section: str) -> str:
    return section.replace("-", " ").replace("_", " ").capitalize() or "Start page"


def _based_on(run: RunResult, actions: dict) -> str:
    """Under the table, always: what the page cannot speak of."""
    left = not_opened(run)
    # by path: the same form at "login?next=..." is the form of the row
    listed = {(page.split("?")[0], control_name(a["label"])) for a in actions.values() for page in a["pages"]}
    withheld = sorted({name for page, name in left["withheld"]
                       if name and (page.split("?")[0], control_name(f'"{name}"')) not in listed})
    said = ["Based on what the crawl opened."]
    cut = sorted(left["cut"].items(), key=lambda x: -x[1])
    if cut:
        most = sorted(left["sections"].items(), key=lambda x: (-x[1], x[0]))[:3]
        said.append(f"Not opened: {sum(n for _, n in cut)} controls, cut by "
                    + ", ".join(f"{name} ({n})" for name, n in cut) + "; most in "
                    + ", ".join(f"{_title(name)} ({n})" for name, n in most) + ".")
    else:
        said.append("No control was cut by a limit.")
    if left["other"]:
        said.append(f"A further {left['other']} could not be pressed.")
    if withheld:
        said.append("Withheld by a safety word and in no row above: " + ", ".join(withheld) + ".")
    return f"<p class='sc-quiet'>{_esc(' '.join(said))}</p>"


# ---- the page's ways --------------------------------------------------------------------------------------------------

def wanted_ways(doc: dict) -> list[dict]:
    """The actions a way is shown for: of each row with no test its completing one; without a model, every one."""
    actions = doc["actions"]
    if doc["state"] != "grouped":
        return list(actions.values())
    return [actions[r.get("last_action") if r.get("last_action") in r["actions"] else r["actions"][0]]
            for r in doc["rows"] if not any(c.get("role") == "test" for c in r["cases"])]


def _way(doc: dict, action: dict) -> str:
    found = doc.get("routes") or {}
    key = ways.key(action)
    if key not in found:
        return ""
    line = found[key]
    if not line:                                             # the row keeps its page link
        return ""
    return " &gt; ".join([_esc(w) for w in line["steps"]] + [f"<b>{_esc(line['last'])}</b>"])


def _ways_note(doc: dict) -> str:
    """Under the table, when ways were asked for: how many of them were walked, and what a shown one is."""
    found = doc.get("routes") or {}
    tried = [found[k] for k in dict.fromkeys(ways.key(a) for a in wanted_ways(doc)) if k in found]
    if not tried:
        return ""
    walked = [line for line in tried if line]
    said = (f"A way there was verified for {len(walked)} of {len(tried)} "
            f"{'functions with no test' if doc['state'] == 'grouped' else 'things tried'}; a row without one has the "
            "page link only. Experimental: unreliable on large sites or shared data.")
    if walked:
        said += " The last name, in bold, is not pressed."
    if any(line.get("cut") for line in walked):
        said += " The crawl's limits cut controls on pages of these routes: a shorter way may exist."
    return f"<p class='sc-quiet'>{_esc(said)}</p>"


def section(run: RunResult, doc: dict | None) -> str:
    """The part of report.html; "" when there is nothing stored."""
    if not doc:
        return ""
    actions = doc["actions"]
    sign_in = lambda ids: "needs sign-in" if all(actions[a]["needs_sign_in"] for a in ids) else ""
    limits = "" if doc.get("recorded") else f"<p class='sc-quiet'>{NOT_YET}</p>"
    with_ways = bool(doc.get("routes"))
    unmatched = (f"<p class='sc-warn'>Set by hand and matching nothing here: "
                 f"{_esc('; '.join(doc['unmatched_by_hand']))}</p>") if doc.get("unmatched_by_hand") else ""
    if doc["state"] != "grouped":
        why = (f"Not grouped and not compared with tests: {_esc(doc['message'])}" if doc["message"]
               else "No AI model is set up: not grouped into functions and not compared with tests.")
        if doc.get("by_hand"):
            why += " The Test column holds only what was set by hand (\"scenarios\": {\"assign\": ...})."
        by_hand = doc.get("by_hand") or {}
        items = []
        for k, a in sorted(actions.items(), key=lambda x: (x[1].get("section") or "", x[1].get("page") or "")):
            name = ways.name_of(a["label"]) + (f" \u2014 {a['heading']}" if a.get("heading") else "")
            notes = [sign_in([k]), "" if a["pressed"] else "seen, not pressed"]
            cells = ([_esc(name), _link(run, a["pages"][0])] + ([_way(doc, a)] if with_ways else [])
                     + ([_esc(", ".join(by_hand.get(k, [])))] if by_hand else [])
                     + [", ".join(n for n in notes if n)])
            items.append((False, cells, a.get("section") or ""))
        heads = (["What changes something", "Page"] + (["Way there"] if with_ways else [])
                 + (["Test"] if by_hand else []) + [""])
        table = _table(heads, items) if items else "<p>Nothing was found.</p>"
        return (f"{STYLE}<section class='sc'><h2>What changes something: {len(items)}</h2><p class='sc-warn'>{why}</p>"
                f"{_findings(doc)}{table}{_ways_note(doc)}{_based_on(run, actions)}{unmatched}{_signed_in_line(doc)}"
                f"{limits}</section>")

    with_cases = bool(doc["cases"])
    tests = lambda r: sorted(c["id"] for c in r["cases"] if c.get("role") == "test")
    items = []
    section_of = lambda r: actions[r["actions"][0]].get("section") or ""
    for r in sorted(doc["rows"], key=lambda r: (section_of(r), with_cases and bool(tests(r)), r["name"].lower())):
        last = r.get("last_action") if r.get("last_action") in r["actions"] else r["actions"][0]
        also = list(dict.fromkeys(actions[i]["pages"][0] for i in r["actions"]
                                  if actions[i]["pages"][0] != actions[last]["pages"][0]))
        where = _link(run, actions[last]["pages"][0])
        if also:
            where += f"<br><span class='sc-quiet'>also on: {', '.join(_link(run, p) for p in also)}</span>"
        cells = [_esc(r["name"]), where]
        if with_ways:
            cells.append("" if tests(r) else _way(doc, actions[last]))
        if with_cases:
            hand = {c["id"] for c in r["cases"] if c.get("by_hand")}
            cells.append(", ".join(_esc(i) + (" (by hand)" if i in hand else "") for i in tests(r))
                         or "<b>no test found</b>")
        notes = [sign_in(r["actions"]),
                 "" if any(actions[i]["pressed"] for i in r["actions"]) else "seen, not pressed"]
        cells.append(", ".join(n for n in notes if n))
        items.append((with_cases and not tests(r), cells, section_of(r)))
    title = (f"No test found for {sum(marked for marked, *_ in items)} of {len(items)} functions" if with_cases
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
    heads = ["Function", "Page"] + (["Way there"] if with_ways else []) + (["Test"] if with_cases else []) + [""]
    return (f"{STYLE}<section class='sc'><h2>{title}</h2>{_findings(doc)}{_table(heads, items)}{_ways_note(doc)}"
            f"{_based_on(run, actions)}{unmatched}{tail}{who}{limits}</section>")
