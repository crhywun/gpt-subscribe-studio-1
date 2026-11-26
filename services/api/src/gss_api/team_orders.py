"""Order-bound Team quotes and fulfillment, backed by the merchant's billing connector."""
from __future__ import annotations

import asyncio
from uuid import NAMESPACE_URL, uuid5
from weakref import WeakValueDictionary

from fastapi import HTTPException
from pydantic import ValidationError

from gss_checkout.team_billing import (
    BillingConflict, BillingOrderMissing, BillingPromoRejected, BillingUnavailable,
    InvalidReceipt, TeamBilling, TeamReceipt, TeamTerms,
)
from gss_contracts import Order, OrderStatus, Plan, SubscriptionInfo

from .routers.events import notify_order_update
from .schemas import ModeIn, OrderCreateRequest
from .store import OrderView, store


_PHASES = (OrderStatus.PENDING_CHECKOUT, OrderStatus.AWAITING_PAYMENT, OrderStatus.PAYING,
           OrderStatus.VERIFYING, OrderStatus.ACTIVE, OrderStatus.DELIVERED)
_SETTLED = {OrderStatus.DELIVERED, OrderStatus.FAILED, OrderStatus.REJECTED, OrderStatus.REFUNDED}
_create_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def _merchant_order_id(key: str) -> str:
    return str(uuid5(NAMESPACE_URL, "gss:team-checkout:" + key))


def _require_key(key: str | None) -> str:
    if not key or not key.strip() or len(key) > 128:
        raise HTTPException(400, "Team 订单需要 1 至 128 字符的 Idempotency-Key")
    return key


def _terms(order: Order, view: OrderView) -> TeamTerms:
    if view.team_requested_terms is not None:
        return view.team_requested_terms
    return TeamTerms(workspace_name=view.workspace_name, seat_quantity=view.seat_quantity,
                     price_interval=view.price_interval, billing_country=order.billing_country)


def _provider() -> TeamBilling:
    provider = TeamBilling.configured()
    if provider is None:
        raise HTTPException(503, "Team 账单服务尚未配置")
    return provider


