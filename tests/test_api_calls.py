"""Stage 1 API-call recording: normalization, domain filter, dedup/cap,
GraphQL operation names, and the "no sensitive data anywhere" guarantee.
Fake request/response objects only -- no browser."""
import json
import logging

from flowscout.api_calls import (
    ANONYMOUS_OPERATION, ApiCallRecorder, graphql_operation_names, is_graphql_path, normalize_api_path,
)

SECRET_PASSWORD = "hunter2-SECRET-pw"
SECRET_TOKEN = "tok_9f86d081884c7d659a2feaa0c55ad015_LEAK"
SECRET_QUERY = "sessionvalue-LEAK-12345"


class FakeRequest:
    def __init__(self, url, method="GET", resource_type="xhr", post_data=None):
        self.url, self.method, self.resource_type, self.post_data = url, method, resource_type, post_data


class FakeResponse:
    def __init__(self, request, status):
        self.request, self.status = request, status


def _record(recorder, request, status=200):
    recorder.on_request(request)
    if status is not None:
        recorder.on_response(FakeResponse(request, status))


# ---- normalization ----

def test_numeric_and_uuid_segments_become_placeholder():
    url = "https://app.test/api/orders/8f3a2b1c-1111-2222-3333-444455556666/items/17"
    assert normalize_api_path(url) == "/api/orders/{id}/items/{id}"


def test_query_string_and_fragment_are_dropped_entirely():
    path = normalize_api_path(f"https://app.test/api/search?q={SECRET_QUERY}&page=3#frag")
    assert path == "/api/search"
    assert SECRET_QUERY not in path


def test_hex_tokens_dates_emails_and_opaque_ids_are_generalized():
    assert normalize_api_path("https://a.test/api/v1/token/9f86d081884c7d659a2feaa0c55ad015") == "/api/v1/token/{id}"
    assert normalize_api_path("https://a.test/api/reports/2026-12-05") == "/api/reports/{id}"
    assert normalize_api_path("https://a.test/api/users/john.smith%40example.com/profile") == "/api/users/{id}/profile"
    assert normalize_api_path("https://a.test/api/reset/a1b2c3d4e5") == "/api/reset/{id}"


def test_path_parameters_do_not_leak():
    assert normalize_api_path("https://a.test/api/cart;jsessionid=ABC123SECRET/items") == "/api/cart/items"


def test_real_endpoint_words_survive():
    assert normalize_api_path("https://a.test/web/index.php/api/v2/pim/employees/7/personal-details") \
        == "/web/index.php/api/v2/pim/employees/{id}/personal-details"
    assert normalize_api_path("https://a.test/") == "/"


# ---- domain / resource-type filter ----

def test_only_xhr_and_fetch_on_allowed_domains_are_recorded():
    rec = ApiCallRecorder(["app.test"])
    _record(rec, FakeRequest("https://app.test/api/a", resource_type="xhr"))
    _record(rec, FakeRequest("https://app.test/api/b", resource_type="fetch"))
    _record(rec, FakeRequest("https://app.test/main.js", resource_type="script"))
    _record(rec, FakeRequest("https://app.test/page", resource_type="document"))
    _record(rec, FakeRequest("https://tracker.example/collect", resource_type="xhr"))
    entries, truncated = rec.result()
    assert [e["path"] for e in entries] == ["/api/a", "/api/b"]
    assert not truncated


def test_domain_filter_follows_domain_allowed_port_rules():
    rec = ApiCallRecorder(["localhost"])
    _record(rec, FakeRequest("http://localhost:8080/api/x"))
    assert len(rec.result()[0]) == 1
    rec = ApiCallRecorder(["localhost:3000"])
    _record(rec, FakeRequest("http://localhost:8080/api/x"))
    assert rec.result()[0] == []


# ---- dedup / status / failure / pending ----

def test_identical_calls_are_deduplicated_with_count():
    rec = ApiCallRecorder(["app.test"])
    for i in range(3):
        _record(rec, FakeRequest(f"https://app.test/api/items/{i + 1}", "POST"), 200)
    entries, _ = rec.result()
    assert entries == [{"method": "POST", "path": "/api/items/{id}", "status": 200, "count": 3}]


def test_same_endpoint_different_status_stays_separate():
    rec = ApiCallRecorder(["app.test"])
    _record(rec, FakeRequest("https://app.test/api/x", "POST"), 200)
    _record(rec, FakeRequest("https://app.test/api/x", "POST"), 500)
    assert [e["status"] for e in rec.result()[0]] == [200, 500]


