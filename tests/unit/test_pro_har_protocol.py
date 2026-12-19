"""Pro 三档（$100/$200/$500）在 HAR 引擎里的契约（2026-12-18 chatgptpromax 抓包）。

抓包对账要点：
- create body `plan_name: "chatgptpromax"`，`confirm_return_url` 带 `plan_type=promax`
- 同一条 oaics_ 收银台：taxes(US 免税州) → elements → update_tax_id → CToken → confirm → Intent
- Intent confirm 返回 `requires_action` + `next_action.type=use_stripe_sdk`
- `POST /v1/3ds2/authenticate`（browser 指纹 + frontend_execution）后回读 Intent
"""
from __future__ import annotations

import base64
import json
from urllib.parse import parse_qs

import pytest

from gss_contracts.errors import DomainError
from gss_core.plus_har_protocol import PLUS_FAMILY
from test_plus_har_protocol import FakeResponse, FakeStripe, Harness, build_harness

PRO_PLAN_TYPES = {"pro_lite": "prolite", "pro": "pro", "pro_max": "promax"}
SUBSCRIPTION_PLANS = {"pro_lite": "chatgptprolite", "pro": "chatgptproplan", "pro_max": "promax"}

CONFIRM_ACTION = {
    "id": "pi_fixture", "object": "payment_intent", "status": "requires_action",
    "amount": 1363, "currency": "jpy", "customer": "cus_fixture",
    "payment_method": "pm_fixture", "next_action": None,
}

SDK_ACTION = {
    "type": "use_stripe_sdk",
    "use_stripe_sdk": {
        "type": "stripe_3ds2_fingerprint",
        "server_transaction_id": "3a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
        "three_d_secure_2_source": "payatt_fixture_source",
        "directory_server_name": "mastercard",
        "three_ds_method_url": "https://methodurl.fixture.invalid/3ds",
    },
}


class ProStripe(FakeStripe):
    """FakeStripe that can answer the 3DS step and a requires_action confirm."""

    def __init__(self, app=None):
        super().__init__(app)
        self.confirm_payload = None
        self.three_ds_payload = {"state": "succeeded",
                                 "ares": {"transStatus": "Y", "acsChallengeMandated": "N", "acsURL": None}}
        self.three_ds_forms = []
        self.fail_3ds = False

    def post(self, url, **kwargs):
        route = url.split("stripe.com", 1)[-1]
        if route == "/v1/3ds2/authenticate":
            self.calls.append(("POST", route))
            self.three_ds_forms.append(parse_qs(kwargs.get("content") or ""))
            if self.fail_3ds:
                raise TimeoutError("fixture 3ds response lost")
            return FakeResponse(self.three_ds_payload)
        if self.confirm_payload is not None and route.endswith("/confirm"):
            self.calls.append(("POST", route))
            form = parse_qs(kwargs.get("content") or "")
            self.forms[(route, len(self.calls))] = form
            return FakeResponse(self.confirm_payload)
        return super().post(url, **kwargs)


class ProHarness(Harness):
    """Plus harness with a Pro plan, its plan_type URL and subscription answer."""

    def __init__(self, *, plan="pro_max", plan_type="promax", subscription_plan="promax",
                 retrieved=None, payment_methods=None, **kwargs):
        self.plan_type = plan_type
        self.subscription_plan = subscription_plan
        self.retrieved = retrieved
        self.payment_methods = payment_methods
        super().__init__(**kwargs)

    def _prepare(self):
        super()._prepare()
        self._retrieve_calls = 0

        def retrieve(**kwargs):
            self._retrieve_calls += 1
            if self._retrieve_calls == 1:  # before the Intent confirm POST
                return {"id": "pi_fixture", "object": "payment_intent", "status": "requires_confirmation",
                        "amount": 1363, "currency": "jpy", "customer": "cus_fixture"}
            if self.retrieved is not None:  # after the 3DS authenticate step
                return self.retrieved
            return {"id": "pi_fixture", "object": "payment_intent", "status": "succeeded",
                    "amount": 1363, "currency": "jpy", "customer": "cus_fixture"}

        self.client.retrieve_stripe_intent = retrieve
        self.client.subscription_payload = lambda: {
            "plan_type": self.subscription_plan, "is_active": True,
            "entitlement": {"has_active_subscription": True}}

    def _app(self, method, route, **kwargs):
        response = super()._app(method, route, **kwargs)
        payload = getattr(response, "_payload", None)
        if isinstance(payload, dict) and isinstance(payload.get("confirm_return_url"), str):
            payload["confirm_return_url"] = payload["confirm_return_url"].replace(
                "plan_type=plus", f"plan_type={self.plan_type}")
        if isinstance(payload, dict) and self.payment_methods is not None:
            payload["payment_method_types"] = list(self.payment_methods)
        return response


