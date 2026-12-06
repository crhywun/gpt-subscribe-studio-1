"""TeamDriver 的真实实现：把状态机的 8 个阶段映射到 ChatGPT 客户端调用。

只在 `GSS_TEAM_FLOW=flow` 时启用；默认仍走旧的同步建单路径，便于随时回退。
"""
from __future__ import annotations

import logging
import os
import uuid
from typing import Any, Dict, List, Optional

from decimal import Decimal

from gss_core.team_checkout import workspace_from_return
from gss_core.team_flow import TeamFlow, build_handlers
from gss_core.chatgpt import (APP_BASE, TEAM_SESSION_HEADERS, ChatGPTClient, CheckoutSession,
                             _checkout_body, _json, _taxes_body, stripe_checkout_id)

PROCESSOR = "openai_llc"
logger = logging.getLogger("gss.team_flow")

#: 灰度开关：GSS_TEAM_FLOW=flow 时 Team 建单走状态机，默认仍走旧路径。
FLOW_ENV = "GSS_TEAM_FLOW"


def team_flow_enabled() -> bool:
    return os.environ.get(FLOW_ENV, "").strip().lower() in {"flow", "1", "true"}


class ChatGPTTeamDriver:
    """One Team checkout, advanced one phase at a time."""

    def __init__(self, client: ChatGPTClient, *, country: str, currency: str,
                 workspace_name: str, price_interval: str = "month",
                 billing: Optional[Dict[str, str]] = None,
                 promo_code: str = "") -> None:
        self.client = client
        self.country = country
        self.currency = currency
        self.workspace_name = workspace_name
        self.price_interval = price_interval
        self.billing = billing or {}
        self.promo_code = promo_code
        self.checkout_id = ""
        self.publishable_key = ""
        self.workspace_id = ""
        self.customer_id = ""
        self.stripe_session_id = ""
        self.customer_session_secret = ""
        self.return_url = ""
        self.workspace_error = ""
        self.existing_account_ids: List[str] = []
        self.page_url = f"{APP_BASE}/"

    # ── helpers ────────────────────────────────────────────────────────────
    def _headers(self, route: str) -> Dict[str, str]:
        return {**self.client._route_headers(route, page_url=self.page_url), **TEAM_SESSION_HEADERS}

    def _post(self, route: str, body: Dict[str, Any]) -> Dict[str, Any]:
        response = self.client.http.post(APP_BASE + route, json=body,
                                         headers=self._headers(route), timeout=self.client.timeout)
        if int(getattr(response, "status_code", 0) or 0) >= 400:
            raise RuntimeError(f"{route} HTTP {response.status_code}")
        return _json(response)

    def _total_minor(self, payload: Dict[str, Any]) -> int:
        node = payload.get("checkout_session") if isinstance(payload.get("checkout_session"), dict) else payload
        total = ((node or {}).get("checkout_state") or {}).get("total") or {}
        value = (total.get("total") or {}).get("minorUnitsAmount")
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    # ── phases ─────────────────────────────────────────────────────────────
    def create(self, seats: int) -> Dict[str, Any]:
        import hashlib
        import time as _t
        self._t0 = _t.time()
        token = str(getattr(self.client, "access_token", "") or "")
        logger.info("flow_session token=%s cookies=%d",
                    hashlib.sha256(token.encode()).hexdigest()[:8],
                    len(getattr(getattr(self.client, "http", None), "cookies", {}) or {}))
        body = _checkout_body(plan="team", country=self.country, currency=self.currency,
                              workspace_name=self.workspace_name, seat_quantity=seats,
                              price_interval=self.price_interval, provisional_seats=seats,
                              promo_code=self.promo_code)
        payload = self._post("/backend-api/payments/checkout", body)
        self.checkout_id = str(payload.get("checkout_session_id") or "")
        self.publishable_key = str(payload.get("publishable_key") or "")
        if not self.checkout_id:
            raise RuntimeError("create 未返回 checkout_session_id")
        self.return_url = str(payload.get("confirm_return_url") or "")
        self.customer_session_secret = str(payload.get("customer_session_client_secret") or "")
        try:
            self.stripe_session_id = stripe_checkout_id(payload, str(payload.get("url") or ""), self.checkout_id)
        except Exception:  # noqa: BLE001
            self.stripe_session_id = ""
        create_total = self._total_minor(payload)
        if create_total:
            self._last_total = create_total
        return {"checkout_id": self.checkout_id, "publishable_key": self.publishable_key,
                "create_total_minor": create_total}

    def read(self) -> Dict[str, Any]:
        route = f"/backend-api/payments/checkout/{PROCESSOR}/{self.checkout_id}"
        response = self.client.http.get(APP_BASE + route, params={"supports_business_seat_offer": "true"},
                                        headers=self._headers(route), timeout=self.client.timeout)
        payload = _json(response)
        self.page_url = f"{APP_BASE}/checkout/{PROCESSOR}/{self.checkout_id}"
        fresh = str(payload.get("customer_session_client_secret") or "")
        if fresh:
            self.customer_session_secret = fresh
        return_url = str(payload.get("confirm_return_url") or self.return_url or "")
        if return_url:
            try:
                self.workspace_id = workspace_from_return(
                    return_url, checkout_id=self.checkout_id, processor=PROCESSOR,
                    account_id=str(getattr(self.client, "account_id", "") or ""),
                    existing_account_ids=list(self.existing_account_ids))
            except Exception:  # noqa: BLE001
                self.workspace_id = ""
        return {"read_total_minor": self._total_minor(payload),
                "business_minimum_seats": payload.get("business_minimum_seats"),
                "workspace_id": self.workspace_id}

    def update_email(self) -> None:
        email = str(getattr(self.client, "email", "") or "")
        if email:
            self.client._update_checkout_email(self.checkout_id, email, self.page_url)

    def _stripe_js_id(self) -> str:
        """Stripe rejects an empty stripe_js_id; resolve it from every known source."""
        for source in (getattr(getattr(self.client, "device", None), "stripe_js_id", ""),
                       getattr(self.client, "stripe_js_id", ""),
                       (getattr(self.client, "_resolved_identity", {}) or {}).get("stripe_js_id", ""),
                       (getattr(self.client, "fingerprint", {}) or {}).get("stripe_js_id", "")):
            if source:
                return str(source)
        return str(uuid.uuid4())

    def elements(self) -> Dict[str, Any]:
        amount = int(getattr(self, "elements_amount", 0) or 0) or self.checkpoint_total()
        # Never poke Elements without a real amount: Stripe answers "session expired"
        # for a quote it cannot match, which hides the real cause.
        if not (self.publishable_key and amount > 0):
            logger.info("elements_skipped amount=%s", amount)
            return {"elements": "skipped"}
        # Capture params: no checkout_session_id, plus betas / timezone / customer secret.
        params = {
            "type": "deferred_intent",
            "deferred_intent[mode]": "subscription",
            "deferred_intent[amount]": str(amount),
            "deferred_intent[currency]": self.currency.lower(),
            "deferred_intent[setup_future_usage]": "off_session",
            "deferred_intent[payment_method_types][0]": "link",
            "deferred_intent[payment_method_types][1]": "card",
            "client_betas[0]": "elements_link_signup_beta_1",
            "browser_timezone": "Asia/Tokyo",
            "elements_init_source": "stripe.elements",
            "referrer_host": "chatgpt.com",
            "locale": "zh",
            "stripe_js_id": self._stripe_js_id(),
            "key": self.publishable_key,
            "_stripe_version": "2025-03-31.basil",
        }
        if self.customer_session_secret:
            params["customer_session_client_secret"] = self.customer_session_secret
        logger.info("team_flow_elements_params secret=%s keys=%s",
                    bool(self.customer_session_secret), sorted(params))
        from gss_core.chatgpt import STRIPE_BASE
        try:
            from urllib.parse import urlencode
            url = f"{STRIPE_BASE}/v1/elements/sessions?" + urlencode(params)
            inner = getattr(self.client.stripe_http, "_client", None)
            logger.info("team_flow_proxy client=%s stripe_proxies=%s",
                        bool(getattr(self.client, "proxy", None)),
                        bool(getattr(inner, "proxies", None)))
            try:
                sess = self.client.stripe_http
                cookies = getattr(sess, "cookies", None)
                names = sorted(getattr(cookies, "keys", lambda: [])()) if cookies is not None else []
                logger.info("team_flow_stripe_session impersonate=%s cookies=%s",
                            getattr(sess, "impersonate", None) or getattr(sess, "_impersonate", None) or "-",
                            names[:8])
            except Exception:  # noqa: BLE001
                pass
            masked = url.replace(str(self.customer_session_secret), "***")
            logger.info("team_flow_elements_url %s", masked[:600])
            hdrs = getattr(getattr(self.client.stripe_http, "_client", None), "headers", {}) or {}
            logger.info("team_flow_elements_headers %s", sorted(hdrs)[:12])
            response = self.client.stripe_http.get(url, timeout=self.client.timeout)
            payload = _json(response)
        except Exception as exc:  # noqa: BLE001
            return {"elements": "error", "error": type(exc).__name__}
        logger.info("create_elements status=%s customer=%s err=%s elapsed=%.1fs",
                    getattr(response, "status_code", 0),
                    bool((payload or {}).get("customer") if isinstance(payload, dict) else False),
                    str((payload or {}).get("customer_error"))[:80] if isinstance(payload, dict) else "-",
                    __import__("time").time() - float(getattr(self, "_t0", __import__("time").time())))
        customer = ""
        if isinstance(payload, dict):
            node = payload.get("customer")
            if isinstance(node, dict):
                customer = str(node.get("id") or "")
                if not customer.startswith("cus_"):
                    inner = (node.get("customer_session") or {}).get("customer")
                    customer = str((inner.get("id") if isinstance(inner, dict) else inner) or "")
            elif isinstance(node, str):
                customer = node
        if customer:
            self.customer_id = customer
        elif isinstance(payload, dict):
            logger.info("team_flow_elements_keys %s customer_node=%s",
                        sorted(payload)[:10], type(payload.get("customer")).__name__)
        code = getattr(response, "status_code", 0)
        body = str(getattr(response, "text", "") or "")[:300]
        return {"elements": "ok" if customer else "no_customer", "elements_amount": amount,
                "customer_id": customer, "http": code, "body": body if code >= 400 else ""}

    def checkpoint_total(self) -> int:
        """当前阶段可用的金额：优先用最近一次读到的总额。"""
        return int(getattr(self, "_last_total", 0) or 0)

    def update_seats(self, seats: int) -> Dict[str, Any]:
        payload = self.client._update_team_checkout(
            self.checkout_id, processor_entity=PROCESSOR, plan_name="chatgptteamplan",
            price_interval=self.price_interval, seat_quantity=seats, page_url=self.page_url,
            extra_headers=TEAM_SESSION_HEADERS)
        session = payload.get("checkout_session") if isinstance(payload.get("checkout_session"), dict) else {}
        updated = self._total_minor(session or payload)
        if updated:
            self._last_total = updated
        fresh_secret = str((session or {}).get("customer_session_client_secret") or payload.get("customer_session_client_secret") or "")
        if fresh_secret:
            self.customer_session_secret = fresh_secret
        ret = str((session or {}).get("confirm_return_url") or payload.get("confirm_return_url") or self.return_url or "")
        if ret and not self.workspace_id:
            self.return_url = ret
            try:
                self.workspace_id = workspace_from_return(
                    ret, checkout_id=self.checkout_id, processor=PROCESSOR,
                    account_id=str(getattr(self.client, "account_id", "") or ""),
                    existing_account_ids=list(self.existing_account_ids))
            except Exception as exc:  # noqa: BLE001
                self.workspace_error = f"{type(exc).__name__}: {exc}"[:200]
        return {"update_total_minor": updated, "seats": seats}

    def consumers(self) -> None:
        route = "/v1/consumers/sessions/lookup"
        try:
            self.client.stripe_http.post(f"https://api.stripe.com{route}",
                                         data={"key": self.publishable_key}, timeout=self.client.timeout)
        except Exception:  # noqa: BLE001
            pass

    def taxes(self) -> Dict[str, Any]:
        body = _taxes_body(checkout_id=self.checkout_id, billing=self.billing,
                           processor=PROCESSOR, currency=self.currency)
        payload = self._post("/backend-api/payments/checkout/taxes", body)
        self._last_total = self._total_minor(payload)
        return {"taxes_total_minor": self._last_total}

    def update_tax_id(self) -> Dict[str, Any]:
        payload = self._post("/backend-api/payments/checkout/update_tax_id",
                             {"checkout_session_id": self.checkout_id, "tax_id_info": None})
        return {"tax_id": bool(payload.get("success", True))}


