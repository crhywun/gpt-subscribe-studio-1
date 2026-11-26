"""Team billing. The configured merchant connector owns checkout and settlement."""
from __future__ import annotations

import os
from decimal import Decimal
from typing import Annotated, Any, Literal
from unicodedata import category
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from gss_core.countries import is_supported, normalize_country

from .team_native import normalize_team_receipt


class TeamSelection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    seat_quantity: int = Field(strict=True, ge=1, le=999)
    price_interval: Literal["month", "year"]


class TeamTerms(TeamSelection):
    model_config = ConfigDict(str_strip_whitespace=True)

    workspace_name: str = Field(min_length=1, max_length=100)
    billing_country: str
    promo_code: str | None = Field(default=None, min_length=1, max_length=200, repr=False)

    @field_validator("workspace_name")
    @classmethod
    def printable_workspace_name(cls, value: str) -> str:
        if any(category(c) in {"Cc", "Cs", "Zl", "Zp"} for c in value):
            raise ValueError("工作区名称包含控制字符")
        return value

    @field_validator("promo_code")
    @classmethod
    def printable_promo_code(cls, value: str | None) -> str | None:
        if value and any(category(c) in {"Cc", "Cs", "Zl", "Zp"} for c in value):
            raise ValueError("优惠码包含控制字符")
        return value

    @field_validator("billing_country")
    @classmethod
    def supported_country(cls, value: str) -> str:
        if not is_supported(value):
            raise ValueError("不支持的账单地区")
        return normalize_country(value)


def _https_host(url: str) -> str:
    if "\\" in url or any(c.isspace() or ord(c) < 32 for c in url):
        raise ValueError("无效 HTTPS 地址")
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username is not None or parts.password is not None:
        raise ValueError("需要 HTTPS 地址")
    return parts.hostname


Money = Annotated[Decimal, Field(ge=0, max_digits=20, decimal_places=6, allow_inf_nan=False)]


class TeamQuote(BaseModel):
    """Amounts from the order-level quote in major currency units. Subtotal includes inclusive tax."""

    subtotal: Money
    discount: Money
    tax_exclusive: Money
    applied_balance: Money
    percent_off: Annotated[Decimal, Field(ge=0, le=100, allow_inf_nan=False)] | None = None
    duration_months: int | None = Field(default=None, strict=True, ge=1)
    max_discounted_seats: int | None = Field(default=None, strict=True, ge=1)

    @property
    def total(self) -> Decimal:
        return self.subtotal - self.discount + self.tax_exclusive - self.applied_balance


class TeamReceipt(BaseModel):
    """Authenticated server response for one merchant order, with gross amount in major units."""

    plan: Literal["team"]
    order_id: str = Field(min_length=1, max_length=128)
    checkout_id: str = Field(min_length=1, max_length=128, pattern=r"^\S+$")
    payment_intent_id: str | None = Field(default=None, min_length=1, max_length=128, pattern=r"^\S+$")
    terms: TeamTerms
    checkout_selection: TeamSelection | None = None
    payment_status: Literal["open", "processing", "paid", "no_payment_required", "expired", "failed"]
    checkout_url: str | None = Field(default=None, max_length=8192)
    amount: Money | None = None
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    checkout_kind: Literal["hosted", "custom"] | None = None
    minimum_seats: int | None = Field(default=None, strict=True, ge=1)
    maximum_seats: int | None = Field(default=None, strict=True, ge=1)
    team_quote: TeamQuote | None = None
    workspace_id: str | None = Field(default=None, min_length=1, max_length=128, pattern=r"^\S+$")
    workspace_active: bool = Field(default=False, strict=True)

    @model_validator(mode="before")
    @classmethod
    def read_merchant_snapshot(cls, value: Any) -> Any:
        return normalize_team_receipt(value)

    @field_validator("checkout_url")
    @classmethod
    def hosted_url(cls, url: str | None) -> str | None:
        if url is not None:
            host = _https_host(url)
            if host not in {"chatgpt.com", "pay.openai.com", "checkout.stripe.com"} or urlsplit(url).port not in {None, 443}:
                raise ValueError("结账页主机无效")
        return url

    @model_validator(mode="after")
    def complete_receipt(self) -> TeamReceipt:
        if self.minimum_seats is not None and self.maximum_seats is not None and self.minimum_seats > self.maximum_seats:
            raise ValueError("报价的席位上下限不一致")
        if self.amount is not None and not self.currency:
            raise ValueError("金额缺少币种")
        quote = self.team_quote
        if quote is not None and (quote.discount > quote.subtotal or quote.total != self.amount):
            raise ValueError("订单级报价明细与应付总额不一致")
        if self.payment_status in {"paid", "no_payment_required"} and self.amount is None:
            raise ValueError("结算回执缺少金额")
        if self.payment_status == "paid" and self.amount == 0:
            raise ValueError("零金额订单需要免付结算回执")
        if self.payment_status == "no_payment_required" and self.amount != 0:
            raise ValueError("免付订单应付金额须为零")
        if self.workspace_active and not self.workspace_id:
            raise ValueError("工作区开通凭据缺少工作区 ID")
        return self


class BillingUnavailable(Exception):
    """The connector could not complete the request."""


class BillingOrderMissing(Exception):
    """The merchant has no order with this ID."""


class InvalidReceipt(Exception):
    """The connector returned a document that does not satisfy the billing contract."""


class BillingConflict(Exception):
    """The merchant already reserved this order ID for different terms."""


class BillingPromoRejected(Exception):
    """The merchant declined the given promotion code."""


class TeamBilling:
    def __init__(self, endpoint: str, token: str):
        self.endpoint = endpoint.rstrip("/")
        self._token = token

    @classmethod
    def configured(cls) -> TeamBilling | None:
        endpoint = os.environ.get("GSS_TEAM_BILLING_URL", "").strip()
        token = os.environ.get("GSS_TEAM_BILLING_TOKEN", "").strip()
        if not endpoint or not token:
            return None
        try:
            _https_host(endpoint)
            parts = urlsplit(endpoint)
            if parts.query or parts.fragment or parts.port == 0:
                return None
            httpx.URL(endpoint)  # Also validate the hostname with the HTTP client's IDNA rules.
            if any(not (33 <= ord(c) <= 126) for c in token):
                return None
        except (ValueError, httpx.InvalidURL):
            return None
        return cls(endpoint, token)

    async def checkout(self, order_id: str, terms: TeamTerms | None = None) -> TeamReceipt:
        # PUT reserves one checkout per stable merchant order ID. GET only reads that order.
        headers = {"Authorization": "Bearer " + self._token, "Accept": "application/json"}
        url = f"{self.endpoint}/{order_id}"
        try:
            async with httpx.AsyncClient(timeout=20.0, trust_env=False, follow_redirects=False) as client:
                if terms is None:
                    response = await client.get(url, headers=headers)
                else:
                    headers["Idempotency-Key"] = order_id
                    body = {"plan": "team", "terms": terms.model_dump(exclude_none=True)}
                    response = await client.put(url, headers=headers, json=body)
            if terms is None and response.status_code == 404:
                raise BillingOrderMissing
            if terms is not None and response.status_code == 409:
                raise BillingConflict
            if terms is not None and terms.promo_code and response.status_code == 422:
                raise BillingPromoRejected
            response.raise_for_status()
        except httpx.HTTPError:
            raise BillingUnavailable from None
        try:
            return TeamReceipt.model_validate_json(response.content)
        except ValidationError:
            raise InvalidReceipt from None
