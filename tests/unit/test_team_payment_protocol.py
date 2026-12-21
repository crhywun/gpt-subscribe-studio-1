"""Team 独立协议：建单 5 步 + 付款 8 步，全部按 12-18 抓包时序断言（离线 fixture）。"""
from __future__ import annotations

import json
import uuid
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

import pytest

from gss_core.har_device import DeviceProfile
from gss_core.team_payment_protocol import (
    CREATE_STEPS,
    PAY_STEPS,
    TeamPaymentProtocol,
    create_team_checkout,
    team_protocol_enabled,
)

CID = "oaics_teamprotofixture"
WS = "workspace_teamproto_fixture"
BUYER = "acct_fixture"
PK = "pk_live_fixture"
PROC = "openai_llc"
RETURN = (f"https://chatgpt.com/payments/success-team?stripe_session_id={CID}"
          f"&account_id={WS}&processor_entity={PROC}")
TERMS = {"workspace_name": "Fixture Team", "seat_quantity": 1, "price_interval": "month",
         "billing_country": "EG"}

CARD = {"number": "4242 4242 4242 4242", "cvc": "123", "exp_month": "12", "exp_year": "2040"}
BILLING = {"name": "Fixture Holder", "email": "fixture@example.test", "line1": "1921 SW Miles St",
           "city": "Portland", "state": "OR", "postal_code": "97219", "country": "US"}


class FakeResp:
    def __init__(self, payload, status=200):
        self.status_code = status
        self._payload = payload
        self.content = b"{}" if payload is not None else b""
        self.text = json.dumps(payload) if payload is not None else ""

    def json(self):
        return self._payload


def page(*, seats=1, amount=92000, country="EG", status="open", payment_status="unpaid",
         billing_currency="EGP", min_seats=1):
    return {
        "checkout_session_id": CID, "publishable_key": PK, "processor_entity": PROC,
        "checkout_ui_mode": "custom", "requires_manual_approval": True,
        "plan_name": "chatgptteamplan", "customer_session_client_secret": "cuss_fixture",
        "confirm_return_url": RETURN,
        "billing_details": {"country": country, "currency": billing_currency},
        "business_checkout_context": {"workspace_name": TERMS["workspace_name"],
                                      "existing_workspace_id": None},
        "business_minimum_seats": min_seats, "business_maximum_seats": 200,
        "allowed_billing_intervals": ["month", "year"],
        "payment_method_types": ["link", "card"],
        "status": status, "payment_status": payment_status,
        "checkout_state": {
            "id": CID, "currency": "egp",
            "lineItems": [{"quantity": seats, "recurring": {"interval": "month"},
                           "seatType": "default", "lineRole": "recurring",
                           "subtotal": {"minorUnitsAmount": 115000}}],
            "total": {"total": {"minorUnitsAmount": amount}},
        },
    }


