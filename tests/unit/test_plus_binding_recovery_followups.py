"""Offline follow-ups exercise quote consent, atomic recovery and settlement.

The shared producers preserve upstream state while each run creates a fresh
engine. Only fixture responses change; payment decisions use the real protocol.
"""
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
import runpy
import socket
from urllib.parse import urlsplit

import curl_cffi
from curl_cffi import requests
import httpx
import pytest

_BINDING = runpy.run_path(str(Path(__file__).with_name("test_plus_submission_binding.py")))
Scenario = _BINDING["Scenario"]
pause_before_app = _BINDING["pause_before_app"]


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    attempts = []

    def blocked(*args, **kwargs):
        attempts.append("live transport")
        raise AssertionError("Unexpected live transport in Plus recovery follow-ups")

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
    # The engine catches upstream exceptions; swallowed transport attempts also fail.
    assert not attempts, attempts


def original_payment_context(flow):
    keys = ("amount", "amount_minor", "currency", "customer_id", "account_id",
            "payment_method_id", "confirmation_token", "plus_token_binding")
    return {key: deepcopy(flow.context[key]) for key in keys}


def assert_unbound(flow):
    for key in ("intent_id", "intent_secret", "plus_intent_bound"):
        assert not flow.context.get(key), (key, flow.context.get(key))
    assert flow.instances[-1].intent_id == ""
    assert flow.instances[-1].intent_secret == ""
    assert flow.context.get("stripe_confirmation_started") is not True


def run_followup(flow, read_only):
    app_before, stripe_before = len(flow.app.calls), len(flow.stripe.calls)
    result = flow.run(read_only)
    if read_only:
        assert not any(method == "POST" for method, *_ in flow.app.calls[app_before:])
        assert not any(method == "POST" for method, *_ in flow.stripe.calls[stripe_before:])
    return result


def ack_calls(flow):
    return [call for call in flow.app.calls
            if call[1] == "/backend-api/payments/checkout_session"]


def lose_app_response(flow):
    flow.state.fail_at = "app"
    first = flow.run()
    assert (first["state"], first["stage"]) == ("unknown", "payment"), first
    assert flow.writes() == {"token": 1, "app": 1, "intent": 0}
    assert flow.context["app_confirmation_started"] is True
    assert_unbound(flow)
    flow.state.fail_at = ""
    return original_payment_context(flow)


def disclose_candidate(flow, monkeypatch, *, intent_id=None, secret=None):
    """Expose a mutable upstream candidate without touching saved engine state."""
    candidate = {"id": intent_id or flow.intent_id,
                 "client_secret": secret or flow.secret}
    request = flow.app.request
    kind = "setup_intent" if flow.intent_id.startswith("seti_") else "payment_intent"

    def changed(method, url, **kwargs):
        response = request(method, url, **kwargs)
        if method == "GET" and urlsplit(url).path.startswith("/backend-api/payments/checkout/"):
            response.json()[kind] = deepcopy(candidate)
        return response

    monkeypatch.setattr(flow.app, "request", changed)
    return candidate


def observe_intent_reads(flow, monkeypatch):
    """Script Stripe responses, recording the actual request and returned payload."""
    retrieve = flow.Client.retrieve_stripe_intent
    control = {"changes": {}, "result": "payload"}
    reads = []

    def changed(client, **kwargs):
        record = {"request": deepcopy(kwargs)}
        reads.append(record)
        payload = deepcopy(retrieve(client, **kwargs))
        payload["payment_method"] = "pm_fixture"
        payload.update(deepcopy(control["changes"]))
        if control["result"] == "exception":
            raise TimeoutError("fixture Stripe recovery GET response lost")
        if control["result"] == "empty":
            payload = {}
        record["response"] = deepcopy(payload)
        return payload

    monkeypatch.setattr(flow.Client, "retrieve_stripe_intent", changed)
    return control, reads


