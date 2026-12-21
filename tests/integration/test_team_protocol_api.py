"""Native Team API: real routing and vault boundaries with offline upstream fixtures."""
from __future__ import annotations

import asyncio
import copy
import json
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from gss_api.main import create_app
from gss_api.store import store
from gss_contracts import CheckoutResult, Plan
from gss_core.vault import vault


TERMS = {"workspace_name": "Fixture Team", "seat_quantity": 1, "price_interval": "month", "billing_country": "US"}
KEY = {"Idempotency-Key": "native-team-fixture"}
SESSION = '{"accessToken":"fixture-native-team-session"}'
CHECKOUT = "oaics_team_fixture"
WORKSPACE = "workspace_team_fixture"
PAY = {
    "card": {"number": "4242424242424242", "cvc": "123", "exp_month": "12", "exp_year": "2040"},
    "billing": {"name": "Fixture Holder", "email": "fixture@example.test", "line1": "Fixture Street",
                "city": "Portland", "state": "OR", "postal_code": "97211", "country": "US"},
    "expected_amount": "6.00", "expected_currency": "USD",
}


@pytest.fixture
def native(monkeypatch):
    import gss_api.routers.orders as orders
    import gss_api.routers.protocol_cards as protocol
    store.clear()
    monkeypatch.setenv("GSS_USE_FAKE", "0")
    monkeypatch.setenv("GSS_TELEMETRY_MODE", "off")
    monkeypatch.delenv("GSS_TEAM_BILLING_URL", raising=False)
    monkeypatch.delenv("GSS_TEAM_BILLING_TOKEN", raising=False)
    state = {"creates": [], "runs": [], "billings": [], "writes": 0, "closed": 0,
             "result": "pending", "active": False}

    async def create_checkout(**kwargs):
        state["creates"].append(kwargs)
        await asyncio.sleep(0)
        if state.get("lost_create"):
            raise TimeoutError("fixture response lost")
        if state.get("lost_quote"):
            from gss_contracts.errors import DomainError, ErrorCode
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Fixture quote response lost",
                              {"checkout_submitted": True, "checkout_session_id": CHECKOUT})
        terms = {key: kwargs[key] for key in TERMS}
        if kwargs.get("promo_code"):
            terms["promo_code"] = kwargs["promo_code"]
        team_context = {"checkout_id": CHECKOUT, "account_id": "purchaser_fixture",
                        "workspace_id": WORKSPACE, "existing_account_ids": ["purchaser_fixture"],
                        "terms": terms, "quote": {"amount_minor": 600, "currency": "USD"}}
        return CheckoutResult(
            checkout_url="https://chatgpt.com/checkout/openai_llc/" + CHECKOUT,
            plan=Plan.TEAM, amount=Decimal("6.00"), currency="USD", checkout_session_id=CHECKOUT,
            publishable_key="pk_test_team_fixture", customer_session_client_secret="cuss_team_fixture",
            checkout_kind="custom", effective_proxy="http://fixture.invalid:3010",
            refreshed_session='{"accessToken":"fixture-refreshed"}', account_id="purchaser_fixture",
            team_context=team_context, billing=PAY["billing"],
        )

    monkeypatch.setattr(orders, "build_pipeline", lambda: SimpleNamespace(create_checkout=create_checkout))
    monkeypatch.setattr(orders, "session_proxy", lambda *args: "http://original.invalid:3010")
    monkeypatch.setattr(orders, "configured_proxy", lambda *args: "")

    def client(raw, proxy=None):
        assert raw == '{"accessToken":"fixture-refreshed"}'
        assert proxy == "http://fixture.invalid:3010"
        return SimpleNamespace(access_token="fixture-refreshed", account_id="purchaser_fixture",
                               close=lambda: state.update(closed=state["closed"] + 1))

    monkeypatch.setattr(protocol.ChatGPTClient, "from_raw_session", staticmethod(client))

    def run(client, context, spec, *, card=None, billing=None, read_only=False):
        state["runs"].append({"spec": copy.deepcopy(spec), "read_only": read_only})
        if billing is not None:
            state["billings"].append(dict(billing))
        assert spec["plan"] == "team" and spec["account_id"] == "purchaser_fixture"
        assert spec["checkout_id"] == CHECKOUT
        assert spec["team_terms"] == spec["team_context"]["terms"]
        if read_only:
            assert card is None and billing is None
        elif not context.get("app_confirmation_started"):
            assert card == PAY["card"]
            context["app_confirmation_started"] = True
            state["writes"] += 1
        context.update(team_workspace_id=state.get("workspace", WORKSPACE),
                       team_subscription_active=state["active"], intent_id="pi_team_fixture")
        result = {"state": state["result"], "stage": "payment", "intent_status": "succeeded", "message": "Fixture result"}
        return result

    monkeypatch.setattr(protocol, "run_checkout_protocol", run)
    with TestClient(create_app()) as api:
        yield api, state
    for oid in list(store.orders):
        vault.drop(oid)
    store.clear()
    assert state["closed"] == len(state["runs"])