class FakeWeb:
    """Records every chatgpt.com / api.stripe.com call with the path and body."""

    def __init__(self, scenario):
        self.s = scenario
        self.calls = []

    def request(self, method, url, **kwargs):
        return self._handle(method, url, kwargs)

    def get(self, url, **kwargs):
        return self._handle("GET", url, kwargs)

    def post(self, url, **kwargs):
        return self._handle("POST", url, kwargs)

    def close(self):
        pass

    def _handle(self, method, url, kw):
        s = self.s
        route = urlsplit(url).path
        s.seq.append((method, route))
        if url.startswith("https://api.stripe.com"):
            form = parse_qs(kw.get("content") or "")
            if method == "POST":
                s.forms.append((route, form))
            if route == "/v1/elements/sessions":
                q = kw.get("params") or {}
                s.elements_params.append(q)
                return FakeResp({"customer": {"customer_session": {"customer": "cus_fixture"}},
                                 "session_id": "elements_session_fixture",
                                 "config_id": "cfg_fixture",
                                 "passive_captcha": {"site_key": "sk_fixture", "rqdata": "rq_fixture"}})
            if route == "/v1/confirmation_tokens":
                return FakeResp({"id": "ctoken_fixture",
                                 "payment_method_preview": {"id": "pm_fixture"}})
            if route == f"/v1/payment_intents/pi_fixture/confirm":
                return FakeResp(s.intent_confirm_payload)
            raise AssertionError(route)
        body = kw.get("json")
        params = kw.get("params") or {}
        hdrs = kw.get("headers") or {}
        self.calls.append({"method": method, "route": route, "body": body, "params": params,
                           "headers": hdrs})
        if method == "POST" and route == "/backend-api/payments/checkout":
            return FakeResp(page(seats=5, amount=655500, country="EG", min_seats=None))
        if method == "GET" and route == f"/backend-api/payments/checkout/{PROC}/{CID}":
            return FakeResp(page(seats=s.seats, amount=s.amount, country=s.page_country))
        if method == "POST" and route == "/backend-api/payments/checkout/update":
            s.seats = body["seat_quantity"]
            s.amount = 104880 if s.seats == 1 else s.amount
            return FakeResp({"success": True, "checkout_session": page(seats=s.seats, amount=s.amount)})
        if method == "POST" and route == "/backend-api/payments/checkout/taxes":
            s.amount = 92000 if s.seats == 1 else s.amount
            return FakeResp({"checkout_session": page(seats=s.seats, amount=s.amount, country="US")})
        if method == "POST" and route == "/backend-api/payments/checkout/update_tax_id":
            return FakeResp({"success": True,
                             "checkout_session": page(seats=s.seats, amount=s.amount, country="US")})
        if method == "POST" and route == "/backend-api/payments/checkout/confirm":
            return FakeResp(s.confirm_payload)
        if method == "GET" and route == "/payments/success-team.data":
            s.loaders.append(params.get("_routes"))
            return FakeResp({"ok": True})
        if method == "GET" and route == "/backend-api/accounts/business_workspace_provisioning":
            return FakeResp({"status": "succeeded", "workspace_id": WS, "checkout_session_id": CID})
        if method == "GET" and route == "/payments/success-team":
            return FakeResp({})
        raise AssertionError((method, route, kw))


class Scenario:
    def __init__(self):
        self.calls = []
        self.seq = []
        self.forms = []
        self.elements_params = []
        self.loaders = []
        self.sentinels = []
        self.seats = 5
        self.amount = 655500
        self.page_country = "EG"
        self.confirm_payload = {"status": "success", "type": "payment_intent",
                                "client_secret": "pi_fixture_secret_fixture",
                                "confirm_return_url":
                                    "https://chatgpt.com/checkout/verify?stripe_session_id=" + CID
                                    + "&processor_entity=" + PROC
                                    + "&source=chatgpt_web_merged&account_id=" + WS}
        self.intent_confirm_payload = {"id": "pi_fixture", "status": "succeeded",
                                       "amount": 92000, "currency": "egp"}
        self.accounts = {"accounts": {WS: {"account": {"account_id": WS, "name": TERMS["workspace_name"],
                                                       "plan_type": "team", "is_deactivated": False},
                                            "entitlement": {"subscription_plan": "chatgptteamplan",
                                                            "has_active_subscription": True,
                                                            "is_delinquent": False}}}}


class FakeClient:
    access_token = "fixture_token"
    account_id = BUYER
    device_id = "did_fixture"
    proxy = None
    timeout = 30.0
    extra_cookies: dict = {}
    session_token = ""
    sentinel_token = ""
    sentinel_so = ""
    attestation = ""
    client_build_number = "1"
    client_version = "1"
    oai_session_id = ""

    def __init__(self):
        self.browser_identity = {
            "ua": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"),
            "locale": "en-US", "timezone": "Asia/Tokyo", "languages": ["en-US", "en"],
            "platform": "MacIntel", "accept_language": "en-US,en;q=0.9",
            "screen_w": 1440, "screen_h": 900, "avail_h": 860, "cores": 8, "dpr": 2,
            "client_hints": {"sec-ch-ua": '"Google Chrome";v="159"', "sec-ch-ua-mobile": "?0",
                             "sec-ch-ua-platform": '"macOS"'},
        }
        self.exchanged = []
        self.accounts = None

    def apply_region_defaults(self, country):
        pass

    def use_browser_defaults(self, defaults):
        pass

    def preflight_browser(self):
        return {}

    def mint_sentinel(self, *, flow, page_url=""):
        self._scenario.sentinels.append(flow)

    def team_accounts_payload(self):
        return json.loads(json.dumps(self.accounts or {}))

    def exchange_team_workspace(self, workspace_id):
        self.exchanged.append(workspace_id)
        self.account_id = workspace_id
        return {}

    def retrieve_stripe_intent(self, **kwargs):
        return dict(self._scenario.intent_read_payload)


