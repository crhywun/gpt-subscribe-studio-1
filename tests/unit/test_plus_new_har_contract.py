"""Offline contract for the redacted 2026-11-25 Plus capture.

Observed anchors: #71 Elements, #259 taxes, #262 tax ID, #280 CToken,
#319 merchant confirm, #328 declined PI, #332 checkout read. Standalone
Intent reads below are synthetic responses for retained binding guards;
the capture did not contain an independent Intent GET or a recovery run.
"""
from copy import deepcopy
from pathlib import Path
import runpy
import uuid
import socket
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import curl_cffi
from curl_cffi import requests
import httpx
import pytest


Scenario = runpy.run_path(str(Path(__file__).with_name("test_har_payment_recovery.py")))["RecoveryScenario"]

METHODS = ["link", "card", "paypal"]
ELEMENTS_SESSION = "elements_session_newhar_fixture"
ELEMENTS_CONFIG = "elements_config_newhar_fixture"
PM = "pm_newhar_fixture"
CHARGE = "ch_newhar_fixture"
CHECKOUT_PREFIX = "/backend-api/payments/checkout/"
TAXES = CHECKOUT_PREFIX + "taxes"
TAX_ID = CHECKOUT_PREFIX + "update_tax_id"
MERCHANT = CHECKOUT_PREFIX + "confirm"
ELEMENTS = "/v1/elements/sessions"
TOKEN = "/v1/confirmation_tokens"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    attempts = []

    def blocked(*args, **kwargs):
        attempts.append("live transport")
        raise AssertionError("Unexpected live transport in new HAR contract tests")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)
    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    monkeypatch.setattr(requests.Session, "request", blocked)
    monkeypatch.setattr(requests.AsyncSession, "request", blocked)
    monkeypatch.setattr(curl_cffi.Curl, "perform", blocked)
    monkeypatch.setattr(curl_cffi.AsyncCurl, "add_handle", blocked)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", blocked)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", blocked)
    monkeypatch.setattr(httpx, "post", blocked)
    monkeypatch.setenv("GSS_HAR_TELEMETRY", "off")
    monkeypatch.setenv("GSS_CHECKOUT_TELEMETRY_DELIVERY", "off")
    monkeypatch.delenv("GSS_HAR_CAPTURE", raising=False)
    monkeypatch.delenv("GSS_LLM_SOLVER_URL", raising=False)
    monkeypatch.delenv("GSS_SOLVER_PROXY", raising=False)
    yield
    # Payment code catches transport exceptions, so swallowed attempts also fail.
    assert not attempts, attempts


