"""订单：粘贴 session → 生成结账 → 用浏览器 PaymentMethod 开通。"""

from __future__ import annotations

import os

import asyncio
import httpx
import hashlib
import hmac
import json
import logging
import re
import time
from decimal import Decimal
from secrets import token_bytes
from weakref import WeakValueDictionary
from typing import Annotated, Any, Optional

from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Response, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from gss_contracts import (
    AccountSource,
    BillingMode,
    CardSource,
    CheckoutResult,
    Job,
    Mode,
    ModeValidationError,
    Order,
    OrderStatus,
    Plan,
)
from gss_contracts.errors import DomainError, ErrorCode
from gss_checkout.team_billing import TeamBilling
from gss_core.config import load_settings, use_fake_adapters
from gss_core.countries import is_supported, normalize_country
from gss_core.plus_protocol import PlusProtocol
from gss_core.plus_har_protocol import PlusHarProtocol
from gss_core.stripe_protocol import StripeProtocol, PaymentOutcome
from gss_core.proxies import align_proxy_region, configured_proxy, session_proxy
from gss_core.redaction import redact_sensitive
from gss_core.chatgpt import ChatGPTClient, _processor_from_checkout_url
from gss_core.session_token import (
    email_from_access_token,
    parse_session,
    parse_session_bundle,
)
from gss_core.vault import OrderSecrets, vault
from gss_core.saved_cards import verification_session
from gss_core.saved_card_protocol import _minor
from gss_orchestrator.pipeline import apply_payment_result, assert_deliverable

from ..runtime import build_pipeline
from ..schemas import (
    BillingIn,
    CardIn,
    ErrorOut,
    ModeIn,
    OrderCreateRequest,
    OrderOut,
    OrderPayRequest,
    SubscriptionOut,
)
from ..store import store
from ..team_orders import (
    _require_key as require_team_key,
    create_team_order, lookup_team_attempt, restore_team_order, verify_team_order, team_order_terms,
)
from .events import notify_order_update

router = APIRouter(prefix="/api", tags=["orders"])
logger = logging.getLogger("gss.orders")
_order_locks: dict[str, asyncio.Lock] = {}
_creation_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
_request_identity_key = token_bytes(32)


def _team_request_identity(payload: OrderCreateRequest) -> str:
    # Bind retries without retaining a second copy of account credentials in the order store.
    value = ("login:" + payload.session_login_id if payload.session_login_id
             else "session:" + str(payload.session or "").strip())
    return hmac.new(_request_identity_key, value.encode(), hashlib.sha256).hexdigest()


def _assert_saved_card_resolved(secrets: OrderSecrets) -> None:
    context = secrets.saved_card_context
    if context and context.get("protocol_flow"):
        raise HTTPException(409, "本订单已进入协议绑卡支付，请使用协议状态查询")
    if context and context.get("state") not in {"saved", "checkout_ready", "canceled"}:
        raise HTTPException(409, "请先完成保存卡片的验证与账号同步，再提交付款")


def _verify_saved_checkout(pipeline, secrets: OrderSecrets):
    client = ChatGPTClient.from_raw_session(secrets.session, proxy=secrets.proxy or None)
    client.timeout = 30.0
    try:
        session = verification_session(client, secrets.saved_card_context["account_id"])
    finally:
        client.close()
    # The upstream account adapter uses blocking HTTP; keep the entire lookup off the API loop.
    return session, asyncio.run(pipeline.verify(session=session))


def _to_mode(mode_in: ModeIn) -> Mode:
    return Mode(
        account_source=AccountSource(mode_in.account_source),
        card_source=CardSource(mode_in.card_source),
        billing_mode=BillingMode(mode_in.billing_mode),
        risk_acknowledged=mode_in.risk_acknowledged,
    )


def _to_out(order: Order) -> OrderOut:
    view = store.view(order.id)
    subscription = None
    if view.subscription is not None:
        subscription = SubscriptionOut(
            active=view.subscription.active,
            expires_at=view.subscription.expires_at.isoformat() if view.subscription.expires_at else None,
            channel=view.subscription.channel,
        )
    # 账户邮箱：从 vault 里的 accessToken 现解一次，失败留空由前端兜底
    session_email = ""
    try:
        _sec = vault.get(order.id)
        if _sec and _sec.session:
            session_email = email_from_access_token(parse_session(_sec.session))
    except Exception:
        session_email = ""

    team_terms = view.team_requested_terms
    return OrderOut(
        id=order.id,
        status=str(order.status),
        plan=str(order.plan),
        billing_country=order.billing_country,
        mode=ModeIn(
            account_source=str(order.mode.account_source),
            card_source=str(order.mode.card_source),
            billing_mode=str(order.mode.billing_mode),
            risk_acknowledged=order.mode.risk_acknowledged,
        ),
        checkout_url=view.checkout_url,
        publishable_key=view.publishable_key,
        customer_session_client_secret=view.customer_session_client_secret,
        amount=view.amount if view.amount is not None else (str(order.amount) if order.amount is not None else None),
        currency=view.currency,
        billing=view.billing,
        last_error=view.last_error,
        quote_error=view.quote_error,
        next_action=view.next_action,
        subscription=subscription,
        checkout_kind=view.checkout_kind,
        checkout_flow=view.checkout_flow,
        team_quote=view.team_quote,
        team_promo_requested=bool(team_terms.promo_code) if team_terms is not None else None,
        seat_quantity=view.seat_quantity,
        workspace_name=view.workspace_name,
        promo_code=view.promo_code,
        promo_campaign_id=view.promo_campaign_id,
        price_interval=view.price_interval,
        confirm_return_url=view.confirm_return_url,
        session_email=session_email or None,
    )