def test_failed_and_pending_are_distinguished():
    rec = ApiCallRecorder(["app.test"])
    failed = FakeRequest("https://app.test/api/down")
    rec.on_request(failed)
    rec.on_failed(failed)
    rec.on_request(FakeRequest("https://app.test/api/slow"))  # never answered
    assert rec.pending_count() == 1
    entries, _ = rec.result()
    down = next(e for e in entries if e["path"] == "/api/down")
    slow = next(e for e in entries if e["path"] == "/api/slow")
    assert down["failed"] is True and down["status"] is None and "pending" not in down
    assert slow["pending"] is True and "failed" not in slow


def test_response_for_an_untracked_request_is_ignored():
    rec = ApiCallRecorder(["app.test"])
    stray = FakeRequest("https://app.test/api/from-previous-step")
    rec.on_response(FakeResponse(stray, 500))  # request event never seen by this recorder
    assert rec.result() == ([], False)


def test_order_is_first_appearance():
    rec = ApiCallRecorder(["app.test"])
    for name in ("c", "a", "b", "a"):
        _record(rec, FakeRequest(f"https://app.test/api/{name}"))
    assert [e["path"] for e in rec.result()[0]] == ["/api/c", "/api/a", "/api/b"]


# ---- cap ----

def test_entry_cap_sets_truncated_flag_and_keeps_counting_known_entries():
    rec = ApiCallRecorder(["app.test"], max_entries=5)
    for i in range(20):
        _record(rec, FakeRequest(f"https://app.test/api/endpoint-{chr(97 + i)}"))
    _record(rec, FakeRequest("https://app.test/api/endpoint-a"))
    entries, truncated = rec.result()
    assert len(entries) == 5 and truncated
    assert entries[0]["count"] == 2


def test_polling_stays_one_entry_and_not_truncated():
    rec = ApiCallRecorder(["app.test"])
    for _ in range(500):
        _record(rec, FakeRequest("https://app.test/api/poll"))
    entries, truncated = rec.result()
    assert len(entries) == 1 and entries[0]["count"] == 500 and not truncated


# ---- GraphQL ----

def test_graphql_detection_default_heuristic_and_configured_paths():
    assert is_graphql_path("/graphql") and is_graphql_path("/api/GraphQL/v2")
    assert not is_graphql_path("/api/query")
    assert is_graphql_path("/api/query", ["/api/query", "/gql*"])
    assert is_graphql_path("/gql/v1", ["/gql*"])


def test_graphql_operation_name_single_batch_anonymous_and_get():
    assert graphql_operation_names("POST", "https://a.test/graphql",
                                   json.dumps({"operationName": "GetCart", "query": "{x}"})) == "GetCart"
    assert graphql_operation_names("POST", "https://a.test/graphql", json.dumps(
        [{"operationName": "A"}, {"operationName": "B"}, {"query": "{x}"}])) == f"A, B, {ANONYMOUS_OPERATION}"
    assert graphql_operation_names("POST", "https://a.test/graphql", json.dumps({"query": "{x}"})) == ANONYMOUS_OPERATION
    assert graphql_operation_names("GET", "https://a.test/graphql?operationName=ListUsers&variables=%7B%7D",
                                   None) == "ListUsers"
    assert graphql_operation_names("GET", "https://a.test/graphql?query=%7Bx%7D", None) == ANONYMOUS_OPERATION


def test_graphql_operation_name_must_match_identifier_pattern():
    bad = json.dumps({"operationName": f"Login {SECRET_TOKEN}"})
    assert graphql_operation_names("POST", "https://a.test/graphql", bad) == ANONYMOUS_OPERATION


def test_graphql_calls_are_separated_by_operation_in_the_recorder():
    rec = ApiCallRecorder(["app.test"])
    for op in ("GetCart", "AddToCart", "GetCart"):
        _record(rec, FakeRequest("https://app.test/graphql", "POST", post_data=json.dumps({"operationName": op})))
    entries, _ = rec.result()
    assert [(e["operation"], e["count"]) for e in entries] == [("GetCart", 2), ("AddToCart", 1)]


def test_non_graphql_post_body_is_never_read():
    class Exploding(FakeRequest):
        @property
        def post_data(self):
            raise AssertionError("body of a non-GraphQL request must not be read")

        @post_data.setter
        def post_data(self, value):
            pass

    rec = ApiCallRecorder(["app.test"])
    _record(rec, Exploding("https://app.test/api/login", "POST"))
    assert rec.result()[0][0]["path"] == "/api/login"


# ---- nothing sensitive is kept, anywhere ----

def _secret_body():
    return json.dumps({
        "operationName": "Login",
        "query": "mutation Login($p: String!, $t: String!) { login(password: $p, token: $t) { id } }",
        "variables": {"p": SECRET_PASSWORD, "t": SECRET_TOKEN},
    })


