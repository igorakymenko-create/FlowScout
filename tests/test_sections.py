"""The walk's budget is shared between the start pages a sitemap gives, by section and then by page."""
import pytest

from flowscout import sections
from flowscout.crawler import _walk_by_sections, crawl
from flowscout.models import RunResult
from flowscout.report import render_html

from tests.modern_site import serve


@pytest.mark.parametrize("urls,wanted", [
    (["https://x.test/audit", "https://x.test/tools/a", "https://x.test/tools/b", "https://x.test/blog/1"],
     ["/audit", "/tools", "/tools", "/blog"]),
    (["https://x.test/en/audit", "https://x.test/de/audit", "https://x.test/pt-BR/blog/1"], ["/audit", "/audit", "/blog"]),
    (["https://x.test/docs/app/a", "https://x.test/docs/app/b/c"], ["/a", "/b"]),          # what all have in common
    (["https://x.test/blog/1", "https://x.test/blog/2"], ["/1", "/2"]),                    # one folder: its pages
    (["https://x.test/qa/one", "https://x.test/go/two"], ["/qa", "/go"]),                  # no language codes
    (["https://x.test/", "https://x.test/en", "https://x.test/about"], ["/", "/", "/about"]),
])
def test_the_section_of_an_address(urls, wanted):
    assert sections.names(urls) == wanted


class Walk:
    """A walk that only counts: each unit of a stack is one path (and, with `states`, one new page)."""

    def __init__(self, run, max_flows):
        self.run, self.max_flows, self.turns = run, max_flows, []

    def __call__(self, stack, until):
        if until is None:
            self.turns.append(("rest", len(stack)))
            return
        name, done = stack[-1][0], 0
        while stack and len(self.run.flows) < until[0] and len(self.run.flows) < self.max_flows:
            stack[-1][1] -= 1
            if not stack[-1][1]:
                stack.pop()
            self.run.flows.append(name)
            done += 1
        self.turns.append((name, done))


def share(pages, max_flows, root=100):
    run = RunResult(project="t", start_url="https://x.test/", config={})
    walk = Walk(run, max_flows)
    # a "frame" here is [name, paths it can give]; a stack of the root is [[root frame]]
    seeded = [(f"https://x.test{path}", [path, n]) for path, n in pages]
    _walk_by_sections(walk, run, ["start", root], seeded, 10**6, max_flows, 0, 0)
    return run, walk


def counts(run):
    return {name: run.flows.count(name) for name in dict.fromkeys(run.flows)}


def test_the_start_page_comes_first_and_every_section_has_a_turn_before_any_has_a_second():
    run, walk = share([("/audit", 100), ("/tools/a", 100), ("/blog/1", 100), ("/blog/2", 100)], 40)
    assert [name for name, _ in walk.turns][:5] == ["start", "/audit", "/tools/a", "/blog/1", "/blog/2"]
    assert counts(run) == {"start": 10, "/audit": 10, "/tools/a": 10, "/blog/1": 5, "/blog/2": 5}
    assert run.sections_left_out == [] and walk.turns[-1][0] == "rest"      # what was not pressed is named at the end


def test_what_one_section_does_not_use_goes_to_the_others_and_set_aside_pages_are_taken_up_again():
    run, _ = share([("/audit", 2), ("/blog/1", 100)], 30)
    assert counts(run)["/audit"] == 2 and len(run.flows) == 30
    assert counts(run)["start"] >= 10 and counts(run)["/blog/1"] >= 10


def test_a_section_the_limit_never_reached_is_named():
    run, _ = share([("/a", 5), ("/b", 5), ("/c", 5)], 2)
    assert run.sections_left_out == ["/b", "/c"]
    back = RunResult.from_json(run_json(run))
    assert back.sections_left_out == ["/b", "/c"]
    assert "Sections of the sitemap that got nothing:</b> /b, /c" in render_html(back)


def run_json(run):
    run.flows = []
    return run.to_json()


@pytest.mark.parametrize("prefix", ["", "/en"])
def test_on_a_site_with_a_sitemap_something_is_pressed_in_every_section(prefix):
    pytest.importorskip("playwright.sync_api")
    with serve(prefix=prefix) as site:
        run = crawl({"project": "m", "start_url": site["start"], "allowed_domains": [site["host"]],
                     "sitemap_url": site["sitemap"], "semantic_dedup": {"enabled": False}, "record_api_calls": False,
                     "limits": {"max_flows": 15, "stable_quiet_ms": 0, "api_wait_ms": 0}})
    pressed = set()
    for flow in run.flows:
        first = flow.transitions[0].action_label
        if first.startswith("Open URL directly") and len(flow.transitions) > 1:
            pressed.add(first.split(prefix + "/")[1].strip('"').split("/")[0])
    assert {"audit", "academy", "tools", "blog"} <= pressed, pressed
    assert run.sections_left_out == []


def test_what_the_last_section_leaves_is_shared_again_not_taken_by_one():
    run, _ = share([("/audit", 100), ("/blog/1", 2)], 30)
    assert counts(run) == {"start": 14, "/audit": 14, "/blog/1": 2}
