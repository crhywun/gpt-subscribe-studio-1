"""Team billing over an in-memory transport. Invoice examples use recorded amounts and fixture IDs."""
from __future__ import annotations

import asyncio
import copy
import json
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient

from gss_api.main import create_app
from gss_api.store import store
from gss_core.vault import vault


TERMS = {"workspace_name": "研发组", "seat_quantity": 8, "price_interval": "year", "billing_country": "US"}
KEY = {"Idempotency-Key": "team-fixture-key"}
HOSTED = "https://pay.openai.com/c/pay/team-fixture"


@pytest.fixture
def billing(monkeypatch):
    store.clear()
    monkeypatch.setenv("GSS_TEAM_BILLING_URL", "https://billing.example.invalid/team/orders")
    monkeypatch.setenv("GSS_TEAM_BILLING_TOKEN", "fixture-api-token")
    requests = []
    snapshot = dict(plan="team", checkout_id="checkout-fixture", terms=TERMS.copy(), payment_status="open",
                    checkout_url=HOSTED, amount=None, currency=None)
    control = {"drop_next_response": False, "status": 200, "expected_terms": TERMS.copy()}

    async def handle(request):
        await asyncio.sleep(0)  # Yield during I/O so concurrent requests actually overlap.
        assert request.url.host == "billing.example.invalid"
        assert request.headers["Authorization"] == "Bearer fixture-api-token"
        assert not request.headers.get("Cookie")
        order_id = request.url.path.rsplit("/", 1)[1]
        requests.append((request.method, order_id))
        if request.method == "PUT":
            assert request.headers["Idempotency-Key"] == order_id
            assert json.loads(request.content) == {"plan": "team", "terms": control["expected_terms"]}
        else:
            assert request.method == "GET" and not request.content
        if control["drop_next_response"]:
            control["drop_next_response"] = False
            raise httpx.ReadTimeout("test lost response", request=request)
        return httpx.Response(control["status"], json={"order_id": order_id, **snapshot})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw))
    yield TestClient(create_app()), snapshot, requests, control, real_client
    store.clear()


def create(api, headers=KEY, **overrides):
    return api.post("/api/orders", headers=headers, json={"plan": "team", "checkout_flow": "connector", **TERMS, **overrides})


def test_missing_connector_and_missing_key_do_not_create_orders(billing, monkeypatch):
    api, _, requests, _, _ = billing
    assert api.get("/api/team-billing").json() == {"available": True}
    assert create(api, headers={}).status_code == 400
    with monkeypatch.context() as invalid:
        invalid.setenv("GSS_TEAM_BILLING_URL", "https://billing.example.invalid:65536/orders")
        assert api.get("/api/team-billing").json() == {"available": False}
    monkeypatch.delenv("GSS_TEAM_BILLING_TOKEN")
    assert api.get("/api/team-billing").json() == {"available": False}
    assert create(api).status_code == 503
    assert not requests and not store.orders


@pytest.mark.parametrize("fields", [
    {"workspace_name": "   "}, {"workspace_name": "A" * 101}, {"workspace_name": "a\nb"},
    {"seat_quantity": True}, {"seat_quantity": "8"}, {"seat_quantity": 2.5},
    {"seat_quantity": 0}, {"seat_quantity": 1000}, {"price_interval": "week"}, {"billing_country": "XX"},
    {"promo_code": "A" * 201},
])
def test_invalid_terms_stop_before_issuing_checkout(billing, fields):
    api, _, requests, _, _ = billing
    assert create(api, **fields).status_code == 422
    assert not requests and not store.orders


@pytest.mark.parametrize(("seats", "interval"), [(1, "month"), (2, "month"), (999, "year"), (None, "month")])
def test_supported_intervals_and_seat_limits_reach_merchant(billing, seats, interval):
    api, snapshot, _, control, _ = billing
    terms = {**TERMS, "seat_quantity": seats if seats is not None else 5, "price_interval": interval}
    snapshot["terms"] = control["expected_terms"] = terms
    body = {"plan": "team", "checkout_flow": "connector", **terms}
    if seats is None:
        del body["seat_quantity"]
    result = api.post("/api/orders", headers=KEY, json=body)
    assert result.status_code == 201 and {k: result.json()[k] for k in TERMS} == terms


