"""Team Session identity through real clients and engines, with no network I/O.

Only curl sessions, solver HTTP and the Sentinel child process are replaced.
Checkout/account/Intent logic, Session export/restore, native TLS validation and
Sentinel payload construction execute normally. Every unhandled route fails.
"""
from __future__ import annotations

import base64
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
import json
import socket
import subprocess
from threading import Lock
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from curl_cffi import Curl, CurlOpt
import curl_cffi.requests
import httpx
import pytest
import requests

from gss_core.browser_identity import browser_transport
from gss_core.chatgpt import ChatGPTClient
from gss_core.har_device import DeviceProfile
from gss_core.plus_har_protocol import run_har_context
from gss_core.team_har_protocol import TeamHarProtocol

from test_team_checkout_protocol import (
    ACCOUNTS_CHECK_PATH, BUYER, CID, PK, PROCESSOR, RETURN, TERMS, UA,
    WORKSPACE, account, binding, page,
)

PROXY = "socks5h://fixture-zone-eg-sid-original150:offline@proxy.fixture.invalid:1080"
SOLVER = "http://solver.fixture.invalid"
DEVICE_ID = "team-session-device-fixture"
SESSION_ID = "team-session-id-fixture"
INTENT = "pi_team_fixture"
SECRET = INTENT + "_secret_fixture"
CHECKOUT_PATH = f"/backend-api/payments/checkout/{PROCESSOR}/{CID}"
INTENT_PATH = "/v1/payment_intents/" + INTENT
STRIPE_IDS = (
    "guid", "muid", "sid", "fingerprint_id", "stripe_js_id",
    "elements_session_id", "elements_session_config_id", "sobj_id",
    "elements_group_id", "element_ids", "frame_host", "frame_path", "frame_token",
)
HINTS = {
    "sec-ch-ua": '"Recorded Team Browser";v="150", "Chromium";v="150"',
    "sec-ch-ua-platform": '"Windows"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-full-version": '"150.0.7871.189"',
    "sec-ch-ua-platform-version": '"19.0.0"',
}
LANGUAGE = "fr-FR,fr;q=0.9,en-US;q=0.7"
CARD = {"number": "4242424242424242", "cvc": "123", "exp_month": "12", "exp_year": "2040"}
BILLING = {"name": "Offline Fixture", "email": "team@example.test", "country": "US",
           "line1": "1 Fixture Street", "city": "Portland", "state": "OR", "postal_code": "97211"}


def access_token():
    payload = {"https://api.openai.com/auth": {"chatgpt_account_id": BUYER}}
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return "fixture." + encoded + ".signature"


def raw_session(kind="full"):
    raw = {"accessToken": access_token(), "sessionToken": "offline-session-cookie",
           "deviceId": DEVICE_ID, "sessionId": SESSION_ID}
    if kind == "full":
        raw["fingerprint"] = {
            "ua": UA, "platform": "Win32", "locale": "fr-FR",
            "languages": ["fr-FR", "fr", "en-US"], "accept_language": LANGUAGE,
            "timezone": "Europe/Paris", "screen_w": 1536, "screen_h": 960,
            "avail_w": 1500, "avail_h": 900, "viewport_w": 1111, "viewport_h": 777,
            "dpr": 1.75, "cores": 6, "memory": 4, "client_hints": deepcopy(HINTS),
        }
    elif kind == "partial":
        raw["fingerprint"] = {"ua": UA}
    elif kind == "statsig":
        raw["statsigContext"] = {"userAgent": UA, "locale": "fr-FR", "deviceId": DEVICE_ID}
    else:
        assert kind == "missing"
    return json.dumps(raw)


