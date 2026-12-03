"""The per-solve proxy bridge is exercised only against in-process loopback SOCKS."""
from __future__ import annotations

import asyncio
import importlib.util
import ipaddress
import json
from pathlib import Path
import socket
import time
from urllib.parse import urlsplit

import pytest


@pytest.fixture
def bridge_module():
    path = Path(__file__).resolve().parents[2] / "tools" / "llm-solver" / "proxy_bridge.py"
    spec = importlib.util.spec_from_file_location("llm_proxy_bridge_fixture", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class LoopbackSocks:
    """Speak SOCKS5 and echo bytes without opening the requested destination."""

    def __init__(self, auth_ok=True, selection=b"\x05\x02", connect_reply=0,
                 auth_version=1, connect_version=5, reserved=0, address_type=1):
        self.auth_ok = auth_ok
        self.selection = selection
        self.connect_reply = connect_reply
        self.auth_version = auth_version
        self.connect_version = connect_version
        self.reserved = reserved
        self.address_type = address_type
        self.connections = 0
        self.authentication = []
        self.targets = []
        self.received = bytearray()
        self.disconnected = asyncio.Event()
        self.tasks = set()
        self.writers = set()

    async def start(self):
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        return self

    @property
    def config(self):
        return {"host": "127.0.0.1", "port": self.server.sockets[0].getsockname()[1],
                "username": "customer-zone-ph-session-synthetic-SID", "password": "synthetic:password@value"}

    async def handle(self, reader, writer):
        task = asyncio.current_task()
        self.tasks.add(task)
        self.writers.add(writer)
        self.connections += 1
        try:
            assert await reader.readexactly(3) == b"\x05\x01\x02"
            writer.write(self.selection)
            await writer.drain()
            if self.selection != b"\x05\x02":
                return
            assert await reader.readexactly(1) == b"\x01"
            username = await reader.readexactly((await reader.readexactly(1))[0])
            password = await reader.readexactly((await reader.readexactly(1))[0])
            self.authentication.append((username.decode(), password.decode()))
            writer.write(bytes([self.auth_version, 0 if self.auth_ok else 1]))
            await writer.drain()
            if not self.auth_ok:
                return
            header = await reader.readexactly(4)
            assert header[:3] == b"\x05\x01\x00"
            atyp = header[3]
            if atyp == 3:
                hostname = (await reader.readexactly((await reader.readexactly(1))[0])).decode("ascii")
            elif atyp in {1, 4}:
                hostname = str(ipaddress.ip_address(await reader.readexactly(4 if atyp == 1 else 16)))
            else:
                raise AssertionError("invalid target type")
            port = int.from_bytes(await reader.readexactly(2), "big")
            self.targets.append((atyp, hostname, port))
            writer.write(bytes([self.connect_version, self.connect_reply, self.reserved, self.address_type])
                         + b"\x7f\x00\x00\x01\x00\x00")
            await writer.drain()
            if self.connect_reply:
                return
            while data := await reader.read(65536):
                self.received.extend(data)
                writer.write(data)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
            self.writers.discard(writer)
            self.tasks.discard(task)
            self.disconnected.set()

    async def close(self):
        self.server.close()
        for writer in tuple(self.writers):
            writer.close()
        tasks = tuple(self.tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.server.wait_closed()


async def open_connect(bridge, authority="fixture.destination.invalid:443", early_data=b""):
    address = urlsplit(bridge.url)
    reader, writer = await asyncio.open_connection(address.hostname, address.port)
    writer.write((f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n\r\n").encode() + early_data)
    await writer.drain()
    response = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=3)
    return reader, writer, response


def test_authenticated_remote_dns_tunnel_preserves_sid_and_tls_bytes(bridge_module, monkeypatch):
    def reject_dns(*args, **kwargs):
        raise AssertionError("destination DNS was resolved locally")

    monkeypatch.setattr(socket, "getaddrinfo", reject_dns)

    async def scenario():
        upstream = await LoopbackSocks().start()
        bridge = bridge_module.Socks5Bridge(upstream.config)
        await bridge.start()
        client = None
        try:
            payload = b"\x16\x03\x01\x00\x10synthetic TLS client hello\x00\xff"
            reader, client, response = await open_connect(bridge, early_data=payload[:7])
            assert response == b"HTTP/1.1 200 Connection Established\r\n\r\n"
            client.write(payload[7:])
            await client.drain()
            assert await asyncio.wait_for(reader.readexactly(len(payload)), timeout=3) == payload
            assert upstream.authentication == [(upstream.config["username"], upstream.config["password"])]
            assert upstream.targets == [(3, "fixture.destination.invalid", 443)]
            assert bytes(upstream.received) == payload
            assert bridge.failure is None
            client.write_eof()
            assert await asyncio.wait_for(reader.read(), timeout=3) == b""
        finally:
            if client:
                client.close()
                await client.wait_closed()
            await bridge.close()
            await upstream.close()
        assert bridge._tasks == set()
        assert bridge._writers == set()
    asyncio.run(scenario())


@pytest.mark.parametrize("authority,expected", [("192.0.2.17:8443", (1, "192.0.2.17", 8443)),
                                                ("[2001:db8::17]:443", (4, "2001:db8::17", 443))])
def test_literal_targets_preserve_socks_address_type_without_destination_connection(bridge_module, authority, expected):
    async def scenario():
        upstream = await LoopbackSocks().start()
        bridge = bridge_module.Socks5Bridge(upstream.config)
        await bridge.start()
        client = None
        try:
            _, client, response = await open_connect(bridge, authority)
            assert response.startswith(b"HTTP/1.1 200")
            assert upstream.targets == [expected]
            assert upstream.connections == 1
        finally:
            if client:
                client.close()
                await client.wait_closed()
            await bridge.close()
            await upstream.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("kwargs,code,fatal", [
    ({"auth_ok": False}, "proxy_auth_failed", True),
    ({"selection": b"\x05\x00"}, "proxy_auth_failed", True),
    ({"selection": b"\x05\xff"}, "proxy_auth_failed", True),
    ({"connect_reply": 5}, "proxy_connect_failed", False),
])
def test_auth_or_upstream_failure_reports_error_without_direct_fallback(bridge_module, kwargs, code, fatal):
    async def scenario():
        upstream = await LoopbackSocks(**kwargs).start()
        bridge = bridge_module.Socks5Bridge(upstream.config)
        await bridge.start()
        client = None
        try:
            reader, client, response = await open_connect(bridge)
            assert response.startswith(b"HTTP/1.1 502")
            assert await asyncio.wait_for(reader.read(), timeout=3) == b""
            if fatal:
                assert bridge.failure.code == code
                assert "synthetic" not in str(bridge.failure)
            else:
                assert bridge.failure is None
            assert bridge.diagnostics[-1]["code"] == code
            assert bridge.diagnostics[-1]["scope"] == ("fatal" if fatal else "connection")
            assert upstream.connections == 1
            assert bytes(upstream.received) == b""
        finally:
            if client:
                client.close()
                await client.wait_closed()
            await bridge.close()
            await upstream.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("header", [
    b"GET http://fixture.invalid/ HTTP/1.1\r\n\r\n",
    b"CONNECT http://fixture.invalid:443 HTTP/1.1\r\n\r\n",
    b"CONNECT user@fixture.invalid:443 HTTP/1.1\r\n\r\n",
    b"CONNECT fixture.invalid:0 HTTP/1.1\r\n\r\n",
    b"CONNECT fixture.invalid:65536 HTTP/1.1\r\n\r\n",
    b"CONNECT fixture.invalid:443/path HTTP/1.1\r\n\r\n",
    b"CONNECT fixture.invalid:443 HTTP/2\r\n\r\n",
    b"CONNECT [2001:db8:::17]:443 HTTP/1.1\r\n\r\n",
    b"CONNECT fixture..invalid:443 HTTP/1.1\r\n\r\n",
    b"CONNECT -fixture.invalid:443 HTTP/1.1\r\n\r\n",
    b"CONNECT fixture.invalid:443 HTTP/1.1\r\nHost: other.invalid:443\r\n\r\n",
    b"CONNECT fixture.invalid:443 HTTP/1.1\r\nContent-Length: 1\r\n\r\n",
    b"CONNECT fixture.invalid:443 HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n",
    b"CONNECT fixture.invalid:443 HTTP/1.1\r\nHost: fixture.invalid:443\r\nHost: fixture.invalid:443\r\n\r\n",
    b"CONNECT fixture.invalid:443 HTTP/1.1\r\n Folded: value\r\n\r\n",
    b"CONNECT fixture.invalid:443 HTTP/1.1\r\nX: \xff\r\n\r\n",
])
def test_connect_request_validation(bridge_module, header):
    with pytest.raises(bridge_module.ProxyBridgeError) as caught:
        bridge_module.parse_connect(header)
    assert caught.value.code == "proxy_connect_invalid"


def test_oversized_connect_is_rejected_before_upstream_connect(bridge_module):
    async def scenario():
        upstream = await LoopbackSocks().start()
        bridge = bridge_module.Socks5Bridge(upstream.config)
        await bridge.start()
        address = urlsplit(bridge.url)
        reader, writer = await asyncio.open_connection(address.hostname, address.port)
        try:
            writer.write(b"CONNECT fixture.invalid:443 HTTP/1.1\r\nX: " + b"a" * bridge_module.MAX_HEADER_BYTES + b"\r\n\r\n")
            await writer.drain()
            response = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=3)
            assert response.startswith(b"HTTP/1.1 400")
            assert bridge.failure is None
            assert upstream.connections == 0
        finally:
            writer.close()
            await writer.wait_closed()
            await bridge.close()
            await upstream.close()
    asyncio.run(scenario())


def test_close_releases_listener_active_tunnel_and_pending_connect(bridge_module):
    async def scenario():
        upstream = await LoopbackSocks().start()
        bridge = bridge_module.Socks5Bridge(upstream.config)
        await bridge.start()
        address = urlsplit(bridge.url)
        reader, writer, response = await open_connect(bridge)
        assert response.startswith(b"HTTP/1.1 200")
        pending_reader, pending_writer = await asyncio.open_connection(address.hostname, address.port)
        pending_writer.write(b"CONNECT fixture.invalid:443 HTTP/1.1\r\n")
        await pending_writer.drain()
        try:
            await asyncio.wait_for(bridge.close(), timeout=3)
            assert await asyncio.wait_for(reader.read(), timeout=3) == b""
            try:
                assert await asyncio.wait_for(pending_reader.read(), timeout=3) == b""
            except ConnectionResetError:
                pass  # Closing a socket with a partial unread header can send TCP RST.
            await asyncio.wait_for(upstream.disconnected.wait(), timeout=3)
            with pytest.raises(OSError):
                await asyncio.open_connection(address.hostname, address.port)
            assert bridge._tasks == set()
            assert bridge._writers == set()
        finally:
            writer.close()
            pending_writer.close()
            await writer.wait_closed()
            try:
                await pending_writer.wait_closed()
            except ConnectionResetError:
                pass
            await bridge.close()
            await upstream.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("header", [
    b"GET http://fixture.invalid/probe HTTP/1.1\r\nHost: fixture.invalid\r\n\r\n",
    b"INVALID fixture.invalid:443 HTTP/1.1\r\n\r\n",
    b"CONNECT fixture.invalid:0 HTTP/1.1\r\n\r\n",
    b"CONNECT fixture.invalid:443 HTTP/1.1\r\nHost: other.invalid:443\r\n\r\n",
])
def test_client_rejection_leaves_same_bridge_ready_for_authenticated_connect(bridge_module, header):
    async def scenario():
        upstream = await LoopbackSocks().start()
        bridge = bridge_module.Socks5Bridge(upstream.config)
        await bridge.start()
        address = urlsplit(bridge.url)
        rejected_reader, rejected_writer = await asyncio.open_connection(address.hostname, address.port)
        tunnel_writer = None
        try:
            rejected_writer.write(header)
            await rejected_writer.drain()
            response = await asyncio.wait_for(rejected_reader.readuntil(b"\r\n\r\n"), timeout=3)
            assert response.startswith(b"HTTP/1.1 400")
            assert await asyncio.wait_for(rejected_reader.read(), timeout=3) == b""
            assert upstream.connections == 0
            assert bridge.failure is None
            reader, tunnel_writer, response = await open_connect(bridge)
            assert response.startswith(b"HTTP/1.1 200")
            payload = b"\x16\x03\x01synthetic-TLS-after-client-rejection"
            tunnel_writer.write(payload)
            await tunnel_writer.drain()
            assert await asyncio.wait_for(reader.readexactly(len(payload)), timeout=3) == payload
            assert upstream.authentication == [(upstream.config["username"], upstream.config["password"])]
            assert upstream.targets == [(3, "fixture.destination.invalid", 443)]
            assert upstream.connections == 1
            assert bytes(upstream.received) == payload
            assert bridge.failure is None
        finally:
            rejected_writer.close()
            await rejected_writer.wait_closed()
            if tunnel_writer:
                tunnel_writer.close()
                await tunnel_writer.wait_closed()
            await bridge.close()
            await upstream.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("direction,error", [
    ("client_to_proxy", ConnectionResetError(104, "synthetic relay reset")),
    ("proxy_to_client", BrokenPipeError(32, "synthetic relay pipe")),
])
def test_relay_error_leaves_concurrent_and_new_tunnels_healthy(bridge_module, direction, error):
    class FailingOneTunnel(bridge_module.Socks5Bridge):
        async def _open_target(self, host, port):
            reader, writer = await super()._open_target(host, port)
            if host == "broken.fixture.invalid":
                self.bad_reader, self.bad_writer = reader, writer
            return reader, writer

        async def _pump(self, reader, writer):
            if ((direction == "client_to_proxy" and writer is getattr(self, "bad_writer", None))
                    or (direction == "proxy_to_client" and reader is getattr(self, "bad_reader", None))):
                raise error
            return await super()._pump(reader, writer)

    async def scenario():
        upstream = await LoopbackSocks().start()
        bridge = FailingOneTunnel(upstream.config)
        await bridge.start()
        clients = []
        try:
            healthy_reader, healthy, response = await open_connect(bridge, "healthy.fixture.invalid:443")
            clients.append(healthy)
            assert response.startswith(b"HTTP/1.1 200")
            failed_reader, failed, response = await open_connect(bridge, "broken.fixture.invalid:443")
            clients.append(failed)
            assert response.startswith(b"HTTP/1.1 200")
            assert await asyncio.wait_for(failed_reader.read(), timeout=3) == b""
            assert bridge.failure is None
            event = bridge.diagnostics[-1]
            assert event["scope"] == "connection" and event["code"] == "proxy_tunnel_failed"
            assert event["target_host"] == "broken.fixture.invalid" and event["target_port"] == 443
            assert event["direction"] == direction
            assert event["error_type"] == type(error).__name__ and event["errno"] == error.errno
            assert event["duration_ms"] >= 0
            healthy.write(b"healthy concurrent"); await healthy.drain()
            assert await asyncio.wait_for(healthy_reader.readexactly(18), 3) == b"healthy concurrent"
            new_reader, new_client, response = await open_connect(bridge)
            clients.append(new_client)
            assert response.startswith(b"HTTP/1.1 200")
            new_client.write(b"later connection"); await new_client.drain()
            assert await asyncio.wait_for(new_reader.readexactly(16), 3) == b"later connection"
            assert upstream.authentication == [(upstream.config["username"], upstream.config["password"])] * 3
            assert all(target[0] == 3 for target in upstream.targets)
            assert bridge.failure is None
        finally:
            for writer in clients:
                writer.close()
                try:
                    await writer.wait_closed()
                except OSError:
                    pass
            await bridge.close()
            await upstream.close()
        assert not bridge._tasks and not bridge._writers
    asyncio.run(scenario())


@pytest.mark.parametrize("update", [{"username": ""}, {"password": ""}, {"username": "x" * 256},
                                    {"password": "字" * 100}, {"host": "bad host"}, {"port": 0}])
def test_invalid_upstream_configuration_fails_without_socket_io(bridge_module, monkeypatch, update):
    async def forbidden(*args, **kwargs):
        pytest.fail("configuration validation opened a socket")

    monkeypatch.setattr(asyncio, "open_connection", forbidden)
    monkeypatch.setattr(asyncio, "start_server", forbidden)
    with pytest.raises(bridge_module.ProxyBridgeError) as caught:
        bridge_module.Socks5Bridge({"host": "127.0.0.1", "port": 1080, "username": "synthetic", "password": "secret", **update})
    assert caught.value.code == "invalid_proxy"


@pytest.mark.parametrize("reply", range(1, 9))
def test_target_refusal_can_recover_on_same_proxy(bridge_module, reply):
    async def scenario():
        upstream = await LoopbackSocks(connect_reply=reply).start()
        bridge = bridge_module.Socks5Bridge(upstream.config)
        await bridge.start()
        clients = []
        try:
            reader, client, response = await open_connect(bridge, "refused.fixture.invalid:443")
            clients.append(client)
            assert response.startswith(b"HTTP/1.1 502")
            assert await asyncio.wait_for(reader.read(), 3) == b""
            assert bridge.failure is None
            assert bridge.diagnostics[-1]["socks_reply"] == reply
            upstream.connect_reply = 0
            reader, client, response = await open_connect(bridge, "healthy.fixture.invalid:443")
            clients.append(client)
            assert response.startswith(b"HTTP/1.1 200")
            client.write(b"ok"); await client.drain()
            assert await asyncio.wait_for(reader.readexactly(2), 3) == b"ok"
            assert upstream.authentication == [(upstream.config["username"], upstream.config["password"])] * 2
            assert bridge.failure is None
        finally:
            for client in clients:
                client.close()
                try:
                    await client.wait_closed()
                except OSError:
                    pass
            await bridge.close(); await upstream.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("kwargs", [
    {"selection": b"\x04\x02"}, {"auth_version": 2}, {"connect_version": 4},
    {"reserved": 1}, {"address_type": 2}, {"connect_reply": 9},
])
def test_explicit_malformed_socks_protocol_remains_fatal(bridge_module, kwargs):
    async def scenario():
        upstream = await LoopbackSocks(**kwargs).start()
        bridge = bridge_module.Socks5Bridge(upstream.config)
        await bridge.start()
        client = None
        try:
            reader, client, response = await open_connect(bridge)
            assert response.startswith(b"HTTP/1.1 502")
            await asyncio.wait_for(reader.read(), 3)
            assert bridge.failure.code == "proxy_protocol_error"
            assert bridge.diagnostics[-1]["scope"] == "fatal"
        finally:
            if client:
                client.close()
                try:
                    await client.wait_closed()
                except OSError:
                    pass
            await bridge.close(); await upstream.close()
    asyncio.run(scenario())


def test_handshake_eof_is_connection_local_and_preserves_phase(bridge_module):
    async def scenario():
        upstream = await LoopbackSocks(selection=b"").start()
        bridge = bridge_module.Socks5Bridge(upstream.config)
        await bridge.start()
        clients = []
        try:
            reader, client, response = await open_connect(bridge)
            clients.append(client)
            assert response.startswith(b"HTTP/1.1 502")
            await asyncio.wait_for(reader.read(), 3)
            assert bridge.failure is None
            assert bridge.diagnostics[-1]["phase"] == "socks_method"
            assert bridge.diagnostics[-1]["error_type"] == "IncompleteReadError"
            upstream.selection = b"\x05\x02"
            reader, client, response = await open_connect(bridge)
            clients.append(client)
            assert response.startswith(b"HTTP/1.1 200")
            client.write(b"ok"); await client.drain()
            assert await asyncio.wait_for(reader.readexactly(2), 3) == b"ok"
            assert bridge.failure is None
        finally:
            for client in clients:
                client.close()
                try:
                    await client.wait_closed()
                except OSError:
                    pass
            await bridge.close(); await upstream.close()
    asyncio.run(scenario())


def test_relay_idle_timeout_does_not_invalidate_proxy(bridge_module, monkeypatch):
    async def scenario():
        monkeypatch.setattr(bridge_module, "IDLE_TIMEOUT", .02)
        upstream = await LoopbackSocks().start()
        bridge = bridge_module.Socks5Bridge(upstream.config)
        await bridge.start()
        clients = []
        try:
            reader, client, response = await open_connect(bridge)
            clients.append(client)
            assert response.startswith(b"HTTP/1.1 200")
            assert await asyncio.wait_for(reader.read(), 3) == b""
            assert bridge.failure is None
            assert bridge.diagnostics[-1]["phase"] == "relay_read"
            assert bridge.diagnostics[-1]["error_type"] == "TimeoutError"
            monkeypatch.setattr(bridge_module, "IDLE_TIMEOUT", 1)
            reader, client, response = await open_connect(bridge)
            clients.append(client)
            assert response.startswith(b"HTTP/1.1 200")
            client.write(b"ok"); await client.drain()
            assert await asyncio.wait_for(reader.readexactly(2), 3) == b"ok"
        finally:
            for client in clients:
                client.close()
                try:
                    await client.wait_closed()
                except OSError:
                    pass
            await bridge.close(); await upstream.close()
    asyncio.run(scenario())


def test_diagnostics_are_bounded_sanitized_and_preserve_first_fatal(bridge_module, monkeypatch):
    monkeypatch.setattr(bridge_module, "DIAGNOSTIC_LIMIT", 3)
    events = []
    config = {"host": "127.0.0.1", "port": 1080, "username": "private-SID-user", "password": "private-password"}
    bridge = bridge_module.Socks5Bridge(config, on_diagnostic=events.append)
    for number in range(6):
        bridge._record_error(ConnectionResetError(104, "private-password https://user:pass@host/private?token=secret"),
            connection_id=number, host="fixture.invalid", port=443, phase="relay", started=time.monotonic(), connected=True)
    assert len(bridge.diagnostics) == len(events) == 3
    assert bridge.summary()["connection_errors"] == 6
    assert bridge.summary()["diagnostics_dropped"] == 3
    fatal = bridge_module.ProxyBridgeError("proxy_auth_failed", "Synthetic authentication failure.")
    bridge._record_error(fatal, connection_id=7, host="fixture.invalid", port=443,
                         phase="socks_auth", started=time.monotonic(), connected=False)
    bridge._record_error(OSError("later unrelated reset"), connection_id=8, host="fixture.invalid", port=443,
                         phase="relay", started=time.monotonic(), connected=True)
    assert bridge.failure is fatal
    assert events[-1]["scope"] == "fatal"  # Fatal event is retained even after the logging cap.
    text = json.dumps({"events": events, "summary": bridge.summary(), "history": list(bridge.diagnostics)})
    assert not any(secret in text for secret in ("private-password", "private-SID-user", "user:pass", "token=secret"))


def test_diagnostic_sink_failure_does_not_change_proxy_state(bridge_module):
    def sink(event):
        raise RuntimeError("synthetic log sink failure")
    bridge = bridge_module.Socks5Bridge({"host": "127.0.0.1", "port": 1080, "username": "fixture", "password": "fixture"}, on_diagnostic=sink)
    bridge._record_error(OSError("connection failed"), connection_id=1, host="fixture.invalid", port=443,
                         phase="relay", started=time.monotonic(), connected=True)
    assert bridge.failure is None
    assert bridge.summary()["diagnostic_sink_errors"] == 1


def test_partial_connect_success_is_not_followed_by_http_502(bridge_module):
    class Writer:
        def __init__(self, fail=False):
            self.output = bytearray(); self.fail = fail
        def write(self, data): self.output.extend(data)
        async def drain(self):
            if self.fail: raise BrokenPipeError(32, "client left during CONNECT response")
        def close(self): pass
        async def wait_closed(self): pass
    class ReadyBridge(bridge_module.Socks5Bridge):
        async def _open_target(self, host, port):
            return asyncio.StreamReader(), Writer()
    async def scenario():
        bridge = ReadyBridge({"host": "127.0.0.1", "port": 1080, "username": "fixture", "password": "fixture"})
        reader = asyncio.StreamReader()
        reader.feed_data(b"CONNECT fixture.invalid:443 HTTP/1.1\r\n\r\n")
        writer = Writer(fail=True)
        await bridge._handle(reader, writer)
        assert writer.output == b"HTTP/1.1 200 Connection Established\r\n\r\n"
        assert bridge.failure is None
        assert bridge.diagnostics[-1]["phase"] == "client_response"
        assert not bridge._tasks and not bridge._writers
    asyncio.run(scenario())


def test_intentional_shutdown_suppresses_relay_reset_diagnostics(bridge_module):
    async def scenario():
        gate = asyncio.Event()
        class ClosingBridge(bridge_module.Socks5Bridge):
            async def _pump(self, reader, writer):
                await gate.wait()
                raise ConnectionResetError(104, "browser teardown")
        upstream = await LoopbackSocks().start()
        bridge = ClosingBridge(upstream.config); await bridge.start()
        client = None
        try:
            reader, client, response = await open_connect(bridge)
            assert response.startswith(b"HTTP/1.1 200")
            bridge.begin_shutdown(); gate.set()
            assert await asyncio.wait_for(reader.read(), 3) == b""
            assert bridge.failure is None and not bridge.diagnostics
        finally:
            if client:
                client.close()
                try:
                    await client.wait_closed()
                except OSError:
                    pass
            await bridge.close(); await upstream.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("stalled_phase", ["gateway_connect", "socks_method", "socks_auth", "socks_connect"])
def test_negotiation_timeout_keeps_the_actual_phase(bridge_module, monkeypatch, stalled_phase):
    class Writer:
        def __init__(self): self.output = bytearray()
        def write(self, data): self.output.extend(data)
        async def drain(self): pass
        def close(self): pass
        async def wait_closed(self): pass
    class Reader:
        def __init__(self): self.reads = 0
        async def readexactly(self, size):
            self.reads += 1
            phase = {1: "socks_method", 2: "socks_auth", 3: "socks_connect"}[self.reads]
            if phase == stalled_phase: await asyncio.Event().wait()
            return {1: b"\x05\x02", 2: b"\x01\x00", 3: b"\x05\x00\x00\x01"}[self.reads]
    async def connect(*args, **kwargs):
        if stalled_phase == "gateway_connect": await asyncio.Event().wait()
        return Reader(), Writer()
    monkeypatch.setattr(bridge_module, "CONNECT_TIMEOUT", .02)
    monkeypatch.setattr(asyncio, "open_connection", connect)
    async def scenario():
        bridge = bridge_module.Socks5Bridge({"host": "127.0.0.1", "port": 1080, "username": "fixture", "password": "fixture"})
        reader = asyncio.StreamReader(); reader.feed_data(b"CONNECT fixture.invalid:443 HTTP/1.1\r\n\r\n")
        writer = Writer()
        await bridge._handle(reader, writer)
        assert writer.output.startswith(b"HTTP/1.1 502")
        assert bridge.failure is None
        assert bridge.diagnostics[-1]["phase"] == stalled_phase
        assert bridge.diagnostics[-1]["error_type"] == "TimeoutError"
        assert not bridge._tasks and not bridge._writers
    asyncio.run(scenario())


def test_slow_socket_cleanup_cannot_demote_observed_auth_failure(bridge_module, monkeypatch):
    class Writer:
        def __init__(self, delay=0): self.output = bytearray(); self.delay = delay
        def write(self, data): self.output.extend(data)
        async def drain(self): pass
        def close(self): pass
        async def wait_closed(self): await asyncio.sleep(self.delay)
    class Reader:
        def __init__(self): self.reads = 0
        async def readexactly(self, size):
            self.reads += 1
            return b"\x05\x02" if self.reads == 1 else b"\x01\x01"
    async def connect(*args, **kwargs): return Reader(), Writer(.06)
    monkeypatch.setattr(bridge_module, "CONNECT_TIMEOUT", .02)
    monkeypatch.setattr(asyncio, "open_connection", connect)
    async def scenario():
        bridge = bridge_module.Socks5Bridge({"host": "127.0.0.1", "port": 1080, "username": "fixture", "password": "fixture"})
        reader = asyncio.StreamReader(); reader.feed_data(b"CONNECT fixture.invalid:443 HTTP/1.1\r\n\r\n")
        writer = Writer()
        await bridge._handle(reader, writer)
        assert writer.output.startswith(b"HTTP/1.1 502")
        assert bridge.failure.code == "proxy_auth_failed"
        assert bridge.diagnostics[-1]["phase"] == "socks_auth"
        assert bridge.diagnostics[-1]["scope"] == "fatal"
    asyncio.run(scenario())
