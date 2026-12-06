"""Team specialization of the existing HAR engine, with fail-closed binding.

Financial requests reuse PlusHarProtocol's token/confirm producers and dispatch
markers. Team provisioning follows the captured success return, once on an
explicit payment call. Status reads never invoke that loader or a confirmation.
"""
from __future__ import annotations

import logging

import os
import time
from copy import deepcopy
from typing import Any
from urllib.parse import parse_qs, urlsplit

logger = logging.getLogger("gss.team_har")

from gss_core.chatgpt import TEAM_SESSION_HEADERS, _json, payment_intent_from_confirm
from gss_core.har_telemetry import PHASE_CONFIRM, PHASE_ELEMENTS, PHASE_TAXES, PHASE_TAX_ID, PHASE_TOKEN
from gss_core.plus_har_protocol import PlusHarProtocol, har_recovery_stage
from gss_core.stripe_protocol import PaymentOutcome
from gss_core.team_checkout import (
    active_workspace, invalid, team_terms, validate_checkout, verify_return, workspace_from_return,
)


def bind_team_spec(context: dict, spec: dict) -> dict:
    """Freeze the order identity before any network call, including status reads."""
    if spec.get("plan") != "team":
        raise invalid("Team 原订单计划发生变化")
    terms = team_terms(spec.get("team_terms"))
    supplied = spec.get("team_context")
    if not isinstance(supplied, dict):
        raise invalid("Team 缺少建单证据")
    binding = deepcopy(supplied)
    if binding.get("terms") != terms:
        raise invalid("Team 付款条款与建单条款不一致")
    for key in ("checkout_id", "account_id"):
        if not spec.get(key) or binding.get(key) != spec[key]:
            raise invalid("Team 付款身份与建单证据不一致")
    if not str(spec["checkout_id"]).startswith("oaics_"):
        raise invalid("Team capture 付款契约需要已验证的 oaics_ custom 会话")
    currency = str(spec.get("currency") or "").upper()
    if not currency or str(spec.get("expected_currency") or currency).upper() != currency:
        raise invalid("Team 用户确认币种与订单不一致")
    quote = binding.get("quote")
    if not isinstance(quote, dict) or str(quote.get("currency") or "").upper() != currency:
        raise invalid("Team 建单报价币种未核实")
    identity = {"plan": "team", "checkout_id": spec["checkout_id"], "account_id": spec["account_id"],
                "publishable_key": spec.get("publishable_key"), "processor": spec.get("processor"),
                "currency": currency, "team_terms": terms}
    for key, value in identity.items():
        if key in context and context[key] != value:
            raise invalid("Team 原订单身份或条款发生变化")
    previous = context.get("team_context")
    if previous is not None:
        if not isinstance(previous, dict) or any(previous.get(k) != binding.get(k) for k in (
                "checkout_id", "account_id", "existing_account_ids", "workspace_id", "terms")):
            raise invalid("Team 原工作区绑定发生变化")
        binding = previous
    before = binding.get("existing_account_ids")
    if (not isinstance(before, list) or not all(isinstance(v, str) and v for v in before)
            or spec["account_id"] not in before or not binding.get("workspace_id")
            or binding["workspace_id"] in before):
        raise invalid("Team 新工作区的建单前证据缺失或冲突")
    url = urlsplit(str(spec.get("checkout_url") or ""))
    if (url.scheme != "https" or url.netloc != "chatgpt.com"
            or url.path != f"/checkout/{spec.get('processor')}/{spec['checkout_id']}"):
        raise invalid("Team 结账页面与本单身份不匹配")
    context.update(identity)
    context["team_context"] = binding
    context["team_workspace_id"] = binding["workspace_id"]
    context.setdefault("team_subscription_active", False)
    return binding