@pytest.fixture
def scenario(monkeypatch):
    s = Scenario()
    s.intent_read_payload = {"id": "pi_fixture", "status": "succeeded",
                             "amount": 92000, "currency": "egp"}
    monkeypatch.setattr("gss_core.team_payment_protocol.device_for_account",
                        lambda key, country: DeviceProfile.random(country=country, seed="fixture"))
    monkeypatch.setattr("gss_core.team_payment_protocol._new_session",
                        lambda client, device, timeout, stripe: s.web)
    s.web = FakeWeb(s)
    s.client = FakeClient()
    s.client._scenario = s
    s.client.accounts = s.accounts
    s.terms = team_terms_copy()
    s.spec = {"plan": "team", "account_id": BUYER, "checkout_id": CID,
              "checkout_url": f"https://chatgpt.com/checkout/{PROC}/{CID}", "publishable_key": PK,
              "currency": "EGP", "country": "EG", "processor": PROC,
              "expected_amount": "920.00", "expected_currency": "EGP",
              "team_terms": dict(TERMS),
              "team_context": {"checkout_id": CID, "account_id": BUYER,
                               "existing_account_ids": [BUYER, "old_ws_fixture"],
                               "workspace_id": WS, "terms": dict(TERMS), "tax_country": "US",
                               "quote": {"amount_minor": 92000, "currency": "EGP",
                                         "seat_quantity": 1, "price_interval": "month"}},
              "confirm_return_url": RETURN, "customer_session_client_secret": "cuss_fixture"}
    return s


def team_terms_copy():
    return {"workspace_name": "Fixture Team", "seat_quantity": 1, "price_interval": "month",
            "billing_country": "EG"}


def test_team_protocol_switch_defaults_legacy(monkeypatch):
    monkeypatch.delenv("GSS_TEAM_PROTOCOL", raising=False)
    assert team_protocol_enabled() is False
    monkeypatch.setenv("GSS_TEAM_PROTOCOL", "independent")
    assert team_protocol_enabled() is True


def test_create_team_checkout_runs_the_capture_steps(scenario):
    s = scenario
    created = create_team_checkout(
        s.client, country="EG", currency="EGP", workspace_name="Fixture Team",
        price_interval="month", billing=dict(BILLING), seat_quantity=1,
        promo_code="FIXTURE20",
        team_context={"account_id": BUYER, "existing_account_ids": [BUYER, "old_ws_fixture"],
                      "terms": dict(TERMS)})
    assert s.seq == [
        ("POST", "/backend-api/payments/checkout"),
        ("GET", f"/backend-api/payments/checkout/{PROC}/{CID}"),
        ("POST", "/backend-api/payments/checkout/update"),
        ("GET", "/v1/elements/sessions"),
        ("POST", "/backend-api/payments/checkout/taxes"),
        ("GET", "/v1/elements/sessions"),
        ("POST", "/backend-api/payments/checkout/update_tax_id"),
    ]
    assert CREATE_STEPS == ["create", "read", "update", "elements", "taxes", "elements",
                            "update_tax_id"]
    assert created.amount == Decimal("920") and created.currency == "EGP"
    assert created.team_context["quote"]["amount_minor"] == 92000
    assert created.team_context["customer_id"] == "cus_fixture"
    assert created.team_context["elements_session_id"] == "elements_session_fixture"
    assert created.team_context["passive_captcha"]["site_key"] == "sk_fixture"
    assert s.seats == 1 and s.amount == 92000
    create_body = s.web.calls[0]["body"]
    assert create_body["team_plan_data"]["seat_quantity"] == 5
    assert create_body["promo_code"] == "FIXTURE20"
    assert create_body["billing_details"] == {"country": "EG", "currency": "EGP"}
    assert "x-openai-codex-checkout-view" not in s.web.calls[0]["headers"]
    assert s.web.calls[1]["headers"].get("x-openai-codex-checkout-view") == "1"
    assert s.web.calls[0]["headers"].get("oai-client-session")
    assert s.sentinels == ["chatgpt_checkout"]
    update_body = s.web.calls[2]["body"]
    assert update_body["seat_quantity"] == 1 and update_body["promo_code"] == "FIXTURE20"
    assert "promo_campaign" not in update_body
    taxes_body = s.web.calls[3]["body"]
    assert taxes_body["billing_country"] == "US" and taxes_body["currency"] == "egp"
    assert s.elements_params[0]["deferred_intent[amount]"] == "104880"
    assert "session_id" not in s.elements_params[0]
    assert s.elements_params[0]["currency"] == "egp"
    assert s.elements_params[1]["deferred_intent[amount]"] == "92000"
    assert s.elements_params[1]["session_id"] == "elements_session_fixture"
    assert "currency" not in s.elements_params[1]


