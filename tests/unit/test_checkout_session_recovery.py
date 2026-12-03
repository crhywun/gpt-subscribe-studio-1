"""Checkout authentication recovery stays bounded and never retries a payment."""
from __future__ import annotations

import base64
import json
from copy import deepcopy

import pytest

from gss_contracts.errors import DomainError, ErrorCode
from gss_core.chatgpt import ACCOUNTS_CHECK_PATH, ChatGPTClient
from gss_core.session_token import parse_session_bundle

COOKIE = "__Secure-next-auth.session-token"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/150.0.7871.189 Safari/537.36")


def jwt(account):
    payload = base64.urlsafe_b64encode(json.dumps({
        "https://api.openai.com/auth": {"chatgpt_account_id": account},
    }).encode()).decode().rstrip("=")
    return "eyJmaXh0dXJlIjp0cnVlfQ." + payload + ".fixture"


class Response:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self.payload = payload or {}
        self.text = json.dumps(self.payload)
        self.content = self.text.encode()

    def json(self):
        return self.payload


class Http:
    def __init__(self, statuses=(401, 200), refresh_status=200, refresh_payload=None):
        self.headers = {}
        self.cookies = {COOKIE: "rotated-cookie"}
        self.statuses = list(statuses)
        self.refresh_status = refresh_status
        self.refresh_payload = refresh_payload if refresh_payload is not None else {"accessToken": jwt("acct-new")}
        self.posts = []
        self.gets = []
        self.responses = {}

    def get(self, url, **kwargs):
        self.gets.append(url)
        if url.endswith("/api/auth/session"):
            return Response(self.refresh_status, self.refresh_payload)
        response = self.responses[url.split("chatgpt.com", 1)[-1]]
        return response.pop(0) if isinstance(response, list) else response

    def post(self, url, **kwargs):
        assert url.endswith("/backend-api/payments/checkout"), "authentication recovery must not submit a payment"
        self.posts.append({"url": url, "body": deepcopy(kwargs["json"]),
                           "headers": {**self.headers, **kwargs.get("headers", {})}})
        status = self.statuses.pop(0)
        if isinstance(status, Exception):
            raise status
        return Response(status, {
            "checkout_session_id": "oaics_recovery_fixture", "publishable_key": "pk_test_fixture",
            "processor_entity": "openai_llc", "checkout_state": {
                "currency": "usd", "total": {"total": {"minorUnitsAmount": 2000}},
            },
        } if status == 200 else {"message": "authentication rejected"})


def build(monkeypatch, **kwargs):
    client = ChatGPTClient.from_raw_session(json.dumps({
        "accessToken": jwt("acct-old"), "sessionToken": "original-cookie", "deviceId": "original-device",
        "fingerprint": {"userAgent": UA, "language": "zh-CN", "timezone": "Asia/Shanghai"},
    }), proxy="http://fixture-proxy.invalid:3010")
    client._http = Http(**kwargs)
    client._http.headers.update(client._identity_headers())
    risk_calls = []

    def prepare(**kwargs):
        risk_calls.append(kwargs)
        client.sentinel_token = "sentinel-fixture-" + str(len(risk_calls))

    monkeypatch.setattr(client, "prepare_risk", prepare)
    monkeypatch.setattr(client, "_quote_from_context", lambda **kwargs: (None, "USD"))
    monkeypatch.setattr(client, "_quote_from_taxes", lambda **kwargs: (None, "USD"))
    return client, risk_calls


