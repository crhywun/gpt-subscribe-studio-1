"""Request-for-request check of the HAR-faithful Plus flow (offline)."""
from __future__ import annotations

import json
import uuid
from pathlib import Path
from urllib.parse import parse_qs

import pytest

from types import SimpleNamespace

from gss_core.har_device import DeviceProfile
from gss_core.plus_har_protocol import PlusHarProtocol, run_har_context
from gss_core.stripe_protocol import PaymentOutcome

CHECKOUT_ID = "oaics_fixturecheckout"
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
PROCESSOR = "openai_llc"


class FakeResponse:
    def __init__(self, payload, status: int = 200):
        self.status_code = status
        self._payload = payload
        self.content = b"{}" if payload is not None else b""
        self.text = json.dumps(payload) if payload is not None else ""

    def json(self):
        return self._payload


class StubClient:
    access_token = "token_fixture"
    account_id = "account_fixture"
    device_id = "did_fixture"
    sentinel_token = "sentinel_fixture"
    sentinel_so = "so_fixture"
    language = "en-US"
    timezone = "Asia/Tokyo"
    proxy = None
    extra_cookies: dict = {}
    session_token = ""

    def refresh_session(self):
        return False

    def hydrate(self):
        return None

    def subscription_payload(self):
        return {"plan_type": "plus", "is_active": True,
                "entitlement": {"has_active_subscription": True}}

    def retrieve_stripe_intent(self, **kwargs):
        return {"id": "pi_fixture", "status": "succeeded"}

    def close(self):
        pass


class FakeApp:
    def __init__(self):
        self.calls = []
        self.page_status = "open"
        self.amount_minor = 1363

    def request(self, method, url, **kwargs):
        route = url.split("chatgpt.com", 1)[-1]
        self.calls.append((method, route, kwargs.get("json")))
        if method == "GET" and route.startswith("/backend-api/payments/checkout/"):
            return FakeResponse({
                "checkout_session_id": CHECKOUT_ID,
                "publishable_key": "pk_live_fixture",
                "processor_entity": PROCESSOR,
                "customer_session_client_secret": "cuss_fixture",
                "confirm_return_url": ("https://chatgpt.com/checkout/verify?"
                                       f"stripe_session_id={CHECKOUT_ID}&processor_entity={PROCESSOR}&plan_type=plus"),
                "status": self.page_status,
                "payment_status": "paid" if self.page_status == "complete" else "unpaid",
                "checkout_state": {"currency": "jpy", "total": {"total": {"minorUnitsAmount": self.amount_minor}}},
            })
        if route == "/backend-api/payments/checkout/taxes":
            self.amount_minor = 1363
            return FakeResponse({"checkout_session": {
                "checkout_session_id": CHECKOUT_ID,
                "publishable_key": "pk_live_fixture",
                "checkout_state": {"currency": "jpy", "total": {"total": {"minorUnitsAmount": 1363}}},
            }})
        if route == "/backend-api/payments/checkout/confirm":
            return FakeResponse({
                "status": "success",
                "type": "payment_intent",
                "client_secret": "pi_fixture_secret_fixture",
                "confirm_return_url": ("https://chatgpt.com/checkout/verify?"
                                       f"stripe_session_id={CHECKOUT_ID}&processor_entity={PROCESSOR}&plan_type=plus"),
            })
        if route == "/backend-api/payments/checkout_session":
            return FakeResponse({"success": True, "created_new_subscription": False})
        return FakeResponse({})


class FakeStripe:
    def __init__(self, app=None):
        self.calls = []
        self.forms = {}
        self.app = app
        self.intent_status = "requires_payment_method"

    def get(self, url, **kwargs):
        route = url.split("stripe.com", 1)[-1]
        self.calls.append(("GET", route))
        if route.startswith("/v1/elements/sessions"):
            return FakeResponse({
                "session_id": "elements_session_fixture",
                "customer": {"id": "cus_fixture"},
                "passive_captcha": {"site_key": "sitekey_fixture", "rqdata": "rqdata_fixture"},
            })
        return FakeResponse({})

    def post(self, url, **kwargs):
        route = url.split("stripe.com", 1)[-1]
        self.calls.append(("POST", route))
        body = kwargs.get("content") or ""
        self.forms[(route, len(self.calls))] = parse_qs(body if isinstance(body, str) else body.decode())
        if route == "/v1/confirmation_tokens":
            return FakeResponse({"id": "ctoken_fixture", "payment_method_preview": {"id": "pm_fixture"}})
        if "/confirm" in route:
            self.intent_status = "succeeded"
            if self.app is not None:
                self.app.page_status = "complete"
            return FakeResponse({"id": "pi_fixture", "status": self.intent_status,
                "object": "payment_intent", "client_secret": "pi_fixture_secret_fixture",
                "amount": self.app.amount_minor if self.app is not None else 1363,
                "currency": "jpy", "customer": "cus_fixture", "payment_method": "pm_fixture"})
        return FakeResponse({})


