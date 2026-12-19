"""Synthetic Team producers only; every HTTP endpoint is asserted and intercepted.

Shapes follow the two Team captures documented in gss_core.team_checkout.
All identifiers, cards, workspaces and secrets below are invented test values.
"""
import base64
import json
import uuid
from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from gss_contracts.errors import DomainError
from gss_core.chatgpt import ACCOUNTS_CHECK_PATH, ChatGPTClient, _checkout_body, clamp_team_seats
from gss_core.checkout_protocol import run_checkout_protocol
from gss_core.team_checkout import active_workspace, validate_checkout
from gss_core.team_har_protocol import TeamHarProtocol

CID = "oaics_teamfixture"
BUYER = "buyer_fixture"
WORKSPACE = "workspace_new_fixture"
PROCESSOR = "openai_llc"
PK = "pk_test_teamfixture"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/150.0.7871.189 Safari/537.36")
TERMS = {"workspace_name": "Fixture Workspace", "seat_quantity": 1,
         "price_interval": "month", "billing_country": "EG", "promo_code": "FIXTURE20"}
RETURN = f"https://chatgpt.com/payments/success-team?stripe_session_id={CID}&account_id={WORKSPACE}&processor_entity={PROCESSOR}"


def page(*, amount=92000, seats=1, interval="month", country="EG", complete=False):
    return {"checkout_session_id": CID, "publishable_key": PK, "processor_entity": PROCESSOR,
        "checkout_ui_mode": "custom", "requires_manual_approval": True, "plan_name": "chatgptteamplan",
        "customer_session_client_secret": "cuss_team_fixture", "confirm_return_url": RETURN,
        "billing_details": {"country": country, "currency": "EGP"},
        "business_checkout_context": {"workspace_name": TERMS["workspace_name"], "existing_workspace_id": None},
        "business_minimum_seats": 1, "business_maximum_seats": 200,
        "allowed_billing_intervals": ["month", "year"],
        "status": "complete" if complete else "open", "payment_status": "paid" if complete else "unpaid",
        "checkout_state": {"id": CID, "currency": "egp",
            "lineItems": [{"quantity": seats, "recurring": {"interval": interval},
                "seatType": "default", "lineRole": "recurring",
                "subtotal": {"minorUnitsAmount": 115000}}],
            "total": {"total": {"minorUnitsAmount": amount}}}}


def account(identity, *, plan="free", active=False, name="Fixture Workspace", delinquent=False):
    return {"account": {"account_id": identity, "name": name, "plan_type": plan, "is_deactivated": False},
        "entitlement": {"subscription_plan": "chatgpt" + plan + "plan",
                        "has_active_subscription": active, "is_delinquent": delinquent}}


def binding():
    return {"checkout_id": CID, "account_id": BUYER, "existing_account_ids": [BUYER, "old_team_fixture"],
        "workspace_id": WORKSPACE, "terms": deepcopy(TERMS),
        "quote": {"amount_minor": 92000, "currency": "EGP", "seat_quantity": 1, "price_interval": "month"}}


class Response:
    def __init__(self, payload, status=200):
        self.status_code, self.payload = status, deepcopy(payload)
        self.content, self.text = b"{}", "{}"
    def json(self):
        return deepcopy(self.payload)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("GSS_HAR_TELEMETRY", "off")
    monkeypatch.delenv("GSS_HAR_CAPTURE", raising=False)
    monkeypatch.delenv("GSS_SOLVER_PROXY", raising=False)
    monkeypatch.setenv("GSS_LLM_SOLVER_URL", "http://solver.fixture.invalid")
    def unexpected(*args, **kwargs):
        raise AssertionError("unintercepted HTTP request")
    monkeypatch.setattr(httpx.Client, "request", unexpected)
    monkeypatch.setattr(httpx, "post", unexpected)


class CreateHttp:
    def __init__(self):
        self.headers, self.cookies, self.calls = {}, {}, []
        self.current = page(seats=5, amount=460000)
        self.fail = ""
        self.unit_amount = 92000
        self.mutate = None
    def get(self, url, **kwargs):
        route = urlsplit(url).path
        self.calls.append(("GET", route, kwargs))
        assert route == ACCOUNTS_CHECK_PATH
        return Response({"accounts": {BUYER: account(BUYER), "old_team_fixture": account("old_team_fixture", plan="team", active=True)}})
    def post(self, url, **kwargs):
        route = urlsplit(url).path
        self.calls.append(("POST", route, kwargs))
        if route == "/backend-api/payments/checkout":
            if self.fail == "create_timeout":
                raise TimeoutError("fixture create response lost")
            return Response(self.current)
        if route == "/backend-api/payments/checkout/update":
            if self.fail == "update_timeout":
                raise TimeoutError("fixture update response lost")
            if self.fail in {"update_reject", "update_coupon_reject", "update_server_error"}:
                return Response({"message": "fixture rejected"},
                    {"update_reject": 400, "update_coupon_reject": 422, "update_server_error": 503}[self.fail])
            body = kwargs["json"]
            self.current = page(amount=self.unit_amount * body["seat_quantity"], seats=body["seat_quantity"], interval=body["price_interval"])
            if self.mutate:
                self.mutate(self.current)
            if self.fail == "update_response_lost":
                raise TimeoutError("fixture applied update response lost")
            return Response({"success": self.fail != "update_false", "checkout_session": self.current})
        if route == "/backend-api/payments/checkout/taxes":
            if self.fail == "tax_timeout":
                raise TimeoutError("fixture tax response lost")
            return Response({"checkout_session": self.current})
        raise AssertionError((route, kwargs))


def creator(monkeypatch):
    client = ChatGPTClient(access_token="fixture_token", account_id=BUYER)
    client._http = CreateHttp()
    monkeypatch.setattr(client, "prepare_risk", lambda **kwargs: None)
    monkeypatch.setattr(client, "hydrate", lambda: None)
    return client


def create(client, **overrides):
    kwargs = dict(plan="team", country="EG", workspace_name=TERMS["workspace_name"],
        seat_quantity=1, price_interval="month", promo_code=TERMS["promo_code"])
    kwargs.update(overrides)
    return client.create_checkout(**kwargs)