def test_same_key_returns_original_order_and_cannot_change_terms(billing):
    api, _, requests, _, _ = billing
    response = create(api, workspace_name="  研发组 ", billing_country="us", session="unused test input")
    assert response.status_code == 201, response.text
    order = response.json()
    assert {k: order[k] for k in TERMS} == TERMS
    assert order["checkout_url"] == HOSTED and order["status"] == "awaiting_payment"
    assert order["amount"] is None and order["currency"] is None
    assert vault.get(order["id"]) is None
    assert create(api).json()["id"] == order["id"]
    assert create(api, seat_quantity=9).status_code == 409
    assert create(api, plan="plus").status_code == 409
    assert requests == [("PUT", order["id"])]


def test_team_promotion_is_optional_and_kept_with_the_original_order(billing):
    api, snapshot, requests, control, _ = billing
    direct = create(api, promo_code="   ")
    assert direct.status_code == 201
    assert direct.json()["team_promo_requested"] is False

    code = "FIXTURE-OFFER"
    promo_key = {"Idempotency-Key": "team-promo-retry"}
    snapshot["terms"] = control["expected_terms"] = {**TERMS, "promo_code": code}
    created = create(api, headers=promo_key, promo_code=f" {code} ")
    assert created.status_code == 201
    promo_order = created.json()
    assert promo_order["team_promo_requested"] is True
    assert promo_order["promo_code"] is None and code not in created.text
    assert create(api, headers=promo_key, promo_code=code).json()["id"] == promo_order["id"]
    assert create(api, headers=promo_key).status_code == 409
    assert create(api, headers=promo_key, promo_code="OTHER-CODE").status_code == 409

    store.clear()
    restored = api.get("/api/team-billing/order", headers=promo_key)
    assert restored.status_code == 200
    assert restored.json() == promo_order
    assert requests == [("PUT", direct.json()["id"]), ("PUT", promo_order["id"]), ("GET", promo_order["id"])]


@pytest.mark.parametrize(("provider_status", "expected_status"), [(422, 422), (200, 502)])
def test_team_promotion_failure_never_continues_as_a_direct_order(billing, provider_status, expected_status):
    api, _, requests, control, _ = billing
    control["expected_terms"] = {**TERMS, "promo_code": "FIXTURE-OFFER"}
    control["status"] = provider_status
    rejected = create(api, promo_code="FIXTURE-OFFER")
    assert rejected.status_code == expected_status
    assert len(requests) == 1 and requests[0][0] == "PUT"
    assert not store.orders


def test_lost_creation_response_reuses_provider_order_across_restart(billing):
    api, _, requests, control, _ = billing
    control["drop_next_response"] = True
    assert create(api).status_code == 503
    first_id = requests[0][1]
    store.clear()
    assert create(api).json()["id"] == first_id
    assert requests == [("PUT", first_id), ("PUT", first_id)]


@pytest.mark.parametrize("method", ["get", "post"])
def test_evicted_team_order_is_restored_read_only(billing, method):
    api, snapshot, requests, _, _ = billing
    order_id = create(api).json()["id"]
    path = f"/api/orders/{order_id}"
    url = path if method == "get" else path + "/verify"
    store.clear()
    fetch = getattr(api, method)
    assert fetch(url).status_code == 404
    assert fetch(url, headers={"Idempotency-Key": "other"}).status_code == 404
    assert requests == [("PUT", order_id)]
    snapshot.update(payment_status="paid", amount="213.00", currency="USD", workspace_id="ws-9")
    restored = fetch(url, headers=KEY).json()
    assert restored["id"] == order_id and restored["status"] == "verifying"
    assert {k: restored[k] for k in TERMS} == TERMS
    assert requests == [("PUT", order_id), ("GET", order_id)]
    assert create(api).json() == restored
    assert create(api, workspace_name="另一组").status_code == 409
    snapshot["workspace_active"] = True
    assert api.post(path + "/verify", headers=KEY).json()["status"] == "delivered"
    assert requests == [("PUT", order_id), ("GET", order_id), ("GET", order_id)]


def test_lookup_by_creation_key_recovers_without_an_order_number(billing):
    api, _, requests, control, _ = billing
    endpoint = "/api/team-billing/order"
    assert api.get(endpoint).status_code == 400
    assert not requests
    control["drop_next_response"] = True
    assert create(api).status_code == 503
    order_id = requests[0][1]
    store.clear()
    restored = api.get(endpoint, headers=KEY)
    assert restored.status_code == 200 and restored.json()["id"] == order_id
    assert "no-store" in restored.headers["Cache-Control"]
    assert "Idempotency-Key" in restored.headers["Vary"]
    assert api.get(endpoint, headers=KEY).json() == restored.json()
    assert requests == [("PUT", order_id), ("GET", order_id)]