class FakeTelemetry:
    def __init__(self, ctx):
        self.ctx = ctx
        self.calls = []
        self._group_sent = 0

    def warm_assets(self):
        self.calls.append(("warm_assets",))

    def register(self):
        self.calls.append(("register",))

    def emit_through(self, phase):
        self.calls.append(("emit", phase))

    def beat(self, times=2):
        self.calls.append(("beat", times))

    def ces_register(self):
        self.calls.append(("ces",))

    def start_background_to(self, limit, *, http_factory=None):
        self.calls.append(("background", limit))
        import threading
        return threading.Thread(target=lambda: None, daemon=True)

    def wait_until(self, limit, *, min_seconds=0.0, timeout=30.0):
        self.calls.append(("wait", limit))
        return {"posts_ok": 0, "posts_failed": 0, "status_counts": {},
                "deadline_exhausted": False, "aborted_after_failures": False,
                "last_error_type": None}


class Harness(PlusHarProtocol):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.app = FakeApp()
        self.stripe = FakeStripe(self.app)
        self.sentinel_flows = []
        self.order = []

    def _prepare(self):
        self.client = StubClient()
        self.client.retrieve_stripe_intent = lambda **kwargs: {
            "id": "pi_fixture", "status": self.stripe.intent_status,
            "amount": self.app.amount_minor, "currency": "jpy", "customer": "cus_fixture"}
        self.telemetry = FakeTelemetry(SimpleNamespace(amount=0, customer_id="", hcaptcha_token=""))
        self.order.append(("prepare",))

    def _prelude(self):
        self.telemetry.ces_register()
        self.order.append(("ces",))

    def _sentinel(self, flow):
        self.sentinel_flows.append(flow)
        self.order.append(("sentinel", flow))

    def _radar_token(self):
        return "P1_fixture_token"

    def _app(self, method, route, *, json_body=None, params=None, telemetry=None,
             referer="https://chatgpt.com/", extra_headers=None):
        self.order.append(("app", method, route))
        return self.app.request(method, "https://chatgpt.com" + route, json=json_body, params=params)

    def _stripe_session(self):
        return self.stripe

    def _flush(self, phase):
        self.telemetry.emit_through(phase)
        self.order.append(("emit", phase))


def build_harness(**overrides):
    params = dict(
        session="raw-session-fixture",
        checkout_url=f"https://chatgpt.com/checkout/{PROCESSOR}/{CHECKOUT_ID}",
        publishable_key="pk_live_fixture",
        card={"number": "4242 4242 4242 4242", "cvc": "123", "exp_month": "12", "exp_year": "2040"},
        billing={"name": "Fixture Holder", "email": "fixture@example.test", "line1": "1 Fixture St",
                 "city": "Portland", "state": "OR", "postal_code": "97211", "country": "US"},
        currency="JPY",
        country="US",
        device=DeviceProfile.random(country="US", seed="flow"),
        telemetry="full",
    )
    params.update(overrides)
    engine = Harness(**params)
    engine.expected_amount_minor = 1363
    return engine