def test_create_update_promo_and_quote_are_one_bound_checkout(monkeypatch):
    client = creator(monkeypatch)
    result = create(client)
    posts = [(route, kwargs["json"]) for method, route, kwargs in client.http.calls if method == "POST"]
    assert [route for route, _ in posts] == ["/backend-api/payments/checkout", "/backend-api/payments/checkout/update", "/backend-api/payments/checkout/taxes"]
    first, update, taxes = [body for _, body in posts]
    assert first["team_plan_data"]["seat_quantity"] == 2
    assert update["seat_quantity"] == 1
    assert first["team_plan_data"]["seat_quantities"] == [
        {"seat_type": "default", "quantity": 2}, {"seat_type": "prolite", "quantity": 0}]
    assert update["seat_quantities"] == [
        {"seat_type": "default", "quantity": 1}, {"seat_type": "prolite", "quantity": 0}]
    assert first["team_plan_data"]["price_interval"] == update["price_interval"] == "month"
    assert first["promo_code"] == update["promo_code"] == TERMS["promo_code"]
    assert update["checkout_session_id"] == taxes["checkout_session_id"] == result.checkout_session_id == CID
    assert result.amount == Decimal("920.00") and result.currency == "EGP"
    assert result.account_id == BUYER and result.team_context == binding()
    assert "check_card_proxy" not in first


@pytest.mark.parametrize("bad", [0, -1, 1000, 1.0, 1.9, True, None, "1.0", " 1", "one"])
def test_seats_are_never_rounded_or_clamped(bad):
    with pytest.raises(ValueError):
        clamp_team_seats(bad)


def test_terms_are_not_truncated_and_year_is_preserved():
    name, code = "W" * 120, "C" * 120
    body = _checkout_body(plan="team", country="EG", currency="EGP", workspace_name=name,
        seat_quantity=1, price_interval="year", promo_code=code, promo=False)
    assert body["team_plan_data"]["workspace_name"] == name
    assert body["promo_code"] == code
    assert body["team_plan_data"]["price_interval"] == "year"
    cancel = urlsplit(body["cancel_url"])
    assert cancel.path == "/pricing/offers"
    assert parse_qs(cancel.query) == {"promoCode": [code], "price_interval": ["year"], "selectedPlan": ["year"]}
    with pytest.raises(DomainError):
        _checkout_body(plan="team", country="EG", currency="EGP", workspace_name=name,
            seat_quantity=1, price_interval="weekly", promo=False)


@pytest.mark.parametrize("failure", ["create_timeout", "update_timeout", "update_reject", "update_false", "tax_timeout"])
def test_ambiguous_create_or_update_retains_original_submission(monkeypatch, failure):
    client = creator(monkeypatch)
    client.http.fail = failure
    with pytest.raises(DomainError) as exc:
        create(client)
    assert exc.value.detail["checkout_submitted"] is True
    if failure != "create_timeout":
        assert exc.value.detail["checkout_session_id"] == CID
    assert sum(route == "/backend-api/payments/checkout" for _, route, _ in client.http.calls) == 1


def test_unknown_custom_create_shape_keeps_submitted_marker(monkeypatch):
    client = creator(monkeypatch)
    client.http.current["checkout_session_id"] = "cs_live_fixture"
    with pytest.raises(DomainError) as exc:
        create(client)
    assert exc.value.detail["checkout_submitted"] is True
    assert sum(route == "/backend-api/payments/checkout" for _, route, _ in client.http.calls) == 1


def test_server_limit_rejects_requested_seats_without_second_checkout(monkeypatch):
    client = creator(monkeypatch)
    with pytest.raises(DomainError):
        create(client, seat_quantity=201)
    assert sum(route == "/backend-api/payments/checkout" for _, route, _ in client.http.calls) == 1
    updates = [kwargs["json"] for _, route, kwargs in client.http.calls if route.endswith("/update")]
    assert len(updates) == 1 and updates[0]["seat_quantity"] == 201


