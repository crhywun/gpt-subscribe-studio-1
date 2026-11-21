"""Session cookie extraction from the original pay153 login flow."""
from __future__ import annotations
import re
from typing import Any, Callable
from urllib.parse import unquote


def export_browser_identity(refresher: Any) -> dict[str, Any]:
    """Record the browser parameters actually used by this login transport."""
    from gss_core.session_fingerprint import normalize_fingerprint
    profile = dict(getattr(refresher, "fingerprint_profile", {}) or {})
    headers = refresher._json_headers()
    ua = str(headers.get("user-agent") or profile.get("user_agent") or "")
    screen = str(profile.get("screen") or "").lower().split("x")
    width = profile.get("screen_width") or (screen[0] if len(screen) == 2 else None)
    height = profile.get("screen_height") or (screen[1] if len(screen) == 2 else None)
    raw = {
        "userAgent": ua,
        "platform": profile.get("navigator_platform") or ("MacIntel" if "Macintosh" in ua else "Win32"),
        "headers": {name: value for name, value in headers.items()
                    if name.lower() in {"user-agent", "accept-language"} or name.lower().startswith("sec-ch-ua")},
        "language": profile.get("navigator_language") or profile.get("language"),
        "languages": profile.get("languages_list") or profile.get("languages"),
        "timezone": profile.get("timezone"),
        "screen": {"width": width, "height": height, "availHeight": profile.get("screen_avail_height")},
        "dpr": profile.get("device_pixel_ratio") or 1,
        "cores": profile.get("hardware_concurrency"), "memory": profile.get("device_memory"),
        "canvas": profile.get("canvas_hash"), "audio": profile.get("audio_hash"),
        "deviceId": str(getattr(refresher, "device_id", "") or ""),
    }
    return normalize_fingerprint(raw)

SESSION_COOKIE = "__Secure-next-auth.session-token"

SESSION_COOKIE_BASES = (
    "__secure-next-auth.session-token",
    "next-auth.session-token",
    "__secure-authjs.session-token",
    "authjs.session-token",
)

def _st_from_session_json(data: Any) -> str:
    """从 /api/auth/session JSON 抠 session_token（不只 accessToken）。"""
    if not isinstance(data, dict):
        return ""
    keys = (
        "sessionToken",
        "session_token",
        "session-token",
        "nextAuthSessionToken",
        "next_auth_session_token",
    )
    for k in keys:
        v = str(data.get(k) or "").strip()
        if len(v) > 20:
            return v
    for nest_key in ("session", "user", "data"):
        nested = data.get(nest_key)
        if not isinstance(nested, dict):
            continue
        for k in keys + ("token",):
            v = str(nested.get(k) or "").strip()
            if len(v) <= 20:
                continue
            if v.count(".") >= 2 and v.startswith("eyJ"):
                continue
            if "session" in k.lower() or k == "token":
                return v
    return ""

def _st_from_response_headers(resp: Any) -> str:
    headers = getattr(resp, "headers", None)
    if headers is None:
        return ""
    lines: list[str] = []
    for getter in (
        lambda: list(headers.get_list("set-cookie") or []),
        lambda: list(headers.get_list("Set-Cookie") or []),
    ):
        try:
            got = getter()
            if got:
                lines = [str(x) for x in got]
                break
        except Exception:
            continue
    if not lines:
        raw = ""
        try:
            raw = str(headers.get("set-cookie") or headers.get("Set-Cookie") or "")
        except Exception:
            raw = ""
        if raw:
            lines = [raw]
    exact = ""
    chunks: dict[int, str] = {}
    for line in lines:
        for match in re.finditer(
            r"(?i)(?:^|[,\s])((?:__secure-)?(?:next-auth|authjs)\.session-token)(?:\.(\d+))?=([^;,\s]+)",
            line,
        ):
            value = unquote(match.group(3).strip())
            if match.group(2) is None:
                exact = value
            else:
                chunks[int(match.group(2))] = value
    if exact:
        return exact
    return "".join(chunks[index] for index in sorted(chunks))

