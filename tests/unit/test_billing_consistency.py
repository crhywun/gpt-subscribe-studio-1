"""US billing addresses come from the project's five tax-free states."""
from __future__ import annotations

import importlib.util
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from gss_checkout import adapter as checkout_adapter
from gss_contracts import BillingMode, CheckoutRequest, Plan
from gss_core.billing import TAX_FREE_STATES, _US_TAX_FREE, address_for
from gss_core.chatgpt import CheckoutSession

CANONICAL = Path(__file__).resolve().parents[2] / "scripts" / "tax_free_billing.py"
TAX_FREE = {"OR", "MT", "DE", "NH", "AK"}


def test_us_states_are_exactly_the_five_tax_free_ones():
    assert set(TAX_FREE_STATES) == TAX_FREE
    assert set(_US_TAX_FREE) == TAX_FREE


@pytest.mark.skipif(not CANONICAL.is_file(), reason="scripts/ not shipped")
def test_table_matches_the_frontend_generated_source():
    spec = importlib.util.spec_from_file_location("tfb", CANONICAL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert set(module.PLACES) == set(_US_TAX_FREE)
    for state, places in module.PLACES.items():
        assert [p["city"] for p in places] == [p["city"] for p in _US_TAX_FREE[state]]
        assert [p["zips"] for p in places] == [p["zips"] for p in _US_TAX_FREE[state]]
        assert [p["streets"] for p in places] == [p["streets"] for p in _US_TAX_FREE[state]]


def test_generated_us_address_uses_a_tax_free_state_and_real_zip():
    for _ in range(40):
        address = address_for("US")
        assert address["state"] in TAX_FREE
        assert address["country"] == "US"
        place = next(p for p in _US_TAX_FREE[address["state"]] if p["city"] == address["city"])
        assert address["postal_code"] in place["zips"]
        assert any(street in address["line1"] for street in place["streets"])
        assert address["line1"].split()[0].isdigit()


def test_explicit_state_override_wins(monkeypatch):
    monkeypatch.setenv("GSS_US_BILLING_STATE", "nh")
    assert {address_for("US")["state"] for _ in range(12)} == {"NH"}


def test_unknown_override_falls_back_to_the_tax_free_set(monkeypatch):
    monkeypatch.setenv("GSS_US_BILLING_STATE", "NY")
    assert address_for("US")["state"] in TAX_FREE


def test_non_us_country_is_unaffected(monkeypatch):
    monkeypatch.setenv("GSS_US_BILLING_STATE", "OR")
    assert address_for("JP")["country"] == "JP"
    assert address_for("GB")["country"] == "GB"


def _request() -> CheckoutRequest:
    return CheckoutRequest(session="fixture-session", plan=Plan.PLUS, billing_country="US",
                           billing_mode=BillingMode.STANDARD, proxy=None)


def test_one_address_is_used_for_the_quote_and_stored_on_the_order(monkeypatch):
    seen: list[dict] = []

    class FakeClient:
        timeout = 120.0
        def apply_region_defaults(self, country): pass
        def preflight_browser(self): pass
        def refresh_session(self): return False
        def close(self): pass
        def create_checkout(self, **kwargs):
            seen.append(kwargs)
            billing = kwargs.get("billing")
            assert billing, "adapter must supply the address it quotes with"
            return CheckoutSession(
                checkout_session_id="oaics_fixture", publishable_key="pk_fixture", account_id="account_fixture",
                checkout_url="https://chatgpt.com/checkout/openai_llc/oaics_fixture", currency="USD",
                amount=Decimal("20.00"), processor_entity="openai_llc", checkout_kind="custom", billing=billing)

    monkeypatch.setattr(checkout_adapter.ChatGPTClient, "from_raw_session",
                        staticmethod(lambda raw, proxy=None: FakeClient()))
    upstream = checkout_adapter.UpstreamCheckoutAdapter()
    req = _request()
    result = upstream._result(req, upstream._create(req, None), None)
    assert len(seen) == 1
    assert seen[0]["billing"] == result.billing
    assert result.billing["state"] in TAX_FREE


def test_result_reuses_recorded_billing_instead_of_redrawing():
    created = SimpleNamespace(
        amount=Decimal("20.00"), currency="USD", checkout_url="https://chatgpt.com/checkout/openai_llc/oaics_x",
        checkout_session_id="oaics_x", publishable_key="pk_x", customer_session_client_secret=None,
        checkout_kind="custom", confirm_return_url="", effective_proxy=None, refreshed_session=None,
        account_id="account_x", team_context=None,
        billing={"name": "Fixture", "line1": "1 Fixture St", "city": "Portland", "state": "OR",
                 "postal_code": "97211", "country": "US"})
    result = checkout_adapter.UpstreamCheckoutAdapter._result(_request(), created, None)
    assert result.billing["state"] == "OR"
    assert result.amount == Decimal("20.00")