def test_graphql_variables_never_reach_the_result_or_the_logs(caplog, capsys):
    caplog.set_level(logging.DEBUG)
    rec = ApiCallRecorder(["app.test"])
    _record(rec, FakeRequest(f"https://app.test/graphql?token={SECRET_QUERY}", "POST", post_data=_secret_body()))
    entries, truncated = rec.result()
    dumped = json.dumps({"api_calls": entries, "truncated": truncated})
    out = capsys.readouterr()
    for secret in (SECRET_PASSWORD, SECRET_TOKEN, SECRET_QUERY):
        assert secret not in dumped
        assert secret not in caplog.text
        assert secret not in out.out and secret not in out.err
    assert entries[0]["operation"] == "Login"


def test_unparseable_body_yields_anonymous_and_is_not_echoed(caplog, capsys):
    caplog.set_level(logging.DEBUG)
    broken = '{"operationName": "Login", "variables": {"p": "' + SECRET_PASSWORD + '", BROKEN'
    rec = ApiCallRecorder(["app.test"])
    _record(rec, FakeRequest("https://app.test/graphql", "POST", post_data=broken))
    entries, _ = rec.result()
    assert entries[0]["operation"] == ANONYMOUS_OPERATION
    out = capsys.readouterr()
    assert SECRET_PASSWORD not in json.dumps(entries)
    assert SECRET_PASSWORD not in caplog.text + out.out + out.err


def test_a_request_object_that_raises_is_skipped_silently():
    class Broken:
        @property
        def resource_type(self):
            raise RuntimeError("torn-down request")

    rec = ApiCallRecorder(["app.test"])
    rec.on_request(Broken())
    assert rec.result() == ([], False)


# ---- settling: waves of requests ----

class FakeClock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def test_a_step_that_fired_nothing_tracked_is_settled_at_once():
    assert ApiCallRecorder(["app.test"], clock=FakeClock()).settled(0.3)


def test_not_settled_while_a_request_is_pending_then_only_after_a_quiet_period():
    clock = FakeClock()
    rec = ApiCallRecorder(["app.test"], clock=clock)
    req = FakeRequest("https://app.test/api/messages")
    rec.on_request(req)
    assert not rec.settled(0.3)             # unanswered
    clock.t += 1.0
    rec.on_response(FakeResponse(req, 200))
    assert not rec.settled(0.3)             # just answered -- a second wave may follow
    clock.t += 0.1
    assert not rec.settled(0.3)
    clock.t += 0.25
    assert rec.settled(0.3)                 # quiet long enough


def test_a_second_wave_restarts_the_quiet_period():
    clock = FakeClock()
    rec = ApiCallRecorder(["app.test"], clock=clock)
    first = FakeRequest("https://app.test/api/messages")
    rec.on_request(first)
    rec.on_response(FakeResponse(first, 200))
    clock.t += 0.29
    rec.on_request(FakeRequest("https://app.test/api/data"))   # the wave that follows
    assert not rec.settled(0.3)
    assert rec.pending_count() == 1


def test_untracked_traffic_never_extends_the_wait():
    clock = FakeClock()
    rec = ApiCallRecorder(["app.test"], clock=clock)
    rec.on_request(FakeRequest("https://tracker.example/collect"))   # third party
    rec.on_request(FakeRequest("https://app.test/app.js", resource_type="script"))
    assert rec.settled(0.3) and rec.pending_count() == 0


def test_a_poller_does_not_keep_the_step_unsettled():
    clock = FakeClock()
    rec = ApiCallRecorder(["app.test"], clock=clock)
    first = FakeRequest("https://app.test/api/notifications")
    rec.on_request(first)
    rec.on_response(FakeResponse(first, 200))
    clock.t += 0.2
    for _ in range(3):                       # the poll fires again and again, unanswered
        rec.on_request(FakeRequest("https://app.test/api/notifications"))
        clock.t += 0.2
    assert rec.settled(0.3)                  # repeats neither block nor reset the quiet period
    entries, _ = rec.result()
    assert entries[0]["count"] == 1 and entries[1].get("pending")  # still recorded, honestly


def test_encoded_slash_in_a_segment_does_not_create_a_path_level():
    assert normalize_api_path("https://a.test/api/files/a%2Fb/meta") == "/api/files/a%2Fb/meta"
    assert normalize_api_path("https://a.test/api/users/john.smith%40example.com") == "/api/users/{id}"


def test_graphql_paths_match_case_sensitively_on_every_platform():
    assert is_graphql_path("/api/Query", ["/api/Query"])
    assert not is_graphql_path("/api/query", ["/api/Query"])


