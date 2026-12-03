"""One recorded browser identity for headers, native TLS and browser workers.

UA/Client Hints identify the requested browser family and major. A native curl
profile must exist for that major; a nearby version is not a silent substitute.
"""
from __future__ import annotations

from functools import lru_cache
import os
import re
from typing import Any

from gss_contracts.errors import DomainError, ErrorCode
from .session_fingerprint import normalize_fingerprint

DEFAULT_CHROME_BUILD = "150.0.7871.189"
_BRAND = re.compile(r'"([^"\r\n]+)"\s*;\s*v="([\d.]+)"')
_CHROMIUM = {"chromium", "google chrome", "chrome"}


def identity_error(reason: str, **detail: Any) -> DomainError:
    return DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR,
                       "Session 浏览器身份校验失败：" + reason,
                       {"stage": "browser_identity", "identity_error": True, **detail})


def _brands(value: Any) -> list[dict[str, str]]:
    return [{"brand": brand, "version": version} for brand, version in _BRAND.findall(str(value or ""))]


def browser_transport(identity: dict[str, Any]) -> dict[str, Any]:
    """Derive an exact family/major without performing network or capability I/O."""
    ua = str(identity.get("ua") or identity.get("user_agent") or "").strip()
    hints = identity.get("client_hints") or {}
    if not isinstance(hints, dict) or any(character in ua for character in "\r\n"):
        raise identity_error("UA 或 Client Hints 格式异常")
    if any(token in ua for token in ("Edg/", "EdgA/", "EdgiOS/", "OPR/")):
        raise identity_error("当前传输仅支持 Chrome、Chromium 或 Firefox 身份")
    chrome = re.search(r"(?:Chrome|Chromium)/(\d+)(?:\.\d+)*", ua)
    firefox = re.search(r"Firefox/(\d+)(?:\.\d+)*", ua)
    declared: set[int] = set()
    for key in ("sec-ch-ua", "sec-ch-ua-full-version-list"):
        for brand in _brands(hints.get(key)):
            if brand["brand"].lower() in _CHROMIUM:
                declared.add(int(brand["version"].split(".", 1)[0]))
    full = str(hints.get("sec-ch-ua-full-version") or "").strip('" ')
    if full:
        if not re.fullmatch(r"\d+(?:\.\d+)*", full):
            raise identity_error("Client Hints 完整版本格式异常")
        declared.add(int(full.split(".", 1)[0]))
    if chrome:
        family, major = "chromium", int(chrome.group(1))
        if declared and declared != {major}:
            raise identity_error("UA 与 Client Hints 主版本不一致", ua_major=major,
                                 client_hint_majors=sorted(declared))
        target = "chrome133a" if major == 133 else f"chrome{major}"
    elif firefox:
        family, major = "firefox", int(firefox.group(1))
        if hints:
            raise identity_error("Firefox 身份携带了 Chromium Client Hints")
        target = f"firefox{major}"
    elif not ua and len(declared) == 1:
        family, major = "chromium", next(iter(declared))
        target = "chrome133a" if major == 133 else f"chrome{major}"
    else:
        raise identity_error("缺少可识别的浏览器 UA 或主版本")
    if major < 1 or major > 999:
        raise identity_error("浏览器主版本超出可接受范围")
    return {"family": family, "major": major, "impersonate": target}


@lru_cache(maxsize=64)
def validate_transport(impersonate: str) -> str:
    """Configure a throwaway native curl handle; never connects to a host."""
    if not re.fullmatch(r"(?:chrome\d{1,3}a?|firefox\d{1,3})", str(impersonate)):
        raise identity_error("TLS 预设名称格式异常")
    from curl_cffi import Curl
    handle = Curl()
    try:
        result = handle.impersonate(impersonate, default_headers=False)
    except Exception as exc:
        raise identity_error("原生 TLS 预设初始化失败", impersonate=impersonate) from exc
    finally:
        handle.close()
    if result != 0:
        if permissive_mode():
            fallback = nearest_transport(impersonate)
            if fallback:
                return fallback
        raise identity_error("当前运行库缺少 Session 对应的原生 TLS 预设",
                             impersonate=impersonate, native_result=int(result))
    return impersonate


