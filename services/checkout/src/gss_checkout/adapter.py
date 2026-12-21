"""结账能力。独立实现，直接请求 ChatGPT，不依赖其它本地项目。"""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Iterable, List, Optional

from gss_contracts import (
    AdapterCapabilities,
    BillingMode,
    CheckoutRequest,
    CheckoutResult,
    Plan,
)
from gss_contracts.errors import DomainError, ErrorCode
from gss_core.billing import address_for
from gss_core.chatgpt import ChatGPTClient, clamp_team_seats
from gss_core.countries import country_codes, currency_for
from gss_core.proxies import align_proxy_region, configured_proxy, rotate_proxy_sid, session_proxy

logger = logging.getLogger("gss.checkout")
_STRIPE_PROXY_CHECK_URL = "https://api.stripe.com/v1/payment_methods"
_STRIPE_PROXY_CHECK_TIMEOUT = 8.0


def _probe_stripe_proxy(proxy: Optional[str], *, session: str, country: str,
                        timeout: float = _STRIPE_PROXY_CHECK_TIMEOUT) -> bool:
    """Probe the selected route with the exact frozen Team Session identity."""
    client = ChatGPTClient.from_raw_session(session, proxy=proxy)
    client.timeout = float(timeout)
    try:
        client.apply_region_defaults(country)
        # This local capability check precedes even the unauthenticated Stripe GET.
        # Identity errors retain their classification and never trigger SID rotation.
        client.preflight_browser()
        try:
            response = client.stripe_http.get(_STRIPE_PROXY_CHECK_URL, timeout=timeout)
        except DomainError:
            raise
        except Exception as exc:
            logger.warning("Team Stripe 代理预检失败 type=%s", type(exc).__name__)
            return False
        status = int(getattr(response, "status_code", 0) or 0)
        return 200 <= status < 500 and status != 407
    finally:
        client.close()


def _team_proxy_candidates(proxy: Optional[str]) -> Iterable[Optional[str]]:
    """返回原 SID 加最多两个新 SID，避免重复。"""
    yield proxy
    current = proxy or ""
    for _ in range(2):
        rotated = rotate_proxy_sid(current)
        if not rotated or rotated == current:
            break
        yield rotated
        current = rotated


_LIST_PRICE = {
    Plan.PLUS: Decimal("20.00"),
    Plan.GO: Decimal("8.00"),
    Plan.PRO_LITE: Decimal("100.00"),
    Plan.PRO: Decimal("200.00"),
    Plan.PRO_MAX: Decimal("500.00"),
    Plan.TEAM: Decimal("125.00"),
}


def _team_protocol_on() -> bool:
    try:
        from gss_core.team_payment_protocol import team_protocol_enabled
        return team_protocol_enabled()
    except Exception:  # noqa: BLE001
        return False



class CheckoutAdapterBase:
    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            source="self-contained chatgpt.com payments/checkout",
            license="MIT (this repository)",
            supports={
                "plans": [p.value for p in Plan],
                "billing_modes": [m.value for m in BillingMode],
                "countries": country_codes(),
            },
            failure_modes={
                "session_expired": "401 → 重新粘贴 session",
                "cloudflare_403": "被拦 → 换与账单国家一致的出口代理",
                "unusual_activity": "上游判定异常流量 → 换 SID 或同国家新 session",
                "sentinel_missing": "无法签发 Sentinel → 检查 Node 与出口代理",
            },
        )