def fetch_st_from_auth_session(refresher: Any, lg: Callable[[str], None]) -> tuple[str, str, list[dict[str, Any]], str]:
    """登录后打 https://chatgpt.com/api/auth/session，取 ST + AT。

    返回 (st, access_token, cookies, http_status)。必须带 next-auth / oai 头，裸 GET 会被 CF 403。
    """
    st, at = "", ""
    cookies: list[dict[str, Any]] = []
    last_http = ""
    try:
        from .runtime.utils import request_with_retry, response_json
        from .runtime.web import _session_headers
        from .runtime import constants as C
    except Exception as exc:
        lg(f"auth/session import fail: {exc}")
        return "", "", [], ""

    urls = (
        str(getattr(C, "CHATGPT_SESSION_URL", "") or "https://chatgpt.com/api/auth/session"),
        "https://chatgpt.com/api/auth/session?refresh=true",
    )
    headers = _session_headers(refresher)
    last_http = "?"
    last_keys: list[str] = []
    for url in urls:
        resp, err = request_with_retry(
            refresher.session,
            "get",
            url,
            headers=headers,
            allow_redirects=True,
            verify=False,
            timeout=20,
        )
        if resp is None:
            lg(f"auth/session fail url={url.split('?')[0][-24:]} err={err}")
            continue
        last_http = str(getattr(resp, "status_code", "?"))
        hdr_st = _st_from_response_headers(resp)
        if hdr_st:
            st = hdr_st
        data: Any = {}
        if int(getattr(resp, "status_code", 0) or 0) == 200:
            data = response_json(resp)
            if not isinstance(data, dict):
                data = {}
            last_keys = list(data.keys())[:16]
            json_st = _st_from_session_json(data)
            if json_st:
                st = json_st
            if not at:
                at = str(data.get("accessToken") or data.get("access_token") or "").strip()
        jar_st, jar_cookies = extract_st_from_session(refresher.session)
        if jar_st and not st:
            st = jar_st
        if jar_cookies:
            cookies = jar_cookies
        lg(
            f"auth/session HTTP={last_http} keys={last_keys} "
            f"st_len={len(st)} at_len={len(at)} cookies={len(cookies)}"
        )
        if st or int(getattr(resp, "status_code", 0) or 0) == 200:
            break
    return st, at, cookies, last_http

def extract_st_from_session(session) -> tuple[str, list[dict[str, Any]]]:
    """从 curl_cffi/requests session 提取 ST 与 cookies 列表。"""
    st = ""
    cookies: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    exact_tokens: dict[str, str] = {}
    chunked_tokens: dict[str, dict[int, str]] = {}
    jar = getattr(session, "cookies", None)
    if jar is None:
        return "", []

    iterable: list[Any] = []
    # curl_cffi iterates cookie names; its .jar holds Cookie objects with domain/path.
    for getter in (
        lambda: list(getattr(jar, "jar", [])),
        lambda: list(jar),
    ):
        try:
            iterable = getter()
            if iterable:
                break
        except Exception:
            continue
    if not iterable:
        try:
            raw = jar.get_dict() if hasattr(jar, "get_dict") else {}
            for name, val in (raw or {}).items():
                iterable.append(
                    type("C", (), {"name": name, "value": val, "domain": "chatgpt.com", "path": "/"})()
                )
        except Exception:
            pass

    for c in iterable:
        try:
            if isinstance(c, (tuple, list)) and len(c) >= 2:
                name, value = str(c[0] or ""), str(c[1] or "")
                domain, path = "chatgpt.com", "/"
            else:
                name = str(getattr(c, "name", "") or "")
                value = str(getattr(c, "value", "") or "")
                domain = str(getattr(c, "domain", "") or "chatgpt.com")
                path = str(getattr(c, "path", "/") or "/")
            if not name or not value:
                continue
            key = (name, domain)
            if key in seen:
                continue
            seen.add(key)
            cookies.append(
                {
                    "name": name,
                    "value": value,
                    "domain": domain.lstrip(".") if domain else "chatgpt.com",
                    "path": path or "/",
                }
            )
            low = name.lower()
            for base in SESSION_COOKIE_BASES:
                if low == base:
                    exact_tokens[base] = value
                    break
                match = re.fullmatch(re.escape(base) + r"\.(\d+)", low)
                if match:
                    chunked_tokens.setdefault(base, {})[int(match.group(1))] = value
                    break
        except Exception:
            continue
    for base in SESSION_COOKIE_BASES:
        if exact_tokens.get(base):
            st = exact_tokens[base]
            break
        chunks = chunked_tokens.get(base) or {}
        if chunks:
            st = "".join(chunks[index] for index in sorted(chunks))
            break
    return st, cookies