def test_unknown_creation_key_only_reads_and_can_be_retried(billing):
    api, _, requests, control, _ = billing
    endpoint = "/api/team-billing/order"
    control["status"] = 404
    missing = api.get(endpoint, headers=KEY)
    assert missing.status_code == 404 and "no-store" in missing.headers["Cache-Control"]
    control["status"] = 503
    assert api.get(endpoint, headers=KEY).status_code == 503
    assert not store.orders
    control["status"] = 200
    created = create(api)
    assert created.status_code == 201
    order_id = created.json()["id"]
    assert requests == [("GET", order_id), ("GET", order_id), ("PUT", order_id)]


def test_evicted_order_requires_matching_receipt_and_handles_missing(billing):
    api, snapshot, _, control, _ = billing
    order_id = create(api).json()["id"]
    path = "/api/orders/" + order_id
    store.clear()
    snapshot["order_id"] = "wrong"
    assert api.get(path, headers=KEY).status_code == 502
    control["status"] = 404
    assert api.get(path, headers=KEY).status_code == 404
    control["status"] = 409
    assert create(api).status_code == 409
    assert not store.orders


def test_withdrawn_quote_shows_unknown_until_settlement(billing):
    api, snapshot, _, _, _ = billing
    snapshot.update(amount="100.00", currency="USD")
    order = create(api).json()
    assert order["amount"] == "100.00"
    snapshot.update(payment_status="processing", amount=None)
    pending = api.post(f"/api/orders/{order['id']}/verify").json()
    assert pending["status"] == "paying" and pending["amount"] is None


def native_monthly_receipt(billing):
    api, snapshot, _, control, _ = billing
    terms = {**TERMS, "billing_country": "EG", "seat_quantity": 1, "price_interval": "month"}
    control["expected_terms"] = terms
    # Only invoice fields from the observed single-seat quote. Identifiers and URLs are fixtures.
    total = {key: {"minorUnitsAmount": value} for key, value in {
        "subtotal": 115000, "discount": 23000, "taxExclusive": 12880,
        "appliedBalance": 0, "total": 104880,
    }.items()}
    native = {
        "checkout_session_id": "checkout-example", "checkout_ui_mode": "custom", "plan_name": "chatgptteamplan",
        "status": "open", "payment_status": "unpaid", "url": "https://chatgpt.com/checkout/example",
        "business_minimum_seats": 1, "business_maximum_seats": 200,
        "checkout_state": {
            "currency": "egp", "total": total,
            "lineItems": [{"quantity": 1, "recurring": {"interval": "month"}, "total": {"minorUnitsAmount": 127880}}],
            "discountAmounts": [{"recurring": {"type": "repeating", "durationInMonths": 48}}],
        },
    }
    snapshot.clear()
    snapshot.update(plan="team", terms=terms, checkout_session=native)
    return api, snapshot, terms, native, total


def test_native_monthly_quote_repricing_payment_and_delivery(billing):
    api, snapshot, terms, native, total = native_monthly_receipt(billing)
    created = create(api, **terms)
    assert created.status_code == 201, created.text
    first = created.json()
    assert first["checkout_kind"] == "custom" and first["status"] == "awaiting_payment"
    assert first["currency"] == "EGP" and Decimal(first["amount"]) == Decimal("1048.80")
    quote = first["team_quote"]
    assert Decimal(quote["tax_exclusive"]) == Decimal("128.80") and quote["duration_months"] == 48
    assert quote["percent_off"] is None and quote["max_discounted_seats"] is None

    path = f"/api/orders/{first['id']}/verify"
    del native["url"]  # Later snapshots refer to the same checkout.
    total["taxExclusive"]["minorUnitsAmount"] = 0
    total["total"]["minorUnitsAmount"] = 92000
    snapshot["applied_offer"] = {"percent_off": "20", "duration_months": 48, "max_discounted_seats": 1}
    result = api.post(path, headers=KEY).json()
    quote = result["team_quote"]
    assert result["checkout_url"] == first["checkout_url"] and Decimal(result["amount"]) == 920
    assert {key: Decimal(quote[key]) for key in ("subtotal", "discount", "tax_exclusive", "applied_balance")} == {
        "subtotal": 1150, "discount": 230, "tax_exclusive": 0, "applied_balance": 0,
    }
    assert Decimal(quote["percent_off"]) == 20 and quote["max_discounted_seats"] == 1

    intent = {"id": "pi_example", "object": "payment_intent", "currency": "egp", "amount": 92000, "status": "processing"}
    snapshot.update(payment_intent_id="pi_example", payment_intent=intent)
    assert api.post(path, headers=KEY).json()["status"] == "paying"
    intent["status"] = "succeeded"
    paid = api.post(path, headers=KEY).json()
    assert paid["status"] == "verifying" and paid["checkout_url"] is None
    assert paid["subscription"]["active"] is False and paid["subscription"]["channel"] == "custom"
    snapshot.update(workspace_id="ws-example", workspace_active=True)
    snapshot["payment_intent_id"] = intent["id"] = "pi_other"
    assert api.post(path, headers=KEY).status_code == 502
    assert api.get(f"/api/orders/{first['id']}").json() == paid
    snapshot["payment_intent_id"] = intent["id"] = "pi_example"
    delivered = api.post(path, headers=KEY).json()
    assert delivered["status"] == "delivered" and delivered["subscription"]["active"] is True


