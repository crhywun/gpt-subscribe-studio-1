"""Per-solve loopback HTTP CONNECT bridge to one fixed authenticated SOCKS5 proxy.

The browser sends its own TLS bytes through the tunnel. Target domain names are
sent to SOCKS5 without local resolution. Configuration validation performs no I/O.
There is no direct connection path and no persistent listener or worker thread.
"""
from __future__ import annotations

import asyncio
from collections import deque
import ipaddress
import re
import time
from typing import Any, Callable, Dict
import uuid

MAX_HEADER_BYTES = 8192
HEADER_TIMEOUT = 10
CONNECT_TIMEOUT = 15
IDLE_TIMEOUT = 120
BUFFER_SIZE = 65536
DIAGNOSTIC_LIMIT = 32
FATAL_PROXY_CODES = frozenset({"proxy_auth_failed", "proxy_protocol_error"})
ERROR_CODES = FATAL_PROXY_CODES | {"proxy_connect_invalid", "proxy_connect_failed", "proxy_tunnel_failed"}
PHASES = frozenset({"client_header", "gateway_connect", "socks_method", "socks_auth", "socks_connect",
                    "client_response", "relay", "relay_read", "relay_write"})
DIRECTIONS = frozenset({"client_to_proxy", "proxy_to_client"})


class ProxyBridgeError(Exception):
    def __init__(self, code: str, message: str, *, phase: str | None = None,
                 socks_reply: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.phase = phase
        self.socks_reply = socks_reply


class _ConnectionIOError(Exception):
    """Carry I/O metadata without interpolating the original error text."""

    def __init__(self, original: Exception, phase: str, direction: str | None = None):
        super().__init__("Proxy connection I/O failed.")
        self.original = original
        self.phase = phase
        self.direction = direction


def validate_config(config: Dict[str, Any]) -> Dict[str, Any]:
    """Validate only; retain the decoded username/password exactly, including SID."""
    host = config.get("host")
    port = config.get("port")
    if (not isinstance(host, str) or not host or len(host) > 253
            or any(char.isspace() or ord(char) < 32 for char in host)
            or isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535):
        raise ProxyBridgeError("invalid_proxy", "The SOCKS5 upstream host or port is malformed.")
    for field in ("username", "password"):
        value = config.get(field)
        if not isinstance(value, str):
            raise ProxyBridgeError("invalid_proxy", "SOCKS5 authentication requires a username and password.")
        try:
            encoded = value.encode("utf-8")
        except UnicodeError:
            raise ProxyBridgeError("invalid_proxy", "SOCKS5 authentication contains malformed text.") from None
        if not 1 <= len(encoded) <= 255:
            raise ProxyBridgeError("invalid_proxy", "SOCKS5 authentication fields must contain 1 to 255 UTF-8 bytes.")
    return dict(config)


def parse_connect(header: bytes) -> tuple[str, int]:
    """Accept one bounded HTTP CONNECT authority, without a request body."""
    if len(header) > MAX_HEADER_BYTES or not header.endswith(b"\r\n\r\n"):
        raise ProxyBridgeError("proxy_connect_invalid", "The CONNECT request header is malformed or oversized.")
    try:
        lines = header[:-4].decode("ascii").split("\r\n")
        method, authority, version = lines[0].split(" ")
    except (UnicodeError, ValueError):
        raise ProxyBridgeError("proxy_connect_invalid", "The CONNECT request line is malformed.") from None
    if method != "CONNECT" or version not in {"HTTP/1.0", "HTTP/1.1"}:
        raise ProxyBridgeError("proxy_connect_invalid", "The loopback bridge accepts HTTP CONNECT only.")
    if len(authority) > 260 or any(char in authority for char in "/@?#\\"):
        raise ProxyBridgeError("proxy_connect_invalid", "The CONNECT authority is malformed.")
    if authority.startswith("["):
        match = re.fullmatch(r"\[([0-9A-Fa-f:]+)\]:(\d{1,5})", authority)
        if not match:
            raise ProxyBridgeError("proxy_connect_invalid", "The CONNECT IPv6 authority is malformed.")
        host, port_text = match.groups()
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            raise ProxyBridgeError("proxy_connect_invalid", "The CONNECT IPv6 address is malformed.") from None
    else:
        match = re.fullmatch(r"([A-Za-z0-9.-]+):(\d{1,5})", authority)
        if not match:
            raise ProxyBridgeError("proxy_connect_invalid", "The CONNECT host and port are malformed.")
        host, port_text = match.groups()
        if len(host) > 253 or not all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", part)
                                      for part in host.rstrip(".").split(".")):
            raise ProxyBridgeError("proxy_connect_invalid", "The CONNECT hostname is malformed.")
    port = int(port_text)
    if not 1 <= port <= 65535:
        raise ProxyBridgeError("proxy_connect_invalid", "The CONNECT port is outside its valid range.")
    seen = set()
    for line in lines[1:]:
        name, separator, value = line.partition(":")
        if (not separator or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name)
                or any((ord(char) < 32 and char != "\t") or ord(char) == 127 for char in value)):
            raise ProxyBridgeError("proxy_connect_invalid", "A CONNECT header is malformed.")
        name, value = name.lower(), value.strip()
        if name in {"host", "content-length", "transfer-encoding"}:
            if name in seen:
                raise ProxyBridgeError("proxy_connect_invalid", "A CONNECT routing or body header is duplicated.")
            seen.add(name)
        if ((name == "host" and value.lower() != authority.lower())
                or (name == "content-length" and value != "0") or name == "transfer-encoding"):
            raise ProxyBridgeError("proxy_connect_invalid", "CONNECT requires a matching authority and an empty body.")
    return host, port