def new_capture_flow(monkeypatch, *, tax_id_quote=True, tax_id_amount=2000,
                     preview=None, error_method=None, last_error_method=None,
                     expected_method=None, payment_methods=None):
    """Build only synthetic/aliased response fields from the redacted evidence."""
    flow = Scenario(monkeypatch, minor=2000)
    flow.spec.update(currency="USD", amount="20.00", expected_amount="20.00")
    flow.state.after_confirm = "requires_payment_method"
    flow.state.reveal_intent = True
    if expected_method:
        flow.context["payment_method_id"] = expected_method

    records, elements_requests, token_bindings = [], [], []
    merchant_bodies, confirmation_forms, final_pages = [], [], []
    preview = {"customer": None} if preview is None else deepcopy(preview)
    error_method = {"id": PM, "customer": None} if error_method is None else deepcopy(error_method)
    last_error_method = deepcopy(error_method) if last_error_method is None else deepcopy(last_error_method)
    checkout_path = CHECKOUT_PREFIX + flow.spec["processor"] + "/" + flow.spec["checkout_id"]
    intent_path = f"/v1/payment_intents/{flow.intent_id}"

    def page(amount=2000):
        payload = {
            "checkout_session_id": flow.spec["checkout_id"],
            "publishable_key": flow.spec["publishable_key"],
            "processor_entity": flow.spec["processor"],
            "plan_name": "chatgptplusplan",
            "customer_session_client_secret": "cuss_fixture",
            "confirm_return_url": (
                "https://chatgpt.com/checkout/verify?"
                f"stripe_session_id={flow.spec['checkout_id']}"
                f"&processor_entity={flow.spec['processor']}&plan_type=plus"
            ),
            "status": "open",
            "payment_status": "unpaid",
            "billing_details": {"currency": "USD"},
            "checkout_state": {
                "id": flow.spec["checkout_id"],
                "currency": "usd",
                "total": {"total": {"minorUnitsAmount": amount}},
            },
            "payment_method_types": list(METHODS if payment_methods is None else payment_methods),
            "custom_payment_methods": [],
        }
        if flow.state.intent_created:
            payload["client_secret"] = flow.secret
        return payload

    original_app = flow.app.request

    def app_request(method, url, **kwargs):
        route = urlsplit(url).path
        records.append((method, route))
        response = original_app(method, url, **kwargs)
        if method == "GET" and route == checkout_path:
            response._payload = page()
            if flow.context.get("stripe_confirmation_started"):
                final_pages.append(deepcopy(response._payload))
        elif route == TAXES:
            response._payload = {"checkout_session": page()}
        elif route == TAX_ID:
            response._payload = {"success": True}
            if tax_id_quote:
                response._payload["checkout_session"] = page(tax_id_amount)
                if tax_id_quote == "partial":
                    response._payload["checkout_session"]["checkout_state"].pop("total")
                elif tax_id_quote == "missing_currency":
                    session = response._payload["checkout_session"]
                    session.pop("currency", None)
                    session["checkout_state"].pop("currency")
                    session["billing_details"].pop("currency")
        elif route == MERCHANT:
            merchant_bodies.append(deepcopy(kwargs["json"]))
            # #319 is an envelope, not a complete Stripe Intent object.
            assert set(response.json()) == {"status", "type", "client_secret", "confirm_return_url"}
        return response

    original_get = flow.stripe.get

    def stripe_get(url, **kwargs):
        route = urlsplit(url).path
        records.append(("GET", route))
        response = original_get(url, **kwargs)
        if route == ELEMENTS:
            elements_requests.append(deepcopy(kwargs["params"]))
            response._payload = {
                "session_id": ELEMENTS_SESSION,
                "config_id": ELEMENTS_CONFIG,
                "customer": {"customer_session": {"customer": "cus_fixture"}},
                "passive_captcha": {"site_key": "sitekey_fixture", "rqdata": None},
            }
        return response

    original_post = flow.stripe.post

    def stripe_post(url, **kwargs):
        route = urlsplit(url).path
        records.append(("POST", route))
        if route == TOKEN:
            token_bindings.append(deepcopy(flow.context.get("plus_token_binding")))
        response = original_post(url, **kwargs)
        if route == TOKEN:
            response._payload = {
                "id": "ctoken_fixture",
                "object": "confirmation_token",
                "payment_method_preview": deepcopy(preview),
                "payment_intent": None,
                "setup_intent": None,
                "return_url": None,
            }
        elif route == intent_path + "/confirm":
            body = kwargs.get("content") or ""
            confirmation_forms.append(parse_qs(body if isinstance(body, str) else body.decode()))
            error = {
                "type": "card_error",
                "code": "card_declined",
                "decline_code": "card_velocity_exceeded",
                "message": "Fixture card declined",
                "charge": CHARGE,
                "payment_method": deepcopy(error_method),
            }
            last_error = {**deepcopy(error), "payment_method": deepcopy(last_error_method)}
            intent = {
                "id": flow.intent_id,
                "object": "payment_intent",
                "amount": 2000,
                "currency": "usd",
                "client_secret": flow.secret,
                "status": "requires_payment_method",
                "payment_method": None,
                "next_action": None,
                "last_payment_error": last_error,
            }
            response.status_code = 402
            response._payload = {"error": {**error, "payment_intent": intent}}
        return response

    original_retrieve = flow.Client.retrieve_stripe_intent

    def retrieve(client, **kwargs):
        # Synthetic protection response: this GET was not observed in the HAR.
        records.append(("GET", intent_path))
        payload = original_retrieve(client, **kwargs)
        payload["currency"] = "usd"
        payload["amount"] = 2000
        return payload

    monkeypatch.setattr(flow.app, "request", app_request)
    monkeypatch.setattr(flow.stripe, "get", stripe_get)
    monkeypatch.setattr(flow.stripe, "post", stripe_post)
    monkeypatch.setattr(flow.Client, "retrieve_stripe_intent", retrieve)
    # Harness._radar_token is a fixed fixture stub; there is no solver request.
    return SimpleNamespace(flow=flow, records=records, elements_requests=elements_requests,
        token_bindings=token_bindings, merchant_bodies=merchant_bodies,
        confirmation_forms=confirmation_forms, final_pages=final_pages,
        checkout_path=checkout_path, intent_path=intent_path)


