"""Stage 2 trace propagation: header building, the route handler's
decisions, redirect-leak detection. Fake route/request objects, no browser."""
import re

from flowscout.trace_propagation import (
    TraceInjector, format_traceparent, new_run_id, new_span_id, new_trace_id, parse_traceparent, step_key,
)

W3C = re.compile(r"^00-[0-9a-f]{32}-[0-9a-f]{16}-01$")


class FakeRequest:
    def __init__(self, url, resource_type="xhr", method="GET", headers=None, redirected_from=None):
        self.url, self.resource_type, self.method = url, resource_type, method
        self.headers = headers or {}
        self.redirected_from = redirected_from


class FakeRoute:
    def __init__(self, request, fetch_error=None, fulfill_error=None):
        self.request, self.calls, self._fetch_error, self._fulfill_error = request, [], fetch_error, fulfill_error

    def continue_(self, headers=None):
        self.calls.append(("continue", headers))

    def fetch(self, headers=None, max_redirects=None, timeout=None):
        if self._fetch_error:
            raise self._fetch_error
        self.calls.append(("fetch", headers, max_redirects, timeout))
        return "RESPONSE"

    def fulfill(self, response=None):
        self.calls.append(("fulfill", response))
        if self._fulfill_error:
            raise self._fulfill_error

    def abort(self):
        self.calls.append(("abort",))


def _injector(**kw):
    return TraceInjector(["app.test"], run_id="aaaa1111bbbb2222", step="0123456789ab", **kw)


# ---- identifiers and the header format ----

def test_ids_have_w3c_shape_and_are_random():
    assert re.fullmatch(r"[0-9a-f]{32}", new_trace_id()) and re.fullmatch(r"[0-9a-f]{16}", new_span_id())
    assert new_trace_id() != new_trace_id()
    assert W3C.match(format_traceparent(new_trace_id(), new_span_id()))


def test_parse_traceparent_accepts_valid_and_rejects_invalid():
    ok = parse_traceparent("00-" + "a" * 32 + "-" + "b" * 16 + "-01")
    assert ok == {"trace_id": "a" * 32, "span_id": "b" * 16, "sampled": True}
    assert parse_traceparent("00-" + "a" * 32 + "-" + "b" * 16 + "-00")["sampled"] is False
    for bad in (None, "", "garbage", "ff-" + "a" * 32 + "-" + "b" * 16 + "-01",
                "00-" + "0" * 32 + "-" + "b" * 16 + "-01", "00-" + "a" * 32 + "-" + "0" * 16 + "-01"):
        assert parse_traceparent(bad) is None


def test_run_id_and_step_key_are_opaque():
    assert re.fullmatch(r"[0-9a-f]{16}", new_run_id())
    key = step_key("fp123", "add-to-cart-*")
    assert re.fullmatch(r"[0-9a-f]{12}", key) and "add" not in key and key == step_key("fp123", "add-to-cart-*")


# ---- what gets touched ----

def test_xhr_on_an_allowed_domain_is_continued_with_headers_and_a_fresh_span_each_time():
    inj = _injector()
    spans, traces = set(), set()
    for path in ("/api/a", "/api/b"):
        route = FakeRoute(FakeRequest(f"https://app.test{path}", "xhr", headers={"accept": "*/*"}))
        inj.handle(route)
        kind, headers = route.calls[0]
        assert kind == "continue" and W3C.match(headers["traceparent"]) and headers["accept"] == "*/*"
        traces.add(headers["traceparent"].split("-")[1])                      # a trace of its own per request...
        spans.add(headers["traceparent"].split("-")[2])
    assert len(spans) == 2 and len(traces) == 2                              # ...and a new span per request
    assert inj.trace_ids == sorted(traces, key=inj.trace_ids.index) and inj.own_ids == inj.trace_ids
    assert inj.note() == "injected"