def test_payment_runs_capture_order_and_settles(scenario, monkeypatch):
    s = scenario
    s.seats, s.amount, s.page_country = 1, 92000, "US"
    monkeypatch.setattr("gss_core.team_payment_protocol.sentinel_ping", lambda *a, **k: None)
    monkeypatch.setattr("gss_core.team_payment_protocol.solver_control_url", lambda: "")
    engine = TeamPaymentProtocol(client=s.client, context={}, spec=s.spec, card=CARD,
                                 billing=BILLING, read_only=False)
    engine.expected_amount_minor = 92000
    result = engine.pay()
    assert result.state == "paid" and result.intent_status == "succeeded"

    # 请求顺序：read → (此 fixture 无建单 elements 证据，补一次 elements) → ctoken → confirm → intent → settle
    assert s.seq[:4] == [
        ("GET", f"/backend-api/payments/checkout/{PROC}/{CID}"),
        ("GET", "/v1/elements/sessions"),
        ("POST", "/v1/confirmation_tokens"),
        ("POST", "/backend-api/payments/checkout/confirm"),
    ]
    assert s.seq[4] == ("POST", "/v1/payment_intents/pi_fixture/confirm")
    assert s.seq[5:] == [
        ("GET", "/payments/success-team.data"),
        ("GET", "/payments/success-team.data"),
        ("GET", "/backend-api/accounts/business_workspace_provisioning"),
        ("GET", "/payments/success-team"),
    ]
    assert [r for r, _ in s.forms] == ["/v1/confirmation_tokens",
                                       "/v1/payment_intents/pi_fixture/confirm"]
    assert s.sentinels == ["checkout_session_approval", "chatgpt_checkout", "checkout_session_approval"]
    assert s.loaders == ["authenticate", "business-checkout-success.route"]
    assert s.client.exchanged == [WS]

    confirm = next(c["body"] for c in s.web.calls if c["route"].endswith("/checkout/confirm"))
    attempt = confirm.pop("checkout_attempt_id")
    assert uuid.UUID(attempt).version == 4
    assert confirm == {"checkout_session_id": CID, "save_payment_method_for_reuse": True,
                       "confirm_token": "ctoken_fixture", "selected_payment_method_type": "card"}
    ctoken_form = [f for r, f in s.forms if r == "/v1/confirmation_tokens"][0]
    assert ctoken_form["payment_method_data[guid]"] == ["NA"]
    assert ctoken_form["payment_method_data[muid]"] == ["NA"]
    assert ctoken_form["payment_method_data[sid]"] == ["NA"]
    assert not any("email" in k for k in ctoken_form)
    intent_form = [f for r, f in s.forms if r == "/v1/payment_intents/pi_fixture/confirm"][0]
    assert intent_form["confirmation_token"] == ["ctoken_fixture"]
    assert intent_form["client_secret"] == ["pi_fixture_secret_fixture"]
    assert "expand[]" not in intent_form


