"""Normalize snapshots attached to an authenticated Team merchant receipt."""
from __future__ import annotations

from decimal import Decimal, DecimalException
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter

from gss_core.money import minor_to_major

_Id = Annotated[str, StringConstraints(strict=True, min_length=1, pattern=r"^\S+$")]
_Currency = Annotated[str, StringConstraints(strict=True, pattern=r"^[A-Za-z]{3}$", to_upper=True)]
_Positive = Annotated[int, Field(strict=True, ge=1)]
_Minor = Annotated[int, Field(strict=True, ge=0)]
_Percent = Annotated[Decimal, Field(strict=False, ge=0, le=100)]
_major = TypeAdapter(Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]).validate_python
_currency = TypeAdapter(_Currency).validate_python
_minor = TypeAdapter(_Minor).validate_python
_COMPONENTS = {"subtotal": "subtotal", "discount": "discount", "tax_exclusive": "taxExclusive",
               "applied_balance": "appliedBalance"}


class _Native(BaseModel):
    model_config = ConfigDict(strict=True, allow_inf_nan=False)


class _Offer(_Native):
    percent_off: _Percent | None = None
    duration_months: _Positive | None = None
    max_discounted_seats: _Positive | None = None


class _DiscountSchedule(_Native):
    type: str | None = None
    durationInMonths: _Positive | None = None


class _Discount(_Native):
    percentOff: _Percent | None = None
    recurring: _DiscountSchedule | None = None


class _Selection(_Native):
    seat_quantity: _Positive
    price_interval: Literal["month", "year"]


class _State(_Native):
    currency: _Currency
    lineItems: list[dict] = Field(default_factory=list)
    discountAmounts: list[_Discount] = Field(default_factory=list)
    total: dict | None = None


class _Session(_Native):
    checkout_session_id: _Id
    plan_name: Literal["chatgptteamplan"]
    checkout_ui_mode: Literal["custom", "hosted"]
    business_minimum_seats: _Positive | None = None
    business_maximum_seats: _Positive | None = None
    url: str | None = None
    status: Literal["open", "complete", "expired"]
    payment_status: Literal["unpaid", "paid", "no_payment_required"]
    checkout_state: _State


class _Intent(_Native):
    object: Literal["payment_intent"]
    id: _Id
    amount: _Minor
    amount_received: _Minor | None = None
    currency: _Currency
    status: Literal["succeeded", "processing", "requires_capture", "requires_payment_method",
                    "requires_action", "requires_confirmation", "canceled"]


def _fields(value: Any) -> dict:
    if isinstance(value, BaseModel):
        return value.model_dump()
    if not isinstance(value, dict):
        raise ValueError("expected a receipt object")
    return value


def _claim(target: dict, name: str, value: Any) -> None:
    """Add an independently sourced field only when both claims agree."""
    if value is None:
        return
    prior = target.get(name)
    if prior is not None:
        if isinstance(value, Decimal):
            prior = _major(prior)  # Canonical major units can be decimal strings.
        if type(prior) is not type(value) or prior != value:
            raise ValueError(f"conflicting receipt field: {name}")
    target[name] = value


def _seat_selection(lines: list[dict]) -> _Selection | None:
    if len(lines) == 1:
        seat = lines[0]
        if seat.get("lineRole") not in (None, "recurring") or seat.get("seatType") not in (None, "default"):
            return None
        if seat.get("recurring") is None and seat.get("lineRole") != "recurring":
            return None
    else:
        seats = [line for line in lines
                 if line.get("lineRole") == "recurring" and line.get("seatType") == "default"]
        if len(seats) != 1:
            return None
        seat = seats[0]
    interval = _fields(seat.get("recurring")).get("interval")
    return _Selection(seat_quantity=seat.get("quantity"), price_interval=interval)


def _checkout(result: dict, session: _Session) -> str:
    _claim(result, "checkout_id", session.checkout_session_id)
    _claim(result, "checkout_kind", session.checkout_ui_mode)
    _claim(result, "checkout_url", session.url)
    _claim(result, "minimum_seats", session.business_minimum_seats)
    _claim(result, "maximum_seats", session.business_maximum_seats)
    _claim(result, "currency", session.checkout_state.currency)
    selection = _seat_selection(session.checkout_state.lineItems)
    if selection is not None:
        claimed = result.get("checkout_selection")
        if claimed is None:
            result["checkout_selection"] = selection.model_dump()
        elif _Selection.model_validate(_fields(claimed)) != selection:
            raise ValueError("recurring seat line conflicts with merchant checkout selection")
    if session.payment_status == "unpaid":
        return {"open": "open", "complete": "processing", "expired": "expired"}[session.status]
    if session.status != "complete":
        raise ValueError("settlement conflicts with checkout status")
    return session.payment_status