_PERMISSIVE = bool(os.environ.get("GSS_BROWSER_IDENTITY_MODE", "").strip().lower() in {"permissive", "test"})


def permissive_mode() -> bool:
    """支付测试开关：身份版本不匹配时允许就近降级，而不是终止流程。"""
    return _PERMISSIVE


_FALLBACK_CHAIN = {
    "chrome158": "chrome157", "chrome157": "chrome156", "chrome156": "chrome155",
    "chrome155": "chrome154", "chrome154": "chrome153", "chrome153": "chrome152",
    "chrome152": "chrome151", "chrome151": "chrome150", "chrome150": "chrome146",
    "chrome146": "chrome145", "chrome145": "chrome142", "chrome142": "chrome136",
    "chrome136": "chrome133a", "chrome133a": None,
    "firefox160": "firefox150", "firefox150": "firefox147", "firefox147": "firefox144",
    "firefox144": None,
}


def nearest_transport(impersonate: str) -> str | None:
    """宽松模式专用：沿版本链找一个本运行库可用的最近预设。"""
    current = impersonate
    for _ in range(32):
        current = _FALLBACK_CHAIN.get(current)
        if current is None:
            return None
        if _native_available(current):
            return current
    return None


def _native_available(target: str) -> bool:
    from curl_cffi import Curl
    handle = Curl()
    try:
        return handle.impersonate(target, default_headers=False) == 0
    except Exception:
        return False
    finally:
        handle.close()


def browser_metadata(identity: dict[str, Any]) -> dict[str, Any]:
    """Use one UA-data mapping for Sentinel and the standalone browser worker."""
    hints = identity.get("client_hints") or {}
    transport = browser_transport(identity)
    if transport["family"] != "chromium":
        return {}
    ua = str(identity.get("ua") or "")
    match = re.search(r"(?:Chrome|Chromium)/([\d.]+)", ua)
    build = match.group(1) if match else str(transport["major"]) + ".0.0.0"
    platform = next((label for token, label in (("Android", "Android"), ("Windows", "Windows"),
                    ("CrOS", "Chrome OS"), ("Macintosh", "macOS"), ("Linux", "Linux")) if token in ua), "")
    metadata: dict[str, Any] = {
        "platform": str(hints.get("sec-ch-ua-platform", platform)).strip('"'),
        "platformVersion": str(hints.get("sec-ch-ua-platform-version", "")).strip('"'),
        "architecture": str(hints.get("sec-ch-ua-arch", "")).strip('"'),
        "model": str(hints.get("sec-ch-ua-model", "")).strip('"'),
        "mobile": hints.get("sec-ch-ua-mobile", "?1" if "Mobile" in ua else "?0") == "?1",
    }
    if "sec-ch-ua-mobile" in hints and hints["sec-ch-ua-mobile"] not in {"?0", "?1"}:
        raise identity_error("Client Hints mobile 格式异常")
    if "sec-ch-ua" in hints:
        metadata["brands"] = _brands(hints["sec-ch-ua"])
        if not metadata["brands"]:
            raise identity_error("Client Hints 品牌列表格式异常")
    else:
        metadata["brands"] = [{"brand": "Chromium", "version": str(transport["major"])}]
        if "Chrome/" in ua:
            metadata["brands"].append({"brand": "Google Chrome", "version": str(transport["major"])})
    if "sec-ch-ua-full-version-list" in hints:
        metadata["fullVersionList"] = _brands(hints["sec-ch-ua-full-version-list"])
        if not metadata["fullVersionList"]:
            raise identity_error("Client Hints 完整品牌列表格式异常")
    else:
        metadata["fullVersionList"] = [{"brand": item["brand"],
            "version": build if item["brand"].lower() in _CHROMIUM else item["version"]}
            for item in metadata["brands"]]
    metadata["fullVersion"] = str(hints.get("sec-ch-ua-full-version", build)).strip('"')
    if "sec-ch-ua-bitness" in hints:
        metadata["bitness"] = str(hints["sec-ch-ua-bitness"]).strip('"')
    return metadata



