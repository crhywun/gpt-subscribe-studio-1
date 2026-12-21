"""Team 独立协议付款（对齐 2026-12-18 成功抓包，不继承 PlusHarProtocol）。

建单（5 步）：
    create(5 席, promo) → read → update(目标席) → taxes(US 免税) → update_tax_id

付款（8 步）：
    read → elements → CToken(guid/muid/sid=NA) → sentinel(approval) → sentinel(checkout)
    → confirm(带 checkout_attempt_id) → sentinel(approval) → intent confirm → settle

结算：
    success-team.data(authenticate / business-checkout-success.route) → business_workspace_provisioning
    → api/auth/session?exchange_workspace_token=true → success-team?refresh_account=true
    → wham/accounts/check → subscriptions

开关：GSS_TEAM_PROTOCOL=independent 启用；默认 legacy 仍是 TeamHarProtocol。
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid
from decimal import Decimal
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from gss_contracts.errors import DomainError, ErrorCode
from gss_core.browser_identity import solver_control_url, solver_proxy, validate_transport
from gss_core.chatgpt import (
    APP_BASE,
    STRIPE_API_VERSION,
    STRIPE_BASE,
    ChatGPTClient,
    CheckoutSession,
    _json,
    _taxes_body,
    payment_intent_from_confirm,
    public_checkout_id,
    redact_sensitive,
)
from gss_core.har_device import DeviceProfile, device_for_account, oai_telemetry_header
from gss_core.har_telemetry import sentinel_ping
from gss_core.saved_card_protocol import _factor, _minor, _stripe_error, outcome
from gss_core.saved_cards import restore_account
from gss_core.stripe_protocol import PaymentOutcome
from gss_core.team_checkout import (
    TEAM_PLAN,
    active_workspace,
    invalid,
    team_terms,
    validate_checkout,
    verify_return,
    workspace_from_return,
)

logger = logging.getLogger("gss.team_protocol")

PROCESSOR = "openai_llc"
DEFAULT_PAYMENT_METHODS = ["link", "card"]
ADDITIONAL_ELEMENTS = ["expressCheckout", "payment", "linkSignup", "address"]
_ATTRIBUTION = {
    "merchant_integration_source": "elements",
    "merchant_integration_subtype": "payment-element",
    "merchant_integration_version": "2021",
    "payment_intent_creation_flow": "deferred",
    "payment_method_selection_flow": "merchant_specified",
}
_TEAM_MIN_SEATS = re.compile(r"(?:minimum of|at least)\s+(\d+)(?:\s+seats?)?", re.I)

#: 12-18 抓包对账的完整步骤顺序（去掉 update_email/噪声后）
#: 建单：create → read → update(席) → elements → taxes(US) → elements → update_tax_id
#: 付款：read → ctoken → approval → checkout → confirm → approval → intent confirm → settle
CREATE_STEPS: List[str] = ["create", "read", "update", "elements", "taxes", "elements",
                           "update_tax_id"]
PAY_STEPS: List[str] = ["read", "ctoken", "sentinel:approval", "sentinel:checkout",
                        "confirm", "sentinel:approval", "intent_confirm"]


def team_protocol_enabled() -> bool:
    return os.environ.get("GSS_TEAM_PROTOCOL", "legacy").strip().lower() in {
        "independent", "v2", "1", "true"}


def recovery_stage(context: Dict[str, Any]) -> str:
    if any(context.get(k) for k in ("app_confirmation_started", "stripe_confirmation_started", "intent_id")):
        return "payment"
    if context.get("token_started") or context.get("confirmation_token"):
        return "setup"
    return "checkout"


def format_card_number(raw: str) -> str:
    digits = re.sub(r"\D", "", str(raw or ""))
    return " ".join(digits[i:i + 4] for i in range(0, len(digits), 4)) or raw


# ── HTTP plumbing（与 Plus HAR 引擎同构，但独立实现）──────────────────

def _new_session(client: ChatGPTClient, device: DeviceProfile, timeout: float, *, stripe: bool):
    validate_transport(device.impersonate)
    try:
        from gss_core.tls_transport import Session as TlsSession
        session = TlsSession(impersonate=device.impersonate, timeout=timeout,
                             proxy=getattr(client, "proxy", None) or "")
    except ImportError as exc:  # pragma: no cover
        raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "缺少 TLS transport，无法发 Team 协议请求") from exc
    if stripe:
        session.headers.update(device.stripe_headers())
        return session
    session.headers.update(device.web_headers(referer="https://chatgpt.com/"))
    from gss_core.har_device import g_state_cookie
    from gss_core.session_token import canonical_session_cookies
    cookies = canonical_session_cookies(
        dict(getattr(client, "extra_cookies", {}) or {}),
        str(getattr(client, "session_token", "") or ""),
    )
    if getattr(client, "device_id", ""):
        cookies["oai-did"] = client.device_id
    cookies.setdefault("g_state", g_state_cookie(device))
    for name, value in cookies.items():
        if not name or value is None:
            continue
        try:
            session.cookies.set(str(name), str(value), domain="chatgpt.com")
        except Exception:  # noqa: BLE001
            continue
    return session


def _web_headers(client: ChatGPTClient, device: DeviceProfile, *, referer: str = "https://chatgpt.com/",
                 json_body: bool = True, checkout_view: bool = False,
                 telemetry: Optional[str] = None, client_session: Optional[dict] = None,
                 extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    headers = device.web_headers(referer=referer)
    if json_body:
        headers["content-type"] = "application/json"
    headers["x-openai-rejoin-pro-cta"] = "1"
    if checkout_view:
        headers["x-openai-codex-checkout-view"] = "1"
    if telemetry:
        headers["oai-telemetry"] = telemetry
    if client.access_token:
        headers["authorization"] = f"Bearer {client.access_token}"
    if client.account_id:
        headers["chatgpt-account-id"] = client.account_id
    did = getattr(client, "device_id", "") or device.guid
    headers["oai-did"] = did
    headers["oai-device-id"] = did
    headers["oai-language"] = device.locale
    if client_session:
        headers["oai-client-session"] = json.dumps(client_session, separators=(",", ":"))
    if getattr(client, "sentinel_token", ""):
        headers["openai-sentinel-token"] = client.sentinel_token
    if getattr(client, "sentinel_so", ""):
        headers["openai-sentinel-so-token"] = client.sentinel_so
    if extra:
        headers.update(extra)
    return headers


def _team_device(client: ChatGPTClient, country: str) -> DeviceProfile:
    key = str(getattr(client, "device_id", "") or getattr(client, "account_id", "") or "")
    device = device_for_account(key, country) if key else DeviceProfile.random(country=country)
    try:
        identity = client.browser_identity
    except Exception:  # noqa: BLE001
        identity = {}
    if identity:
        device = device.with_session_fingerprint(identity)
        try:
            client.use_browser_defaults(device.browser_identity())
        except Exception:  # noqa: BLE001
            pass
    return device


# ── 建单（5 步）────────────────────────────────────────────────────────

def _create_body(*, country: str, currency: str, workspace_name: str, price_interval: str,
                 promo_code: str, create_seats: int) -> Dict[str, Any]:
    cancel = ([("promoCode", promo_code)] if promo_code else []) + [
        ("price_interval", price_interval), ("selectedPlan", price_interval)]
    body: Dict[str, Any] = {
        "entry_point": "team_workspace_purchase_modal",
        "plan_name": TEAM_PLAN,
    }
    if promo_code:
        body["promo_code"] = promo_code
    body.update({
        "team_plan_data": {
            "workspace_name": workspace_name,
            "price_interval": price_interval,
            "seat_quantity": create_seats,
            "seat_quantities": [
                {"seat_type": "default", "quantity": create_seats},
                {"seat_type": "prolite", "quantity": 0},
            ],
        },
        "billing_details": {"country": country, "currency": currency},
        "supports_saved_payment_link": True,
        "checkout_ui_mode": "custom",
        "checkout_source": "chatgpt_web_merged",
        "checkout_appearance": "light",
        "cancel_url": f"{APP_BASE}/pricing/offers?{urlencode(cancel)}",
        "purchase_attempt_id": str(uuid.uuid4()),
    })
    return body


def _create_update_body(*, checkout_id: str, processor: str, price_interval: str,
                        seats: int, promo_code: str) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "checkout_session_id": checkout_id,
        "processor_entity": processor,
        "plan_name": TEAM_PLAN,
        "price_interval": price_interval,
        "seat_quantity": seats,
        "seat_quantities": [
            {"seat_type": "default", "quantity": seats},
            {"seat_type": "prolite", "quantity": 0},
        ],
    }
    if promo_code:
        body["promo_code"] = promo_code
    return body


def elements_session(
    client: ChatGPTClient,
    device: DeviceProfile,
    stripe_session: Any,
    *,
    amount_minor: int,
    currency: str,
    cuss_secret: str,
    publishable_key: str,
    payment_method_types: Optional[List[str]] = None,
    session_id: str = "",
    timeout: float = 120.0,
) -> Dict[str, Any]:
    """GET api.stripe.com/v1/elements/sessions（capture 参数集，18 键）。"""
    methods = list(payment_method_types or DEFAULT_PAYMENT_METHODS)
    params: Dict[str, str] = {
        "client_betas[0]": "elements_link_signup_beta_1",
        "customer_session_client_secret": cuss_secret,
        "deferred_intent[mode]": "subscription",
        "deferred_intent[amount]": str(int(amount_minor)),
        "deferred_intent[currency]": str(currency).lower(),
        "deferred_intent[setup_future_usage]": "off_session",
        "deferred_intent[payment_method_creation_manual]": "false",
        "key": publishable_key,
        "_stripe_version": STRIPE_API_VERSION,
        "elements_init_source": "stripe.elements",
        "referrer_host": "chatgpt.com",
        "stripe_js_id": str(device.stripe_js_id),
        "locale": device.locale,
        "browser_timezone": device.timezone,
        "type": "deferred_intent",
    }
    for index, method in enumerate(methods):
        params[f"deferred_intent[payment_method_types][{index}]"] = method
    if session_id:
        params["session_id"] = session_id
    else:
        params["currency"] = str(currency).lower()
    response = stripe_session.get(f"{STRIPE_BASE}/v1/elements/sessions", params=params,
                                  timeout=timeout)
    payload: Dict[str, Any] = {}
    if getattr(response, "content", b""):
        try:
            payload = response.json() or {}
        except Exception:  # noqa: BLE001
            payload = {}
    if int(getattr(response, "status_code", 0) or 0) >= 400 or not isinstance(payload, dict):
        raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Stripe Elements 读取失败")
    customer = payload.get("customer")
    customer_id = ""
    if isinstance(customer, str):
        customer_id = customer
    elif isinstance(customer, dict):
        customer_id = str(customer.get("id") or "")
        if not customer_id.startswith("cus_"):
            inner = customer.get("customer_session")
            if isinstance(inner, dict):
                node = inner.get("customer")
                customer_id = str(node.get("id") if isinstance(node, dict) else node or "")
    if not customer_id.startswith("cus_"):
        logger.info("team_protocol_elements_no_customer keys=%s customer=%r err=%r",
                    sorted(payload.keys())[:20], str(customer)[:200],
                    str(payload.get("customer_error"))[:160])
        raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Team Elements 缺少付款 Customer")
    cap = payload.get("passive_captcha") if isinstance(payload.get("passive_captcha"), dict) else {}
    return {
        "customer_id": customer_id,
        "session_id": str(payload.get("session_id") or session_id or ""),
        "config_id": str(payload.get("config_id") or payload.get("elements_session_config_id") or ""),
        "passive_captcha": {"site_key": str(cap.get("site_key") or ""),
                            "rqdata": str(cap.get("rqdata") or "")},
        "payment_method_types": methods,
        "payload": payload,
    }


def create_team_checkout(
    client: ChatGPTClient,
    *,
    country: str,
    currency: str,
    workspace_name: str,
    price_interval: str = "month",
    billing: Optional[Dict[str, str]] = None,
    seat_quantity: int = 1,
    promo_code: str = "",
    team_context: Optional[Dict[str, Any]] = None,
) -> CheckoutSession:
    """12-18 抓包时序建单：create(5 席) → read → update(目标席) → taxes → update_tax_id。"""
    country = str(country or "").upper()
    currency = str(currency or "").upper()
    target = int(seat_quantity)
    terms = team_terms({"workspace_name": workspace_name or "Team Workspace",
                        "seat_quantity": target, "price_interval": price_interval,
                        "billing_country": country, "promo_code": promo_code})
    # 原地写入建单证据：chatgpt.create_checkout 之后会把同一个 team_context 存进订单 vault。
    binding = team_context if isinstance(team_context, dict) else {}
    binding.setdefault("account_id", str(getattr(client, "account_id", "") or ""))
    binding.setdefault("existing_account_ids", [binding["account_id"]] if binding["account_id"] else [])
    binding["terms"] = terms
    billing = dict(billing) if billing else {}

    def vcheck(payload, *, tag, check_terms, billing_country):
        details = payload.get("billing_details") if isinstance(payload, dict) else None
        logger.info("team_protocol_validate tag=%s details_country=%r billing_country=%r terms_country=%r check_terms=%s",
                    tag, (details or {}).get("country") if isinstance(details, dict) else None,
                    billing_country, terms.get("billing_country"), check_terms)
        return validate_checkout(payload, checkout_id=checkout_id, publishable_key=publishable_key,
                                 processor=processor, account_id=binding["account_id"], currency=currency,
                                 terms=terms, binding=binding, check_terms=check_terms,
                                 billing_country=billing_country)
    if not billing:
        from gss_core.billing import address_for
        billing = dict(address_for("US"))

    device = _team_device(client, country)
    try:
        client.apply_region_defaults(country)
    except Exception:  # noqa: BLE001
        pass
    timeout = float(getattr(client, "timeout", 120) or 120)
    t0 = time.time()
    client_session = {"client_session_id": str(uuid.uuid4()),
                      "client_session_start_ts": int(t0 * 1000)}
    web = _new_session(client, device, timeout, stripe=False)
    stripe = _new_session(client, device, timeout, stripe=True)
    steps: List[str] = []
    try:
        def headers(*, checkout_view=True, referer="https://chatgpt.com/", json_body=True,
                    telemetry=None, extra=None):
            return _web_headers(client, device, referer=referer, json_body=json_body,
                                checkout_view=checkout_view, telemetry=telemetry,
                                client_session=client_session, extra=extra)

        def post(route: str, body: Dict[str, Any], *, checkout_view=True, referer="https://chatgpt.com/",
                 telemetry=None):
            resp = web.post(f"{APP_BASE}{route}", json=body,
                            headers=headers(checkout_view=checkout_view, referer=referer, telemetry=telemetry),
                            timeout=timeout)
            status = int(getattr(resp, "status_code", 0) or 0)
            if status == 401:
                raise DomainError(ErrorCode.INVALID_SESSION, "Session 无效或已过期")
            payload = _json(resp)
            if status >= 400:
                text = str(getattr(resp, "text", "") or "")
                floor = _TEAM_MIN_SEATS.search(text)
                if floor:
                    raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR,
                        f"该账号 Team 最低 {int(floor[1])} 席，请按该席位数量建单",
                        {"team_minimum_seats": int(floor[1]), "checkout_update_rejected": True})
                raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR,
                                  f"Team 建单请求失败 HTTP {status}: {redact_sensitive(text)[:160]}")
            return payload

        def get_checkout(processor: str, checkout_id: str) -> Dict[str, Any]:
            route = f"/backend-api/payments/checkout/{processor}/{checkout_id}"
            resp = web.get(f"{APP_BASE}{route}", params={"supports_business_seat_offer": "true"},
                           headers=headers(checkout_view=True), timeout=timeout)
            if int(getattr(resp, "status_code", 0) or 0) == 401:
                raise DomainError(ErrorCode.INVALID_SESSION, "Session 无效或已过期")
            payload = _json(resp)
            if int(getattr(resp, "status_code", 0) or 0) >= 400:
                raise invalid("Team 结账读取失败")
            return payload

        # 1. create（5 席；账号下限更高时向上取）
        create_seats = max(5, target)
        try:
            client.mint_sentinel(flow="chatgpt_checkout", page_url=f"{APP_BASE}/")
        except Exception:  # noqa: BLE001
            logger.info("team_protocol_create_sentinel_failed")
        referer = f"{APP_BASE}/purchase/team?" + urlencode({
            **({"promoCode": promo_code} if promo_code else {}),
            "price_interval": price_interval, "selectedPlan": price_interval,
            "offer_return_path": f"/pricing/offers?{urlencode(([('promoCode', promo_code)] if promo_code else []) + [('price_interval', price_interval), ('selectedPlan', price_interval)])}",
        })
        create_body = _create_body(country=country, currency=currency, workspace_name=terms["workspace_name"],
                                   price_interval=price_interval, promo_code=promo_code,
                                   create_seats=create_seats)
        logger.info("team_protocol_create_sent billing=%r currency=%r promo=%r plan_data=%r",
                    create_body.get("billing_details"), currency, bool(promo_code),
                    create_body.get("team_plan_data"))
        payload = post("/backend-api/payments/checkout", create_body,
                       checkout_view=False, referer=referer, telemetry=oai_telemetry_header())
        _cs = payload.get("checkout_state") or {}
        _items = [(it.get("quantity"), it.get("seatType")) for it in (_cs.get("lineItems") or [])
                  if isinstance(it, dict)]
        logger.info("team_protocol_create_resp billing=%r total=%r items=%s",
                    payload.get("billing_details"), (_cs.get("total") or {}).get("total"), _items)
        steps.append("create")
        checkout_id = public_checkout_id(str(payload.get("checkout_session_id") or ""))
        if not checkout_id.startswith("oaics_"):
            raise invalid("Team 响应缺少已核实的 oaics_ 内部结账")
        publishable_key = str(payload.get("publishable_key") or "")
        processor = str(payload.get("processor_entity") or PROCESSOR)
        binding.update(checkout_id=checkout_id, publishable_key=publishable_key,
                       processor=processor, currency=currency, started_at=t0,
                       client_session=client_session, confirm_return_url=str(payload.get("confirm_return_url") or ""))
        quote = vcheck(payload, tag="create", check_terms=False,
                       billing_country=str(billing.get("country") or country))
        binding["workspace_id"] = quote["workspace_id"]
        confirm_return = str(payload.get("confirm_return_url") or "")
        secret = str(payload.get("customer_session_client_secret") or "")
        logger.info("team_protocol_cuss step=create len=%d has=%s", len(secret), bool(secret))

        # 2. read（拿到 business_minimum_seats 与新工作区）
        page = get_checkout(processor, checkout_id)
        secret = str(page.get("customer_session_client_secret") or secret)
        logger.info("team_protocol_cuss step=read len=%d has=%s", len(secret), bool(secret))
        steps.append("read")
        vcheck(page, tag="read", check_terms=False,
               billing_country=str(billing.get("country") or country))

        # 3. update → 目标席数
        updated = post("/backend-api/payments/checkout/update",
                       _create_update_body(checkout_id=checkout_id, processor=processor,
                                           price_interval=price_interval, seats=target, promo_code=promo_code))
        steps.append("update")
        session = updated.get("checkout_session") if isinstance(updated.get("checkout_session"), dict) else {}
        if updated.get("success") is not True or not session:
            raise invalid("Team 条款更新未确认成功")
        secret = str(session.get("customer_session_client_secret") or secret)
        quote = vcheck(session, tag="update", check_terms=False,
                       billing_country=str(billing.get("country") or country))
        if quote["seat_quantity"] != target:
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR,
                              f"该账号 Team 最低 {quote['seat_quantity']} 席，请按该席位数量建单",
                              {"team_minimum_seats": quote["seat_quantity"], "checkout_update_rejected": True})

        # 3b. elements（capture 5508：update 后、taxes 前先建 Elements 会话；缺它 taxes 会 409）
        elements = elements_session(
            client, device, stripe, amount_minor=quote["amount_minor"], currency=currency,
            cuss_secret=secret, publishable_key=publishable_key, timeout=timeout)
        steps.append("elements")
        binding.update(customer_id=elements["customer_id"], elements_session_id=elements["session_id"],
                       elements_config_id=elements["config_id"],
                       passive_captcha=elements["passive_captcha"],
                       payment_method_types=elements["payment_method_types"])

        # 4. taxes（US 免税地址一次到最终价）
        taxed = post("/backend-api/payments/checkout/taxes",
                     _taxes_body(checkout_id=checkout_id, billing=billing, processor=processor, currency=currency))
        steps.append("taxes")
        session = taxed.get("checkout_session") if isinstance(taxed.get("checkout_session"), dict) else {}
        secret = str(session.get("customer_session_client_secret") or secret)
        quote = vcheck(session, tag="taxes", check_terms=True,
                       billing_country=str(billing.get("country") or country))
        amount_minor = quote["amount_minor"]

        # 4b. elements（capture 7487：taxes 后按最终金额再取一次 Elements）
        elements = elements_session(
            client, device, stripe, amount_minor=amount_minor, currency=currency,
            cuss_secret=secret, publishable_key=publishable_key,
            payment_method_types=binding.get("payment_method_types"),
            session_id=binding.get("elements_session_id") or "", timeout=timeout)
        steps.append("elements")
        binding.update(customer_id=elements["customer_id"], elements_session_id=elements["session_id"],
                       elements_config_id=elements["config_id"],
                       passive_captcha=elements["passive_captcha"],
                       payment_method_types=elements["payment_method_types"])

        # 5. update_tax_id（确认最终报价）
        tax_id = post("/backend-api/payments/checkout/update_tax_id",
                      {"checkout_session_id": checkout_id, "tax_id_info": None})
        steps.append("update_tax_id")
        final = tax_id.get("checkout_session") if isinstance(tax_id.get("checkout_session"), dict) else tax_id
        if isinstance(final, dict) and final.get("checkout_session_id") == checkout_id:
            quote = vcheck(final, tag="update_tax_id", check_terms=True,
                           billing_country=str(billing.get("country") or country))
            amount_minor = quote["amount_minor"]

        binding.update({
            "checkout_id": checkout_id, "workspace_id": quote["workspace_id"], "currency": currency,
            "tax_country": str(billing.get("country") or country).upper(),
            "customer_session_secret": secret, "confirm_return_url": confirm_return,
            "quote": {"amount_minor": amount_minor, "currency": currency,
                      "seat_quantity": target, "price_interval": price_interval},
        })
        logger.info("team_protocol_created steps=%s id=%s amount=%s %s seats=%s",
                    steps, checkout_id, amount_minor, currency, target)
    finally:
        for handle in (web, stripe):
            try:
                handle.close()
            except Exception:  # noqa: BLE001
                pass

    return CheckoutSession(
        checkout_session_id=checkout_id,
        publishable_key=publishable_key,
        account_id=str(getattr(client, "account_id", "") or binding["account_id"]),
        checkout_url=f"{APP_BASE}/checkout/{processor}/{checkout_id}",
        currency=currency,
        amount=Decimal(amount_minor) / _factor(currency),
        processor_entity=processor,
        attestation=str(getattr(client, "attestation", "") or ""),
        client_build_number=str(getattr(client, "client_build_number", "") or ""),
        client_version=str(getattr(client, "client_version", "") or ""),
        oai_session_id=str(getattr(client, "oai_session_id", "") or ""),
        customer_session_client_secret=secret,
        checkout_kind="custom",
        confirm_return_url=confirm_return,
        team_context=binding,
        billing=billing,
    )


# ── 规格绑定（付款前校验）─────────────────────────────────────────────

def bind_team_spec(context: Dict[str, Any], spec: Dict[str, Any]) -> Dict[str, Any]:
    """Freeze the order identity before any network call (same guards as legacy Team)."""
    if spec.get("plan") != "team":
        raise invalid("Team 原订单计划发生变化")
    terms = team_terms(spec.get("team_terms"))
    supplied = spec.get("team_context")
    if not isinstance(supplied, dict):
        raise invalid("Team 缺少建单证据")
    binding = json.loads(json.dumps(supplied, default=str))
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


# ── 付款引擎 ───────────────────────────────────────────────────────────

class TeamPaymentProtocol:
    """一次 Team 付款；步骤顺序对齐 12-18 抓包，不继承 PlusHarProtocol。"""

    def __init__(self, *, client: ChatGPTClient, context: Dict[str, Any], spec: Dict[str, Any],
                 card: Optional[Dict[str, str]] = None, billing: Optional[Dict[str, str]] = None,
                 device: Optional[DeviceProfile] = None, read_only: bool = False) -> None:
        self.client = client
        self.context = context
        self.spec = spec
        self.team_terms = team_terms(spec.get("team_terms"))
        self.team_context = spec.get("team_context") if isinstance(spec.get("team_context"), dict) else {}
        self.checkout_id = str(spec.get("checkout_id") or context.get("checkout_id") or "")
        self.publishable_key = str(spec.get("publishable_key") or "")
        self.processor = str(spec.get("processor") or PROCESSOR)
        self.currency = str(spec.get("currency") or "EGP").upper()
        self.expected_account = str(spec.get("account_id") or "")
        self.country = str((billing or {}).get("country") or spec.get("country") or "US").upper()
        self.order_country = str(spec.get("country") or "").upper()
        self.tax_country = str(self.team_context.get("tax_country")
                               or (billing or {}).get("country") or self.order_country or "US").upper()
        self.checkout_url = str(spec.get("checkout_url") or "")
        self.card = dict(card or {})
        self.billing = dict(billing or {})
        self.read_only = bool(read_only)
        self.proxy = getattr(client, "proxy", None)
        self.timeout = float(getattr(client, "timeout", 120) or 120)
        self.email = str(self.billing.get("email") or "")
        self.workspace_id = str(self.team_context.get("workspace_id") or "")
        self.success_url = str(spec.get("confirm_return_url") or self.team_context.get("confirm_return_url") or "")
        self.return_url = ""
        self.cuss_secret = str(spec.get("customer_session_client_secret")
                               or self.team_context.get("customer_session_secret") or "")
        self.customer_id = str(context.get("customer_id") or self.team_context.get("customer_id") or "")
        self.ctoken = str(context.get("confirmation_token") or "")
        self.intent_id = str(context.get("intent_id") or "")
        self.intent_secret = str(context.get("intent_secret") or "")
        self.elements_session_id = str(context.get("team_elements_session_id")
                                       or self.team_context.get("elements_session_id") or "")
        self.elements_config_id = str(context.get("team_elements_config_id")
                                      or self.team_context.get("elements_config_id") or "")
        self.passive_captcha = dict(context.get("team_passive_captcha")
                                    or self.team_context.get("passive_captcha") or {})
        self.payment_method_types = list(self.team_context.get("payment_method_types")
                                         or DEFAULT_PAYMENT_METHODS)
        self.checkout_attempt_id = ""
        self.confirmed: Dict[str, Any] = {}
        self.raw: Dict[str, Any] = {}
        self.last_error: Dict[str, str] = {}
        self.stage = "checkout"
        self.amount_minor = 0
        self.amount_verified = False
        self.expected_amount_minor: Optional[int] = None
        self.confirmed_ok = False
        self.t0 = float(self.team_context.get("started_at") or context.get("team_started_at") or time.time())
        self._web = None
        self._stripe = None

        try:
            client.apply_region_defaults(self.country)
        except Exception:  # noqa: BLE001
            pass
        country = self.order_country or self.country
        if device is None:
            key = str(getattr(client, "device_id", "") or self.expected_account or "")
            device = device_for_account(key, country) if key else DeviceProfile.random(country=country)
        try:
            identity = client.browser_identity
        except Exception:  # noqa: BLE001
            identity = {}
        if identity:
            device = device.with_session_fingerprint(identity)
        self.device = device
        self.stripe_js_id = str(device.stripe_js_id)

    # ── 会话 / 请求 ────────────────────────────────────────────────
    def _web_session(self):
        if self._web is None:
            self._web = _new_session(self.client, self.device, self.timeout, stripe=False)
        return self._web

    def _stripe_session(self):
        if self._stripe is None:
            self._stripe = _new_session(self.client, self.device, self.timeout, stripe=True)
        return self._stripe

    def _app(self, method: str, route: str, *, json_body: Any = None, params: Optional[Dict[str, Any]] = None,
             telemetry: Optional[str] = None, referer: str = "https://chatgpt.com/",
             checkout_view: bool = True, extra_headers: Optional[Dict[str, str]] = None) -> Any:
        headers = _web_headers(self.client, self.device, referer=referer,
                               json_body=json_body is not None, checkout_view=checkout_view,
                               telemetry=telemetry, client_session=self.team_context.get("client_session"),
                               extra=extra_headers)
        kwargs: Dict[str, Any] = {"headers": headers, "timeout": self.timeout}
        if json_body is not None:
            kwargs["json"] = json_body
        if params:
            kwargs["params"] = params
        return self._web_session().request(method, f"{APP_BASE}{route}", **kwargs)

    def _sentinel(self, flow: str) -> None:
        self.context["team_sentinel_" + flow] = str(self.context.get("team_sentinel_" + flow) or "1")
        try:
            self.client.mint_sentinel(flow=flow, page_url="https://chatgpt.com/")
        except DomainError:
            raise
        try:
            sentinel_ping(self._web_session(), self.device, timeout=min(self.timeout, 20.0))
        except Exception:  # noqa: BLE001
            pass

    def _checkpoint(self) -> None:
        self.context["har_stage"] = self.stage
        self.context["har_device"] = self.device.to_dict()
        if self.amount_verified:
            self.context.update(amount_minor=self.amount_minor, quoted=True,
                                amount=Decimal(self.amount_minor) / _factor(self.currency),
                                currency=self.currency)
        if self.customer_id:
            self.context["customer_id"] = self.customer_id
        if self.ctoken:
            self.context["confirmation_token"] = self.ctoken
        if self.intent_id:
            self.context.update(intent_id=self.intent_id, intent_secret=self.intent_secret)

    def _begin_write(self, marker: str) -> bool:
        if self.context.get(marker):
            return False
        self._checkpoint()
        self.context["har_write_tracking"] = 1
        self.context[marker] = True
        return True

    def _checkpoint_context(self) -> None:
        if self.elements_session_id:
            self.context["team_elements_session_id"] = self.elements_session_id
        if self.elements_config_id:
            self.context["team_elements_config_id"] = self.elements_config_id
        if self.passive_captcha:
            self.context["team_passive_captcha"] = dict(self.passive_captcha)
        if self.workspace_id:
            self.context["team_workspace_id"] = self.workspace_id

    def close(self) -> None:
        for handle in (self._web, self._stripe):
            try:
                if handle is not None:
                    handle.close()
            except Exception:  # noqa: BLE001
                pass
        self._web = None
        self._stripe = None

    # ── 结账校验 ───────────────────────────────────────────────────
    def _validate_page(self, payload: Any) -> Dict[str, Any]:
        quote = validate_checkout(payload, checkout_id=self.checkout_id, publishable_key=self.publishable_key,
                                  processor=self.processor, account_id=self.expected_account,
                                  currency=self.currency, terms=self.team_terms, binding=self.team_context,
                                  billing_country=self.tax_country)
        self.workspace_id = quote["workspace_id"]
        self.context["team_workspace_id"] = self.workspace_id
        return quote

    def _read_checkout(self) -> Dict[str, Any]:
        route = f"/backend-api/payments/checkout/{self.processor}/{self.checkout_id}"
        response = self._app("GET", route, params={"supports_business_seat_offer": "true"})
        status = int(getattr(response, "status_code", 0) or 0)
        if status == 401:
            raise DomainError(ErrorCode.INVALID_SESSION, "Session 无效或已过期")
        payload = _json(response)
        if status >= 400:
            raise invalid("Team 原结账读取失败")
        self._validate_page(payload)
        secret = str(payload.get("customer_session_client_secret") or "")
        if secret:
            self.cuss_secret = secret
        page_return = str(payload.get("confirm_return_url") or "")
        if page_return and not self.success_url:
            self.success_url = page_return
        methods = payload.get("payment_method_types")
        if isinstance(methods, list) and methods and all(isinstance(v, str) for v in methods):
            self.payment_method_types = list(methods)
        self.raw["checkout"] = payload
        return payload

    def _quote_guard(self) -> Optional[PaymentOutcome]:
        if self.expected_amount_minor is not None and self.amount_minor == self.expected_amount_minor:
            return None
        self.stage = "payment" if self.context.get("app_confirmation_started") else "checkout"
        self._checkpoint()
        return PaymentOutcome(state="pending", message="Team 报价已更新，请确认当前应付金额后再提交付款",
                              raw=self.raw)

    def _time_on_page_ms(self) -> int:
        return max(0, int((time.time() - self.t0) * 1000))

    # ── Elements / CToken ─────────────────────────────────────────
    def _elements(self) -> Dict[str, Any]:
        result = elements_session(
            self.client, self.device, self._stripe_session(),
            amount_minor=self.amount_minor, currency=self.currency, cuss_secret=self.cuss_secret,
            publishable_key=self.publishable_key, payment_method_types=self.payment_method_types,
            session_id=self.elements_session_id, timeout=self.timeout)
        if self.customer_id and self.customer_id != result["customer_id"]:
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Team Elements 返回不同的 Customer")
        self.customer_id = result["customer_id"]
        if result["session_id"]:
            self.elements_session_id = result["session_id"]
        if result["config_id"]:
            self.elements_config_id = result["config_id"]
        self.passive_captcha = result["passive_captcha"]
        self.raw.setdefault("elements", []).append(result["payload"])
        self._checkpoint_context()
        return result["payload"]

    def _solve_captcha(self) -> str:
        solver = solver_control_url()
        if not solver:
            return ""
        payload = {
            **self.device.browser_identity(),
            "sitekey": self.passive_captcha.get("site_key") or "24ed0064-62cf-4d42-9960-5dd1a41d4e29",
            "rqdata": self.passive_captcha.get("rqdata") or "",
            "host": "b.stripecdn.com",
            "proxy": solver_proxy(self.proxy),
            "ua": self.device.ua,
            "platform": self.device.platform,
            "client_hints": self.device.client_hint_headers(),
            "languages": [value for value in self.device.languages.split(",") if value],
            "platform_label": self.device.os_label,
            "screen_w": self.device.screen_w,
            "screen_h": self.device.screen_h,
            "avail_h": self.device.avail_h,
            "dpr": self.device.dpr,
            "viewport_w": self.device.viewport_w,
            "viewport_h": self.device.viewport_h,
            "accept_language": self.device.accept_language(),
            "cores": self.device.cores,
            "locale": self.device.locale,
            "timezone": self.device.timezone,
        }
        last_error = ""
        for attempt in range(2):
            if attempt:
                from gss_core.proxies import rotate_proxy_sid
                payload["proxy"] = rotate_proxy_sid(payload["proxy"])
            try:
                response = httpx.post(f"{solver}/solve", json=payload,
                                      timeout=httpx.Timeout(180.0, connect=15.0), trust_env=False)
                result = response.json()
                token = str((result or {}).get("token") or "") if isinstance(result, dict) else ""
                if response.status_code == 200 and token:
                    return token
                last_error = (str(result.get("error") or "missing_token")[:80]
                              if isinstance(result, dict) else "invalid_response")
            except Exception as exc:  # noqa: BLE001
                last_error = type(exc).__name__
        raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR,
                          "验证码服务未完成当前 Session 验证：" + last_error,
                          {"stage": "captcha", "solver_error": last_error, "attempts": 2})

    def _confirmation_token_form(self) -> Dict[str, Any]:
        b = self.billing
        form: Dict[str, Any] = {
            "payment_method_data[billing_details][address][line1]": str(b.get("line1") or ""),
            "payment_method_data[billing_details][address][city]": str(b.get("city") or ""),
            "payment_method_data[billing_details][address][country]": str(b.get("country") or self.country),
            "payment_method_data[billing_details][address][postal_code]": str(
                b.get("postal_code") or b.get("zip") or ""),
            "payment_method_data[billing_details][address][state]": str(b.get("state") or ""),
            "payment_method_data[billing_details][name]": str(b.get("name") or ""),
            "payment_method_data[billing_details][phone]": str(b.get("phone") or ""),
            "payment_method_data[allow_redisplay]": "always",
            "payment_method_data[type]": "card",
            "payment_method_data[card][number]": format_card_number(str(self.card.get("number") or "")),
            "payment_method_data[card][cvc]": str(self.card.get("cvc") or ""),
            "payment_method_data[card][exp_year]": str(self.card.get("exp_year") or ""),
            "payment_method_data[card][exp_month]": str(self.card.get("exp_month") or ""),
            "payment_method_data[payment_user_agent]": self.device.payment_user_agent(),
            "payment_method_data[referrer]": "https://chatgpt.com",
            "payment_method_data[time_on_page]": str(self._time_on_page_ms()),
            # 12-18 Team 抓包 CToken：没有 m.stripe.com 真指纹，guid/muid/sid 都是 NA
            "payment_method_data[guid]": "NA",
            "payment_method_data[muid]": "NA",
            "payment_method_data[sid]": "NA",
            "setup_future_usage": "off_session",
            "set_as_default_payment_method": "false",
            "client_context[currency]": self.currency.lower(),
            "client_context[mode]": "subscription",
            "client_attribution_metadata[client_session_id]": self.stripe_js_id,
            "client_attribution_metadata[merchant_integration_source]": "elements",
            "client_attribution_metadata[merchant_integration_subtype]": "payment-element",
            "client_attribution_metadata[merchant_integration_version]": "2021",
            "client_attribution_metadata[payment_intent_creation_flow]": "deferred",
            "client_attribution_metadata[payment_method_selection_flow]": "merchant_specified",
            "client_attribution_metadata[elements_session_id]": self.elements_session_id,
            "client_attribution_metadata[elements_session_config_id]": self.elements_config_id,
            "key": self.publishable_key,
            "_stripe_version": STRIPE_API_VERSION,
        }
        for index, method in enumerate(self.payment_method_types):
            form[f"client_context[payment_method_types][{index}]"] = method
        for index, name in enumerate(ADDITIONAL_ELEMENTS):
            form[f"client_attribution_metadata[merchant_integration_additional_elements][{index}]"] = name
            form[f"payment_method_data[client_attribution_metadata][merchant_integration_additional_elements][{index}]"] = name
        for key, value in _ATTRIBUTION.items():
            form[f"payment_method_data[client_attribution_metadata][{key}]"] = value
        form["payment_method_data[client_attribution_metadata][client_session_id]"] = self.stripe_js_id
        form["payment_method_data[client_attribution_metadata][elements_session_id]"] = self.elements_session_id
        form["payment_method_data[client_attribution_metadata][elements_session_config_id]"] = self.elements_config_id
        if self.customer_id:
            form["client_context[customer]"] = self.customer_id
        token = self._solve_captcha()
        if token:
            form["payment_method_data[radar_options][hcaptcha_token]"] = token
        return form

    def _confirmation_token(self) -> str:
        if self.ctoken:
            return self.ctoken
        form = self._confirmation_token_form()
        self.stage = "setup"
        if not self._begin_write("token_started"):
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "原支付方式准备结果待核实，请查询原订单")
        response = self._stripe_session().post(f"{STRIPE_BASE}/v1/confirmation_tokens",
                                               content=urlencode(form), timeout=self.timeout)
        payload: Dict[str, Any] = {}
        if getattr(response, "content", b""):
            try:
                payload = response.json() or {}
            except Exception:  # noqa: BLE001
                payload = {}
        self.raw["ctoken"] = payload
        token = str(payload.get("id") or "")
        status = int(getattr(response, "status_code", 0) or 0)
        if status >= 400 or not token.startswith("ctoken_"):
            error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
            self.last_error = _stripe_error(payload)
            message = redact_sensitive(str(error.get("message") or "confirmation_tokens 失败"))[:200]
            declined = status == 402 or str(error.get("code") or "") in {
                "card_declined", "expired_card", "incorrect_cvc", "incorrect_number",
            }
            raise DomainError(ErrorCode.PAYMENT_DECLINED if declined else ErrorCode.CHECKOUT_UPSTREAM_ERROR,
                              message)
        self.ctoken = token
        preview = payload.get("payment_method_preview")
        if isinstance(preview, dict) and str(preview.get("id") or "").startswith("pm_"):
            self.raw["payment_method_id"] = preview["id"]
            self.context["payment_method_id"] = preview["id"]
        self._checkpoint()
        return token

    # ── confirm / intent ──────────────────────────────────────────
    def _new_checkout_attempt_id(self) -> str:
        attempt = str(uuid.uuid4())
        self.checkout_attempt_id = attempt
        self.context["checkout_attempt_id"] = attempt
        return attempt

    def _app_confirm(self) -> Dict[str, Any]:
        body = {
            "checkout_session_id": self.checkout_id,
            "checkout_attempt_id": self._new_checkout_attempt_id(),
            "save_payment_method_for_reuse": True,
            "confirm_token": self.ctoken,
            "selected_payment_method_type": "card",
        }
        self.stage = "payment"
        if not self._begin_write("app_confirmation_started"):
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "原商户确认已发出，请查询原付款结果")
        response = self._app("POST", "/backend-api/payments/checkout/confirm", json_body=body,
                             telemetry=oai_telemetry_header(),
                             extra_headers={
                                 "x-oaics-server-confirm-card": "true",
                                 "x-openai-checkout-method-retry": "1",
                                 "x-openai-codex-checkout-view": "1",
                                 "x-openai-rejoin-pro-cta": "1",
                             })
        payload = _json(response)
        status = int(getattr(response, "status_code", 0) or 0)
        self.raw["confirm"] = payload
        if status >= 400:
            self.last_error = _stripe_error(payload)
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR,
                              redact_sensitive(str(payload.get("message") or f"confirm HTTP {status}"))[:200])
        intent_id, secret, return_url = payment_intent_from_confirm(payload)
        if (str(payload.get("status") or "").lower() != "success"
                or not intent_id.startswith("pi_") or not secret.startswith(intent_id + "_secret_")):
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Team 商户确认未返回匹配的 Intent")
        self.intent_id, self.intent_secret = intent_id, secret
        self.confirmed = payload
        logger.info("team_protocol_confirm ok intent=%s kind=%s", intent_id, payload.get("type"))
        # confirm 响应里的是 success-team 地址（与建单同一页），不是 verify 返回地址；
        # intent confirm 的 return_url 必须用 verify_return(capture 7857)。
        if return_url and not self.success_url:
            self.success_url = return_url
        self._checkpoint()
        return payload

    def _return_url(self) -> str:
        """Intent confirm 的 return_url 是 checkout/verify（不是 create 的 success 页）。"""
        expected = verify_return(self.checkout_id, self.processor, self.workspace_id)
        url = self.return_url if self.return_url.startswith("https://chatgpt.com/checkout/verify?") else expected
        parts = urlsplit(url)
        if (parts.scheme != "https" or parts.netloc != "chatgpt.com"
                or parts.path != "/checkout/verify"):
            raise invalid("Team 支付返回地址未核实")
        return url

    def _intent_confirm(self) -> Dict[str, Any]:
        if not self.intent_id or not self.intent_secret:
            return {}
        form = {
            "return_url": self._return_url(),
            "confirmation_token": self.ctoken,
            "key": self.publishable_key,
            "_stripe_version": STRIPE_API_VERSION,
            "client_attribution_metadata[client_session_id]": self.stripe_js_id,
            "client_attribution_metadata[merchant_integration_source]": "l1",
            "client_secret": self.intent_secret,
        }
        self.stage = "payment"
        if not self._begin_write("stripe_confirmation_started"):
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "原 Intent 确认已发出，请查询原付款结果")
        response = self._stripe_session().post(
            f"{STRIPE_BASE}/v1/payment_intents/{self.intent_id}/confirm",
            content=urlencode(form), timeout=self.timeout)
        payload: Dict[str, Any] = {}
        if getattr(response, "content", b""):
            try:
                payload = response.json() or {}
            except Exception:  # noqa: BLE001
                payload = {}
        self.raw["intent"] = payload
        if int(getattr(response, "status_code", 0) or 0) >= 400:
            self.last_error = _stripe_error(payload)
        err = payload.get("error") if isinstance(payload.get("error"), dict) else {}
        logger.info("team_protocol_intent_confirm http=%s status=%s code=%s decline=%s charge=%s",
                    getattr(response, "status_code", 0), payload.get("status") or "",
                    err.get("code") or "", err.get("decline_code") or "", err.get("charge") or "")
        return payload

    # ── 结算 ──────────────────────────────────────────────────────
    def _workspace_active(self) -> bool:
        if not self.workspace_id:
            return False
        try:
            payload = self.client.team_accounts_payload()
        except Exception:  # noqa: BLE001
            return False
        return active_workspace(payload, workspace_id=self.workspace_id, terms=self.team_terms)

    def _complete(self) -> PaymentOutcome:
        if self.read_only:
            active = self._workspace_active()
            self.context["team_workspace_id"] = self.workspace_id
            self.context["team_subscription_active"] = active
            if active:
                return PaymentOutcome(state="paid", intent_status="succeeded", message="本单新 Team 工作区已生效")
            return PaymentOutcome(state="pending", intent_status="succeeded",
                                  message="Team 付款已确认，等待本单结账与新工作区生效")
        success = False
        if self._begin_write("team_completion_started"):
            if not self.success_url:
                raise invalid("Team 缺少建单成功页地址")
            parts = urlsplit(self.success_url)
            query = {k: v[0] for k, v in parse_qs(parts.query).items()}
            for routes in ("authenticate", "business-checkout-success.route"):
                try:
                    self._app("GET", parts.path + ".data", params={**query, "_routes": routes},
                              checkout_view=False)
                except Exception:  # noqa: BLE001
                    logger.info("team_protocol_success_loader_failed routes=%s", routes)
                    break
            else:
                success = True
        else:
            success = True
        if success:
            try:
                response = self._app("GET", "/backend-api/accounts/business_workspace_provisioning",
                                     params={"checkout_session_id": self.checkout_id, "wait_ms": "25000"},
                                     checkout_view=False)
                provision = _json(response)
                workspace = str(provision.get("workspace_id") or "")
                if workspace:
                    self.workspace_id = workspace
                if str(provision.get("status") or "") != "succeeded":
                    self.context["team_workspace_id"] = self.workspace_id
                    return PaymentOutcome(state="pending", intent_status="succeeded",
                                          message="Team 付款已确认，等待本单工作区开通")
            except Exception as exc:  # noqa: BLE001
                logger.info("team_protocol_provisioning_failed err=%s", type(exc).__name__)
                self.context["team_workspace_id"] = self.workspace_id
                return PaymentOutcome(state="pending", intent_status="succeeded",
                                      message="Team 付款已确认，等待本单工作区开通")
            try:
                self.client.exchange_team_workspace(self.workspace_id)
            except DomainError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.info("team_protocol_exchange_failed err=%s", type(exc).__name__)
            parts = urlsplit(self.success_url or "")
            query = {k: v[0] for k, v in parse_qs(parts.query).items()}
            try:
                self._app("GET", parts.path, params={**query, "refresh_account": "true"},
                          checkout_view=False)
            except Exception:  # noqa: BLE001
                pass
        active = self._workspace_active()
        self.context["team_workspace_id"] = self.workspace_id
        self.context["team_subscription_active"] = active
        if active:
            return PaymentOutcome(state="paid", intent_status="succeeded", message="本单新 Team 工作区已生效")
        return PaymentOutcome(state="pending", intent_status="succeeded",
                              message="Team 付款已确认，等待本单结账与新工作区生效")

    def _declined(self, error: Dict[str, Any], intent: Dict[str, Any]) -> PaymentOutcome:
        code = str(error.get("code") or "")
        decline = str(error.get("decline_code") or "")
        logger.info("team_protocol_declined code=%s decline=%s charge=%s intent_status=%s",
                    code, decline, error.get("charge") or "", intent.get("status") or "")
        return PaymentOutcome(
            state="card_declined" if (code or decline) else "unknown",
            code=code or None, decline_code=decline or None,
            message=redact_sensitive(str(error.get("message") or "Stripe 未完成本次付款"))[:240],
            charge_id=str(error.get("charge") or "") or None,
            intent_status=str(intent.get("status") or "") or "requires_payment_method",
        )

    def _settle(self, payload: Dict[str, Any]) -> PaymentOutcome:
        if isinstance(payload.get("error"), dict):
            error = payload["error"]
            intent = error.get("payment_intent") if isinstance(error.get("payment_intent"), dict) else {}
            return self._declined(error, intent)
        status = str(payload.get("status") or "")
        if status == "succeeded":
            return self._complete()
        if status == "requires_action":
            return PaymentOutcome(state="challenge_required", intent_status=status,
                                  message="Team 原付款需要完成验证")
        if status in {"processing", "requires_capture"}:
            return PaymentOutcome(state="pending", intent_status=status, message="Team 原付款正在处理中")
        if status in {"requires_confirmation", "requires_payment_method"}:
            error = payload.get("last_payment_error") if isinstance(payload.get("last_payment_error"), dict) else {}
            if error:
                return self._declined(error, payload)
            return PaymentOutcome(state="pending", intent_status=status,
                                  message="Team 原 Intent 等待确认")
        if status in {"canceled", "cancelled"}:
            return PaymentOutcome(state="card_declined", intent_status=status,
                                  message="Team 原付款已取消")
        return PaymentOutcome(state="unknown", intent_status=status or None,
                              message="Team 原 Intent 状态待核实")

    def _status(self) -> PaymentOutcome:
        terminal = self.context.get("har_terminal_result")
        if isinstance(terminal, dict):
            fields = ("state", "message", "intent_status", "code", "decline_code", "charge_id")
            return PaymentOutcome(**{k: terminal.get(k) for k in fields if terminal.get(k)})
        if not self.intent_id:
            prepared = bool(self.expected_amount_minor == self.amount_minor and self.amount_verified
                            and self.ctoken and not self.context.get("token_started"))
            return PaymentOutcome(state="pending", resume_allowed=prepared,
                                  message="Team 原结账尚未提交付款")
        intent: Dict[str, Any] = {}
        try:
            intents = self.client.retrieve_stripe_intent(intent_id=self.intent_id,
                                                         client_secret=self.intent_secret,
                                                         publishable_key=self.publishable_key)
            if isinstance(intents, dict):
                intent = intents
        except Exception:  # noqa: BLE001
            intent = {}
        status = str(intent.get("status") or "")
        if not status:
            return PaymentOutcome(state="unknown", intent_status=self.context.get("har_intent_status"),
                                  message="Team 原 Intent 状态暂未核实，请继续查询原订单")
        self.context["har_intent_status"] = status
        if status == "succeeded":
            return self._complete()
        if status == "requires_action":
            return PaymentOutcome(state="challenge_required", intent_status=status,
                                  message="Team 原付款仍需继续验证")
        if status in {"processing", "requires_capture"}:
            return PaymentOutcome(state="pending", intent_status=status, message="Team 原付款正在处理中")
        error = intent.get("last_payment_error") if isinstance(intent.get("last_payment_error"), dict) else {}
        if error:
            return self._declined(error, intent)
        if status in {"requires_confirmation", "requires_payment_method"}:
            return PaymentOutcome(state="pending", intent_status=status, message="Team 原 Intent 等待首次确认")
        if status in {"canceled", "cancelled"}:
            return PaymentOutcome(state="card_declined", intent_status=status, message="Team 原付款已取消")
        return PaymentOutcome(state="unknown", intent_status=status, message="Team 原 Intent 状态待核实")

    # ── 主流程 ─────────────────────────────────────────────────────
    def pay(self) -> PaymentOutcome:
        self.stage = recovery_stage(self.context)
        try:
            result = self._pay()
        except DomainError as exc:
            declined = str(exc.code) == str(ErrorCode.PAYMENT_DECLINED)
            result = PaymentOutcome(state="card_declined" if declined else "unknown",
                                    code=str(exc.code), message=redact_sensitive(str(exc))[:240],
                                    intent_status=self.context.get("har_intent_status"))
        except Exception as exc:  # noqa: BLE001
            result = PaymentOutcome(state="unknown", message=redact_sensitive(str(exc))[:240],
                                    intent_status=self.context.get("har_intent_status"))
        if result.state in {"card_declined", "request_rejected", "integration_error"}:
            self.context["har_terminal_result"] = _outcome_dict(result, stage=self.stage)
        return result

    def _pay(self) -> PaymentOutcome:
        terminal = self.context.get("har_terminal_result")
        if isinstance(terminal, dict):
            fields = ("state", "message", "intent_status", "code", "decline_code", "charge_id")
            return PaymentOutcome(**{k: terminal.get(k) for k in fields if terminal.get(k)})
        page = self._read_checkout()
        quote = self._validate_page(page)
        self.amount_minor = quote["amount_minor"]
        self.amount_verified = True
        self._checkpoint()
        if self.read_only:
            return self._status()
        if self.context.get("app_confirmation_started") or self.intent_id:
            if not self.intent_id:
                return PaymentOutcome(state="unknown", message="Team 原商户确认结果待核实，请保留原结账")
            if self.context.get("stripe_confirmation_started"):
                return self._status()
            payload = self._intent_confirm()
            return self._settle(payload)
        if self.context.get("token_started") and not self.ctoken:
            return PaymentOutcome(state="unknown", message="Team 原支付方式准备结果待核实，请保留原结账")
        stopped = self._quote_guard()
        if stopped is not None:
            return stopped
        if str(page.get("status") or "") == "complete":
            return self._status()
        if str(page.get("status") or "") != "open" or str(page.get("payment_status") or "") != "unpaid":
            return PaymentOutcome(state="request_rejected", message="Team 原结账不处于可付款状态")
        self.stage = "checkout"
        if not (self.elements_session_id and self.customer_id and self.passive_captcha):
            self._elements()
        self._confirmation_token()
        self._sentinel("checkout_session_approval")
        self._sentinel("chatgpt_checkout")
        confirmed = self._app_confirm()
        if str(confirmed.get("status") or "").lower() != "success":
            return PaymentOutcome(state="request_rejected", message="Team 商户未接受本次结账确认")
        self._sentinel("checkout_session_approval")
        payload = self._intent_confirm()
        return self._settle(payload)


def _outcome_dict(result: PaymentOutcome, *, stage: str) -> Dict[str, Any]:
    payload = outcome(result.state, stage, result.message or "", intent_status=result.intent_status)
    if result.code:
        payload["code"] = result.code
    if result.decline_code:
        payload["decline_code"] = result.decline_code
    if result.charge_id:
        payload["charge_id"] = result.charge_id
    if result.payment_method_id:
        payload["payment_method_id"] = result.payment_method_id
    if result.resume_allowed:
        payload["resume_allowed"] = True
    if result.next_action:
        payload["next_action"] = result.next_action
    payload["stage"] = stage
    return payload


def run_team_payment(client: ChatGPTClient, context: Dict[str, Any], spec: Dict[str, Any], *,
                     card: Optional[Dict[str, str]] = None, billing: Optional[Dict[str, str]] = None,
                     read_only: bool = False) -> Dict[str, Any]:
    """同一个 `run_har_context` 契约的 Team 独立入口。"""
    try:
        binding = bind_team_spec(context, spec)
    except DomainError as exc:
        return outcome("unknown", recovery_stage(context), redact_sensitive(exc.message)[:240],
                       code=str(exc.code))
    terminal = context.get("har_terminal_result")
    if isinstance(terminal, dict):
        return dict(terminal)
    if (context.get("confirmation_token") or context.get("intent_id")) and context.get("har_write_tracking") != 1:
        context["app_confirmation_started"] = True
        if context.get("intent_id"):
            context["stripe_confirmation_started"] = True
    if context.get("confirmation_token"):
        context["token_started"] = True
    if context.get("intent_id"):
        context["app_confirmation_started"] = True
    stage = recovery_stage(context)
    country = str(spec.get("country") or (billing or {}).get("country") or "US").upper()
    try:
        if isinstance(client, ChatGPTClient):
            client.apply_region_defaults(country)
            if not read_only:
                client.preflight_browser()
        restore_account(client, str(spec.get("account_id") or ""))
    except DomainError as exc:
        payload = outcome("unknown", stage, redact_sensitive(exc.message)[:240],
                          code=str(exc.code), intent_status=context.get("har_intent_status"))
        payload["stage"] = stage
        return payload
    except Exception as exc:  # noqa: BLE001
        payload = outcome("unknown", stage, redact_sensitive(str(exc))[:240],
                          intent_status=context.get("har_intent_status"))
        payload["stage"] = stage
        return payload
    if client.account_id:
        context["account_id"] = client.account_id
    currency = str(spec.get("currency") or "USD").upper()
    engine = TeamPaymentProtocol(client=client, context=context, spec=spec, card=card, billing=billing,
                                 read_only=read_only)
    confirmed_amount = spec.get("expected_amount")
    if confirmed_amount is None:
        confirmed_amount = spec.get("amount")
    try:
        if confirmed_amount is not None:
            engine.expected_amount_minor = _minor(confirmed_amount, currency)
        result = engine.pay()
    except DomainError as exc:
        declined = str(exc.code) == str(ErrorCode.PAYMENT_DECLINED)
        payload = outcome("card_declined" if declined else "unknown", engine.stage,
                          redact_sensitive(exc.message)[:240], code=str(exc.code),
                          intent_status=context.get("har_intent_status"))
        payload["stage"] = engine.stage
        return payload
    except Exception as exc:  # noqa: BLE001
        payload = outcome("unknown", engine.stage, redact_sensitive(str(exc))[:240],
                          intent_status=context.get("har_intent_status"))
        payload["stage"] = engine.stage
        return payload
    finally:
        try:
            context["har_device"] = engine.device.to_dict()
            if engine.ctoken:
                context["confirmation_token"] = engine.ctoken
            if engine.intent_id:
                context["intent_id"] = engine.intent_id
                context["intent_secret"] = engine.intent_secret
            if engine.amount_verified:
                context["amount_minor"] = engine.amount_minor
                context["quoted"] = True
                context["amount"] = Decimal(engine.amount_minor) / _factor(currency)
                context["currency"] = currency
            if engine.customer_id:
                context["customer_id"] = engine.customer_id
            pm = (engine.raw or {}).get("payment_method_id")
            if pm:
                context["payment_method_id"] = pm
            context["har_stage"] = engine.stage
            if engine.confirmed:
                context["app_confirmation_started"] = True
            engine._checkpoint_context()
        except Exception:  # noqa: BLE001
            pass
        engine.close()
    payload = _outcome_dict(result, stage=engine.stage)
    if result.state in {"card_declined", "request_rejected", "integration_error"}:
        context["har_terminal_result"] = dict(payload)
    if result.state == "paid":
        context["team_workspace_id"] = engine.workspace_id
        context["team_subscription_active"] = True
    return payload