def test_same_checkout_can_change_from_five_seats_to_one_before_payment(billing):
    api, snapshot, terms, native, total = native_monthly_receipt(billing)
    _, _, requests, _, _ = billing
    line = native["checkout_state"]["lineItems"][0]
    terms["seat_quantity"] = 5
    native["url"] = None  # The captured custom checkout was already open in the provider UI.
    line.update(quantity=5, lineRole="recurring", seatType="default")
    single_seat = copy.deepcopy(total)
    total.clear()
    total["total"] = {"minorUnitsAmount": 524400}
    created = create(api, **terms)
    assert created.status_code == 201, created.text
    order_id = created.json()["id"]
    path = f"/api/orders/{order_id}/verify"
    assert created.json()["seat_quantity"] == 5 and Decimal(created.json()["amount"]) == 5244
    assert created.json()["checkout_url"] is None and created.json()["team_quote"] is None

    line["quantity"] = 1
    total.update(single_seat)
    revised = api.post(path, headers=KEY).json()
    assert revised["id"] == order_id and revised["seat_quantity"] == 1
    assert Decimal(revised["amount"]) == Decimal("1048.80")
    assert create(api, **terms).json() == revised
    assert create(api, **{**terms, "seat_quantity": 1}).status_code == 409
    assert requests == [("PUT", order_id), ("GET", order_id)]

    total.update(taxExclusive={"minorUnitsAmount": 0}, total={"minorUnitsAmount": 92000})
    native.update(status="complete", payment_status="paid")
    store.clear()
    paid = api.get("/api/team-billing/order", headers=KEY).json()
    assert paid["status"] == "verifying" and paid["seat_quantity"] == 1 and Decimal(paid["amount"]) == 920
    snapshot.update(workspace_active=True, workspace_id="ws-fixture")
    line["quantity"] = 2
    assert api.post(path, headers=KEY).status_code == 502
    line["quantity"] = 1
    line["recurring"]["interval"] = "year"
    assert api.post(path, headers=KEY).status_code == 502
    assert api.get(f"/api/orders/{order_id}").json() == paid
    line["recurring"]["interval"] = "month"
    assert api.post(path, headers=KEY).json()["status"] == "delivered"


def test_payment_only_update_preserves_or_explicitly_withdraws_last_breakdown(billing):
    api, snapshot, terms, native, _ = native_monthly_receipt(billing)
    created = create(api, **terms).json()
    verify = f"/api/orders/{created['id']}/verify"
    del snapshot["checkout_session"]
    snapshot.update(checkout_id=native["checkout_session_id"], currency="EGP", amount="1048.80",
                    payment_intent_id="pi_example", payment_intent={"id": "pi_example", "object": "payment_intent",
                    "amount": 104880, "currency": "egp", "status": "succeeded"})
    paid = api.post(verify, headers=KEY).json()
    assert paid["status"] == "verifying" and paid["team_quote"] == created["team_quote"]
    snapshot["team_quote"] = None
    assert api.post(verify, headers=KEY).json()["team_quote"] is None


def test_incomplete_and_conflicting_native_quotes(billing):
    api, snapshot, terms, native, total = native_monthly_receipt(billing)
    del total["taxExclusive"]
    first = create(api, **terms).json()
    assert first["team_quote"] is None and Decimal(first["amount"]) == Decimal("1048.80")
    path = f"/api/orders/{first['id']}"
    snapshot["amount"] = "100.00"
    assert api.post(path + "/verify").status_code == 502
    assert api.get(path).json() == first
    del snapshot["amount"]
    total["taxExclusive"] = {"minorUnitsAmount": 12880}
    snapshot["payment_intent_id"] = "pi_current"
    intent = {"id": "pi_different", "object": "payment_intent", "currency": "egp", "amount": 104880, "status": "succeeded"}
    snapshot["payment_intent"] = intent
    assert api.post(path + "/verify").status_code == 502
    intent["id"] = "pi_current"
    intent["amount"] = 92000
    assert api.post(path + "/verify").status_code == 502
    intent["amount"] = 104880
    intent["currency"] = "usd"
    assert api.post(path + "/verify").status_code == 502
    del snapshot["payment_intent"], snapshot["payment_intent_id"]
    native["business_minimum_seats"] = 2
    assert api.post(path + "/verify").status_code == 502
    assert api.get(path).json() == first


