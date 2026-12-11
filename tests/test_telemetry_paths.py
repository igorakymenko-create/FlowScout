import pytest

from flowscout.api_calls import ApiCallRecorder
from flowscout.telemetry_paths import is_telemetry_export
from flowscout.trace_propagation import TraceInjector


@pytest.mark.parametrize("method,url,expected", [
    ("POST", "http://h/v1/traces", True),
    ("POST", "http://h/otlp-http/v1/traces", True),
    ("POST", "http://h/telemetry/v1/logs", True),
    ("POST", "http://h/api/v1/logs", False),       # an app's own "create a log entry" API
    ("POST", "http://h/api/v1/metrics", False),
    ("POST", "http://h/otlp/v1/traces/extra", False),
    ("POST", "http://h/otlp-http/v1/metrics?x=1", True),
    ("PUT", "http://h/v1/logs", True),
    ("POST", "http://h/V1/Traces", True),
    ("GET", "http://h/api/v1/traces", False),       # a tracing UI's real API, not an export
    ("POST", "http://h/api/v1/tracesearch", False),
    ("POST", "http://h/v2/traces", False),
    ("POST", "http://h/traces", False),
    ("POST", "http://h/api/orders", False),
])
def test_standard_otlp_export_paths(method, url, expected):
    assert is_telemetry_export(method, url) is expected


def test_operator_patterns_apply_to_any_method_and_are_case_sensitive():
    assert is_telemetry_export("GET", "http://h/rum/beacon", ["/rum/*"])
    assert not is_telemetry_export("GET", "http://h/RUM/beacon", ["/rum/*"])
    assert not is_telemetry_export("POST", "http://h/api/x", ["/rum/*"])


class _Req:
    def __init__(self, url, method="POST", rtype="fetch"):
        self.url, self.method, self.resource_type = url, method, rtype
        self.headers = {}
        self.post_data = None


def test_the_recorder_skips_exports_but_not_the_real_call():
    rec = ApiCallRecorder(["h"])
    rec.on_request(_Req("http://h/otlp-http/v1/traces"))
    rec.on_request(_Req("http://h/api/cart"))
    assert [e["path"] for e in rec.result()[0]] == ["/api/cart"]
    rec = ApiCallRecorder(["h"], telemetry_paths=["/api/cart"])
    rec.on_request(_Req("http://h/api/cart"))
    assert rec.result()[0] == []


def test_the_injector_does_not_consider_exports_eligible():
    inj = TraceInjector(["h"], "run", "step")
    assert not inj._eligible(_Req("http://h/otlp-http/v1/traces"))
    assert inj._eligible(_Req("http://h/api/cart"))
    assert not TraceInjector(["h"], "r", "s", telemetry_paths=["/api/*"])._eligible(_Req("http://h/api/cart"))


def test_a_string_pattern_is_one_pattern_not_a_list_of_characters():
    from flowscout.telemetry_paths import as_pattern_list
    assert as_pattern_list("/rum/*") == ["/rum/*"] and as_pattern_list(None) == []
    assert as_pattern_list(["/a", 3, "/b"]) == ["/a", "/b"]
    inj = TraceInjector(["h"], "r", "s", telemetry_paths="/rum/*")
    assert inj._eligible(_Req("http://h/api/cart"))          # "*" is not an accidental match-everything
    rec = ApiCallRecorder(["h"], telemetry_paths="/rum/*")
    rec.on_request(_Req("http://h/api/cart"))
    assert [e["path"] for e in rec.result()[0]] == ["/api/cart"]


class _Route:
    def __init__(self, request, fetch_error=None):
        self.request, self.calls, self._err = request, [], fetch_error

    def continue_(self, headers=None):
        self.calls.append("continue")

    def fetch(self, **kw):
        if self._err:
            raise self._err
        return "R"

    def fulfill(self, response=None):
        self.calls.append("fulfill")

    def abort(self):
        self.calls.append("abort")


def _xhr(url="http://h/api/x", headers=None):
    r = _Req(url)
    r.headers = headers or {}
    return r


def test_own_trace_id_is_set_only_once_a_request_with_it_was_sent():
    inj = TraceInjector(["h"], "run", "step")
    assert inj.own_trace_id == ""
    inj.handle(_Route(_xhr(headers={"traceparent": "00-" + "c" * 32 + "-" + "d" * 16 + "-01"})))
    assert inj.own_trace_id == "" and inj.trace_ids == ["c" * 32]          # only the app's id went out
    inj.handle(_Route(_xhr()))
    assert inj.own_trace_id == inj.own_ids[0] and inj.own_ids[0] in inj.trace_ids


def test_an_aborted_post_never_claims_an_id_that_no_server_received():
    inj = TraceInjector(["h"], "run", "step")
    post = _Req("http://h/checkout", method="POST", rtype="document")
    route = _Route(post, fetch_error=TimeoutError("slow"))
    inj.handle(route)
    assert route.calls == ["abort"] and inj.own_trace_id == ""


def test_the_cap_never_pushes_out_our_own_id():
    from flowscout.trace_propagation import MAX_TRACE_IDS
    inj = TraceInjector(["h"], "run", "step")
    for n in range(MAX_TRACE_IDS + 5):
        tp = "00-" + f"{n + 1:032x}" + "-" + "d" * 16 + "-01"
        inj.handle(_Route(_xhr(headers={"traceparent": tp})))
    assert len(inj.trace_ids) == MAX_TRACE_IDS and inj.own_trace_id == ""
    inj.handle(_Route(_xhr()))
    assert inj.own_trace_id == inj.own_ids[0] and inj.own_ids[0] in inj.trace_ids