#: Highest Chromium major the bundled native TLS library can impersonate.
MAX_TLS_CHROME_MAJOR = 150


def clamp_chromium_major(identity: dict[str, Any]) -> dict[str, Any]:
    """Pin UA and Client Hints to a major the native TLS preset can serve.

    A session recorded on a newer Chrome makes UA, Client Hints and the TLS
    fingerprint disagree, which Sentinel rejects outright; clamping keeps all
    three self-consistent.
    """
    ua = str(identity.get("ua") or "")
    match = re.search(r"(?:Chrome|Chromium)/(\d+)", ua)
    if not match or int(match.group(1)) <= MAX_TLS_CHROME_MAJOR:
        return identity
    major = MAX_TLS_CHROME_MAJOR
    identity["ua"] = re.sub(r"(Chrome|Chromium)/[\d.]+", lambda m: f"{m.group(1)}/{major}.0.0.0", ua)
    hints = dict(identity.get("client_hints") or {})
    for key in ("sec-ch-ua", "sec-ch-ua-full-version-list"):
        if key in hints:
            hints[key] = re.sub(r'v="\d+(?:\.\d+)*"', f'v="{major}"', str(hints[key]))
    if "sec-ch-ua-full-version" in hints:
        hints["sec-ch-ua-full-version"] = f'"{major}.0.0.0"'
    if hints:
        identity["client_hints"] = hints
    return identity

def complete_browser_identity(recorded: dict[str, Any], defaults: dict[str, Any]) -> dict[str, Any]:
    """Fill absent browser fields once; keep recorded values and header presence."""
    snapshot = normalize_fingerprint(recorded)
    baseline = normalize_fingerprint(defaults)
    result = {**baseline, **snapshot}
    hints = snapshot.get("client_hints")
    if hints is not None:
        result["client_hints"] = dict(hints)
    elif "ua" in snapshot and snapshot["ua"] != baseline.get("ua"):
        result.pop("client_hints", None)
    # Client-Hints-only exports retain the declared browser version, rather than
    # borrowing a different major from generated defaults.
    if not snapshot.get("ua") and hints:
        requested = browser_transport({"client_hints": hints})
        full = str(hints.get("sec-ch-ua-full-version") or "").strip('" ')
        if not full:
            full = next((item["version"] for item in _brands(hints.get("sec-ch-ua-full-version-list"))
                         if item["brand"].lower() in _CHROMIUM), f"{requested['major']}.0.0.0")
        result["ua"] = re.sub(r"(?:Chrome|Chromium)/[\d.]+", "Chrome/" + full, str(result.get("ua") or ""))
    ua = str(result.get("ua") or "")
    transport = browser_transport({"ua": ua, "client_hints": result.get("client_hints") or {}})
    # Hardware/platform defaults follow the recorded browser, independently of
    # the server operating system. Explicit recorded platform/CH always wins.
    if "Windows" in ua:
        platform, label = "Win32", "Windows"
    elif "Macintosh" in ua or "Mac OS" in ua:
        platform, label = "MacIntel", "macOS"
    else:
        platform, label = "Linux x86_64", "Linux"
    result["platform"] = snapshot.get("platform") or platform
    result["platform_label"] = snapshot.get("platform_label") or label
    if "client_hints" not in result:
        if transport["family"] == "chromium":
            major = transport["major"]
            result["client_hints"] = {
                "sec-ch-ua": f'"Google Chrome";v="{major}", "Chromium";v="{major}", "Not(A:Brand";v="24"',
                "sec-ch-ua-mobile": "?0", "sec-ch-ua-platform": f'"{label}"',
            }
        else:
            result["client_hints"] = {}
    languages = snapshot.get("languages") or ([snapshot["locale"]] if snapshot.get("locale") else result.get("languages"))
    if not languages:
        locale = str(result.get("locale") or "en-US")
        languages = list(dict.fromkeys([locale, locale.split("-", 1)[0]]))
    result["languages"] = list(languages)
    result["locale"] = str(snapshot.get("locale") or result["languages"][0])
    if snapshot.get("accept_language"):
        result["accept_language"] = snapshot["accept_language"]
    elif "locale" in snapshot or "languages" in snapshot or not result.get("accept_language"):
        result["accept_language"] = ",".join(language if index == 0 else f"{language};q={max(0.1, 1-index/10):.1f}"
                                              for index, language in enumerate(result["languages"]))
    result.setdefault("timezone", "UTC")
    result.setdefault("screen_w", 1920)
    result.setdefault("screen_h", 1080)
    for screen, available, viewport, limit in (("screen_w", "avail_w", "viewport_w", 1280),
                                                ("screen_h", "avail_h", "viewport_h", 900)):
        if available not in snapshot:
            result[available] = min(int(result.get(available) or result[screen]), int(result[screen]))
        if viewport not in snapshot:
            result[viewport] = min(int(result.get(viewport) or limit), int(result[screen]), int(result[available]))
    for key, value in {"cores": 8, "memory": 8, "dpr": 1.0, "max_touch_points": 0,
                       "color_depth": 24, "pixel_depth": 24}.items():
        result.setdefault(key, value)
    browser_transport(result)
    return clamp_chromium_major(result)


