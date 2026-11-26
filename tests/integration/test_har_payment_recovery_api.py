"""Exercise the default HAR engine through the actual payment API routes."""
from pathlib import Path
import runpy
import socket
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from gss_api.main import create_app
from gss_api.store import store
from gss_core.chatgpt import ChatGPTClient
from gss_core.vault import vault

Scenario = runpy.run_path(str(Path(__file__).resolve().parents[1] / "unit" / "test_har_payment_recovery.py"))["RecoveryScenario"]


@pytest.fixture
def flow(monkeypatch):
    monkeypatch.setenv("GSS_PLUS_ENGINE", "har")
    scenario = Scenario(monkeypatch)
    def blocked(*args, **kwargs):
        raise AssertionError("HAR recovery API tests must not contact a live transport")
    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(ChatGPTClient, "from_raw_session", staticmethod(lambda raw, proxy=None: scenario.Client()))
    monkeypatch.setenv("GSS_USE_FAKE", "1")
    store.clear()
    with TestClient(create_app()) as api:
        created = api.post("/api/orders", json={"plan": "plus", "billing_country": "JP", "session": "fixture-session"})
        assert created.status_code == 201, created.text
        oid = created.json()["id"]
        view = store.view(oid)
        view.checkout_session_id = scenario.spec["checkout_id"]
        view.checkout_url = scenario.spec["checkout_url"]
        view.publishable_key = scenario.spec["publishable_key"]
        view.customer_session_client_secret = "cuss_fixture"
        view.amount, view.currency = "1363", "JPY"
        secrets = vault.get(oid)
        secrets.account_id = "account_fixture"
        secrets.checkout_session_id = view.checkout_session_id
        secrets.publishable_key = view.publishable_key
        monkeypatch.setenv("GSS_USE_FAKE", "0")
        body = {"card": scenario.card, "billing": scenario.billing,
            "expected_amount": "1363", "expected_currency": "JPY"}
        yield SimpleNamespace(api=api, oid=oid, path=f"/api/orders/{oid}/bind-and-pay-protocol", scenario=scenario, body=body)
        vault.drop(oid)
    store.clear()


def call(flow, method="post"):
    response = flow.api.post(flow.path, json=flow.body) if method == "post" else flow.api.get(flow.path)
    assert response.status_code == 200, response.text
    return response.json()


def test_har_api_delay_keeps_payment_status_and_does_not_repeat_writes(flow):
    first = call(flow)
    assert (first["state"], first["stage"]) == ("pending", "payment")
    for method in ("get", "post", "get", "post"):
        out = call(flow, method)
        assert out["stage"] == "payment" and out["intent_status"] == "succeeded"
        assert out["order"]["status"] == "paying"
        assert out["telemetry"]["attempt_id"] == first["telemetry"]["attempt_id"]
        assert not out.get("resume_allowed")
    assert flow.scenario.writes() == {"token": 1, "app": 1, "intent": 1}


@pytest.mark.parametrize("status,expected,order_status", [("requires_action", "challenge_required", "requires_action"),
    ("processing", "pending", "paying")])
def test_har_api_query_preserves_actual_action_and_processing_state(flow, status, expected, order_status):
    flow.scenario.state.after_confirm = status
    call(flow)
    for method in ("get", "post"):
        out = call(flow, method)
        assert (out["state"], out["stage"], out["intent_status"]) == (expected, "payment", status)
        assert out["order"]["status"] == order_status
    assert flow.scenario.writes() == {"token": 1, "app": 1, "intent": 1}


@pytest.mark.parametrize("failed,stage,counts", [("token", "setup", {"token": 1, "app": 0, "intent": 0}),
    ("app", "payment", {"token": 1, "app": 1, "intent": 0}),
    ("intent", "payment", {"token": 1, "app": 1, "intent": 1})])
def test_har_api_network_loss_never_replays_an_issued_step(flow, failed, stage, counts):
    flow.scenario.state.fail_at = failed
    first = call(flow)
    assert first["state"] == "unknown" and first["stage"] == stage
    for method in ("get", "post", "get"):
        assert call(flow, method)["stage"] == stage
    assert flow.scenario.writes() == counts


def test_har_api_can_explicitly_resume_original_intent_that_was_never_dispatched(flow):
    flow.scenario.state.stop_before_intent = True
    assert call(flow)["state"] == "unknown"
    ready = call(flow, "get")
    assert ready["stage"] == "payment" and ready["resume_allowed"] is True
    assert flow.scenario.writes() == {"token": 1, "app": 1, "intent": 0}
    resumed = call(flow)
    assert resumed["stage"] == "payment" and not resumed.get("resume_allowed")
    call(flow)
    assert flow.scenario.writes() == {"token": 1, "app": 1, "intent": 1}