@pytest.mark.parametrize("setup,minor", [(False, 1363), (True, 0)], ids=["payment", "free_setup"])
def test_cached_quote_never_becomes_consent_on_second_post(monkeypatch, setup, minor):
    flow = Scenario(monkeypatch, setup=setup, minor=minor)
    flow.spec.update(expected_amount=None, amount=None)

    for _ in range(2):
        result = flow.run()
        assert (result["state"], result["stage"]) == ("pending", "checkout"), result
        assert not result.get("resume_allowed")
        assert flow.writes() == {"token": 0, "app": 0, "intent": 0}
        assert flow.context["quoted"] is True
        assert flow.context["amount_minor"] == minor
        assert flow.context["amount"] == Decimal(minor)
        assert flow.context["currency"] == "JPY"
        assert not flow.context.get("plus_token_binding")
        assert flow.spec["expected_amount"] is flow.spec["amount"] is None
    assert len(flow.instances) == 2


@pytest.mark.parametrize("field,value", [
    ("currency", "USD"),
    ("publishable_key", "pk_live_foreign_fixture"),
    ("processor", "openai_ie"),
    ("account_id", "account_foreign_fixture"),
    ("checkout_id", "oaics_foreignfixture"),
    ("plan", "pro"),
], ids=["currency", "key", "processor", "account", "checkout", "pro_plan"])
def test_prepared_token_rejects_changed_spec_without_context_pollution(monkeypatch, field, value):
    flow = Scenario(monkeypatch)
    pause_before_app(flow, monkeypatch)
    assert flow.run()["state"] == "unknown"
    assert flow.writes() == {"token": 1, "app": 0, "intent": 0}
    original = original_payment_context(flow)
    original_spec = deepcopy(flow.spec)
    flow.spec[field] = value

    for read_only in (True, False, True, False):
        result = run_followup(flow, read_only)
        assert result["state"] == "unknown", result
        assert not result.get("resume_allowed")
        assert original_payment_context(flow) == original
        assert flow.writes() == {"token": 1, "app": 0, "intent": 0}
        assert flow.context.get("app_confirmation_started") is not True
        assert not ack_calls(flow)

    # Returning to the original spec proves a rejected change did not spoil resume.
    flow.spec.clear()
    flow.spec.update(original_spec)
    assert run_followup(flow, True).get("resume_allowed") is True
    assert flow.writes() == {"token": 1, "app": 0, "intent": 0}
    assert flow.run()["intent_status"] == "succeeded"
    assert original_payment_context(flow) == original
    assert flow.writes() == {"token": 1, "app": 1, "intent": 1}


@pytest.mark.parametrize("changes,response", [
    ({"customer": "cus_foreign_fixture"}, "payload"),
    ({"customer": {"id": "cus_foreign_fixture"}}, "payload"),
    ({"amount": 1362}, "payload"),
    ({"amount": 1364}, "payload"),
    ({"currency": "usd"}, "payload"),
    ({"payment_method": "pm_foreign_fixture"}, "payload"),
    ({"payment_method": {"id": "pm_foreign_fixture"}}, "payload"),
    ({"client_secret": "pi_foreign_fixture_secret_other"}, "payload"),
    ({}, "empty"),
    ({}, "exception"),
], ids=["customer", "expanded_customer", "lower_amount", "higher_amount", "currency",
        "method", "expanded_method", "secret", "empty_get", "failed_get"])