class TeamHarProtocol(PlusHarProtocol):
    """One Team purchase; the buyer account never substitutes for its workspace."""

    def _time_on_page_ms(self) -> int:
        """Team pays like a human tab: wait for a realistic dwell before the token.

        The manual capture submitted at 141 s; a few seconds is a headless tell.
        The floor is configurable because it lengthens every payment.
        """
        floor = float(os.environ.get("GSS_TEAM_MIN_DWELL_SECONDS", "45"))
        while True:
            elapsed = time.time() - self.t0
            if elapsed >= floor:
                return int(elapsed * 1000)
            time.sleep(min(1.0, floor - elapsed))

    def _app(self, method: str, route: str, **kwargs: Any) -> Any:
        # The Codex browser profile is what makes upstream report a one-seat
        # floor on this checkout, so every checkout call must keep carrying it.
        # The Codex profile only negotiates the seat floor (create/read/update).
        # Payment steps must look like the normal browser the capture used,
        # otherwise the merchant rejects the confirmation as a non-browser client.
        seat_routes = ("/backend-api/payments/checkout/update",
                       "/backend-api/payments/checkout/openai_llc/")
        if route == "/backend-api/payments/checkout" or route.startswith(seat_routes):
            headers = dict(kwargs.pop("extra_headers", None) or {})
            headers.update(TEAM_SESSION_HEADERS)
            kwargs["extra_headers"] = headers
        return super()._app(method, route, **kwargs)

    def __init__(self, *, team_terms: dict, team_context: dict, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.team_terms = deepcopy(team_terms)
        self.team_context = team_context
        self.workspace_id = str(team_context.get("workspace_id") or "")
        self.customer_id = str(self._operations.get("customer_id") or "")

    def _checkpoint(self) -> None:
        super()._checkpoint()
        self._operations.update(team_context=self.team_context, team_workspace_id=self.workspace_id)
        if self.amount_verified:
            quote = {"amount_minor": self.amount_minor, "currency": self.currency,
                     "seat_quantity": self.team_terms["seat_quantity"],
                     "price_interval": self.team_terms["price_interval"]}
            self._operations["team_verified_quote"] = quote
            self.team_context["quote"] = dict(quote)

    def _validate_page(self, payload: Any) -> dict:
        quote = validate_checkout(payload, checkout_id=self.checkout_id,
            publishable_key=self.publishable_key, processor=self.processor,
            account_id=self.expected_account, currency=self.currency,
            terms=self.team_terms, binding=self.team_context,
            billing_country=str(self._operations.get("team_tax_country") or self.country))
        self._operations["team_workspace_id"] = quote["workspace_id"]
        return quote

    def _read_checkout(self) -> dict:
        route = f"/backend-api/payments/checkout/{self.processor}/{self.checkout_id}"
        response = self._app("GET", route, params={"supports_business_seat_offer": "true"})
        if int(getattr(response, "status_code", 0) or 0) >= 400:
            raise invalid("Team 原结账读取失败")
        payload = _json(response)
        self._validate_page(payload)
        secret = str(payload.get("customer_session_client_secret") or "")
        # This short-lived secret can rotate on the same verified checkout;
        # Elements/Intent customer identity is checked independently.
        self.cuss_secret = secret or self.cuss_secret
        self.confirm_return_url = str(payload["confirm_return_url"])
        self.raw["checkout"] = payload
        page_intent, page_secret, _ = payment_intent_from_confirm(payload)
        if page_intent:
            if self.intent_id and self.intent_id != page_intent:
                raise invalid("Team 结账关联了不同的 Intent")
            if not self.intent_id and self._operations.get("app_confirmation_started"):
                if not page_secret.startswith(page_intent + "_secret_"):
                    raise invalid("Team 原结账 Intent 凭据未核实")
                self.intent_id, self.intent_secret = page_intent, page_secret
                self._operations["team_intent_bound"] = page_intent
                self._checkpoint()
        return payload

    def _taxes(self) -> None:
        # Reuse the captured body, but validate the entire response before it
        # replaces an order's amount, key or customer session.
        previous_key, previous_amount, previous_verified = self.publishable_key, self.amount_minor, self.amount_verified
        self._operations["team_tax_country"] = self.country
        try:
            super()._taxes()
            if self.publishable_key != previous_key:
                raise invalid("Team 税费响应改变了商户公钥")
            self._validate_page(self.raw.get("taxes", {}).get("checkout_session"))
        except Exception:
            self.publishable_key, self.amount_minor, self.amount_verified = previous_key, previous_amount, previous_verified
            raise
        self._checkpoint()

    def _update_tax_id(self) -> None:
        response = self._app("POST", "/backend-api/payments/checkout/update_tax_id",
            json_body={"checkout_session_id": self.checkout_id, "tax_id_info": None})
        if int(getattr(response, "status_code", 0) or 0) >= 400:
            raise invalid("Team 税号更新未完成")
        payload = _json(response)
        quote = self._validate_page(payload.get("checkout_session"))
        self.amount_minor = quote["amount_minor"]
        self._checkpoint()

    def _quote_guard(self) -> PaymentOutcome | None:
        if self.expected_amount_minor is not None and self.amount_minor == self.expected_amount_minor:
            return None
        self.stage = "payment" if self._operations.get("app_confirmation_started") else "checkout"
        self._checkpoint()
        return PaymentOutcome(state="pending", message="Team 报价已更新，请确认当前应付金额后再提交付款", raw=self.raw)

    def _same_payment_quote(self, page: dict) -> None:
        quote = self._validate_page(page)
        if not self.amount_verified or quote["amount_minor"] != self.amount_minor:
            raise invalid("Team 原付款报价与当前结账不一致")

    def _elements_session(self) -> None:
        # The customer session secret expires within minutes; refresh it from the
        # checkout right before Elements or Stripe answers "session has expired".
        try:
            fresh = str(self._read_checkout().get("customer_session_client_secret") or "")
            if fresh:
                self.cuss_secret = fresh
                self._operations["cuss_secret"] = fresh
        except Exception:  # noqa: BLE001
            logger.info("team_cuss_refresh_failed")
        previous = self.customer_id
        recorded = str(self.team_context.get("customer_id") or "")
        if recorded:
            # The creation flow already opened an Elements session; reuse its customer
            # instead of demanding a match from a second, independent session.
            self.customer_id = recorded
            self._operations["team_customer_pinned"] = 1
        if recorded:
            self._elements_customer_secret = str(self.team_context.get("customer_session_secret") or "")
        super()._elements_session()
        if not recorded and previous and self.customer_id and previous != self.customer_id:
            raise invalid("Team Elements 返回不同的 Customer")
        if not self.customer_id:
            raise invalid("Team Elements 缺少付款 Customer")
        self._operations["customer_id"] = self.customer_id

    def _app_confirm(self) -> dict:
        self._same_payment_quote(self._read_checkout())
        payload = super()._app_confirm()
        if payload.get("status") != "success":
            return payload
        expected_type = "payment_intent" if self.amount_minor else "setup_intent"
        expected_prefix = "pi_" if self.amount_minor else "seti_"
        # The confirm response is authoritative. Regional checkouts may carry no
        # page-level intent, so adopt the one the merchant just returned instead
        # of discarding a successful confirmation.
        secret = str(payload.get("client_secret") or "")
        if "_secret_" in secret:
            adopted = secret.split("_secret_", 1)[0]
            if not self.intent_secret.startswith(adopted + "_secret_"):
                self.intent_id, self.intent_secret = adopted, secret
        if (not payload.get("confirm_return_url") or payload.get("type") != expected_type
                or not self.intent_id.startswith(expected_prefix)
                or not self.intent_secret.startswith(self.intent_id + "_secret_")):
            raise invalid("Team 商户确认未返回匹配的 Intent")
        workspace = workspace_from_return(self.confirm_return_url, checkout_id=self.checkout_id,
            processor=self.processor, account_id=self.expected_account,
            existing_account_ids=self.team_context["existing_account_ids"])
        if workspace != self.workspace_id:
            raise invalid("Team 商户确认改变了本单新工作区")
        self._operations["team_intent_bound"] = self.intent_id
        self._checkpoint()
        return payload

    def _return_url(self) -> str:
        # #977 adds the allocated account_id to /checkout/verify, retaining the
        # app's /payments/success-team URL separately for provisioning.
        workspace = workspace_from_return(self.confirm_return_url, checkout_id=self.checkout_id,
            processor=self.processor, account_id=self.expected_account,
            existing_account_ids=self.team_context["existing_account_ids"])
        if workspace != self.workspace_id:
            raise invalid("Team Intent 返回地址改变了工作区")
        return verify_return(self.checkout_id, self.processor, workspace)

    def _validated_intent(self, payload: Any = None) -> dict:
        if (not self.intent_id or self._operations.get("team_intent_bound") != self.intent_id
                or not self.intent_secret.startswith(self.intent_id + "_secret_")):
            raise invalid("Team 原 Intent 与本单确认的关联尚未核实")
        if payload is None:
            payload = self.client.retrieve_stripe_intent(intent_id=self.intent_id,
                client_secret=self.intent_secret, publishable_key=self.publishable_key)
        if not isinstance(payload, dict) or payload.get("id") != self.intent_id:
            raise invalid("Team 返回的付款 Intent 不匹配")
        if payload.get("client_secret") and payload["client_secret"] != self.intent_secret:
            raise invalid("Team Intent 凭据发生变化")
        if self.intent_id.startswith("pi_"):
            amount = payload.get("amount")
            if (isinstance(amount, bool) or not isinstance(amount, int) or amount != self.amount_minor
                    or str(payload.get("currency") or "").upper() != self.currency):
                raise invalid("Team Intent 金额或币种与已确认报价不一致")
        elif not self.intent_id.startswith("seti_") or self.amount_minor != 0:
            raise invalid("Team Intent 类型与付款金额不匹配")
        customer = payload.get("customer")
        customer = customer.get("id") if isinstance(customer, dict) else customer
        if customer and self.customer_id and customer != self.customer_id:
            raise invalid("Team Intent 付款 Customer 不匹配")
        method = payload.get("payment_method")
        method = method.get("id") if isinstance(method, dict) else method
        expected_method = self._operations.get("payment_method_id") or self.raw.get("payment_method_id")
        if expected_method and method and method != expected_method:
            raise invalid("Team Intent 支付方式不匹配")
        self.raw["intent"] = payload
        if payload.get("status"):
            self._operations["har_intent_status"] = payload["status"]
        return payload

    def _can_confirm_original_intent(self, intent: dict) -> bool:
        """Only a tracked, unsent confirmation may consume this order's token."""
        started = self._operations.get("stripe_confirmation_started")
        if (intent.get("status") not in {"requires_confirmation", "requires_payment_method"}
                or self._operations.get("har_write_tracking") != 1
                or self._operations.get("token_started") is not True
                or self._operations.get("app_confirmation_started") is not True
                or (started is not None and started is not False)
                or not self.ctoken.startswith("ctoken_")
                or self._operations.get("confirmation_token") != self.ctoken
                or not self.amount_verified or self.expected_amount_minor != self.amount_minor):
            return False
        if any(intent.get(key) not in (None, {}) for key in ("error", "last_payment_error", "last_setup_error")):
            return False
        if intent.get("status") == "requires_payment_method":
            # No error alone does not establish freshness: a bound method or a
            # previous charge/setup attempt also rules out this first-confirm path.
            return all(intent.get(key) is None for key in ("payment_method", "latest_charge", "latest_attempt"))
        return True

    def _intent_confirm(self) -> dict:
        self._same_payment_quote(self._read_checkout())
        if self._quote_guard() is not None:
            raise invalid("Team 报价等待当前金额确认")
        intent = self._validated_intent()
        if self.read_only or not self._can_confirm_original_intent(intent):
            return intent
        payload = super()._intent_confirm()
        if payload.get("id"):
            self._validated_intent(payload)
        else:
            error = payload.get("error")
            nested = error.get("payment_intent") if isinstance(error, dict) else None
            if isinstance(nested, dict):
                self._validated_intent(nested)
        return payload

    def _subscription_active(self) -> bool:
        self._operations["team_subscription_active"] = False
        try:
            payload = self.client.team_accounts_payload()
        except Exception:
            return False
        active = active_workspace(payload, workspace_id=self.workspace_id, terms=self.team_terms)
        self._operations["team_subscription_active"] = active
        return active

    def _complete_workspace_once(self) -> None:
        # The captured Team success loader provisions the workspace. This is an
        # explicit payment continuation, not a status read or a financial retry.
        if self.read_only or not self._begin_write("team_completion_started"):
            return
        self._return_url()  # verify the separately retained success URL again
        parts = urlsplit(self.confirm_return_url)
        params = {k: values[0] for k, values in parse_qs(parts.query).items()}
        # Both captures use this data loader (new #476 / old #986). The
        # authenticated-layout loader only preloads UI and never completes it.
        params["_routes"] = "business-checkout-success.route"
        self._app("GET", parts.path + ".data", params=params)

    def _team_status(self) -> PaymentOutcome:
        self._operations["team_subscription_active"] = False
        self.stage = har_recovery_stage(self._operations)
        page = self._read_checkout()
        self._same_payment_quote(page)
        if not self.intent_id:
            if self._operations.get("app_confirmation_started"):
                return PaymentOutcome(state="unknown", message="Team 原商户确认结果待核实，保留原结账", raw=self.raw)
            prepared = (bool(self.ctoken) and self._operations.get("token_started") is True
                and self._operations.get("har_write_tracking") == 1
                and self.expected_amount_minor == self.amount_minor)
            return PaymentOutcome(state="pending", resume_allowed=prepared,
                message="Team 原结账尚未提交付款", raw=self.raw)
        self.stage = "payment"
        intent = self._validated_intent()
        status = str(intent.get("status") or "")
        if status == "succeeded":
            self._complete_workspace_once()
            if not self.read_only:
                page = self._read_checkout()
                self._same_payment_quote(page)
            paid = page.get("status") == "complete" and (
                page.get("payment_status") == "paid" or
                (page.get("payment_status") == "no_payment_required" and self.amount_minor == 0))
            if paid and self._subscription_active():
                return PaymentOutcome(state="paid", intent_status=status, message="本单新 Team 工作区已生效", raw=self.raw)
            return PaymentOutcome(state="pending", intent_status=status,
                resume_allowed=not bool(self._operations.get("team_completion_started")),
                message="Team 付款已确认，等待本单结账和新工作区生效", raw=self.raw)
        if status in {"requires_confirmation", "requires_payment_method"} and not any(
                intent.get(key) for key in ("error", "last_payment_error", "last_setup_error")):
            allowed = self._can_confirm_original_intent(intent)
            # An unbound new Intent still needs its original confirmation token.
            # Missing dispatch evidence is unknown, not proof of a bank decline.
            state = "pending" if allowed or status == "requires_confirmation" else "unknown"
            return PaymentOutcome(state=state, intent_status=status, resume_allowed=allowed,
                message="Team 原 Intent 等待首次确认" if allowed else "Team 原 Intent 确认结果待核实", raw=self.raw)
        if status in {"processing", "requires_capture"}:
            return PaymentOutcome(state="pending", intent_status=status, message="Team 原付款正在处理中", raw=self.raw)
        if status == "requires_action":
            return PaymentOutcome(state="challenge_required", intent_status=status,
                message="Team 原付款需要完成验证", raw=self.raw)
        if status in {"requires_confirmation", "requires_payment_method", "canceled", "cancelled"}:
            from gss_core.saved_card_protocol import _stripe_error
            error = _stripe_error(intent)
            return PaymentOutcome(state="card_declined", intent_status=status, code=error.get("code"),
                decline_code=error.get("decline_code"), message=error.get("message") or "Team 原付款未完成", raw=self.raw)
        return PaymentOutcome(state="unknown", intent_status=status or None, message="Team 原 Intent 状态待核实", raw=self.raw)

    def _settle(self) -> PaymentOutcome:
        return self._team_status()

    def _read_only_settle(self) -> PaymentOutcome:
        return self._team_status()

    def _pay(self) -> PaymentOutcome:
        if not self.checkout_id.startswith("oaics_"):
            raise invalid("Team 缺少已验证的内部 custom 会话")
        self._prepare()
        page = self._read_checkout()
        recovering = har_recovery_stage(self._operations) == "payment" or bool(self.intent_id)
        quote = self._validate_page(page)
        if recovering:
            self._same_payment_quote(page)
        else:
            self.amount_minor, self.amount_verified = quote["amount_minor"], True
            self._checkpoint()
        if self.read_only:
            return self._team_status()
        if recovering or page.get("status") == "complete":
            recovered = self._team_status()
            if recovered.resume_allowed and recovered.intent_status in {"requires_confirmation", "requires_payment_method"}:
                self._sentinel("checkout_session_approval")
                self._intent_confirm()
                return self._team_status()
            return recovered
        if page.get("status") != "open" or page.get("payment_status") != "unpaid":
            return PaymentOutcome(state="request_rejected", message="Team 原结账不处于可付款状态")
        if self._operations.get("token_started") and not self.ctoken:
            self.stage = "setup"
            return PaymentOutcome(state="unknown", message="Team 原支付方式准备结果待核实")
        stopped = self._quote_guard()
        if stopped:
            return stopped
        self._prelude()
        self._sentinel("chatgpt_checkout")
        self._elements_session()
        self._flush(PHASE_ELEMENTS)
        self._taxes()
        self._flush(PHASE_TAXES)
        stopped = self._quote_guard()
        if stopped:
            return stopped
        self._elements_session()
        self._update_tax_id()
        self._flush(PHASE_TAX_ID)
        # Read again before transmitting the card: bind the latest quote/terms.
        current = self._validate_page(self._read_checkout())
        self.amount_minor = current["amount_minor"]
        self._checkpoint()
        stopped = self._quote_guard()
        if stopped:
            return stopped
        self.stage = "setup"
        self._confirmation_token()  # inherited _radar_token uses the independent solver
        self._flush(PHASE_TOKEN)
        self._sentinel("checkout_session_approval")
        confirmed = self._app_confirm()
        if confirmed.get("status") != "success":
            return PaymentOutcome(state="request_rejected", message="Team 商户未接受本次结账确认", raw=self.raw)
        self._intent_confirm()
        self._flush(PHASE_CONFIRM)
        return self._team_status()
