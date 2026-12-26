"""Flow -> pytest-playwright test spec (Python, matching this project's
own stack -- no separate Node toolchain needed to even read what was
generated).

Locators use the same priority actions.build_locator() uses at crawl
time (data-test > id > href > text), rebuilt here as source code rather
than called live. Text-based locators are flagged fragile in the output
-- not hypothetically: on Site B, a real trilingual site crawled this
project, roughly half of discovered elements had neither data-test nor
id, so a locale switch would break every text-based locator in a
generated suite outright.

Credentials are never inlined. A form-submit step's field NAMES are on
Transition.form_fields (crawl-time; masked/synthetic VALUES are
deliberately not carried over -- see models.py's Transition docstring).
Generated .fill() calls read real values from os.environ under a
FLOWSCOUT_<FIELD_NAME> convention; anything unset falls back to an
unmissable "TODO_SET_..." placeholder rather than silently reusing
whatever synthetic string the crawl happened to use.

Structural assertions (the flow's own observed, repeatable end state --
guaranteed reproducible by the same isolated-context replay the crawler
itself relies on) are emitted directly. Behavioral assertions are a
single labeled TODO block: FlowScout knows what the app DID, never what
it SHOULD do, and doesn't pretend otherwise (see ROADMAP.md M4).
"""
from __future__ import annotations

import json
import re

from . import urlscrub
from .actions import _PLACE_ONE_JS, _SHOWING_JS, id_selector, step_meta, tag_step
from .draft_text import step_text
from .models import RunResult, Transition
from .testcase_draft import HAND

# Shared header for a combined output file -- render_pytest() below
# returns only a function body, so multiple flows' tests can share one
# import block instead of each repeating it.
PYTEST_IMPORTS = """import os
import re

from playwright.sync_api import Page, expect
"""


def _env_var(field_name: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9]+", "_", field_name).strip("_").upper()
    return f"FLOWSCOUT_{safe}"


def _by_text_expr(el_meta: dict, value: str, located: dict | None) -> str:
    """What actions.locate found the element by on the run being drafted from: the role and name, or the
    text narrowed to the recorded tag. A run without that record takes the tag. Never the text alone."""
    if located and located["by"] == "role":
        found = f"page.get_by_role({json.dumps(located['kind'])}, name={json.dumps(value)}, exact=True)"
    else:
        step = tag_step(el_meta["tag"])
        found = f"page.get_by_text({json.dumps(value)}, exact=True).locator({json.dumps(step)})"
    if located and located.get("matches", 0) > 1:
        return f"{found}.nth({int(located['index'])})"
    return f"{found}.first"


def _link_helper() -> str:
    """actions._showing as the generated file carries it: the same rule, the same scripts."""
    return ("\n\n# Several links may share an address: which one the step was recorded on.\n"
            f"_SHOWING_JS = {_SHOWING_JS!r}\n"
            f"_PLACE_JS = {_PLACE_ONE_JS!r}\n" + _LINK_SOURCE)


_LINK_SOURCE = """

def _link(page, selector, path, text, place=None, regions=None):
    found = page.locator(selector)
    found.first.wait_for(state="attached")
    if found.count() < 2:
        return found.first
    links = found.evaluate_all(_SHOWING_JS, text)
    visible = [x for x in links if x["seen"]]
    hits = [x for x in visible if x["shows"]] or [x for x in links if x["shows"]]
    if hits:
        return found.nth(hits[0]["i"])
    if len(visible) == 1:
        return found.nth(visible[0]["i"])
    if place:
        there = [x["i"] for x in visible or links if found.nth(x["i"]).evaluate(_PLACE_JS, regions) == place]
        if len(there) == 1:
            return found.nth(there[0])
    raise AssertionError(f"several links to {path}, none shows the recorded text")
"""


def _by_address_expr(el_meta: dict, selector: str) -> str:
    """A call of the generated file's own `_link`, which picks among links with one address as a replay does."""
    text = " ".join((el_meta.get("textSourceValue") or el_meta.get("text") or "").split())
    path = el_meta["href"].split("?")[0]
    place = ""
    if el_meta.get("place"):
        regions = el_meta.get("placeRegions") or {"data": [], "noClick": []}
        place = f", {el_meta['place']!r}, {regions!r}"
    return f"_link(page, {json.dumps(selector)}, {json.dumps(path)}, {json.dumps(text)}{place})"