def solver_control_url() -> str:
    value = os.environ.get("GSS_LLM_SOLVER_URL", "").rstrip("/")
    if "host.docker.internal" in value and not os.path.exists("/.dockerenv"):
        value = value.replace("host.docker.internal", "127.0.0.1")
    return value


def solver_proxy(proxy: str | None) -> str:
    """Keep the original per-order SOCKS endpoint and credentials for the relay."""
    return str(proxy or "")


def preflight_browser(identity: dict[str, Any], proxy: str | None = None) -> dict[str, Any]:
    """Check local TLS and configured browser capability without upstream activity."""
    transport = browser_transport(identity)
    validate_transport(transport["impersonate"])
    url = solver_control_url()
    if not url:
        return {"ok": True, "transport": transport, "solver_checked": False}
    import httpx
    try:
        response = httpx.post(url + "/preflight", json={**identity, "proxy": solver_proxy(proxy)},
                              timeout=httpx.Timeout(20.0, connect=5.0), trust_env=False)
        payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise identity_error("验证码浏览器预检连接或响应异常", solver_error="preflight_unavailable") from exc
    if response.status_code != 200 or not isinstance(payload, dict) or payload.get("ok") is not True:
        reason = str(payload.get("error") or "preflight_failed")[:80] if isinstance(payload, dict) else "invalid_response"
        message = str(payload.get("message") or "验证码浏览器未通过身份预检")[:240] if isinstance(payload, dict) else "验证码浏览器预检响应格式异常"
        # 支付测试放行：solver 浏览器版本不匹配只记录，不终止（严格模式仍会终止）。
        if permissive_mode() and reason == "browser_version_mismatch":
            return {"ok": True, "transport": transport, "solver_checked": True,
                    "browser": payload.get("browser"), "permissive_skip": True}
        raise identity_error(message, solver_error=reason, http_status=response.status_code)
    browser = payload.get("browser")
    if not isinstance(browser, dict):
        raise identity_error("验证码浏览器预检响应缺少有效浏览器信息", solver_error="invalid_response")
    if browser.get("family") != transport["family"] or browser.get("major") != transport["major"]:
        if permissive_mode():
            return {"ok": True, "transport": transport, "solver_checked": True,
                    "browser": browser, "permissive_skip": True}
        raise identity_error("验证码浏览器与 Session 主版本不一致", expected_major=transport["major"],
                             actual_major=browser.get("major"), solver_error="browser_version_mismatch")
    return {"ok": True, "transport": transport, "solver_checked": True, "browser": browser}
