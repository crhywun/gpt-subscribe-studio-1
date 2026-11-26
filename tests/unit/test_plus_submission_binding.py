"""Offline submission boundaries: original quote, Customer, Intent and challenge.

Reuse the recovery producers so each subsequent call constructs a new engine while
retaining the original order and upstream state. Every live transport is blocked.
"""
from copy import deepcopy
from pathlib import Path
import runpy
import socket
from urllib.parse import urlsplit

import httpx
import pytest
from curl_cffi import requests

import gss_core.plus_har_protocol as protocol

_RECOVERY = runpy.run_path(str(Path(__file__).with_name("test_har_payment_recovery.py")))
Scenario = _RECOVERY["RecoveryScenario"]
_REAL_RADAR_TOKEN = protocol.PlusHarProtocol._radar_token


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError("Unexpected live transport in Plus submission binding tests")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(requests.Session, "request", blocked)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", blocked)
    monkeypatch.setattr(httpx, "post", blocked)
    monkeypatch.setenv("GSS_HAR_TELEMETRY", "off")
    monkeypatch.setenv("GSS_CHECKOUT_TELEMETRY_DELIVERY", "off")
    monkeypatch.setenv("GSS_LLM_SOLVER_URL", "http://solver.fixture.invalid")
    monkeypatch.delenv("GSS_HAR_CAPTURE", raising=False)
    monkeypatch.delenv("GSS_SOLVER_PROXY", raising=False)


def replace_intent_read(flow, monkeypatch, **changes):
    original = flow.Client.retrieve_stripe_intent

    def changed(client, **kwargs):
        payload = deepcopy(original(client, **kwargs))
        payload.update(deepcopy(changes))
        return payload

    monkeypatch.setattr(flow.Client, "retrieve_stripe_intent", changed)


def pause_before_app(flow, monkeypatch):
    original = protocol.PlusHarProtocol._app_confirm
    first = True

    def interrupted(engine):
        nonlocal first
        if first:
            first = False
            raise ConnectionError("fixture interrupted before merchant confirmation")
        return original(engine)

    monkeypatch.setattr(protocol.PlusHarProtocol, "_app_confirm", interrupted)


def observe_solver(flow, monkeypatch, challenges):
    """Observe real token caching and a single ordered stream of HTTP boundaries."""
    events, solves = [], []
    get = flow.stripe.get
    post = flow.stripe.post
    request = flow.app.request
    elements_count = 0

    def stripe_get(url, **kwargs):
        nonlocal elements_count
        response = get(url, **kwargs)
        if urlsplit(url).path == "/v1/elements/sessions":
            elements_count += 1
            events.append(f"elements_{elements_count}")
            challenge = challenges[min(elements_count - 1, len(challenges) - 1)]
            if challenge is None:
                response.json().pop("passive_captcha", None)
            else:
                response.json()["passive_captcha"] = deepcopy(challenge)
        return response

    def stripe_post(url, **kwargs):
        route = urlsplit(url).path
        if route == "/v1/confirmation_tokens":
            events.append("token_post")
        elif route.endswith("/confirm"):
            events.append("intent_post")
        return post(url, **kwargs)

    def app_request(method, url, **kwargs):
        route = urlsplit(url).path
        if route.endswith("/checkout/taxes"):
            events.append("taxes")
        elif route.endswith("/checkout/update_tax_id"):
            events.append("tax_id")
        elif route.endswith("/checkout/confirm"):
            events.append("app_post")
        return request(method, url, **kwargs)

    def solve(url, **kwargs):
        assert url == "http://solver.fixture.invalid/solve"
        events.append("solve")
        solves.append(deepcopy(kwargs["json"]))
        return httpx.Response(200, json={"token": f"P1_submission_fixture_{len(solves)}"})

    monkeypatch.setattr(flow.stripe, "get", stripe_get)
    monkeypatch.setattr(flow.stripe, "post", stripe_post)
    monkeypatch.setattr(flow.app, "request", app_request)
    monkeypatch.setattr(protocol.PlusHarProtocol, "_radar_token", _REAL_RADAR_TOKEN)
    monkeypatch.setattr(httpx, "post", solve)
    return events, solves