def create(api, **overrides):
    return api.post("/api/orders", headers=KEY, json={"plan": "team", **TERMS, "session": SESSION, **overrides})


def test_team_defaults_to_session_protocol_and_preserves_create_evidence(native):
    api, state = native
    result = create(api, promo_code="  FIXTURE-PROMO  ")
    assert result.status_code == 201, result.text
    order = result.json()
    assert order["checkout_flow"] == "protocol" and order["checkout_kind"] == "custom"
    assert order["amount"] == "6.00" and order["team_promo_requested"] is True
    assert order["promo_code"] is None
    assert {k: order[k] for k in TERMS} == TERMS
    call = state["creates"][0]
    assert call["promo_code"] == "FIXTURE-PROMO" and call["seat_quantity"] == 1
    secret = vault.get(order["id"])
    assert secret.session == '{"accessToken":"fixture-refreshed"}'
    assert secret.proxy == "http://fixture.invalid:3010"
    assert secret.account_id == "purchaser_fixture" and secret.team_context["workspace_id"] == WORKSPACE
    assert "fixture-refreshed" not in result.text and "cuss_team_fixture" not in repr(secret)
    assert create(api, promo_code="FIXTURE-PROMO").json()["id"] == order["id"]
    assert len(state["creates"]) == 1


def test_direct_team_does_not_invent_promotion(native):
    api, state = native
    order = create(api).json()
    assert order["team_promo_requested"] is False
    assert state["creates"][0]["promo_code"] == ""
    assert "promo_code" not in vault.get(order["id"]).team_context["terms"]


@pytest.mark.parametrize("change", [
    {"seat_quantity": 2}, {"price_interval": "year"}, {"workspace_name": "Different"},
    {"billing_country": "JP"}, {"promo_code": "OTHER"}, {"session": "other-session"},
    {"checkout_flow": "connector"}, {"plan": "plus"},
])
def test_team_key_binds_account_terms_and_payment_flow(native, change):
    api, state = native
    assert create(api).status_code == 201
    assert create(api, **change).status_code == 409
    assert len(state["creates"]) == 1


@pytest.mark.parametrize("change,code", [
    ({"session": None}, 401), ({"session_login_id": "also-fixture-login"}, 400),
    ({"seat_quantity": True}, 422), ({"seat_quantity": 0}, 422),
    ({"price_interval": "week"}, 422), ({"workspace_name": ""}, 422),
    ({"promo_code": "A\nB"}, 422), ({"promo_campaign_id": "plus-offer"}, 400),
    ({"payment_method_token": "pm_fixture"}, 400),
])
def test_invalid_native_inputs_never_submit_checkout(native, change, code):
    api, state = native
    result = create(api, **change)
    assert result.status_code == code, result.text
    assert not state["creates"]


def test_protocol_attempt_lookup_is_local_and_never_falls_back_to_connector(native):
    api, state = native
    assert api.get("/api/orders/attempt", headers=KEY).status_code == 404
    order = create(api).json()
    found = api.get("/api/orders/attempt", headers=KEY)
    assert found.status_code == 200 and found.json()["id"] == order["id"]
    assert len(state["creates"]) == 1 and not state["runs"]


def test_lost_creation_is_retained_and_same_key_never_creates_again(native):
    api, state = native
    state["lost_create"] = True
    assert create(api).status_code == 502
    found = api.get("/api/orders/attempt", headers=KEY).json()
    assert found["status"] == "unknown" and found["checkout_flow"] == "protocol"
    assert create(api).json()["id"] == found["id"]
    assert len(state["creates"]) == 1


def test_post_creation_quote_failure_preserves_original_id(native):
    api, state = native
    state["lost_quote"] = True
    assert create(api).status_code == 502
    found = api.get("/api/orders/attempt", headers=KEY).json()
    assert found["status"] == "unknown" and store.view(found["id"]).checkout_session_id == CHECKOUT
    assert create(api).json()["id"] == found["id"] and len(state["creates"]) == 1


