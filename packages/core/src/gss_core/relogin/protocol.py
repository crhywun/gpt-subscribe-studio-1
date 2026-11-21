"""Password/TOTP-only flow adapted from pay153-local/backend/relogin_auth.py."""
from __future__ import annotations

import os

import time

import urllib.parse

import uuid

from typing import Any, Callable

CHATGPT_BASE = "https://chatgpt.com"

AUTH_BASE = "https://auth.openai.com"

_OAI_CLIENT_HEADER_NAMES = {
    "oai-client-build-number",
    "oai-client-version",
    "oai-session-id",
    "oai-device-id",
    "oai-language",
}

_AUTH_WEB_RUM_HEADER_NAMES = {
    "x-access-flow-invocation-id",
    "traceparent",
    "tracestate",
    "x-datadog-origin",
    "x-datadog-parent-id",
    "x-datadog-sampling-priority",
    "x-datadog-trace-id",
}

_AUTHORIZE_STOP_STATUSES = {403, 429}

OTP_TIME_SKEW_S = 30.0

def is_browser_challenge(response: Any) -> bool:
    headers = getattr(response, "headers", {}) or {}
    return int(getattr(response, "status_code", 0) or 0) == 403 and any(
        str(key).lower() == "cf-mitigated" and str(value).lower() == "challenge"
        for key, value in headers.items()
    )

class MfaVerificationExhaustedError(RuntimeError):
    """Fresh TOTP codes were rejected after bounded session rebuilds."""

class _MfaVerifyAttemptError(RuntimeError):
    """One TOTP submission failed in the active MFA session."""

    def __init__(self, message: str, *, used_code: str):
        super().__init__(message)
        self.used_code = used_code

def _log_fn(log: Callable[[str], None] | None) -> Callable[[str], None]:
    def emit(message: str) -> None:
        try:
            (log or print)(f"[security] {message}")
        except Exception:
            pass

    return emit

def _normalize_proxy(proxy: str) -> str:
    value = str(proxy or "").strip()
    if not value or "://" in value:
        return value
    parts = value.split(":")
    if len(parts) >= 4:
        host, port, user = parts[:3]
        password = ":".join(parts[3:])
        return f"socks5h://{user}:{password}@{host}:{port}"
    if len(parts) == 2:
        return f"socks5h://{parts[0]}:{parts[1]}"
    return value

def _new_refresher(
    email: str,
    proxy: str,
    log: Callable[[str], None],
    *,
    device_id: str = "",
    fingerprint_seed: str = "",
    profile_region: str = "",
    chrome_major: int | None = None,
):
    from .runtime.session import TokenRefresher

    seed = str(fingerprint_seed or email or "").strip()
    region = str(profile_region or "").strip().upper()
    major = 150 if chrome_major is None else chrome_major
    kwargs = {
        "proxy_url": _normalize_proxy(proxy),
        # Registration uses the mailbox as its deterministic persona seed.
        # Re-login/security setup must use the same seed instead of adding a
        # random salt and silently switching UA/TLS/locale.
        "fingerprint_seed": seed,
        "log_fn": lambda message: log(str(message)[:220]),
        "locale": "auto",
        "chrome_major": major,
    }
    if str(device_id or "").strip():
        kwargs["device_id"] = str(device_id).strip()
    if region:
        kwargs["profile_region"] = region
    refresher = TokenRefresher(**kwargs)
    try:
        from .runtime.client_identity import bind_session_on_refresher

        bind_session_on_refresher(refresher, rotate=True)
    except Exception:
        pass
    _align_refresher_identity(refresher, seed=seed, region=region, device_id=device_id)
    return refresher

def _align_refresher_identity(refresher: Any, *, seed: str, region: str, device_id: str = "") -> None:
    """Match toSub2: chrome150 TLS, JP har_parity locale, per-email CH/device."""
    if not seed:
        return
    from .fingerprint_profile import apply_seeded_chrome_identity, seeded_chrome_identity

    identity = seeded_chrome_identity(seed=seed, region=region or "JP")
    profile = getattr(refresher, "fingerprint_profile", None)
    if not isinstance(profile, dict):
        profile = {}
        try:
            refresher.fingerprint_profile = profile
        except Exception:
            return
    apply_seeded_chrome_identity(profile, identity)
    try:
        refresher.impersonate = profile.get("impersonate") or "chrome150"
    except Exception:
        pass
    refresher.user_agent = identity["user_agent"]
    refresher.device_id = str(device_id or identity["device_id"]).strip()
    profile["oai_did"] = refresher.device_id
    for domain in ("chatgpt.com", "auth.openai.com"):
        refresher.session.cookies.set("oai-did", refresher.device_id, domain=domain, path="/", secure=True)
    browser_headers = refresher._json_headers()
    refresher.session.headers.update({name: value for name, value in browser_headers.items()
                                      if name.lower() in {"user-agent", "accept-language"}
                                      or name.lower().startswith("sec-ch-ua")})