def change_methods_during_tax(flow, monkeypatch):
    """A changed upstream configuration, unlike an unchanged quote, needs refresh."""
    request = flow.app.request

    def changed(method, url, **kwargs):
        response = request(method, url, **kwargs)
        if urlsplit(url).path.endswith("/checkout/taxes"):
            response.json()["checkout_session"]["payment_method_types"] = ["link", "card", "paypal"]
        return response

    monkeypatch.setattr(flow.app, "request", changed)


def assert_no_preparation(events):
    assert not any(event.startswith("elements_") or event in {
        "taxes", "tax_id", "solve", "token_post"
    } for event in events), events


@pytest.mark.parametrize("amount", [1362, 1364], ids=["lower", "higher"])
def test_tax_quote_changes_require_exact_confirmation_before_token(monkeypatch, amount):
    flow = Scenario(monkeypatch)
    request = flow.app.request

    def changed(method, url, **kwargs):
        response = request(method, url, **kwargs)
        if urlsplit(url).path.endswith("/checkout/taxes"):
            response.json()["checkout_session"]["checkout_state"]["total"]["total"]["minorUnitsAmount"] = amount
        return response

    monkeypatch.setattr(flow.app, "request", changed)
    result = flow.run()
    assert (result["state"], result["stage"]) == ("pending", "checkout"), result
    assert flow.writes() == {"token": 0, "app": 0, "intent": 0}
    assert not flow.context.get("plus_token_binding")


def test_missing_confirmed_quote_does_not_approve_itself(monkeypatch):
    flow = Scenario(monkeypatch)
    flow.spec.update(expected_amount=None, amount=None)
    result = flow.run()
    assert (result["state"], result["stage"]) == ("pending", "checkout"), result
    assert flow.writes() == {"token": 0, "app": 0, "intent": 0}


@pytest.mark.parametrize("setup,minor", [(False, 1363), (True, 0)], ids=["paid_quote", "zero_quote"])
def test_exact_quote_preserves_payment_and_setup_intent_flows(monkeypatch, setup, minor):
    flow = Scenario(monkeypatch, setup=setup, minor=minor)
    result = flow.run()
    assert (result["state"], result["intent_status"]) == ("pending", "succeeded"), result
    assert flow.context["amount_minor"] == minor
    assert flow.context["intent_id"] == flow.intent_id
    assert flow.writes() == {"token": 1, "app": 1, "intent": 1}


@pytest.mark.parametrize("which", [1, 2], ids=["first_elements", "changed_configuration"])
@pytest.mark.parametrize("shape", ["absent", "empty", "invalid"])
def test_missing_elements_customer_stops_without_poisoning_original(monkeypatch, which, shape):
    flow = Scenario(monkeypatch)
    if which == 2:
        change_methods_during_tax(flow, monkeypatch)
    get = flow.stripe.get
    seen = 0

    def changed(url, **kwargs):
        nonlocal seen
        response = get(url, **kwargs)
        if urlsplit(url).path == "/v1/elements/sessions":
            seen += 1
            if seen == which:
                if shape == "absent":
                    response.json().pop("customer", None)
                else:
                    response.json()["customer"] = {} if shape == "empty" else "acct_not_a_customer"
        return response

    monkeypatch.setattr(flow.stripe, "get", changed)
    result = flow.run()
    assert result["state"] == "unknown", result
    assert seen == which
    assert flow.writes() == {"token": 0, "app": 0, "intent": 0}
    if which == 2:
        assert flow.context["customer_id"] == "cus_fixture"
    else:
        assert not flow.context.get("customer_id")


def test_changed_configuration_refresh_keeps_first_customer(monkeypatch):
    flow = Scenario(monkeypatch)
    change_methods_during_tax(flow, monkeypatch)
    get = flow.stripe.get
    seen = 0

    def changed(url, **kwargs):
        nonlocal seen
        response = get(url, **kwargs)
        if urlsplit(url).path == "/v1/elements/sessions":
            seen += 1
            if seen == 2:
                response.json()["customer"] = {"id": "cus_foreign_fixture"}
        return response

    monkeypatch.setattr(flow.stripe, "get", changed)
    assert flow.run()["state"] == "unknown"
    assert flow.writes() == {"token": 0, "app": 0, "intent": 0}
    assert flow.context["customer_id"] == "cus_fixture"
    assert flow.instances[-1].customer_id == "cus_fixture"