def test_concurrent_team_creation_submits_once(native):
    api, state = native
    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://testserver") as client:
            replies = await asyncio.gather(*[client.post("/api/orders", headers=KEY,
                json={"plan": "team", **TERMS, "session": SESSION}) for _ in range(4)])
            assert all(reply.status_code == 201 for reply in replies)
            assert len({reply.json()["id"] for reply in replies}) == 1
    asyncio.run(exercise())
    assert len(state["creates"]) == 1


def test_verify_paid_flag_and_unused_get_do_not_submit_payment(native):
    api, state = native
    oid = create(api).json()["id"]
    root = f"/api/orders/{oid}"
    assert api.get(root + "/bind-and-pay-protocol").json()["state"] == "not_started"
    assert api.get(root + "/pay-protocol").json()["state"] == "not_started"
    assert api.post(root + "/verify?paid=true").json()["status"] == "awaiting_payment"
    assert not state["runs"]


def test_team_payment_remains_pending_until_its_workspace_is_active(native):
    api, state = native
    oid = create(api, promo_code="FIXTURE-PROMO").json()["id"]
    root = f"/api/orders/{oid}/bind-and-pay-protocol"
    pending = api.post(root, json=PAY).json()
    assert pending["state"] == "pending" and pending["order"]["status"] == "verifying"
    state.update(result="paid", active=True)
    paid = api.get(root).json()
    assert paid["state"] == "paid" and paid["order"]["status"] == "delivered"
    assert paid["order"]["subscription"]["active"] is True
    assert paid["order"]["checkout_flow"] == "protocol"
    assert state["writes"] == 1 and state["runs"][-1]["read_only"] is True
    assert vault.get(oid) is None
    before = len(state["runs"])
    assert api.post(root, json=PAY).json()["state"] == "paid"
    assert api.get(root).json()["state"] == "paid"
    assert len(state["runs"]) == before


@pytest.mark.parametrize("active,workspace", [(False, WORKSPACE), (True, "old-team-workspace"), (True, "")])
def test_paid_engine_response_without_bound_active_team_is_not_delivered(native, active, workspace):
    api, state = native
    oid = create(api).json()["id"]
    state.update(result="paid", active=active, workspace=workspace)
    response = api.post(f"/api/orders/{oid}/bind-and-pay-protocol", json=PAY).json()
    assert response["state"] == "unknown" and response["order"]["status"] != "delivered"
    assert vault.get(oid) is not None


def test_alias_uses_same_team_engine_and_quote_gate(native):
    api, state = native
    oid = create(api).json()["id"]
    root = f"/api/orders/{oid}/pay-protocol"
    missing = {k: v for k, v in PAY.items() if k != "expected_amount"}
    assert api.post(root, json=missing).status_code == 409
    assert not state["runs"]
    mismatch = {**PAY, "expected_amount": "600.00"}
    assert api.post(root, json=mismatch).status_code == 409
    assert not state["runs"]
    assert api.post(root, json=PAY).json()["order"]["checkout_flow"] == "protocol"
    assert api.get(root).json()["state"] == "pending"
    assert state["writes"] == 1 and state["runs"][-1]["read_only"] is True


def test_card_fields_do_not_persist_in_order_or_vault(native):
    api, _ = native
    oid = create(api).json()["id"]
    result = api.post(f"/api/orders/{oid}/bind-and-pay-protocol", json=PAY)
    assert result.status_code == 200
    for item in (vars(store.view(oid)), vars(vault.get(oid)), result.json()):
        serialized = json.dumps(item, default=str)
        assert PAY["card"]["number"] not in serialized and '"cvc"' not in serialized


def test_team_payment_reuses_create_billing_and_ignores_payload_billing(native, monkeypatch):
    monkeypatch.setenv("GSS_TEAM_PROTOCOL", "independent")
    api, state = native
    oid = create(api).json()["id"]
    no_billing = {k: v for k, v in PAY.items() if k != "billing"}
    assert api.post(f"/api/orders/{oid}/bind-and-pay-protocol", json=no_billing).status_code == 200
    assert state["billings"][-1] == PAY["billing"]
    other = {**PAY["billing"], "name": "Other Holder", "line1": "999 Other St", "city": "Salem"}
    second = api.post("/api/orders", headers={"Idempotency-Key": "native-team-fixture-2"},
                      json={"plan": "team", **TERMS, "promo_code": "FIXTURE-PROMO", "session": SESSION})
    assert second.status_code == 201
    oid2 = second.json()["id"]
    assert api.post(f"/api/orders/{oid2}/bind-and-pay-protocol",
                    json={**PAY, "billing": other}).status_code == 200
    assert state["billings"][-1] == PAY["billing"]
    assert store.view(oid2).billing == PAY["billing"]