def team_spec(*, seats=1, interval="month", amount_minor=92000):
    terms = {**TERMS, "seat_quantity": seats, "price_interval": interval}
    evidence = binding()
    evidence["terms"] = deepcopy(terms)
    evidence["quote"].update(seat_quantity=seats, price_interval=interval, amount_minor=amount_minor)
    return {"plan": "team", "account_id": BUYER, "checkout_id": CID,
            "checkout_url": f"https://chatgpt.com/checkout/{PROCESSOR}/{CID}",
            "publishable_key": PK, "currency": "EGP", "country": "EG", "processor": PROCESSOR,
            "amount": Decimal(amount_minor) / 100, "expected_amount": Decimal(amount_minor) / 100,
            "expected_currency": "EGP", "team_terms": terms, "team_context": evidence,
            "customer_session_client_secret": "cuss_team_fixture", "confirm_return_url": RETURN}


def legacy_device():
    old = DeviceProfile.random(country="US", seed="old-team-cache", os_key="linux")
    return replace(old, ua=old.ua.replace(old.chrome_build, "136.0.7103.92"),
                   chrome_build="136.0.7103.92", chrome_major="136", impersonate="chrome136",
                   recorded_client_hints={"sec-ch-ua": '"Chromium";v="136"',
                                          "sec-ch-ua-platform": '"Linux"', "sec-ch-ua-mobile": "?0"})


def recovered_context(old):
    return {"har_device": old.to_dict(), "plan": "team", "checkout_id": CID, "account_id": BUYER,
            "publishable_key": PK, "processor": PROCESSOR, "currency": "EGP",
            "team_terms": deepcopy(TERMS), "team_context": binding(), "team_workspace_id": WORKSPACE,
            "amount_minor": 92000, "customer_id": "cus_team_fixture", "payment_method_id": "pm_team_fixture",
            "intent_id": INTENT, "intent_secret": SECRET, "team_intent_bound": INTENT,
            "intent_return_url": RETURN, "confirmation_token": "ctoken_team_fixture",
            "har_write_tracking": 1, "token_started": True, "app_confirmation_started": True,
            "stripe_confirmation_started": True}


class Cookies(dict):
    def set(self, name, value, **kwargs):
        self[name] = value

    def get_dict(self, **kwargs):
        return dict(self)


class FakeSession:
    def __init__(self, backend, **options):
        self.backend, self.options = backend, options
        self.headers, self.cookies = httpx.Headers(), Cookies()
        self.proxies, self.trust_env, self.closed = {}, True, False

    def request(self, method, url, **kwargs):
        assert not self.closed
        headers = httpx.Headers(self.headers)
        headers.update(kwargs.get("headers") or {})
        call = {"method": method.upper(), "url": url, "path": urlsplit(url).path,
                "headers": dict(headers), "options": deepcopy(self.options),
                "proxies": deepcopy(self.proxies), "trust_env": self.trust_env,
                "json": deepcopy(kwargs.get("json")), "params": deepcopy(kwargs.get("params")),
                "content": kwargs.get("content") or kwargs.get("data") or ""}
        self.backend.calls.append(call)
        return self.backend.respond(call)

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)

    def close(self):
        self.closed = True