class Scenario:
    """Shared server state survives fresh engine instances and lost responses."""
    def __init__(self, monkeypatch, *, amount_minor=92000, price_interval="month", intent_kind=""):
        self.context = {}
        self.intent_kind = intent_kind or ("setup_intent" if amount_minor == 0 else "payment_intent")
        self.intent_id = "seti_team_fixture" if self.intent_kind == "setup_intent" else "pi_team_fixture"
        self.intent_route = "/v1/" + ("setup_intents/" if self.intent_kind == "setup_intent" else "payment_intents/") + self.intent_id
        self.spec = {"plan": "team", "account_id": BUYER, "checkout_id": CID,
            "checkout_url": f"https://chatgpt.com/checkout/{PROCESSOR}/{CID}",
            "publishable_key": PK, "currency": "EGP", "country": "EG", "processor": PROCESSOR,
            "amount": Decimal("920"), "expected_amount": Decimal("920"), "expected_currency": "EGP",
            "team_terms": deepcopy(TERMS), "team_context": binding(),
            "customer_session_client_secret": "cuss_team_fixture"}
        amount = Decimal(amount_minor) / 100
        self.spec.update(amount=amount, expected_amount=amount)
        self.spec["team_terms"]["price_interval"] = price_interval
        self.spec["team_context"]["terms"]["price_interval"] = price_interval
        self.spec["team_context"]["quote"].update(amount_minor=amount_minor, price_interval=price_interval)
        self.page = page(amount=amount_minor, interval=price_interval)
        self.intent = {"id": self.intent_id, "status": "requires_confirmation",
            "customer": "cus_team_fixture", "payment_method": "pm_team_fixture"}
        if self.intent_kind == "payment_intent":
            self.intent.update(amount=amount_minor, currency="egp")
        self.secret = self.intent_id + "_secret_fixture"
        self.accounts = {"accounts": {BUYER: account(BUYER, plan="plus", active=True),
            "old_team_fixture": account("old_team_fixture", plan="team", active=True)}}
        self.calls, self.forms, self.solves, self.instances = [], [], [], []
        self.fail = ""
        self.after_token = None
        self.after_app = None
        self.tax_mutation = None
        self.finish = True
        self.reveal_intent = False
        self.after_confirm = "succeeded"
        scenario = self
        class Client:
            account_id, access_token, device_id = BUYER, "fixture_token", "fixture_device"
            language, timezone, proxy = "en-US", "America/New_York", "http://proxy.fixture.invalid:8080"
            fingerprint = {"ua": UA, "locale": "en-US"}
            extra_cookies, session_token = {}, ""
            def refresh_session(self):
                return False
            def hydrate(self):
                return None
            def team_accounts_payload(self):
                scenario.calls.append(("GET", ACCOUNTS_CHECK_PATH))
                return deepcopy(scenario.accounts)
            def retrieve_stripe_intent(self, **kwargs):
                scenario.calls.append(("GET", scenario.intent_route))
                assert kwargs["intent_id"] == scenario.intent_id
                assert kwargs["client_secret"] == scenario.secret
                assert kwargs["publishable_key"] == PK
                if scenario.fail == "retrieve":
                    raise TimeoutError("fixture query response lost")
                return deepcopy(scenario.intent)
        self.client = Client()
        class Stripe:
            def get(self, url, **kwargs):
                route = urlsplit(url).path
                scenario.calls.append(("GET", route))
                assert route == "/v1/elements/sessions"
                return Response({"session_id": "elements_team_fixture", "customer": {"id": "cus_team_fixture"},
                    "passive_captcha": {"site_key": "fixture_site", "rqdata": "fixture_rq"}})
            def post(self, url, **kwargs):
                route = urlsplit(url).path
                scenario.calls.append(("POST", route))
                form = parse_qs(kwargs["content"])
                scenario.forms.append((route, form))
                if route == "/v1/confirmation_tokens":
                    assert scenario.context["token_started"] is True
                    if scenario.after_token:
                        scenario.after_token(scenario)
                    if scenario.fail == "token":
                        raise TimeoutError("fixture token response lost")
                    return Response({"id": "ctoken_team_fixture", "payment_method_preview": {"id": "pm_team_fixture"}})
                assert route == scenario.intent_route + "/confirm"
                assert scenario.context["stripe_confirmation_started"] is True
                scenario.intent["status"] = scenario.after_confirm
                if scenario.fail == "intent":
                    raise TimeoutError("fixture intent response lost")
                return Response(scenario.intent)
        self.stripe = Stripe()
        def prepare(engine):
            scenario.instances.append(engine)
            engine.telemetry = SimpleNamespace(ctx=SimpleNamespace(amount=engine.amount_minor, customer_id="", hcaptcha_token=""))
        def app(engine, method, route, *, json_body=None, params=None, **kwargs):
            scenario.calls.append((method, route))
            if method == "GET" and route == f"/backend-api/payments/checkout/{PROCESSOR}/{CID}":
                payload = deepcopy(scenario.page)
                if scenario.reveal_intent and scenario.context.get("app_confirmation_started"):
                    payload["client_secret"] = scenario.secret
                return Response(payload)
            if route in {"/backend-api/payments/checkout/taxes", "/backend-api/payments/checkout/update_tax_id"}:
                assert method == "POST" and json_body["checkout_session_id"] == CID
                if route.endswith("/taxes"):
                    scenario.page["billing_details"]["country"] = json_body["billing_country"]
                    if scenario.tax_mutation:
                        scenario.tax_mutation(scenario.page)
                return Response({"checkout_session": scenario.page})
            if route == "/backend-api/payments/checkout/confirm":
                assert method == "POST" and scenario.context["app_confirmation_started"] is True
                expected = {"checkout_session_id": CID, "confirm_token": "ctoken_team_fixture",
                    "selected_payment_method_type": "card"}
                if engine.amount_minor > 0:
                    expected["save_payment_method_for_reuse"] = True
                body = dict(json_body)
                attempt = body.pop("checkout_attempt_id", "")
                assert uuid.UUID(attempt).version == 4
                assert body == expected
                if scenario.after_app:
                    scenario.after_app(scenario)
                if scenario.fail == "app":
                    raise TimeoutError("fixture app response lost")
                return Response({"status": "success", "type": scenario.intent_kind, "client_secret": scenario.secret,
                                 "confirm_return_url": RETURN})
            if route == "/payments/success-team.data":
                assert method == "GET" and params == {"stripe_session_id": CID, "account_id": WORKSPACE,
                                                      "processor_entity": PROCESSOR, "_routes": "business-checkout-success.route"}
                if scenario.finish:
                    scenario.activate()
                return Response({"ok": True})
            raise AssertionError((method, route))
        def solve(url, **kwargs):
            if url == "http://solver.fixture.invalid/preflight":
                return Response({"ok": True, "browser": {
                    "family": "chromium", "major": 150, "version": "150.0.7871.189"}}, status=200)
            assert url == "http://solver.fixture.invalid/solve"
            scenario.solves.append(kwargs["json"])
            return Response({"token": "P1_team_fixture"}, status=200)
        monkeypatch.setattr(TeamHarProtocol, "_prepare", prepare)
        monkeypatch.setattr(TeamHarProtocol, "_app", app)
        monkeypatch.setattr(TeamHarProtocol, "_stripe_session", lambda engine: scenario.stripe)
        monkeypatch.setattr(TeamHarProtocol, "_sentinel", lambda engine, flow: scenario.calls.append(("POST", "sentinel/" + flow)))
        monkeypatch.setattr(httpx, "post", solve)
    def activate(self):
        zero = self.page["checkout_state"]["total"]["total"]["minorUnitsAmount"] == 0
        self.page.update(status="complete", payment_status="no_payment_required" if zero else "paid")
        self.accounts["accounts"][WORKSPACE] = account(WORKSPACE, plan="team", active=True)
    def run(self, read_only=False):
        return run_checkout_protocol(self.client, self.context, self.spec,
            card={"number": "4242424242424242", "cvc": "123", "exp_month": "12", "exp_year": "2040"},
            billing={"name": "Fixture", "email": "fixture@example.test", "country": "US",
                "line1": "1 Fixture St", "city": "Portland", "state": "OR", "postal_code": "97211"},
            read_only=read_only)
    def writes(self):
        return {"create": sum(r == "/backend-api/payments/checkout" for _, r in self.calls),
            "token": sum(r == "/v1/confirmation_tokens" for _, r in self.calls),
            "app": sum(r == "/backend-api/payments/checkout/confirm" for _, r in self.calls),
            "intent": sum(r == self.intent_route + "/confirm" for _, r in self.calls),
            "completion": sum(r == "/payments/success-team.data" for _, r in self.calls)}