def test_flow_order_matches_capture():
    engine = build_harness()
    result = engine.pay()

    assert result.state == "paid"
    assert result.intent_status == "succeeded"

    steps = [(item[0], item[1] if len(item) > 1 else "") for item in engine.order]
    expected = [
        ("prepare", ""),
        ("ces", ""),
        ("sentinel", "chatgpt_checkout"),
        ("app", "GET"),  # read checkout before Elements
    ]
    assert steps[: len(expected)] == expected

    routes = [item[2] for item in engine.order if item[0] == "app"]
    assert routes[0].startswith("/backend-api/payments/checkout/")
    assert "/backend-api/payments/checkout/taxes" in routes
    assert "/backend-api/payments/checkout/update_tax_id" in routes
    assert routes.index("/backend-api/payments/checkout/taxes") < routes.index(
        "/backend-api/payments/checkout/confirm")
    assert "/backend-api/payments/checkout_session" in routes

    assert engine.sentinel_flows == [
        "chatgpt_checkout",          # page boot
        "chatgpt_checkout",          # right after reading the checkout
        "chatgpt_checkout",          # before the app confirm (SO token source)
        "checkout_session_approval",  # main token for the app confirm
        "checkout_session_approval",  # before the intent confirm
    ]

    stripe_calls = engine.stripe.calls
    assert stripe_calls[0][0] == "GET" and stripe_calls[0][1].startswith("/v1/elements/sessions")
    lookups = [c for c in stripe_calls if c[1] == "/v1/consumers/sessions/lookup"]
    assert len(lookups) == 3
    assert ("GET", "/edge-internal/card-metadata") in stripe_calls
    assert ("POST", "/v1/confirmation_tokens") in stripe_calls
    assert ("POST", "/v1/payment_intents/pi_fixture/confirm") in stripe_calls

    phases = [item[1] for item in engine.order if item[0] == "emit"]
    assert phases == [63, 181, 233, 238, 258, 287, 297]


def test_confirmation_token_body_matches_capture():
    engine = build_harness()
    engine.pay()

    form = None
    for (route, _), values in engine.stripe.forms.items():
        if route == "/v1/confirmation_tokens":
            form = values
    assert form is not None

    assert form["payment_method_data[type]"] == ["card"]
    assert form["payment_method_data[card][number]"] == ["4242 4242 4242 4242"]
    assert form["payment_method_data[allow_redisplay]"] == ["always"]
    assert len(form["payment_method_data[guid]"][0]) == 42
    assert len(form["payment_method_data[muid]"][0]) == 42
    assert len(form["payment_method_data[sid]"][0]) == 42
    assert form["client_context[payment_method_types][0]"] == ["link"]
    assert form["client_context[payment_method_types][1]"] == ["card"]
    assert form["payment_method_data[radar_options][hcaptcha_token]"] == ["P1_fixture_token"]
    assert form["payment_method_data[pasted_fields]"] == ["number"]
    assert form["setup_future_usage"] == ["off_session"]
    assert form["set_as_default_payment_method"] == ["false"]
    assert form["client_context[customer]"] == ["cus_fixture"]
    assert form["client_attribution_metadata[merchant_integration_source]"] == ["elements"]
    assert form["client_attribution_metadata[payment_intent_creation_flow]"] == ["deferred"]
    assert form["client_attribution_metadata[elements_session_id]"] == ["elements_session_fixture"]
    assert form["_stripe_version"] == ["2025-03-31.basil"]


def test_confirm_and_intent_bodies_match_capture():
    engine = build_harness()
    engine.pay()

    confirm = next(body for method, route, body in engine.app.calls
                   if route == "/backend-api/payments/checkout/confirm")
    attempt = confirm.pop("checkout_attempt_id")
    assert uuid.UUID(attempt).version == 4
    assert engine._operations["checkout_attempt_id"] == attempt
    assert confirm == {
        "checkout_session_id": CHECKOUT_ID,
        "save_payment_method_for_reuse": True,
        "confirm_token": "ctoken_fixture",
        "selected_payment_method_type": "card",
    }

    intent_form = None
    for (route, _), values in engine.stripe.forms.items():
        if route == "/v1/payment_intents/pi_fixture/confirm":
            intent_form = values
    assert intent_form is not None
    assert intent_form["confirmation_token"] == ["ctoken_fixture"]
    assert intent_form["client_secret"] == ["pi_fixture_secret_fixture"]
    assert intent_form["client_attribution_metadata[merchant_integration_source]"] == ["l1"]
    assert intent_form["client_attribution_metadata[client_session_id]"] == [engine.device.stripe_js_id]
    return_url = intent_form["return_url"][0]
    assert return_url.startswith("https://chatgpt.com/checkout/verify?")
    assert f"stripe_session_id={CHECKOUT_ID}" in return_url
    assert "source=chatgpt_web_merged" in return_url