@pytest.mark.parametrize("customer", [
    "cus_fixture", {"id": "cus_fixture"},
    {"customer_session": {"customer": "cus_fixture"}},
    {"customer_session": {"customer": {"id": "cus_fixture"}}},
], ids=["string", "expanded", "session_string", "session_expanded"])
def test_matching_elements_customer_shapes_retain_one_binding(monkeypatch, customer):
    flow = Scenario(monkeypatch)
    get = flow.stripe.get

    def matching(url, **kwargs):
        response = get(url, **kwargs)
        if urlsplit(url).path == "/v1/elements/sessions":
            response.json()["customer"] = deepcopy(customer)
        return response

    monkeypatch.setattr(flow.stripe, "get", matching)
    assert flow.run()["intent_status"] == "succeeded"
    assert flow.context["customer_id"] == "cus_fixture"
    assert flow.writes() == {"token": 1, "app": 1, "intent": 1}


@pytest.mark.parametrize("amount", [1362, 1364], ids=["lower", "higher"])
def test_tax_id_quote_change_stops_before_token(monkeypatch, amount):
    flow = Scenario(monkeypatch)
    request = flow.app.request

    def changed(method, url, **kwargs):
        response = request(method, url, **kwargs)
        if urlsplit(url).path.endswith("/checkout/update_tax_id"):
            flow.minor = amount
            session = response.json().get("checkout_session")
            if isinstance(session, dict):
                session["checkout_state"]["total"]["total"]["minorUnitsAmount"] = amount
        return response

    monkeypatch.setattr(flow.app, "request", changed)
    result = flow.run()
    assert result["state"] in {"pending", "unknown"}, result
    assert flow.writes() == {"token": 0, "app": 0, "intent": 0}


@pytest.mark.parametrize("amount", [1362, 1364], ids=["lower", "higher"])
def test_quote_change_after_token_stops_merchant_and_preserves_token_binding(monkeypatch, amount):
    flow = Scenario(monkeypatch)
    post = flow.stripe.post
    bound_at_dispatch = []

    def changed(url, **kwargs):
        if urlsplit(url).path == "/v1/confirmation_tokens":
            assert flow.context.get("plus_token_binding"), "save binding before token dispatch"
            bound_at_dispatch.append(deepcopy(flow.context["plus_token_binding"]))
        response = post(url, **kwargs)
        if urlsplit(url).path == "/v1/confirmation_tokens":
            flow.minor = amount
        return response

    monkeypatch.setattr(flow.stripe, "post", changed)
    result = flow.run()
    assert result["state"] == "unknown", result
    assert flow.writes() == {"token": 1, "app": 0, "intent": 0}
    assert flow.context["plus_token_binding"] == bound_at_dispatch[0]
    assert flow.context["amount_minor"] == 1363
    assert flow.context["confirmation_token"] == "ctoken_fixture"


@pytest.mark.parametrize("customer", ["cus_foreign_fixture", {"id": "cus_foreign_fixture"}],
                         ids=["string", "expanded"])
def test_restored_customer_blocks_foreign_intent_without_changing_original(monkeypatch, customer):
    flow = Scenario(monkeypatch)
    flow.state.stop_before_intent = True
    assert flow.run()["state"] == "unknown"
    assert flow.writes() == {"token": 1, "app": 1, "intent": 0}
    assert flow.context["customer_id"] == "cus_fixture"
    binding = deepcopy(flow.context["plus_token_binding"])
    replace_intent_read(flow, monkeypatch, customer=customer)
    for read_only in (True, False, True):
        result = flow.run(read_only)
        assert result["state"] == "unknown", result
        assert not result.get("resume_allowed")
        assert flow.context["customer_id"] == "cus_fixture"
        assert flow.context["plus_token_binding"] == binding
        assert flow.context["intent_id"] == flow.intent_id
        assert flow.context["intent_secret"] == flow.secret
    assert len(flow.instances) == 4
    assert flow.writes() == {"token": 1, "app": 1, "intent": 0}
    assert flow.context.get("stripe_confirmation_started") is not True


@pytest.mark.parametrize("field,value", [
    ("id", "pi_foreign_fixture"),
    ("client_secret", "pi_recovery_secret_other"),
    ("object", "setup_intent"),
    ("payment_method", "pm_foreign_fixture"),
    ("payment_method", {"id": "pm_foreign_fixture"}),
], ids=["id", "secret", "object_type", "method_string", "method_expanded"])
def test_intent_lookup_mismatch_stops_before_first_confirmation(monkeypatch, field, value):
    flow = Scenario(monkeypatch)
    replace_intent_read(flow, monkeypatch, **{field: value})
    result = flow.run()
    assert result["state"] == "unknown", result
    assert flow.writes() == {"token": 1, "app": 1, "intent": 0}
    assert flow.context["intent_id"] == flow.intent_id
    assert flow.context["intent_secret"] == flow.secret
    assert flow.context.get("stripe_confirmation_started") is not True


