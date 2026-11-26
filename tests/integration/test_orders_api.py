"""独立开通闭环：Fake adapter 下 session + 卡标识 → delivered。"""

from __future__ import annotations

import base64
import os

import pytest

os.environ["GSS_USE_FAKE"] = "1"

from fastapi.testclient import TestClient

from gss_api.main import create_app
from gss_api.store import store
from gss_core.vault import vault


def test_session_and_card_token_deliver() -> None:
    store.clear()
    vault.drop("unused")
    client = TestClient(create_app())

    created = client.post(
        "/api/orders",
        json={
            "plan": "plus",
            "billing_country": "US",
            "session": '{"accessToken":"fake-session"}',
            "mode": {
                "account_source": "customer_session",
                "card_source": "customer",
                "billing_mode": "standard",
            },
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["status"] == "awaiting_payment"
    assert body["billing"]["country"] == "US"
    assert body["billing"]["line1"]
    assert body["currency"] == "USD"
    assert body["amount"] == "20.00"
    order_id = body["id"]

    paid = client.post(f"/api/orders/{order_id}/pay", json={"payment_method_token": "pm_fake"})
    assert paid.status_code == 200, paid.text
    assert paid.json()["status"] == "delivered"
    assert paid.json()["subscription"]["active"] is True


def test_promo_eligibility_is_read_only_and_returns_campaign() -> None:
    store.clear()
    client = TestClient(create_app())
    response = client.post(
        "/api/promo/eligibility",
        json={"session": '{"accessToken":"fake-session"}'},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["plus_eligible"] is True
    assert body["campaigns"][0]["campaign_id"] == "plus-1-month-free"
    assert store.orders == {}


def test_plus_campaign_id_is_carried_into_promo_checkout(monkeypatch) -> None:
    store.clear()
    monkeypatch.setenv("GSS_ENABLE_PROMO", "1")
    client = TestClient(create_app())
    response = client.post(
        "/api/orders",
        json={
            "plan": "plus",
            "billing_country": "US",
            "session": '{"accessToken":"fake-session"}',
            "promo_campaign_id": "plus-3-months-50-pct-off",
            "mode": {
                "account_source": "customer_session",
                "card_source": "customer",
                "billing_mode": "promo",
                "risk_acknowledged": True,
            },
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["promo_campaign_id"] == "plus-3-months-50-pct-off"
    assert body["mode"]["billing_mode"] == "promo"
    assert body["amount"] == "0.00"








def test_unknown_region_is_400() -> None:
    store.clear()
    client = TestClient(create_app())
    res = client.post(
        "/api/orders",
        json={
            "plan": "plus",
            "billing_country": "XX",
            "session": '{"accessToken":"fake-session"}',
            "mode": {"account_source": "customer_session", "card_source": "customer"},
        },
    )
    assert res.status_code == 400
    assert "不支持的地区" in res.text


def test_missing_session_is_401() -> None:
    store.clear()
    client = TestClient(create_app())
    res = client.post(
        "/api/orders",
        json={"plan": "plus", "billing_country": "US", "mode": {"account_source": "customer_session"}},
    )
    assert res.status_code == 401


def _create_us_order(client: TestClient) -> str:
    created = client.post(
        "/api/orders",
        json={
            "plan": "plus",
            "billing_country": "US",
            "session": '{"accessToken":"fake-session"}',
        },
    )
    assert created.status_code == 201, created.text
    return created.json()["id"]


def test_pay_uses_manual_billing_address() -> None:
    store.clear()
    client = TestClient(create_app())
    order_id = _create_us_order(client)
    manual = {
        "name": "Jane Roe",
        "line1": "1 Main St",
        "city": "Austin",
        "state": "TX",
        "postal_code": "73301",
        "country": "us",
    }

    paid = client.post(
        f"/api/orders/{order_id}/pay",
        json={"payment_method_token": "pm_fake", "billing": manual},
    )

    assert paid.status_code == 200, paid.text
    assert paid.json()["billing"]["line1"] == "1 Main St"
    assert paid.json()["billing"]["country"] == "US"


def test_pay_accepts_independent_billing_country_without_changing_order_region() -> None:
    store.clear()
    client = TestClient(create_app())
    order_id = _create_us_order(client)

    resp = client.post(
        f"/api/orders/{order_id}/pay",
        json={
            "payment_method_token": "pm_fake",
            "billing": {
                "name": "Jane Roe",
                "line1": "1 Chome",
                "city": "Tokyo",
                "state": "",
                "postal_code": "150-0002",
                "country": "JP",
            },
        },
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "delivered"
    assert resp.json()["billing"]["country"] == "JP"
    assert resp.json()["billing_country"] == "US"
    assert resp.json()["currency"] == "USD"


_JWE = (
    base64.urlsafe_b64encode(b'{"alg":"dir","enc":"A256GCM"}').decode().rstrip("=") + "..iv.cipher.tag"
)


def _order_with_session(client: TestClient, session: str):
    return client.post(
        "/api/orders",
        json={
            "plan": "plus",
            "billing_country": "US",
            "session": session,
            "mode": {
                "account_source": "customer_session",
                "card_source": "customer",
                "billing_mode": "standard",
            },
        },
    )


def test_session_token_only_is_exchanged_before_checkout(monkeypatch) -> None:
    from gss_core.chatgpt import ChatGPTClient

    seen = {}

    def fake_refresh(self) -> bool:
        seen["auth"] = "Authorization" in self._identity_headers()
        seen["session_token"] = self.session_token
        self.access_token = "exchanged-at"
        return True

    monkeypatch.setattr(ChatGPTClient, "refresh_session", fake_refresh)
    store.clear()
    created = _order_with_session(TestClient(create_app()), _JWE)
    assert created.status_code == 201, created.text
    assert seen == {"auth": False, "session_token": _JWE}
    assert '"accessToken": "exchanged-at"' in vault.get(created.json()["id"]).session


def test_expired_session_token_is_rejected(monkeypatch) -> None:
    from gss_core.chatgpt import ChatGPTClient

    monkeypatch.setattr(ChatGPTClient, "refresh_session", lambda self: False)
    store.clear()
    created = _order_with_session(TestClient(create_app()), _JWE)
    assert created.status_code == 401
    assert "session token" in created.json()["detail"]["message"]
    assert store.orders == {}


@pytest.mark.parametrize("refresh_ok", [False, True])
def test_plus_order_requires_successful_refresh_when_enabled(monkeypatch, refresh_ok):
    from types import SimpleNamespace

    from gss_api.runtime import build_pipeline
    from gss_checkout import UpstreamCheckoutAdapter
    from gss_core.chatgpt import ChatGPTClient, CheckoutSession
    from gss_contracts import OrderStatus

    calls = []

    def refresh():
        calls.append("refresh")
        return refresh_ok

    def create(**kwargs):
        calls.append("checkout")
        return CheckoutSession(checkout_session_id="cs_fixture", publishable_key="pk_fixture",
                               account_id="fixture", checkout_url="https://example.invalid/checkout", currency="USD")

    client = SimpleNamespace(refresh_session=refresh, create_checkout=create, close=lambda: None,
                             _refresh_outcome="empty_session")
    monkeypatch.setenv("GSS_USE_FAKE", "1")
    monkeypatch.setenv("GSS_CHECKOUT_REQUIRE_FRESH_SESSION", "true")
    monkeypatch.setattr(ChatGPTClient, "from_raw_session", lambda *args, **kwargs: client)
    pipeline = build_pipeline()
    pipeline.deps.checkout = UpstreamCheckoutAdapter()
    monkeypatch.setattr("gss_api.routers.orders.build_pipeline", lambda: pipeline)
    store.clear()
    response = _order_with_session(TestClient(create_app()), '{"accessToken":"synthetic-session"}')
    if refresh_ok:
        assert response.status_code == 201
        assert calls == ["refresh", "checkout"]
    else:
        assert response.status_code == 401
        assert response.json()["detail"]["code"] == "session_expired"
        assert calls == ["refresh"]
        assert len(store.orders) == 1
        order = next(iter(store.orders.values()))
        assert order.status is OrderStatus.REJECTED
        assert not store.view(order.id).checkout_session_id


def test_sse_frames_are_valid_json() -> None:
    import json

    from gss_api.routers.events import _sse

    frame = _sse({"type": "init", "ok": True, "none": None, "msg": "已支付"})
    assert frame.startswith("data: ") and frame.endswith("\n\n")
    assert json.loads(frame[len("data: "):]) == {"type": "init", "ok": True, "none": None, "msg": "已支付"}


def test_checkout_effective_proxy_is_kept_only_in_memory(monkeypatch):
    from dataclasses import replace
    from gss_api.runtime import build_pipeline
    pipeline = build_pipeline()
    original = pipeline.deps.checkout.create_checkout
    used = "http://fixture-host.invalid:3010"
    async def checkout(request):
        result = await original(request)
        return replace(result, effective_proxy=used)
    monkeypatch.setattr(pipeline.deps.checkout, "create_checkout", checkout)
    monkeypatch.setattr("gss_api.routers.orders.build_pipeline", lambda: pipeline)
    store.clear()
    client = TestClient(create_app())
    r = client.post("/api/orders", json={"plan": "plus", "billing_country": "EG", "session": "fixture-session"})
    assert r.status_code == 201, r.text
    assert vault.get(r.json()["id"]).proxy == used
    assert "effective_proxy" not in r.json()
    assert used not in r.text


@pytest.mark.parametrize("checkout_country,billing_country,currency", [("EG", "US", "EGP"), ("US", "JP", "USD")])
def test_plus_input_payment_keeps_checkout_currency_and_independent_billing(monkeypatch, checkout_country, billing_country, currency):
    from gss_api.runtime import build_pipeline
    monkeypatch.setenv("GSS_USE_FAKE", "1")
    pipeline = build_pipeline()
    monkeypatch.setattr("gss_api.routers.orders.build_pipeline", lambda: pipeline)
    store.clear()
    client = TestClient(create_app())
    created = client.post("/api/orders", json={"plan": "plus", "billing_country": checkout_country, "session": "fixture-session"})
    assert created.status_code == 201, created.text
    body = created.json()
    address = {"name": "Fixture User", "line1": "Fixture Street", "city": "Fixture City", "state": "OR", "postal_code": "97005", "country": billing_country}
    response = client.post(f"/api/orders/{body['id']}/pay", json={"payment_method_token": "pm_fixture", "billing": address})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["status"] == "delivered"
    assert result["billing_country"] == checkout_country
    assert result["currency"] == currency
    assert result["billing"]["country"] == billing_country
    request = pipeline.deps.payment.calls[0]
    assert request.country == checkout_country
    assert request.billing["country"] == billing_country


def test_refreshed_checkout_credentials_are_kept_only_in_memory(monkeypatch):
    import json
    from dataclasses import replace
    from gss_api.runtime import build_pipeline

    pipeline = build_pipeline()
    original = pipeline.deps.checkout.create_checkout
    renewed = json.dumps({"accessToken": "renewed-fixture-access", "sessionToken": "renewed-fixture-cookie",
                          "deviceId": "recorded-device", "fingerprint": {"ua": "Fixture UA"}})

    async def checkout(request):
        result = await original(request)
        return replace(result, refreshed_session=renewed)

    monkeypatch.setattr(pipeline.deps.checkout, "create_checkout", checkout)
    monkeypatch.setattr("gss_api.routers.orders.build_pipeline", lambda: pipeline)
    store.clear()
    client = TestClient(create_app())
    response = client.post("/api/orders", json={"plan": "plus", "billing_country": "US",
                                               "session": "original-fixture-access"})
    assert response.status_code == 201, response.text
    assert vault.get(response.json()["id"]).session == renewed
    assert "refreshed_session" not in response.json()
    assert "renewed-fixture-access" not in response.text
    assert "renewed-fixture-cookie" not in response.text
