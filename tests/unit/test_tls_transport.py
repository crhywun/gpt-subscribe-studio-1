"""HTTP compatibility checks against the real native backend on loopback only."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import islice
import json
from threading import Thread
import time

import pytest


@pytest.fixture
def transport(monkeypatch):
    pytest.importorskip("tls_client")
    monkeypatch.setenv("GSS_USE_FAKE", "0")
    monkeypatch.setenv("GSS_TLS_TRANSPORT", "on")
    from gss_core import tls_transport
    return tls_transport


@pytest.fixture
def origin():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def handle_request(self):
            if self.path == "/slow":
                time.sleep(0.6)
            body = self.rfile.read(int(self.headers.get("content-length", "0")))
            data = json.dumps({
                "method": self.command,
                "path": self.path,
                "headers": {key.lower(): value for key, value in self.headers.items()},
                "body": body.decode(),
            }).encode()
            self.send_response(200)
            if self.path == "/rotate":
                self.send_header("Set-Cookie", "fixture_session=rotated; Path=/")
            if self.path == "/delete":
                self.send_header("Set-Cookie", "fixture_session=; Max-Age=0; Path=/")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        do_GET = handle_request
        do_POST = handle_request
        do_HEAD = handle_request
        do_OPTIONS = handle_request

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)


def test_header_iteration_is_finite_and_lookups_follow_mapping_contract(transport):
    session = transport.Session()
    try:
        session.headers.update({"X-One": "1", "x-two": "2"})
        assert list(islice(session.headers, 10)) == ["x-one", "x-two"]
        assert len(session.headers) == 2
        assert session.headers["X-ONE"] == "1"
        with pytest.raises(KeyError):
            session.headers["missing"]
    finally:
        session.close()


def test_session_headers_and_per_request_removals_on_the_wire(transport, origin):
    session = transport.Session(default_headers=False)
    try:
        session.headers.update({"Authorization": "Bearer fixture", "X-Remove": "old"})
        observed = session.get(origin + "/echo", headers={"X-Remove": None}).json()["headers"]
        assert observed["authorization"] == "Bearer fixture"
        assert "x-remove" not in observed
        assert "tls-client/" not in observed.get("user-agent", "")
        assert session.headers["x-remove"] == "old"
    finally:
        session.close()


@pytest.mark.parametrize("override", [False, True], ids=["session-default", "request-override"])
def test_timeout_is_honoured_by_native_request(transport, origin, override):
    session = transport.Session(timeout=5 if override else 0.08)
    started = time.monotonic()
    try:
        with pytest.raises(Exception, match=r"(?i)timeout|deadline|timed out"):
            session.get(origin + "/slow", **({"timeout": 0.08} if override else {}))
        assert time.monotonic() - started < 1.0
    finally:
        session.close()


def test_cookie_rotations_are_visible_and_not_overwritten(transport, origin):
    session = transport.Session()
    try:
        session.cookies.set("fixture_session", "initial", domain="127.0.0.1", path="/")
        session.get(origin + "/rotate")
        assert session.cookies.get_dict(domain="127.0.0.1")["fixture_session"] == "rotated"
        cookie = session.get(origin + "/echo").json()["headers"].get("cookie", "")
        assert "fixture_session=rotated" in cookie
        assert "fixture_session=initial" not in cookie
    finally:
        session.close()


def test_cookie_deletion_and_domain_scoping(transport, origin):
    session = transport.Session()
    try:
        session.cookies.set("fixture_session", "initial", domain="127.0.0.1", path="/")
        session.cookies.set("unrelated", "private", domain="example.test", path="/")
        session.get(origin + "/delete")
        cookie = session.get(origin + "/echo").json()["headers"].get("cookie", "")
        assert "fixture_session=" not in cookie
        assert "unrelated=" not in cookie
        assert "fixture_session" not in session.cookies.get_dict(domain="127.0.0.1")
    finally:
        session.close()


def test_close_releases_native_session_once_and_rejects_reuse(transport, origin, monkeypatch):
    session = transport.Session()
    assert session.get(origin + "/echo").status_code == 200
    real_close = session._client.close
    calls = []

    def close():
        calls.append(True)
        return real_close()

    monkeypatch.setattr(session._client, "close", close)
    session.close()
    session.close()
    assert len(calls) == 1
    with pytest.raises(RuntimeError, match=r"(?i)closed"):
        session.get(origin + "/echo")


def test_context_manager_closes_even_after_exception(transport, monkeypatch):
    calls = []
    session = transport.Session()
    real_close = session._client.close

    def close():
        calls.append(True)
        return real_close()

    monkeypatch.setattr(session._client, "close", close)
    with pytest.raises(ValueError, match="fixture"):
        with session:
            raise ValueError("fixture")
    assert len(calls) == 1


def test_arbitrary_http_method_uses_native_execute_request(transport, origin):
    session = transport.Session()
    try:
        observed = session.request("OPTIONS", origin + "/echo").json()
        assert observed["method"] == "OPTIONS"
    finally:
        session.close()


def test_proxy_option_uses_libcurl_proxy_constant(transport):
    session = transport.Session(curl_options={10004: "http://127.0.0.1:9"})
    try:
        assert session._client.proxies["https"] == "http://127.0.0.1:9"
    finally:
        session.close()
