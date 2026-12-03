"""Tax quote must be read from the nested checkout_session the endpoint returns."""
from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest

from gss_core.chatgpt import ChatGPTClient


def _client(payload: dict, status: int = 200) -> ChatGPTClient:
    client = ChatGPTClient.from_raw_session('{"accessToken":"header.eyJ9.sig"}')
    client._http = SimpleNamespace(post=lambda *a, **k: SimpleNamespace(
        status_code=status, json=lambda: payload, text="{}"))
    return client


def _taxed(total: int, tax: int, subtotal: int = 2000) -> dict:
    bucket = lambda minor: {"minorUnitsAmount": minor, "amount": f"${minor / 100:.2f}"}
    return {"using_automatic_tax": True, "checkout_session": {
        "checkout_session_id": "oaics_fixture", "currency": "usd", "status": "open",
        "checkout_state": {"currency": "USD", "total": {
            "subtotal": bucket(subtotal), "discount": bucket(0), "appliedBalance": bucket(0),
            "taxExclusive": bucket(tax), "taxInclusive": bucket(0), "total": bucket(total)}}}}


@pytest.mark.parametrize("total,tax,expected", [
    (2000, 0, Decimal("20.00")),     # no-sales-tax state
    (2178, 178, Decimal("21.78")),   # 8.875%
    (2300, 300, Decimal("23.00")),   # 15%
])
def test_nested_checkout_session_total_is_used(total, tax, expected):
    client = _client(_taxed(total, tax))
    amount, currency = client._quote_from_taxes(
        checkout_id="oaics_fixture", page_url="https://chatgpt.com/checkout/openai_llc/oaics_fixture",
        currency="USD", billing={"country": "US", "state": "OR", "postal_code": "97206"}, processor="openai_llc")
    assert amount == expected
    assert currency == "USD"


def test_unreadable_tax_response_still_returns_none_and_keeps_currency():
    client = _client({"unexpected": True})
    amount, currency = client._quote_from_taxes(
        checkout_id="oaics_fixture", page_url="https://chatgpt.com/checkout/openai_llc/oaics_fixture",
        currency="USD", billing={"country": "US"}, processor="openai_llc")
    assert amount is None
    assert currency == "USD"


def test_failed_tax_request_is_not_treated_as_a_quote():
    client = _client({"error": "nope"}, status=400)
    amount, currency = client._quote_from_taxes(
        checkout_id="oaics_fixture", page_url="https://chatgpt.com/checkout/openai_llc/oaics_fixture",
        currency="USD", billing={"country": "US"}, processor="openai_llc")
    assert amount is None and currency == "USD"