def _error(status_code: int, code: ErrorCode, message: str) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail=ErrorOut(code=str(code), message=message).model_dump(),
    )


def _from_domain(exc: DomainError) -> HTTPException:
    status_code = status.HTTP_400_BAD_REQUEST
    if exc.code in {ErrorCode.INVALID_SESSION, ErrorCode.SESSION_EXPIRED}:
        status_code = status.HTTP_401_UNAUTHORIZED
    return _error(status_code, exc.code, exc.message)


_PROXY_ERR_HINTS = (
    "SSL", "EOF", "ConnectError", "Connection closed", "CurlError",
    "TLS", "timed out", "Timeout", "reset by peer",
)


def _is_proxy_error(exc: Exception) -> bool:
    return any(k in str(exc) for k in _PROXY_ERR_HINTS)


async def _create_checkout_with_retry(pipeline, *, proxy: str, max_proxy_attempts: int = 3, **kwargs):
    """出口代理断连时换 SID 重试建单。

    返回 (checkout, 实际使用的 proxy)。调用方必须把返回的 proxy 存进 vault，
    否则支付会用回旧的（已失效的）出口，造成跨步骤指纹矛盾。
    """
    from gss_core.proxies import rotate_proxy_sid

    current = proxy
    last: Exception | None = None
    for attempt in range(max_proxy_attempts):
        try:
            checkout = await pipeline.create_checkout(proxy=current, **kwargs)
            return checkout, current
        except DomainError:
            raise
        except Exception as exc:  # noqa: BLE001
            if not _is_proxy_error(exc):
                raise
            last = exc
            if attempt == max_proxy_attempts - 1:
                break
            logger.info("checkout_proxy_retry attempt=%d", attempt + 1)
            current = rotate_proxy_sid(current) if current else current
            await asyncio.sleep(2)
    raise last if last else DomainError(
        ErrorCode.CHECKOUT_UPSTREAM_ERROR, "建单重试失败"
    )


@router.get("/team-billing")
async def team_billing_capability() -> dict[str, bool]:
    return {"available": TeamBilling.configured() is not None}


@router.get("/team-billing/order", response_model=OrderOut)
async def get_team_attempt(
    response: Response,
    idempotency_key: Annotated[Optional[str], Header(alias="Idempotency-Key")] = None,
) -> OrderOut:
    headers = {"Cache-Control": "private, no-store", "Vary": "Idempotency-Key"}
    order = await lookup_team_attempt(idempotency_key)
    if order is None:
        raise HTTPException(404, "尚未找到本次 Team 建单记录", headers=headers)
    response.headers.update(headers)
    return _to_out(order)


@router.get("/orders/attempt", response_model=OrderOut)
async def get_protocol_attempt(
    idempotency_key: Annotated[Optional[str], Header(alias="Idempotency-Key")] = None,
) -> OrderOut:
    key = require_team_key(idempotency_key)
    order = store.find_by_idempotency(key)
    if order is None or store.view(order.id).checkout_flow != "protocol":
        raise HTTPException(404, "原协议订单尚未找到")
    return _to_out(order)


@router.post(
    "/orders",
    status_code=status.HTTP_201_CREATED,
    response_model=OrderOut,
    responses={400: {"model": ErrorOut}, 401: {"model": ErrorOut}},
)
async def create_order(
    payload: OrderCreateRequest,
    idempotency_key: Annotated[Optional[str], Header(alias="Idempotency-Key")] = None,
) -> OrderOut:
    if payload.plan == Plan.TEAM.value:
        idempotency_key = require_team_key(idempotency_key)
    if idempotency_key:
        async with _creation_locks.setdefault(idempotency_key, asyncio.Lock()):
            if payload.plan == Plan.TEAM.value and payload.checkout_flow == "connector":
                return _to_out(await create_team_order(payload, idempotency_key))
            return await _create_session_order(payload, idempotency_key)
    return await _create_session_order(payload, idempotency_key)