def test_a_request_the_browser_cancelled_is_recorded_as_aborted_and_a_real_failure_is_not():
    rec = ApiCallRecorder(["app.test"])
    cancelled = FakeRequest("https://app.test/api/beacon", "POST")
    failed = FakeRequest("https://app.test/api/other", "GET")
    cancelled.failure, failed.failure = "net::ERR_ABORTED", "net::ERR_CONNECTION_REFUSED"
    for r in (cancelled, failed):
        rec.on_request(r)
        rec.on_failed(r)
    entries, _ = rec.result()
    by_path = {e["path"]: e for e in entries}
    assert by_path["/api/beacon"]["failed"] and by_path["/api/beacon"]["aborted"] is True
    assert by_path["/api/other"]["failed"] and "aborted" not in by_path["/api/other"]
    assert "ERR_" not in json.dumps(entries)                              # only the fact is kept, not the error text


def test_a_cancelled_and_a_really_failed_request_to_one_path_stay_two_entries():
    rec = ApiCallRecorder(["app.test"])
    a, b = FakeRequest("https://app.test/api/x", "POST"), FakeRequest("https://app.test/api/x", "POST")
    a.failure, b.failure = "net::ERR_ABORTED", "net::ERR_FAILED"
    for r in (a, b):
        rec.on_request(r)
        rec.on_failed(r)
    entries, _ = rec.result()
    assert sorted(bool(e.get("aborted")) for e in entries) == [False, True]


# ---- carries_choice: does a request hold the option a <select> step just chose (a boolean; the value is never kept) ----

CHOSEN = "ZARX-LEAK-9"


def _recorder(choice):
    rec = ApiCallRecorder(["app.test"])
    rec.choice = choice
    return rec


def test_a_request_whose_query_holds_the_chosen_value_is_flagged_and_nothing_else_is_kept():
    rec = _recorder(CHOSEN)
    _record(rec, FakeRequest(f"https://app.test/api/cart?sessionId=abc&currencyCode={CHOSEN}"))
    _record(rec, FakeRequest("https://app.test/api/products?currencyCode=EUR"))
    entries, _ = rec.result()
    assert entries == [{"method": "GET", "path": "/api/cart", "status": 200, "count": 1, "carries_choice": True},
                       {"method": "GET", "path": "/api/products", "status": 200, "count": 1}]
    dumped = json.dumps(entries) + json.dumps([{k: v for k, v in r.items() if k != "request"} for r in rec._records]) + repr(rec.__dict__.get("_seen_keys"))
    assert CHOSEN not in dumped and "currencyCode" not in dumped and "sessionId" not in dumped and "abc" not in dumped


def test_the_match_is_the_whole_value_without_regard_to_case():
    for url, flagged in ((f"https://app.test/api/a?c={CHOSEN.lower()}", True), (f"https://app.test/api/a?c={CHOSEN}x", False),
                         (f"https://app.test/api/a?c=x{CHOSEN}", False), (f"https://app.test/api/a?{CHOSEN}=1", False),     # a NAME is not a value
                         (f"https://app.test/api/a/{CHOSEN}", False), ("https://app.test/api/a", False)):
        rec = _recorder(CHOSEN)
        _record(rec, FakeRequest(url))
        assert bool(rec.result()[0][0].get("carries_choice")) is flagged, url


def test_without_a_chosen_value_or_with_one_too_common_nothing_is_flagged():
    for choice in (None, "", "2", "10", "a"):                                  # no choice, a number, one character
        rec = _recorder(choice)
        _record(rec, FakeRequest(f"https://app.test/api/a?page={choice or 'x'}&n=2&q=a&l=10"))
        assert "carries_choice" not in rec.result()[0][0], choice


def test_repeats_of_one_call_are_one_entry_that_carries_the_choice_if_any_of_them_did():
    rec = _recorder(CHOSEN)
    _record(rec, FakeRequest("https://app.test/api/cart?c=other"))
    _record(rec, FakeRequest(f"https://app.test/api/cart?c={CHOSEN}"))
    _record(rec, FakeRequest("https://app.test/api/cart?c=other"))
    entries, _ = rec.result()
    assert entries == [{"method": "GET", "path": "/api/cart", "status": 200, "count": 3, "carries_choice": True}]


def test_an_action_that_is_not_a_choice_leaves_every_entry_as_it_was():
    rec = ApiCallRecorder(["app.test"])                                         # choice is None
    _record(rec, FakeRequest(f"https://app.test/api/cart?c={CHOSEN}"))
    assert rec.result()[0] == [{"method": "GET", "path": "/api/cart", "status": 200, "count": 1}]