class OfflineTeam:
    def __init__(self):
        self.sessions, self.calls, self.solves, self.preflights, self.sentinels = [], [], [], [], []
        self.tax_billing_addresses = []
        self.context = {}
        self.current = page()
        self.intent = {"id": INTENT, "client_secret": SECRET, "status": "requires_confirmation",
                       "customer": "cus_team_fixture", "payment_method": "pm_team_fixture",
                       "amount": 92000, "currency": "egp"}
        self.unit_amount = 92000
        self.on_update = None
        self.unhandled = []

    def session(self, **options):
        session = FakeSession(self, **options)
        self.sessions.append(session)
        return session

    def respond(self, call):
        method, route = call["method"], call["path"]
        host = urlsplit(call["url"]).hostname
        assert host in {"chatgpt.com", "api.stripe.com"}
        if method == "GET" and route == "/":
            return httpx.Response(200, text="<html>offline fixture</html>")
        if method == "GET" and route == "/api/auth/session":
            return httpx.Response(200, json={"accessToken": access_token()})
        if method == "GET" and route == ACCOUNTS_CHECK_PATH:
            return httpx.Response(200, json={"accounts": {BUYER: account(BUYER),
                "old_team_fixture": account("old_team_fixture", plan="team", active=True)}})
        if method == "GET" and route == CHECKOUT_PATH:
            assert call["params"] == {"supports_business_seat_offer": "true"}
            return httpx.Response(200, json=deepcopy(self.current))
        if method == "POST" and route == "/backend-api/sentinel/ping":
            return httpx.Response(200, json={"ok": True})
        if method == "POST" and route == "/backend-api/payments/checkout":
            return httpx.Response(200, json=deepcopy(self.current))
        if method == "POST" and route == "/backend-api/payments/checkout/update":
            body = call["json"]
            assert body["checkout_session_id"] == CID
            self.current = page(seats=body["seat_quantity"], interval=body["price_interval"],
                                amount=self.unit_amount * body["seat_quantity"])
            if self.on_update:
                self.on_update()
            return httpx.Response(200, json={"success": True, "checkout_session": deepcopy(self.current)})
        if method == "POST" and route in {"/backend-api/payments/checkout/taxes",
                                           "/backend-api/payments/checkout/update_tax_id"}:
            assert call["json"]["checkout_session_id"] == CID
            if route.endswith("/taxes"):
                self.tax_billing_addresses.append(deepcopy(call["json"].get("billing_address") or {}))
                self.current["billing_details"]["country"] = call["json"]["billing_country"]
            return httpx.Response(200, json={"checkout_session": deepcopy(self.current)})
        if method == "GET" and route == "/v1/elements/sessions":
            return httpx.Response(200, json={"session_id": "elements_team_fixture",
                "customer": {"id": "cus_team_fixture"},
                "passive_captcha": {"site_key": "offline_site", "rqdata": "offline_rqdata"}})
        if method == "GET" and route == INTENT_PATH:
            assert call["params"]["key"] == PK and call["params"]["client_secret"] == SECRET
            return httpx.Response(200, json=deepcopy(self.intent))
        if method == "POST" and route == "/v1/confirmation_tokens":
            assert self.context["token_started"] is True
            return httpx.Response(200, json={"id": "ctoken_team_fixture",
                "payment_method_preview": {"id": "pm_team_fixture"}})
        if method == "POST" and route == "/backend-api/payments/checkout/confirm":
            assert self.context["app_confirmation_started"] is True
            assert call["json"]["checkout_session_id"] == CID
            return httpx.Response(200, json={"status": "success", "type": "payment_intent",
                                            "client_secret": SECRET, "confirm_return_url": RETURN})
        if method == "POST" and route == INTENT_PATH + "/confirm":
            assert self.context["stripe_confirmation_started"] is True
            self.intent["status"] = "processing"
            return httpx.Response(200, json=deepcopy(self.intent))
        self.unhandled.append((method, route))
        raise AssertionError((method, route))

    def solver(self, url, **kwargs):
        assert kwargs.get("trust_env") is False
        payload = deepcopy(kwargs["json"])
        if url == SOLVER + "/preflight":
            self.preflights.append(payload)
            transport = browser_transport(payload)
            return httpx.Response(200, json={"ok": True, "browser": {
                "family": transport["family"], "major": transport["major"], "version": "150.0.7871.189"}})
        assert url == SOLVER + "/solve"
        self.solves.append(payload)
        return httpx.Response(200, json={"token": "P1_offline_team_fixture"})

    def sentinel(self, command, **kwargs):
        assert command[-1].endswith("sentinel_bridge.js")
        payload = json.loads(kwargs["input"])
        self.sentinels.append(payload)
        return SimpleNamespace(stdout=json.dumps({"main": json.dumps({"p": "offline-p", "c": "offline-c"})}).encode())

    def assert_wire_identity(self, identity):
        assert self.calls and self.sessions
        target = browser_transport(identity)["impersonate"]
        for session in self.sessions:
            assert session.options["impersonate"] == target
            assert session.options["default_headers"] is False
            assert session.options["curl_options"][CurlOpt.PROXY] == PROXY
            assert session.options["curl_options"][CurlOpt.NOPROXY] == ""
            assert session.proxies == {"http": PROXY, "https": PROXY}
            assert session.trust_env is False
        for call in self.calls:
            headers = call["headers"]
            assert headers["user-agent"] == identity["ua"]
            assert headers["accept-language"] == identity["accept_language"]
            assert {k: v for k, v in headers.items() if k.startswith("sec-ch-ua")} == identity["client_hints"]
            if call["path"].startswith("/backend-api/payments/"):
                assert headers["oai-device-id"] == DEVICE_ID
                assert headers["chatgpt-account-id"] == BUYER