def test_declined_intent_maps_to_card_declined():
    engine = build_harness()

    original_post = engine.stripe.post

    def decline(url, **kwargs):
        route = url.split("stripe.com", 1)[-1]
        if not route.endswith("/confirm"):
            return original_post(url, **kwargs)
        engine.stripe.calls.append(("POST", route))
        return FakeResponse({"error": {"code": "card_declined", "decline_code": "generic_decline",
                                       "message": "Your card was declined."}}, status=402)

    engine.stripe.post = decline  # type: ignore[assignment]
    result = engine.pay()
    assert result.state == "card_declined"
    assert result.decline_code == "generic_decline"


def test_read_only_never_posts_payment(monkeypatch):
    engine = build_harness(read_only=True)
    result = engine.pay()
    assert result.state == "pending"
    assert not engine.stripe.calls, "status query must not touch Stripe"
    posts = [c for c in engine.app.calls if c[0] == "POST"]
    assert posts == []


@pytest.mark.parametrize("amount_minor", [1363, 0])
def test_run_har_context_persists_device_and_ids(monkeypatch, amount_minor):
    calls = {}

    def fake_pay(self):
        calls["device"] = self.device.to_dict()
        self.ctoken = "ctoken_ctx"
        self.intent_id = "pi_ctx" if amount_minor else "seti_ctx"
        self.intent_secret = f"{self.intent_id}_secret"
        self.amount_minor = amount_minor
        self.amount_verified = True
        self.confirmed = {"status": "success"}
        self.stage = "payment"
        return PaymentOutcome(state="paid", intent_status="succeeded")

    monkeypatch.setattr(PlusHarProtocol, "pay", fake_pay)
    context = {}
    spec = {
        "checkout_url": f"https://chatgpt.com/checkout/{PROCESSOR}/{CHECKOUT_ID}",
        "checkout_id": CHECKOUT_ID,
        "publishable_key": "pk_live_fixture",
        "currency": "JPY",
        "country": "US",
        "processor": PROCESSOR,
        "customer_session_client_secret": "cuss_fixture",
    }
    payload = run_har_context(StubClient(), context, spec, card={"number": "4242"},
                              billing={"email": "fixture@example.test", "country": "US"})
    assert payload["state"] == "paid"
    assert payload["stage"] == "payment"
    assert context["har_device"] == calls["device"]
    assert context["confirmation_token"] == "ctoken_ctx"
    assert context["intent_id"] == ("pi_ctx" if amount_minor else "seti_ctx")
    assert context["amount_minor"] == amount_minor
    assert context["amount"] == amount_minor
    assert context["quoted"] is True
    assert context["app_confirmation_started"] is True


def test_elements_session_parses_live_body():
    """The live elements/sessions body (captured 2026-10-30) nests the cus_ id."""
    engine = build_harness()
    payload = json.loads((FIXTURES / "elements_session_live.json").read_text())

    class LiveStripe:
        def get(self, url, **kwargs):
            return FakeResponse(payload)

    engine._stripe_session = lambda: LiveStripe()  # type: ignore[assignment]
    engine._elements_session()

    assert engine.elements_session_id == payload["session_id"]
    assert engine.device.elements_session_id == payload["session_id"]
    assert engine.customer_id == "cus_fixture"
    assert engine.device.elements_session_config_id == payload["config_id"]
    assert engine.passive_captcha["site_key"] == payload["passive_captcha"]["site_key"]
    assert engine.passive_captcha["rqdata"] == ""


def test_ctoken_card_decline_maps_to_card_declined():
    engine = build_harness()
    engine._prepare()
    engine._radar_token = lambda: ""  # type: ignore[assignment]
    engine.amount_minor = engine.expected_amount_minor
    engine.amount_verified = True
    engine.customer_id = "cus_fixture"

    class DecliningStripe:
        def post(self, url, **kwargs):
            return FakeResponse({"error": {
                "code": "card_declined", "decline_code": "live_mode_test_card",
                "message": "Your card was declined. Your request was in live mode, but used a known test card.",
            }}, status=400)

    engine._stripe_session = lambda: DecliningStripe()  # type: ignore[assignment]
    from gss_contracts.errors import DomainError
    with pytest.raises(DomainError) as excinfo:
        engine._confirmation_token()
    assert str(excinfo.value.code) == "payment_declined"