def test_baggage_is_opaque_and_merges_with_the_apps_own():
    inj = _injector()
    route = FakeRoute(FakeRequest("https://app.test/api", headers={"baggage": "userId=alice"}))
    inj.handle(route)
    baggage = route.calls[0][1]["baggage"]
    assert baggage == "userId=alice,flowscout.run_id=aaaa1111bbbb2222,flowscout.step=0123456789ab"
    plain = FakeRoute(FakeRequest("https://app.test/api"))
    inj.handle(plain)
    assert plain.calls[0][1]["baggage"] == "flowscout.run_id=aaaa1111bbbb2222,flowscout.step=0123456789ab"


def test_third_party_and_non_api_resources_pass_through_untouched():
    inj = _injector()
    for url, rtype in (("https://tracker.example/x", "xhr"), ("https://app.test/app.js", "script"),
                       ("https://app.test/logo.png", "image"), ("https://cdn.other/page", "document")):
        route = FakeRoute(FakeRequest(url, rtype))
        inj.handle(route)
        assert route.calls == [("continue", None)]
    assert inj.trace_ids == []


def test_port_rule_of_allowed_domains_is_honoured():
    inj = TraceInjector(["localhost:3000"], "r", "s")
    route = FakeRoute(FakeRequest("http://localhost:8080/api"))
    inj.handle(route)
    assert route.calls == [("continue", None)]


# ---- documents: fetched without following redirects ----

def test_document_is_fetched_with_redirects_off_and_fulfilled():
    inj = _injector()
    route = FakeRoute(FakeRequest("https://app.test/login", "document"))
    inj.handle(route)
    assert [c[0] for c in route.calls] == ["fetch", "fulfill"]
    assert route.calls[0][2] == 0 and W3C.match(route.calls[0][1]["traceparent"])
    assert route.calls[1][1] == "RESPONSE"


def test_failed_document_fetch_is_retried_by_the_browser_for_get_but_aborted_for_post():
    inj = _injector()
    get = FakeRoute(FakeRequest("https://app.test/p", "document", "GET"), fetch_error=RuntimeError("boom"))
    inj.handle(get)
    assert get.calls[0][0] == "continue"
    post = FakeRoute(FakeRequest("https://app.test/p", "document", "POST"), fetch_error=RuntimeError("boom"))
    inj.handle(post)
    assert post.calls == [("abort",)]            # never sent a second time
    assert len(inj.errors) == 2


# ---- the app's own traceparent ----

def test_the_apps_sampled_traceparent_is_kept_and_its_trace_id_recorded():
    inj = _injector()
    theirs = "00-" + "c" * 32 + "-" + "d" * 16 + "-01"
    route = FakeRoute(FakeRequest("https://app.test/api", headers={"traceparent": theirs}))
    inj.handle(route)
    assert route.calls[0][1]["traceparent"] == theirs
    assert inj.trace_ids == ["c" * 32] and inj.note() == "app-sampled"


def test_an_unsampled_or_malformed_traceparent_is_replaced_by_ours():
    inj = _injector()
    unsampled = FakeRoute(FakeRequest("https://app.test/a", headers={"traceparent": "00-" + "c" * 32 + "-" + "d" * 16 + "-00"}))
    inj.handle(unsampled)
    sent = unsampled.calls[0][1]["traceparent"]
    assert sent.split("-")[1] == inj.trace_ids[0] != "c" * 32 and sent.endswith("-01")
    assert inj.trace_ids == inj.own_ids and len(inj.trace_ids) == 1 and inj.note() == "app-unsampled-replaced"
    malformed = FakeRoute(FakeRequest("https://app.test/b", headers={"traceparent": "nope"}))
    inj.handle(malformed)
    assert malformed.calls[0][1]["traceparent"].split("-")[1] == inj.own_ids[-1]