def _locator_expr(el_meta: dict, located: dict | None = None) -> tuple[str, bool]:
    """(python expression, is_fragile). Mirrors actions.build_locator's
    priority; text fallback is the one strategy flagged fragile."""
    if el_meta.get("dataTest"):
        selector = f'[data-test="{el_meta["dataTest"]}"]'
        return f"page.locator({json.dumps(selector)}).first", False
    if el_meta.get("id"):
        selector = id_selector(el_meta["id"])
        return f"page.locator({json.dumps(selector)}).first", False
    if el_meta.get("tag") == "select" and el_meta.get("selectName"):
        selector = f'select[name={json.dumps(el_meta["selectName"])}]'
        index = int(el_meta.get("selectNameIndex") or 0)
        # several selects share the name: position on the page, which is as fragile as it sounds
        return f"page.locator({json.dumps(selector)}).nth({index})", int(el_meta.get("selectNameCount") or 1) > 1
    if el_meta.get("tag") == "select" and el_meta.get("selectOrdinal") is not None:
        # no attribute to find it by: its position among the page's selects
        return f'page.locator("select").nth({int(el_meta["selectOrdinal"])})', True
    if el_meta.get("href"):
        selector = urlscrub.href_selector(el_meta.get("tag", "a"), el_meta["href"])
        return _by_address_expr(el_meta, selector), False
    source = el_meta.get("textSource")
    value = el_meta.get("textSourceValue") or el_meta.get("text", "")
    tag = el_meta.get("tag") or "*"
    if source == "alt":
        return f"page.get_by_alt_text({json.dumps(value)}, exact=True).first", False
    if source in ("aria-label", "title"):
        selector = f"{tag}[{source}={json.dumps(value)}]"
        return f"page.locator({json.dumps(selector)}).first", False
    if not el_meta.get("tag"):
        return None, True
    return _by_text_expr(el_meta, value, located), True      # `value`: the full text when the label was cut


def _url_pattern_to_regex(pattern: str) -> str:
    """normalize_url() marks per-instance segments with '*' -- turn that
    back into a real wildcard after escaping everything else."""
    return re.escape(pattern).replace(re.escape("*"), ".*")


def _step_code(t: Transition, step_num: int, option_param: str = "",
               config: dict | None = None) -> tuple[list[str], bool]:
    """Returns un-indented lines -- render_pytest applies indentation
    once, uniformly, to every body line (steps, structural check, TODO
    block alike). Indenting here too would double it."""
    el_meta = step_meta(t.replay_meta, t.place, config or {}) if t.replay_meta else {}
    lines = [f"# Step {step_num}: {step_text(t)}"]

    if t.form_fields:
        for fname in t.form_fields:
            env = _env_var(fname)
            # We only ever recorded the field's *name* at crawl time, not
            # which attribute it actually was (name/id/placeholder are all
            # candidates -- see actions.fill_enclosing_form) -- so match
            # whichever one is real via a CSS selector list rather than
            # guessing wrong.
            guess = f'[name="{fname}"], {id_selector(fname)}, [placeholder="{fname}"]'
            lines.append(
                f'page.fill({json.dumps(guess)}, os.environ.get({json.dumps(env)}, "TODO_SET_{env}"))'
            )
        lines.append("# NOTE: field selector guessed from name/id/placeholder -- verify it matches your form.")

    located = getattr(t, "located", None)
    expr, is_fragile = _locator_expr(el_meta, located)
    if expr is None:
        lines.append('raise AssertionError("not found: this step was recorded without its element kind -- crawl again")')
        return lines, is_fragile
    if el_meta.get("tag") == "select":
        value = option_param or json.dumps(el_meta.get('selectValue', ''))
        lines.append(f"{expr}.select_option(value={value})")
    else:
        if getattr(t, "focused_first", False):
            lines.append(f"{expr}.focus()      # out of reach of scrolling until focused")
        lines.append(f"{expr}.click()")
    if located and located.get("matches", 0) > 1:
        lines.append(f"# NOTE: positional -- {int(located['matches'])} elements of this kind show this text; "
                     f"#{int(located['index']) + 1} is used.")
    if is_fragile and el_meta.get("tag") == "select":
        lines.append("# NOTE: positional locator -- this select has no data-test, id or name.")
    elif is_fragile:
        lines.append("# NOTE: text-based locator -- fragile against i18n/content changes; "
                      "no data-test or id found for this element.")
    return lines, is_fragile