def _header_name_key(name: str) -> str:
    return str(name or "").strip().lower()

def _without_headers(headers: dict[str, Any] | None, names: set[str]) -> dict[str, Any]:
    blocked = {name.lower() for name in names}
    return {
        key: value
        for key, value in dict(headers or {}).items()
        if _header_name_key(key) not in blocked
    }

def _nextauth_headers(refresher: Any, referer: str = "") -> dict[str, str]:
    """Headers for chatgpt.com `/api/auth/*` — no oai-client-* and no Auth RUM."""
    raw = {}
    getter = getattr(refresher, "_json_headers", None)
    if callable(getter):
        try:
            raw = dict(getter(referer or f"{CHATGPT_BASE}/") or {})
        except Exception:
            raw = {}
    headers = _without_headers(raw, _OAI_CLIENT_HEADER_NAMES | _AUTH_WEB_RUM_HEADER_NAMES)
    profile = getattr(refresher, "fingerprint_profile", None) or {}
    user_agent = str(profile.get("user_agent") or headers.get("user-agent") or "")
    if user_agent:
        headers["user-agent"] = user_agent
    headers["accept"] = "application/json"
    headers["origin"] = CHATGPT_BASE
    headers["referer"] = referer or f"{CHATGPT_BASE}/"
    headers["sec-fetch-dest"] = "empty"
    headers["sec-fetch-mode"] = "cors"
    headers["sec-fetch-site"] = "same-origin"
    return headers

def _auth_web_json_headers(refresher: Any, referer: str = "") -> dict[str, str]:
    """Headers for auth.openai.com JSON — Auth RUM, never oai-client-*."""
    raw = {}
    getter = getattr(refresher, "_json_headers", None)
    if callable(getter):
        try:
            raw = dict(getter(referer) or {})
        except Exception:
            raw = {}
    headers = _without_headers(raw, _OAI_CLIENT_HEADER_NAMES)
    if "x-access-flow-invocation-id" not in {key.lower() for key in headers}:
        headers["x-access-flow-invocation-id"] = str(uuid.uuid4())
    return headers

def _is_oauth_callback(url: str) -> bool:
    parsed = urllib.parse.urlsplit(str(url or ""))
    path = parsed.path or ""
    host = (parsed.netloc or "").lower()
    if "chatgpt.com" not in host:
        return False
    return (
        path.startswith("/api/auth/callback")
        or path.startswith("/auth/callback")
        or "callback" in path
    )

def _oauth_callback_error(url: str) -> str:
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(str(url or "")).query)
    return str((query.get("error") or [""])[0] or "").strip()

def _is_authorize_url(url: str) -> bool:
    parsed = urllib.parse.urlsplit(str(url or ""))
    path = parsed.path or ""
    host = (parsed.netloc or "").lower()
    if "auth.openai.com" not in host:
        return False
    return path.startswith("/api/accounts/authorize") or path.startswith("/api/oauth/oauth2/auth")

def _oauth_callback_url(*candidates: str) -> str:
    for raw in candidates:
        value = str(raw or "").strip()
        if not value:
            continue
        if value.startswith("/"):
            if value.startswith("/api/auth/callback") or value.startswith("/auth/callback"):
                value = urllib.parse.urljoin(CHATGPT_BASE, value)
            else:
                continue
        if _is_oauth_callback(value):
            error = _oauth_callback_error(value)
            if error:
                continue
            return value
    return ""