async def _create_session_order(payload: OrderCreateRequest, idempotency_key: str | None) -> OrderOut:
    terms = team_order_terms(payload) if payload.plan == Plan.TEAM.value else None
    if terms is not None and payload.session_login_id and payload.session:
        raise HTTPException(400, "Team 建单请提交 session 或 session_login_id 其中一项")
    identity = _team_request_identity(payload) if terms is not None else None
    existing = store.find_by_idempotency(idempotency_key)
    if existing is not None:
        view = store.view(existing.id)
        if existing.plan is Plan.TEAM or terms is not None:
            if (existing.plan is not Plan.TEAM or terms is None or view.checkout_flow != "protocol"
                    or view.team_requested_terms != terms or view.team_request_identity != identity):
                raise HTTPException(409, "此幂等键已绑定另一笔订单、会话或 Team 套餐明细")
        return _to_out(existing)
    if payload.checkout_flow != "protocol":
        raise HTTPException(400, "此套餐使用协议结账")

    try:
        plan = Plan(payload.plan)
    except ValueError:
        raise _error(status.HTTP_400_BAD_REQUEST, ErrorCode.COMPLIANCE_BLOCKED, f"未知套餐: {payload.plan}")

    try:
        mode = _to_mode(payload.mode)
        mode.validate()
    except ModeValidationError as exc:
        try:
            code = ErrorCode(exc.code)
        except ValueError:
            code = ErrorCode.COMPLIANCE_BLOCKED
        raise _error(status.HTTP_400_BAD_REQUEST, code, exc.message)
    except ValueError as exc:
        raise _error(status.HTTP_400_BAD_REQUEST, ErrorCode.COMPLIANCE_BLOCKED, f"模式非法: {exc}")

    if mode.billing_mode is BillingMode.PROMO and not load_settings().enable_promo_mode:
        raise _error(status.HTTP_400_BAD_REQUEST, ErrorCode.COMPLIANCE_BLOCKED, "促销模式尚未启用")

    login_session = None
    if payload.session_login_id:
        from ..session_logins import resolve_session
        try:
            login_session = resolve_session(payload.session_login_id, normalize_country(payload.billing_country))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    if mode.account_source is AccountSource.CUSTOMER_SESSION and not payload.session and login_session is None:
        raise _error(
            status.HTTP_401_UNAUTHORIZED,
            ErrorCode.INVALID_SESSION,
            "请粘贴 ChatGPT session",
        )

    raw_session = login_session.session if login_session is not None else (payload.session or "").strip()
    try:
        bundle = parse_session_bundle(raw_session)
    except ValueError as exc:
        raise _error(status.HTTP_401_UNAUTHORIZED, ErrorCode.INVALID_SESSION, str(exc))
    
    country = normalize_country(payload.billing_country)
    if not is_supported(country):
        raise _error(status.HTTP_400_BAD_REQUEST, ErrorCode.COMPLIANCE_BLOCKED, f"不支持的地区: {payload.billing_country}")
    
    # 换 token 与后续提链、支付共用同一个出口（同一 sid），所以只算一次。
    exit_proxy = login_session.proxy if login_session is not None else align_proxy_region(
        session_proxy("checkout", country) or configured_proxy("checkout"), country,
    )

    # 只粘贴了 session token：先用本单出口换 accessToken，再按完整 session 继续。
    if not bundle.access_token and bundle.session_token:
        client = ChatGPTClient.from_raw_session(raw_session, proxy=exit_proxy)
        try:
            client.apply_region_defaults(country)
            await asyncio.to_thread(client.preflight_browser)
            refreshed = await asyncio.to_thread(client.refresh_session)
        except DomainError as exc:
            raise _from_domain(exc)
        except Exception as exc:
            logger.warning("session token 换取失败: %s", redact_sensitive(str(exc))[:200])
            refreshed = False
        finally:
            client.close()
        if not refreshed or not client.access_token:
            raise _error(
                status.HTTP_401_UNAUTHORIZED,
                ErrorCode.INVALID_SESSION,
                "session token 已失效或无法换取 accessToken，请重新导出 session",
            )
        bundle.access_token = client.access_token
        raw_session = json.dumps({
            "accessToken": client.access_token,
            "sessionToken": client.session_token,
            "deviceId": client.device_id,
            "sessionId": client.oai_session_id,
            "cookies": client.extra_cookies,
            "fingerprint": client.browser_identity,
        })
        logger.info("已从 session token 换取 accessToken")

    if not bundle.access_token:
        raise _error(status.HTTP_401_UNAUTHORIZED, ErrorCode.INVALID_SESSION, "JSON 中没有 accessToken")

    seats = terms.seat_quantity if terms is not None else 5
    if terms is not None and seats != 1 and os.environ.get("GSS_TEAM_ALLOW_MULTI_SEAT", "").strip() not in {"1", "true"}:
        raise _error(status.HTTP_400_BAD_REQUEST, ErrorCode.TEAM_SINGLE_SEAT_ONLY,
                     "Team 付款只允许单席位，请按 1 席位下单")
    workspace = terms.workspace_name if terms is not None else str(payload.workspace_name or "").strip()
    promo_code = (terms.promo_code or "") if terms is not None else str(payload.promo_code or "").strip()
    promo_campaign_id = str(payload.promo_campaign_id or "").strip()
    interval = terms.price_interval if terms is not None else ("year" if str(payload.price_interval or "").lower() == "year" else "month")

    order = Order(
        idempotency_key=idempotency_key or "",
        plan=plan,
        billing_country=country,
        mode=mode,
        status=OrderStatus.CREATED,
    )
    store.create_order(order, idempotency_key)
    view = store.view(order.id)
    view.checkout_flow = "protocol"
    if terms is not None:
        view.team_requested_terms = terms
        view.team_request_identity = identity
        view.workspace_name, view.seat_quantity, view.price_interval = workspace, seats, interval
    store.add_job(Job(order_id=order.id, stage="checkout"))
    # 指纹 profile：与建单 client 用同一个 device_id 推导，保证全程一致
    try:
        from gss_core.chatgpt import _pick_profile as _pick_prof
        _dev = getattr(bundle, "device_id", "") or ""
        _profile = _pick_prof(_dev)
    except Exception:
        _profile = None
    vault.put(order.id, OrderSecrets(session=raw_session, proxy=exit_proxy or "",
                                  profile=_profile))
    # 建单重试可能换了 SID —— 用最终生效的出口覆盖，保证支付同出口

    pipeline = build_pipeline()
    try:
        checkout, exit_proxy = await _create_checkout_with_retry(
            pipeline,
            proxy=exit_proxy or "",
            max_proxy_attempts=1 if login_session is not None or terms is not None else 3,
            session=raw_session,
            plan=plan,
            billing_country=country,
            mode=mode,
            promo_code=promo_code,
            promo_campaign_id=promo_campaign_id,
            workspace_name=workspace,
            seat_quantity=seats,
            price_interval=interval,
        )
    except DomainError as exc:
        target = OrderStatus.UNKNOWN if terms is not None and exc.detail.get("checkout_submitted") is True else OrderStatus.REJECTED
        store.update_status(order.id, target)
        store.view(order.id).last_error = exc.message
        logger.info(
            "checkout_failed id=%s plan=%s country=%s error=%s",
            order.id,
            plan,
            country,
            exc.message,
        )
        if target is OrderStatus.UNKNOWN:
            recovery = getattr(exc, "checkout_recovery", None)
            if isinstance(recovery, CheckoutResult) and recovery.team_context:
                recovery.team_context["quote_recovery_pending"] = True
                _store_checkout(order, recovery, exit_proxy)
            checkout_id = exc.detail.get("checkout_session_id")
            if isinstance(checkout_id, str) and checkout_id.startswith("oaics_"):
                store.view(order.id).checkout_session_id = checkout_id
            raise _error(502, exc.code, exc.message)
        raise _from_domain(exc)
    except (Exception, asyncio.CancelledError) as exc:
        if terms is not None:
            # A worker may already have submitted checkout. Preserve this attempt; no POST replay.
            store.update_status(order.id, OrderStatus.UNKNOWN)
            view.last_error = "Team 建单响应中断，请查询本次订单；原建单请求保持原记录"
            if not isinstance(exc, asyncio.CancelledError):
                raise _error(502, ErrorCode.CHECKOUT_UPSTREAM_ERROR, view.last_error) from None
        raise

    _store_checkout(order, checkout, exit_proxy)
    view = store.view(order.id)
    view.promo_code = (promo_code or None) if terms is None else None
    view.promo_campaign_id = promo_campaign_id or None
    store.update_status(order.id, OrderStatus.PENDING_CHECKOUT)
    store.update_status(order.id, OrderStatus.AWAITING_PAYMENT)
    logger.info(
        "checkout_created id=%s plan=%s country=%s amount=%s currency=%s kind=%s seats=%s",
        order.id,
        plan,
        country,
        view.amount,
        view.currency,
        view.checkout_kind,
        view.seat_quantity,
    )

    if payload.payment_method_token:
        return await pay_order(order.id, OrderPayRequest(payment_method_token=payload.payment_method_token))
    return _to_out(store.get_order(order.id))  # type: ignore[arg-type]