def new_us_team_intent(monkeypatch, *, amount_minor=5000):
    flow = Scenario(monkeypatch, amount_minor=amount_minor)
    flow.spec.update(currency="USD", expected_currency="USD", country="US")
    flow.spec["team_terms"].update(seat_quantity=2, billing_country="US")
    flow.spec["team_context"]["terms"] = deepcopy(flow.spec["team_terms"])
    flow.spec["team_context"]["quote"].update(currency="USD", seat_quantity=2)
    flow.page = page(amount=amount_minor, seats=2, country="US")
    flow.page["billing_details"]["currency"] = "USD"
    flow.page["checkout_state"]["currency"] = "usd"
    flow.intent.update(status="requires_payment_method", payment_method=None,
        last_payment_error=None, last_setup_error=None, latest_charge=None)
    if flow.intent_kind == "payment_intent":
        flow.intent["currency"] = "usd"
    return flow


def interrupt_before_first_intent(flow, monkeypatch):
    def interrupted(engine):
        raise TimeoutError("fixture interrupted before first Stripe Intent dispatch")
    with monkeypatch.context() as paused:
        paused.setattr(TeamHarProtocol, "_intent_confirm", interrupted)
        assert flow.run()["state"] == "unknown"
    assert flow.writes() == {"create": 0, "token": 1, "app": 1, "intent": 0, "completion": 0}


@pytest.mark.parametrize("amount_minor", [5000, 0])
def test_new_two_seat_usd_intent_receives_first_confirmation(monkeypatch, amount_minor):
    flow = new_us_team_intent(monkeypatch, amount_minor=amount_minor)
    result = flow.run()
    assert result["state"] == "paid", result
    assert flow.writes() == {"create": 0, "token": 1, "app": 1, "intent": 1, "completion": 1}
    assert flow.context["team_verified_quote"] == {
        "amount_minor": amount_minor, "currency": "USD", "seat_quantity": 2, "price_interval": "month"}
    assert dict(flow.forms)[flow.intent_route + "/confirm"]["confirmation_token"] == ["ctoken_team_fixture"]


def test_new_intent_status_offers_first_confirmation_without_writing(monkeypatch):
    flow = new_us_team_intent(monkeypatch)
    interrupt_before_first_intent(flow, monkeypatch)
    before, writes, solves = len(flow.calls), flow.writes(), len(flow.solves)
    result = flow.run(True)
    assert (result["state"], result["intent_status"], result.get("resume_allowed")) == (
        "pending", "requires_payment_method", True)
    assert all(method == "GET" for method, _ in flow.calls[before:])
    assert flow.writes() == writes and len(flow.solves) == solves
    assert "har_terminal_result" not in flow.context


def test_new_intent_explicit_resume_reuses_original_token_and_intent(monkeypatch):
    flow = new_us_team_intent(monkeypatch)
    interrupt_before_first_intent(flow, monkeypatch)
    result = flow.run()
    assert result["state"] == "paid", result
    for read_only in (True, False, True):
        assert flow.run(read_only)["state"] == "paid"
    assert flow.writes() == {"create": 0, "token": 1, "app": 1, "intent": 1, "completion": 1}
    assert len(flow.solves) == 1
    assert dict(flow.forms)[flow.intent_route + "/confirm"]["confirmation_token"] == ["ctoken_team_fixture"]


@pytest.mark.parametrize("status", ["requires_payment_method", "requires_confirmation"])
@pytest.mark.parametrize("field", ["last_payment_error", "last_setup_error", "error"])
@pytest.mark.parametrize("recovering", [False, True])
def test_upstream_decline_blocks_first_confirmation_and_preserves_error(monkeypatch, status, field, recovering):
    flow = new_us_team_intent(monkeypatch)
    if recovering:
        interrupt_before_first_intent(flow, monkeypatch)
    flow.intent["status"] = status
    flow.intent[field] = {"code": "card_declined", "decline_code": "insufficient_funds",
        "message": "Fixture issuer declined the payment"}
    result = flow.run()
    assert (result["state"], result["code"], result["decline_code"]) == (
        "card_declined", "card_declined", "insufficient_funds")
    assert result["message"] == "Fixture issuer declined the payment"
    before = len(flow.calls)
    for read_only in (True, False, True):
        assert flow.run(read_only)["state"] == "card_declined"
    assert flow.calls[before:] == []
    assert flow.writes() == {"create": 0, "token": 1, "app": 1, "intent": 0, "completion": 0}


@pytest.mark.parametrize("guard", ["already_dispatched", "unknown_marker", "invalid_false_marker",
    "missing_tracking", "missing_token", "invalid_token", "changed_quote", "bound_method",
    "previous_charge", "previous_setup_attempt", "unknown_status"])
def test_unproven_or_already_dispatched_first_confirmation_has_no_writes(monkeypatch, guard):
    flow = new_us_team_intent(monkeypatch)
    interrupt_before_first_intent(flow, monkeypatch)
    if guard == "already_dispatched":
        flow.context["stripe_confirmation_started"] = True
    elif guard == "unknown_marker":
        flow.context["stripe_confirmation_started"] = "unknown"
    elif guard == "invalid_false_marker":
        flow.context["stripe_confirmation_started"] = 0
    elif guard == "missing_tracking":
        flow.context.pop("har_write_tracking")
    elif guard == "missing_token":
        flow.context.pop("confirmation_token")
    elif guard == "invalid_token":
        flow.context["confirmation_token"] = "unverified_fixture_token"
    elif guard == "changed_quote":
        flow.spec["expected_amount"] = Decimal("49")
    elif guard == "bound_method":
        flow.intent["payment_method"] = "pm_team_fixture"
    elif guard == "previous_charge":
        flow.intent["latest_charge"] = "ch_previous_fixture"
    elif guard == "previous_setup_attempt":
        flow.intent["latest_attempt"] = "setatt_previous_fixture"
    else:
        flow.intent["status"] = "unrecognized_fixture_status"
    before, writes, solves = len(flow.calls), flow.writes(), len(flow.solves)
    for read_only in (True, False, True):
        result = flow.run(read_only)
        assert result["state"] == "unknown", result
        assert result.get("resume_allowed", False) is False
    assert all(method == "GET" for method, _ in flow.calls[before:])
    assert flow.writes() == writes and len(flow.solves) == solves


def test_original_intent_rechecks_dispatch_marker_before_explicit_confirmation(monkeypatch):
    flow = new_us_team_intent(monkeypatch)
    interrupt_before_first_intent(flow, monkeypatch)
    original = TeamHarProtocol._intent_confirm
    def another_dispatch(engine):
        flow.context["stripe_confirmation_started"] = True
        return original(engine)
    monkeypatch.setattr(TeamHarProtocol, "_intent_confirm", another_dispatch)
    assert flow.run()["state"] == "unknown"
    assert flow.writes() == {"create": 0, "token": 1, "app": 1, "intent": 0, "completion": 0}