def token_form(case):
    return next(values for (route, _), values in case.flow.stripe.forms.items() if route == TOKEN)


def method_list(form, stem):
    return [form[f"{stem}[{index}]"] for index in range(len(METHODS))]


def install_ctoken_error(case, monkeypatch, references):
    """Synthetic CToken failure; the captured 402 belongs to Intent confirm."""
    post = case.flow.stripe.post
    payload = {"error": {
        "type": "card_error", "code": "card_declined",
        "decline_code": "card_velocity_exceeded",
        "message": "Fixture confirmation token declined",
        **deepcopy(references),
    }}

    def declined(url, **kwargs):
        response = post(url, **kwargs)
        if urlsplit(url).path == TOKEN:
            response.status_code = 402
            response._payload = deepcopy(payload)
        return response

    monkeypatch.setattr(case.flow.stripe, "post", declined)
    return payload


def test_new_capture_decline_uses_one_elements_and_preserves_original_bindings(monkeypatch):
    case = new_capture_flow(monkeypatch)
    flow = case.flow
    result = flow.run()

    assert (result["state"], result["stage"], result["code"], result["decline_code"], result["intent_status"]) == (
        "card_declined", "payment", "card_declined", "card_velocity_exceeded", "requires_payment_method")
    assert result["charge_id"] == CHARGE
    assert result["payment_method_id"] == PM
    assert len(case.elements_requests) == 1
    elements = case.elements_requests[0]
    assert elements["deferred_intent[amount]"] == "2000"
    assert elements["deferred_intent[currency]"] == "usd"
    assert "session_id" not in elements
    assert method_list(elements, "deferred_intent[payment_method_types]") == METHODS

    form = token_form(case)
    assert method_list(form, "client_context[payment_method_types]") == [[method] for method in METHODS]
    assert form["client_context[customer]"] == ["cus_fixture"]
    assert form["client_context[currency]"] == ["usd"]
    for prefix in ("client_attribution_metadata", "payment_method_data[client_attribution_metadata]"):
        assert form[f"{prefix}[elements_session_id]"] == [ELEMENTS_SESSION]
        assert form[f"{prefix}[elements_session_config_id]"] == [ELEMENTS_CONFIG]
    assert case.token_bindings[0]
    binding = deepcopy(flow.context["plus_token_binding"])
    assert binding == case.token_bindings[0]
    for key, expected in {"plan": "plus", "checkout_id": flow.spec["checkout_id"],
            "publishable_key": flow.spec["publishable_key"], "account_id": flow.spec["account_id"],
            "processor": flow.spec["processor"], "amount_minor": 2000,
            "currency": "USD", "customer_id": "cus_fixture"}.items():
        assert binding[key] == expected
    assert len(case.merchant_bodies) == 1
    merchant = dict(case.merchant_bodies[0])
    attempt = merchant.pop("checkout_attempt_id", "")
    assert uuid.UUID(attempt).version == 4
    assert merchant == {"checkout_session_id": flow.spec["checkout_id"],
        "save_payment_method_for_reuse": True, "confirm_token": "ctoken_fixture",
        "selected_payment_method_type": "card"}
    assert case.confirmation_forms[0]["confirmation_token"] == ["ctoken_fixture"]
    assert case.confirmation_forms[0]["client_secret"] == [flow.secret]
    engine = flow.instances[-1]
    assert engine.raw["ctoken"]["payment_method_preview"] == {"customer": None}
    nested = engine.raw["intent"]["error"]["payment_intent"]
    assert "customer" not in nested
    assert nested["payment_method"] is None
    assert flow.context["intent_id"] == flow.context["plus_intent_bound"] == flow.intent_id
    assert flow.context["intent_secret"] == flow.secret
    assert flow.context["confirmation_token"] == "ctoken_fixture"
    assert flow.context["customer_id"] == "cus_fixture"

    assert case.final_pages and case.records[-1] == ("GET", case.checkout_path)
    assert case.final_pages[-1]["status"] == "open"
    assert case.final_pages[-1]["payment_status"] == "unpaid"
    assert case.final_pages[-1]["client_secret"] == flow.secret
    assert flow.writes() == {"token": 1, "app": 1, "intent": 1}
    assert not any(route == "/backend-api/payments/checkout_session" for _, route in case.records)
    positions = [case.records.index(call) for call in [
        ("GET", ELEMENTS), ("POST", TAXES), ("POST", TAX_ID),
        ("POST", TOKEN), ("POST", MERCHANT), ("POST", case.intent_path + "/confirm")]]
    assert positions == sorted(positions)
    # Read-only protection is retained even though these GETs were not captured.
    assert ("GET", case.checkout_path) in case.records[positions[3] + 1:positions[4]]
    assert ("GET", case.intent_path) in case.records[positions[4] + 1:positions[5]]
    before = list(case.records)
    for read_only in (True, False, True, False):
        assert flow.run(read_only) == result
    assert case.records == before
    assert flow.context["plus_token_binding"] == binding
    assert flow.writes() == {"token": 1, "app": 1, "intent": 1}