def test_checkout_401_refreshes_once_and_reuses_purchase_attempt(monkeypatch):
    client, risk = build(monkeypatch)
    result = client.create_checkout(plan="plus", country="US")
    first, second = client._http.posts
    assert first["body"] == second["body"]
    assert first["body"]["purchase_attempt_id"]
    assert first["headers"]["Authorization"] == "Bearer " + jwt("acct-old")
    assert second["headers"]["Authorization"] == "Bearer " + jwt("acct-new")
    assert second["headers"]["chatgpt-account-id"] == "acct-new"
    assert second["headers"]["User-Agent"] == UA
    assert "original-device" in second["headers"]["Cookie"]
    assert "rotated-cookie" in second["headers"]["Cookie"]
    assert first["headers"]["openai-sentinel-token"] != second["headers"]["openai-sentinel-token"]
    assert len(risk) == 2
    assert len(client._http.gets) == 1
    assert client.proxy == "http://fixture-proxy.invalid:3010"
    renewed = parse_session_bundle(result.refreshed_session)
    assert renewed.access_token == jwt("acct-new")
    assert renewed.session_token == "rotated-cookie"
    assert renewed.fingerprint["ua"] == UA
    assert result.refreshed_session not in repr(result)


def test_checkout_adapter_carries_renewed_credentials_without_exposing_repr(monkeypatch):
    import asyncio
    from gss_checkout.adapter import UpstreamCheckoutAdapter
    from gss_contracts import BillingMode, CheckoutRequest, Plan

    client, _ = build(monkeypatch, statuses=(200,))
    created = client.create_checkout(plan="plus", country="US")
    adapter = UpstreamCheckoutAdapter()
    monkeypatch.setattr(adapter, "_create", lambda request, proxy: created)
    result = asyncio.run(adapter.create_checkout(CheckoutRequest(
        session="fixture-session", plan=Plan.PLUS, billing_country="US",
        billing_mode=BillingMode.STANDARD, proxy=client.proxy,
    )))
    assert result.refreshed_session == created.refreshed_session
    assert result.refreshed_session not in repr(result)


def test_second_checkout_401_stops_without_declaring_refresh_expired(monkeypatch):
    client, _ = build(monkeypatch, statuses=(401, 401))
    with pytest.raises(DomainError) as error:
        client.create_checkout(plan="plus", country="US")
    assert error.value.code is ErrorCode.CHECKOUT_UPSTREAM_ERROR
    assert error.value.detail["endpoint"] == "/backend-api/payments/checkout"
    assert error.value.detail["refresh"] == "ok"
    assert len(client._http.posts) == 2
    assert len(client._http.gets) == 1


def test_refresh_upstream_failure_is_not_session_expiry(monkeypatch):
    client, risk = build(monkeypatch, refresh_status=503)
    with pytest.raises(DomainError) as error:
        client.create_checkout(plan="plus", country="US")
    assert error.value.code is ErrorCode.CHECKOUT_UPSTREAM_ERROR
    assert "503" in error.value.message
    assert error.value.detail["refresh"] == "upstream_error"
    assert len(client._http.posts) == 1
    assert len(risk) == 1
    assert client.access_token == jwt("acct-old")


def test_empty_auth_session_requests_fresh_export(monkeypatch):
    client, _ = build(monkeypatch, refresh_payload={})
    with pytest.raises(DomainError) as error:
        client.create_checkout(plan="plus", country="US")
    assert error.value.code is ErrorCode.SESSION_EXPIRED
    assert error.value.detail["refresh"] == "empty_session"
    assert len(client._http.posts) == 1


@pytest.mark.parametrize("status", [403, 500, TimeoutError("fixture timeout")])
def test_other_checkout_errors_are_not_retried(monkeypatch, status):
    client, risk = build(monkeypatch, statuses=(status,))
    with pytest.raises((DomainError, TimeoutError)):
        client.create_checkout(plan="plus", country="US")
    assert len(client._http.posts) == 1
    assert client._http.gets == []
    assert len(risk) == 1


def test_explicit_session_cookie_matches_selected_session_token():
    raw = json.dumps({"accessToken": "fixture-access", "sessionToken": "selected-cookie",
                      "cookies": {COOKIE: "stale-cookie"}})
    bundle = parse_session_bundle(raw)
    client = ChatGPTClient.from_raw_session(raw)
    assert bundle.cookies[COOKIE] == "selected-cookie"
    assert "selected-cookie" in client._cookie_header()
    assert "stale-cookie" not in client._cookie_header()