def _store_checkout(order: Order, checkout: CheckoutResult, fallback_proxy: str | None) -> None:
    """Keep native checkout evidence, including a recoverable quote interruption."""
    view = store.view(order.id)
    view.checkout_url = checkout.checkout_url
    view.checkout_session_id = checkout.checkout_session_id
    view.publishable_key = checkout.publishable_key
    view.customer_session_client_secret = checkout.customer_session_client_secret
    view.billing = dict(checkout.billing or {})
    view.amount = str(checkout.amount) if checkout.amount is not None else None
    view.currency = checkout.currency
    view.checkout_kind = checkout.checkout_kind or "custom"
    view.confirm_return_url = checkout.confirm_return_url or None
    order.amount = checkout.amount
    secrets = vault.get(order.id)
    if secrets is not None:
        secrets.checkout_session_id = checkout.checkout_session_id or ""
        secrets.publishable_key = checkout.publishable_key or ""
        secrets.account_id = checkout.account_id or secrets.account_id
        secrets.team_context = checkout.team_context
        secrets.billing = dict(checkout.billing or {})
        secrets.proxy = checkout.effective_proxy if checkout.effective_proxy is not None else fallback_proxy or ""
        if checkout.refreshed_session:
            secrets.session = checkout.refreshed_session
        vault.put(order.id, secrets)


async def _mark_delivered(order_id: str) -> None:
    """扣款成功后直接推进到 delivered，并清掉内存里的 session。"""
    current = store.get_order(order_id)
    if current is not None and current.status is OrderStatus.VERIFYING:
        store.update_status(order_id, OrderStatus.ACTIVE)
    current = store.get_order(order_id)
    if current is not None and current.status is OrderStatus.ACTIVE:
        store.update_status(order_id, OrderStatus.DELIVERED)
    store.view(order_id).last_error = None
    store.view(order_id).next_action = None
    vault.drop(order_id)
    await notify_order_update(order_id, OrderStatus.DELIVERED, {"payment_confirmed": True})


@router.post(
    "/orders/{order_id}/pay",
    response_model=OrderOut,
    responses={400: {"model": ErrorOut}, 401: {"model": ErrorOut}, 404: {"model": ErrorOut}},
)
async def pay_order(order_id: str, payload: OrderPayRequest) -> OrderOut:
    async with _order_locks.setdefault(order_id, asyncio.Lock()):
        return await _pay_order(order_id, payload)


