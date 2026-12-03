"""Team's unauthenticated Stripe probe shares the frozen checkout Session identity."""
import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from gss_checkout.adapter import UpstreamCheckoutAdapter, _probe_stripe_proxy
from gss_contracts import BillingMode, CheckoutRequest, Plan
from gss_contracts.errors import DomainError
from gss_core.chatgpt import ChatGPTClient
from gss_core.session_token import parse_session_bundle

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/136.0.7103.114 Safari/537.36"
HINTS = {"sec-ch-ua": '"Chromium";v="136", "Google Chrome";v="136"',
         "sec-ch-ua-platform": '"Windows"', "sec-ch-ua-mobile": "?0"}
PROXY = "socks5h://fixture-user-sid-original:fixture-pass@proxy.invalid:1080"


def exported():
    return json.dumps({"accessToken": "fixture-access", "sessionToken": "fixture-cookie",
                      "deviceId": "fixture-team-identity", "fingerprint": {
                          "ua": UA, "platform": "Win32", "client_hints": HINTS,
                          "locale": "ja-JP", "languages": ["ja-JP", "en-US"],
                          "accept_language": "ja-JP,en-US;q=0.8", "timezone": "Asia/Tokyo"}})


def request(session=None):
    return CheckoutRequest(session=session or exported(), plan=Plan.TEAM, billing_country="EG",
                           billing_mode=BillingMode.STANDARD, proxy=PROXY, seat_quantity=2)


def created():
    return SimpleNamespace(checkout_url="https://example.invalid/fixture", currency="EGP", amount=None,
                           checkout_session_id="oaics_fixture", publishable_key="pk_test_fixture",
                           customer_session_client_secret=None, checkout_kind="custom", confirm_return_url="")


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("GSS_DEVICE_STORE", str(tmp_path / "devices.json"))
    monkeypatch.setenv("GSS_LLM_SOLVER_URL", "http://solver.fixture.invalid")
    monkeypatch.setattr("gss_checkout.adapter.align_proxy_region", lambda proxy, country: proxy)
    def deny(*args, **kwargs):
        raise AssertionError("Unexpected external transport in Team identity fixture")
    monkeypatch.setattr(httpx.Client, "request", deny)


def test_browser_preflight_precedes_probe_and_probe_keeps_recorded_headers(monkeypatch):
    events = []
    def preflight(url, **kwargs):
        assert url.endswith("/preflight")
        assert kwargs["json"]["proxy"] == PROXY
        assert kwargs["json"]["ua"] == UA
        assert kwargs["json"]["timezone"] == "Asia/Tokyo"
        assert kwargs["json"]["client_hints"] == HINTS
        events.append("preflight")
        return httpx.Response(200, json={"ok": True, "browser": {"family": "chromium", "major": 136, "version": "136.0.7103.114"}})
    class Probe:
        def __init__(self): self.headers = {}
        def get(self, url, **kwargs):
            assert events == ["preflight"]
            assert self.headers["User-Agent"] == UA
            assert {key: self.headers[key] for key in HINTS} == HINTS
            assert self.headers["Accept-Language"] == "ja-JP,en-US;q=0.8"
            assert "Authorization" not in self.headers and "Cookie" not in self.headers
            assert url == "https://api.stripe.com/v1/payment_methods"
            assert kwargs["timeout"] == 8
            events.append("stripe_probe")
            return SimpleNamespace(status_code=401)
        def close(self): events.append("closed")
    def transport(**kwargs):
        assert kwargs["impersonate"] == "chrome136"
        assert kwargs["proxy"] == PROXY
        return Probe()
    monkeypatch.setattr(httpx, "post", preflight)
    monkeypatch.setattr("gss_core.chatgpt._new_session", transport)
    assert _probe_stripe_proxy(PROXY, session=exported(), country="EG")
    assert events == ["preflight", "stripe_probe", "closed"]


def test_unsupported_native_identity_stops_before_probe_or_rotation(monkeypatch):
    data = json.loads(exported())
    data["fingerprint"] = {"ua": "Mozilla/5.0 "}
    monkeypatch.setattr("gss_core.chatgpt._new_session", lambda **kwargs: pytest.fail("Probe transport created"))
    monkeypatch.setattr("gss_checkout.adapter.rotate_proxy_sid", lambda proxy: pytest.fail("Identity error rotated SID"))
    with pytest.raises(DomainError) as error:
        asyncio.run(UpstreamCheckoutAdapter().create_checkout(request(json.dumps(data))))
    assert error.value.detail["stage"] == "browser_identity"
    assert error.value.detail["impersonate"] == "chrome999"


def test_solver_identity_rejection_stops_before_stripe_probe(monkeypatch):
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: httpx.Response(409, json={
        "ok": False, "error": "browser_version_mismatch", "message": "Synthetic browser mismatch"}))
    monkeypatch.setattr("gss_core.chatgpt._new_session", lambda **kwargs: pytest.fail("Probe transport created"))
    with pytest.raises(DomainError) as error:
        _probe_stripe_proxy(PROXY, session=exported(), country="EG")
    assert error.value.detail["solver_error"] == "browser_version_mismatch"


def test_retry_and_create_receive_one_frozen_snapshot(monkeypatch):
    snapshots, routes = [], []
    def probe(proxy, **kwargs):
        snapshots.append(parse_session_bundle(kwargs["session"]).fingerprint)
        routes.append(proxy)
        return len(routes) == 2
    monkeypatch.setattr("gss_checkout.adapter._probe_stripe_proxy", probe)
    monkeypatch.setattr("gss_checkout.adapter.rotate_proxy_sid", lambda proxy: "socks5h://fixture-user-sid-next:fixture-pass@proxy.invalid:1080")
    adapter = UpstreamCheckoutAdapter()
    def create(req, proxy):
        snapshots.append(parse_session_bundle(req.session).fingerprint)
        assert proxy == routes[-1]
        assert req.seat_quantity == 2 and req.billing_country == "EG"
        return created()
    monkeypatch.setattr(adapter, "_create", create)
    original = request("access-only-fixture")
    result = asyncio.run(adapter.create_checkout(original))
    assert len(snapshots) == 3 and snapshots[0] == snapshots[1] == snapshots[2]
    assert snapshots[0]["locale"] == "ar-EG" and snapshots[0]["timezone"] == "Africa/Cairo"
    assert snapshots[0]["ua"].find("Chrome/150.") >= 0
    assert original.session == "access-only-fixture"
    assert result.effective_proxy == routes[-1]


def test_team_freeze_preserves_supplied_identity_and_credentials():
    req = request()
    frozen = UpstreamCheckoutAdapter._freeze_team_identity(req, PROXY)
    before, after = parse_session_bundle(req.session), parse_session_bundle(frozen.session)
    assert after.access_token == before.access_token
    assert after.session_token == before.session_token
    assert after.device_id == before.device_id
    for name, value in before.fingerprint.items():
        assert after.fingerprint[name] == value
    assert frozen.session != req.session
    assert frozen.proxy == req.proxy and frozen.price_interval == req.price_interval