@pytest.mark.parametrize("quote_present", [True, False, "partial", "missing_currency"],
                         ids=["complete_tax_id_quote", "ack_only", "partial_checkout", "missing_currency"])
def test_tax_id_reads_checkout_only_when_response_has_no_quote(monkeypatch, quote_present):
    case = new_capture_flow(monkeypatch, tax_id_quote=quote_present)
    assert case.flow.run()["state"] == "card_declined"
    start = case.records.index(("POST", TAX_ID))
    end = case.records.index(("POST", TOKEN))
    reads = [call for call in case.records[start + 1:end] if call == ("GET", case.checkout_path)]
    assert reads == ([] if quote_present is True else [("GET", case.checkout_path)])
    assert len(case.elements_requests) == 1


def test_tax_id_customer_session_rotation_refreshes_original_elements_before_token(monkeypatch):
    """A synthetic secret rotation changes configuration without changing identity."""
    case = new_capture_flow(monkeypatch)
    flow = case.flow
    request = flow.app.request
    rotated_secret = "cuss_rotated_fixture"

    def rotated(method, url, **kwargs):
        response = request(method, url, **kwargs)
        if urlsplit(url).path == TAX_ID:
            response.json()["checkout_session"]["customer_session_client_secret"] = rotated_secret
        return response

    monkeypatch.setattr(flow.app, "request", rotated)
    result = flow.run()

    assert (result["state"], result["decline_code"]) == ("card_declined", "card_velocity_exceeded"), result
    assert len(case.elements_requests) == 2
    first, second = case.elements_requests
    assert first["customer_session_client_secret"] == "cuss_fixture"
    assert "session_id" not in first
    assert second["customer_session_client_secret"] == rotated_secret
    assert second["session_id"] == ELEMENTS_SESSION
    assert second["deferred_intent[amount]"] == first["deferred_intent[amount]"] == "2000"
    assert second["deferred_intent[currency]"] == first["deferred_intent[currency]"] == "usd"
    assert method_list(second, "deferred_intent[payment_method_types]") == METHODS
    start = case.records.index(("POST", TAX_ID))
    end = case.records.index(("POST", TOKEN))
    assert case.records[start + 1:end] == [("GET", ELEMENTS)]
    form = token_form(case)
    for prefix in ("client_attribution_metadata", "payment_method_data[client_attribution_metadata]"):
        assert form[f"{prefix}[elements_session_id]"] == [ELEMENTS_SESSION]
        assert form[f"{prefix}[elements_session_config_id]"] == [ELEMENTS_CONFIG]
    assert form["client_context[customer]"] == ["cus_fixture"]
    assert flow.context["customer_id"] == "cus_fixture"
    assert flow.context["plus_token_binding"] == case.token_bindings[0]
    assert flow.writes() == {"token": 1, "app": 1, "intent": 1}


@pytest.mark.parametrize("active,expected", [(True, "paid"), (False, "pending")],
                         ids=["subscription_active", "subscription_pending"])