def _discount_terms(state: _State) -> _Offer | None:
    # One applied discount has one set of terms. Multiple rows need connector attribution.
    if len(state.discountAmounts) != 1:
        return None
    row = state.discountAmounts[0]
    schedule = row.recurring
    months = schedule.durationInMonths if schedule and schedule.type == "repeating" else None
    return _Offer(percent_off=row.percentOff, duration_months=months)


def _quote(result: dict, state: _State | None, offer: _Offer | None) -> None:
    outer = result.get("team_quote")
    if state is None and outer is None:
        return  # PI-only updates preserve the merchant's absent versus explicit null.
    quote = _fields(outer).copy() if outer is not None else {}
    if outer is not None:
        for name in _COMPONENTS:
            quote[name] = _major(quote.get(name))
    if state is not None and state.total is not None:
        for name, key in {**_COMPONENTS, "amount": "total"}.items():
            bucket = state.total.get(key)
            if bucket is None:
                continue
            minor = _fields(bucket).get("minorUnitsAmount")
            if minor is not None:
                _claim(result if name == "amount" else quote, name, minor_to_major(_minor(minor), state.currency))
    if "subtotal" in quote and "discount" in quote and quote["discount"] > quote["subtotal"]:
        raise ValueError("discount exceeds subtotal")
    if not all(name in quote for name in _COMPONENTS) or result.get("amount") is None:
        if outer is not None:
            raise ValueError("merchant quote lacks an order total")
        result["team_quote"] = None
        return
    try:
        due = quote["subtotal"] - quote["discount"] + quote["tax_exclusive"] - quote["applied_balance"]
    except DecimalException as exc:
        raise ValueError("invalid monetary claim") from exc
    if due != result["amount"]:
        raise ValueError("quote components conflict with order total")
    # Eligibility and campaign metadata do not attest an offer for this order.
    if quote["discount"] > 0:
        for terms in (_discount_terms(state) if state is not None else None, offer):
            if terms is not None:
                for name, value in terms.model_dump(exclude_none=True).items():
                    _claim(quote, name, value)
    result["team_quote"] = quote


def _intent_status(result: dict, pi: _Intent, checkout: str | None) -> str:
    if result.get("payment_intent_id") != pi.id:
        raise ValueError("payment intent lacks a matching merchant binding")
    amount = minor_to_major(pi.amount, pi.currency)
    if result.get("currency") not in (None, pi.currency) or result.get("amount") not in (None, amount):
        raise ValueError("payment intent conflicts with order amount or currency")
    if pi.status == "succeeded":
        if (amount <= 0 or amount != result.get("amount") or pi.currency != result.get("currency")
                or pi.amount_received not in (None, pi.amount)):
            raise ValueError("payment intent lacks matching positive settlement")
        status = "paid"
    elif pi.status in ("processing", "requires_capture"):
        status = "processing"
    elif pi.status == "canceled":
        status = "expired" if checkout == "expired" else "failed"
    else:
        status = "open" if (checkout or result.get("payment_status")) == "open" else "processing"
    if checkout in ("expired", "paid", "no_payment_required") and checkout != status:
        raise ValueError("payment intent conflicts with settled checkout")
    return status


def normalize_team_receipt(value: Any) -> Any:
    """Pydantic before-validator for the merchant connector's order-bound envelope."""
    if not isinstance(value, dict) or all(
        value.get(key) is None for key in ("checkout_session", "payment_intent", "applied_offer")
    ):
        return value
    result = value.copy()
    session = result.pop("checkout_session", None)
    intent = result.pop("payment_intent", None)
    offer = result.pop("applied_offer", None)
    if result.get("currency") is not None:
        result["currency"] = _currency(result["currency"])
    if result.get("amount") is not None:
        result["amount"] = _major(result["amount"])
    checkout = None
    state = None
    if session is not None:
        session = _Session.model_validate(session)
        state = session.checkout_state
        checkout = _checkout(result, session)
    _quote(result, state, _Offer.model_validate(offer) if offer is not None else None)
    status = checkout
    if intent is not None:
        # The PI may follow the native open/unpaid snapshot. The ledger's outer status is current.
        status = _intent_status(result, _Intent.model_validate(intent), checkout)
    if status == "paid" and (result.get("amount") is None or result["amount"] <= 0):
        raise ValueError("paid settlement requires a positive order total")
    if status == "no_payment_required" and result.get("amount") != 0:
        raise ValueError("free settlement requires a zero order total")
    _claim(result, "payment_status", status)
    return result


__all__ = ["normalize_team_receipt"]