def _resolve_oauth_callback(refresher: Any, url: str, emit: Callable[[str], None]) -> str:
    value = str(url or "").strip()
    callback = _oauth_callback_url(value)
    if callback:
        return callback
    if not _is_authorize_url(value):
        return ""
    from .runtime.utils import request_with_retry, response_json

    try:
        headers = refresher._navigate_headers(f"{AUTH_BASE}/")
    except Exception:
        headers = {"referer": f"{AUTH_BASE}/"}
    emit("authorize 不自动跟随，读取 Location callback")
    response, _error = request_with_retry(
        refresher.session,
        "get",
        value,
        headers=headers,
        allow_redirects=False,
        verify=False,
        timeout=25,
    )
    status = int(getattr(response, "status_code", 0) or 0)
    if response is None or status not in (200, 201, 302, 303):
        emit(f"authorize 未给出 callback HTTP={status or '?'}")
        return ""
    headers_out = getattr(response, "headers", {}) or {}
    location = str(headers_out.get("Location") or headers_out.get("location") or "").strip()
    if location.startswith("/"):
        location = urllib.parse.urljoin(
            CHATGPT_BASE if location.startswith("/api/auth") or location.startswith("/auth/callback") else value,
            location,
        )
    callback = _oauth_callback_url(location, str(getattr(response, "url", "") or ""))
    if callback:
        return callback
    if status in (200, 201):
        data = response_json(response)
        if isinstance(data, dict):
            callback = _oauth_callback_url(_continue_url(data, response))
            if callback:
                return callback
    path = urllib.parse.urlsplit(location or str(getattr(response, "url", "") or "")).path or "-"
    emit(f"authorize 未跳到 callback HTTP={status} path={path}")
    return ""

def _continue_url(payload: dict, response: Any | None = None) -> str:
    data = payload or {}
    for key in ("continue_url", "continueUrl", "redirect_url", "redirectUrl"):
        value = str(data.get(key) or "").strip()
        if value:
            return value
    page = data.get("page") if isinstance(data.get("page"), dict) else {}
    page_type = str(page.get("type") or "")
    intermediate = page_type in {
        "login_password",
        "password",
        "email_otp_verification",
        "email_verification",
        "mfa_challenge",
    }
    page_keys = ("continue_url", "continueUrl") if intermediate else (
        "continue_url",
        "continueUrl",
        "url",
        "redirect_url",
        "redirectUrl",
    )
    for key in page_keys:
        value = str(page.get(key) or "").strip()
        if value:
            return value
    nested = page.get("payload") if isinstance(page.get("payload"), dict) else {}
    for key in ("continue_url", "continueUrl", "url"):
        value = str(nested.get(key) or "").strip()
        if value and (not intermediate or _is_oauth_callback(value)):
            return value
    session = data.get("client_auth_session") if isinstance(data.get("client_auth_session"), dict) else {}
    for key in ("continue_url", "url"):
        value = str(session.get(key) or "").strip()
        if value:
            return value
    headers = getattr(response, "headers", {}) or {}
    location = str(headers.get("Location") or headers.get("location") or "").strip()
    if location:
        return location
    response_url = str(getattr(response, "url", "") or data.get("_response_url") or "").strip()
    if _is_oauth_callback(response_url):
        return response_url
    return ""

def _json_request(refresher: Any, method: str, url: str, *, headers: dict, **kwargs) -> dict:
    from .runtime.utils import request_with_retry, response_json

    kwargs.setdefault("allow_redirects", False)
    response, error = request_with_retry(
        refresher.session,
        method,
        url,
        headers=headers,
        verify=False,
        timeout=30,
        **kwargs,
    )
    status = int(getattr(response, "status_code", 0) or 0)
    if response is None or status not in (200, 201, 302, 303):
        body = str(getattr(response, "text", "") or "")[:180]
        raise RuntimeError(f"{method.upper()} {urllib.parse.urlsplit(url).path} HTTP={status or '?'} {error or body}")
    data = response_json(response)
    if not isinstance(data, dict):
        data = {}
    data["_status"] = status
    data["_response_url"] = str(getattr(response, "url", "") or "")
    location = _continue_url(data, response)
    if location and not str(data.get("continue_url") or "").strip():
        if location.startswith("/"):
            base = CHATGPT_BASE if location.startswith("/api/auth") else url
            location = urllib.parse.urljoin(base, location)
        data["continue_url"] = location
    return data