async def _apply(order: Order, receipt: TeamReceipt, *, initial_view: OrderView | None = None) -> Order:
    view = initial_view if initial_view is not None else store.view(order.id)
    if receipt.order_id != order.id or receipt.terms != _terms(order, view):
        raise HTTPException(502, "Team 回执与当前订单或套餐明细不一致")
    if view.checkout_session_id and view.checkout_session_id != receipt.checkout_id:
        raise HTTPException(502, "Team 回执中的结账编号已改变")
    if view.team_checkout_kind_confirmed and receipt.checkout_kind and receipt.checkout_kind != view.checkout_kind:
        raise HTTPException(502, "Team 回执中的结账类型已改变")
    if view.team_workspace_id and receipt.workspace_id and view.team_workspace_id != receipt.workspace_id:
        raise HTTPException(502, "Team 回执中的工作区编号已改变")

    if receipt.payment_status == "open":
        target = OrderStatus.AWAITING_PAYMENT
    elif receipt.payment_status == "processing":
        target = OrderStatus.PAYING
    elif receipt.payment_status in {"paid", "no_payment_required"}:
        target = OrderStatus.DELIVERED if receipt.workspace_active else OrderStatus.VERIFYING
    else:
        target = OrderStatus.FAILED

    if order.status in _SETTLED:
        return order
    if target is OrderStatus.FAILED and order.status is OrderStatus.VERIFYING:
        raise HTTPException(502, "Team 回执与已确认的结算状态冲突")
    if target is not OrderStatus.FAILED and _PHASES.index(target) < _PHASES.index(order.status):
        return order  # Older snapshots must not reopen a settled checkout or replace its quote.
    # Keep the original create terms for retry identity while displaying the selection on the invoice.
    selection = receipt.checkout_selection
    seats = selection.seat_quantity if selection is not None else view.seat_quantity
    interval = selection.price_interval if selection is not None else view.price_interval
    if seats is None or (receipt.minimum_seats is not None and seats < receipt.minimum_seats) or (
        receipt.maximum_seats is not None and seats > receipt.maximum_seats
    ):
        raise HTTPException(502, "Team 报价席位数与可购范围不一致")
    if order.status is OrderStatus.VERIFYING and (seats, interval) != (view.seat_quantity, view.price_interval):
        raise HTTPException(502, "Team 回执与已结算的席位或周期不一致")
    if view.currency and receipt.currency and receipt.currency != view.currency:
        raise HTTPException(502, "Team 回执币种与原结账不一致")
    if order.status is OrderStatus.VERIFYING and receipt.amount is not None and order.amount != receipt.amount:
        raise HTTPException(502, "Team 回执金额与已确认的结算金额不一致")
    if view.team_settled_intent_id and receipt.payment_intent_id and view.team_settled_intent_id != receipt.payment_intent_id:
        raise HTTPException(502, "Team 回执与已确认的付款编号不一致")
    checkout_url = receipt.checkout_url or view.checkout_url
    checkout_kind = receipt.checkout_kind or view.checkout_kind
    if target is OrderStatus.AWAITING_PAYMENT and not checkout_url and checkout_kind != "custom":
        raise HTTPException(502, "Team 托管结账回执缺少付款链接")

    before = order.status
    if initial_view is not None:
        store.create_order(order, order.idempotency_key, view=initial_view)
    selection_changed = (view.seat_quantity, view.price_interval) != (seats, interval)
    view.seat_quantity, view.price_interval = seats, interval
    view.checkout_session_id = receipt.checkout_id
    if receipt.checkout_kind:
        view.checkout_kind = receipt.checkout_kind
        view.team_checkout_kind_confirmed = True
    if receipt.payment_status == "paid" and receipt.payment_intent_id:
        view.team_settled_intent_id = receipt.payment_intent_id
    view.team_workspace_id = receipt.workspace_id or view.team_workspace_id
    view.checkout_url = checkout_url if target is OrderStatus.AWAITING_PAYMENT else None
    if receipt.team_quote is not None:
        view.team_quote = receipt.team_quote.model_dump(mode="json")
    elif ("team_quote" in receipt.model_fields_set or receipt.payment_status == "open" or selection_changed
          or receipt.amount is None or receipt.amount != order.amount):
        view.team_quote = None
    order.amount = receipt.amount
    view.amount = format(receipt.amount, "f") if receipt.amount is not None else None
    view.currency = receipt.currency or view.currency
    view.last_error = None
    if target is OrderStatus.FAILED:
        store.update_status(order.id, target)
        view.last_error = "Team 结账已过期" if receipt.payment_status == "expired" else "Team 账单服务确认付款失败"
    else:
        for phase in _PHASES[_PHASES.index(before) + 1:_PHASES.index(target) + 1]:
            store.update_status(order.id, phase)
        if target in {OrderStatus.VERIFYING, OrderStatus.DELIVERED}:
            view.subscription = SubscriptionInfo(active=target is OrderStatus.DELIVERED,
                                                 channel=view.checkout_kind, raw_kind="team")
    if before is not order.status:
        await notify_order_update(order.id, order.status)
    return order


def team_order_terms(payload: OrderCreateRequest) -> TeamTerms:
    if payload.payment_method_token or payload.promo_campaign_id or payload.mode != ModeIn():
        raise HTTPException(400, "Team 建单只接受订单参数和显式优惠码")
    try:
        terms = TeamTerms(
            workspace_name=payload.workspace_name,
            seat_quantity=payload.seat_quantity if payload.seat_quantity is not None else 5,
            price_interval=payload.price_interval,
            billing_country=payload.billing_country,
            promo_code=payload.promo_code.strip() or None,
        )
    except ValidationError as exc:
        field = exc.errors(include_input=False)[0]["loc"][0]
        raise HTTPException(422, f"Team 订单字段无效：{field}") from None
    return terms


