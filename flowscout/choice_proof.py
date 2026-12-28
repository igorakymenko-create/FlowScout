"""Is a tile withheld for a word of its name only a value one chooses? Asked by behaviour, on a copy of the page.

The walk replays the path to the page in a context of its own, presses two other members of the tile's group (ones no
word withholds) and reads the group: the second press must take the mark the first one got, leave the rest as they
were, send nothing and stay on the page. The tile itself is not pressed here. A group of two cannot be shown so."""
from __future__ import annotations

import json
from urllib.parse import urlsplit

from .actions import build_locator, step_meta
from .models import Risk, RunResult
from .risk import classify, domain_allowed
from .telemetry_paths import is_telemetry_export

_NOT_TILES = ("button", "input", "a", "select", "textarea", "label")
_PAUSE_MS = 600

# The members of the element's group (same parent, same tag): what each shows and how it is marked.
_GROUP = """el => [...el.parentElement.children].filter(x => x.tagName === el.tagName).map(x => ({
    text: (x.innerText || '').trim(), self: x === el,
    control: x.getAttribute('role') === 'button' || !!x.querySelector('a, button, input:not([type=radio]):not([type=checkbox])'),
    mark: JSON.stringify([x.className && x.className.baseVal === undefined ? x.className : '',
        ['aria-checked', 'aria-pressed', 'aria-selected', 'data-state', 'data-selected'].map(a => x.getAttribute(a)),
        [...x.querySelectorAll('input')].map(i => i.checked)])}))"""


def may_be_tile(candidate) -> bool:
    """A plain element the page listens to, beside others, withheld for a word: what the proof is for."""
    if not (candidate.risk == Risk.MUTATING and candidate.is_choice and candidate.discovered_via == "handler"):
        return False
    meta = json.loads(candidate.selector)
    return ((meta.get("tag") or "") not in _NOT_TILES and meta.get("role") != "button" and not meta.get("submits")
            and candidate.risk_reason.startswith("matches mutating keyword"))


def _plain(text: str, run: RunResult) -> bool:
    netloc = urlsplit(run.start_url).netloc
    return classify(text, None, netloc, [netloc], run.config.get("exclude_patterns"))[0] == Risk.SAFE


def shown_by_pressing(page, meta: dict, run: RunResult, timeout_ms: int = 4000) -> bool:
    """The proof on a page that is already where the tile is."""
    config = run.config
    allowed = list(config.get("allowed_domains") or [urlsplit(run.start_url).netloc])
    sent: list = []

    def note(request) -> None:
        if (request.method not in ("GET", "HEAD", "OPTIONS") and domain_allowed(urlsplit(request.url).netloc, allowed)
                and not is_telemetry_export(request.method, request.url, config.get("telemetry_paths"))):
            sent.append(request.method)

    tile = build_locator(page, meta, timeout_ms=timeout_ms).element_handle(timeout=timeout_ms)
    group = tile.evaluate(_GROUP)
    others = [i for i, m in enumerate(group) if not m["self"] and not m["control"] and m["text"] and _plain(m["text"], run)]
    if len(others) < 2:
        return False
    first, second = others[:2]
    parent = tile.evaluate_handle("el => el.parentElement").as_element()
    tag = tile.evaluate("el => el.tagName")
    url = page.url
    page.on("request", note)
    reads = []
    for i in (first, second):
        member = parent.evaluate_handle("(p, a) => [...p.children].filter(x => x.tagName === a[0])[a[1]]",
                                        [tag, i]).as_element()
        member.click(timeout=timeout_ms)
        page.wait_for_timeout(_PAUSE_MS)
        if page.url != url or sent:
            return False
        now = tile.evaluate(_GROUP)               # a group that was redrawn leaves `tile` detached: it raises
        if len(now) != len(group):
            return False
        reads.append([m["mark"] for m in now])
    after_first, after_second = reads
    return (after_first[first] != after_second[first] and after_first[second] != after_second[second]
            and all(a == b for k, (a, b) in enumerate(zip(after_first, after_second)) if k not in (first, second)))


def behaves_as_choice(browser, config: dict, run: RunResult, path: list, fp: str, candidate, credentials: dict) -> bool:
    """Whether the withheld tile is a choice, shown on a copy of the page (state `fp`, reached by `path`)."""
    from .crawler import _discover_state, _OpenPage, _run_path

    key = (fp, candidate.signature)
    if key not in run.choice_proofs:
        scratch = RunResult(project=run.project, start_url=run.start_url,
                            config={**config, "record_api_calls": False, "otel_propagation": False})
        held = _OpenPage()
        proved = False
        try:
            if _run_path(browser, scratch.config, path, scratch, credentials, open_page=held) is not None:
                if _discover_state(held.page, config["allowed_domains"], scratch)[0] == fp:
                    proved = shown_by_pressing(held.page, step_meta(candidate.selector, None, config), scratch)
        except Exception:
            proved = False                        # not shown: the tile stays withheld
        finally:
            held.close()
        run.choice_proofs[key] = proved
    return run.choice_proofs[key]
