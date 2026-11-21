"""Tests explicitly control telemetry transports; no implicit upstream delivery."""
import pytest


@pytest.fixture(autouse=True)
def isolate_checkout_telemetry_delivery(monkeypatch):
    monkeypatch.setenv("GSS_CHECKOUT_TELEMETRY_DELIVERY", "off")