def test_settle_reads_live_decline_body():
    """Live 402 body (2026-10-30) carries the PaymentIntent inside error."""
    engine = build_harness()
    engine.amount_minor = 2918
    payload = json.loads((FIXTURES / "intent_confirm_declined.json").read_text())
    engine.raw["intent"] = payload

    result = engine._settle()
    assert result.state == "card_declined"
    assert result.code == "card_declined"
    assert result.decline_code == "generic_decline"
    assert result.intent_status == "requires_payment_method"
    assert result.charge_id == "ch_fixture"
    assert (result.payment_method_id or "").startswith("pm_")


def test_settle_flags_amount_mismatch():
    engine = build_harness()
    engine.amount_minor = 1363
    payload = json.loads((FIXTURES / "intent_confirm_declined.json").read_text())
    engine.raw["intent"] = payload

    result = engine._settle()
    assert result.state == "unknown"
    assert "不一致" in (result.message or "")


def test_quote_guard_pauses_when_tax_raises_total():
    h = build_harness()
    h.expected_amount_minor = 2178
    h.amount_minor = 2300
    out = h._quote_guard()
    assert out is not None
    assert out.state == "pending"
    assert h.stage == "checkout"
    assert "税费" in (out.message or "")


def test_quote_guard_requires_an_exact_verified_total():
    h = build_harness()
    h.expected_amount_minor = 3000
    h.amount_minor = 2891
    h.amount_verified = True
    assert h._quote_guard().state == "pending"
    h.amount_minor = 3000
    assert h._quote_guard() is None
    h.amount_verified = False
    assert h._quote_guard().state == "pending"


def test_quote_guard_pauses_without_expected():
    h = build_harness()
    h.expected_amount_minor = None
    h.amount_minor = 9999
    h.amount_verified = True
    assert h._quote_guard().state == "pending"


def test_zero_confirmed_quote_pauses_before_a_nonzero_charge():
    h = build_harness()
    h.expected_amount_minor = 0
    h.amount_minor = 1
    result = h._quote_guard()
    assert result is not None and result.state == "pending"
    assert h.stage == "checkout"


def test_elements_refresh_reuses_session_and_current_quote():
    h = build_harness(currency="PHP")
    h.custom_payment_method_ids = ["cpmt_fixture"]
    h.amount_minor = 55000
    initial = h._elements_params()
    assert initial["custom_payment_methods[0]"] == "cpmt_fixture"
    assert initial["currency"] == "php"
    assert "session_id" not in initial
    h._elements_session()
    h.amount_minor = 49107
    refreshed = h._elements_params()
    assert refreshed["session_id"] == "elements_session_fixture"
    assert refreshed["deferred_intent[amount]"] == "49107"
    assert "currency" not in refreshed
    assert "custom_payment_methods[0]" not in refreshed


@pytest.mark.parametrize("amount_minor,expected_keys", [
    (0, {"checkout_session_id", "checkout_attempt_id", "confirm_token",
         "selected_payment_method_type"}),
    (1363, {"checkout_session_id", "checkout_attempt_id", "save_payment_method_for_reuse",
            "confirm_token", "selected_payment_method_type"}),
])
def test_confirm_body_matches_amount(amount_minor, expected_keys):
    """0 元结账确认体 3 个字段；非零带 save 标志。"""
    engine = PlusHarProtocol(
        client=SimpleNamespace(), session="", checkout_url="", checkout_id=CHECKOUT_ID,
        publishable_key="pk_fixture", card={}, billing={}, proxy=None, currency="USD",
    )
    engine.amount_minor = amount_minor
    engine.ctoken = "ctoken_fixture"
    body = engine._confirm_body()
    assert set(body) == expected_keys
    assert uuid.UUID(body["checkout_attempt_id"]).version == 4
    # Each submission mints a new attempt id (the page's crypto.randomUUID()).
    assert engine._confirm_body()["checkout_attempt_id"] != body["checkout_attempt_id"]
    if amount_minor:
        assert body["save_payment_method_for_reuse"] is True