def test_payment_uses_creation_elements_and_matches_capture_order(scenario, monkeypatch):
    """建单已做 elements/taxes/update_tax_id：付款直接 read → ctoken → …（对齐抓包 7604 起）。"""
    s = scenario
    s.seats, s.amount, s.page_country = 1, 92000, "US"
    monkeypatch.setattr("gss_core.team_payment_protocol.sentinel_ping", lambda *a, **k: None)
    monkeypatch.setattr("gss_core.team_payment_protocol.solver_control_url", lambda: "")
    monkeypatch.setattr(TeamPaymentProtocol, "_solve_captcha", lambda self: "hcaptcha_fixture")
    spec = dict(s.spec)
    spec["team_context"] = dict(spec["team_context"], customer_id="cus_fixture",
                                elements_session_id="elements_session_fixture",
                                elements_config_id="cfg_fixture",
                                passive_captcha={"site_key": "sk_fixture", "rqdata": "rq_fixture"})
    engine = TeamPaymentProtocol(client=s.client, context={}, spec=spec, card=CARD,
                                 billing=BILLING, read_only=False)
    engine.expected_amount_minor = 92000
    result = engine.pay()
    assert result.state == "paid"
    assert s.seq[0] == ("GET", f"/backend-api/payments/checkout/{PROC}/{CID}")
    assert ("GET", "/v1/elements/sessions") not in s.seq
    assert s.seq[1:3] == [("POST", "/v1/confirmation_tokens"),
                          ("POST", "/backend-api/payments/checkout/confirm")]
    ctoken_form = s.forms[0][1]
    assert ctoken_form["client_context[customer]"] == ["cus_fixture"]
    assert ctoken_form["client_attribution_metadata[elements_session_id]"] == ["elements_session_fixture"]
    assert ctoken_form["payment_method_data[radar_options][hcaptcha_token]"]
    assert PAY_STEPS == ["read", "ctoken", "sentinel:approval", "sentinel:checkout", "confirm",
                         "sentinel:approval", "intent_confirm"]


def test_quote_mismatch_pends_before_elements(scenario, monkeypatch):
    s = scenario
    s.seats, s.amount, s.page_country = 1, 92000, "US"
    monkeypatch.setattr("gss_core.team_payment_protocol.sentinel_ping", lambda *a, **k: None)
    monkeypatch.setattr("gss_core.team_payment_protocol.solver_control_url", lambda: "")
    engine = TeamPaymentProtocol(client=s.client, context={}, spec=s.spec, card=CARD,
                                 billing=BILLING, read_only=False)
    engine.expected_amount_minor = 131100
    result = engine.pay()
    assert result.state == "pending"
    assert not s.forms and not s.sentinels
    assert [c["route"] for c in s.web.calls] == [f"/backend-api/payments/checkout/{PROC}/{CID}"]


def test_decline_is_terminal_and_not_retried(scenario, monkeypatch):
    s = scenario
    s.seats, s.amount, s.page_country = 1, 92000, "US"
    monkeypatch.setattr("gss_core.team_payment_protocol.sentinel_ping", lambda *a, **k: None)
    monkeypatch.setattr("gss_core.team_payment_protocol.solver_control_url", lambda: "")
    s.intent_confirm_payload = {"error": {
        "code": "card_declined", "decline_code": "card_velocity_exceeded",
        "message": "Your card was declined.", "charge": "ch_fixture",
        "payment_intent": {"id": "pi_fixture", "status": "requires_payment_method"}}}
    context = {}
    engine = TeamPaymentProtocol(client=s.client, context=context, spec=s.spec, card=CARD,
                                 billing=BILLING, read_only=False)
    engine.expected_amount_minor = 92000
    result = engine.pay()
    assert (result.state, result.decline_code, result.charge_id) == (
        "card_declined", "card_velocity_exceeded", "ch_fixture")
    assert context["har_terminal_result"]["state"] == "card_declined"
    before = len(s.web.calls)
    again = TeamPaymentProtocol(client=s.client, context=context, spec=s.spec, card=CARD,
                                billing=BILLING, read_only=False)
    again.expected_amount_minor = 92000
    assert again.pay().state == "card_declined" and len(s.web.calls) == before


def test_read_only_status_never_writes(scenario, monkeypatch):
    s = scenario
    s.seats, s.amount, s.page_country = 1, 92000, "US"
    context = {"intent_id": "pi_fixture", "intent_secret": "pi_fixture_secret_fixture",
               "har_write_tracking": 1, "confirmation_token": "ctoken_fixture"}
    engine = TeamPaymentProtocol(client=s.client, context=context, spec=s.spec, card=None,
                                 billing=None, read_only=True)
    result = engine.pay()
    assert result.state == "paid"
    assert all(c["method"] == "GET" for c in s.web.calls), [c["route"] for c in s.web.calls]
    assert not s.forms and not s.sentinels and not s.loaders
