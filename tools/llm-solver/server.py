"""Passive token service with a locally verified Session Chromium identity.

Deploy this file together with its sibling proxy_bridge.py. The flat identity
wire format mirrors core's browser identity helpers without requiring gss_core.
GSS_CHROME_PATHS is a JSON object mapping Chromium major versions to absolute
executables; GSS_CHROME_PATH is considered only when no explicit entry exists.
GET /capabilities and POST /preflight perform local --version probes only.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from functools import lru_cache
import importlib.util
import json
import math
import os
import re
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

PORT = int(os.environ.get("GSS_LLM_SOLVER_PORT", "8197"))
BIND = os.environ.get("GSS_LLM_SOLVER_BIND", "0.0.0.0")
CHROME = os.environ.get("GSS_CHROME_PATH", "/usr/bin/google-chrome")
SCHEMA_VERSION = 1
PROBE_CACHE_SECONDS = 30
PROBE_TIMEOUT_SECONDS = 5
MAX_BODY_BYTES = 1024 * 1024
LOCK = threading.Lock()
_PROBE_LOCK = threading.Lock()
_PROBE_CACHE: Dict[tuple, tuple] = {}

HINT_NAMES = {
    "sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform",
    "sec-ch-ua-platform-version", "sec-ch-ua-arch", "sec-ch-ua-bitness",
    "sec-ch-ua-full-version", "sec-ch-ua-full-version-list", "sec-ch-ua-model",
}
IDENTITY_FIELDS = (
    "ua", "platform", "locale", "languages", "accept_language", "timezone",
    "screen_w", "screen_h", "viewport_w", "viewport_h", "dpr", "cores",
    "memory", "avail_h", "avail_w", "max_touch_points", "color_depth", "pixel_depth", "client_hints",
)
LIMITATIONS = [
    "The executable and launched browser match the Session Chromium major; patch/build equality is not required.",
    "Browser platform and identity fields are emulated; the host OS, GPU and rendering stack remain native.",
    "Opaque canvas, audio and GPU hashes do not reproduce their original rendering or hardware.",
    "Omitted identity fields retain browser/context defaults; worker-only navigator fields are not emulated.",
    "Hardware concurrency uses CDP when supported and a context init script for page/frame values.",
]
PAGE = """<!doctype html><html><head><meta charset="utf-8"></head>
<body style="margin:0;padding:20px;background:#fff"><div id="hc"></div></body></html>"""


class SolverError(Exception):
    """An HTTP-safe error containing no request, proxy, or browser output text."""

    def __init__(self, code: str, message: str, status: int = 400, **details: Any):
        super().__init__(message)
        self.code = code
        self.status = status
        self.message = message
        self.details = details

    def payload(self) -> Dict[str, Any]:
        result = {"ok": False, "error": self.code, "message": self.message}
        if self.details:
            result["details"] = self.details
        return result


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def _clean_string(value: Any, maximum: int = 4096) -> bool:
    return (isinstance(value, str) and bool(value.strip()) and len(value) <= maximum
            and not any(ord(char) < 32 or ord(char) == 127 for char in value))


def browser_transport(identity: Dict[str, Any]) -> Dict[str, Any]:
    """The solver's self-contained Chromium family/major wire contract."""
    ua = identity.get("ua")
    if not _clean_string(ua):
        raise SolverError("missing_browser_identity", "A recorded Session user agent is required.",
                          field="ua")
    if re.search(r"(?:Firefox|FxiOS|CriOS|EdgA?|EdgiOS|OPR|Opera)/", ua):
        raise SolverError("unsupported_browser_family", "This solver supports Chrome and Chromium identities.", 409)
    version = re.search(r"(?:Chrome|Chromium)/(\d+(?:\.\d+){0,3})(?:\s|$)", ua)
    if not version or int(version.group(1).split(".")[0]) < 1:
        raise SolverError("unsupported_browser_family", "A Chrome or Chromium version is required.", 409)
    major = int(version.group(1).split(".")[0])
    return {"family": "chromium", "major": major}


def _brand_list(value: str, field: str) -> list:
    items = re.findall(r'"([^"\r\n]+)"\s*;\s*v="([\d.]+)"', value)
    remaining = re.sub(r'"([^"\r\n]+)"\s*;\s*v="([\d.]+)"', "", value)
    if not items or remaining.strip(" ,\t"):
        raise SolverError("invalid_browser_identity", "Client Hint brands must use structured brand/version values.",
                          field=field)
    if any(not re.fullmatch(r"\d+(?:\.\d+){0,3}", version) for _, version in items):
        raise SolverError("invalid_browser_identity", "A Client Hint version is malformed.", field=field)
    return [{"brand": brand, "version": version} for brand, version in items]