@pytest.fixture(autouse=True)
def deny_external_io(monkeypatch, tmp_path):
    monkeypatch.setenv("GSS_DEVICE_STORE", str(tmp_path / "devices.json"))
    monkeypatch.setenv("GSS_HAR_TELEMETRY", "off")
    monkeypatch.setenv("GSS_LLM_SOLVER_URL", SOLVER)
    monkeypatch.setenv("GSS_SOLVER_PROXY", "http://different-sid.fixture.invalid:8080")
    monkeypatch.delenv("GSS_HAR_CAPTURE", raising=False)
    monkeypatch.setattr("gss_core.har_device._host_fingerprint", lambda: {})

    def unexpected(*args, **kwargs):
        pytest.fail("external transport or child process reached")

    monkeypatch.setattr(Curl, "perform", unexpected)
    monkeypatch.setattr(curl_cffi.requests.Session, "request", unexpected)
    monkeypatch.setattr(httpx.Client, "request", unexpected)
    monkeypatch.setattr(httpx, "post", unexpected)
    monkeypatch.setattr(requests.Session, "request", unexpected)
    monkeypatch.setattr(socket, "create_connection", unexpected)
    monkeypatch.setattr(socket.socket, "connect", unexpected)
    monkeypatch.setattr(subprocess, "run", unexpected)
    monkeypatch.setattr(subprocess, "Popen", unexpected)


@pytest.fixture
def offline(monkeypatch):
    backend = OfflineTeam()
    monkeypatch.setattr(curl_cffi.requests, "Session", backend.session)
    monkeypatch.setattr(httpx, "post", backend.solver)
    monkeypatch.setattr(subprocess, "run", backend.sentinel)
    yield backend
    assert backend.unhandled == []


@pytest.mark.parametrize("kind", ["full", "statsig"])
def test_direct_team_construction_uses_session_tls_and_hints(offline, kind):
    spec = team_spec()
    old = legacy_device()
    engine = TeamHarProtocol(session=raw_session(kind), team_terms=spec["team_terms"],
        team_context=deepcopy(spec["team_context"]), plan="team", country="EG", currency="EGP",
        account_id=BUYER, checkout_id=CID, checkout_url=spec["checkout_url"], publishable_key=PK,
        proxy=PROXY, processor=PROCESSOR, device=old, read_only=True)
    try:
        assert engine.pay().state == "pending"
        assert type(engine.client) is ChatGPTClient
        assert engine.device.ua == engine.client.ua == UA
        assert engine.device.impersonate == "chrome150"
        identity = engine.client.browser_identity
        assert engine.device.browser_identity() == {key: value for key, value in identity.items() if key != "device_id"}
        assert engine.client.oai_session_id == SESSION_ID
        assert {key: engine.device.to_dict()[key] for key in STRIPE_IDS} == {
            key: old.to_dict()[key] for key in STRIPE_IDS}
        if kind == "full":
            assert identity["client_hints"] == HINTS
            assert identity["accept_language"] == LANGUAGE
        offline.assert_wire_identity(identity)
        assert offline.solves == offline.preflights == offline.sentinels == []
        assert all(call["method"] == "GET" for call in offline.calls)
    finally:
        engine.close()