def _start_password_authorize(
    refresher: Any,
    email: str,
    *,
    add_password: bool,
) -> tuple[dict, str]:
    from .runtime.utils import request_with_retry, response_json

    device_id = str(getattr(refresher, "device_id", "") or "")
    if add_password:
        query = {
            "connection": "password",
            "login_hint": email,
            "ext-oai-did": device_id,
        }
        query.update({
            "reauth": "password",
            "post_login_add_password": "true",
            "max_age": "0",
        })
    else:
        # Start the regular login surface.  When the UI defaults to email OTP,
        # setup below follows the visible "use password" page action.
        query = {
            "prompt": "login",
            "ext-oai-did": device_id,
            "auth_session_logging_id": str(uuid.uuid4()),
            "screen_hint": "login_or_signup",
            "login_hint": email,
        }
    signin_url = f"{CHATGPT_BASE}/api/auth/signin/openai?{urllib.parse.urlencode(query)}"
    profile = getattr(refresher, "fingerprint_profile", None) or {}
    user_agent = str(profile.get("user_agent") or "")
    last_detail = ""
    authorize_url = ""
    for attempt in range(1, 4):
        try:
            request_with_retry(
                refresher.session,
                "get",
                f"{CHATGPT_BASE}/",
                headers=refresher._navigate_headers(f"{CHATGPT_BASE}/"),
                allow_redirects=True,
                verify=False,
                timeout=12,
            )
            request_with_retry(
                refresher.session,
                "get",
                f"{CHATGPT_BASE}/auth/login",
                headers=refresher._navigate_headers(f"{CHATGPT_BASE}/"),
                allow_redirects=True,
                verify=False,
                timeout=12,
            )
        except Exception:
            pass
        try:
            request_with_retry(
                refresher.session,
                "get",
                f"{CHATGPT_BASE}/api/auth/providers",
                headers=_nextauth_headers(refresher, f"{CHATGPT_BASE}/"),
                verify=False,
                timeout=10,
            )
        except Exception:
            pass
        csrf_response, csrf_error = request_with_retry(
            refresher.session,
            "get",
            f"{CHATGPT_BASE}/api/auth/csrf",
            headers=_nextauth_headers(refresher, f"{CHATGPT_BASE}/"),
            verify=False,
            timeout=15,
        )
        csrf_status = int(getattr(csrf_response, "status_code", 0) or 0)
        csrf_data = response_json(csrf_response) if csrf_response is not None else {}
        csrf = str(csrf_data.get("csrfToken") or "")
        if not csrf:
            last_detail = f"csrf HTTP={csrf_status or '?'} {csrf_error or str(csrf_data)[:100]}"
            if attempt < 3:
                time.sleep(0.35 * attempt)
            continue

        signin_response, signin_error = request_with_retry(
            refresher.session,
            "post",
            signin_url,
            data={"callbackUrl": f"{CHATGPT_BASE}/", "csrfToken": csrf, "json": "true"},
            headers={
                **_nextauth_headers(refresher, f"{CHATGPT_BASE}/"),
                "accept": "application/json",
                "content-type": "application/x-www-form-urlencoded",
                "origin": CHATGPT_BASE,
                "referer": f"{CHATGPT_BASE}/",
                "user-agent": user_agent,
            },
            allow_redirects=False,
            verify=False,
            timeout=25,
        )
        signin_status = int(getattr(signin_response, "status_code", 0) or 0)
        signin = response_json(signin_response) if signin_response is not None else {}
        location = ""
        if signin_response is not None:
            location = str(
                signin_response.headers.get("Location")
                or signin_response.headers.get("location")
                or ""
            )
        authorize_url = str(signin.get("url") or location or "").strip()
        if authorize_url:
            authorize_url = urllib.parse.urljoin(CHATGPT_BASE, authorize_url)
            break
        body = str(getattr(signin_response, "text", "") or "").replace("\n", " ")[:140]
        last_detail = (
            f"signin HTTP={signin_status or '?'} "
            f"{signin_error or body or str(signin)[:100]}"
        )
        if attempt < 3:
            time.sleep(0.4 * attempt)
    if not authorize_url:
        raise RuntimeError(f"password signin did not return authorize URL after 3 attempts: {last_detail}")
    auth_response, auth_error = request_with_retry(
        refresher.session,
        "get",
        authorize_url,
        headers=refresher._navigate_headers(f"{CHATGPT_BASE}/"),
        allow_redirects=True,
        verify=False,
        timeout=30,
        retry_attempts=1,
        retry_statuses=(),
    )
    if auth_response is None:
        raise RuntimeError(f"password authorize failed: {auth_error}")
    auth_status = int(getattr(auth_response, "status_code", 0) or 0)
    if is_browser_challenge(auth_response):
        raise RuntimeError("password authorize HTTP=403 browser_challenge (session stopped)")
    if auth_status in _AUTHORIZE_STOP_STATUSES:
        raise RuntimeError(
            f"password authorize HTTP={auth_status} (session stopped)"
        )
    final_url = str(getattr(auth_response, "url", "") or "")
    if not add_password and urllib.parse.urlsplit(final_url).path == "/email-verification":
        password_page, password_error = request_with_retry(
            refresher.session,
            "get",
            f"{AUTH_BASE}/log-in/password",
            headers=refresher._navigate_headers(final_url),
            allow_redirects=True,
            verify=False,
            timeout=25,
        )
        if password_page is not None:
            auth_response = password_page
            final_url = str(getattr(password_page, "url", "") or final_url)
        elif password_error:
            raise RuntimeError(f"password page navigation failed: {password_error}")
    return response_json(auth_response), final_url