def test_reported_decline_after_original_confirmation_is_not_retried(monkeypatch):
    flow = new_us_team_intent(monkeypatch)
    flow.after_confirm = "requires_payment_method"
    original = flow.stripe.post
    def rejected(url, **kwargs):
        response = original(url, **kwargs)
        if url.endswith("/confirm"):
            flow.intent["last_payment_error"] = {"code": "card_declined", "decline_code": "do_not_honor",
                "message": "Fixture bank rejected this confirmation"}
            return Response(flow.intent, status=402)
        return response
    flow.stripe.post = rejected
    for read_only in (False, True, False, True):
        result = flow.run(read_only)
        assert result["state"] == "card_declined" and result["decline_code"] == "do_not_honor"
    assert flow.writes() == {"create": 0, "token": 1, "app": 1, "intent": 1, "completion": 0}


def test_existing_terminal_failure_is_not_reopened_by_new_intent_status(monkeypatch):
    flow = new_us_team_intent(monkeypatch)
    interrupt_before_first_intent(flow, monkeypatch)
    terminal = {"state": "card_declined", "stage": "payment", "intent_status": "requires_payment_method",
        "message": "Fixture retained terminal result"}
    flow.context["har_terminal_result"] = terminal
    before = len(flow.calls)
    assert flow.run(True) == flow.run() == terminal
    assert flow.calls[before:] == []
    assert flow.writes()["intent"] == 0


def test_team_reuses_solver_and_captured_forms_then_binds_new_workspace(monkeypatch):
    monkeypatch.setenv("GSS_PLUS_ENGINE", "legacy")
    flow = Scenario(monkeypatch)
    result = flow.run()
    assert result["state"] == "paid", result
    assert flow.writes() == {"create": 0, "token": 1, "app": 1, "intent": 1, "completion": 1}
    assert flow.context["team_workspace_id"] == WORKSPACE
    assert flow.context["team_subscription_active"] is True
    assert flow.context["team_context"]["workspace_id"] == WORKSPACE
    assert flow.context["account_id"] == BUYER
    assert flow.context["team_verified_quote"]["amount_minor"] == 92000
    assert flow.context["intent_id"] == "pi_team_fixture"
    assert len(flow.solves) == 1
    solver = flow.solves[0]
    assert solver["sitekey"] == "fixture_site" and solver["rqdata"] == "fixture_rq"
    assert solver["proxy"] == flow.client.proxy
    assert solver["ua"] == flow.instances[0].device.ua == flow.client.fingerprint["ua"]
    forms = dict(flow.forms)
    token = forms["/v1/confirmation_tokens"]
    assert token["payment_method_data[radar_options][hcaptcha_token]"] == ["P1_team_fixture"]
    assert token["setup_future_usage"] == ["off_session"]
    assert token["client_context[customer]"] == ["cus_team_fixture"]
    intent = forms["/v1/payment_intents/pi_team_fixture/confirm"]
    url = urlsplit(intent["return_url"][0])
    assert url.path == "/checkout/verify"
    assert parse_qs(url.query) == {"stripe_session_id": [CID], "processor_entity": [PROCESSOR],
                                 "source": ["chatgpt_web_merged"], "account_id": [WORKSPACE]}
    for read_only in (True, False, True):
        assert flow.run(read_only)["state"] == "paid"
    assert flow.writes() == {"create": 0, "token": 1, "app": 1, "intent": 1, "completion": 1}


@pytest.mark.parametrize("amount", [91999, 92001])
def test_quote_changes_in_either_direction_require_confirmation_before_token(monkeypatch, amount):
    flow = Scenario(monkeypatch)
    flow.tax_mutation = lambda p: p["checkout_state"]["total"]["total"].update(minorUnitsAmount=amount)
    result = flow.run()
    assert (result["state"], result["stage"]) == ("pending", "checkout")
    assert flow.writes()["token"] == flow.writes()["app"] == flow.writes()["intent"] == 0
    assert flow.context["team_verified_quote"]["amount_minor"] == amount
    flow.spec["expected_amount"] = Decimal(amount) / 100
    flow.intent["amount"] = amount
    assert flow.run()["state"] == "paid"
    assert flow.writes()["token"] == 1


MUTATIONS = [
    lambda p: p.update(checkout_session_id="oaics_other"),
    lambda p: p["checkout_state"].update(id="oaics_other"),
    lambda p: p.update(plan_name="chatgptplusplan"),
    lambda p: p.update(publishable_key="pk_other"),
    lambda p: p.update(processor_entity="openai_ie"),
    lambda p: p.update(account_id="buyer_other"),
    lambda p: p["checkout_state"].update(currency="usd"),
    lambda p: p["billing_details"].update(currency="USD"),
    lambda p: p["checkout_state"]["total"]["total"].update(currency="usd"),
    lambda p: p["checkout_state"]["lineItems"][0].update(quantity=2),
    lambda p: p["checkout_state"]["lineItems"][0]["recurring"].update(interval="year"),
    lambda p: p["business_checkout_context"].update(workspace_name="Wrong Workspace"),
    lambda p: p["business_checkout_context"].update(existing_workspace_id="old_team_fixture"),
    lambda p: p.update(confirm_return_url=RETURN.replace(WORKSPACE, "old_team_fixture")),
    lambda p: p["checkout_state"]["total"]["total"].update(minorUnitsAmount=-1),
    lambda p: p["checkout_state"]["total"]["total"].update(minorUnitsAmount=True),
]


@pytest.mark.parametrize("mutate", MUTATIONS)
@pytest.mark.parametrize("where", ["initial", "taxes", "before_intent"])
def test_every_checkout_identity_term_and_currency_is_checked_at_each_boundary(monkeypatch, mutate, where):
    flow = Scenario(monkeypatch)
    if where == "initial":
        mutate(flow.page)
    elif where == "taxes":
        flow.tax_mutation = mutate
    else:
        flow.after_app = lambda s: mutate(s.page)
    result = flow.run()
    assert result["state"] == "unknown", result
    assert flow.writes()["intent"] == 0
    if where != "before_intent":
        assert flow.writes()["token"] == 0


