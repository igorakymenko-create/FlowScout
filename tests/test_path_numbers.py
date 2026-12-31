"""A path's number, once shown, never changes; new paths get new numbers and are marked. A long address is shortened."""
from flowscout.models import Flow, FlowStatus, RunResult, StateNode, Transition, Risk
from flowscout.report import _parts, _report_numbers, keep_numbers, render_html


def _step(label, frm="a", to="b"):
    return Transition(from_fp=frm, to_fp=to, action_label=label, action_norm_signature=label, risk=Risk.SAFE,
                      risk_reason="", replay_meta="{}")


def _flow(i, status, label, **more):
    return Flow(id=i, status=status, duplicate_of=None, dedup_reason="", transitions=[_step(label)], end_state_fp="b",
                persona="default", **more)


def _run(url="https://app.example/next"):
    run = RunResult(project="p", start_url="https://app.example/", config={})
    run.states = {fp: StateNode(fingerprint=fp, url_pattern=url, raw_url=url, title="t", candidates=[],
                                discovered_by_flow=1) for fp in ("a", "b")}
    run.flows = [_flow(1, FlowStatus.UNIQUE, "One"), _flow(2, FlowStatus.BLOCKED, "Two", resumable=True),
                 _flow(3, FlowStatus.UNIQUE, "Three")]
    return run


def test_shown_numbers_stay_and_new_paths_follow():
    run = _run()
    assert _report_numbers(run.flows) == {1: 1, 3: 2, 2: 3}
    keep_numbers(run)
    run.flows += [_flow(4, FlowStatus.UNIQUE, "Four", origin_note="Resumed from flow #2"),
                  _flow(5, FlowStatus.UNIQUE, "Five", origin_note="Resumed from flow #2")]
    assert _report_numbers(run.flows) == {1: 1, 3: 2, 2: 3, 4: 4, 5: 5}
    page = render_html(RunResult.from_json(run.to_json()))
    assert "Resumed from flow #3" in page                # the number the reader sees for the path that was continued
    assert page.count(">new</span>") == 2
    keep_numbers(run)                                    # continued again: what was new is old
    assert ">new</span>" not in render_html(run)


def test_a_run_that_was_not_continued_marks_nothing():
    assert ">new</span>" not in render_html(_run())


def test_a_long_address_is_host_and_path_and_whole_on_hover():
    url = "https://app.example/sign/in?redirect=%2Fa%2Fvery%2Flong&state=abc123#top"
    page = render_html(_run(url))
    whole = "https://app.example/sign/in?redirect=%2Fa%2Fvery%2Flong&amp;state=%2A#top"       # a token is masked
    assert f'title="{whole}">app.example/sign/in?...#top</span>' in page


def test_the_numbers_are_fixed_when_a_run_is_loaded_to_be_continued(tmp_path, monkeypatch):
    import json

    from flowscout.web import assemble
    (tmp_path / "r1").mkdir()
    (tmp_path / "r1" / "flows.json").write_text(json.dumps(_run().to_json()), encoding="utf-8")
    monkeypatch.setattr(assemble, "RUNS_DIR", tmp_path)
    assert [f.number for f in assemble._load_run("r1", require="resume").flows] == [1, 3, 2]
    assert [f.number for f in assemble._load_run("r1").flows] == [0, 0, 0]


def _path(i, status, labels, persona="default"):
    steps = [_step(label, frm=str(n), to=str(n + 1)) for n, label in enumerate(labels)]
    return Flow(id=i, status=status, duplicate_of=None, dedup_reason="why", transitions=steps, end_state_fp="b",
                persona=persona)


def test_which_paths_are_only_a_beginning():
    U, B, D = FlowStatus.UNIQUE, FlowStatus.BLOCKED, FlowStatus.DUPLICATE
    flows = [_path(1, U, "ab"), _path(2, U, "abc"), _path(3, U, "a"), _path(4, B, "a"), _path(5, U, "ax"),
             _path(6, U, "ab", persona="admin"), _path(7, B, "xyz"), _path(8, U, "xy"), _path(9, D, "xyzw"),
             _path(10, U, "xyzw"[:3])]
    # 1 and 3 begin 2; a blocked path is never folded; another user's path is its own; the same steps are not a part
    assert _parts(flows) == {1: (2, 2), 3: (2, 2), 8: (7, 7), 10: (9, 9)}


def test_a_beginning_is_folded_under_the_longer_path():
    run = _run()
    run.flows = [_path(1, FlowStatus.UNIQUE, "ab"), _path(2, FlowStatus.UNIQUE, "abc"),
                 _path(3, FlowStatus.DUPLICATE, "zz")]
    run.flows[2].duplicate_of = 1
    before = run.to_json()
    page = render_html(run)
    assert "1 of the main paths are only the beginning" in page
    assert "Part of path #2 (1)" in page and "Part of path #2: its first 2 step(s)." in page
    assert page.index('#2</span>') < page.index("Part of path #2 (1)") < page.index('#1</span>')
    assert "Other ways to the same page (1)" in page[page.index("Part of path #2 (1)"):]     # its own went with it
    assert run.to_json() == before


def test_a_beginning_of_a_folded_path_is_part_of_it_too():
    U, D = FlowStatus.UNIQUE, FlowStatus.DUPLICATE
    run = _run()
    run.flows = [_path(1, U, "pq"), _path(2, U, "ab"), _path(3, D, "abc"), _path(4, U, "a")]
    run.flows[2].duplicate_of = 1                        # the longer path is itself shown under another card
    # a main path is preferred as the longer one; here only a folded path goes on from #4 once #2 is set aside
    assert _parts(run.flows) == {4: (2, 1), 2: (3, 1)}
    page = render_html(run)
    assert "2 of the main paths are only the beginning" in page
    first = page[page.index('#1</span>'):]
    assert "Part of path #1 (2)" in first                # both are read under the card that shows the longer path
    assert "Part of path #4: its first" in page and "Part of path #2: its first" in page


def test_a_path_is_not_folded_under_its_own_other_way():
    run = _run()
    run.flows = [_path(1, FlowStatus.UNIQUE, "ab"), _path(2, FlowStatus.DUPLICATE, "abc")]
    run.flows[1].duplicate_of = 1
    assert _parts(run.flows) == {}
    assert "only the beginning" not in render_html(run)
