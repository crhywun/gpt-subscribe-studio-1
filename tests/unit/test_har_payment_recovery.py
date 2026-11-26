"""HAR engine recovery: operation markers precede dispatch; queries never pay."""
from pathlib import Path
import runpy
from types import SimpleNamespace

import pytest

import gss_core.plus_har_protocol as protocol
from gss_core.chatgpt import APP_BASE
from gss_core.plus_har_protocol import run_har_context

_base = runpy.run_path(str(Path(__file__).with_name("test_plus_har_protocol.py")))
CHECKOUT_ID = _base["CHECKOUT_ID"]
PROCESSOR = _base["PROCESSOR"]


class RecoveryScenario:
    """Fake producers share upstream state across fresh protocol instances."""
    def __init__(self, monkeypatch, *, minor=1363, setup=False):
        self.context = {}
        self.minor = minor
        self.intent_id = "seti_recovery" if setup else "pi_recovery"
        self.secret = self.intent_id + "_secret_fixture"
        self.state = SimpleNamespace(intent_status="requires_confirmation", after_confirm="succeeded",
            complete=False, active=True, delayed=True, fail_at="", reveal_intent=False,
            intent_created=False, stop_before_intent=False, query_error=False, checkout_error=False,
            amount_override=None, currency_override=None, id_override=None, rejected=False)
        self.app = _base["FakeApp"]()
        self.stripe = _base["FakeStripe"]()
        self.intent_reads = []
        self.instances = []
        self.spec = {"account_id": "account_fixture", "checkout_id": CHECKOUT_ID,
            "checkout_url": f"{APP_BASE}/checkout/{PROCESSOR}/{CHECKOUT_ID}",
            "publishable_key": "pk_live_fixture", "currency": "JPY", "country": "US",
            "processor": PROCESSOR, "amount": str(minor), "expected_amount": str(minor)}
        self.card = {"number": "4242424242424242", "cvc": "123", "exp_month": "12", "exp_year": "2040"}
        self.billing = {"name": "Fixture", "email": "fixture@example.test", "country": "US",
            "state": "OR", "city": "Portland", "line1": "1 Fixture St", "postal_code": "97211"}
        scenario = self

        class Client(_base["StubClient"]):
            def retrieve_stripe_intent(self, **kwargs):
                scenario.intent_reads.append(kwargs["intent_id"])
                if scenario.state.query_error:
                    return {}
                payload = {"id": scenario.state.id_override or scenario.intent_id,
                    "status": scenario.state.intent_status, "client_secret": scenario.secret,
                    "object": "setup_intent" if setup else "payment_intent", "customer": "cus_fixture"}
                if not setup:
                    payload.update(amount=scenario.minor if scenario.state.amount_override is None else scenario.state.amount_override,
                        currency=scenario.state.currency_override or "jpy")
                return payload
            def subscription_payload(self):
                return {"plan_type": "plus", "is_active": scenario.state.active,
                    "entitlement": {"has_active_subscription": scenario.state.active}}
        self.Client = Client

        app_request = self.app.request
        def request(method, url, **kwargs):
            route = url.split("chatgpt.com", 1)[-1]
            response = app_request(method, url, **kwargs)
            payload = response.json()
            if method == "GET" and route.startswith("/backend-api/payments/checkout/"):
                if self.state.checkout_error:
                    raise TimeoutError("fixture checkout response lost")
                payload.update(status="complete" if self.state.complete else "open",
                    payment_status=("no_payment_required" if self.minor == 0 else "paid") if self.state.complete else "unpaid")
                payload["checkout_state"]["total"]["total"]["minorUnitsAmount"] = self.minor
                if self.state.reveal_intent and self.state.intent_created:
                    payload["client_secret"] = self.secret
            if route == "/backend-api/payments/checkout/taxes":
                payload["checkout_session"]["checkout_state"]["total"]["total"]["minorUnitsAmount"] = self.minor
            if route == "/backend-api/payments/checkout/confirm":
                assert self.context.get("app_confirmation_started"), "persist marker before app dispatch"
                self.state.intent_created = True
                payload.update(type="setup_intent" if setup else "payment_intent", client_secret=self.secret)
                if self.state.rejected:
                    payload.clear(); payload.update(status="blocked", message="fixture checkout rejected")
                if self.state.fail_at == "app":
                    raise TimeoutError("fixture merchant confirmation response lost")
            return response
        self.app.request = request

        stripe_post = self.stripe.post
        def post(url, **kwargs):
            response = stripe_post(url, **kwargs)
            route = url.split("stripe.com", 1)[-1]
            if route == "/v1/confirmation_tokens":
                assert self.context.get("token_started"), "persist marker before token dispatch"
                if self.state.fail_at == "token":
                    raise TimeoutError("fixture confirmation token response lost")
            elif route.endswith("/confirm"):
                assert self.context.get("stripe_confirmation_started"), "persist marker before intent dispatch"
                self.state.intent_status = self.state.after_confirm
                self.state.complete = not self.state.delayed and self.state.intent_status == "succeeded"
                response._payload.update(id=self.intent_id, status=self.state.intent_status,
                    client_secret=self.secret, object="setup_intent" if setup else "payment_intent",
                    customer="cus_fixture", payment_method="pm_fixture")
                if setup:
                    response._payload.pop("amount", None)
                    response._payload.pop("currency", None)
                else:
                    response._payload.update(amount=self.minor, currency="jpy")
                if self.state.fail_at == "intent":
                    raise TimeoutError("fixture intent confirmation response lost")
            return response
        self.stripe.post = post

        class Engine(_base["Harness"]):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                scenario.context = kwargs["operation_context"]
                self.app, self.stripe = scenario.app, scenario.stripe
                scenario.instances.append(self)
            def _prepare(self):
                super()._prepare()
                self.client = Client()
            def _sentinel(self, flow):
                super()._sentinel(flow)
                if scenario.state.stop_before_intent and self.intent_id and not self._operations.get("stripe_confirmation_started"):
                    scenario.state.stop_before_intent = False
                    raise ConnectionError("fixture interrupted before intent dispatch")
        monkeypatch.setattr(protocol, "PlusHarProtocol", Engine)

    def run(self, read_only=False):
        return run_har_context(self.Client(), self.context, self.spec,
            card=self.card, billing=self.billing, read_only=read_only)

    def writes(self):
        return {"token": sum(route == "/v1/confirmation_tokens" for _, route in self.stripe.calls),
            "app": sum(route == "/backend-api/payments/checkout/confirm" for _, route, _ in self.app.calls),
            "intent": sum(route.endswith("/confirm") for _, route in self.stripe.calls)}


