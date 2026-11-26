"""Real Team router -> checkout adapter -> HAR engine with offline HTTP producers."""
import asyncio
from copy import deepcopy
from pathlib import Path
import runpy
import socket
from threading import Event
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from gss_api.main import create_app
from gss_api.store import store
from gss_core.chatgpt import ChatGPTClient
from gss_core.vault import vault

# Reuse the same asserted HTTP producers as the core contract tests.
FIXTURE = runpy.run_path(str(Path(__file__).resolve().parents[1] / "unit" / "test_team_checkout_protocol.py"))
KEY = {"Idempotency-Key": "native-real-engine-fixture"}
BODY = {"plan": "team", "session": "fixture_session", **FIXTURE["TERMS"]}
PAY = {"card": {"number": "4242424242424242", "cvc": "123", "exp_month": "12", "exp_year": "2040"},
       "billing": {"name": "Fixture", "email": "fixture@example.test", "country": "US",
                   "line1": "1 Fixture St", "city": "Portland", "state": "OR", "postal_code": "97211"},
       "expected_amount": "920.00", "expected_currency": "EGP"}


@pytest.fixture
def engine_api(monkeypatch):
    import gss_api.routers.orders as orders
    monkeypatch.setenv("GSS_USE_FAKE", "0")
    monkeypatch.setenv("GSS_CHECKOUT_REQUIRE_FRESH_SESSION", "false")
    monkeypatch.setenv("GSS_HAR_TELEMETRY", "off")
    monkeypatch.setenv("GSS_LLM_SOLVER_URL", "http://solver.fixture.invalid")
    monkeypatch.delenv("GSS_HAR_CAPTURE", raising=False)
    monkeypatch.delenv("GSS_SOLVER_PROXY", raising=False)
    scenario = FIXTURE["Scenario"](monkeypatch)
    creation = FIXTURE["creator"](monkeypatch)
    monkeypatch.setattr(creation, "refresh_session", lambda: False)
    monkeypatch.setattr(creation, "close", lambda: None)
    scenario.client.close = lambda: None
    state = SimpleNamespace(oid=None, scenario=scenario, creation=creation)
    def client(raw, proxy=None):
        if state.oid is None:
            return creation
        scenario.context = vault.get(state.oid).saved_card_context
        return scenario.client
    monkeypatch.setattr(ChatGPTClient, "from_raw_session", staticmethod(client))
    monkeypatch.setattr(orders, "session_proxy", lambda *args: scenario.client.proxy)
    monkeypatch.setattr("gss_checkout.adapter._probe_stripe_proxy", lambda *args, **kwargs: True)
    monkeypatch.setattr("gss_checkout.adapter.align_proxy_region", lambda proxy, country: proxy)
    def blocked(*args, **kwargs):
        raise AssertionError("Team integration tests must not contact a live transport")
    monkeypatch.setattr(socket.socket, "connect", blocked)
    store.clear()
    with TestClient(create_app()) as api:
        state.api = api
        yield state
    for oid in list(store.orders):
        vault.drop(oid)
    store.clear()


def create(flow, status=201):
    reply = flow.api.post("/api/orders", headers=KEY, json=BODY)
    assert reply.status_code == status, reply.text
    found = reply if status == 201 else flow.api.get("/api/orders/attempt", headers=KEY)
    flow.oid = found.json()["id"]
    flow.path = f"/api/orders/{flow.oid}/bind-and-pay-protocol"
    return found.json()


def call(flow, method="post"):
    reply = flow.api.post(flow.path, json=PAY) if method == "post" else flow.api.get(flow.path)
    assert reply.status_code == 200, reply.text
    return reply.json()


def test_native_create_adapter_engine_and_order_delivery_use_one_checkout(engine_api):
    flow = engine_api
    order = create(flow)
    assert order["checkout_flow"] == "protocol" and order["amount"] == "920"
    assert call(flow, "get")["state"] == "not_started"
    result = call(flow)
    assert result["state"] == "paid" and result["order"]["status"] == "delivered"
    assert result["order"]["team_quote"] is None  # private minor-unit quote is not a public breakdown
    assert result["order"]["subscription"]["active"] is True
    assert vault.get(flow.oid) is None
    assert call(flow, "get")["state"] == call(flow)["state"] == "paid"
    assert flow.scenario.writes() == {"create": 0, "token": 1, "app": 1, "intent": 1, "completion": 1}
    assert sum(route == "/backend-api/payments/checkout" for _, route, _ in flow.creation.http.calls) == 1


