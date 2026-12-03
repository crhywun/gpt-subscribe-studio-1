"""Identity-bound curl_cffi transport for Sentinel direct and proxy requests.

两种运行模式（协议完全一致：stdin 读 JSON → stdout 写 JSON）：
  · 一次性（默认）：每次请求冷启动一个进程（历史行为）。
  · 常驻（SENTINEL_CURL_DAEMON_SOCKET=/path/a.sock[,/path/b.sock]）：
    进程复用，省掉每次 ~32MB 的内存与 curl_cffi 导入开销。
    单进程串行处理请求，可起多个实例、由调用方轮询。
"""
from __future__ import annotations

import json
import os
import re
import sys

from curl_cffi import Curl, CurlOpt, requests


class TransportIdentityError(ValueError):
    """The request has no usable, explicitly bound TLS identity."""


def validated_target(payload: dict) -> str:
    target = payload.get("impersonate")
    if not isinstance(target, str) or not target:
        raise TransportIdentityError("Sentinel TLS transport is missing")
    if not re.fullmatch(r"(?:chrome\d{1,3}a?|firefox\d{1,3})", target):
        raise TransportIdentityError("Sentinel TLS transport requires an exact browser version")
    # 支付测试放行：宽松模式跳过 transport 字段一致性检查（Python 侧不 import 上层模块）。
    permissive = os.environ.get("GSS_BROWSER_IDENTITY_MODE", "").strip().lower() in {"permissive", "test"}
    transport = payload.get("transport")
    if transport is not None and (not isinstance(transport, dict)
                                  or transport.get("impersonate") != target):
        if not permissive:
            raise TransportIdentityError("Sentinel TLS transport conflicts with the session identity")
    curl = Curl()
    try:
        # This only configures the native handle; it performs no network I/O.
        result = curl.impersonate(target, default_headers=False)
        if result != 0:
            if permissive:
                # 就近降级到运行库可用预设；与 browser_identity 的链表保持一致。
                chain = {"chrome158": "chrome157", "chrome157": "chrome156", "chrome156": "chrome155",
                         "chrome155": "chrome154", "chrome154": "chrome153", "chrome153": "chrome152",
                         "chrome152": "chrome151", "chrome151": "chrome150", "chrome150": "chrome146",
                         "chrome146": "chrome145", "chrome145": "chrome142", "chrome142": "chrome136",
                         "chrome136": "chrome133a"}
                fallback = None
                candidate = target
                for _ in range(32):
                    candidate = chain.get(candidate)
                    if candidate is None:
                        break
                    probe = Curl()
                    try:
                        if probe.impersonate(candidate, default_headers=False) == 0:
                            fallback = candidate
                            break
                    except Exception:
                        pass
                    finally:
                        probe.close()
                if fallback is None:
                    raise TransportIdentityError("Sentinel TLS transport is unsupported: " + str(payload.get("impersonate")))
                target = fallback
            else:
                raise TransportIdentityError("Sentinel TLS transport is unsupported: " + target)
    except TransportIdentityError:
        raise
    except Exception as exc:
        raise TransportIdentityError("Sentinel TLS transport is unsupported: " + target) from exc
    finally:
        curl.close()
    return target


def handle(payload: dict) -> dict:
    """Validate the native target before the first direct or proxy request."""
    target = validated_target(payload)
    if payload.get("validate_only") is True:
        return {"validated": True, "impersonate": target}
    headers = {str(k): str(v) for k, v in (payload.get("headers") or {}).items()}
    identity = payload.get("identity")
    if identity is not None:
        normalized = {}
        for name, value in headers.items():
            key = name.lower()
            if key in normalized and normalized[key] != value:
                raise TransportIdentityError("Sentinel has conflicting duplicate headers")
            normalized[key] = value
        if not isinstance(identity, dict) or not identity.get("ua") or normalized.get("user-agent") != identity["ua"]:
            raise TransportIdentityError("Sentinel User-Agent conflicts with the session identity")
        transport = payload.get("transport") or {}
        pattern = r"(?:Chrome|Chromium)/(\d+)" if transport.get("family") == "chromium" else r"Firefox/(\d+)"
        version = re.search(pattern, identity["ua"])
        prefix = "chrome" if transport.get("family") == "chromium" else "firefox"
        expected = ("chrome133a" if prefix == "chrome" and transport.get("major") == 133
                    else f"{prefix}{transport.get('major')}")
        if not version or int(version.group(1)) != transport.get("major") or target != expected:
            raise TransportIdentityError("Sentinel TLS transport conflicts with the browser version")
        if identity.get("accept_language") is not None and normalized.get("accept-language") != identity["accept_language"]:
            raise TransportIdentityError("Sentinel language conflicts with the session identity")
        hints = {str(key).lower(): str(value) for key, value in (identity.get("client_hints") or {}).items()}
        actual_hints = {key: value for key, value in normalized.items() if key.startswith("sec-ch-ua")}
        if actual_hints != hints:
            raise TransportIdentityError("Sentinel Client Hints conflict with the session identity")
    response = requests.request(
        method=str(payload.get("method") or "GET"),
        url=str(payload.get("url") or ""),
        headers=headers,
        data=payload.get("body") if payload.get("body") is not None else None,
        proxy=str(payload.get("proxy") or "") or None,
        timeout=float(payload.get("timeout") or 120),
        impersonate=target,
        default_headers=False,
        # Explicit empty PROXY disables ambient proxy variables for direct calls;
        # empty NOPROXY keeps an explicitly bound proxy from being bypassed.
        curl_options={CurlOpt.PROXY: str(payload.get("proxy") or ""), CurlOpt.NOPROXY: ""},
    )
    return {
        "status": int(response.status_code),
        "body": response.text,
        "impersonate": target,
    }


def error_result(exc: Exception) -> dict:
    return {"error": str(exc)[:300], "identity_error": isinstance(exc, TransportIdentityError)}


def main() -> None:
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        result = handle(payload)
    except Exception as exc:
        result = error_result(exc)
    sys.stdout.write(json.dumps(result, ensure_ascii=False))


def serve(socket_path: str) -> None:
    """常驻模式：串行处理连接，每个连接一问一答。"""
    import socket as _socket

    directory = os.path.dirname(socket_path)
    if directory:
        try:
            os.makedirs(directory, exist_ok=True)
        except Exception:
            pass
    try:
        if os.path.exists(socket_path):
            os.unlink(socket_path)
    except Exception:
        pass

    server = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
    server.bind(socket_path)
    try:
        os.chmod(socket_path, 0o660)
    except Exception:
        pass
    server.listen(64)
    sys.stderr.write("[sentinel_curl_daemon] listening %s pid=%d\n" % (socket_path, os.getpid()))
    sys.stderr.flush()

    while True:
        conn = None
        try:
            conn, _ = server.accept()
            buf = b""
            while True:
                piece = conn.recv(65536)
                if not piece:
                    break
                buf += piece
            try:
                result = handle(json.loads(buf.decode("utf-8")))
            except Exception as exc:                      # 单次失败只影响该请求
                result = error_result(exc)
            conn.sendall(json.dumps(result, ensure_ascii=False).encode("utf-8"))
        except Exception:
            pass
        finally:
            try:
                if conn is not None:
                    conn.close()
            except Exception:
                pass


if __name__ == "__main__":
    _sock = str(os.environ.get("SENTINEL_CURL_DAEMON_SOCKET") or "").split(",")[0].strip()
    _has_unix = hasattr(__import__("socket"), "AF_UNIX")
    if _sock and _has_unix:
        serve(_sock)
    else:
        main()