def create_team_checkout_via_flow(client: ChatGPTClient, *, country: str, currency: str,
                                 workspace_name: str, price_interval: str = "month",
                                 billing: Optional[Dict[str, str]] = None,
                                 target_seats: int = 1,
                                 team_context: Optional[Dict[str, Any]] = None,
                                 promo_code: str = "") -> CheckoutSession:
    """Run the capture-ordered flow and return the same shape as create_checkout."""
    try:
        client.apply_region_defaults(country)
    except Exception:  # noqa: BLE001
        pass
    # Plus refreshes the session before creating the checkout; Team must do the
    # same or the Stripe customer session is minted against a stale session.
    try:
        client.refresh_session()
    except Exception:  # noqa: BLE001
        logger.info("team_refresh_before_create_failed")
    # The Stripe session may have been created before the order proxy was set;
    # rebuild it so Elements is called from the same exit as the checkout.
    for attr in ("_http", "_stripe_http"):
        try:
            setattr(client, attr, None)
        except Exception:  # noqa: BLE001
            pass
    driver = ChatGPTTeamDriver(client, country=country, currency=currency,
                               workspace_name=workspace_name, price_interval=price_interval,
                               billing=billing, promo_code=promo_code)
    if team_context is not None:
        driver.existing_account_ids = list(team_context.get("existing_account_ids") or [])
    flow = TeamFlow(handlers=build_handlers(driver, initial_seats=5, target_seats=target_seats))
    checkpoint = flow.run(until="taxes")
    minor = int(checkpoint.get("taxes_total_minor") or checkpoint.get("update_total_minor") or 0)
    if not driver.checkout_id or not minor:
        raise RuntimeError("flow 未产出可付款的结账")
    logger.info("team_flow_client device=%s js=%s secret=%s",
                bool(getattr(driver.client, "device", None)), driver._stripe_js_id()[:8] or "-",
                bool(driver.customer_session_secret))
    logger.info("team_flow_customer customer_id=%s js=%s elements_http=%s elements_state=%s",
                driver.customer_id or "-", driver._stripe_js_id()[:12] or "-",
                checkpoint.get("http") or checkpoint.get("elements_before_update", {}).get("http") or "-",
                checkpoint.get("elements_before_update", {}).get("elements") or "-")
    if team_context is not None:
        team_context.update({
            "checkout_id": driver.checkout_id,
            "workspace_id": driver.workspace_id,
            "customer_id": driver.customer_id,
            "customer_session_secret": driver.customer_session_secret,
            "quote": {"amount_minor": minor, "currency": currency,
                      "seat_quantity": target_seats, "price_interval": price_interval},
        })
    return CheckoutSession(
        checkout_session_id=driver.checkout_id,
        publishable_key=driver.publishable_key,
        account_id=getattr(client, "account_id", ""),
        checkout_url=f"{APP_BASE}/checkout/{PROCESSOR}/{driver.checkout_id}",
        currency=currency,
        amount=(Decimal(minor) / 100).quantize(Decimal("0.01")),
        processor_entity=PROCESSOR,
        checkout_kind="custom",
        billing=dict(billing) if billing else None,
    )