@pytest.mark.parametrize("key,value", [("id", "pi_other"), ("currency", "usd"), ("amount", 91999),
                                       ("amount", 92001), ("amount", True), ("customer", "cus_other"),
                                       ("payment_method", "pm_other")])
def test_first_intent_submission_checks_stripe_producer(monkeypatch, key, value):
    flow = Scenario(monkeypatch)
    flow.intent[key] = value
    out = flow.run()
    assert out["state"] == "unknown", out
    assert flow.writes()["token"] == flow.writes()["app"] == 1
    assert flow.writes()["intent"] == 0


@pytest.mark.parametrize("key,value", [("id", "pi_other"), ("currency", "usd"), ("amount", 1)])
def test_intent_confirm_response_must_match_before_provisioning(monkeypatch, key, value):
    flow = Scenario(monkeypatch)
    post = flow.stripe.post
    def mismatched(url, **kwargs):
        response = post(url, **kwargs)
        if url.endswith("/confirm"):
            response.payload[key] = value
        return response
    flow.stripe.post = mismatched
    assert flow.run()["state"] == "unknown"
    assert flow.writes()["intent"] == 1 and flow.writes()["completion"] == 0


def test_changed_quote_after_token_stops_before_app_confirmation(monkeypatch):
    flow = Scenario(monkeypatch)
    flow.after_token = lambda s: s.page["checkout_state"]["total"]["total"].update(minorUnitsAmount=92001)
    assert flow.run()["state"] == "unknown"
    assert flow.writes()["token"] == 1
    assert flow.writes()["app"] == flow.writes()["intent"] == 0


@pytest.mark.parametrize("bad", ["currency", "terms", "checkout_id", "workspace", "plan"])
def test_context_identity_is_frozen_before_network(monkeypatch, bad):
    flow = Scenario(monkeypatch)
    assert flow.run(True)["state"] == "pending"
    flow.calls.clear()
    if bad == "currency":
        flow.spec["expected_currency"] = "USD"
    elif bad == "terms":
        flow.spec["team_terms"]["seat_quantity"] = 2
    elif bad == "checkout_id":
        flow.spec["checkout_id"] = "oaics_other"
    elif bad == "workspace":
        flow.spec["team_context"]["workspace_id"] = "workspace_other"
    else:
        flow.spec["plan"] = "plus"
    assert flow.run()["state"] == "unknown"
    assert flow.calls == [] and flow.solves == []


def test_cs_custom_session_is_not_guessed_or_finalized(monkeypatch):
    flow = Scenario(monkeypatch)
    flow.spec.update(checkout_id="cs_live_fixture", checkout_url=f"https://chatgpt.com/checkout/{PROCESSOR}/cs_live_fixture")
    flow.spec["team_context"]["checkout_id"] = "cs_live_fixture"
    assert flow.run()["state"] == "unknown"
    assert flow.calls == [] and flow.solves == []


def test_query_has_no_writes_solver_or_provisioning(monkeypatch):
    flow = Scenario(monkeypatch)
    assert flow.run(True)["state"] == "pending"
    assert all(method == "GET" for method, _ in flow.calls)
    assert flow.solves == [] and flow.writes() == {"create": 0, "token": 0, "app": 0, "intent": 0, "completion": 0}


@pytest.mark.parametrize("failure,counts", [("token", (1, 0, 0)), ("app", (1, 1, 0)), ("intent", (1, 1, 1))])
def test_response_loss_never_replays_financial_requests(monkeypatch, failure, counts):
    flow = Scenario(monkeypatch)
    flow.fail = failure
    assert flow.run()["state"] == "unknown"
    for read_only in (True, False, True, False):
        flow.run(read_only)
    assert tuple(flow.writes()[k] for k in ("token", "app", "intent")) == counts
    assert flow.writes()["create"] == 0


def test_lost_app_response_recovers_only_from_same_checkout_and_explicit_post(monkeypatch):
    flow = Scenario(monkeypatch)
    flow.fail = "app"
    flow.run()
    flow.reveal_intent = True
    flow.calls.clear()
    result = flow.run(True)
    assert result["resume_allowed"] is True
    assert all(method == "GET" for method, _ in flow.calls)
    flow.fail = ""
    assert flow.run()["state"] == "paid"
    assert flow.writes()["token"] == flow.writes()["app"] == 0
    assert flow.writes()["intent"] == 1


def test_lost_pi_confirm_query_then_explicit_completion_never_reconfirms(monkeypatch):
    flow = Scenario(monkeypatch)
    flow.fail = "intent"
    assert flow.run()["state"] == "unknown"
    initial = list(flow.calls)
    flow.calls.clear()
    out = flow.run(True)
    assert (out["state"], out["intent_status"], out["resume_allowed"]) == ("pending", "succeeded", True)
    assert all(method == "GET" for method, _ in flow.calls)
    assert flow.writes()["completion"] == 0
    flow.calls = initial + flow.calls
    flow.fail = ""
    assert flow.run()["state"] == "paid"
    before = flow.writes()
    flow.calls.clear()
    assert flow.run(True)["state"] == "paid"
    assert all(method == "GET" for method, _ in flow.calls)
    assert before == {"create": 0, "token": 1, "app": 1, "intent": 1, "completion": 1}


def test_create_initial_offer_minimum_can_change_on_same_checkout_update(monkeypatch):
    client = creator(monkeypatch)
    client.http.current["business_minimum_seats"] = 5
    result = create(client)
    assert result.team_context["quote"]["seat_quantity"] == 1
    assert sum(route.endswith("/checkout/update") for _, route, _ in client.http.calls) == 1


def test_same_checkout_can_refresh_customer_session_secret(monkeypatch):
    flow = Scenario(monkeypatch)
    flow.page["customer_session_client_secret"] = "cuss_refreshed_fixture"
    assert flow.run()["state"] == "paid"
    assert flow.instances[-1].cuss_secret == "cuss_refreshed_fixture"


def test_prepared_token_can_resume_without_retokenizing(monkeypatch):
    flow = Scenario(monkeypatch)
    original = TeamHarProtocol._app_confirm
    first = True
    def interrupted(engine):
        nonlocal first
        if first:
            first = False
            raise TimeoutError("fixture interrupted before app dispatch")
        return original(engine)
    monkeypatch.setattr(TeamHarProtocol, "_app_confirm", interrupted)
    assert flow.run()["state"] == "unknown"
    ready = flow.run(True)
    assert ready["stage"] == "setup" and ready["resume_allowed"] is True
    assert flow.run()["state"] == "paid"
    assert flow.writes()["token"] == flow.writes()["app"] == flow.writes()["intent"] == 1