async def _pay_order(order_id: str, payload: OrderPayRequest) -> OrderOut:
    order = store.get_order(order_id)
    if order is None:
        raise _error(status.HTTP_404_NOT_FOUND, ErrorCode.COMPLIANCE_BLOCKED, "订单不存在")
    if order.plan is Plan.TEAM:
        message = ("请使用本单协议付款入口 bind-and-pay-protocol" if store.view(order_id).checkout_flow == "protocol"
                   else "请查询此 Team 账单连接器订单")
        raise HTTPException(409, message)
    if order.status in {OrderStatus.DELIVERED, OrderStatus.ACTIVE}:
        return _to_out(order)
    if order.status is not OrderStatus.AWAITING_PAYMENT:
        raise HTTPException(409, "支付已提交，请查询状态，不要重复确认")
    secrets = vault.get(order_id)
    if secrets is None:
        raise _error(status.HTTP_401_UNAUTHORIZED, ErrorCode.SESSION_EXPIRED, "session 已过期，请重新提交")
    _assert_saved_card_resolved(secrets)
    if payload.billing is not None:
        custom = {k: v.strip() for k, v in payload.billing.model_dump().items()}
        custom["country"] = custom["country"].upper()
        # order.billing_country 是创建结账的地区（决定币种）；
        # custom.country 是支付账单国家，独立用于 PaymentMethod 和 Stripe tax_region。
        secrets.billing = custom
        vault.put(order_id, secrets)

    view = store.view(order_id)
    if payload.billing is not None:
        view.billing = dict(secrets.billing)
    pipeline = build_pipeline()
    store.update_status(order_id, OrderStatus.PAYING)
    try:
        payment = await pipeline.pay(
            checkout_url=view.checkout_url or "",
            country=order.billing_country,
            mode=order.mode,
            payment_method_token=payload.payment_method_token,
            session=secrets.session,
            checkout_session_id=view.checkout_session_id or secrets.checkout_session_id,
            publishable_key=view.publishable_key or secrets.publishable_key,
            checkout_proxy=secrets.proxy or None,
            approve_proxy=secrets.proxy or None,
            billing=secrets.billing or None,
            plan=str(order.plan), team_context=secrets.team_context,
            checkout_kind=view.checkout_kind,
            passive_captcha_token=payload.passive_captcha_token, rv_timestamp=payload.rv_timestamp,
        )
    except DomainError as exc:
        failed_status = OrderStatus.FAILED
        store.update_status(order_id, failed_status)
        view.last_error = exc.message
        logger.info(
            "pay_failed id=%s country=%s error=%s",
            order_id,
            order.billing_country,
            exc.message,
        )
        # SSE 通知：支付失败
        await notify_order_update(order_id, failed_status, {"error": exc.message})
        raise _from_domain(exc)

    new_status = apply_payment_result(OrderStatus.PAYING, payment.status)
    store.update_status(order_id, new_status)
    view.next_action = payment.next_action
    view.last_error = None if payment.status.value == "succeeded" else payment.message
    logger.info(
        "pay_finished id=%s country=%s payment=%s order=%s error=%s",
        order_id,
        order.billing_country,
        payment.status,
        new_status,
        view.last_error or "",
    )
    
    # SSE 通知：支付状态更新
    await notify_order_update(order_id, new_status, {"payment_status": payment.status.value})

    if new_status is OrderStatus.VERIFYING:
        # 业务规则：扣款成功即视为开通成功。订阅查询只作为附带信息，失败或尚未生效都不影响结果。
        try:
            info = await pipeline.verify(session=secrets.session)
            view.subscription = info
        except DomainError as exc:
            logger.warning("verify_after_pay_failed id=%s error=%s", order_id, redact_sensitive(exc.message)[:200])
        await _mark_delivered(order_id)
    return _to_out(store.get_order(order_id))  # type: ignore[arg-type]


@router.post(
    "/orders/{order_id}/verify",
    response_model=OrderOut,
    responses={401: {"model": ErrorOut}, 404: {"model": ErrorOut}},
)
async def verify_order(
    order_id: str, paid: bool = False,
    idempotency_key: Annotated[Optional[str], Header(alias="Idempotency-Key")] = None,
) -> OrderOut:
    order = store.get_order(order_id)
    if order is None:
        restored = await restore_team_order(order_id, idempotency_key)
        if restored is None:
            raise _error(status.HTTP_404_NOT_FOUND, ErrorCode.COMPLIANCE_BLOCKED, "订单不存在")
        return _to_out(restored)
    if order.status in {OrderStatus.ACTIVE, OrderStatus.DELIVERED}:
        return _to_out(order)
    async with _order_locks.setdefault(order_id, asyncio.Lock()):
        return await _verify_order(order_id, paid=paid)