def test_refresh_synchronizes_auth_headers_even_without_cookie_jar(monkeypatch):
    client, _ = build(monkeypatch)
    client._http.cookies = None
    assert client.refresh_session()
    assert client._http.headers["Authorization"] == "Bearer " + jwt("acct-new")
    assert client._http.headers["chatgpt-account-id"] == "acct-new"


def test_refresh_removes_old_account_header_for_token_without_account_claim(monkeypatch):
    client, _ = build(monkeypatch, refresh_payload={"accessToken": "opaque-new-access"})
    assert client.refresh_session()
    assert client.account_id == ""
    assert "chatgpt-account-id" not in client._http.headers
    assert client._http.headers["Authorization"] == "Bearer opaque-new-access"


def test_deleted_cookie_is_not_replayed_in_manual_header(monkeypatch):
    client, _ = build(monkeypatch)
    client._managed_cookie_names = {COOKIE, "cf_clearance"}
    client.extra_cookies["cf_clearance"] = "deleted-clearance"
    client._http.cookies = {"oai-sc": "new-cookie"}
    assert client.refresh_session()
    assert client.session_token == ""
    assert COOKIE not in client.extra_cookies
    assert "cf_clearance" not in client.extra_cookies
    assert "original-cookie" not in client._http.headers["Cookie"]
    assert "deleted-clearance" not in client._http.headers["Cookie"]


def hydration_client(me, check):
    client = ChatGPTClient(access_token="opaque-access")
    client._http = Http()
    client._http.responses = {"/backend-api/me": me, ACCOUNTS_CHECK_PATH: check}
    return client


def test_me_401_does_not_override_authenticated_account_check():
    client = hydration_client(Response(401), Response(200, {
        "accounts": {"default": {"account": {"account_id": "acct-real"}}},
    }))
    client.hydrate()
    assert client.account_id == "acct-real"
    assert client._http.headers["chatgpt-account-id"] == "acct-real"


@pytest.mark.parametrize("status", [403, 503])
def test_hydration_reports_actual_non_auth_failure(status):
    client = hydration_client(Response(500), Response(status))
    with pytest.raises(DomainError) as error:
        client.hydrate()
    assert error.value.code is ErrorCode.CHECKOUT_UPSTREAM_ERROR
    assert str(status) in error.value.message


def test_me_user_id_is_not_sent_as_account_id():
    client = hydration_client(Response(200, {"id": "user-fixture"}), Response(200, {
        "accounts": {"acct-keyed": {"account": {"account_id": "acct-personal"}}},
    }))
    client.hydrate()
    assert client.account_id == "acct-personal"


def test_authenticated_empty_account_payload_is_not_expired_session():
    client = hydration_client(Response(200), Response(200))
    with pytest.raises(DomainError) as error:
        client.hydrate()
    assert error.value.code is ErrorCode.CHECKOUT_UPSTREAM_ERROR
    assert "account_id" in error.value.message


def test_chunked_cookie_export_keeps_one_coherent_cookie_family():
    raw = json.dumps({"accessToken": "fixture-access", "cookies": {
        COOKIE + ".1": "part-b", COOKIE + ".0": "part-a", "oai-did": "fixture-device",
    }})
    bundle = parse_session_bundle(raw)
    client = ChatGPTClient.from_raw_session(raw)
    assert bundle.session_token == "part-apart-b"
    assert COOKIE not in bundle.cookies
    assert COOKIE + ".0=part-a" in client._cookie_header()
    assert COOKIE + ".1=part-b" in client._cookie_header()
    assert COOKIE + "=" not in client._cookie_header()


def test_explicit_token_replaces_conflicting_cookie_chunks():
    raw = json.dumps({"accessToken": "fixture-access", "sessionToken": "chosen-token", "cookies": {
        COOKIE + ".0": "old-a", COOKIE + ".1": "old-b",
    }})
    client = ChatGPTClient.from_raw_session(raw)
    assert client._cookie_header().count(COOKIE) == 1
    assert COOKIE + "=chosen-token" in client._cookie_header()
    assert "old-a" not in client._cookie_header()