def test_completed_tax_id_quote_settles_without_payment_writes_or_stale_reread(
        monkeypatch, active, expected):
    """Synthetic completion branch; the captured tax-ID response was open."""
    case = new_capture_flow(monkeypatch)
    flow = case.flow
    flow.state.active = active
    request = flow.app.request
    subscription = flow.Client.subscription_payload
    completed_pages, subscription_reads = [], []

    def completed(method, url, **kwargs):
        response = request(method, url, **kwargs)
        route = urlsplit(url).path
        if route == TAX_ID:
            page = response.json()["checkout_session"]
            page.update(status="complete", payment_status="paid")
            completed_pages.append(deepcopy(page))
        elif method == "GET" and route == case.checkout_path:
            # The GET fixture intentionally remains stale after tax-ID completion.
            assert response.json()["status"] == "open"
        return response

    def observed_subscription(client):
        subscription_reads.append(True)
        return subscription(client)

    monkeypatch.setattr(flow.app, "request", completed)
    monkeypatch.setattr(flow.Client, "subscription_payload", observed_subscription)
    result = flow.run()

    assert (result["state"], result["stage"], result["intent_status"]) == (
        expected, "payment", "succeeded"), result
    assert not result.get("resume_allowed")
    assert len(completed_pages) == 1
    assert flow.instances[-1].raw["checkout"] == completed_pages[0]
    assert subscription_reads == [True]
    assert case.records.count(("GET", case.checkout_path)) == 1
    assert case.records[-1] == ("POST", TAX_ID)
    assert flow.writes() == {"token": 0, "app": 0, "intent": 0}
    assert flow.intent_reads == []
    assert not any(route == "/backend-api/payments/checkout_session" for _, route in case.records)
    assert not flow.context.get("plus_token_binding")
    for key in ("token_started", "app_confirmation_started", "stripe_confirmation_started",
                "confirmation_token", "intent_id", "intent_secret"):
        assert not flow.context.get(key), (key, flow.context.get(key))
    assert flow.context["amount_minor"] == 2000
    assert flow.context["currency"] == "USD"
    assert flow.context["customer_id"] == "cus_fixture"


@pytest.mark.parametrize("amount", [1999, 2001], ids=["lower", "higher"])
def test_tax_id_changed_quote_stops_before_ctoken(monkeypatch, amount):
    case = new_capture_flow(monkeypatch, tax_id_amount=amount)
    result = case.flow.run()
    assert result["state"] == "pending"
    assert case.flow.writes() == {"token": 0, "app": 0, "intent": 0}
    assert not case.flow.context.get("plus_token_binding")


@pytest.mark.parametrize("preview,expected_method", [
    ({"customer": "cus_foreign_fixture"}, None),
    ({"customer": {"id": "cus_foreign_fixture"}}, None),
    ({"id": "pm_foreign_fixture", "customer": None}, PM),
], ids=["customer", "expanded_customer", "method"])
def test_ctoken_preview_conflict_stops_merchant_and_never_replays_token(monkeypatch, preview, expected_method):
    case = new_capture_flow(monkeypatch, preview=preview, expected_method=expected_method)
    flow = case.flow
    first = flow.run()
    assert first["state"] == "unknown"
    assert flow.context["token_started"] is True
    assert flow.context["customer_id"] == "cus_fixture"
    assert flow.context.get("payment_method_id") == expected_method
    assert flow.writes() == {"token": 1, "app": 0, "intent": 0}
    for read_only in (True, False, True):
        result = flow.run(read_only)
        assert result["state"] == "unknown"
        assert not result.get("resume_allowed")
    assert flow.writes() == {"token": 1, "app": 0, "intent": 0}
    assert flow.context["customer_id"] == "cus_fixture"
    assert flow.context.get("payment_method_id") == expected_method


@pytest.mark.parametrize("references", [
    {"payment_method": "pm_foreign_fixture"},
    {"payment_method": {"id": "pm_foreign_fixture", "customer": "cus_fixture"}},
    {"customer": "cus_foreign_fixture", "payment_method": PM},
    {"customer": {"id": "cus_foreign_fixture"}, "payment_method": {"id": PM}},
    {"payment_method": {"id": PM, "customer": "cus_foreign_fixture"}},
    {"payment_method": {"id": PM, "customer": {"id": "cus_foreign_fixture"}}},
], ids=["method_string", "method_expanded", "error_customer_string", "error_customer_expanded",
        "method_customer_string", "method_customer_expanded"])