@pytest.mark.parametrize("setup,minor,changes", [
    (False, 1363, {"type": "setup_intent"}),
    (True, 0, {"type": "payment_intent"}),
    (False, 1363, {"client_secret": "seti_foreign_fixture_secret_fixture"}),
    (True, 0, {"client_secret": "pi_foreign_fixture_secret_fixture"}),
    (False, 1363, {"payment_intent": {"id": "pi_foreign_fixture"}}),
], ids=["nonzero_type", "zero_type", "nonzero_secret_type", "zero_secret_type", "id_secret_conflict"])
def test_merchant_intent_type_and_secret_must_match_quote(monkeypatch, setup, minor, changes):
    flow = Scenario(monkeypatch, setup=setup, minor=minor)
    request = flow.app.request

    def changed(method, url, **kwargs):
        response = request(method, url, **kwargs)
        if urlsplit(url).path.endswith("/checkout/confirm"):
            response.json().update(deepcopy(changes))
        return response

    monkeypatch.setattr(flow.app, "request", changed)
    result = flow.run()
    assert result["state"] == "unknown", result
    assert flow.writes() == {"token": 1, "app": 1, "intent": 0}
    assert flow.context.get("intent_id") not in {"pi_foreign_fixture", "seti_foreign_fixture"}
    assert flow.context.get("stripe_confirmation_started") is not True
    for read_only in (True, False):
        assert not flow.run(read_only).get("resume_allowed")
    assert flow.writes() == {"token": 1, "app": 1, "intent": 0}


@pytest.mark.parametrize("field,value", [
    ("id", "pi_foreign_fixture"),
    ("client_secret", "pi_recovery_secret_other"),
    ("object", "setup_intent"),
    ("customer", {"id": "cus_foreign_fixture"}),
    ("payment_method", {"id": "pm_foreign_fixture"}),
    ("amount", 1364),
    ("currency", "usd"),
], ids=["id", "secret", "object_type", "customer", "method", "amount", "currency"])
def test_confirmation_response_mismatch_retains_original_and_prevents_replay(monkeypatch, field, value):
    flow = Scenario(monkeypatch)
    post = flow.stripe.post

    def changed(url, **kwargs):
        response = post(url, **kwargs)
        if urlsplit(url).path.endswith("/confirm"):
            # Only the response is wrong: subsequent GETs still return the original.
            response.json()[field] = deepcopy(value)
        return response

    monkeypatch.setattr(flow.stripe, "post", changed)
    result = flow.run()
    assert result["state"] == "unknown", result
    assert flow.writes() == {"token": 1, "app": 1, "intent": 1}
    assert flow.context["stripe_confirmation_started"] is True
    assert flow.context["intent_id"] == flow.intent_id
    assert flow.context["intent_secret"] == flow.secret
    assert flow.context["customer_id"] == "cus_fixture"
    assert not any(route == "/backend-api/payments/checkout_session" for _, route, _ in flow.app.calls)
    for read_only in (True, False, True):
        assert not flow.run(read_only).get("resume_allowed")
    assert flow.writes() == {"token": 1, "app": 1, "intent": 1}


@pytest.mark.parametrize("mode", ["full", "off"])
def test_prepared_token_resume_skips_elements_taxes_and_solver(monkeypatch, mode):
    monkeypatch.setenv("GSS_HAR_TELEMETRY", mode)
    flow = Scenario(monkeypatch)
    challenge = {"site_key": "site_fixture_a", "rqdata": "rq_fixture_a"}
    events, solves = observe_solver(flow, monkeypatch, [challenge, challenge])
    pause_before_app(flow, monkeypatch)
    assert flow.run()["state"] == "unknown"
    assert flow.writes() == {"token": 1, "app": 0, "intent": 0}
    assert len(solves) == 1
    binding = deepcopy(flow.context["plus_token_binding"])
    before = len(events)
    ready = flow.run(True)
    assert ready.get("resume_allowed") is True, ready
    assert_no_preparation(events[before:])
    assert flow.writes() == {"token": 1, "app": 0, "intent": 0}
    result = flow.run()
    assert result["intent_status"] == "succeeded", result
    assert_no_preparation(events[before:])
    assert len(solves) == 1
    assert flow.context["plus_token_binding"] == binding
    assert flow.writes() == {"token": 1, "app": 1, "intent": 1}


