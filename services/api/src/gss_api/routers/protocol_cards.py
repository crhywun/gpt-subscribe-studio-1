"""Single-order server-side card setup, checkout refresh, and payment protocol."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from decimal import Decimal, InvalidOperation
from secrets import token_bytes
from threading import Lock
from typing import Literal, Optional
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from gss_contracts import BillingMode, OrderStatus, Plan, SubscriptionInfo
from gss_contracts.errors import ErrorCode
from gss_core.chatgpt import ChatGPTClient
from gss_core.config import use_fake_adapters
from gss_core.checkout_protocol import run_checkout_protocol
from gss_core.chatgpt import _processor_from_checkout_url
from gss_core.vault import vault
from gss_core.checkout_telemetry import ObservedSession, enabled
from gss_core.plus_har_protocol import har_recovery_stage
from gss_core.har_telemetry import session_actor
from ..checkout_telemetry import schedule_delivery, state_for

from ..schemas import BillingIn, CardIn
from ..store import store
from .events import notify_order_update
from .orders import _error, _mark_delivered, _order_locks, _to_out

router = APIRouter(prefix="/api/orders", tags=["card-protocol"])


class BindProtocolRequest(BaseModel):
    card: CardIn = Field(repr=False)
    # Team 直接沿用建单时的免税州 billing；其他套餐仍由调用方提供。
    billing: Optional[BillingIn] = None
    expected_amount: str = Field(min_length=1, max_length=40)
    expected_currency: str = Field(min_length=3, max_length=3)
    attempt_id: UUID | None = None
    document_id: UUID | None = None


class BrowserSample(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    operation: Literal["submit_request", "status_request"]
    duration_ms: float = Field(ge=0, le=600000)
    time_origin_ms: float | None = Field(default=None, ge=0)
    resource_timing: dict[str, float] | None = Field(default=None, max_length=16)


class BrowserReport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    effectiveDirective: str = Field(pattern=r"^[a-z-]{1,80}$")
    documentURL: str = Field(default="", max_length=2048)
    blockedURL: str = Field(default="", max_length=2048)
    disposition: Literal["report", "enforce"] = "report"


class CheckoutEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Literal["page_shown", "billing_completed", "payment_method_completed", "submit", "result_shown", "browser_sample", "browser_report"]
    event_id: UUID
    document_id: UUID
    attempt_id: UUID | None = None
    revision: int = Field(default=0, ge=0, le=1000000)
    observed_at_ms: int | None = Field(default=None, ge=0, le=100000000000000)
    billing_country: str | None = Field(default=None, pattern=r"^[A-Z]{2}$")
    sample: BrowserSample | None = None
    report: BrowserReport | None = None


class CheckoutEvents(BaseModel):
    model_config = ConfigDict(extra="forbid")
    events: list[CheckoutEvent] = Field(min_length=1, max_length=32)


def _is_session_error(message: str) -> bool:
    """会话类报错：这类信息不该覆盖真实的支付结论。"""
    text = str(message or "")
    return any(marker in text for marker in ("Session 无效", "会话已失效", "session 已过期", "已过期"))


def _run(secrets, context, spec, *, card=None, billing=None, read_only=False):
    guard = context["operation_lock"]
    if not guard.acquire(blocking=False):
        return {"state": "pending", "stage": har_recovery_stage(context),
                "message": "原协议请求仍在处理，请查询协议状态", "intent_status": "processing"}
    try:
        client = ChatGPTClient.from_raw_session(secrets.session, proxy=secrets.proxy or None)
        client.timeout = 45.0
        try:
            telemetry = context.get("runtime_telemetry")
            if telemetry is not None and enabled():
                telemetry.configure(identity={**session_actor(client.access_token),
                    "account_id": client.account_id, "device_id": getattr(client, "device_id", "")})
                for attr in ("_http", "_stripe_http"):
                    session = getattr(client, attr, None)
                    if session is not None and not isinstance(session, ObservedSession):
                        setattr(client, attr, ObservedSession(session, telemetry))
            result = run_checkout_protocol(client, context, spec, card=card, billing=billing, read_only=read_only)
            if telemetry is not None and enabled():
                telemetry.result(result["state"], result["stage"])
            return result
        finally:
            client.close()
    finally:
        guard.release()


def _protocol_order(order_id: str):
    order = store.get_order(order_id)
    if order is None or order.plan not in {Plan.PLUS, Plan.PRO_LITE, Plan.PRO, Plan.PRO_MAX, Plan.TEAM}:
        raise HTTPException(404, "协议订单不存在")
    if order.plan is Plan.TEAM and store.view(order_id).checkout_flow != "protocol":
        raise HTTPException(409, "此 Team 订单由账单连接器处理，请查询原订单")
    return order


def _cached(order_id: str) -> dict | None:
    order = _protocol_order(order_id)
    view = store.view(order_id)
    if order.status in {OrderStatus.ACTIVE, OrderStatus.DELIVERED, OrderStatus.FAILED}:
        result = dict(view.protocol_saved_result or {})
        if not result:
            raise HTTPException(409, "订单已有最终结果，请查询原订单")
        return {**result, "order": _to_out(order)}
    return None


def _context(order_id: str, *, start: bool):
    order = _protocol_order(order_id)
    secrets = vault.get(order_id)
    if secrets is None:
        raise _error(401, ErrorCode.SESSION_EXPIRED, "订单凭证已过期，请重新创建订单")
    context = secrets.saved_card_context
    if context and (not context.get("protocol_flow") or context.get("protocol_kind") != "checkout_v2"):
        raise HTTPException(409, "本订单已开始旧版绑卡流程，请核对原结果；新建订单才使用当前直付协议")
    recover_quote = (not start and order.plan is Plan.TEAM and order.status is OrderStatus.UNKNOWN
                     and (secrets.team_context or {}).get("quote_recovery_pending") is True)
    if not context and (start or recover_quote):
        if start and order.status is not OrderStatus.AWAITING_PAYMENT:
            raise HTTPException(409, "订单已提交，请先查询状态")
        context = {"protocol_flow": True, "protocol_kind": "checkout_v2", "state": "preparing", "request_key": token_bytes(32), "operation_lock": Lock()}
        if recover_quote:
            context["creation_recovery"] = True
        secrets.saved_card_context = context
    return order, secrets, store.view(order_id), context


def _spec(order, view, secrets, payload=None):
    return {
        "plan": str(order.plan),
        "team_terms": view.team_requested_terms.model_dump(exclude_none=True) if view.team_requested_terms else None,
        "team_context": secrets.team_context,
        "account_id": secrets.account_id, "country": order.billing_country,
        "promo": order.mode.billing_mode is BillingMode.PROMO,
        "promo_code": view.promo_code or "", "promo_campaign_id": view.promo_campaign_id or "",
        "expected_amount": payload.expected_amount if payload else view.amount,
        "expected_currency": payload.expected_currency if payload else view.currency,
        "checkout_id": view.checkout_session_id or secrets.checkout_session_id,
        "checkout_url": view.checkout_url, "publishable_key": view.publishable_key or secrets.publishable_key,
        "amount": view.amount, "currency": view.currency,
        "customer_session_client_secret": view.customer_session_client_secret or "",
        "processor": _processor_from_checkout_url(view.checkout_url or ""),
        "confirm_return_url": view.confirm_return_url or "",
    }


async def _apply(order, secrets, view, context: dict, result: dict) -> dict:
    if context.get("quoted"):
        view.amount = str(context["amount"])
        view.currency = context["currency"]
        view.quote_error = None
        order.amount = context["amount"]
    if context.get("account_id"):
        secrets.account_id = context["account_id"]
    result = dict(result)
    if order.plan is Plan.TEAM:
        workspace = context.get("team_workspace_id")
        if workspace:
            view.team_workspace_id = workspace
        if "team_quote" in context:
            view.team_quote = context["team_quote"]
        if result["state"] == "paid":
            expected_workspace = (secrets.team_context or {}).get("workspace_id")
            if (not workspace or workspace != expected_workspace
                    or context.get("team_subscription_active") is not True):
                result.update(state="unknown", stage="payment", message="付款结果待核实：尚未确认本单 Team 工作区开通")
            else:
                view.subscription = SubscriptionInfo(active=True, channel="protocol", raw_kind="team")
                view.team_settled_intent_id = context.get("intent_id")
    telemetry = context.get("runtime_telemetry")
    if telemetry is not None and enabled():
        result["telemetry"] = telemetry.summary()
    result["payment_method_id"] = context.get("payment_method_id")
    view.protocol_saved_result = result
    if result["stage"] == "checkout" and result["state"] == "pending":
        if not context.get("creation_recovery") or context.get("quoted"):
            context.pop("creation_recovery", None)
            if secrets.team_context:
                secrets.team_context.pop("quote_recovery_pending", None)
            store.update_status(order.id, OrderStatus.AWAITING_PAYMENT)
    if result["stage"] == "payment":
        state = result["state"]
        if state == "paid":
            store.update_status(order.id, OrderStatus.PAYING)
            store.update_status(order.id, OrderStatus.VERIFYING)
            await _mark_delivered(order.id)
        elif state in {"card_declined", "request_rejected", "integration_error"}:
            store.update_status(order.id, OrderStatus.FAILED)
        elif state == "challenge_required":
            store.update_status(order.id, OrderStatus.REQUIRES_ACTION)
        elif state == "unknown":
            store.update_status(order.id, OrderStatus.UNKNOWN)
        elif context.get("app_confirmation_started"):
            target = OrderStatus.VERIFYING if order.plan is Plan.TEAM and result.get("intent_status") == "succeeded" else OrderStatus.PAYING
            store.update_status(order.id, target)
    if result["state"] != "paid":
        message = result.get("message")
        # 状态查询若因会话/网络问题失败，不能把上游真实的拒绝原因（blocked、卡被拒）冲掉。
        keep_previous = (
            _is_session_error(message)
            and bool(view.last_error)
            and not _is_session_error(view.last_error)
        )
        if not keep_previous:
            view.last_error = message
        view.next_action = result.get("next_action")
        await notify_order_update(order.id, order.status, {"protocol_stage": result["stage"], "protocol_state": result["state"]})
    return {**result, "order": _to_out(order)}


@router.post("/{order_id}/bind-and-pay-protocol")
async def bind_and_pay_protocol(order_id: str, payload: BindProtocolRequest, background_tasks: BackgroundTasks) -> dict:
    async with _order_locks.setdefault(order_id, asyncio.Lock()):
        cached = _cached(order_id)
        if cached:
            return cached
        if use_fake_adapters():
            raise HTTPException(409, "离线模式不会提交真实绑卡或付款请求")
        # Validate the quote before creating or mutating a binding context.
        order = store.get_order(order_id)
        view = store.view(order_id)
        try:
            amount = Decimal(payload.expected_amount)
            current_amount = Decimal(str(view.amount))
        except (InvalidOperation, ValueError):
            raise HTTPException(409, "尚未读到可确认的订单金额")
        if not amount.is_finite() or amount < 0 or amount != current_amount or payload.expected_currency.upper() != str(view.currency or "").upper():
            raise HTTPException(409, "订单报价已改变，请重新确认当前金额")
        from gss_core.team_payment_protocol import team_protocol_enabled
        stored_billing = dict(view.billing or {}) or dict(getattr(secrets, "billing", None) or {})
        if (order.plan is Plan.TEAM and team_protocol_enabled()
                and str(stored_billing.get("country") or "").strip()):
            # 独立 Team 协议：付款直接用建单 taxes 的那份 US 免税州地址（name 随机也照用）。
            billing = {key: str(stored_billing.get(key) or "").strip()
                       for key in ("email", "name", "line1", "city", "state", "postal_code", "country")}
        elif payload.billing is not None:
            billing = {key: value.strip() for key, value in payload.billing.model_dump().items()}
        else:
            raise HTTPException(400, "协议付款需要 card 与 billing")
        billing["country"] = billing["country"].upper()
        order, secrets, view, context = _context(order_id, start=True)
        card = payload.card.model_dump()
        request = json.dumps({"card": card, "billing": billing}, sort_keys=True, separators=(",", ":")).encode()
        fingerprint = hmac.new(context["request_key"], request, hashlib.sha256).digest()
        previous = context.get("request_fingerprint")
        if previous and not hmac.compare_digest(previous, fingerprint):
            raise HTTPException(409, "本订单已开始处理另一份支付资料，请查询原结果或重新创建订单")
        context["request_fingerprint"] = fingerprint
        context["protocol_billing"] = billing
        secrets.billing = billing
        view.billing = dict(billing)
        telemetry = state_for(order_id, view.checkout_session_id or secrets.checkout_session_id)
        context["runtime_telemetry"] = telemetry
        if enabled():
            continuing = bool(context.get("app_confirmation_started") or context.get("token_started") or context.get("confirmation_token")
                or (payload.attempt_id and str(payload.attempt_id) == telemetry.attempt_id))
            telemetry.begin_attempt(str(payload.attempt_id or ""), str(payload.document_id or ""), continuation=continuing)
        result = await asyncio.to_thread(_run, secrets, context, _spec(order, view, secrets, payload), card=card, billing=billing)
        result["telemetry"] = telemetry.summary()
        response = await _apply(order, secrets, view, context, result)
        schedule_delivery(background_tasks, telemetry, secrets)
        return response


@router.get("/{order_id}/bind-and-pay-protocol")
async def get_bind_protocol_status(order_id: str) -> dict:
    async with _order_locks.setdefault(order_id, asyncio.Lock()):
        return await protocol_status(order_id)


async def protocol_status(order_id: str) -> dict:
    """Read-only reconciliation; the caller holds the order lock."""
    cached = _cached(order_id)
    if cached:
        return cached
    order, secrets, view, context = _context(order_id, start=False)
    if not context:
        return {"state": "not_started", "stage": "checkout", "message": "协议流程尚未开始", "order": _to_out(order)}
    if use_fake_adapters():
        raise HTTPException(409, "离线模式不会查询真实支付上下文")
    result = await asyncio.to_thread(_run, secrets, context, _spec(order, view, secrets), read_only=True)
    return await _apply(order, secrets, view, context, result)


@router.post("/{order_id}/checkout-telemetry", status_code=202)
async def collect_checkout_telemetry(order_id: str, payload: CheckoutEvents, background_tasks: BackgroundTasks) -> dict:
    order = _protocol_order(order_id)
    view = store.view(order_id)
    secrets = vault.get(order_id)
    final = order.status in {OrderStatus.ACTIVE, OrderStatus.DELIVERED, OrderStatus.FAILED}
    if secrets is None and not final:
        raise HTTPException(401, "订单凭证已过期")
    telemetry = state_for(order_id, view.checkout_session_id or (secrets.checkout_session_id if secrets else ""))
    telemetry.configure(processor=_processor_from_checkout_url(view.checkout_url or ""))
    accepted = 0
    if enabled():
        paid = final and (view.protocol_saved_result or {}).get("state") == "paid"
        for event in payload.events:
            ids = {"event_id": str(event.event_id), "document_id": str(event.document_id)}
            if event.name == "browser_sample" and event.sample is not None:
                accepted += telemetry.browser_sample(event.sample.model_dump(exclude_none=True), **ids)
            elif event.name == "browser_report" and event.report is not None:
                accepted += telemetry.browser_report(event.report.model_dump(), event_id=ids["event_id"])
            else:
                accepted += telemetry.ui_event(event.name, **ids, attempt_id=str(event.attempt_id or ""),
                    revision=event.revision, paid=paid, billing_country=event.billing_country or "",
                    observed_at_ms=event.observed_at_ms)
        schedule_delivery(background_tasks, telemetry, secrets)
    return {"accepted": accepted, "telemetry": telemetry.summary()}
