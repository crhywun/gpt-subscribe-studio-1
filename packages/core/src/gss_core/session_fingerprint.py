"""Read browser metadata recorded with a session, without importing credentials."""
from __future__ import annotations

import json
from typing import Any


_HINT_NAMES = {
    "sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform",
    "sec-ch-ua-platform-version", "sec-ch-ua-arch", "sec-ch-ua-bitness",
    "sec-ch-ua-full-version", "sec-ch-ua-full-version-list", "sec-ch-ua-model",
}


def _mapping(value: Any) -> dict:
    if isinstance(value, str) and value.lstrip().startswith("{"):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _value(data: dict, *paths: str) -> Any:
    for path in paths:
        value: Any = data
        for part in path.split("."):
            value = value.get(part) if isinstance(value, dict) else None
        if value is not None and value != "":
            return value
    return None


def _headers(value: Any) -> dict[str, str]:
    if isinstance(value, list):
        value = {item.get("name"): item.get("value") for item in value if isinstance(item, dict)}
    if not isinstance(value, dict):
        return {}
    return {str(key).lower().replace("_", "-"): val.strip()
            for key, val in value.items()
            if isinstance(val, str) and val.strip() and "\r" not in val and "\n" not in val}


def normalize_fingerprint(data: Any) -> dict[str, Any]:
    """Accept exported navigator/screen fields, camelCase or snake_case aliases.

    Explicit fingerprint objects override root-level metadata. Only known browser
    fields and Client Hints are retained; auth/cookie headers stay with the session.
    """
    data = _mapping(data)
    # Native /api/auth/session exports record partial browser metadata here.
    # Root fields and explicit fingerprint objects take precedence over it.
    sources = [_mapping(data.get(name)) for name in ("statsig_context", "statsigContext")]
    sources.append(data)
    for name in ("browser_fingerprint", "browserFingerprint", "device_fingerprint",
                 "deviceFingerprint", "fingerprint"):
        nested = _mapping(data.get(name))
        if nested:
            sources.append(nested)
    result: dict[str, Any] = {}
    strings = {
        "device_id": ("device_id", "deviceId", "oai-did", "oai_did"),
        "ua": ("ua", "user_agent", "userAgent", "navigator.userAgent"),
        "platform": ("platform", "navigator.platform"),
        "platform_label": ("platform_label", "platformLabel"),
        "locale": ("locale", "language", "navigator.language"),
        "timezone": ("timezone", "timeZone", "timezone_id", "timezoneId",
                     "intl.timeZone", "resolvedOptions.timeZone"),
        "accept_language": ("accept_language", "acceptLanguage"),
        "canvas": ("canvas",),
        "audio": ("audio",),
    }
    numbers = {
        "screen_w": (("screen_w", "screenW", "screen_width", "screenWidth", "screen.width"), 1, 20000),
        "screen_h": (("screen_h", "screenH", "screen_height", "screenHeight", "screen.height"), 1, 20000),
        "avail_w": (("avail_w", "availWidth", "screen.availWidth", "screen.avail_width"), 1, 20000),
        "avail_h": (("avail_h", "availHeight", "screen.availHeight", "screen.avail_height"), 1, 20000),
        "max_touch_points": (("max_touch_points", "maxTouchPoints", "navigator.maxTouchPoints"), 0, 100),
        "color_depth": (("color_depth", "colorDepth", "screen.colorDepth"), 1, 64),
        "pixel_depth": (("pixel_depth", "pixelDepth", "screen.pixelDepth"), 1, 64),
        "viewport_w": (("viewport_w", "viewport.width", "viewportWidth", "innerWidth"), 1, 20000),
        "viewport_h": (("viewport_h", "viewport.height", "viewportHeight", "innerHeight"), 1, 20000),
        "dpr": (("dpr", "devicePixelRatio", "device_scale_factor", "deviceScaleFactor"), 0.1, 10),
        "cores": (("cores", "hardwareConcurrency", "hardware_concurrency", "navigator.hardwareConcurrency"), 1, 512),
        "memory": (("memory", "deviceMemory", "device_memory", "navigator.deviceMemory"), 0.1, 1024),
    }
    hints: dict[str, str] = {}
    hints_recorded = False
    for source in sources:
        headers = _headers(source.get("headers"))
        for name, paths in strings.items():
            value = _value(source, *paths)
            if isinstance(value, str) and value.strip() and "\r" not in value and "\n" not in value:
                result[name] = value.strip()
        if headers.get("user-agent") and not _value(source, *strings["ua"]):
            result["ua"] = headers["user-agent"]
        if headers.get("accept-language"):
            result["accept_language"] = headers["accept-language"]
        for name, (paths, low, high) in numbers.items():
            value = _value(source, *paths)
            if isinstance(value, bool):
                continue
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                continue
            if low <= numeric <= high and (name in {"dpr", "memory"} or numeric.is_integer()):
                result[name] = numeric if name in {"dpr", "memory"} else int(numeric)
        languages = _value(source, "languages", "navigator.languages")
        if isinstance(languages, str):
            languages = languages.split(",")
        if isinstance(languages, list):
            clean = [value.strip() for value in languages
                     if isinstance(value, str) and value.strip() and "\r" not in value and "\n" not in value]
            if clean:
                result["languages"] = clean
        if source.get("client_hints") == {}:
            hints.clear()
            hints_recorded = True
        for raw in (headers, _headers(source.get("client_hints")), _headers(source)):
            retained = {key: value for key, value in raw.items() if key in _HINT_NAMES}
            if retained:
                hints_recorded = True
                hints.update(retained)
    if hints or hints_recorded:
        result["client_hints"] = hints
    if not result.get("locale"):
        if result.get("languages"):
            result["locale"] = result["languages"][0]
        elif result.get("accept_language"):
            result["locale"] = result["accept_language"].split(",", 1)[0].split(";", 1)[0].strip()
    if result.get("locale") and not result.get("languages"):
        result["languages"] = [result["locale"]]
    return result


def merge_fingerprints(base: dict, recorded: dict) -> dict:
    """Merge partial exports while keeping separately recorded Client Hints."""
    result = {**base, **recorded}
    changed_ua = recorded.get("ua") and recorded["ua"] != base.get("ua")
    if changed_ua and "client_hints" not in recorded:
        result.pop("client_hints", None)
    elif "client_hints" in recorded:
        result["client_hints"] = ({**(base.get("client_hints") or {}), **recorded["client_hints"]}
                                  if recorded["client_hints"] else {})
    if recorded.get("ua") and not chromium_ua(recorded["ua"]) and "client_hints" not in recorded:
        result["client_hints"] = {}
    if recorded.get("locale") and recorded["locale"] != base.get("locale") and "accept_language" not in recorded:
        result.pop("accept_language", None)
    return result


def fingerprint_os(ua: str, platform: str = "") -> str:
    text = (ua + " " + platform).lower()
    if "windows" in text or "win32" in text:
        return "windows"
    if "macintosh" in text or "mac os" in text or "macintel" in text:
        return "macos"
    return "linux"


def chromium_ua(ua: str) -> bool:
    return "Chrome/" in ua or "Chromium/" in ua