@pytest.mark.parametrize("amount", [1362, 1364], ids=["lower", "higher"])
def test_prepared_token_keeps_original_quote_even_when_spec_is_changed(monkeypatch, amount):
    flow = Scenario(monkeypatch)
    challenge = {"site_key": "site_fixture_a", "rqdata": "rq_fixture_a"}
    events, solves = observe_solver(flow, monkeypatch, [challenge, challenge])
    pause_before_app(flow, monkeypatch)
    assert flow.run()["state"] == "unknown"
    binding = deepcopy(flow.context["plus_token_binding"])
    flow.minor = amount
    flow.spec.update(expected_amount=str(amount), amount=str(amount))
    before = len(events)
    for read_only in (True, False, True):
        result = flow.run(read_only)
        assert result["state"] == "unknown", result
        assert not result.get("resume_allowed")
        assert flow.context["plus_token_binding"] == binding
        assert flow.context["amount_minor"] == 1363
    assert_no_preparation(events[before:])
    assert len(solves) == 1
    assert flow.writes() == {"token": 1, "app": 0, "intent": 0}


@pytest.mark.parametrize("mode", ["full", "off"])
@pytest.mark.parametrize("kind", ["initial", "other", "empty"])
def test_single_elements_challenge_is_used_once_when_building_token(monkeypatch, mode, kind):
    monkeypatch.setenv("GSS_HAR_TELEMETRY", mode)
    flow = Scenario(monkeypatch)
    first = {"site_key": "site_fixture_a", "rqdata": "rq_fixture_a"}
    other = {"site_key": "site_fixture_b", "rqdata": "rq_fixture_b"}
    challenge = other if kind == "other" else None if kind == "empty" else first
    events, solves = observe_solver(flow, monkeypatch, [challenge])
    result = flow.run()
    assert result["intent_status"] == "succeeded", result
    assert len(solves) == 1
    assert events.count("elements_1") == 1
    assert events.count("elements_2") == 0
    assert events.index("elements_1") < events.index("taxes") < events.index("tax_id")
    assert events.index("tax_id") < events.index("solve") < events.index("token_post")
    assert solves[0]["rqdata"] == (challenge["rqdata"] if challenge else "")
    if challenge:
        assert solves[0]["sitekey"] == challenge["site_key"]
    else:
        assert solves[0]["sitekey"] != first["site_key"]
    token_form = next(values for (route, _), values in flow.stripe.forms.items()
                      if route == "/v1/confirmation_tokens")
    assert token_form["payment_method_data[radar_options][hcaptcha_token]"] == ["P1_submission_fixture_1"]
    assert flow.writes() == {"token": 1, "app": 1, "intent": 1}


@pytest.mark.parametrize("second", ["changed", "empty", "same"])
def test_cached_radar_token_tracks_current_elements_challenge(monkeypatch, second):
    flow = Scenario(monkeypatch)
    first = {"site_key": "site_fixture_a", "rqdata": "rq_fixture_a"}
    refreshed = {"site_key": "site_fixture_b", "rqdata": "rq_fixture_b"}
    challenge = refreshed if second == "changed" else None if second == "empty" else first
    _, solves = observe_solver(flow, monkeypatch, [first, challenge])
    engine = protocol.PlusHarProtocol(client=flow.Client(), session="", checkout_url=flow.spec["checkout_url"],
        checkout_id=flow.spec["checkout_id"], publishable_key=flow.spec["publishable_key"],
        currency="JPY", account_id=flow.spec["account_id"], operation_context=flow.context,
        card=flow.card, billing=flow.billing)
    engine._prepare()
    engine.amount_minor = engine.expected_amount_minor = 1363
    engine.amount_verified = True
    engine._elements_session()
    first_token = engine._radar_token()
    assert engine._radar_token() == first_token
    assert len(solves) == 1
    engine._elements_session()
    second_token = engine._radar_token()
    assert engine._radar_token() == second_token
    assert len(solves) == (1 if second == "same" else 2)
    assert (second_token == first_token) is (second == "same")
    assert solves[-1]["rqdata"] == (challenge["rqdata"] if challenge else "")
    assert flow.writes() == {"token": 0, "app": 0, "intent": 0}


