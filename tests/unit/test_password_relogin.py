"""Password/TOTP login keeps credentials private and preserves login identity."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from gss_core.relogin import protocol, worker
from gss_core.relogin.client import parse_credentials
from gss_core.relogin.session_export import export_browser_identity


class Jar(dict):
    def set(self, name, value, **kwargs):
        self[name] = value


def refresher():
    profile = {"user_agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/150.0.0.0",
               "platform": "macOS", "screen": "1512x982", "language": "ja-JP", "languages_list": ["ja-JP"],
               "timezone": "Asia/Tokyo", "device_pixel_ratio": 2, "hardware_concurrency": 8}
    obj = SimpleNamespace(fingerprint_profile=profile, device_id="old-did", session=SimpleNamespace(cookies=Jar(), headers={}),
                          web_access_token="fixture-access", oai_session_id="fixture-tab")
    obj._json_headers = lambda: {"user-agent": obj.fingerprint_profile["user_agent"],
                                "accept-language": "ja,en-US;q=0.9", "sec-ch-ua-platform": '"macOS"'}
    return obj


def test_three_column_import_preserves_password_symbols():
    rows = parse_credentials("a@example.com\tP@ss$!#_\tJBSWY3DPEHPK3PXP\nb@example.com----second-password----JBSWY3DPEHPK3PXP")
    assert len(rows) == 2
    assert rows[0].password == "P@ss$!#_"
    assert rows[0].password not in repr(rows[0])
    assert rows[0].totp_secret not in repr(rows[0])


@pytest.mark.parametrize("lines", ["a@example.com secret-password bad!", "a@example.com\tsecret-password", ""])
def test_bad_import_never_echoes_credentials(lines):
    with pytest.raises(ValueError) as error:
        parse_credentials(lines)
    assert "secret-password" not in str(error.value)


def test_identity_alignment_updates_cookie_header_and_sentinel_did():
    obj = refresher()
    protocol._align_refresher_identity(obj, seed="fixture@example.com", region="JP")
    assert obj.device_id == obj.fingerprint_profile["oai_did"]
    assert obj.device_id == obj.session.cookies["oai-did"]
    assert obj.user_agent == obj.fingerprint_profile["user_agent"]
    assert obj.user_agent == obj.session.headers["user-agent"]


def test_export_records_browser_fields_before_login_session_closes():
    obj = refresher()
    result = export_browser_identity(obj)
    assert result["ua"] == obj.fingerprint_profile["user_agent"]
    assert result["platform"] == "MacIntel"
    assert result["screen_w"] == 1512
    assert result["screen_h"] == 982
    assert result["dpr"] == 2
    assert result["accept_language"] == "ja,en-US;q=0.9"
    assert "authorization" not in result.get("headers", {})


def test_password_flow_selects_personal_workspace_and_closes(monkeypatch):
    obj = refresher()
    closed = []
    obj.close = lambda: closed.append(True)
    monkeypatch.setattr(protocol, "_new_refresher", lambda *args, **kwargs: obj)
    monkeypatch.setattr(protocol, "_start_password_authorize", lambda *args, **kwargs: ({"page": {"type": "password"}}, ""))
    monkeypatch.setattr(protocol, "_sentinel_headers", lambda *args, **kwargs: {})
    monkeypatch.setattr(protocol, "_json_request", lambda *args, **kwargs: {"page": {"type": "mfa_challenge"}})
    monkeypatch.setattr(protocol, "_complete_totp_challenge", lambda *args, **kwargs: {"page": {"type": "workspace"}})
    selected = []
    monkeypatch.setattr(protocol, "_select_personal_workspace", lambda *args: selected.append(True) or {"continue_url": "fixture-callback"})
    monkeypatch.setattr(protocol, "_follow_callback", lambda *args: None)
    monkeypatch.setattr(protocol, "_collect_tokens", lambda *args, **kwargs: {"ok": True})
    assert protocol.login_with_password_totp("a@example.com", password="fixture-password", totp_secret="JBSWY3DPEHPK3PXP", log=lambda _: None)["ok"]
    assert selected == [True]
    assert closed == [True]


def test_worker_excludes_auth_domain_cookies_and_drops_input_secrets(monkeypatch):
    monkeypatch.setattr(protocol, "login_with_password_totp", lambda *args, **kwargs: {
        "access_token": "fixture-access", "st": "fixture-session", "device_id": "profile-device", "session_id": "tab-id",
        "fingerprint": {"ua": "Fixture UA", "timezone": "Asia/Tokyo"},
        "cookies": [{"name": "cf_clearance", "value": "auth-cookie", "domain": "auth.openai.com"},
                    {"name": "cf_clearance", "value": "chatgpt-cookie", "domain": ".chatgpt.com"},
                    {"name": "oai-did", "value": "cookie-device", "domain": "chatgpt.com"}],
    })
    data = {"email": "a@example.com", "password": "private-password", "totp_secret": "private-totp"}
    result = worker.execute(data)
    assert result["ok"]
    assert data == {}
    bundle = json.loads(result["session"])
    assert bundle["deviceId"] == "cookie-device"
    assert bundle["fingerprint"]["device_id"] == "cookie-device"
    assert "auth-cookie" not in result["session"]
    assert "chatgpt-cookie" in result["session"]
    assert "private-password" not in json.dumps(result)
    assert "private-totp" not in json.dumps(result)


def test_failure_report_excludes_response_body_password_and_oauth_query():
    observer = worker.Observer()
    observer.last_path, observer.last_status = "/api/accounts/password/verify", 401
    result = worker.safe_error(RuntimeError("HTTP=401 body=secret-password?code=secret-oauth"), observer)
    assert result["stage"] == "password"
    assert result["http_status"] == 401
    assert "secret-password" not in json.dumps(result)
    assert "secret-oauth" not in json.dumps(result)


@pytest.mark.parametrize("backend", ["curl", "requests"])
def test_session_export_preserves_native_cookie_objects_and_domains(backend):
    from gss_core.relogin.session_export import extract_st_from_session
    if backend == "curl":
        from curl_cffi.requests import Session
    else:
        from requests import Session
    session = Session()
    try:
        name = "__Secure-next-auth.session-token"
        session.cookies.set(name + ".0", "part-a", domain="chatgpt.com", path="/")
        session.cookies.set(name + ".1", "part-b", domain="chatgpt.com", path="/")
        session.cookies.set("oai-did", "device-fixture", domain="chatgpt.com", path="/")
        session.cookies.set("cf_clearance", "chatgpt-clearance", domain="chatgpt.com", path="/")
        session.cookies.set("cf_clearance", "auth-clearance", domain="auth.openai.com", path="/")
        token, cookies = extract_st_from_session(session)
        assert token == "part-apart-b"
        assert len(cookies) == 5
        assert next(item["value"] for item in cookies if item["name"] == "oai-did") == "device-fixture"
        clearance = {item["domain"]: item["value"] for item in cookies if item["name"] == "cf_clearance"}
        assert clearance == {"chatgpt.com": "chatgpt-clearance", "auth.openai.com": "auth-clearance"}
    finally:
        session.close()