def validate_identity(identity: Any) -> Dict[str, Any]:
    if not isinstance(identity, dict):
        raise SolverError("missing_browser_identity", "A Session browser identity object is required.")
    transport = browser_transport(identity)
    for field in ("platform", "locale", "timezone", "accept_language"):
        if field in identity and not _clean_string(identity[field]):
            raise SolverError("invalid_browser_identity", "A supplied identity string is empty or malformed.", field=field)
    if "timezone" in identity:
        try:
            ZoneInfo(identity["timezone"])
        except (ZoneInfoNotFoundError, ValueError):
            raise SolverError("invalid_browser_identity", "The supplied timezone is unavailable.", field="timezone") from None
    if "languages" in identity:
        languages = identity["languages"]
        if (not isinstance(languages, list) or not languages
                or any(not _clean_string(item, 128) or ";" in item or "," in item for item in languages)):
            raise SolverError("invalid_browser_identity", "languages must be a nonempty list of language tags without quality weights.",
                              field="languages")
    ranges = {"screen_w": (1, 20000), "screen_h": (1, 20000), "viewport_w": (1, 20000),
              "viewport_h": (1, 20000), "avail_h": (1, 20000), "avail_w": (1, 20000),
              "cores": (1, 512), "max_touch_points": (0, 256), "color_depth": (1, 64),
              "pixel_depth": (1, 64), "memory": (0.1, 1024), "dpr": (0.1, 10)}
    for field, (low, high) in ranges.items():
        if field not in identity:
            continue
        value = identity[field]
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not low <= value <= high or not math.isfinite(value)
                or (field not in {"memory", "dpr"} and int(value) != value)):
            raise SolverError("invalid_browser_identity", "A supplied identity number is outside its supported range.",
                              field=field)
    for field, screen in (("avail_h", "screen_h"), ("avail_w", "screen_w")):
        if identity.get(field, 0) > identity.get(screen, 20000):
            raise SolverError("invalid_browser_identity", "Available screen dimensions exceed screen dimensions.", field=field)
    hints = identity.get("client_hints", {})
    if not isinstance(hints, dict):
        raise SolverError("invalid_browser_identity", "client_hints must be an object.", field="client_hints")
    for name, value in hints.items():
        if name not in HINT_NAMES or not isinstance(value, str) or len(value) > 4096 or any(
                ord(char) < 32 or ord(char) == 127 for char in value):
            raise SolverError("invalid_browser_identity", "A Client Hint name or value is unsupported.", field="client_hints")
    if "sec-ch-ua-mobile" in hints and hints["sec-ch-ua-mobile"] not in {"?0", "?1"}:
        raise SolverError("invalid_browser_identity", "The mobile Client Hint must be a structured boolean.", field="client_hints")
    for name in ("sec-ch-ua", "sec-ch-ua-full-version-list"):
        if name not in hints:
            continue
        for item in _brand_list(hints[name], name):
            if item["brand"].lower() in {"chromium", "google chrome", "chrome"}:
                actual = int(item["version"].split(".")[0])
                if actual != transport["major"]:
                    raise SolverError("browser_identity_mismatch", "Client Hints and the Session user agent have different Chromium majors.",
                                      409, expected_major=transport["major"], actual_major=actual)
    if "sec-ch-ua-full-version" in hints:
        version = hints["sec-ch-ua-full-version"].strip('"')
        if not re.fullmatch(r"\d+(?:\.\d+){0,3}", version):
            raise SolverError("invalid_browser_identity", "The full-version Client Hint is malformed.", field="client_hints")
        if int(version.split(".")[0]) != transport["major"]:
            raise SolverError("browser_identity_mismatch", "The full-version Client Hint differs from the Session Chromium major.",
                              409, expected_major=transport["major"], actual_major=int(version.split(".")[0]))
    return transport