def test_parallel_creation_only_issues_one_checkout(billing):
    api, _, requests, _, real_client = billing

    async def run():
        async with real_client(transport=httpx.ASGITransport(app=api.app), base_url="http://testserver") as concurrent:
            responses = await asyncio.gather(*[concurrent.post("/api/orders", headers=KEY, json={"plan": "team", "checkout_flow": "connector", **TERMS}) for _ in range(4)])
            assert all(res.status_code == 201 for res in responses)
            assert len({res.json()["id"] for res in responses}) == 1

    asyncio.run(run())
    assert len(requests) == 1


def test_hosted_payment_and_workspace_activation_are_distinct(billing):
    api, snapshot, requests, _, _ = billing
    order_id = create(api).json()["id"]
    path = f"/api/orders/{order_id}"
    assert api.post(path + "/pay", json={}).status_code == 409
    assert api.post(path + "/pay-protocol", json={"billing": {"name": "Example", "line1": "fixture", "city": "A", "postal_code": "AB", "country": "US"}}).status_code == 409
    assert api.post(path + "/verify?paid=true").json()["status"] == "awaiting_payment"
    snapshot.update(payment_status="processing", checkout_url=None)
    processing = api.post(path + "/verify").json()
    assert processing["status"] == "paying" and processing["checkout_url"] is None
    snapshot.update(payment_status="paid", amount="213.00", currency="USD", workspace_id="workspace-a")
    paid = api.post(path + "/verify").json()
    assert paid["status"] == "verifying" and paid["subscription"]["active"] is False
    snapshot.update(payment_status="open", amount="10.00", checkout_url=HOSTED)
    stale = api.post(path + "/verify").json()
    assert stale["status"] == "verifying" and stale["amount"] == "213.00" and not stale["checkout_url"]
    snapshot.update(payment_status="paid", workspace_active=True, amount="213.00", workspace_id="workspace-b")
    assert api.post(path + "/verify").status_code == 502
    snapshot["workspace_id"] = "workspace-a"
    snapshot["amount"] = "214.00"
    assert api.post(path + "/verify").status_code == 502
    snapshot["amount"] = "213.00"
    active = api.post(path + "/verify").json()
    assert active["status"] == "delivered" and active["subscription"]["active"] is True
    count = len(requests)
    assert api.post(path + "/verify").json() == active
    assert len(requests) == count and all(method == "GET" for method, _ in requests[1:])


def test_mismatched_receipts_and_unknown_amount_never_deliver(billing):
    api, snapshot, _, _, _ = billing
    created = create(api).json()
    path = "/api/orders/" + created["id"]
    original = copy.deepcopy(snapshot)
    for patch in (
        {"order_id": "different"}, {"checkout_id": "different"}, {"plan": "plus"},
        {"terms": {**TERMS, "seat_quantity": 9}}, {"terms": {**TERMS, "price_interval": "month"}},
        {"terms": {**TERMS, "workspace_name": "别的工作区"}},
        {"checkout_url": "https://pay.openai.com.example.invalid/pay"},
        {"checkout_url": "https://checkout.stripe.com@billing.example.invalid/pay"},
        {"payment_status": "paid", "amount": None}, {"payment_status": "no_payment_required", "amount": "1", "currency": "USD"},
        {"workspace_active": True, "workspace_id": None},
    ):
        snapshot.clear()
        snapshot.update(original, **patch)
        assert api.post(path + "/verify?paid=true").status_code == 502, patch
        assert api.get(path).json() == created
    snapshot.clear()
    snapshot.update(original, payment_status="no_payment_required", amount="0.00", currency="USD", workspace_active=True, workspace_id="trial-team")
    confirmed = api.post(path + "/verify").json()
    assert confirmed["status"] == "delivered" and confirmed["amount"] == "0.00"


@pytest.mark.parametrize("terminal", ["expired", "failed"])
def test_closed_checkout_stops_offering_payment(billing, terminal):
    api, snapshot, requests, _, _ = billing
    created = create(api).json()
    snapshot["payment_status"] = terminal
    path = f"/api/orders/{created['id']}/verify"
    closed = api.post(path).json()
    assert closed["status"] == "failed" and closed["checkout_url"] is None
    assert api.post(path).json() == closed
    assert [method for method, _ in requests] == ["PUT", "GET"]