def pytest_name(key: str, title: str) -> str:
    """`test_<identity>_<suffix>_<slug of the title>`: the key's two parts (the dot becomes `_`) plus a short label a
    person can read in a test report. The key alone is unique; the slug only makes the name readable."""
    slug = re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_")[:40].strip("_") or "flow"
    return f"test_{re.sub(r'[^a-z0-9]+', '_', key.lower()).strip('_')}_{slug}"


def render_pytest(case, prefix: list[Transition], run: RunResult, func_name: str | None = None) -> tuple[str, bool]:
    """Returns (python source, any_fragile_step) for one draft (testcase_draft.DraftCase). A draft with variants is one
    test parametrized over the option values of its last step, the ids being the flow keys. `func_name` lets the caller
    make names unique in one file."""
    split = case.split
    body: list[str] = []
    fragile_any = False
    steps = prefix + split.remainder
    for i, t in enumerate(steps, start=1):
        lines, fragile = _step_code(t, i, option_param="option" if case.variants and i == len(steps) else "",
                                    config=run.config)
        own = i - 1 - len(prefix)
        if 0 <= own < len(case.observed) and not (case.variants and i == len(steps)):
            lines[0] = f"# Step {i}: {case.steps[own]}"          # as the draft names it (a replay may name it better)
            lines.insert(1, f"# observed: {' '.join(case.observed[own].split())}")
        fragile_any = fragile_any or fragile
        body += lines
        body.append("")

    if case.not_performed:
        body += [f"# NOT PERFORMED by FlowScout ({case.not_performed}).",
                 f"# Do it by hand on a test environment: {case.steps[-1].replace(HAND, '').strip()}",
                 *[f"#   {what}" for what, _ in case.choices], ""]

    end_state = run.states.get(split.flow.end_state_fp)
    if end_state:
        regex = _url_pattern_to_regex(end_state.url_pattern)
        body += [
            "# Structural check: observed during the crawl, reproducible -- NOT a behavioral assertion.",
            f'expect(page).to_have_url(re.compile(r"{regex}"))',
            "",
        ]

    body += [
        "# TODO(operator): behavioral assertions go here. FlowScout only knows",
        "# what the app DID during the crawl, not what it SHOULD do -- e.g. order",
        "# totals, error message text, anything specific to your business rules.",
    ]
    body_indented = "\n".join(f"    {line}" if line else "" for line in body)

    func_name = func_name or pytest_name(case.key, case.title)
    keys = case.keys or [case.key]
    notes = [f"    Flow key{'s' if len(keys) > 1 else ''}: {', '.join(keys)}",
             f"    Flow identity: {case.identity}"]
    if case.other_paths:
        notes.append(f"    Other paths to the same result ({len(case.other_paths)}): " + " | ".join(case.other_paths))
    if case.test_data:
        notes.append("    Test data: " + "; ".join(f"{name}: {value}" for name, value in case.test_data))
    notes += [f"    Precondition: {p}" for p in case.preconditions]
    notes += [f"    Note: {n}" for n in case.notes]
    documented = "\n".join(notes).replace("\\", "\\\\").replace('"' * 3, "'" * 3)
    decorator, arguments = "", "page: Page"
    if case.not_performed:
        decorator = f"@pytest.mark.skip(reason={json.dumps('not performed by FlowScout: ' + case.not_performed)})\n"
    if case.variants:
        decorator = ('@pytest.mark.parametrize("option", ' + json.dumps([v.value for v in case.variants])
                     + ", ids=" + json.dumps([v.key for v in case.variants]) + ")\n")
        arguments = "page: Page, option: str"
    quote = '"' * 3
    func_def = (f"{decorator}def {func_name}({arguments}):\n"
                f"    {quote}FlowScout-generated draft.\n"
                f"{documented}\n"
                "    Structural checks below are observed facts, reproducible via the\n"
                "    same isolated-context replay the crawler itself uses. Behavioral\n"
                "    assertions are intentionally left as a TODO -- see module docstring.\n"
                f"    {quote}\n"
                f"    page.goto({json.dumps(run.start_url)})\n\n")
    return func_def + body_indented + "\n", fragile_any