@pytest.mark.parametrize("status, expected_state", [
    ("processing", "pending"), ("requires_confirmation", "pending"),
    ("requires_action", "challenge_required"), ("succeeded", "pending"),
])
def test_team_readonly_restore_replaces_136_and_keeps_financial_bindings(offline, status, expected_state):
    client = ChatGPTClient.from_raw_session(raw_session(), proxy=PROXY)
    old = legacy_device()
    context = recovered_context(old)
    frozen = deepcopy(context)
    offline.intent["status"] = status
    try:
        result = run_har_context(client, context, team_spec(), read_only=True)
        assert (result["state"], result["stage"], result["intent_status"]) == (expected_state, "payment", status), result
        restored = DeviceProfile.from_dict(context["har_device"])
        assert restored.ua == UA and restored.impersonate == "chrome150"
        assert restored.client_hint_headers() == HINTS
        assert {key: context["har_device"][key] for key in STRIPE_IDS} == {
            key: frozen["har_device"][key] for key in STRIPE_IDS}
        for key, value in frozen.items():
            if key != "har_device":
                assert context[key] == value, key
        assert client.proxy == PROXY and client.oai_session_id == SESSION_ID
        offline.assert_wire_identity(client.browser_identity)
        assert offline.preflights == offline.solves == offline.sentinels == []
        assert all(call["method"] == "GET" for call in offline.calls)
        assert "team_completion_started" not in context
    finally:
        client.close()


@pytest.mark.parametrize("kind", ["missing", "partial"])
@pytest.mark.parametrize("seats, interval", [(1, "month"), (3, "year")])
def test_team_creation_exports_one_completed_identity_across_terms_taxes_and_api_restore(offline, monkeypatch, kind, seats, interval):
    from gss_api.routers import orders, protocol_cards

    client = ChatGPTClient.from_raw_session(raw_session(kind), proxy=PROXY)
    offline.current = page(seats=5, amount=460000)
    offline.unit_amount = 92000 if interval == "month" else 1104000
    snapshots = []

    def after_update():
        snapshots.append(client.browser_identity)
        client.apply_region_defaults("JP")
        assert client.browser_identity == snapshots[-1]

    offline.on_update = after_update
    try:
        created = client.create_checkout(plan="team", country="EG", workspace_name=TERMS["workspace_name"],
            seat_quantity=seats, price_interval=interval, promo_code=TERMS["promo_code"])
        identity = client.browser_identity
        assert snapshots == [identity]
        assert json.loads(created.refreshed_session)["fingerprint"] == identity
        assert created.team_context["quote"] == {"amount_minor": offline.unit_amount * seats,
            "currency": "EGP", "seat_quantity": seats, "price_interval": interval}
        bodies = {call["path"]: call["json"] for call in offline.calls if call["json"]}
        # Create uses the platform floor; the same checkout is then updated to the request.
        assert bodies["/backend-api/payments/checkout"]["team_plan_data"]["seat_quantity"] == max(2, seats)
        assert bodies["/backend-api/payments/checkout/update"]["seat_quantity"] == seats
        assert bodies["/backend-api/payments/checkout/update"]["price_interval"] == interval
        assert bodies["/backend-api/payments/checkout/taxes"]["checkout_session_id"] == CID
        assert identity["ua"].find("Chrome/150.") > 0
        assert identity["locale"] and identity["timezone"]

        view = SimpleNamespace()
        order = SimpleNamespace(id="offline-team-order", amount=None)
        secrets = SimpleNamespace(session=raw_session(kind), account_id=BUYER, proxy="")
        saved = []
        monkeypatch.setattr(orders, "store", SimpleNamespace(view=lambda order_id: view))
        monkeypatch.setattr(orders, "vault", SimpleNamespace(get=lambda order_id: secrets,
            put=lambda order_id, value: saved.append((order_id, value))))
        checkout = SimpleNamespace(**{**vars(created), "billing": {"country": "EG"}, "effective_proxy": PROXY})
        orders._store_checkout(order, checkout, "http://unused-fallback.fixture.invalid")
        assert saved == [(order.id, secrets)]
        assert secrets.session == created.refreshed_session and secrets.proxy == PROXY
        assert secrets.team_context == created.team_context

        spec = team_spec(seats=seats, interval=interval, amount_minor=offline.unit_amount * seats)
        spec["team_context"] = deepcopy(created.team_context)
        context = {"operation_lock": Lock()}
        previous = len(offline.calls)
        sentinel_count = len(offline.sentinels)
        for _ in range(2):
            result = protocol_cards._run(secrets, context, spec, read_only=True)
            assert (result["state"], result["stage"]) == ("pending", "checkout"), result
            restored = DeviceProfile.from_dict(context["har_device"])
            assert restored.browser_identity() == {key: value for key, value in identity.items() if key != "device_id"}
            assert context["team_context"] == created.team_context
            assert context["team_workspace_id"] == WORKSPACE
        assert len(offline.sentinels) == sentinel_count
        assert offline.preflights == offline.solves == []
        assert all(call["method"] == "GET" for call in offline.calls[previous:])
        offline.assert_wire_identity(identity)
        assert all(payload["identity"] == identity for payload in offline.sentinels)
    finally:
        client.close()