def pro_harness(plan="pro_max", **kwargs):
    engine = build_harness(plan=plan, **kwargs)
    engine.__class__ = ProHarness
    engine.plan_type = PRO_PLAN_TYPES[plan]
    engine.subscription_plan = SUBSCRIPTION_PLANS[plan]
    engine.retrieved = None
    engine.payment_methods = None
    stripe = ProStripe(engine.app)
    engine.stripe = stripe
    return engine


def elements_params(engine):
    """Capture the Elements query built for this order."""
    seen = []
    original = engine.stripe.get

    def get(url, **kwargs):
        if url.split("stripe.com", 1)[-1].startswith("/v1/elements/sessions"):
            seen.append(kwargs.get("params") or {})
        return original(url, **kwargs)
    engine.stripe.get = get
    return seen


def test_pro_tiers_are_the_plus_family():
    assert PLUS_FAMILY == frozenset({"plus", "pro_lite", "pro", "pro_max"})


@pytest.mark.parametrize("plan", ["pro_lite", "pro", "pro_max"])
def test_pro_tier_completes_the_validated_contract(plan):
    engine = pro_harness(plan)
    result = engine.pay()
    assert result.state == "paid" and result.intent_status == "succeeded"

    confirm_forms = [values for (route, _), values in engine.stripe.forms.items()
                     if route == "/v1/payment_intents/pi_fixture/confirm"]
    assert confirm_forms and f"plan_type={PRO_PLAN_TYPES[plan]}" in confirm_forms[0]["return_url"][0]
    # Family validation ran: taxes quote, CToken binding and confirm quote were checked.
    assert engine._operations["plus_token_binding"]["plan"] == plan
    assert engine._operations["plus_intent_bound"] == "pi_fixture"


def test_pro_rejects_another_tier_plan_type():
    engine = pro_harness("pro_max")
    engine.plan_type = "prolite"
    with pytest.raises(DomainError) as caught:
        engine.pay()
    assert "返回地址" in str(caught.value)


def test_pro_elements_follow_the_checkout_payment_method_types():
    engine = pro_harness("pro_max")
    engine.payment_methods = ["link", "card", "paypal"]
    seen = elements_params(engine)
    assert engine.pay().state == "paid"
    assert seen, "Elements was never called"
    params = seen[0]
    assert [params[f"deferred_intent[payment_method_types][{index}]"] for index in range(3)] == [
        "link", "card", "paypal"]


def test_pro_three_ds_frictionless_then_bank_decline():
    engine = pro_harness("pro_max")
    engine.stripe.confirm_payload = {**CONFIRM_ACTION, "next_action": dict(SDK_ACTION)}
    engine.retrieved = {"id": "pi_fixture", "object": "payment_intent", "status": "requires_payment_method",
                        "amount": 1363, "currency": "jpy", "customer": "cus_fixture",
                        "payment_method": None,
                        "last_payment_error": {"code": "card_declined",
                                               "decline_code": "card_velocity_exceeded",
                                               "message": "Fixture limit exceeded",
                                               "payment_method": "pm_fixture"}}

    result = engine.pay()
    assert (result.state, result.code, result.decline_code) == (
        "card_declined", "card_declined", "card_velocity_exceeded")
    assert result.intent_status == "requires_payment_method"
    assert len(engine.stripe.three_ds_forms) == 1
    assert engine._operations["stripe_3ds_started"] is True
    assert engine._operations["stripe_3ds_result"]["challenge_mandated"] == "N"

    # A second attempt never re-sends the 3DS authenticate; the marker holds.
    assert engine._three_ds() is None
    assert len(engine.stripe.three_ds_forms) == 1