async def _verify_order(order_id: str, paid: bool = False) -> OrderOut:
    order = store.get_order(order_id)
    if order is None:
        raise _error(404, ErrorCode.COMPLIANCE_BLOCKED, "订单不存在")
    if order.plan is Plan.TEAM:
        if store.view(order_id).checkout_flow == "protocol":
            from .protocol_cards import protocol_status
            result = await protocol_status(order_id)
            return result["order"]
        return _to_out(await verify_team_order(order))
    if order.status in {OrderStatus.ACTIVE, OrderStatus.DELIVERED}:
        return _to_out(order)
    secrets = vault.get(order_id)
    if secrets is None:
        raise _error(status.HTTP_401_UNAUTHORIZED, ErrorCode.SESSION_EXPIRED, "session 已过期，请重新提交")
    view = store.view(order_id)
    pipeline = build_pipeline()
    if secrets.saved_card_context:
        if secrets.saved_card_context.get("protocol_flow"):
            raise HTTPException(409, "本订单已进入协议绑卡支付，请使用协议状态查询")
        if secrets.saved_card_context.get("state") != "checkout_ready":
            raise HTTPException(409, "请先完成保存卡片并刷新结账链接，再查询订阅")
        # A status query before payment must leave this checkout available.
        try:
            refreshed_session, info = await asyncio.to_thread(_verify_saved_checkout, pipeline, secrets)
            secrets.session = refreshed_session
        except DomainError as exc:
            if exc.code in {ErrorCode.INVALID_SESSION, ErrorCode.SESSION_EXPIRED, ErrorCode.CHECKOUT_UPSTREAM_ERROR}:
                raise _from_domain(exc)
            view.last_error = "订阅状态暂未读到，请稍后重新查询"
            return _to_out(order)
        view.subscription = info
        if info.active:
            if order.status in {OrderStatus.AWAITING_PAYMENT, OrderStatus.REQUIRES_ACTION, OrderStatus.UNKNOWN}:
                store.update_status(order_id, OrderStatus.PAYING)
            if order.status is OrderStatus.PAYING:
                store.update_status(order_id, OrderStatus.VERIFYING)
            store.update_status(order_id, OrderStatus.ACTIVE)
            assert_deliverable(OrderStatus.ACTIVE, info)
            store.update_status(order_id, OrderStatus.DELIVERED)
            view.last_error = None
            vault.drop(order_id)
            await notify_order_update(order_id, OrderStatus.DELIVERED, {"subscription_active": True})
        else:
            view.last_error = "订阅尚未生效，请在新结账页面完成付款后重新查询"
        return _to_out(order)
    current = store.get_order(order_id)
    if current is not None and current.status in {OrderStatus.AWAITING_PAYMENT, OrderStatus.REQUIRES_ACTION, OrderStatus.UNKNOWN}:
        # 3DS 验证完成（或不确定态复查）后从这里继续往 verifying 推进。
        store.update_status(order_id, OrderStatus.PAYING)
    current = store.get_order(order_id)
    if current is not None and current.status is OrderStatus.PAYING:
        store.update_status(order_id, OrderStatus.VERIFYING)
    try:
        info = await pipeline.verify(session=secrets.session)
    except DomainError as exc:
        if exc.code in {ErrorCode.INVALID_SESSION, ErrorCode.SESSION_EXPIRED}:
            raise _from_domain(exc)
        # 上游查询暂时出错：保持当前状态返回，由前端稍后重查，不把已支付订单打成失败。
        logger.warning("verify_failed id=%s error=%s", order_id, redact_sensitive(exc.message)[:200])
        # A client-supplied paid flag is a hint, never proof of settlement.
        view.last_error = f"订阅状态查询失败，稍后会自动重试：{exc.message[:120]}"
        return _to_out(store.get_order(order_id))  # type: ignore[arg-type]
    view.subscription = info
    if info.active:
        store.update_status(order_id, OrderStatus.ACTIVE)
        assert_deliverable(OrderStatus.ACTIVE, info)
        store.update_status(order_id, OrderStatus.DELIVERED)
        view.last_error = None
        vault.drop(order_id)
        # SSE 通知：订阅激活并交付
        await notify_order_update(order_id, OrderStatus.DELIVERED, {"subscription_active": True})
    else:
        view.last_error = "订阅尚未生效，请稍后重试查询。"
        # SSE 通知：验证失败
        current_status = store.get_order(order_id)
        if current_status:
            await notify_order_update(order_id, current_status.status, {"subscription_active": False})
    return _to_out(store.get_order(order_id))  # type: ignore[arg-type]


@router.get(
    "/orders/{order_id}",
    response_model=OrderOut,
    responses={404: {"model": ErrorOut}},
)
async def get_order(
    order_id: str, idempotency_key: Annotated[Optional[str], Header(alias="Idempotency-Key")] = None,
) -> OrderOut:
    order = store.get_order(order_id) or await restore_team_order(order_id, idempotency_key)
    if order is None:
        raise _error(status.HTTP_404_NOT_FOUND, ErrorCode.COMPLIANCE_BLOCKED, "订单不存在")
    return _to_out(order)

# ── 纯协议支付（不依赖浏览器） ────────────────────────────────
class ProtocolStepsIn(BaseModel):
    """协议链路的可选环节。全部默认关闭 = 与 scripts/run_cards.py 一致的批量模式。"""

    fingerprint: bool = False   # m.stripe.com/6 × 4 指纹注册 + fetch_allowed_origins
    dwell: bool = False         # init 后停留 10–16s
    elements: bool = False      # elements/sessions
    tax_region: bool = False    # 提交 tax_region[country]