def test_har_api_definitive_rejection_is_a_cached_terminal_failure(flow):
    flow.scenario.state.rejected = True
    first = call(flow)
    assert first["state"] == "request_rejected" and first["order"]["status"] == "failed"
    assert call(flow, "get") == call(flow) == first
    assert flow.scenario.writes() == {"token": 1, "app": 1, "intent": 0}


@pytest.mark.parametrize("alias_first,payment_method_id", [(True, None), (False, None), (True, "   ")])
def test_plus_payment_alias_shares_original_operation_and_status(flow, alias_first, payment_method_id):
    if payment_method_id is not None:
        flow.body["payment_method_id"] = payment_method_id
    binding_path = flow.path
    alias_path = f"/api/orders/{flow.oid}/pay-protocol"
    flow.path = alias_path if alias_first else binding_path
    first = call(flow)
    assert (first["state"], first["stage"]) == ("pending", "payment")
    context = vault.get(flow.oid).saved_card_context
    binding = dict(context["plus_token_binding"])
    for path in (binding_path, alias_path):
        flow.path = path
        for method in ("get", "post"):
            out = call(flow, method)
            assert out["intent_status"] == "succeeded"
            assert out["order"]["status"] == "paying"
            assert vault.get(flow.oid).saved_card_context is context
            assert context["plus_token_binding"] == binding
    assert flow.scenario.writes() == {"token": 1, "app": 1, "intent": 1}


@pytest.mark.parametrize("changes", [
    {"expected_amount": None}, {"expected_currency": None},
    {"expected_amount": "1362"}, {"expected_amount": "1364"},
    {"expected_currency": "USD"},
])
def test_plus_payment_alias_requires_current_confirmed_quote_before_context(flow, changes):
    response = flow.api.post(f"/api/orders/{flow.oid}/pay-protocol", json={**flow.body, **changes})
    assert response.status_code == 409, response.text
    assert vault.get(flow.oid).saved_card_context is None
    assert flow.scenario.writes() == {"token": 0, "app": 0, "intent": 0}


@pytest.mark.parametrize("changes", [{"proxy": "http://fixture.invalid:8888"}, {"publishable_key": "pk_other"}])
def test_plus_payment_alias_preserves_checkout_connection_and_key(flow, changes):
    response = flow.api.post(f"/api/orders/{flow.oid}/pay-protocol", json={**flow.body, **changes})
    assert response.status_code == 400, response.text
    assert vault.get(flow.oid).saved_card_context is None
    assert flow.scenario.writes() == {"token": 0, "app": 0, "intent": 0}


@pytest.mark.parametrize("expected,minor", [(None, 1363), ("14.00", 1400)])
def test_hosted_custom_har_entry_supplies_its_confirmed_quote(flow, monkeypatch, expected, minor):
    from gss_api.routers import orders
    from gss_core.stripe_protocol import PaymentOutcome

    view = store.view(flow.oid)
    view.checkout_flow = "hosted"
    view.checkout_kind = "custom"
    view.amount, view.currency = "13.63", "USD"
    observed = []

    class Probe:
        def __init__(self, **kwargs):
            assert kwargs["currency"] == "USD"
        def pay_from_url(self):
            observed.append(self.expected_amount_minor)
            return PaymentOutcome(state="pending", message="fixture quote probe")
        def close(self):
            observed.append("closed")

    monkeypatch.setattr(orders, "PlusHarProtocol", Probe)
    response = flow.api.post(f"/api/orders/{flow.oid}/pay-protocol", json={
        **flow.body, "expected_amount": expected, "expected_currency": "USD"})
    assert response.status_code == 200, response.text
    assert observed == [minor, "closed"]
    assert flow.scenario.writes() == {"token": 0, "app": 0, "intent": 0}


def test_captured_decline_shape_preserves_bank_error_without_optional_customer(flow, monkeypatch):
    original = flow.scenario.stripe.post
    flow.scenario.state.after_confirm = "requires_payment_method"

    def declined(url, **kwargs):
        response = original(url, **kwargs)
        if url.endswith("/confirm"):
            intent = dict(response.json())
            intent.pop("customer", None)
            intent["payment_method"] = None
            error = {"type": "card_error", "code": "card_declined", "decline_code": "card_velocity_exceeded",
                "message": "Fixture card balance or limit exceeded", "payment_method": {"id": "pm_fixture"}}
            intent["last_payment_error"] = dict(error)
            response.status_code = 402
            response._payload = {"error": {**error, "payment_intent": intent}}
        return response

    monkeypatch.setattr(flow.scenario.stripe, "post", declined)
    out = call(flow)
    assert (out["state"], out["code"], out["decline_code"]) == (
        "card_declined", "card_declined", "card_velocity_exceeded")
    assert out["order"]["status"] == "failed"
    flow.path = f"/api/orders/{flow.oid}/pay-protocol"
    assert call(flow, "get") == call(flow) == out
    assert flow.scenario.writes() == {"token": 1, "app": 1, "intent": 1}