@pytest.mark.parametrize("status,expected", [("succeeded", "pending"), ("processing", "pending"),
    ("requires_capture", "pending"), ("requires_action", "challenge_required"),
    # A bare requires_payment_method status has no issuer-decline evidence.
    ("requires_payment_method", "unknown"), ("canceled", "card_declined")])
def test_query_keeps_payment_stage_and_upstream_intent_status(monkeypatch, status, expected):
    flow = RecoveryScenario(monkeypatch)
    flow.context.update(app_confirmation_started=True, stripe_confirmation_started=True,
        intent_id=flow.intent_id, intent_secret=flow.secret, amount_minor=1363)
    flow.state.intent_status = status
    out = flow.run(True)
    assert (out["state"], out["stage"], out["intent_status"]) == (expected, "payment", status)
    assert flow.writes() == {"token": 0, "app": 0, "intent": 0}
    assert not out.get("resume_allowed")


@pytest.mark.parametrize("setup,minor", [(False, 1363), (True, 0)])
def test_delayed_checkout_and_new_instances_do_not_repeat_financial_writes(monkeypatch, setup, minor):
    flow = RecoveryScenario(monkeypatch, setup=setup, minor=minor)
    assert flow.run()["state"] == "pending"
    for read_only in (True, False, True, False):
        out = flow.run(read_only)
        assert (out["state"], out["stage"], out["intent_status"]) == ("pending", "payment", "succeeded")
    assert flow.writes() == {"token": 1, "app": 1, "intent": 1}
    assert len(flow.instances) == 5
    assert flow.context["amount_minor"] == minor


@pytest.mark.parametrize("failed,stage,writes", [("token", "setup", {"token": 1, "app": 0, "intent": 0}),
    ("app", "payment", {"token": 1, "app": 1, "intent": 0}),
    ("intent", "payment", {"token": 1, "app": 1, "intent": 1})])
def test_response_loss_retains_markers_before_get_and_post(monkeypatch, failed, stage, writes):
    flow = RecoveryScenario(monkeypatch)
    flow.state.fail_at = failed
    first = flow.run()
    assert first["state"] == "unknown" and first["stage"] == stage
    for read_only in (True, False, True):
        out = flow.run(read_only)
        assert out["stage"] == stage
    assert flow.writes() == writes
    assert flow.context["token_started"]
    if failed != "token":
        assert flow.context["app_confirmation_started"]
    if failed == "intent":
        assert flow.context["stripe_confirmation_started"]


@pytest.mark.parametrize("setup,minor", [(False, 1363), (True, 0)])
def test_explicit_resume_only_confirms_original_unsent_intent_once(monkeypatch, setup, minor):
    flow = RecoveryScenario(monkeypatch, setup=setup, minor=minor)
    flow.state.stop_before_intent = True
    assert flow.run()["state"] == "unknown"
    ready = flow.run(True)
    assert ready["stage"] == "payment" and ready["resume_allowed"] is True
    assert flow.writes() == {"token": 1, "app": 1, "intent": 0}
    flow.run()
    flow.run()
    assert flow.writes() == {"token": 1, "app": 1, "intent": 1}


