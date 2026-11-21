"""UI telemetry cannot start a payment or assert a successful one."""
import uuid

from fastapi.testclient import TestClient
import pytest

from gss_api.main import create_app
from gss_api.store import store
from gss_api.checkout_telemetry import state_for
from gss_contracts import OrderStatus
from gss_core.vault import vault


@pytest.fixture
def flow(monkeypatch):
    monkeypatch.setenv("GSS_USE_FAKE", "1")
    store.clear()
    with TestClient(create_app()) as client:
        response = client.post("/api/orders", json={"plan": "plus", "billing_country": "US", "session": "fixture-session"})
        assert response.status_code == 201
        order_id = response.json()["id"]
        yield client, order_id
        vault.drop(order_id)
    store.clear()


def event(name, **extra):
    return {"name": name, "event_id": str(uuid.uuid4()), "document_id": str(uuid.uuid4()), **extra}


def test_page_and_completion_events_do_not_create_a_payment_context(flow):
    client, oid = flow
    payload = {"events": [event("page_shown"), event("billing_completed"), event("payment_method_completed")]}
    response = client.post(f"/api/orders/{oid}/checkout-telemetry", json=payload)
    assert response.status_code == 202 and response.json()["accepted"] == 3
    assert vault.get(oid).saved_card_context is None
    assert client.get(f"/api/orders/{oid}/bind-and-pay-protocol").json()["state"] == "not_started"
    duplicate = client.post(f"/api/orders/{oid}/checkout-telemetry", json=payload)
    assert duplicate.json()["accepted"] == 0


def test_client_success_is_ignored_until_server_has_verified_payment(flow):
    client, oid = flow
    payload = {"events": [event("result_shown")]}
    endpoint = f"/api/orders/{oid}/checkout-telemetry"
    assert client.post(endpoint, json=payload).json()["accepted"] == 0
    store.get_order(oid).status = OrderStatus.DELIVERED
    store.view(oid).protocol_saved_result = {"state": "paid", "stage": "payment"}
    vault.drop(oid)
    response = client.post(endpoint, json=payload)
    assert response.status_code == 202 and response.json()["accepted"] == 1
    assert state_for(oid).summary()["pending"]["events"] == 1


def test_telemetry_rejects_card_fields_and_arbitrary_event_types(flow):
    client, oid = flow
    endpoint = f"/api/orders/{oid}/checkout-telemetry"
    assert client.post(endpoint, json={"events": [event("submit", card={"number": "fixture"})]}).status_code == 422
    assert client.post(endpoint, json={"events": [event("merchant_payment_succeeded")]}).status_code == 422
    assert client.post(endpoint, json={"events": [event("browser_sample", sample={
        "operation": "submit_request", "duration_ms": -1})]}).status_code == 422


def test_browser_timing_remains_a_browser_sample_of_this_app(flow):
    client, oid = flow
    response = client.post(f"/api/orders/{oid}/checkout-telemetry", json={"events": [event("browser_sample", sample={
        "operation": "submit_request", "duration_ms": 12.5, "time_origin_ms": 1700000000000,
        "resource_timing": {"startTime": 100, "responseEnd": 112.5}})]})
    assert response.json()["accepted"] == 1
    span = state_for(oid).spans[0]
    assert span["runtime"] == "browser" and span["source"] == "gss_web"
    assert span["resource_timing"]["responseEnd"] == 112.5


def test_conditional_csp_report_has_its_own_queue(flow):
    client, oid = flow
    response = client.post(f"/api/orders/{oid}/checkout-telemetry", json={"events": [event("browser_report", report={
        "effectiveDirective": "script-src-elem", "documentURL": "https://app.example.test/", "blockedURL": "inline"})]})
    assert response.json()["accepted"] == 1
    assert response.json()["telemetry"]["pending"]["reports"] == 1
    assert response.json()["telemetry"]["pending"]["logs"] == 0
