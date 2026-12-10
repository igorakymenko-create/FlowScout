"""A trace id per REQUEST, and per API call in the step's record: what lets a step's backend footprint be split
by the call that caused it. Fake request objects shared by the injector and the recorder, as in the browser."""
from flowscout import verify
from flowscout.actions import _api_fields
from flowscout.api_calls import MAX_TRACE_IDS_PER_CALL, ApiCallRecorder
from flowscout.trace_propagation import MAX_TRACE_IDS, TraceInjector

from tests.test_api_calls import FakeResponse
from tests.test_trace_propagation import FakeRequest, FakeRoute


def run_step(requests, statuses=None, injector=True):
    inj = TraceInjector(["app.test"], run_id="aaaa1111bbbb2222", step="0123456789ab") if injector else None
    rec = ApiCallRecorder(["app.test"])
    for i, req in enumerate(requests):
        if inj is not None:
            inj.handle(FakeRoute(req))
        rec.on_request(req)
        rec.on_response(FakeResponse(req, (statuses or {}).get(i, 200)))
    return inj, rec


def req(path, **kw):
    return FakeRequest(f"https://app.test{path}", **kw)


def test_every_request_gets_a_trace_of_its_own_and_its_call_names_it():
    a, b = req("/api/cart", method="POST"), req("/api/recommendations")
    inj, rec = run_step([a, b])
    entries, _ = _api_fields(rec, inj)
    ids = {e["path"]: e["trace_ids"] for e in entries}
    assert len(ids["/api/cart"]) == 1 and len(ids["/api/recommendations"]) == 1
    assert ids["/api/cart"] != ids["/api/recommendations"]
    assert ids["/api/cart"] == [inj.by_request[a]] and ids["/api/recommendations"] == [inj.by_request[b]]


def test_the_step_keeps_the_union_of_its_traces_as_before():
    inj, rec = run_step([req("/api/a"), req("/api/b"), req("/api/c")])
    entries, _ = _api_fields(rec, inj)
    assert sorted(inj.trace_ids) == sorted(i for e in entries for i in e["trace_ids"])


def test_the_same_call_twice_is_one_entry_with_both_traces_not_one_overwriting_the_other():
    inj, rec = run_step([req("/api/cart"), req("/api/cart")])
    entries, _ = _api_fields(rec, inj)
    assert len(entries) == 1 and entries[0]["count"] == 2
    assert len(entries[0]["trace_ids"]) == 2 and len(set(entries[0]["trace_ids"])) == 2


def test_the_same_call_with_another_status_is_its_own_entry_with_its_own_trace():
    inj, rec = run_step([req("/api/cart"), req("/api/cart")], statuses={1: 500})
    entries, _ = _api_fields(rec, inj)
    assert [e["status"] for e in entries] == [200, 500]
    assert entries[0]["trace_ids"] != entries[1]["trace_ids"]


def test_an_id_the_app_sent_itself_is_kept_and_named_by_its_call():
    mine = "00-" + "e" * 32 + "-" + "f" * 16 + "-01"
    a = req("/api/data", headers={"traceparent": mine})
    inj, rec = run_step([a])
    entries, _ = _api_fields(rec, inj)
    assert entries[0]["trace_ids"] == ["e" * 32] and inj.own_ids == [] and inj.own_trace_id == ""


def test_without_a_tracer_the_entries_are_what_they_always_were():
    inj, rec = run_step([req("/api/cart")], injector=False)
    entries, _ = _api_fields(rec, inj)
    assert entries == [{"method": "GET", "path": "/api/cart", "status": 200, "count": 1}]


def test_a_request_the_injector_did_not_touch_has_no_trace_on_its_entry():
    third = FakeRequest("https://tracker.example/x")
    inj = TraceInjector(["app.test"], run_id="aaaa1111bbbb2222", step="0123456789ab")
    rec = ApiCallRecorder(["app.test", "tracker.example"])
    inj.handle(FakeRoute(third))
    rec.on_request(third)
    rec.on_response(FakeResponse(third, 200))
    entries, _ = _api_fields(rec, inj)
    assert "trace_ids" not in entries[0] and inj.trace_ids == []


def test_the_ids_of_one_call_are_capped():
    inj, rec = run_step([req("/api/poll") for _ in range(MAX_TRACE_IDS_PER_CALL + 5)])
    entries, _ = _api_fields(rec, inj)
    assert entries[0]["count"] == MAX_TRACE_IDS_PER_CALL + 5 and len(entries[0]["trace_ids"]) == MAX_TRACE_IDS_PER_CALL
    assert entries[0]["trace_ids"] == [inj.by_request[r] for r in list(inj.by_request)[:MAX_TRACE_IDS_PER_CALL]]


def test_the_first_trace_of_our_own_survives_a_full_list_and_later_ones_are_not_read():
    inj = TraceInjector(["app.test"], run_id="aaaa1111bbbb2222", step="0123456789ab")
    for i in range(MAX_TRACE_IDS):                    # the app's own ids fill the list first
        inj.handle(FakeRoute(req("/a", headers={"traceparent": f"00-{i + 1:032x}-{'d' * 16}-01"})))
    first, second = req("/mine1"), req("/mine2")
    inj.handle(FakeRoute(first))
    inj.handle(FakeRoute(second))
    assert len(inj.trace_ids) == MAX_TRACE_IDS + 1 and inj.by_request[first] in inj.trace_ids
    assert inj.by_request[second] not in inj.trace_ids        # still told apart per call, only not read from the backend
    assert inj.own_trace_id == inj.by_request[first]


def test_verify_does_not_see_the_ids_a_rerun_gets_new_ones_every_time():
    inj1, rec1 = run_step([req("/api/cart"), req("/api/cart", method="POST")])
    inj2, rec2 = run_step([req("/api/cart"), req("/api/cart", method="POST")])
    a, b = _api_fields(rec1, inj1)[0], _api_fields(rec2, inj2)[0]
    assert a != b                                                         # the ids differ between two runs ...
    assert verify._calls({"api_calls": a}) == verify._calls({"api_calls": b})      # ... and nothing compared notices


def test_the_first_id_of_our_own_that_was_sent_is_the_one_reported():
    a, b = req("/api/a"), req("/api/b")
    inj, _ = run_step([a, b])
    assert len(inj.own_ids) == 2 and inj.own_trace_id == inj.by_request[a] != inj.by_request[b]


def test_an_app_that_reuses_one_trace_for_two_identical_calls_lists_it_once():
    shared = {"traceparent": "00-" + "9" * 32 + "-" + "8" * 16 + "-01"}
    inj, rec = run_step([req("/api/cart", headers=dict(shared)), req("/api/cart", headers=dict(shared))])
    entries, _ = _api_fields(rec, inj)
    assert entries[0]["count"] == 2 and entries[0]["trace_ids"] == ["9" * 32]