def test_cookie_rotation_to_chunks_survives_session_roundtrip(monkeypatch):
    client, _ = build(monkeypatch)
    client._managed_cookie_names = {COOKIE}
    client._http.cookies = {COOKIE + ".0": "rotated-a", COOKIE + ".1": "rotated-b"}
    assert client.refresh_session()
    assert client.session_token == "rotated-arotated-b"
    assert COOKIE not in client.extra_cookies
    restored = ChatGPTClient.from_raw_session(client.export_session())
    assert restored._cookie_header() == client._cookie_header()
    assert restored.session_token == client.session_token


def test_removed_cookie_chunks_are_not_recreated(monkeypatch):
    client, _ = build(monkeypatch)
    client.extra_cookies = {COOKIE + ".0": "old-a", COOKIE + ".1": "old-b"}
    client.session_token = "old-aold-b"
    client._managed_cookie_names = set(client.extra_cookies)
    client._http.cookies = {"oai-sc": "fresh"}
    assert client.refresh_session()
    assert client.session_token == ""
    assert COOKIE not in client._cookie_header()


def test_real_curl_cookie_jar_rotation_and_deletion(monkeypatch):
    client = ChatGPTClient.from_raw_session(json.dumps({
        "accessToken": jwt("acct-old"), "sessionToken": "old-cookie", "deviceId": "fixture-device",
    }))
    http = client.http
    try:
        http.cookies.set(COOKIE, "new-cookie", domain="chatgpt.com")
        monkeypatch.setattr(http, "get", lambda *args, **kwargs: Response(200, {"accessToken": jwt("acct-new")}))
        assert client.refresh_session()
        assert client.session_token == "new-cookie"
        assert "new-cookie" in http.headers["Cookie"]
        http.cookies.delete(COOKIE, domain="chatgpt.com")
        client._merge_cookies()
        assert client.session_token == ""
        assert "new-cookie" not in http.headers["Cookie"]
    finally:
        client.close()


@pytest.mark.parametrize("malformed", [False, True])
def test_invalid_refresh_response_is_not_session_expiry(monkeypatch, malformed):
    client, _ = build(monkeypatch, refresh_payload=["unexpected-array"])
    if malformed:
        class BadResponse:
            status_code = 200
            def json(self):
                raise ValueError("intermediary HTML")
        monkeypatch.setattr(client._http, "get", lambda *args, **kwargs: BadResponse())
    with pytest.raises(DomainError) as error:
        client.create_checkout(plan="plus", country="US")
    assert error.value.code is ErrorCode.CHECKOUT_UPSTREAM_ERROR
    assert error.value.detail["refresh"] == "invalid_response"
    assert client.access_token == jwt("acct-old")
    assert len(client._http.posts) == 1


@pytest.mark.parametrize("same_account", [False, True])
def test_bootstrap_401_validates_existing_checkout_owner(monkeypatch, same_account):
    account = "acct-old" if same_account else "acct-new"
    client, _ = build(monkeypatch, statuses=(200,), refresh_payload={"accessToken": jwt(account)})
    original_post = client._http.post
    def post(*args, **kwargs):
        response = original_post(*args, **kwargs)
        response.payload.pop("publishable_key", None)
        return response
    monkeypatch.setattr(client._http, "post", post)
    path = "/backend-api/payments/stripe_client_bootstrap"
    client._http.responses[path] = [Response(401), Response(200, {"publishable_key": "pk_test_fixture"})]
    if same_account:
        result = client.create_checkout(plan="plus", country="US")
        assert result.publishable_key == "pk_test_fixture"
        assert len([url for url in client._http.gets if url.endswith(path)]) == 2
    else:
        with pytest.raises(DomainError) as error:
            client.create_checkout(plan="plus", country="US")
        assert error.value.code is ErrorCode.CHECKOUT_UPSTREAM_ERROR
        assert "账号" in error.value.message
        assert len([url for url in client._http.gets if url.endswith(path)]) == 1
    assert len(client._http.posts) == 1