def _payload_page(payload: dict, fallback_url: str = "") -> str:
    page = str(((payload or {}).get("page") or {}).get("type") or "")
    if page:
        return page
    path = urllib.parse.urlsplit(str((payload or {}).get("continue_url") or fallback_url)).path
    if path.startswith("/mfa-challenge/"):
        return "mfa_challenge"
    if "email-verification" in path:
        return "email_otp_verification"
    if path.endswith("/password"):
        return "login_password"
    return ""

def _sentinel_headers(refresher: Any, referer: str, flow: str) -> dict:
    from .runtime.utils import apply_sentinel_headers

    headers = _auth_web_json_headers(refresher, referer)
    log = getattr(refresher, "_log", None)
    try:
        from .runtime.formal_frame import build_formal_bundle, formal_frame_enabled

        if formal_frame_enabled():
            headers.update(
                build_formal_bundle(
                    refresher.session,
                    refresher.device_id,
                    flow,
                    profile=getattr(refresher, "fingerprint_profile", None),
                    page_url=str(referer or ""),
                    log=log,
                )
            )
            return headers
    except Exception as exc:
        if callable(log):
            try:
                log(f"sentinel {flow} formal-frame skipped: {type(exc).__name__}")
            except Exception:
                pass
    try:
        apply_sentinel_headers(
            headers,
            refresher.session,
            refresher.device_id,
            flow,
            profile=getattr(refresher, "fingerprint_profile", None),
        )
    except Exception as exc:
        if callable(log):
            try:
                log(f"sentinel {flow} skipped: {type(exc).__name__}")
            except Exception:
                pass
    return headers

def _select_personal_workspace(refresher: Any, payload: dict, emit: Callable[[str], None]) -> dict:
    """Pick the personal workspace when the login stops on the chooser page.

    Accounts that belong to both a personal and an organisation workspace get a
    ``page.type == "workspace"`` step instead of a callback.  Choosing the
    personal workspace returns the chatgpt OAuth callback that the rest of the
    login flow already follows.
    """
    if _payload_page(payload) != "workspace":
        return payload
    page = payload.get("page") if isinstance(payload.get("page"), dict) else {}
    spaces = ((page.get("payload") or {}).get("workspaces") or []) if isinstance(page, dict) else []
    spaces = [item for item in spaces if isinstance(item, dict) and item.get("id")]
    if not spaces:
        raise RuntimeError("workspace page returned no workspaces")
    chosen = (
        next((item for item in spaces if str(item.get("kind")) == "personal"), None)
        or next((item for item in spaces if str(item.get("kind")) != "organization"), None)
        or spaces[0]
    )
    emit(
        "登录停在工作区选择页，选择个人空间 "
        f"kind={chosen.get('kind') or '-'} name={str(chosen.get('name') or '')[:24]}"
    )
    response = refresher.session.post(
        f"{AUTH_BASE}/api/accounts/workspace/select",
        headers=_sentinel_headers(refresher, f"{AUTH_BASE}/workspace", "workspace_select"),
        json={"workspace_id": str(chosen["id"])},
        timeout=30,
        verify=False,
    )
    status = int(getattr(response, "status_code", 0) or 0)
    if status != 200:
        raise RuntimeError(f"workspace select HTTP={status or '?'}")
    try:
        data = response.json() or {}
    except Exception as exc:
        raise RuntimeError("workspace select returned non-JSON") from exc
    if not isinstance(data, dict):
        raise RuntimeError("workspace select returned unexpected payload")
    merged = dict(payload)
    merged.update({k: v for k, v in data.items() if k != "page"})
    if not merged.get("continue_url"):
        raise RuntimeError("workspace select returned no continue_url")
    return merged