def test_a_tracestate_goes_when_its_traceparent_is_replaced_and_stays_when_the_app_context_is_kept():
    inj = _injector()
    old = "00-" + "c" * 32 + "-" + "d" * 16 + "-00"
    replaced = FakeRoute(FakeRequest("https://app.test/a", headers={"traceparent": old, "tracestate": "vendor=xyz"}))
    inj.handle(replaced)
    assert "tracestate" not in replaced.calls[0][1]
    injected = FakeRoute(FakeRequest("https://app.test/b", headers={"tracestate": "vendor=stale"}))
    inj.handle(injected)
    assert "tracestate" not in injected.calls[0][1]
    kept = FakeRoute(FakeRequest("https://app.test/c", headers={
        "traceparent": "00-" + "e" * 32 + "-" + "f" * 16 + "-01", "tracestate": "vendor=mine"}))
    inj.handle(kept)
    assert kept.calls[0][1]["tracestate"] == "vendor=mine"


def test_mixed_sources_are_all_named():
    inj = _injector()
    inj.handle(FakeRoute(FakeRequest("https://app.test/a")))
    inj.handle(FakeRoute(FakeRequest("https://app.test/b", headers={"traceparent": "00-" + "e" * 32 + "-" + "f" * 16 + "-01"})))
    assert inj.note() == "app-sampled, injected" and len(inj.trace_ids) == 2


# ---- redirect leak detection (XHR/fetch only) ----

def test_a_redirect_of_a_tagged_xhr_to_another_domain_is_detected():
    inj = _injector()
    tagged = FakeRequest("https://app.test/redir", "fetch")
    inj.handle(FakeRoute(tagged))
    inj.on_request(FakeRequest("https://idp.example/authorize", "fetch", redirected_from=tagged))
    inj.on_request(FakeRequest("https://app.test/next", "fetch", redirected_from=tagged))   # same domain: fine
    assert inj.redirect_leak_hosts == ["idp.example"]


def test_redirect_of_an_untagged_request_is_not_reported():
    inj = _injector()
    other = FakeRequest("https://elsewhere.test/x", "fetch")
    inj.on_request(FakeRequest("https://idp.example/authorize", "fetch", redirected_from=other))
    assert inj.redirect_leak_hosts == []


# ---- robustness ----

def test_the_handler_never_raises_and_falls_back_to_a_plain_continue():
    class Broken:
        calls = []

        @property
        def request(self):
            raise RuntimeError("torn down")

        def continue_(self, headers=None):
            Broken.calls.append("continue")

    _injector().handle(Broken())
    assert Broken.calls == ["continue"]
    class Dead(Broken):
        def continue_(self, headers=None):
            raise RuntimeError("already handled")
    _injector().handle(Dead())          # must not raise either


def test_trace_ids_are_capped():
    inj = _injector()
    for i in range(80):                     # 80 different sampled traceparents from the app
        theirs = f"00-{i + 1:032x}-{'d' * 16}-01"
        inj.handle(FakeRoute(FakeRequest("https://app.test/a", headers={"traceparent": theirs})))
    assert len(inj.trace_ids) == 50


# ---- review fixes ----

def test_a_post_document_is_never_sent_twice_even_if_fulfill_fails_after_the_fetch():
    inj = _injector()
    route = FakeRoute(FakeRequest("https://app.test/checkout", "document", "POST"),
                      fulfill_error=RuntimeError("page closed"))
    inj.handle(route)                                   # must not raise
    kinds = [c[0] for c in route.calls]
    assert kinds == ["fetch", "fulfill", "abort"]       # failed, never continued: no second send


def test_a_failed_post_fetch_is_aborted_and_noted_and_a_get_is_continued():
    inj = _injector()
    post = FakeRoute(FakeRequest("https://app.test/p", "document", "POST"), fetch_error=TimeoutError("slow"))
    inj.handle(post)
    assert post.calls == [("abort",)] and "document-fetch-failed" in inj.note()
    get = FakeRoute(FakeRequest("https://app.test/g", "document", "GET"), fetch_error=TimeoutError("slow"))
    inj.handle(get)
    assert get.calls[0][0] == "continue"


