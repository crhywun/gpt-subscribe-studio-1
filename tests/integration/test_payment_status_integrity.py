"""Payment status must come from verified server facts, not the client's paid hint."""
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from gss_contracts import Order, OrderStatus, Plan, SubscriptionInfo
from gss_contracts.errors import DomainError, ErrorCode
from gss_api.main import create_app
from gss_api.routers import orders
from gss_api.store import store
from gss_core.vault import OrderSecrets, vault


@pytest.fixture
def flow(monkeypatch):
    monkeypatch.setenv("GSS_USE_FAKE", "1")
    store.clear()
    order = Order(plan=Plan.PLUS, billing_country="US", amount=Decimal("20.00"),
                  status=OrderStatus.REQUIRES_ACTION)
    store.create_order(order)
    view = store.view(order.id)
    view.checkout_flow = "protocol"
    view.amount, view.currency = "20.00", "USD"
    secrets = OrderSecrets(session="fixture-session", account_id="account_fixture")
    vault.put(order.id, secrets)
    state = SimpleNamespace(order=order, secrets=secrets, calls=0, active=False, error=None)

    class Pipeline:
        async def verify(self, **kwargs):
            state.calls += 1
            if state.error:
                raise state.error
            return SubscriptionInfo(active=state.active, channel="fixture")

    monkeypatch.setattr(orders, "build_pipeline", lambda: Pipeline())
    with TestClient(create_app()) as client:
        state.client = client
        state.path = f"/api/orders/{order.id}/verify"
        yield state
    vault.drop(order.id)
    store.clear()


@pytest.mark.parametrize("query", ["?paid=true", "?paid=false", ""])
def test_inactive_subscription_is_not_delivered_from_client_hint(flow, query):
    response = flow.client.post(flow.path + query)
    assert response.status_code == 200, response.text
    assert response.json()["status"] not in {"active", "delivered"}
    assert response.json()["subscription"]["active"] is False
    assert vault.get(flow.order.id) is flow.secrets
    assert flow.calls == 1


def test_failed_server_lookup_does_not_trust_client_paid_true(flow):
    flow.error = DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "fixture status lookup unavailable")
    response = flow.client.post(flow.path + "?paid=true")
    assert response.status_code == 200, response.text
    assert response.json()["status"] not in {"active", "delivered"}
    assert vault.get(flow.order.id) is flow.secrets
    assert flow.calls == 1


def test_verified_active_subscription_retains_existing_success_contract(flow):
    flow.active = True
    response = flow.client.post(flow.path + "?paid=false")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "delivered"
    assert response.json()["subscription"]["active"] is True
    assert vault.get(flow.order.id) is None


def test_original_protocol_context_still_uses_its_original_status_endpoint(flow):
    flow.secrets.saved_card_context = {"protocol_flow": True, "protocol_kind": "checkout_v2", "state": "preparing"}
    response = flow.client.post(flow.path + "?paid=true")
    assert response.status_code == 409
    assert flow.calls == 0
    assert vault.get(flow.order.id) is flow.secrets
    assert flow.order.status is OrderStatus.REQUIRES_ACTION