def test_cached_paid_retains_verified_workspace(monkeypatch):
    flow = Scenario(monkeypatch)
    result = flow.run()
    flow.context["har_terminal_result"] = result
    assert flow.run(True) == result
    assert flow.context["team_subscription_active"] is True
    assert "team_quote" not in flow.context


def test_delayed_new_workspace_does_not_replay_completion_or_payment(monkeypatch):
    flow = Scenario(monkeypatch)
    flow.finish = False
    assert flow.run()["state"] == "pending"
    for read_only in (True, False, True):
        assert flow.run(read_only)["state"] == "pending"
    flow.activate()
    assert flow.run(True)["state"] == "paid"
    assert flow.writes() == {"create": 0, "token": 1, "app": 1, "intent": 1, "completion": 1}


@pytest.mark.parametrize("kind", ["missing", "plus", "inactive", "delinquent", "wrong_id", "wrong_name", "deactivated", "account_inactive", "entry_inactive"])
def test_only_new_matching_active_team_entitlement_can_deliver(monkeypatch, kind):
    flow = Scenario(monkeypatch)
    flow.finish = False
    flow.page.update(status="complete", payment_status="paid")
    flow.context.update(har_write_tracking=1, app_confirmation_started=True, stripe_confirmation_started=True,
        intent_id="pi_team_fixture", intent_secret=flow.secret, team_intent_bound="pi_team_fixture", amount_minor=92000)
    flow.intent["status"] = "succeeded"
    entry = account(WORKSPACE, plan="team", active=True)
    if kind == "plus":
        entry = account(WORKSPACE, plan="plus", active=True)
    elif kind == "inactive":
        entry["entitlement"]["has_active_subscription"] = False
    elif kind == "delinquent":
        entry["entitlement"]["is_delinquent"] = True
    elif kind == "wrong_id":
        entry["account"]["account_id"] = "old_team_fixture"
    elif kind == "wrong_name":
        entry["account"]["name"] = "Old Workspace"
    elif kind == "deactivated":
        entry["account"]["is_deactivated"] = True
    elif kind == "account_inactive":
        entry["account"]["is_active"] = False
    elif kind == "entry_inactive":
        entry["is_active"] = False
    if kind != "missing":
        flow.accounts["accounts"][WORKSPACE] = entry
    result = flow.run(True)
    assert result["state"] == "pending", result
    assert flow.context["team_subscription_active"] is False
    assert all(method == "GET" for method, _ in flow.calls)


@pytest.mark.parametrize("status,state", [("requires_confirmation", "pending"), ("processing", "pending"), ("requires_capture", "pending"),
    ("requires_action", "challenge_required"), ("requires_payment_method", "unknown"), ("canceled", "card_declined")])
def test_team_intent_states_keep_payment_stage_without_reconfirming(monkeypatch, status, state):
    flow = Scenario(monkeypatch)
    flow.after_confirm = status
    result = flow.run()
    assert (result["state"], result["stage"], result["intent_status"]) == (state, "payment", status)
    for read_only in (True, False):
        assert flow.run(read_only)["state"] == state
    assert flow.writes()["intent"] == 1 and flow.writes()["completion"] == 0


def apply_created_spec(flow, created):
    flow.spec.update(checkout_id=created.checkout_session_id, checkout_url=created.checkout_url,
        account_id=created.account_id, publishable_key=created.publishable_key, currency=created.currency,
        expected_currency=created.currency, processor=created.processor_entity,
        amount=created.amount, expected_amount=created.amount, team_context=deepcopy(created.team_context),
        team_terms=deepcopy(created.team_context["terms"]),
        customer_session_client_secret=created.customer_session_client_secret)


@pytest.mark.parametrize("failure", ["update_response_lost", "tax_timeout"])
def test_private_creation_recovery_restores_original_quote_using_get_only(monkeypatch, failure):
    client = creator(monkeypatch)
    client.http.fail = failure
    with pytest.raises(DomainError) as raised:
        create(client)
    exc = raised.value
    recovered = exc.checkout_recovery
    assert recovered.checkout_session_id == CID and recovered.account_id == BUYER
    assert recovered.publishable_key == PK and recovered.customer_session_client_secret == "cuss_team_fixture"
    assert recovered.confirm_return_url == RETURN
    assert recovered.amount is None and recovered.team_context["quote"] == {"currency": "EGP"}
    assert recovered.refreshed_session and recovered.refreshed_session not in repr(recovered)
    assert set(exc.detail) == {"checkout_session_id", "checkout_submitted"}
    assert "cuss_team_fixture" not in str(exc.detail) and "fixture_token" not in str(exc.detail)
    flow = Scenario(monkeypatch)
    apply_created_spec(flow, recovered)
    flow.page = deepcopy(client.http.current)
    assert flow.run(True)["state"] == "pending"
    assert flow.context["quoted"] is True and flow.context["amount"] == Decimal("920")
    assert flow.context["team_verified_quote"]["seat_quantity"] == 1
    assert all(method == "GET" for method, _ in flow.calls)
    assert flow.solves == []
    assert sum(route == "/backend-api/payments/checkout" for _, route, _ in client.http.calls) == 1


@pytest.mark.parametrize("failure", ["update_reject", "update_coupon_reject", "update_false"])
def test_explicit_update_rejection_never_exposes_payable_recovery(monkeypatch, failure):
    client = creator(monkeypatch)
    client.http.current = page()  # Already one seat; GET has no promo-code echo.
    client.http.fail = failure
    with pytest.raises(DomainError) as raised:
        create(client)
    assert not hasattr(raised.value, "checkout_recovery")
    assert raised.value.detail == {"checkout_session_id": CID,
        "checkout_submitted": True, "checkout_update_rejected": True}
    assert sum(route == "/backend-api/payments/checkout" for _, route, _ in client.http.calls) == 1


def test_update_server_error_retains_uncertain_original_recovery(monkeypatch):
    client = creator(monkeypatch)
    client.http.fail = "update_server_error"
    with pytest.raises(DomainError) as raised:
        create(client)
    assert raised.value.checkout_recovery.checkout_session_id == CID
    assert raised.value.checkout_recovery.amount is None
    assert raised.value.detail == {"checkout_session_id": CID, "checkout_submitted": True}