def test_foreign_candidate_failed_verification_preserves_later_original_recovery(
        monkeypatch, changes, response):
    flow = Scenario(monkeypatch)
    original = lose_app_response(flow)
    foreign_id = "pi_foreign_fixture"
    foreign_secret = foreign_id + "_secret_fixture"
    candidate = disclose_candidate(flow, monkeypatch, intent_id=foreign_id, secret=foreign_secret)
    control, reads = observe_intent_reads(flow, monkeypatch)
    control["changes"] = {"id": foreign_id, "client_secret": foreign_secret, **deepcopy(changes)}
    control["result"] = response

    for read_only in (True, False, True):
        before = len(reads)
        result = run_followup(flow, read_only)
        assert result["state"] == "unknown", result
        assert not result.get("resume_allowed")
        assert len(reads) > before, "The disclosed candidate needs a Stripe GET"
        for read in reads[before:]:
            assert read["request"] == {"intent_id": foreign_id, "client_secret": foreign_secret,
                                       "publishable_key": flow.spec["publishable_key"]}
            if response == "payload":
                assert read["response"]["id"] == foreign_id
        assert_unbound(flow)
        assert original_payment_context(flow) == original
        assert "har_terminal_result" not in flow.context
        assert not ack_calls(flow)
        assert flow.writes() == {"token": 1, "app": 1, "intent": 0}

    candidate.update(id=flow.intent_id, client_secret=flow.secret)
    control.update(changes={}, result="payload")
    ready = run_followup(flow, True)
    assert (ready["state"], ready["stage"]) == ("pending", "payment"), ready
    assert ready.get("resume_allowed") is True
    assert flow.context["intent_id"] == flow.context["plus_intent_bound"] == flow.intent_id
    assert flow.context["intent_secret"] == flow.secret
    assert original_payment_context(flow) == original
    assert flow.writes() == {"token": 1, "app": 1, "intent": 0}

    for read_only in (False, True, False):
        result = run_followup(flow, read_only)
        assert (result["state"], result["intent_status"]) == ("pending", "succeeded"), result
        assert not result.get("resume_allowed")
        assert flow.writes() == {"token": 1, "app": 1, "intent": 1}
        assert original_payment_context(flow) == original
    confirms = [route for method, route in flow.stripe.calls
                if method == "POST" and route.endswith("/confirm")]
    assert confirms == [f"/v1/payment_intents/{flow.intent_id}/confirm"]


@pytest.mark.parametrize("candidate", [
    {"id": "pi_foreign_fixture"},
    {"id": "pi_foreign_fixture", "client_secret": "pi_other_fixture_secret_fixture"},
    {"id": "seti_foreign_fixture", "client_secret": "seti_foreign_fixture_secret_fixture"},
], ids=["missing_secret", "id_secret_conflict", "setup_for_nonzero_quote"])
def test_malformed_checkout_candidate_stops_before_stripe_lookup(monkeypatch, candidate):
    flow = Scenario(monkeypatch)
    original = lose_app_response(flow)
    disclosed = disclose_candidate(flow, monkeypatch)
    disclosed.clear()
    disclosed.update(deepcopy(candidate))
    _, reads = observe_intent_reads(flow, monkeypatch)

    for read_only in (True, False):
        result = run_followup(flow, read_only)
        assert result["state"] == "unknown", result
        assert not result.get("resume_allowed")
        assert reads == []
        assert_unbound(flow)
        assert original_payment_context(flow) == original
        assert flow.writes() == {"token": 1, "app": 1, "intent": 0}
        assert not ack_calls(flow)


_COMPLETE_CASES = [
    (False, 1363, "customer"),
    (False, 1363, "amount"),
    (False, 1363, "currency"),
    (False, 1363, "method"),
    (False, 1363, "secret"),
    (False, 1363, "requires_method"),
    (False, 1363, "requires_method_with_error"),
    (False, 1363, "missing_candidate"),
    (False, 1363, "empty_get"),
    (False, 1363, "failed_get"),
    (True, 0, "customer"),
    (True, 0, "method"),
    (True, 0, "secret"),
    (True, 0, "wrong_type"),
    (True, 0, "requires_method"),
    (True, 0, "requires_method_with_error"),
    (True, 0, "missing_candidate"),
    (True, 0, "empty_get"),
    (True, 0, "failed_get"),
]


@pytest.mark.parametrize("setup,minor,fault", _COMPLETE_CASES,
                         ids=[f"{'si' if setup else 'pi'}_{fault}" for setup, _, fault in _COMPLETE_CASES])