@pytest.mark.parametrize("failure", ["tax_timeout", "update_timeout"])
def test_original_checkout_quote_can_recover_without_recreating_or_paying(engine_api, failure):
    flow = engine_api
    flow.creation.http.fail = failure
    order = create(flow, 502)
    assert order["status"] == "unknown" and order["amount"] is None
    secret = vault.get(flow.oid)
    assert secret.team_context["workspace_id"] == FIXTURE["WORKSPACE"]
    assert secret.team_context["quote_recovery_pending"] is True
    assert flow.api.post(flow.path, json=PAY).status_code == 409
    flow.scenario.page = deepcopy(flow.creation.http.current)
    if failure == "update_timeout":
        # Still-unupdated terms cannot become an order ready to pay.
        rejected = call(flow, "get")
        assert rejected["state"] == "unknown" and rejected["order"]["status"] == "unknown"
        flow.scenario.page = FIXTURE["page"]()
    recovered = call(flow, "get")
    assert recovered["state"] == "pending" and recovered["stage"] == "checkout"
    assert recovered["order"]["status"] == "awaiting_payment"
    assert recovered["order"]["amount"] == "920"
    assert flow.scenario.writes() == {"create": 0, "token": 0, "app": 0, "intent": 0, "completion": 0}
    assert not secret.team_context.get("quote_recovery_pending")
    assert flow.api.post("/api/orders", headers=KEY, json=BODY).json()["id"] == flow.oid
    assert sum(route == "/backend-api/payments/checkout" for _, route, _ in flow.creation.http.calls) == 1
    assert call(flow)["order"]["status"] == "delivered"


@pytest.mark.parametrize("failure", ["update_reject", "update_false"])
def test_rejected_team_update_cannot_unlock_an_initial_quote(engine_api, failure):
    flow = engine_api
    # The initial response already matches seats; only the explicit rejection
    # distinguishes this case from a recoverable response interruption.
    flow.creation.http.current = FIXTURE["page"](seats=1, amount=115000)
    flow.creation.http.fail = failure
    order = create(flow, 502)
    flow.scenario.page = deepcopy(flow.creation.http.current)
    assert order["status"] == "unknown"
    assert not vault.get(flow.oid).team_context
    queried = call(flow, "get")
    assert queried["state"] == "not_started" and queried["order"]["status"] == "unknown"
    assert flow.api.post(flow.path, json={**PAY, "expected_amount": "1150"}).status_code == 409
    assert flow.scenario.writes() == {"create": 0, "token": 0, "app": 0, "intent": 0, "completion": 0}


def test_lost_intent_response_requires_explicit_original_workspace_completion(engine_api):
    flow = engine_api
    create(flow)
    flow.scenario.fail = "intent"
    assert call(flow)["state"] == "unknown"
    queried = call(flow, "get")
    assert queried["state"] == "pending" and queried["resume_allowed"] is True
    assert queried["order"]["status"] == "verifying"
    assert flow.scenario.writes() == {"create": 0, "token": 1, "app": 1, "intent": 1, "completion": 0}
    assert call(flow)["order"]["status"] == "delivered"
    assert call(flow, "get")["state"] == "paid"
    assert flow.scenario.writes() == {"create": 0, "token": 1, "app": 1, "intent": 1, "completion": 1}


def test_cancelled_api_await_does_not_duplicate_running_financial_worker(engine_api):
    flow = engine_api
    create(flow)
    entered, release, finished = Event(), Event(), Event()
    def pause(_scenario):
        entered.set()
        assert release.wait(5), "fixture worker was not released"
    flow.scenario.after_token = pause
    flow.scenario.client.close = finished.set
    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=flow.api.app), base_url="http://fixture") as api:
            task = asyncio.create_task(api.post(flow.path, json=PAY))
            try:
                assert await asyncio.to_thread(entered.wait, 3)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                replies = await asyncio.gather(api.get(flow.path), api.post(flow.path, json=PAY))
                assert all(reply.status_code == 200 and reply.json()["state"] == "pending" for reply in replies)
                assert flow.scenario.writes() == {"create": 0, "token": 1, "app": 0, "intent": 0, "completion": 0}
            finally:
                release.set()
                assert await asyncio.to_thread(finished.wait, 3)
            final = await api.get(flow.path)
            assert final.status_code == 200 and final.json()["order"]["status"] == "delivered", final.text
    asyncio.run(exercise())
    assert flow.scenario.writes() == {"create": 0, "token": 1, "app": 1, "intent": 1, "completion": 1}