def proxy_cfg(url: str) -> Optional[Dict[str, str]]:
    if url in (None, ""):
        return None
    if not isinstance(url, str) or not _clean_string(url):
        raise SolverError("invalid_proxy", "The proxy must be an absolute proxy URL.")
    try:
        parsed = urlsplit(url)
        hostname, port = parsed.hostname, parsed.port
    except ValueError:
        raise SolverError("invalid_proxy", "The proxy host or port is malformed.") from None
    if parsed.scheme not in {"http", "https", "socks4", "socks5", "socks5h"}:
        raise SolverError("unsupported_proxy_scheme", "The proxy scheme is unsupported.", 409)
    if (not hostname or any(char.isspace() for char in hostname)
            or parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
        raise SolverError("invalid_proxy", "The proxy must contain a host and no path, query, or fragment.")
    if parsed.scheme == "socks4" and (parsed.username is not None or parsed.password is not None):
        raise SolverError("unsupported_proxy_auth", "Authenticated SOCKS4 is unsupported by this solver.", 409,
                          capability="authenticated_socks4", supported=False)
    # Chromium SOCKS5 already resolves target hostnames at the proxy.
    scheme = "socks5" if parsed.scheme == "socks5h" else parsed.scheme
    if port == 0:
        raise SolverError("invalid_proxy", "The proxy port must be positive.")
    port = port or {"http": 80, "https": 443, "socks4": 1080, "socks5": 1080}[scheme]
    hostname = f"[{hostname}]" if ":" in hostname else hostname
    config = {"server": f"{scheme}://{hostname}:{port}"}
    if parsed.username is not None:
        try:
            config.update(username=unquote(parsed.username, errors="strict"),
                          password=unquote(parsed.password or "", errors="strict"))
        except UnicodeError:
            raise SolverError("invalid_proxy", "The proxy authentication text is malformed.") from None
    return config


@lru_cache(maxsize=1)
def _proxy_bridge_module():
    """Load the explicitly deployed sibling without modifying sys.path."""
    spec = importlib.util.spec_from_file_location("gss_solver_proxy_bridge", Path(__file__).with_name("proxy_bridge.py"))
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except (OSError, ImportError):
        raise SolverError("proxy_bridge_unavailable", "The solver proxy bridge component is unavailable.", 503) from None
    return module


def _bridge_config(proxy: Dict[str, str]) -> Dict[str, Any]:
    parsed = urlsplit(proxy["server"])
    config = {"host": parsed.hostname, "port": parsed.port,
              "username": proxy["username"], "password": proxy["password"]}
    module = _proxy_bridge_module()
    try:
        return module.validate_config(config)
    except module.ProxyBridgeError as exc:
        raise SolverError(exc.code, exc.message) from None


class _BridgeGuard:
    """Only proxy-wide authentication/protocol faults abort the solver."""

    def __init__(self, bridge):
        self.bridge = bridge

    def __call__(self):
        if self.bridge.failure:
            failure = self.bridge.failure
            raise SolverError(failure.code, failure.message, 502,
                              proxy_diagnostics=self.bridge.summary())

    def begin_shutdown(self):
        self.bridge.begin_shutdown()


@asynccontextmanager
async def bound_proxy(prepared: Dict[str, Any]):
    """Start a loopback listener only for this solve and release it on every exit."""
    if prepared["proxy_mode"] != "local_http_to_socks5":
        yield prepared["proxy"], lambda: None
        return
    module = _proxy_bridge_module()
    bridge = module.Socks5Bridge(
        _bridge_config(prepared["proxy"]),
        on_diagnostic=lambda event: log(json.dumps(event, separators=(",", ":"), sort_keys=True)),
    )
    check = _BridgeGuard(bridge)

    try:
        try:
            await bridge.start()
        except OSError:
            raise SolverError("proxy_bridge_unavailable", "The loopback proxy bridge did not start.", 503) from None
        try:
            yield {"server": bridge.url}, check
        except Exception as exc:
            check()  # Fatal proxy faults retain their original fail-fast behavior.
            diagnostics = bridge.summary()
            if isinstance(exc, SolverError):
                exc.details.setdefault("proxy_diagnostics", diagnostics)
            log(json.dumps({"event": "solver_proxy_context", "error_type": type(exc).__name__,
                            "code": exc.code if isinstance(exc, SolverError) else "browser_execution_failed",
                            "proxy_diagnostics": diagnostics}, separators=(",", ":"), sort_keys=True))
            raise
    finally:
        primary_failure = sys.exc_info()[0] is not None
        try:
            await bridge.close()
        except Exception as exc:
            log(json.dumps({"event": "solver_cleanup_error", "component": "proxy_bridge",
                            "error_type": type(exc).__name__}, separators=(",", ":"), sort_keys=True))
            if not primary_failure:
                raise


def browser_registry() -> Dict[int, str]:
    try:
        raw = json.loads(os.environ.get("GSS_CHROME_PATHS", "{}"))
    except (TypeError, ValueError):
        raise SolverError("browser_registry_invalid", "GSS_CHROME_PATHS must be a JSON object of major versions and absolute executable paths.", 503) from None
    if not isinstance(raw, dict):
        raise SolverError("browser_registry_invalid", "GSS_CHROME_PATHS must be a JSON object.", 503)
    result = {}
    for major, path in raw.items():
        if (not re.fullmatch(r"[1-9]\d*", major) or not isinstance(path, str)
                or not os.path.isabs(path) or "\x00" in path):
            raise SolverError("browser_registry_invalid", "Registry entries require a positive major and an absolute executable path.", 503)
        result[int(major)] = path
    return result


def probe_browser(path: str) -> Dict[str, Any]:
    """Probe only a configured local executable; cache successful stat identities."""
    if not isinstance(path, str) or not os.path.isabs(path):
        raise SolverError("browser_registry_invalid", "The default browser executable path must be absolute.", 503)
    try:
        info = os.stat(path)
        if not stat.S_ISREG(info.st_mode) or not os.access(path, os.X_OK):
            raise OSError("not executable")
    except (OSError, ValueError):
        raise SolverError("browser_binary_unavailable", "The configured browser executable is unavailable.", 503) from None
    key = (path, os.path.realpath(path), info.st_dev, info.st_ino, info.st_size,
           info.st_mtime_ns, info.st_ctime_ns, info.st_mode)
    with _PROBE_LOCK:
        cached = _PROBE_CACHE.get(key)
        if cached and time.monotonic() - cached[0] < PROBE_CACHE_SECONDS:
            return dict(cached[1])
        try:
            result = subprocess.run([path, "--version"], capture_output=True, text=True,
                                    timeout=PROBE_TIMEOUT_SECONDS, check=False)
        except (OSError, subprocess.SubprocessError, UnicodeError):
            raise SolverError("browser_probe_failed", "The configured browser version probe failed.", 503) from None
        if result.returncode:
            raise SolverError("browser_probe_failed", "The configured browser version probe exited unsuccessfully.", 503)
        version = re.search(r"^(?:Google Chrome(?: for Testing)?|Chromium|Chrome|HeadlessChrome)[ /]"
                            r"(\d+(?:\.\d+){1,3})(?:\s|$)",
                            result.stdout.strip() + "\n" + result.stderr.strip(), re.MULTILINE)
        if not version:
            raise SolverError("browser_version_unknown", "The executable did not report a supported Chromium version.", 503)
        value = {"family": "chromium", "major": int(version.group(1).split(".")[0]), "version": version.group(1)}
        if len(_PROBE_CACHE) >= 128:
            _PROBE_CACHE.clear()
        _PROBE_CACHE[key] = (time.monotonic(), value)
        return dict(value)


def select_browser(transport: Dict[str, Any]) -> Dict[str, Any]:
    registry = browser_registry()
    major = transport["major"]
    source = "registry" if major in registry else "default"
    path = registry.get(major, os.environ.get("GSS_CHROME_PATH", CHROME))
    browser = probe_browser(path)
    if browser["major"] != major:
        raise SolverError("browser_version_mismatch", "The configured executable does not match the Session Chromium major.", 409,
                          expected_major=major, actual_major=browser["major"], source=source)
    return {**browser, "source": source, "executable_path": path}


def _public_browser(browser: Dict[str, Any]) -> Dict[str, Any]:
    return {key: browser[key] for key in ("family", "major", "version", "source")}


def prepare_request(identity: Any, proxy: str = "") -> Dict[str, Any]:
    transport = validate_identity(identity)
    config = proxy_cfg(proxy)
    mode = "proxy" if config else "direct"
    if config and config["server"].startswith("socks5://") and "username" in config:
        _bridge_config(config)  # Configuration validation only: no sockets or listener.
        mode = "local_http_to_socks5"
    browser = select_browser(transport)
    return {"browser": browser, "proxy": config, "proxy_mode": mode}


def preflight(identity: Any, proxy: str = "") -> Dict[str, Any]:
    prepared = prepare_request(identity, proxy)
    return {"ok": True, "schema_version": SCHEMA_VERSION, "browser": _public_browser(prepared["browser"]),
            "identity_fields": [field for field in IDENTITY_FIELDS if field in identity],
            "proxy": {"mode": prepared["proxy_mode"],
                      "authenticated_socks": prepared["proxy_mode"] == "local_http_to_socks5"},
            "limitations": list(LIMITATIONS)}


def capabilities() -> Dict[str, Any]:
    registry = browser_registry()
    candidates = [(major, path, "registry") for major, path in sorted(registry.items())]
    candidates.append((None, os.environ.get("GSS_CHROME_PATH", CHROME), "default"))
    browsers = []
    for major, path, source in candidates:
        item = {"configured_major": major, "source": source, "usable": False}
        try:
            actual = probe_browser(path)
            item.update(actual)
            item["usable"] = major is None or actual["major"] == major
            if not item["usable"]:
                item["error"] = "browser_version_mismatch"
        except SolverError as exc:
            item["error"] = exc.code
        browsers.append(item)
    return {"ok": True, "schema_version": SCHEMA_VERSION, "mode": "passive", "browser_family": "chromium",
            "browsers": browsers, "required_identity_fields": ["ua"], "identity_fields": list(IDENTITY_FIELDS),
            "preflight_endpoint": "/preflight", "proxy": {"schemes": ["http", "https", "socks4", "socks5", "socks5h"],
            "aliases": {"socks5h": "socks5"}, "authenticated_socks": True, "authenticated_socks4": False,
            "authenticated_socks_schemes": ["socks5", "socks5h"], "authenticated_socks_mode": "local_http_to_socks5"},
            "limitations": list(LIMITATIONS)}



#: Team 专用画像：真实 Windows 桌面 Chrome，与本机可执行文件同版本。
TEAM_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36")


def team_browser_context_options(identity: Dict[str, Any]) -> Dict[str, Any]:
    """Separate Team profile: Windows UA, desktop screen, exit-country timezone.

    Plus keeps browser_context_options(); this never leaks into Plus runs.
    """
    options = browser_context_options(identity)
    options["user_agent"] = TEAM_UA
    width = int(identity.get("screen_w") or 1920)
    height = int(identity.get("screen_h") or 1080)
    if width < 1280 or height < 800:
        width, height = 1920, 1080
    options["viewport"] = {"width": width, "height": height}
    options["screen"] = {"width": width, "height": height}
    options["device_scale_factor"] = float(identity.get("dpr") or 1)
    if identity.get("timezone"):
        options["timezone_id"] = identity["timezone"]
    return options

def browser_context_options(identity: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Keep supplied Session context options, including partial screen/viewport data."""
    identity = identity or {}
    options: Dict[str, Any] = {"viewport": {"width": 1280, "height": 900}}
    for source, target in (("ua", "user_agent"), ("locale", "locale"), ("timezone", "timezone_id")):
        if identity.get(source):
            options[target] = identity[source]
    if "screen_w" in identity or "screen_h" in identity:
        width, height = int(identity.get("screen_w", 1280)), int(identity.get("screen_h", 900))
        options["screen"] = {"width": width, "height": height}
        options["viewport"] = {"width": min(width, 1280), "height": min(height, 900)}
    for field, dimension in (("viewport_w", "width"), ("viewport_h", "height")):
        if field in identity:
            options["viewport"][dimension] = int(identity[field])
    if "dpr" in identity:
        options["device_scale_factor"] = identity["dpr"]
    headers = {key: value for key, value in (identity.get("client_hints") or {}).items() if key in HINT_NAMES}
    language = _accept_language(identity)
    if language:
        headers["Accept-Language"] = language
    if headers:
        options["extra_http_headers"] = headers
    return options


def _accept_language(identity: Dict[str, Any]) -> str:
    if identity.get("accept_language"):
        return identity["accept_language"]
    if identity.get("languages"):
        return ",".join(identity["languages"])
    return identity.get("locale", "")


def browser_metadata(identity: Dict[str, Any]) -> Dict[str, Any]:
    """CDP UA metadata reconstructed only from the UA and supplied Client Hints."""
    hints = identity.get("client_hints") or {}
    version = re.search(r"(?:Chrome|Chromium)/([\d.]+)", identity.get("ua", ""))
    build = version.group(1) if version else ""
    ua = identity.get("ua", "")
    platform = next((value for token, value in (("Android", "Android"), ("Windows", "Windows"),
                    ("CrOS", "Chrome OS"), ("Macintosh", "macOS"), ("Linux", "Linux")) if token in ua), "")
    metadata: Dict[str, Any] = {
        "platform": str(hints.get("sec-ch-ua-platform", platform)).strip('"'),
        "platformVersion": str(hints.get("sec-ch-ua-platform-version", "")).strip('"'),
        "architecture": str(hints.get("sec-ch-ua-arch", "")).strip('"'),
        "model": str(hints.get("sec-ch-ua-model", "")).strip('"'),
        "mobile": hints.get("sec-ch-ua-mobile", "?1" if "Mobile" in ua else "?0") == "?1",
    }
    brands = [{"brand": "Chromium", "version": build.split(".")[0]}]
    if "Chrome/" in ua:
        brands.append({"brand": "Google Chrome", "version": build.split(".")[0]})
    metadata["brands"] = _brand_list(hints["sec-ch-ua"], "sec-ch-ua") if "sec-ch-ua" in hints else brands
    if "sec-ch-ua-full-version-list" in hints:
        metadata["fullVersionList"] = _brand_list(hints["sec-ch-ua-full-version-list"], "sec-ch-ua-full-version-list")
    else:
        metadata["fullVersionList"] = [{"brand": item["brand"], "version": build
            if item["brand"].lower() in {"chromium", "google chrome", "chrome"} else item["version"]}
            for item in metadata["brands"]]
    metadata["fullVersion"] = hints.get("sec-ch-ua-full-version", build).strip('"')
    if "sec-ch-ua-bitness" in hints:
        metadata["bitness"] = hints["sec-ch-ua-bitness"].strip('"')
    return metadata


def identity_init_script(identity: Dict[str, Any]) -> str:
    navigator = {}
    for source, target in (("ua", "userAgent"), ("platform", "platform"), ("locale", "language"),
                           ("languages", "languages"), ("cores", "hardwareConcurrency"), ("memory", "deviceMemory"),
                           ("max_touch_points", "maxTouchPoints")):
        if source in identity:
            navigator[target] = identity[source]
    if "language" not in navigator and identity.get("languages"):
        navigator["language"] = identity["languages"][0]
    screen = {target: identity[source] for source, target in (("avail_h", "availHeight"), ("avail_w", "availWidth"),
              ("color_depth", "colorDepth"), ("pixel_depth", "pixelDepth")) if source in identity}
    payload = {"navigator": navigator, "screen": screen}
    return """(() => {
      const identity = %s;
      for (const [prototype, fields] of [[Navigator.prototype, identity.navigator], [Screen.prototype, identity.screen]]) {
        for (const [name, raw] of Object.entries(fields)) {
          const value = Array.isArray(raw) ? Object.freeze(raw.slice()) : raw;
          Object.defineProperty(prototype, name, {configurable: true, get: () => value});
        }
      }
    })();""" % json.dumps(payload, ensure_ascii=True, allow_nan=False)


async def apply_browser_identity(context, page, identity: Optional[Dict[str, Any]] = None) -> None:
    """Apply per-page CDP identity; context init scripts cover new frames/pages."""
    identity = identity or {}
    if not identity.get("ua"):
        return
    session = await context.new_cdp_session(page)
    if "cores" in identity:
        try:
            await session.send("Emulation.setHardwareConcurrencyOverride", {"hardwareConcurrency": int(identity["cores"])})
        except Exception as exc:
            # Older Chromium versions lack this command; the context script still
            # applies the supplied page/frame value. Other protocol errors fail.
            if not any(marker in str(exc).lower() for marker in ("wasn't found", "method not found", "-32601")):
                raise
    params: Dict[str, Any] = {"userAgent": identity["ua"], "userAgentMetadata": browser_metadata(identity)}
    if identity.get("platform"):
        params["platform"] = identity["platform"]
    language = _accept_language(identity)
    if language:
        params["acceptLanguage"] = language
    await session.send("Network.setUserAgentOverride", params)


class IdentityBinding:
    """Initialize each page before its requests can leave the browser context."""

    def __init__(self, context, identity: Dict[str, Any]):
        self.context = context
        self.identity = identity
        self.tasks = {}
        self.failure: Optional[SolverError] = None

    def _page_created(self, page) -> None:
        if page not in self.tasks:
            task = asyncio.create_task(apply_browser_identity(self.context, page, self.identity))
            self.tasks[page] = task
            task.add_done_callback(self._finished)

    def _finished(self, task) -> None:
        if not task.cancelled() and task.exception() is not None:
            self.failure = SolverError("identity_apply_failed", "The browser rejected Session identity settings.", 503)

    async def ensure(self, page) -> None:
        self._page_created(page)
        try:
            await self.tasks[page]
        except Exception:
            self.failure = SolverError("identity_apply_failed", "The browser rejected Session identity settings.", 503)
        self.check()

    def check(self) -> None:
        if self.failure:
            raise self.failure

    async def _route(self, route) -> None:
        try:
            self.check()
            try:
                page = route.request.frame.page
            except Exception:
                if getattr(route.request, "service_worker", None) is None:
                    raise  # Unbound navigation must not leave before page identity exists.
                page = None  # Worker navigator emulation is listed as a limitation.
            if page is not None:
                await self.ensure(page)
            await route.continue_()
        except Exception:
            self.failure = SolverError("identity_apply_failed", "The browser rejected Session identity settings.", 503)
            await route.abort("blockedbyclient")

    async def install(self) -> None:
        await self.context.add_init_script(script=identity_init_script(self.identity))
        self.context.on("page", self._page_created)
        await self.context.route("**/*", self._route)
        for page in self.context.pages:
            await self.ensure(page)

    async def close(self) -> None:
        for task in self.tasks.values():
            if not task.done():
                task.cancel()
        if self.tasks:
            await asyncio.gather(*self.tasks.values(), return_exceptions=True)


def verify_launched_browser(browser, selected: Dict[str, Any]) -> str:
    version = re.fullmatch(r"(?:Chrome/|Chromium/)?(\d+(?:\.\d+){1,3})", str(browser.version))
    if not version:
        raise SolverError("browser_version_unknown", "The launched browser did not report a Chromium version.", 503)
    actual = int(version.group(1).split(".")[0])
    if actual != selected["major"]:
        raise SolverError("browser_version_mismatch", "The launched browser differs from the Session Chromium major.", 409,
                          expected_major=selected["major"], actual_major=actual, stage="launch")
    return version.group(1)


async def solve_passive(sitekey: str, rqdata: str, proxy: str, host: str,
                        identity: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Run passive verification after local identity, executable, and proxy checks."""
    prepared = prepare_request(identity, proxy)
    from playwright.async_api import async_playwright

    selected = prepared["browser"]
    async with bound_proxy(prepared) as (launch_proxy, check_proxy), async_playwright() as p:
        team_profile = bool((identity or {}).get("team")) or os.environ.get(
            "GSS_TEAM_BROWSER_PROFILE", "").strip() in {"1", "true"}
        # Plus keeps the original flags byte-for-byte; only Team gets a desktop window
        # and a real GPU path (SwiftShader software rendering is a headless tell).
        launch_args = ["--no-sandbox", "--disable-dev-shm-usage",
                       "--window-size=1920,1080" if team_profile else "--window-size=1280,900"]
        if team_profile:
            launch_args += ["--use-gl=angle", "--use-angle=default", "--ignore-gpu-blocklist"]
        browser = await p.chromium.launch(
            executable_path=selected["executable_path"], headless=False, proxy=launch_proxy,
            args=launch_args,
        )
        binding = None

        def check_state():
            check_proxy()
            if binding:
                binding.check()

        try:
            selected = {**selected, "version": verify_launched_browser(browser, selected)}
            check_proxy()
            team_profile = bool(identity.get("team")) or os.environ.get("GSS_TEAM_BROWSER_PROFILE", "").strip() in {"1", "true"}
            options = team_browser_context_options(identity) if team_profile else browser_context_options(identity)
            ctx = await browser.new_context(proxy=launch_proxy, **options)
            if team_profile:
                await ctx.add_init_script("Object.defineProperty(navigator,'platform',{get:()=>'Win32'});")
            binding = IdentityBinding(ctx, identity)
            await binding.install()
            page = await ctx.new_page()
            await binding.ensure(page)
            for attempt in range(3):
                try:
                    await page.goto("https://example.com", wait_until="domcontentloaded", timeout=45000)
                    check_state()
                    await page.set_content(PAGE, wait_until="load")
                    break
                except Exception:
                    check_state()
                    log(f"page_load_failed attempt={attempt + 1}")
                    if attempt == 2:
                        raise SolverError("page_load_failed", "The browser page did not load.", 502) from None
                    await page.wait_for_timeout(2500)
            await page.add_script_tag(url="https://js.hcaptcha.com/1/api.js?render=explicit&enterprise=1")
            for _ in range(120):
                check_state()
                try:
                    if await page.evaluate("typeof window.hcaptcha !== 'undefined'"):
                        break
                except Exception:
                    pass
                await page.wait_for_timeout(200)
            else:
                raise SolverError("api_js_not_loaded", "The passive verification API did not load.", 502)
            widget = await page.evaluate(
                """([sk, rq, hst]) => {
                     window.__token = '';
                     window.__err = '';
                     return hcaptcha.render('hc', {
                       sitekey: sk, size: 'invisible', host: hst || 'b.stripecdn.com',
                       rqdata: rq || undefined,
                       callback: (t) => { window.__token = t || ''; },
                       'error-callback': (e) => { window.__err = String(e || 'error'); },
                     });
                   }""", [sitekey, rqdata, host])
            try:
                await page.evaluate("(id) => hcaptcha.execute(id)", widget)
            except Exception:
                check_state()
                log("passive_execute_failed")
            for _ in range(120):
                check_state()
                token = await page.evaluate("window.__token || ''")
                if token:
                    log(f"passive_token length={len(token)}")
                    return {"token": token, "mode": "passive", "browser": _public_browser(selected)}
                if await page.evaluate("window.__err || ''"):
                    raise SolverError("hcaptcha_error", "The passive verification API returned an error.", 502)
                await page.wait_for_timeout(500)
            raise SolverError("passive_timeout", "Passive verification timed out without a token.", 504)
        finally:
            primary_failure = sys.exc_info()[0] is not None
            begin_shutdown = getattr(check_proxy, "begin_shutdown", None)
            if begin_shutdown:
                begin_shutdown()
            cleanup_error = None
            for component, resource in (("identity_binding", binding), ("browser", browser)):
                if resource is None:
                    continue
                try:
                    await resource.close()
                except Exception as exc:
                    log(json.dumps({"event": "solver_cleanup_error", "component": component,
                                    "error_type": type(exc).__name__}, separators=(",", ":"), sort_keys=True))
                    if cleanup_error is None:
                        cleanup_error = exc
            if cleanup_error is not None and not primary_failure:
                raise cleanup_error


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # BaseHTTPRequestHandler's default format includes request URLs.
        log(f"http method={self.command}")

    def _send(self, code: int, payload: Dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            return self._send(200, {"ok": True, "mode": "passive"})
        if self.path == "/capabilities":
            if not self._allowed():
                return self._send(403, {"error": "forbidden"})
            try:
                return self._send(200, capabilities())
            except SolverError as exc:
                return self._send(exc.status, exc.payload())
        self._send(404, {"error": "not_found"})

    def _allowed(self) -> bool:
        ip = str(self.client_address[0] or "")
        return ip.startswith(("127.", "10.", "172.", "192.168.", "::1"))

    def do_POST(self):
        if not self._allowed():
            return self._send(403, {"error": "forbidden"})
        if self.path not in {"/solve", "/preflight"}:
            return self._send(404, {"error": "not_found"})
        try:
            size = int(self.headers.get("Content-Length") or 0)
            if not 0 <= size <= MAX_BODY_BYTES:
                self.close_connection = True
                return self._send(413, {"ok": False, "error": "body_too_large"})
            body = json.loads(self.rfile.read(size) or b"{}")
            if not isinstance(body, dict):
                raise ValueError("object required")
        except (ValueError, UnicodeError):
            return self._send(400, {"ok": False, "error": "bad_json"})
        proxy = body.get("proxy", "")
        try:
            if self.path == "/preflight":
                return self._send(200, preflight(body, proxy))
            if not _clean_string(body.get("sitekey")):
                raise SolverError("need_sitekey", "A site key is required.")
            # Validate before queueing; solve_passive repeats it immediately before launch.
            prepare_request(body, proxy)
        except SolverError as exc:
            return self._send(exc.status, exc.payload())
        if not LOCK.acquire(timeout=240):
            return self._send(429, {"ok": False, "error": "busy"})
        try:
            out = asyncio.run(solve_passive(body["sitekey"], str(body.get("rqdata") or ""), proxy,
                                          str(body.get("host") or "b.stripecdn.com"), identity=body))
            if not isinstance(out, dict) or not out.get("token"):
                raise SolverError("missing_token", "The solver finished without a verification token.", 502)
            status = 200
        except SolverError as exc:
            log(json.dumps({"event": "solver_error", "code": exc.code, "http_status": exc.status},
                           separators=(",", ":"), sort_keys=True))
            status, out = exc.status, exc.payload()
        except Exception as exc:
            log(f"solver_failed type={type(exc).__name__}")
            status = 502
            out = {"ok": False, "error": "browser_execution_failed", "message": "The browser operation failed."}
        finally:
            LOCK.release()
        return self._send(status, out)


def main() -> None:
    log(f"passive hCaptcha solver listening on {BIND}:{PORT}")
    ThreadingHTTPServer((BIND, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