@pytest.mark.parametrize("amount_minor,redisplay,has_link_signup", [
    (49107, "always", True),
    (0, "limited", False),
])
def test_confirmation_token_form_matches_capture(amount_minor, redisplay, has_link_signup):
    """Paid/zero redisplay fields remain distinct; IDs belong to this order."""
    engine = PlusHarProtocol(
        client=SimpleNamespace(), session="", checkout_url="", checkout_id=CHECKOUT_ID,
        publishable_key="pk_fixture", card={"number": "4242 4242 4242 4242", "cvc": "123",
                                            "exp_month": "11", "exp_year": "28"},
        billing={"line1": "1 Main St", "city": "Portland", "state": "OR",
                 "postal_code": "97211", "country": "US", "name": "Fixture"},
        proxy=None, currency="USD",
    )
    engine.mode = "off"
    engine.amount_minor = amount_minor
    form = engine._confirmation_token_form()
    assert form["payment_method_data[allow_redisplay]"] == redisplay
    elements = [v for k, v in form.items() if k.endswith("additional_elements][2]")]
    assert ("linkSignup" in elements) is has_link_signup
    assert len(form["payment_method_data[guid]"]) == 42
    assert len(form["payment_method_data[muid]"]) == 42
    assert len(form["payment_method_data[sid]"]) == 42
    assert form["client_context[payment_method_types][0]"] == "link"
    assert form["client_context[payment_method_types][1]"] == "card"
    assert form["payment_method_data[pasted_fields]"] == "number"
    assert form["payment_method_data[referrer]"] == "https://chatgpt.com"
    assert form["client_context[currency]"] == "usd"


def test_zero_quote_stops_full_flow_before_creating_a_payment_token():
    h = build_harness()
    h.expected_amount_minor = 0
    result = h.pay()
    assert result.state == "pending"
    assert not any(route == "/v1/confirmation_tokens" for _, route in h.stripe.calls)
    assert not any(route.endswith("/checkout/confirm") for _, route, _ in h.app.calls)


def test_context_uses_explicit_confirmed_zero_instead_of_stale_quote(monkeypatch):
    def changed_quote(self):
        self.amount_minor = 1
        self.amount_verified = True
        return self._quote_guard()
    monkeypatch.setattr(PlusHarProtocol, "pay", changed_quote)
    context = {"amount_minor": 1000}
    spec = {"checkout_id": CHECKOUT_ID, "publishable_key": "pk_fixture", "currency": "USD",
            "country": "US", "expected_amount": "0.00", "amount": "10.00"}
    result = run_har_context(StubClient(), context, spec, billing={"country": "US"})
    assert result["state"] == "pending"
    assert context["amount_minor"] == 1
    assert not context.get("confirmation_token")


def test_failure_before_quote_does_not_replace_existing_amount_with_zero(monkeypatch):
    from decimal import Decimal
    from gss_contracts.errors import DomainError, ErrorCode
    def failure(self):
        raise DomainError(ErrorCode.INVALID_SESSION, "fixture session failure")
    monkeypatch.setattr(PlusHarProtocol, "pay", failure)
    context = {"amount_minor": 1234, "amount": Decimal("12.34"), "quoted": True}
    spec = {"checkout_id": CHECKOUT_ID, "publishable_key": "pk_fixture", "currency": "USD",
            "country": "US", "amount": "12.34"}
    result = run_har_context(StubClient(), context, spec, billing={"country": "US"})
    assert result["state"] != "paid"
    assert context["amount_minor"] == 1234
    assert context["amount"] == Decimal("12.34")


def _clock_only_engine(context, *, read_only=False):
    """Construct without a live Session, transport, or verification service."""
    return PlusHarProtocol(
        client=SimpleNamespace(), session="", checkout_id=CHECKOUT_ID,
        publishable_key="pk_fixture", card={"number": "4242424242424242", "cvc": "123",
                                             "exp_month": "11", "exp_year": "28"},
        billing={"name": "Fixture", "line1": "1 Fixture St", "city": "Portland",
                 "state": "OR", "postal_code": "97211", "country": "US"},
        currency="USD", telemetry="off", read_only=read_only,
        device=DeviceProfile.random(country="US", seed="clock-fixture"),
        operation_context=context,
    )