def test_lost_app_response_complete_page_needs_verified_succeeded_intent(
        monkeypatch, setup, minor, fault):
    flow = Scenario(monkeypatch, setup=setup, minor=minor)
    original = lose_app_response(flow)
    flow.state.complete = True
    flow.state.intent_status = "succeeded"
    if fault != "missing_candidate":
        disclose_candidate(flow, monkeypatch)
    control, reads = observe_intent_reads(flow, monkeypatch)
    changes = {
        "customer": {"customer": "cus_foreign_fixture"},
        "amount": {"amount": 1364},
        "currency": {"currency": "usd"},
        "method": {"payment_method": "pm_foreign_fixture"},
        "secret": {"client_secret": flow.intent_id + "_secret_other"},
        "wrong_type": {"object": "payment_intent"},
        "requires_method": {"status": "requires_payment_method"},
        "requires_method_with_error": {"status": "requires_payment_method",
            "last_setup_error" if setup else "last_payment_error": {
                "code": "card_declined", "decline_code": "insufficient_funds",
                "message": "Fixture original intent declined"}},
    }
    control["changes"] = changes.get(fault, {})
    control["result"] = {"empty_get": "empty", "failed_get": "exception"}.get(fault, "payload")

    for read_only in (True, False, True, False):
        before = len(reads)
        result = run_followup(flow, read_only)
        # Complete and a contradictory decline are unverified, not a sticky decline.
        assert result["state"] == "unknown", result
        assert not result.get("resume_allowed")
        assert original_payment_context(flow) == original
        assert flow.writes() == {"token": 1, "app": 1, "intent": 0}
        assert not ack_calls(flow)
        assert "har_terminal_result" not in flow.context
        if fault == "missing_candidate":
            assert reads == []
        else:
            assert len(reads) > before, "Completion still needs a fresh Stripe GET"
            assert all(read["request"]["intent_id"] == flow.intent_id for read in reads[before:])
        if not fault.startswith("requires_method"):
            assert_unbound(flow)


@pytest.mark.parametrize("setup,minor", [(False, 1363), (True, 0)], ids=["pi_paid", "si_no_payment_required"])
def test_verified_completed_recovery_is_paid_without_first_stripe_confirmation(monkeypatch, setup, minor):
    flow = Scenario(monkeypatch, setup=setup, minor=minor)
    original = lose_app_response(flow)
    flow.state.complete = True
    flow.state.intent_status = "succeeded"
    disclose_candidate(flow, monkeypatch)
    _, reads = observe_intent_reads(flow, monkeypatch)

    for read_only in (True, False, True, False):
        before = len(reads)
        result = run_followup(flow, read_only)
        assert (result["state"], result["stage"], result["intent_status"]) == (
            "paid", "payment", "succeeded"), result
        assert not result.get("resume_allowed")
        assert len(reads) > before
        for read in reads[before:]:
            assert read["request"] == {"intent_id": flow.intent_id, "client_secret": flow.secret,
                                       "publishable_key": flow.spec["publishable_key"]}
            assert read["response"]["customer"] == "cus_fixture"
            assert read["response"]["payment_method"] == "pm_fixture"
            if setup:
                assert "amount" not in read["response"]
                assert "currency" not in read["response"]
        page = flow.instances[-1].raw["checkout"]
        assert page["status"] == "complete"
        assert page["payment_status"] == ("no_payment_required" if setup else "paid")
        assert flow.context["intent_id"] == flow.context["plus_intent_bound"] == flow.intent_id
        assert flow.context["intent_secret"] == flow.secret
        assert flow.context.get("stripe_confirmation_started") is not True
        assert original_payment_context(flow) == original
        assert flow.writes() == {"token": 1, "app": 1, "intent": 0}
        if before == 0:
            assert not ack_calls(flow), "A read-only success never sends the subscription ACK"
        if not read_only:
            assert ack_calls(flow), "A verified POST may ACK the completed checkout"