class ProtocolPayRequest(BaseModel):
    """协议支付的入参。

    两种取 pm_ 的方式，二选一：
      · card              服务端直接向 Stripe 提交卡号（全协议）
      · payment_method_id 浏览器 Stripe 输入框已换好的 pm_（混合模式）
        卡数据走 Stripe iframe，与真实用户一致，hCaptcha/Radar 判定更宽松。
    """
    card: Optional[CardIn] = None
    payment_method_id: Optional[str] = Field(default=None, max_length=80)
    billing: BillingIn
    proxy: Optional[str] = Field(default=None, max_length=300)
    publishable_key: Optional[str] = Field(default=None, max_length=120)
    steps: ProtocolStepsIn = ProtocolStepsIn()
    expected_amount: Optional[str] = Field(default=None, min_length=1, max_length=40)
    expected_currency: Optional[str] = Field(default=None, min_length=3, max_length=3)


def resolve_protocol_payment_method(payload: "ProtocolPayRequest") -> str:
    """校验 card / payment_method_id 只给一个，返回浏览器给的 pm_（没有就空串）。

    单独抽出来是为了能离线测：pay-protocol 本身会真的打 Stripe，集成测试不该碰。
    """
    pm_id = (payload.payment_method_id or "").strip()
    if not payload.card and not pm_id:
        raise HTTPException(400, "需要 card 或 payment_method_id 其一")
    if payload.card and pm_id:
        raise HTTPException(400, "card 与 payment_method_id 只能二选一")
    if pm_id and not pm_id.startswith("pm_"):
        raise HTTPException(400, "payment_method_id 格式不对（应以 pm_ 开头）")
    return pm_id


class ProtocolPayOut(BaseModel):
    """纯协议支付的结果。"""
    state: str
    code: Optional[str] = None
    decline_code: Optional[str] = None
    message: Optional[str] = None
    intent_status: Optional[str] = None
    charge_id: Optional[str] = None
    payment_method_id: Optional[str] = None


@router.post(
    "/orders/{order_id}/pay-protocol",
    response_model=ProtocolPayOut,
    responses={400: {"model": ErrorOut}, 404: {"model": ErrorOut},
               409: {"model": ErrorOut}, 502: {"model": ErrorOut}},
)
async def pay_order_protocol(order_id: str, payload: ProtocolPayRequest, background_tasks: BackgroundTasks) -> ProtocolPayOut | Response:
    order = store.get_order(order_id)
    # Plus 与 Pro 三档共用同一条 oaics_ 协议；Team 走同一入口。
    shared_protocol = order is not None and (order.plan is Plan.TEAM or (
        order.plan in {Plan.PLUS, Plan.PRO_LITE, Plan.PRO, Plan.PRO_MAX}
        and store.view(order_id).checkout_flow == "protocol"
        and payload.card is not None and not (payload.payment_method_id or "").strip()))
    if shared_protocol:
        if store.view(order_id).checkout_flow != "protocol":
            raise HTTPException(409, "请查询此 Team 账单连接器订单")
        if (order.plan is Plan.TEAM and (store.view(order_id).seat_quantity or 0) != 1
                and os.environ.get("GSS_TEAM_ALLOW_MULTI_SEAT", "").strip() not in {"1", "true"}):
            raise _error(status.HTTP_400_BAD_REQUEST, ErrorCode.TEAM_SINGLE_SEAT_ONLY,
                         "Team 付款只允许单席位，请按 1 席位下单")
        from .protocol_cards import BindProtocolRequest, bind_and_pay_protocol
        if payload.card is None or (payload.payment_method_id or "").strip():
            raise HTTPException(400, "协议付款需要 card 与 billing")
        if payload.proxy or payload.publishable_key:
            raise HTTPException(400, "协议付款复用原订单的连接和结账公钥")
        if payload.expected_amount is None or not payload.expected_currency:
            raise HTTPException(409, "请确认本单当前金额和币种后提交付款")
        result = await bind_and_pay_protocol(order_id, BindProtocolRequest(
            card=payload.card, billing=payload.billing,
            expected_amount=payload.expected_amount, expected_currency=payload.expected_currency,
        ), background_tasks)
        return JSONResponse(content=jsonable_encoder(result))
    async with _order_locks.setdefault(order_id, asyncio.Lock()):
        return await _pay_order_protocol(order_id, payload)


@router.get("/orders/{order_id}/pay-protocol")
async def get_pay_protocol_status(order_id: str) -> dict:
    from .protocol_cards import get_bind_protocol_status
    return await get_bind_protocol_status(order_id)