def _follow_callback(refresher: Any, payload: dict) -> None:
    from .runtime.web import _follow_oauth_callback, _warm_chatgpt_home

    callback = str((payload or {}).get("continue_url") or "")
    if not callback:
        raise RuntimeError("authentication completed without callback URL")
    if not _is_oauth_callback(callback) and _is_authorize_url(callback):
        resolved = _resolve_oauth_callback(
            refresher,
            callback,
            lambda message: print(f"[security] {message}", flush=True),
        )
        if resolved:
            callback = resolved
    parsed = urllib.parse.urlsplit(callback)
    if not _is_oauth_callback(callback):
        raise RuntimeError(
            "refusing non-callback "
            f"host={parsed.netloc or '-'} path={parsed.path or '-'}"
        )
    error = _oauth_callback_error(callback)
    if error:
        raise RuntimeError(f"OAuth callback failed: {error} host={parsed.netloc or '-'} path={parsed.path or '-'}")
    result = str(_follow_oauth_callback(refresher, callback) or "")
    if result.startswith("ERROR:"):
        raise RuntimeError(
            f"OAuth callback failed: {result[6:]} "
            f"host={parsed.netloc or '-'} path={parsed.path or '-'}"
        )
    try:
        setattr(refresher, "_last_oauth_callback", callback)
    except Exception:
        pass
    try:
        token, _detail = _warm_chatgpt_home(refresher, "post-callback")
    except Exception:
        return
    token = str(token or "").strip()
    if not token:
        return
    for attr in ("access_token", "web_access_token"):
        try:
            setattr(refresher, attr, token)
        except Exception:
            pass

def _complete_totp_challenge(
    refresher: Any,
    payload: dict,
    totp_secret: str,
    *,
    previous_code: str = "",
    email: str = "",
) -> dict:
    from .runtime.mfa import totp_code

    session = (payload or {}).get("oai-client-auth-session") or {}
    factors = [
        *(session.get("mfa_challenge_factors") or []),
        *(session.get("mfa_factors") or []),
    ]
    factor = next(
        (item for item in factors if item.get("factor_type") == "totp" and item.get("id")),
        None,
    )
    if not factor:
        raise RuntimeError("2FA challenge missing TOTP factor")
    factor_id = str(factor["id"])
    challenge_url = str(payload.get("continue_url") or f"{AUTH_BASE}/mfa-challenge/{factor_id}")
    remaining = 30 - (time.time() % 30)
    if previous_code:
        code = totp_code(totp_secret)
        if code == previous_code:
            code = _wait_for_new_totp_code(totp_secret, previous_code, email)
    else:
        if remaining < 2:
            time.sleep(remaining + 0.25)
        code = totp_code(totp_secret)
    headers = _auth_web_json_headers(refresher, challenge_url)
    _json_request(
        refresher,
        "post",
        f"{AUTH_BASE}/api/accounts/mfa/issue_challenge",
        headers=headers,
        json_data={"type": "totp", "id": factor_id, "force_fresh_challenge": False},
    )
    try:
        return _json_request(
            refresher,
            "post",
            f"{AUTH_BASE}/api/accounts/mfa/verify",
            headers=_auth_web_json_headers(refresher, challenge_url),
            json_data={"type": "totp", "id": factor_id, "code": code},
            retry_attempts=1,
        )
    except RuntimeError as exc:
        # A failed verify can invalidate the auth session and its challenge.
        # The caller must wait for a new code and rebuild the full session.
        raise _MfaVerifyAttemptError(str(exc), used_code=code) from exc

def _wait_for_new_totp_code(totp_secret: str, used_code: str, email: str) -> str:
    from .runtime.mfa import totp_code

    jitter = (sum(str(email or "").encode("utf-8")) % 5000) / 1000
    for _attempt in range(2):
        remaining = 30 - (time.time() % 30)
        time.sleep(max(1.0, remaining + 0.25 + jitter))
        code = totp_code(totp_secret)
        if code != used_code:
            return code
    raise RuntimeError("TOTP code did not advance to a new time window")