def test_quote_continuation_reuses_first_protocol_time_origin(monkeypatch):
    import gss_core.plus_har_protocol as module
    clock = {"value": 1000.0}
    monkeypatch.setattr(module.time, "time", lambda: clock["value"])
    context = {}
    first = _clock_only_engine(context)
    assert first.t0 == context["har_started_at"] == 1000.0
    first.amount_minor = 2000
    first.amount_verified = True
    first._checkpoint()
    clock["value"] = 1030.0
    resumed = _clock_only_engine(context)
    monkeypatch.setattr(resumed, "_radar_token", lambda: "")
    form = resumed._confirmation_token_form()
    assert resumed.t0 == context["har_started_at"] == 1000.0
    assert form["payment_method_data[time_on_page]"] == "30000"
    assert "payment_method_data[radar_options][hcaptcha_token]" not in form
    # Re-entering the same form without elapsed time must not add jitter.
    assert resumed._confirmation_token_form()["payment_method_data[time_on_page]"] == "30000"
    assert first.runtime is not resumed.runtime


def test_independent_order_gets_an_independent_time_origin(monkeypatch):
    import gss_core.plus_har_protocol as module
    monkeypatch.setattr(module.time, "time", lambda: 1000.0)
    original_context = {}
    _clock_only_engine(original_context)
    monkeypatch.setattr(module.time, "time", lambda: 1010.0)
    separate_context = {}
    separate = _clock_only_engine(separate_context)
    assert original_context["har_started_at"] == 1000.0
    assert separate.t0 == separate_context["har_started_at"] == 1010.0


@pytest.mark.parametrize("saved", [None, True, False, "1000", -1, 0, float("nan"), float("inf"),
                                    1010.0, 10**400, -(10**400)])
def test_invalid_or_future_time_origin_is_repaired_once(monkeypatch, saved):
    import gss_core.plus_har_protocol as module
    monkeypatch.setattr(module.time, "time", lambda: 1000.0)
    context = {"har_started_at": saved}
    engine = _clock_only_engine(context)
    assert engine.t0 == context["har_started_at"] == 1000.0
    monkeypatch.setattr(module.time, "time", lambda: 1001.0)
    assert _clock_only_engine(context).t0 == 1000.0


def test_read_only_request_does_not_initialize_a_saved_time_origin(monkeypatch):
    import gss_core.plus_har_protocol as module
    monkeypatch.setattr(module.time, "time", lambda: 1000.0)
    context = {}
    engine = _clock_only_engine(context, read_only=True)
    assert engine.t0 == 1000.0
    assert "har_started_at" not in context
    saved_context = {"har_started_at": 900.0}
    assert _clock_only_engine(saved_context, read_only=True).t0 == 900.0
    assert saved_context["har_started_at"] == 900.0


@pytest.mark.parametrize("saved", ["not-a-time", float("nan"), 1010.0])
def test_read_only_invalid_origin_is_preserved_until_writable_attempt(monkeypatch, saved):
    import gss_core.plus_har_protocol as module
    monkeypatch.setattr(module.time, "time", lambda: 1000.0)
    context = {"har_started_at": saved}
    inspected = _clock_only_engine(context, read_only=True)
    assert inspected.t0 == 1000.0
    assert context["har_started_at"] is saved
    writable = _clock_only_engine(context)
    assert writable.t0 == context["har_started_at"] == 1000.0


def test_clock_rollback_never_sends_negative_elapsed_time(monkeypatch):
    import gss_core.plus_har_protocol as module
    monkeypatch.setattr(module.time, "time", lambda: 1000.0)
    engine = _clock_only_engine({})
    monkeypatch.setattr(engine, "_radar_token", lambda: "")
    monkeypatch.setattr(module.time, "time", lambda: 999.0)
    assert engine._confirmation_token_form()["payment_method_data[time_on_page]"] == "0"


def test_latest_capture_field_is_preserved_with_real_current_token_source(monkeypatch):
    engine = _clock_only_engine({})
    engine.telemetry = FakeTelemetry(SimpleNamespace(hcaptcha_token=""))
    calls = []
    monkeypatch.setattr(engine, "_radar_token", lambda: calls.append(True) or "P1_fixture_current")
    form = engine._confirmation_token_form()
    assert calls == [True]
    assert form["payment_method_data[radar_options][hcaptcha_token]"] == "P1_fixture_current"
    assert engine.telemetry.ctx.hcaptcha_token == "P1_fixture_current"
