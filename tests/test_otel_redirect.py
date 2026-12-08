"""The trace backend's credential must not follow a redirect to another
origin. Real sockets on loopback: urllib's behaviour is the thing under test."""
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import sys

import pytest

from flowscout.otel import BackendConfig, OtelBackendError, fetch_trace

TRACE = '{"batches": []}'


def _server(handler):
    srv = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _recorder(seen, location=None, status=302):
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append({"path": self.path, "auth": self.headers.get("Authorization"),
                         "tenant": self.headers.get("X-Scope-OrgID")})
            if location is not None:
                self.send_response(status)
                self.send_header("Location", location(self))
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(TRACE.encode())

        def log_message(self, *a):
            pass
    return H


@pytest.fixture
def servers():
    made = []

    def make(handler):
        s = _server(handler)
        made.append(s)
        return s
    yield make
    for s in made:
        s.shutdown()
        s.server_close()


def _cfg(srv):
    return BackendConfig(kind="tempo", url=f"http://127.0.0.1:{srv.server_port}", auth="bearer",
                         secret="s3cret-token", tenant="acme", timeout_s=5)


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_a_redirect_to_another_origin_is_refused_and_nothing_is_sent_there(servers, status):
    other_seen, first_seen = [], []
    other = servers(_recorder(other_seen))
    first = servers(_recorder(first_seen, location=lambda h: f"http://127.0.0.1:{other.server_port}/steal", status=status))
    # urllib before 3.11 does not follow 308 at all: refused as a plain HTTP error, which is as safe
    refused = "answered HTTP 308" if status == 308 and sys.version_info < (3, 11) else "different scheme, host or port"
    with pytest.raises(OtelBackendError, match=refused) as exc:
        fetch_trace(_cfg(first), "0af7651916cd43dd8448eb211c80319c")
    assert other_seen == []                                      # the other origin never got a request
    assert "s3cret-token" not in str(exc.value) and "acme" not in str(exc.value)
    assert first_seen and first_seen[0]["auth"] == "Bearer s3cret-token"


def test_a_redirect_to_the_same_origin_is_followed(servers):
    seen = []

    class H(_recorder(seen, location=lambda h: "/moved/trace")):
        def do_GET(self):
            if self.path.startswith("/moved"):
                seen.append({"path": self.path, "auth": self.headers.get("Authorization"), "tenant": self.headers.get("X-Scope-OrgID")})
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(TRACE.encode())
            else:
                super().do_GET()
    srv = servers(H)
    fetch_trace(_cfg(srv), "0af7651916cd43dd8448eb211c80319c")
    assert [s["path"] for s in seen][-1] == "/moved/trace" and seen[-1]["auth"] == "Bearer s3cret-token"


def test_a_redirect_that_only_changes_the_port_counts_as_another_origin(servers):
    other_seen = []
    other = servers(_recorder(other_seen))
    first = servers(_recorder([], location=lambda h: f"http://127.0.0.1:{other.server_port}/x"))
    with pytest.raises(OtelBackendError):
        fetch_trace(_cfg(first), "0af7651916cd43dd8448eb211c80319c")
    assert other_seen == []


@pytest.mark.parametrize("new", ["https://tempo.test:3200/x", "http://tempo.test:3201/x", "http://other.test:3200/x",
                                 "//other.test:3200/x"])
def test_the_handler_refuses_a_change_of_scheme_host_or_port(new):
    import urllib.request
    from flowscout.otel import _SameOriginRedirects
    req = urllib.request.Request("http://tempo.test:3200/api/traces/a", headers={"Authorization": "Bearer t"})
    with pytest.raises(OtelBackendError):
        _SameOriginRedirects().redirect_request(req, None, 302, "Found", {}, new)


def test_the_handler_keeps_a_same_origin_redirect_and_its_credential():
    import urllib.request
    from flowscout.otel import _SameOriginRedirects
    req = urllib.request.Request("http://Tempo.test:3200/api/traces/a", headers={"Authorization": "Bearer t"})
    for new in ("http://tempo.test:3200/api/v2/traces/a", "http://tempo.test:3200/y"):   # urllib has already resolved a relative Location
        out = _SameOriginRedirects().redirect_request(req, None, 302, "Found", {}, new)
        assert out is not None and out.get_header("Authorization") == "Bearer t"


def test_the_refusal_names_no_credential_even_when_the_url_carries_one():
    import urllib.request
    from flowscout.otel import _SameOriginRedirects
    req = urllib.request.Request("https://user:pw@tempo.test:3200/api/traces/a")

    class Body:
        closed = False

        def close(self):
            Body.closed = True
    with pytest.raises(OtelBackendError) as exc:
        _SameOriginRedirects().redirect_request(req, Body(), 302, "Found", {}, "https://elsewhere.test/x")
    assert "pw" not in str(exc.value) and "user" not in str(exc.value) and "tempo.test:3200" in str(exc.value)
    assert Body.closed


def test_a_default_port_written_out_is_the_same_origin():
    import urllib.request
    from flowscout.otel import _SameOriginRedirects
    req = urllib.request.Request("http://tempo.test/api/traces/a")
    assert _SameOriginRedirects().redirect_request(req, None, 302, "Found", {}, "http://tempo.test:80/x") is not None


def test_errors_name_the_host_and_port_but_not_a_user_and_password_in_the_url():
    import io
    import urllib.error
    cfg = BackendConfig(kind="tempo", url="http://admin:hunter2@tempo.test:3200", timeout_s=1)

    def refuse(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 401, "no", {}, io.BytesIO(b""))
    with pytest.raises(OtelBackendError) as exc:
        fetch_trace(cfg, "0af7651916cd43dd8448eb211c80319c", opener=refuse)
    assert "tempo.test:3200" in str(exc.value) and "hunter2" not in str(exc.value) and "admin" not in str(exc.value)