def test_ctoken_error_identity_conflict_stays_unknown_without_replay(monkeypatch, references):
    case = new_capture_flow(monkeypatch, expected_method=PM)
    flow = case.flow
    install_ctoken_error(case, monkeypatch, references)
    first = flow.run()

    assert (first["state"], first["stage"]) == ("unknown", "setup"), first
    assert not first.get("resume_allowed")
    assert "har_terminal_result" not in flow.context
    assert flow.instances[-1].last_error == {}
    assert flow.instances[-1].ctoken == ""
    assert flow.context["token_started"] is True
    assert flow.writes() == {"token": 1, "app": 0, "intent": 0}
    binding = deepcopy(case.token_bindings[0])
    assert binding == flow.context["plus_token_binding"]
    assert flow.context["payment_method_id"] == PM
    assert flow.context["customer_id"] == "cus_fixture"

    for read_only in (True, False, True, False):
        before = len(case.records)
        result = flow.run(read_only)
        assert (result["state"], result["stage"]) == ("unknown", "setup"), result
        assert not result.get("resume_allowed")
        assert "har_terminal_result" not in flow.context
        assert not any(method == "POST" for method, _ in case.records[before:])
        assert flow.context["plus_token_binding"] == binding
        assert flow.context["amount_minor"] == 2000
        assert flow.context["currency"] == "USD"
        assert flow.context["account_id"] == flow.spec["account_id"]
        assert flow.context["customer_id"] == "cus_fixture"
        assert flow.context["payment_method_id"] == PM
        for key in ("confirmation_token", "intent_id", "intent_secret",
                    "app_confirmation_started", "stripe_confirmation_started"):
            assert not flow.context.get(key), (key, flow.context.get(key))
    assert flow.writes() == {"token": 1, "app": 0, "intent": 0}
    assert not any(route == "/backend-api/payments/checkout_session" for _, route in case.records)


@pytest.mark.parametrize("references", [
    {"customer": "cus_fixture", "payment_method": PM},
    {"customer": {"id": "cus_fixture"},
     "payment_method": {"id": PM, "customer": {"id": "cus_fixture"}}},
], ids=["string", "expanded"])
def test_matching_ctoken_error_keeps_decline_without_replay(monkeypatch, references):
    case = new_capture_flow(monkeypatch, expected_method=PM)
    flow = case.flow
    error_payload = install_ctoken_error(case, monkeypatch, references)
    first = flow.run()

    assert (first["state"], first["stage"]) == ("card_declined", "setup"), first
    assert flow.context["har_terminal_result"] == first
    assert flow.instances[-1].last_error["code"] == error_payload["error"]["code"]
    assert flow.instances[-1].last_error["decline_code"] == error_payload["error"]["decline_code"]
    assert flow.context["customer_id"] == "cus_fixture"
    assert flow.context["payment_method_id"] == PM
    assert not flow.context.get("confirmation_token")
    assert not flow.context.get("intent_id")
    assert not flow.context.get("app_confirmation_started")
    assert not flow.context.get("stripe_confirmation_started")
    binding = deepcopy(flow.context["plus_token_binding"])
    before = list(case.records)
    for read_only in (True, False, True, False):
        assert flow.run(read_only) == first
        assert flow.context["plus_token_binding"] == binding
        assert flow.context["customer_id"] == "cus_fixture"
        assert flow.context["payment_method_id"] == PM
    assert case.records == before
    assert flow.writes() == {"token": 1, "app": 0, "intent": 0}
    assert not any(route == "/backend-api/payments/checkout_session" for _, route in case.records)


@pytest.mark.parametrize("error_pm,last_pm,preview", [
    ({"id": "pm_foreign_fixture", "customer": None}, {"id": PM, "customer": None}, {"customer": None}),
    ({"id": PM, "customer": None}, {"id": "pm_foreign_fixture", "customer": None}, {"customer": None}),
    ({"id": "pm_foreign_fixture", "customer": None}, {"id": "pm_foreign_fixture", "customer": None}, {"id": PM, "customer": None}),
    ({"id": PM, "customer": "cus_foreign_fixture"}, {"id": PM, "customer": None}, {"customer": None}),
    ({"id": PM, "customer": None}, {"id": PM, "customer": "cus_foreign_fixture"}, {"customer": None}),
    ({"id": PM, "customer": {"id": "cus_foreign_fixture"}}, {"id": PM, "customer": None}, {"customer": None}),
    ({"id": PM, "customer": None}, {"id": PM, "customer": {"id": "cus_foreign_fixture"}}, {"customer": None}),
], ids=["outer_method", "last_error_method", "both_methods_vs_preview", "outer_customer",
        "last_error_customer", "outer_expanded_customer", "last_error_expanded_customer"])