async def _pay_order_protocol(order_id: str, payload: ProtocolPayRequest) -> ProtocolPayOut:
    """纯 HTTP 协议完成 Stripe Checkout 支付，不需要浏览器。

    """
    order = store.get_order(order_id)
    if order is None:
        raise _error(status.HTTP_404_NOT_FOUND, ErrorCode.COMPLIANCE_BLOCKED, "订单不存在")
    if order.plan is Plan.TEAM:
        message = ("请使用本单协议付款入口 bind-and-pay-protocol" if store.view(order_id).checkout_flow == "protocol"
                   else "请查询此 Team 账单连接器订单")
        raise HTTPException(409, message)
    if order.status is not OrderStatus.AWAITING_PAYMENT:
        raise HTTPException(409, "支付已提交，请查询订单状态，不要重复确认")

    view = store.view(order_id)
    checkout_url = (getattr(view, "checkout_url", "") or "") if view else ""
    if not checkout_url:
        raise HTTPException(409, "订单缺少 checkout_url，请先创建结账")

    settings = load_settings()
    captcha_key = getattr(settings, "captcha_api_key", "") or ""
    captcha_url = getattr(settings, "captcha_api_url", "https://api.yescaptcha.com")
    # 出口按「用户选择的账单地区」自动对齐，并且每次支付用新的 SID：
    # 复用配置里固定的 SID 会一直撞同一个出口 IP，抽到坏 IP 时整单必挂。
    proxy = (
        payload.proxy
        or session_proxy("checkout", payload.billing.country)
        or align_proxy_region(configured_proxy("checkout"), payload.billing.country)
    )

    secrets = vault.get(order_id)
    if secrets is None:
        raise _error(401, ErrorCode.SESSION_EXPIRED, "订单凭证已过期，请重新创建结账")
    _assert_saved_card_resolved(secrets)
    session_raw = secrets.session or ""
    publishable_key = (
        (payload.publishable_key or "")
        or (getattr(view, "publishable_key", "") or "")
        or ((secrets.publishable_key if secrets else "") or "")
    )
    currency = (getattr(view, "currency", "") or "") or "USD"

    pm_id = resolve_protocol_payment_method(payload)
    card = payload.card.model_dump() if payload.card else {}
    billing = {k: (v or "").strip() for k, v in payload.billing.model_dump().items()}
    billing["country"] = (billing.get("country") or "US").upper()

    # custom checkout 的会话 id 有两种：oaics_（ChatGPT 内部）与 cs_live_（Stripe 自定义）。
    # 单看 URL 前缀会漏掉后者，所以以订单的 checkout_kind 为准。
    is_custom_checkout = (
        str(getattr(view, "checkout_kind", "") or "").lower() == "custom"
        or bool(re.search(r"oaics_[A-Za-z0-9]+", checkout_url))
    )

    har_checkout_id = str(getattr(view, "checkout_session_id", "") or "")
    use_har = is_custom_checkout and not pm_id and not har_checkout_id.startswith("cs_")
    confirmed_amount = payload.expected_amount if payload.expected_amount is not None else view.amount
    if use_har and (confirmed_amount is None or (payload.expected_currency
            and payload.expected_currency.upper() != currency.upper())):
        raise HTTPException(409, "请确认本单当前金额和币种后提交付款")

    def _run() -> PaymentOutcome:
        if use_har:
            # 协议模式：2026-10-29 HAR 逐请求复刻（指纹 + 遥测，设备每次随机）
            hp = PlusHarProtocol(
                session=session_raw, checkout_url=checkout_url,
                publishable_key=publishable_key, card=card, billing=billing,
                proxy=proxy, currency=currency,
                profile=getattr(secrets, "profile", None),
                customer_session_client_secret=(
                    getattr(view, "customer_session_client_secret", "") or ""),
                email=billing.get("email") or email_from_access_token(session_raw) or "",
                country=billing.get("country") or "",
                account_id=secrets.account_id,
                checkout_id=getattr(view, "checkout_session_id", "") or "",
                confirm_return_url=getattr(view, "confirm_return_url", "") or "",
            )
            try:
                hp.expected_amount_minor = _minor(confirmed_amount, currency)
                return hp.pay_from_url()
            finally:
                hp.close()
        if is_custom_checkout:
            # 输入框模式：浏览器已换好 pm_，服务端只做确认，不接触卡号
            pp = PlusProtocol(
                session=session_raw, checkout_url=checkout_url,
                publishable_key=publishable_key, card=card, billing=billing,
                proxy=proxy, currency=currency,
                profile=getattr(secrets, "profile", None),
            )
            pp.external_pm = pm_id
            try:
                return pp.pay_from_url()
            finally:
                pp.close()
        sp = StripeProtocol(
            proxy=proxy, captcha_key=captcha_key, captcha_url=captcha_url,
            card=card, billing=billing,
            profile=getattr(secrets, "profile", None),
            publishable_key=publishable_key,
        )
        # 默认全关（批量模式）；网页上勾选后逐项打开
        sp.step_fingerprint = payload.steps.fingerprint
        sp.step_dwell = payload.steps.dwell
        sp.step_elements = payload.steps.elements
        sp.step_tax_region = payload.steps.tax_region
        # 浏览器已经换好 pm_ 时复用它，服务端不再提交卡号
        sp.external_pm = pm_id
        try:
            return sp.pay_from_url(checkout_url)
        finally:
            sp.close()

    try:
        outcome = await asyncio.to_thread(_run)
    except DomainError as exc:
        raise _from_domain(exc)
    except Exception as exc:  # noqa: BLE001
        logger.warning("protocol_pay_failed id=%s error=%s", order_id, str(exc)[:200])
        raise _error(status.HTTP_502_BAD_GATEWAY, ErrorCode.CHECKOUT_UPSTREAM_ERROR, str(exc)[:200])

    logger.info(
        "protocol_pay id=%s state=%s decline=%s code=%s",
        order_id, outcome.state, outcome.decline_code, outcome.code,
    )
    return ProtocolPayOut(
        state=outcome.state, code=outcome.code,
        decline_code=outcome.decline_code, message=outcome.message,
        intent_status=outcome.intent_status, charge_id=outcome.charge_id,
        payment_method_id=outcome.payment_method_id,
    )