@dataclass
class UpstreamCheckoutAdapter(CheckoutAdapterBase):
    """用客户 session 向 ChatGPT 创建结账会话，并取出 Stripe 公钥。"""

    timeout: int = 120
    require_fresh_session: bool = field(default_factory=lambda: os.getenv(
        "GSS_CHECKOUT_REQUIRE_FRESH_SESSION", "false"
    ).strip().lower() in {"1", "true", "yes"})

    async def create_checkout(self, req: CheckoutRequest) -> CheckoutResult:
        if not req.session:
            raise DomainError(ErrorCode.INVALID_SESSION, "缺少 session，无法创建结账")
        proxy = align_proxy_region(
            req.proxy or session_proxy("checkout", req.billing_country) or configured_proxy("checkout"),
            req.billing_country,
        )
        used_proxy = proxy
        created = None
        if req.plan is Plan.TEAM:
            # Freeze missing browser fields once before choosing an exit. The same
            # snapshot feeds probe, refresh/create, and the exported order handoff.
            bound_request = await asyncio.to_thread(self._freeze_team_identity, req, proxy)
            for candidate in _team_proxy_candidates(proxy):
                reachable = await asyncio.to_thread(
                    _probe_stripe_proxy,
                    candidate,
                    session=bound_request.session,
                    country=bound_request.billing_country,
                    timeout=_STRIPE_PROXY_CHECK_TIMEOUT,
                )
                if not reachable:
                    logger.warning("checkout_proxy_failed stage=team_stripe_precheck code=unreachable")
                    continue
                try:
                    created = await asyncio.to_thread(self._create, bound_request, candidate)
                    used_proxy = candidate
                    break
                except DomainError as exc:
                    recovery = getattr(exc, "checkout_recovery", None)
                    if recovery is not None:
                        exc.checkout_recovery = self._result(req, recovery, candidate)
                    if (exc.detail.get("checkout_submitted") is True
                            or exc.code is not ErrorCode.CHECKOUT_UPSTREAM_ERROR or "异常流量" not in str(exc)):
                        raise
                    logger.warning("checkout_proxy_failed stage=team_create code=unusual_activity")
                    continue
            if created is None:
                raise DomainError(
                    ErrorCode.CHECKOUT_UPSTREAM_ERROR,
                    "订单代理连接Stripe失败，未创建结账/未付款",
                )
        else:
            try:
                created = await asyncio.to_thread(self._create, req, proxy)
            except DomainError as exc:
                if exc.code is not ErrorCode.CHECKOUT_UPSTREAM_ERROR or "异常流量" not in str(exc):
                    raise
                rotated = rotate_proxy_sid(proxy or "")
                if not rotated or rotated == proxy:
                    raise
                created = await asyncio.to_thread(self._create, req, rotated)
                used_proxy = rotated
        return self._result(req, created, used_proxy)

    @staticmethod
    def _freeze_team_identity(req: CheckoutRequest, proxy: Optional[str]) -> CheckoutRequest:
        client = ChatGPTClient.from_raw_session(req.session, proxy=proxy)
        try:
            client.apply_region_defaults(req.billing_country)
            return replace(req, session=client.export_session())
        finally:
            client.close()

    @staticmethod
    def _result(req: CheckoutRequest, created, used_proxy: Optional[str]) -> CheckoutResult:
        amount = created.amount
        # Team uses the final checkout quote, including seats, interval and promotion.
        # Missing upstream totals stay unset.
        if amount is None and req.plan is not Plan.TEAM:
            amount = Decimal("0.00") if req.billing_mode is BillingMode.PROMO else _list_price(req)
        return CheckoutResult(
            checkout_url=created.checkout_url,
            plan=req.plan,
            currency=created.currency,
            amount=amount,
            upstream_request_id=created.checkout_session_id,
            checkout_session_id=created.checkout_session_id,
            publishable_key=created.publishable_key or None,
            customer_session_client_secret=created.customer_session_client_secret or None,
            billing=dict(getattr(created, "billing", None) or address_for(req.billing_country)),
            checkout_kind=created.checkout_kind or "custom",
            confirm_return_url=created.confirm_return_url or "",
            effective_proxy=used_proxy,
            refreshed_session=getattr(created, "refreshed_session", None),
            account_id=getattr(created, "account_id", None),
            team_context=getattr(created, "team_context", None),
        )

    def _create(self, req: CheckoutRequest, proxy: Optional[str]):
        client = ChatGPTClient.from_raw_session(req.session, proxy=proxy)
        client.timeout = float(self.timeout)
        try:
            apply_region = getattr(client, "apply_region_defaults", None)
            if callable(apply_region):
                apply_region(req.billing_country)
            preflight = getattr(client, "preflight_browser", None)
            if callable(preflight):
                preflight()
            try:
                refreshed = client.refresh_session()
            except DomainError:
                raise
            except Exception:
                if not self.require_fresh_session:
                    raise
                refreshed = False
            if self.require_fresh_session and refreshed is not True:
                reason = getattr(client, "_refresh_outcome", None)
                code = {
                    "missing_cookie": ErrorCode.INVALID_SESSION,
                    "empty_session": ErrorCode.SESSION_EXPIRED,
                }.get(reason, ErrorCode.CHECKOUT_UPSTREAM_ERROR)
                raise DomainError(
                    code, "建单前未能确认会话刷新成功，本次未提交结账。",
                    {"stage": "session_preflight", "checkout_submitted": False},
                )
            return client.create_checkout(
                plan=str(req.plan),
                country=req.billing_country,
                promo=req.billing_mode is BillingMode.PROMO,
                promo_code=req.promo_code,
                promo_campaign_id=req.promo_campaign_id,
                workspace_name=req.workspace_name,
                seat_quantity=req.seat_quantity,
                price_interval=req.price_interval,
                # One address for the tax quote and for every later request on
                # this order; a second random address would change the total.
                # Team 独立协议：12-18 抓包用 US 免税州地址一次到最终价。
                billing=(address_for("US") if req.plan is Plan.TEAM and _team_protocol_on()
                         else address_for(req.billing_country)),
            )
        finally:
            client.close()


@dataclass
class FakeCheckoutAdapter(CheckoutAdapterBase):
    calls: List[CheckoutRequest] = field(default_factory=list)

    async def create_checkout(self, req: CheckoutRequest) -> CheckoutResult:
        self.calls.append(req)
        currency = currency_for(req.billing_country)
        amount = Decimal("0.00") if req.billing_mode is BillingMode.PROMO else _list_price(req)
        team = req.plan is Plan.TEAM
        return CheckoutResult(
            checkout_url=(
                f"https://chatgpt.com/checkout/openai_llc/cs_test_fake_{len(self.calls)}"
                if team
                else f"https://chatgpt.com/checkout/fake/{len(self.calls)}"
            ),
            plan=req.plan,
            currency=currency,
            amount=amount,
            upstream_request_id="fake-checkout-req",
            checkout_session_id=(
                f"cs_test_fake_{len(self.calls)}" if team else f"oaics_fake_{len(self.calls)}"
            ),
            publishable_key="pk_test_fake" if team else None,
            billing=dict(address_for(req.billing_country)),
            checkout_kind="custom",
        )


def _list_price(req: CheckoutRequest) -> Decimal:
    if req.plan is Plan.TEAM:
        seats = clamp_team_seats(req.seat_quantity)
        return Decimal(str(25 * seats))
    return _LIST_PRICE.get(req.plan, Decimal("20.00"))


__all__ = ["CheckoutAdapterBase", "UpstreamCheckoutAdapter", "FakeCheckoutAdapter"]