async def create_team_order(payload: OrderCreateRequest, key: str | None) -> Order:
    key = _require_key(key)
    terms = team_order_terms(payload)
    # Stable across worker restarts. The connector must also bind the initial terms to this ID.
    order_id = _merchant_order_id(key)
    async with _create_locks.setdefault(order_id, asyncio.Lock()):
        existing = store.find_by_idempotency(key)
        if existing is not None:
            if (existing.plan is not Plan.TEAM or store.view(existing.id).checkout_flow == "protocol"
                    or _terms(existing, store.view(existing.id)) != terms):
                raise HTTPException(409, "此幂等键已用于另一笔订单或不同的 Team 套餐明细")
            return existing
        try:
            receipt = await _provider().checkout(order_id, terms)
        except BillingConflict:
            raise HTTPException(409, "账单服务已将此订单号绑定到不同的套餐明细") from None
        except BillingPromoRejected:
            raise HTTPException(422, "账单服务未接受此优惠码") from None
        except InvalidReceipt:
            raise HTTPException(502, "Team 建单回执缺少有效的结账信息") from None
        except BillingUnavailable:
            raise HTTPException(503, "Team 建单回执暂不可用，请保留本次订单参数并重试") from None
        if store.find_by_idempotency(key) is not None:
            raise HTTPException(409, "此幂等键已用于另一笔订单")
        return await _store_first_receipt(order_id, key, terms, receipt)


async def _store_first_receipt(order_id: str, key: str, terms: TeamTerms, receipt: TeamReceipt) -> Order:
    order = Order(
        id=order_id, idempotency_key=key, plan=Plan.TEAM,
        billing_country=terms.billing_country, status=OrderStatus.PENDING_CHECKOUT,
    )
    view = OrderView(
        checkout_kind=receipt.checkout_kind or "hosted", checkout_flow="connector", workspace_name=terms.workspace_name,
        team_requested_terms=terms, seat_quantity=terms.seat_quantity, price_interval=terms.price_interval,
    )
    return await _apply(order, receipt, initial_view=view)


async def _lookup(order_id: str) -> TeamReceipt | None:
    try:
        return await _provider().checkout(order_id)
    except BillingOrderMissing:
        return None
    except InvalidReceipt:
        raise HTTPException(502, "Team 账单回执的字段无效") from None
    except BillingUnavailable:
        raise HTTPException(503, "暂未取得 Team 账单回执，请稍后查询原订单") from None


async def lookup_team_attempt(key: str | None) -> Order | None:
    """Find a checkout when the browser lost the creation response and only has its key."""
    key = _require_key(key)
    return await restore_team_order(_merchant_order_id(key), key)


async def restore_team_order(order_id: str, key: str | None) -> Order | None:
    """Rebuild an evicted order from the merchant ledger when the original key matches."""
    if not key or len(key) > 128 or order_id != _merchant_order_id(key):
        return None
    async with _create_locks.setdefault(order_id, asyncio.Lock()):
        existing = store.find_by_idempotency(key) or store.get_order(order_id)
        if existing is not None:
            if existing.plan is Plan.TEAM and existing.id == order_id and existing.idempotency_key == key:
                return existing
            return None
        receipt = await _lookup(order_id)
        if receipt is None:
            return None
        if store.find_by_idempotency(key) is not None:
            raise HTTPException(409, "此幂等键已用于另一笔订单")
        return await _store_first_receipt(order_id, key, receipt.terms, receipt)


async def verify_team_order(order: Order) -> Order:
    if order.status in _SETTLED:
        return order
    if not order.idempotency_key or order.id != _merchant_order_id(order.idempotency_key):
        raise HTTPException(409, "此历史 Team 订单未绑定到当前账单服务")
    receipt = await _lookup(order.id)
    if receipt is None:
        raise HTTPException(502, "账单服务未找到已登记的 Team 订单")
    return await _apply(order, receipt)