def test_decline_identity_conflict_preserves_original_and_blocks_reconfirmation(
        monkeypatch, error_pm, last_pm, preview):
    case = new_capture_flow(monkeypatch, preview=preview, error_method=error_pm, last_error_method=last_pm)
    flow = case.flow
    first = flow.run()
    assert first["state"] == "unknown", first
    assert not first.get("resume_allowed")
    original = deepcopy(flow.context["plus_token_binding"])
    for read_only in (True, False, True):
        result = flow.run(read_only)
        assert result["state"] == "unknown", result
        assert not result.get("resume_allowed")
        assert flow.context["plus_token_binding"] == original
        assert flow.context["customer_id"] == "cus_fixture"
        assert flow.context["intent_id"] == flow.intent_id
        assert flow.context["intent_secret"] == flow.secret
        assert flow.context.get("payment_method_id") == preview.get("id")
        assert flow.context["stripe_confirmation_started"] is True
    assert flow.writes() == {"token": 1, "app": 1, "intent": 1}
    assert not any(route == "/backend-api/payments/checkout_session" for _, route in case.records)


@pytest.mark.parametrize("customer", ["cus_fixture", {"id": "cus_fixture"}], ids=["string", "expanded"])
def test_matching_optional_payment_method_customer_keeps_real_decline(monkeypatch, customer):
    method = {"id": PM, "customer": customer}
    case = new_capture_flow(monkeypatch, preview={"id": PM, "customer": customer},
        error_method=method, last_error_method=method)
    result = case.flow.run()
    assert (result["state"], result["decline_code"]) == ("card_declined", "card_velocity_exceeded")
    assert result["payment_method_id"] == PM
    assert case.flow.context["customer_id"] == "cus_fixture"
    assert case.flow.writes() == {"token": 1, "app": 1, "intent": 1}


@pytest.mark.parametrize("methods", [
    ["paypal", "card", "link"], ["card"], ["card", "link", "paypal"],
], ids=["paypal_first", "card_only", "card_first"])
def test_payment_method_order_comes_from_checkout_for_both_stripe_requests(monkeypatch, methods):
    case = new_capture_flow(monkeypatch, payment_methods=methods)
    assert case.flow.run()["state"] == "card_declined"
    assert len(case.elements_requests) == 1
    elements = case.elements_requests[0]
    form = token_form(case)
    for index, method in enumerate(methods):
        assert elements[f"deferred_intent[payment_method_types][{index}]"] == method
        assert form[f"client_context[payment_method_types][{index}]"] == [method]
    assert f"deferred_intent[payment_method_types][{len(methods)}]" not in elements
    assert f"client_context[payment_method_types][{len(methods)}]" not in form


@pytest.mark.parametrize("fault", ["timeout", "checkout", "amount", "intent"],
                         ids=["read_timeout", "foreign_checkout", "changed_quote", "foreign_secret"])
def test_post_decline_read_failure_preserves_decline_and_prevents_replay(monkeypatch, fault):
    case = new_capture_flow(monkeypatch)
    flow = case.flow
    request = flow.app.request
    final_reads = []

    def faulty_read(method, url, **kwargs):
        after_decline = (method == "GET" and urlsplit(url).path == case.checkout_path
                         and flow.context.get("stripe_confirmation_started") is True)
        if after_decline:
            final_reads.append(fault)
            if fault == "timeout":
                raise TimeoutError("fixture post-decline checkout response lost")
        response = request(method, url, **kwargs)
        if after_decline:
            payload = response.json()
            if fault == "checkout":
                payload["checkout_session_id"] = "oaics_foreign_fixture"
            elif fault == "amount":
                payload["checkout_state"]["total"]["total"]["minorUnitsAmount"] = 2001
            elif fault == "intent":
                payload["client_secret"] = "pi_foreign_fixture_secret_fixture"
        return response

    monkeypatch.setattr(flow.app, "request", faulty_read)
    first = flow.run()
    assert (first["state"], first["code"], first["decline_code"]) == (
        "card_declined", "card_declined", "card_velocity_exceeded")
    assert final_reads == [fault]
    binding = deepcopy(flow.context["plus_token_binding"])
    for read_only in (True, False, True):
        assert flow.run(read_only) == first
        assert flow.context["plus_token_binding"] == binding
        assert flow.context["amount_minor"] == 2000
        assert flow.context["intent_id"] == flow.intent_id
        assert flow.context["intent_secret"] == flow.secret
    assert final_reads == [fault]
    assert flow.writes() == {"token": 1, "app": 1, "intent": 1}
    assert not any(route == "/backend-api/payments/checkout_session" for _, route in case.records)