def test_unverified_created_workspace_has_no_private_recovery_object(monkeypatch):
    client = creator(monkeypatch)
    client.http.current["confirm_return_url"] = RETURN.replace(WORKSPACE, "old_team_fixture")
    with pytest.raises(DomainError) as raised:
        create(client)
    assert not hasattr(raised.value, "checkout_recovery")
    assert set(raised.value.detail) == {"checkout_session_id", "checkout_submitted"}


def test_mixed_stripe_and_internal_ids_use_verified_canonical_team_url(monkeypatch):
    client = creator(monkeypatch)
    client.http.current.update(stripe_checkout_session_id="cs_live_otherfixture",
        url=f"https://chatgpt.com/checkout/{PROCESSOR}/cs_live_otherfixture")
    created = create(client)
    assert created.checkout_url == f"https://chatgpt.com/checkout/{PROCESSOR}/{CID}"
    flow = Scenario(monkeypatch)
    apply_created_spec(flow, created)
    assert flow.run()["state"] == "paid"


def test_yearly_team_creation_update_and_payment_preserve_full_terms(monkeypatch):
    client = creator(monkeypatch)
    client.http.unit_amount = 1104000
    created = create(client, price_interval="year")
    assert created.amount == Decimal("11040")
    body = [kwargs["json"] for method, route, kwargs in client.http.calls if route.endswith("/checkout/update")][0]
    assert body["price_interval"] == "year" and body["promo_code"] == TERMS["promo_code"]
    flow = Scenario(monkeypatch, amount_minor=1104000, price_interval="year")
    apply_created_spec(flow, created)
    assert flow.run()["state"] == "paid"
    assert flow.context["team_verified_quote"]["price_interval"] == "year"
    assert flow.writes() == {"create": 0, "token": 1, "app": 1, "intent": 1, "completion": 1}


@pytest.mark.parametrize("mode", ["complete", "delay", "lost_confirm"])
def test_zero_setup_intent_single_submission_and_readonly_recovery(monkeypatch, mode):
    flow = Scenario(monkeypatch, amount_minor=0)
    if mode == "delay":
        flow.finish = False
    if mode == "lost_confirm":
        flow.fail = "intent"
    first = flow.run()
    assert first["state"] == {"complete": "paid", "delay": "pending", "lost_confirm": "unknown"}[mode]
    before = len(flow.calls)
    query = flow.run(True)
    assert all(method == "GET" for method, _ in flow.calls[before:])
    assert flow.context["intent_id"] == "seti_team_fixture"
    if mode == "lost_confirm":
        assert query["resume_allowed"] is True and flow.writes()["completion"] == 0
        flow.fail = ""
        assert flow.run()["state"] == "paid"
    if mode == "delay":
        assert query["state"] == "pending"
        assert flow.run()["state"] == "pending"
        flow.activate()
    for read_only in (True, False, True, False):
        assert flow.run(read_only)["state"] == "paid"
    assert flow.page["payment_status"] == "no_payment_required"
    assert flow.writes() == {"create": 0, "token": 1, "app": 1, "intent": 1, "completion": 1}
    assert "/v1/setup_intents/seti_team_fixture/confirm" in dict(flow.forms)


def test_nonzero_checkout_never_confirms_setup_intent(monkeypatch):
    flow = Scenario(monkeypatch, amount_minor=92000, intent_kind="setup_intent")
    assert flow.run()["state"] == "unknown"
    assert flow.writes()["intent"] == flow.writes()["completion"] == 0


@pytest.mark.parametrize("recorded", [False, True])
def test_creation_browser_identity_reaches_restored_client_device_and_solver(monkeypatch, recorded):
    encoded = base64.urlsafe_b64encode(json.dumps({"https://api.openai.com/auth": {
        "chatgpt_account_id": BUYER}}).encode()).decode().rstrip("=")
    raw = {"accessToken": "header." + encoded + ".signature", "deviceId": "fixture_windows_device"}
    if recorded:
        raw["fingerprint"] = {"ua": UA,
            "platform": "Win32", "locale": "fr-FR", "timezone": "Europe/Paris", "screen_w": 1440,
            "screen_h": 900, "avail_h": 860, "dpr": 2, "cores": 12, "memory": 16,
            "languages": ["fr-FR", "fr"], "client_hints": {"sec-ch-ua-platform": '"Windows"'}}
    client = ChatGPTClient.from_raw_session(json.dumps(raw), proxy="http://proxy.fixture.invalid:8080")
    if not recorded:
        assert not any(key in client.fingerprint for key in ("ua", "platform", "locale", "timezone"))
    client._http = CreateHttp()
    monkeypatch.setattr(client, "prepare_risk", lambda **kwargs: None)
    monkeypatch.setattr(client, "hydrate", lambda: None)
    created = create(client)
    identity = client.browser_identity
    exported = json.loads(created.refreshed_session)["fingerprint"]
    assert exported["ua"] == identity["ua"] and exported["locale"] == identity["locale"]
    if recorded:
        for key, value in raw["fingerprint"].items():
            if key == "client_hints":
                assert exported[key]["sec-ch-ua-platform"] == value["sec-ch-ua-platform"]
            else:
                assert exported[key] == value
    restored = ChatGPTClient.from_raw_session(created.refreshed_session, proxy=client.proxy)
    flow = Scenario(monkeypatch)
    old_client = flow.client
    monkeypatch.setattr(restored, "refresh_session", lambda: False)
    monkeypatch.setattr(restored, "hydrate", lambda: None)
    monkeypatch.setattr(restored, "retrieve_stripe_intent", old_client.retrieve_stripe_intent)
    monkeypatch.setattr(restored, "team_accounts_payload", old_client.team_accounts_payload)
    flow.client = restored
    apply_created_spec(flow, created)
    assert flow.run()["state"] == "paid"
    device = flow.instances[0].device
    assert restored.ua == device.ua == identity["ua"] == flow.solves[0]["ua"]
    assert restored.language == device.locale == identity["locale"]
    assert restored.timezone == device.timezone == identity["timezone"]
    assert restored.sentinel_profile["platform"] == device.platform == identity["platform"]
    assert flow.solves[0]["proxy"] == client.proxy == restored.proxy
