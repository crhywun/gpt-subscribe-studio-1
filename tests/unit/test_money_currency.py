"""结账币种取值：必须用 checkout_state.currency，不能被换算参考价污染。"""
from decimal import Decimal

from gss_core.money import quote_from_payload


def test_conversion_context_currency_does_not_override_checkout_currency():
    payload = {
        "tag": "custom_checkout_session",
        "plan_name": "chatgptplusplan",
        "subscription_conversion_context": {"value": 2.5, "currency": "USD"},
        "billing_details": {"country": "PH", "currency": "PHP"},
        "checkout_state": {"currency": "php",
                           "total": {"total": {"minorUnitsAmount": 110000, "amount": "₱1,100.00"}}},
    }
    amount, currency = quote_from_payload(payload, "PHP")
    assert currency == "PHP"
    assert amount == Decimal("1100.00")


def test_billing_details_currency_is_used_when_state_missing():
    payload = {"billing_details": {"country": "JP", "currency": "JPY"},
               "checkout_state": {"total": {"total": {"minorUnitsAmount": 1363}}}}
    amount, currency = quote_from_payload(payload, "JPY")
    assert currency == "JPY"
    assert amount == Decimal("1363")


def test_default_currency_is_kept_when_payload_has_none():
    assert quote_from_payload({"amount_total": 2000}, "USD")[1] == "USD"