def _homepage_access_token(refresher: Any, log: Callable[[str], None]) -> str:
    """HAR-aligned AT: chatgpt.com HTML often has accessToken when /api/auth/session is empty."""
    try:
        from .runtime.web import _fetch_web_access_token

        web_at, _plan, _detail = _fetch_web_access_token(
            refresher,
            tries=2,
            base_pause=0.4,
            fail_fast_net=True,
        )
    except Exception as exc:
        log(f"homepage AT 提取失败: {type(exc).__name__}")
        return ""
    token = str(web_at or "").strip()
    if not token:
        log("homepage HTML 未包含 AT")
        return ""
    log("homepage HTML 已取得 AT")
    for attr in ("access_token", "web_access_token"):
        try:
            setattr(refresher, attr, token)
        except Exception:
            pass
    return token

def _chatgpt_signin_next_url(refresher: Any, email: str, log: Callable[[str], None]) -> str:
    from .runtime.utils import request_with_retry, response_json

    csrf_resp, csrf_error = request_with_retry(
        refresher.session,
        "get",
        f"{CHATGPT_BASE}/api/auth/csrf",
        headers={"accept": "application/json", "referer": f"{CHATGPT_BASE}/"},
        verify=False,
        timeout=12,
    )
    csrf = response_json(csrf_resp) if csrf_resp is not None else {}
    csrf_token = str((csrf or {}).get("csrfToken") or "").strip()
    if not csrf_token:
        log(f"relink csrf 失败: {csrf_error or 'no csrfToken'}")
        return ""
    signin_params = {
        "prompt": "none",
        "ext-oai-did": str(getattr(refresher, "device_id", "") or ""),
        "auth_session_logging_id": str(uuid.uuid4()),
        "screen_hint": "login",
        "login_hint": email,
    }
    resp, err = request_with_retry(
        refresher.session,
        "post",
        f"{CHATGPT_BASE}/api/auth/signin/openai?" + urllib.parse.urlencode(signin_params),
        headers={
            "accept": "application/json",
            "content-type": "application/x-www-form-urlencoded",
            "origin": CHATGPT_BASE,
            "referer": f"{CHATGPT_BASE}/",
            "user-agent": str((getattr(refresher, "fingerprint_profile", None) or {}).get("user_agent") or ""),
        },
        data={
            "callbackUrl": f"{CHATGPT_BASE}/",
            "csrfToken": csrf_token,
            "json": "true",
        },
        allow_redirects=False,
        verify=False,
        timeout=25,
    )
    if resp is None:
        log(f"relink signin 失败: {err}")
        return ""
    try:
        next_url = str(
            (response_json(resp) or {}).get("url")
            or resp.headers.get("Location")
            or resp.headers.get("location")
            or ""
        ).strip()
    except Exception:
        next_url = str(resp.headers.get("Location") or resp.headers.get("location") or "").strip()
    if next_url:
        next_url = urllib.parse.urljoin(CHATGPT_BASE, next_url)
    return next_url

def _relink_chatgpt_access_token(
    refresher: Any,
    email: str,
    log: Callable[[str], None],
) -> str:
    if not str(email or "").strip() or getattr(refresher, "_chatgpt_relink_attempted", False):
        return ""
    try:
        setattr(refresher, "_chatgpt_relink_attempted", True)
    except Exception:
        pass
    try:
        from .runtime.web import _has_nextauth_session_cookie

        if _has_nextauth_session_cookie(refresher.session):
            return ""
        log("next-auth cookie 缺失，补一次 chatgpt signin")
        next_url = _chatgpt_signin_next_url(refresher, email, log)
        callback = _resolve_oauth_callback(refresher, next_url, log)
        if not callback:
            path = urllib.parse.urlsplit(next_url).path or "-"
            log(f"relink 未取得 chatgpt callback path={path}")
            return ""
        _follow_callback(refresher, {"continue_url": callback})
    except Exception as exc:
        log(f"chatgpt signin 补链失败: {type(exc).__name__}")
        return ""
    return _homepage_access_token(refresher, log)