@pytest.mark.parametrize("setup,minor", [(False, 1363), (True, 0)], ids=["payment_intent", "setup_intent"])
@pytest.mark.parametrize("mismatch", [None, "id", "customer"], ids=["matching_decline", "foreign_id", "foreign_customer"])
def test_nested_decline_binds_original_intent_and_keeps_dispatched_markers(monkeypatch, setup, minor, mismatch):
    flow = Scenario(monkeypatch, setup=setup, minor=minor)
    flow.state.after_confirm = "requires_payment_method"
    post = flow.stripe.post
    bindings = []
    error = {"code": "card_declined", "decline_code": "insufficient_funds",
             "message": "Fixture bank declined this original confirmation"}

    def declined(url, **kwargs):
        response = post(url, **kwargs)
        if urlsplit(url).path.endswith("/confirm"):
            bindings.append(deepcopy(flow.context["plus_token_binding"]))
            nested = deepcopy(response.json())
            nested["last_setup_error" if setup else "last_payment_error"] = deepcopy(error)
            if mismatch == "id":
                nested["id"] = "seti_foreign_fixture" if setup else "pi_foreign_fixture"
            elif mismatch == "customer":
                nested["customer"] = {"id": "cus_foreign_fixture"}
            response._payload = {"error": {**error,
                "setup_intent" if setup else "payment_intent": nested}}
            response.status_code = 402
        return response

    monkeypatch.setattr(flow.stripe, "post", declined)
    first = flow.run()
    if mismatch is None:
        assert (first["state"], first["intent_status"], first["code"], first["decline_code"]) == (
            "card_declined", "requires_payment_method", "card_declined", "insufficient_funds"), first
        assert flow.context["har_terminal_result"] == first
        # A later different upstream status does not reopen a retained decline.
        flow.state.intent_status = "succeeded"
    else:
        assert first["state"] == "unknown", first
        assert "har_terminal_result" not in flow.context
    for read_only in (True, False, True, False):
        result = flow.run(read_only)
        if mismatch is None:
            assert result == first
        else:
            assert result["state"] == "unknown", result
        assert not result.get("resume_allowed")
        for marker in ("token_started", "app_confirmation_started", "stripe_confirmation_started"):
            assert flow.context[marker] is True
        assert flow.context["intent_id"] == flow.intent_id
        assert flow.context["intent_secret"] == flow.secret
        assert flow.context["customer_id"] == "cus_fixture"
        assert flow.context["plus_token_binding"] == bindings[0]
    assert flow.writes() == {"token": 1, "app": 1, "intent": 1}
    assert not any(route == "/backend-api/payments/checkout_session" for _, route, _ in flow.app.calls)


@pytest.mark.parametrize("field", ["checkout", "processor", "plan"])
def test_merchant_return_url_must_keep_original_checkout_processor_and_plan(monkeypatch, field):
    flow = Scenario(monkeypatch)
    request = flow.app.request
    original_urls, bindings = [], []

    def changed(method, url, **kwargs):
        response = request(method, url, **kwargs)
        if urlsplit(url).path.endswith("/checkout/confirm"):
            value = response.json()["confirm_return_url"]
            original_urls.append(value)
            bindings.append(deepcopy(flow.context["plus_token_binding"]))
            if field == "checkout":
                value = value.replace(flow.spec["checkout_id"], "oaics_foreign_fixture")
            elif field == "processor":
                value = value.replace("processor_entity=" + flow.spec["processor"], "processor_entity=openai_ie")
            else:
                value = value.replace("plan_type=plus", "plan_type=team")
            response.json()["confirm_return_url"] = value
        return response

    monkeypatch.setattr(flow.app, "request", changed)
    first = flow.run()
    assert first["state"] == "unknown", first
    assert flow.context["app_confirmation_started"] is True
    assert flow.context.get("stripe_confirmation_started") is not True
    assert not flow.context.get("intent_id")
    assert not flow.context.get("plus_intent_bound")
    assert flow.context["intent_return_url"] == original_urls[0]
    assert flow.context["plus_token_binding"] == bindings[0]
    for read_only in (True, False, True):
        result = flow.run(read_only)
        assert result["state"] == "unknown", result
        assert not result.get("resume_allowed")
    assert flow.writes() == {"token": 1, "app": 1, "intent": 0}