def test_pro_three_ds_form_matches_capture_shape():
    engine = pro_harness("pro_max")
    engine.stripe.confirm_payload = {**CONFIRM_ACTION, "next_action": dict(SDK_ACTION)}
    engine.retrieved = {"id": "pi_fixture", "object": "payment_intent", "status": "requires_payment_method",
                        "amount": 1363, "currency": "jpy", "customer": "cus_fixture",
                        "last_payment_error": {"code": "card_declined", "decline_code": "card_velocity_exceeded",
                                               "message": "Fixture limit exceeded",
                                               "payment_method": "pm_fixture"}}
    engine.pay()

    form = engine.stripe.three_ds_forms[0]
    assert form["source"] == ["payatt_fixture_source"]
    assert form["one_click_authn_device_support[hosted]"] == ["false"]
    assert form["one_click_authn_device_support[same_origin_frame]"] == ["false"]
    for key in ("spc_eligible", "webauthn_eligible", "publickey_credentials_get_allowed"):
        assert form[f"one_click_authn_device_support[{key}]"] == ["true"]
    assert form["key"] == [engine.publishable_key]

    browser = json.loads(form["browser"][0])
    assert browser["fingerprintAttempted"] is True
    assert json.loads(base64.b64decode(browser["fingerprintData"])) == {
        "threeDSServerTransID": "3a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"}
    assert browser["threeDSCompInd"] == "Y"
    assert browser["browserJavaEnabled"] is False and browser["browserJavascriptEnabled"] is True
    assert browser["browserLanguage"] == engine.device.locale
    assert browser["browserScreenWidth"] == str(engine.device.screen_w)
    assert browser["browserScreenHeight"] == str(engine.device.screen_h)
    assert browser["browserTZ"] == str(-engine.device.timezone_offset_min)
    assert browser["browserUserAgent"] == engine.device.ua
    assert browser["browserColorDepth"] == str(engine.device.color_depth)

    execution = json.loads(base64.b64decode(form["frontend_execution"][0]))
    assert execution["fingerprintOutcome"] == "captured"
    assert execution["fingerprintTimeout"] == 10
    assert execution["fingerprintCompletedAt"] >= execution["fingerprintStartedAt"]


def test_pro_three_ds_challenge_exposes_the_acs_url():
    engine = pro_harness("pro_max")
    engine.stripe.confirm_payload = {**CONFIRM_ACTION, "next_action": dict(SDK_ACTION)}
    engine.stripe.three_ds_payload = {"state": "succeeded",
        "ares": {"transStatus": "C", "acsChallengeMandated": "Y",
                 "acsURL": "https://acs.fixture.invalid/challenge"}}

    result = engine.pay()
    assert result.state == "challenge_required"
    assert result.intent_status == "requires_action"
    assert result.next_action == {"type": "three_ds_challenge",
                                  "url": "https://acs.fixture.invalid/challenge"}


def test_lost_three_ds_response_is_not_resent():
    engine = pro_harness("pro_max")
    engine.stripe.confirm_payload = {**CONFIRM_ACTION, "next_action": dict(SDK_ACTION)}
    engine.stripe.fail_3ds = True

    # The POST is marked before it leaves; a lost response leaves the outcome
    # unverified and the same order never sends the 3DS fingerprint twice.
    result = engine.pay()
    assert result.state == "challenge_required"
    assert len(engine.stripe.three_ds_forms) == 1
    assert engine._operations["stripe_3ds_started"] is True
    assert engine._three_ds() is None
    assert len(engine.stripe.three_ds_forms) == 1