@pytest.mark.parametrize("override,value", [("amount_override", 999), ("currency_override", "usd"), ("id_override", "pi_other")])
def test_recovery_mismatch_never_confirms_intent(monkeypatch, override, value):
    flow = RecoveryScenario(monkeypatch)
    flow.state.stop_before_intent = True
    flow.run()
    setattr(flow.state, override, value)
    for read_only in (True, False):
        out = flow.run(read_only)
        assert out["stage"] == "payment" and not out.get("resume_allowed")
    assert flow.writes() == {"token": 1, "app": 1, "intent": 0}


def test_recovery_respects_a_new_explicit_zero_confirmation_cap(monkeypatch):
    flow = RecoveryScenario(monkeypatch)
    flow.state.stop_before_intent = True
    flow.run()
    flow.spec["expected_amount"] = "0"
    for read_only in (True, False):
        out = flow.run(read_only)
        assert out["stage"] == "payment" and not out.get("resume_allowed")
    assert flow.writes() == {"token": 1, "app": 1, "intent": 0}


def test_lost_app_response_recovers_intent_from_same_checkout_without_reposting_app(monkeypatch):
    flow = RecoveryScenario(monkeypatch)
    flow.state.fail_at = "app"
    flow.run()
    flow.state.reveal_intent = True
    assert flow.run(True)["resume_allowed"] is True
    flow.state.fail_at = ""
    flow.run()
    assert flow.writes() == {"token": 1, "app": 1, "intent": 1}


def test_query_failure_keeps_last_known_status_and_never_reopens_checkout(monkeypatch):
    flow = RecoveryScenario(monkeypatch)
    flow.run()
    flow.state.query_error = True
    out = flow.run(True)
    assert (out["state"], out["stage"], out["intent_status"]) == ("unknown", "payment", "succeeded")
    assert flow.writes() == {"token": 1, "app": 1, "intent": 1}


def test_completed_checkout_waits_for_entitlement_without_repeating_payment(monkeypatch):
    flow = RecoveryScenario(monkeypatch)
    flow.run()
    flow.state.complete = True
    flow.state.active = False
    out = flow.run(True)
    assert out["stage"] == "payment" and out["state"] == "pending"
    flow.state.active = True
    assert flow.run(True)["state"] == "paid"
    assert flow.writes() == {"token": 1, "app": 1, "intent": 1}


@pytest.mark.parametrize("known_intent", [False, True])
def test_old_context_without_dispatch_evidence_stays_query_only(monkeypatch, known_intent):
    flow = RecoveryScenario(monkeypatch)
    flow.context.update(confirmation_token="ctoken_existing", amount_minor=1363)
    if known_intent:
        flow.context.update(intent_id=flow.intent_id, intent_secret=flow.secret)
    for read_only in (True, False):
        out = flow.run(read_only)
        assert out["stage"] == "payment" and not out.get("resume_allowed")
    assert flow.writes() == {"token": 0, "app": 0, "intent": 0}


def test_token_prepared_before_app_dispatch_can_continue_without_creating_another_token(monkeypatch):
    flow = RecoveryScenario(monkeypatch)
    original = protocol.PlusHarProtocol._app_confirm
    first = True
    def interrupted(self):
        nonlocal first
        if first:
            first = False
            raise ConnectionError("fixture stopped before merchant dispatch")
        return original(self)
    monkeypatch.setattr(protocol.PlusHarProtocol, "_app_confirm", interrupted)
    assert flow.run()["state"] == "unknown"
    ready = flow.run(True)
    assert ready["stage"] == "setup" and ready["resume_allowed"] is True
    flow.run()
    assert flow.writes() == {"token": 1, "app": 1, "intent": 1}


def test_checkout_query_failure_preserves_payment_stage_and_last_intent_status(monkeypatch):
    flow = RecoveryScenario(monkeypatch)
    flow.run()
    flow.state.checkout_error = True
    out = flow.run(True)
    assert (out["state"], out["stage"], out["intent_status"]) == ("unknown", "payment", "succeeded")
    assert flow.writes() == {"token": 1, "app": 1, "intent": 1}


def test_confirmed_token_decline_is_retained_when_later_session_restore_fails(monkeypatch):
    flow = RecoveryScenario(monkeypatch)
    original = flow.stripe.post
    def declined(url, **kwargs):
        original(url, **kwargs)
        return _base["FakeResponse"]({"error": {"code": "card_declined", "message": "fixture decline"}}, status=402)
    flow.stripe.post = declined
    first = flow.run()
    assert first["state"] == "card_declined" and first["stage"] == "setup"
    def unavailable(*args, **kwargs):
        raise TimeoutError("fixture account lookup unavailable")
    monkeypatch.setattr(protocol, "restore_account", unavailable)
    assert flow.run(True) == flow.run() == first
    assert flow.writes() == {"token": 1, "app": 0, "intent": 0}


def test_definitive_app_rejection_survives_queries_and_posts(monkeypatch):
    flow = RecoveryScenario(monkeypatch)
    flow.state.rejected = True
    first = flow.run()
    assert first["state"] == "request_rejected"
    assert flow.run(True) == flow.run() == first
    assert flow.writes() == {"token": 1, "app": 1, "intent": 0}