def test_team_solver_version_mismatch_stops_before_account_or_financial_io(offline, monkeypatch):
    client = ChatGPTClient.from_raw_session(raw_session(), proxy=PROXY)
    context = recovered_context(legacy_device())
    frozen = deepcopy(context)

    def wrong_version(url, **kwargs):
        assert url == SOLVER + "/preflight"
        offline.preflights.append(deepcopy(kwargs["json"]))
        return httpx.Response(200, json={"ok": True, "browser": {
            "family": "chromium", "major": 136, "version": "136.0.7103.92"}})

    monkeypatch.setattr(httpx, "post", wrong_version)
    try:
        result = run_har_context(client, context, team_spec(), card=CARD, billing=BILLING)
        assert (result["state"], result["stage"]) == ("unknown", "payment"), result
        assert offline.calls == offline.sessions == offline.solves == offline.sentinels == []
        assert len(offline.preflights) == 1
        assert offline.preflights[0]["ua"] == UA
        assert offline.preflights[0]["client_hints"] == HINTS
        assert offline.preflights[0]["proxy"] == PROXY
        for key, value in frozen.items():
            assert context[key] == value, key
    finally:
        client.close()


@pytest.mark.parametrize("changed", ["checkout", "workspace", "seats", "key", "currency", "quote", "intent"])
def test_team_identity_overlay_keeps_original_financial_guards(offline, changed):
    client = ChatGPTClient.from_raw_session(raw_session(), proxy=PROXY)
    context = recovered_context(legacy_device())
    frozen = deepcopy(context)
    spec = team_spec()
    if changed == "checkout":
        spec["checkout_id"] = "oaics_other_fixture"
    elif changed == "workspace":
        spec["team_context"]["workspace_id"] = "workspace_other_fixture"
    elif changed == "seats":
        spec["team_terms"]["seat_quantity"] = 2
    elif changed == "key":
        spec["publishable_key"] = "pk_test_other_fixture"
    elif changed == "currency":
        spec["currency"] = "USD"
    elif changed == "quote":
        offline.current["checkout_state"]["total"]["total"]["minorUnitsAmount"] = 92001
    else:
        offline.intent["id"] = "pi_other_fixture"
    try:
        result = run_har_context(client, context, spec, read_only=True)
        assert (result["state"], result["stage"]) == ("unknown", "payment"), result
        for key, value in frozen.items():
            if key != "har_device":
                assert context[key] == value, key
        assert offline.solves == offline.preflights == offline.sentinels == []
        if changed in {"quote", "intent"}:
            assert all(call["method"] == "GET" for call in offline.calls)
            offline.assert_wire_identity(client.browser_identity)
        else:
            assert offline.calls == []
    finally:
        client.close()


