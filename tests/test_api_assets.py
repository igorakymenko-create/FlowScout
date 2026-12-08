"""Assets a page fetches with fetch()/XHR (the OpenTelemetry demo fetches every product image that way) are not
API calls: left out by response content type, replaceable in the config. Fake objects only."""
import pytest

from flowscout.api_calls import ApiCallRecorder


class Req:
    def __init__(self, url, resource_type="fetch", method="GET"):
        self.url, self.resource_type, self.method, self.post_data = url, resource_type, method, None


class Resp:
    def __init__(self, request, ctype, status=200):
        self.request, self.status = request, status
        self.headers = {} if ctype is None else {"content-type": ctype}


def call(rec, url, ctype, answer=True):
    r = Req(url)
    rec.on_request(r)
    if answer:
        rec.on_response(Resp(r, ctype))
    return r


def paths(rec):
    return [e["path"] for e in rec.result()[0]]


@pytest.mark.parametrize("ctype", ["image/jpeg", "IMAGE/PNG", "image/svg+xml; charset=x", "font/woff2", "audio/mpeg", "video/mp4"])
def test_a_fetched_asset_is_not_an_api_call(ctype):
    rec = ApiCallRecorder(["app.test"])
    call(rec, "https://app.test/images/a.bin", ctype)
    assert paths(rec) == [] and rec.pending_count() == 0


@pytest.mark.parametrize("ctype", ["application/json", "text/plain", "text/html", "application/octet-stream", None, ""])
def test_everything_else_is_still_recorded(ctype):
    rec = ApiCallRecorder(["app.test"])
    call(rec, "https://app.test/api/x", ctype)
    assert paths(rec) == ["/api/x"]


def test_the_assets_do_not_hide_the_calls_next_to_them():
    rec = ApiCallRecorder(["app.test"])
    call(rec, "https://app.test/images/a.jpg", "image/jpeg")
    call(rec, "https://app.test/api/cart", "application/json")
    call(rec, "https://app.test/images/b.jpg", "image/jpeg")
    assert paths(rec) == ["/api/cart"]


def test_an_asset_still_in_flight_holds_the_wait_until_it_answers_then_is_gone():
    rec = ApiCallRecorder(["app.test"])
    r = call(rec, "https://app.test/images/a.jpg", "image/jpeg", answer=False)
    assert rec.pending_count() == 1
    rec.on_response(Resp(r, "image/jpeg"))
    assert rec.pending_count() == 0 and paths(rec) == []


def test_the_config_list_replaces_the_default():
    rec = ApiCallRecorder(["app.test"], ignored_content_types=["application/pdf"])
    call(rec, "https://app.test/images/a.jpg", "image/jpeg")
    call(rec, "https://app.test/doc", "application/pdf")
    assert paths(rec) == ["/images/a.jpg"]


def test_an_empty_list_records_everything_the_browser_calls_fetch():
    rec = ApiCallRecorder(["app.test"], ignored_content_types=[])
    call(rec, "https://app.test/images/a.jpg", "image/jpeg")
    assert paths(rec) == ["/images/a.jpg"]


def test_a_response_without_headers_is_recorded_not_lost():
    rec = ApiCallRecorder(["app.test"])
    r = Req("https://app.test/api/x")
    rec.on_request(r)
    rec.on_response(type("R", (), {"request": r, "status": 200})())
    assert paths(rec) == ["/api/x"]


def test_the_crawler_hands_the_config_list_to_the_recorder():
    import inspect
    import flowscout.crawler as crawler
    assert "ignored_content_types=config.get(\"api_ignore_content_types\")" in inspect.getsource(crawler._run_path)


# ----------------------------------------------------------------- cancelled requests: no response, no type
class Cancelled(Req):
    def __init__(self, url, failure="net::ERR_ABORTED"):
        super().__init__(url)
        self.failure = failure


def cancel(rec, url, failure="net::ERR_ABORTED"):
    r = Cancelled(url, failure)
    rec.on_request(r)
    rec.on_failed(r)
    return r


def test_a_cancelled_asset_fetch_is_not_an_api_call():
    rec = ApiCallRecorder(["app.test"])
    cancel(rec, "https://app.test/images/products/Kit.jpg?v=2")
    cancel(rec, "https://app.test/fonts/x.WOFF2")
    assert paths(rec) == [] and rec.pending_count() == 0


def test_a_cancelled_call_that_is_not_an_asset_is_kept_and_a_real_failure_of_an_asset_too():
    rec = ApiCallRecorder(["app.test"])
    cancel(rec, "https://app.test/api/cart")
    cancel(rec, "https://app.test/images/a.jpg", failure="net::ERR_CONNECTION_REFUSED")     # not a cancellation: the server refused
    entries = rec.result()[0]
    assert [(e["path"], e.get("aborted", False)) for e in entries] == [("/api/cart", True), ("/images/a.jpg", False)]


def test_the_extension_list_is_configurable():
    rec = ApiCallRecorder(["app.test"], ignored_extensions=[".dat"])
    cancel(rec, "https://app.test/images/a.jpg")
    cancel(rec, "https://app.test/blob.DAT")
    assert paths(rec) == ["/images/a.jpg"]
    keep = ApiCallRecorder(["app.test"], ignored_extensions=[])
    cancel(keep, "https://app.test/images/a.jpg")
    assert paths(keep) == ["/images/a.jpg"]


def test_the_crawler_hands_the_extension_list_to_the_recorder():
    import inspect
    import flowscout.crawler as crawler
    assert "ignored_extensions=config.get(\"api_ignore_extensions\")" in inspect.getsource(crawler._run_path)


def test_a_saved_run_with_cancelled_images_is_read_without_them():
    from types import SimpleNamespace
    from flowscout.api_calls import is_asset_path
    from flowscout.otel import unfinished_calls
    img = {"method": "GET", "path": "/images/products/Kit.jpg", "status": None, "failed": True, "aborted": True, "count": 1}
    api = {"method": "GET", "path": "/api/cart", "status": None, "failed": True, "aborted": True, "count": 1}
    pending_img = {"method": "GET", "path": "/images/a.jpg", "status": None, "pending": True, "count": 1}
    assert unfinished_calls(SimpleNamespace(api_calls=[img])) == []
    assert unfinished_calls(SimpleNamespace(api_calls=[img, api])) == ["GET /api/cart (cancelled by the browser)"]
    assert unfinished_calls(SimpleNamespace(api_calls=[pending_img])) == ["GET /images/a.jpg"]       # still unanswered: not cancelled
    assert is_asset_path("/a/B.PNG") and not is_asset_path("/api/png") and not is_asset_path("/x.jpg", [])