def _collect_tokens(
    refresher: Any,
    log: Callable[[str], None],
    email: str = "",
) -> dict[str, Any]:
    from .session_export import export_browser_identity, fetch_st_from_auth_session

    access_token = str(
        getattr(refresher, "web_access_token", "")
        or getattr(refresher, "access_token", "")
        or ""
    )
    if not access_token:
        access_token = _homepage_access_token(refresher, log)
    if not access_token:
        access_token = _relink_chatgpt_access_token(refresher, email, log)
    st, session_at, cookies, session_http = fetch_st_from_auth_session(refresher, log)
    if not access_token:
        access_token = str(session_at or "")
    if not access_token and not st:
        raise RuntimeError(f"login completed without AT/ST (auth/session HTTP={session_http})")
    return {
        "ok": True,
        "access_token": access_token,
        "st": st,
        "cookies": cookies,
        "cookies_json": __import__("json").dumps(cookies, ensure_ascii=False),
        "device_id": str(getattr(refresher, "device_id", "") or ""),
        "session_id": str(getattr(refresher, "oai_session_id", "") or ""),
        "fingerprint": export_browser_identity(refresher),
    }

def login_with_password_totp(
    email: str,
    *,
    password: str,
    totp_secret: str = "",
    proxy: str = "",
    log: Callable[[str], None] | None = None,
    checkpoint: Any | None = None,
    profile_region: str = "JP",
) -> dict[str, Any]:
    """Login without mailbox access, using an account password and optional TOTP."""
    emit = _log_fn(log)
    authorize_recoveries = 0
    mfa_attempts = 0
    first_mfa_error = ""
    previous_mfa_code = ""
    for _session_attempt in range(4):
        refresher = None
        try:
            refresher = _new_refresher(email, proxy, emit, profile_region=profile_region)
            if checkpoint is not None:
                checkpoint.check()
                refresher.session = checkpoint.wrap_session(refresher.session)
            payload, final_url = _start_password_authorize(refresher, email, add_password=False)
            page = _payload_page(payload, final_url)
            authorize_stuck = (
                urllib.parse.urlsplit(final_url).path == "/api/accounts/authorize"
                and not page
            )
            if authorize_stuck:
                authorize_recoveries += 1
                if authorize_recoveries <= 2:
                    emit(f"authorize 停留在中间态，重建认证会话 {authorize_recoveries}/2")
                    continue
            if page not in {"login_password", "password"} and "/log-in/password" not in final_url:
                raise RuntimeError(f"password login expected password page, got {page or final_url[:100]}")
            payload = _json_request(
                refresher,
                "post",
                f"{AUTH_BASE}/api/accounts/password/verify",
                headers=_sentinel_headers(refresher, f"{AUTH_BASE}/log-in/password", "password_verify"),
                json_data={"password": password},
            )
            page = _payload_page(payload)
            if page == "mfa_challenge":
                if not totp_secret:
                    raise RuntimeError("账号要求 2FA，但数据库没有 TOTP 密钥")
                mfa_attempts += 1
                payload = _complete_totp_challenge(
                    refresher,
                    payload,
                    totp_secret,
                    previous_code=previous_mfa_code,
                    email=email,
                )
            payload = _select_personal_workspace(refresher, payload, emit)
            _follow_callback(refresher, payload)
            return _collect_tokens(refresher, emit, email=email)
        except _MfaVerifyAttemptError as exc:
            current_error = str(exc)
            first_mfa_error = first_mfa_error or current_error
            if mfa_attempts >= 2:
                raise MfaVerificationExhaustedError(
                    "MFA verify failed after 2 fresh codes; "
                    f"first={first_mfa_error[:180]}; last={current_error[:180]}"
                ) from exc
            emit(
                f"MFA 校验失败，等待新 TOTP code 并重建认证会话 "
                f"{mfa_attempts}/2: {current_error[:140]}"
            )
            previous_mfa_code = exc.used_code
        except Exception as exc:
            if first_mfa_error:
                raise MfaVerificationExhaustedError(
                    "MFA fresh-code retry session failed; "
                    f"first={first_mfa_error[:180]}; retry={str(exc)[:180]}"
                ) from exc
            raise
        finally:
            if refresher is not None:
                try:
                    refresher.close()
                except Exception:
                    pass
    if first_mfa_error:
        raise MfaVerificationExhaustedError(
            "MFA fresh-code retry exhausted; "
            f"first={first_mfa_error[:180]}"
        )
    raise RuntimeError("password authorize recovery exhausted")