def test_team_sentinel_and_solver_share_session_identity_original_proxy_and_stripe_ids(offline):
    client = ChatGPTClient.from_raw_session(raw_session(), proxy=PROXY)
    old = legacy_device()
    context = {"har_device": old.to_dict()}
    offline.context = context
    try:
        result = run_har_context(client, context, team_spec(), card=CARD, billing=BILLING)
        assert (result["state"], result["stage"], result["intent_status"]) == ("pending", "payment", "processing"), result
        identity = client.browser_identity
        offline.assert_wire_identity(identity)
        assert len(offline.preflights) == len(offline.solves) == 1
        assert [payload["flow"] for payload in offline.sentinels] == [
            "chatgpt_checkout", "checkout_session_approval"]
        for payload in offline.sentinels:
            assert payload["identity"] == identity
            assert payload["ua"] == identity["ua"] == UA
            assert payload["impersonate"] == "chrome150"
            assert payload["transport"] == browser_transport(identity)
            assert payload["proxy"] == PROXY
            assert payload["deviceId"] == DEVICE_ID
        for payload in offline.preflights + offline.solves:
            assert payload["proxy"] == PROXY
            for key, value in identity.items():
                if key != "device_id":  # Account device IDs stay outside Stripe browser metadata.
                    assert payload[key] == value, key
        assert offline.solves[0]["sitekey"] == "offline_site"
        assert offline.solves[0]["rqdata"] == "offline_rqdata"
        token_call = next(call for call in offline.calls if call["path"] == "/v1/confirmation_tokens")
        form = parse_qs(token_call["content"])
        assert form["client_attribution_metadata[client_session_id]"] == [old.stripe_js_id]
        assert form["payment_method_data[radar_options][hcaptcha_token]"] == ["P1_offline_team_fixture"]
        assert context["team_workspace_id"] == WORKSPACE
        assert context["checkout_id"] == CID and context["team_intent_bound"] == INTENT
        assert context["amount_minor"] == 92000 and context["currency"] == "EGP"
        for marker in ("token_started", "app_confirmation_started", "stripe_confirmation_started"):
            assert context[marker] is True
        before = len(offline.calls)
        assert run_har_context(client, context, team_spec(), read_only=True)["state"] == "pending"
        assert all(call["method"] == "GET" for call in offline.calls[before:])
        assert len(offline.preflights) == len(offline.solves) == 1
        assert len(offline.sentinels) == 2
        assert client.proxy == PROXY and client.oai_session_id == SESSION_ID
    finally:
        client.close()


def test_team_checkout_quotes_with_the_supplied_billing_address(offline):
    """The Team tax quote and the stored order address must be the same address."""
    from gss_core.chatgpt import ChatGPTClient

    billing = {"name": "Offline Fixture", "line1": "1 Fixture Street", "city": "Cairo",
               "state": "", "postal_code": "11511", "country": "EG"}
    client = ChatGPTClient.from_raw_session(raw_session("missing"), proxy=PROXY)
    created = client.create_checkout(
        plan="team", country="EG", workspace_name=TERMS["workspace_name"], seat_quantity=2,
        price_interval="month", promo_code=TERMS["promo_code"], billing=billing)
    assert offline.tax_billing_addresses, "Team checkout must price the order with an address"
    # `_taxes_body` puts the name in billing_name and always emits line2.
    fields = ("line1", "city", "state", "postal_code", "country")
    for address in offline.tax_billing_addresses:
        assert {key: address.get(key) for key in fields} == {key: billing[key] for key in fields}
        assert address.get("line2") == ""
    assert created.billing == billing
    assert created.billing == billing