def _target_address(host: str) -> bytes:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        encoded = host.encode("ascii")
        return b"\x03" + bytes([len(encoded)]) + encoded
    return (b"\x01" if address.version == 4 else b"\x04") + address.packed


class Socks5Bridge:
    def __init__(self, config: Dict[str, Any], *,
                 on_diagnostic: Callable[[Dict[str, Any]], None] | None = None):
        self._config = validate_config(config)
        self.server = None
        # Only authentication/protocol failures invalidate the fixed proxy.
        # A target refusal or relay reset still closes that connection, but
        # must not abort unrelated browser requests using the same bridge.
        self.failure = None
        self.diagnostics = deque(maxlen=DIAGNOSTIC_LIMIT)
        self.bridge_id = uuid.uuid4().hex[:12]
        self._on_diagnostic = on_diagnostic
        self._connection_count = 0
        self._error_count = 0
        self._connection_errors = 0
        self._client_rejections = 0
        self._emitted_diagnostics = 0
        self._diagnostic_sink_errors = 0
        self._last_connection_error = None
        self._tasks = set()
        self._writers = set()
        self._closing = False

    def summary(self) -> Dict[str, Any]:
        """Bounded, credential-free context for a real browser/solver failure."""
        return {
            "bridge_id": self.bridge_id,
            "connections": self._connection_count,
            "connection_errors": self._connection_errors,
            "client_rejections": self._client_rejections,
            "fatal_error": self.failure.code if self.failure else None,
            "last_connection_error": dict(self._last_connection_error) if self._last_connection_error else None,
            "diagnostics_dropped": max(0, self._error_count - len(self.diagnostics)),
            "diagnostic_sink_errors": self._diagnostic_sink_errors,
        }

    def _record_error(self, exc: Exception, *, connection_id: int,
                      host: str | None, port: int | None, phase: str,
                      started: float, connected: bool) -> None:
        if self._closing:
            return
        original = exc.original if isinstance(exc, _ConnectionIOError) else exc
        code = exc.code if isinstance(exc, ProxyBridgeError) else (
            "proxy_tunnel_failed" if connected or phase == "client_response" else "proxy_connect_failed")
        scope = "fatal" if code in FATAL_PROXY_CODES else (
            "client" if code == "proxy_connect_invalid" else "connection")
        new_fatal = scope == "fatal" and self.failure is None
        if new_fatal:
            self.failure = exc
        self._error_count += 1
        self._connection_errors += scope == "connection"
        self._client_rejections += scope == "client"
        number = getattr(original, "errno", None)
        error_phase = getattr(exc, "phase", None) or phase
        direction = getattr(exc, "direction", None)
        error_type = type(original).__name__
        event = {
            "event": "proxy_bridge_connection_error", "bridge_id": self.bridge_id,
            "connection_id": connection_id, "scope": scope,
            "code": code if code in ERROR_CODES else "proxy_connect_failed",
            "target_host": host, "target_port": port,
            "phase": error_phase if error_phase in PHASES else phase,
            "direction": direction if direction in DIRECTIONS else None,
            "error_type": error_type[:80] if re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", error_type) else "Exception",
            "errno": number if type(number) is int and -65535 <= number <= 65535 else None,
            "socks_reply": getattr(exc, "socks_reply", None),
            "duration_ms": round((time.monotonic() - started) * 1000, 1),
        }
        self.diagnostics.append(event)
        if scope == "connection":
            self._last_connection_error = event
        # Log fields are whitelisted: never log exception text, CONNECT
        # headers, proxy usernames/passwords, cookies or requested URL paths.
        if self._on_diagnostic and (self._emitted_diagnostics < DIAGNOSTIC_LIMIT or new_fatal):
            self._emitted_diagnostics += 1
            try:
                self._on_diagnostic(dict(event))
            except Exception:
                self._diagnostic_sink_errors += 1

    @property
    def url(self) -> str:
        if self.server is None or not self.server.sockets:
            raise ProxyBridgeError("proxy_bridge_unavailable", "The loopback proxy bridge is not running.")
        return f"http://127.0.0.1:{self.server.sockets[0].getsockname()[1]}"

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0,
                                                 limit=MAX_HEADER_BYTES + 1, backlog=16)

    def begin_shutdown(self) -> None:
        """Suppress expected browser-teardown resets before resources close."""
        self._closing = True

    async def close(self) -> None:
        self.begin_shutdown()
        if self.server is not None:
            self.server.close()
        for writer in tuple(self._writers):
            writer.close()
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        # Python 3.12+ waits for active transports as well as the listening socket.
        if self.server is not None:
            await self.server.wait_closed()
        self._tasks.clear()
        self._writers.clear()

    async def _close_writer(self, writer) -> None:
        self._writers.discard(writer)
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(), timeout=1)
        except (OSError, asyncio.TimeoutError):
            pass

    async def _open_target(self, host: str, port: int):
        state = {"phase": "gateway_connect", "writer": None}
        try:
            return await asyncio.wait_for(self._negotiate_target(host, port, state), timeout=CONNECT_TIMEOUT)
        except BaseException as exc:
            # The negotiation deadline is already finished here. Closing a
            # rejected socket must not turn an observed auth/protocol fault
            # into a misleading local timeout.
            if state["writer"] is not None:
                await self._close_writer(state["writer"])
            if isinstance(exc, Exception) and not isinstance(exc, ProxyBridgeError):
                raise _ConnectionIOError(exc, state["phase"]) from None
            raise

    async def _negotiate_target(self, host: str, port: int, state: Dict[str, Any]):
        reader, writer = await asyncio.open_connection(self._config["host"], self._config["port"])
        state["writer"] = writer
        self._writers.add(writer)
        phase = state["phase"] = "socks_method"
        # Offer only username/password; accepting NO AUTH would lose binding.
        writer.write(b"\x05\x01\x02")
        await writer.drain()
        selection = await reader.readexactly(2)
        if selection[0] != 5:
            raise ProxyBridgeError("proxy_protocol_error", "The SOCKS5 upstream returned a malformed method response.", phase=phase)
        if selection[1] != 2:
            raise ProxyBridgeError("proxy_auth_failed", "The SOCKS5 upstream rejected username/password authentication.", phase=phase)
        phase = state["phase"] = "socks_auth"
        username = self._config["username"].encode("utf-8")
        password = self._config["password"].encode("utf-8")
        writer.write(b"\x01" + bytes([len(username)]) + username + bytes([len(password)]) + password)
        await writer.drain()
        authentication = await reader.readexactly(2)
        if authentication[0] != 1:
            raise ProxyBridgeError("proxy_protocol_error", "The SOCKS5 upstream returned a malformed authentication response.", phase=phase)
        if authentication[1] != 0:
            raise ProxyBridgeError("proxy_auth_failed", "The SOCKS5 upstream rejected the supplied credentials.", phase=phase)
        phase = state["phase"] = "socks_connect"
        writer.write(b"\x05\x01\x00" + _target_address(host) + port.to_bytes(2, "big"))
        await writer.drain()
        response = await reader.readexactly(4)
        if (response[0] != 5 or response[2] != 0 or response[1] > 8
                or response[3] not in {1, 3, 4}):
            raise ProxyBridgeError("proxy_protocol_error", "The SOCKS5 upstream returned a malformed response.", phase=phase)
        if response[3] in {1, 4}:
            await reader.readexactly(4 if response[3] == 1 else 16)
        else:
            length = (await reader.readexactly(1))[0]
            if not length:
                raise ProxyBridgeError("proxy_protocol_error", "The SOCKS5 upstream returned an empty bound address.", phase=phase)
            await reader.readexactly(length)
        await reader.readexactly(2)
        if response[1] != 0:
            raise ProxyBridgeError("proxy_connect_failed", "The SOCKS5 upstream rejected the CONNECT target.",
                                   phase=phase, socks_reply=response[1])
        return reader, writer

    async def _pump(self, reader, writer) -> None:
        while True:
            try:
                data = await asyncio.wait_for(reader.read(BUFFER_SIZE), timeout=IDLE_TIMEOUT)
            except Exception as exc:
                raise _ConnectionIOError(exc, "relay_read") from None
            try:
                if not data:
                    if writer.can_write_eof():
                        writer.write_eof()
                        await asyncio.wait_for(writer.drain(), timeout=CONNECT_TIMEOUT)
                    return
                writer.write(data)
                await asyncio.wait_for(writer.drain(), timeout=CONNECT_TIMEOUT)
            except Exception as exc:
                raise _ConnectionIOError(exc, "relay_write") from None

    async def _relay(self, reader, writer, direction: str) -> None:
        try:
            await self._pump(reader, writer)
        except _ConnectionIOError as exc:
            exc.direction = direction
            raise
        except Exception as exc:
            raise _ConnectionIOError(exc, "relay", direction) from None

    async def _handle(self, reader, writer) -> None:
        task = asyncio.current_task()
        self._tasks.add(task)
        self._writers.add(writer)
        upstream_writer = None
        pumps = []
        connected = False
        response_started = False
        self._connection_count += 1
        connection_id = self._connection_count
        started = time.monotonic()
        host = port = None
        phase = "client_header"
        try:
            if self._closing:
                return
            try:
                header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=HEADER_TIMEOUT)
            except (asyncio.LimitOverrunError, asyncio.IncompleteReadError, asyncio.TimeoutError):
                raise ProxyBridgeError("proxy_connect_invalid", "The CONNECT request header is incomplete or oversized.") from None
            host, port = parse_connect(header)
            phase = "socks_connect"
            upstream_reader, upstream_writer = await self._open_target(host, port)
            phase = "client_response"
            response_started = True
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await asyncio.wait_for(writer.drain(), timeout=CONNECT_TIMEOUT)
            connected = True
            phase = "relay"
            pumps = [asyncio.create_task(self._relay(reader, upstream_writer, "client_to_proxy")),
                     asyncio.create_task(self._relay(upstream_reader, writer, "proxy_to_client"))]
            await asyncio.gather(*pumps)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._record_error(exc, connection_id=connection_id, host=host, port=port,
                               phase=phase, started=started, connected=connected)
            if not response_started:
                try:
                    client_rejection = isinstance(exc, ProxyBridgeError) and exc.code == "proxy_connect_invalid"
                    status = b"400 Bad Request" if client_rejection else b"502 Bad Gateway"
                    writer.write(b"HTTP/1.1 " + status + b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                    await asyncio.wait_for(writer.drain(), timeout=CONNECT_TIMEOUT)
                except (OSError, asyncio.TimeoutError):
                    pass
        finally:
            for pump in pumps:
                if not pump.done():
                    pump.cancel()
            if pumps:
                await asyncio.gather(*pumps, return_exceptions=True)
            if upstream_writer is not None:
                await self._close_writer(upstream_writer)
            await self._close_writer(writer)
            self._tasks.discard(task)