def test_document_fetch_uses_the_action_timeout_when_given():
    inj = _injector(fetch_timeout_ms=8000)
    route = FakeRoute(FakeRequest("https://app.test/p", "document"))
    inj.handle(route)
    assert route.calls[0][3] == 8000
    other = FakeRoute(FakeRequest("https://app.test/q", "document"))
    _injector().handle(other)
    assert other.calls[0][3] is None                    # default left to Playwright


def test_version_00_traceparent_must_be_exactly_55_characters():
    valid = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"
    assert parse_traceparent(valid) is not None
    assert parse_traceparent(valid + "-garbage") is None
    assert parse_traceparent("01-" + "a" * 32 + "-" + "b" * 16 + "-01-future") is not None   # later versions may extend


def test_a_trailing_field_traceparent_from_the_app_is_replaced_not_kept():
    inj = _injector()
    route = FakeRoute(FakeRequest("https://app.test/a",
                                  headers={"traceparent": "00-" + "c" * 32 + "-" + "d" * 16 + "-01-garbage"}))
    inj.handle(route)
    assert route.calls[0][1]["traceparent"].split("-")[1] == inj.own_ids[0] and inj.note() == "injected"


# ---- a route is always ended, also when fulfil fails (a run with a backend down hits this often) ----

def test_a_get_document_whose_fulfill_fails_is_handed_back_to_the_browser_not_left_open():
    inj = _injector()
    route = FakeRoute(FakeRequest("https://app.test/page", "document", "GET"), fulfill_error=RuntimeError("closing"))
    inj.handle(route)
    kinds = [c[0] for c in route.calls]
    assert kinds == ["fetch", "fulfill", "continue"]
    assert "document-fulfill-failed" in inj.note() and any("fulfill RuntimeError" in e for e in inj.errors)


def test_a_failed_fulfill_of_a_post_aborts_exactly_once_and_never_continues():
    inj = _injector()
    route = FakeRoute(FakeRequest("https://app.test/pay", "document", "POST"), fulfill_error=RuntimeError("closing"))
    inj.handle(route)
    assert [c[0] for c in route.calls].count("abort") == 1 and "continue" not in [c[0] for c in route.calls]


def test_a_route_that_cannot_be_ended_any_more_does_not_raise():
    class Gone(FakeRoute):
        def continue_(self, headers=None):
            raise RuntimeError("Route is already handled")

        def abort(self):
            raise RuntimeError("Route is already handled")
    for method in ("GET", "POST"):
        _injector().handle(Gone(FakeRequest("https://app.test/x", "document", method), fulfill_error=RuntimeError("closing")))


def test_a_failed_fetch_of_a_post_is_aborted_even_if_abort_itself_raises():
    class AbortFails(FakeRoute):
        def abort(self):
            raise RuntimeError("Route is already handled")
    _injector().handle(AbortFails(FakeRequest("https://app.test/pay", "document", "POST"), fetch_error=RuntimeError("refused")))


def test_a_failed_fulfill_still_counts_our_trace_as_sent():
    inj = _injector()
    inj.handle(FakeRoute(FakeRequest("https://app.test/page", "document", "GET"), fulfill_error=RuntimeError("closing")))
    assert inj.own_trace_id == inj.own_ids[0]           # the server saw the request: the footprint still belongs to this step


def test_an_unexpected_error_after_our_own_send_still_ends_the_route_by_its_method():
    for method, expected in (("GET", "continue"), ("POST", "abort")):
        inj = _injector()

        def boom(headers):
            raise RuntimeError("unexpected")
        inj._note_sent = boom
        route = FakeRoute(FakeRequest("https://app.test/x", "document", method))
        inj.handle(route)
        assert [c[0] for c in route.calls] == ["fetch", expected]
