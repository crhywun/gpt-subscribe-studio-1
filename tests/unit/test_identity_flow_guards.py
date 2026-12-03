"""Identity failures stop before account/payment dispatch, with route binding intact."""
import json

import pytest

from gss_contracts.errors import DomainError
from gss_core.browser_identity import complete_browser_identity, identity_error, preflight_browser, solver_proxy
from gss_core.chatgpt import ChatGPTClient
from gss_core.har_device import DeviceProfile
from gss_core.plus_har_protocol import PlusHarProtocol, run_har_context
from gss_core.stripe_protocol import PaymentOutcome
from test_browser_identity import UA, fingerprint


@pytest.fixture(autouse=True)
def isolation(tmp_path, monkeypatch):
    monkeypatch.setenv("GSS_DEVICE_STORE", str(tmp_path / "devices.json"))
    monkeypatch.delenv("GSS_LLM_SOLVER_URL", raising=False)
    monkeypatch.delenv("GSS_SOLVER_PROXY", raising=False)


def test_screen_only_export_does_not_keep_larger_generated_available_area():
    identity = complete_browser_identity(
        {"ua": UA, "screen_w": 1366, "screen_h": 768},
        {"ua": UA, "screen_w": 1920, "screen_h": 1080, "avail_h": 1032, "viewport_w": 1600, "viewport_h": 900})
    assert identity["avail_w"] == 1366
    assert identity["avail_h"] == 768
    assert identity["viewport_w"] == 1366
    assert identity["viewport_h"] == 768


def test_explicit_available_area_and_viewport_remain_exact():
    identity = complete_browser_identity(
        {"ua": UA, "screen_w": 1366, "screen_h": 768, "avail_w": 1300, "avail_h": 720,
         "viewport_w": 1200, "viewport_h": 650},
        {"ua": UA, "screen_w": 1920, "screen_h": 1080, "avail_h": 1032})
    assert [identity[key] for key in ("avail_w", "avail_h", "viewport_w", "viewport_h")] == [1300, 720, 1200, 650]


def test_global_solver_override_does_not_replace_bound_order_route(monkeypatch):
    monkeypatch.setenv("GSS_SOLVER_PROXY", "http://different-exit.invalid:1234")
    proxy = "socks5h://fixture-user-sid-original:fixture-pass@same-upstream.invalid:1080"
    assert solver_proxy(proxy) == proxy
    assert solver_proxy(None) == ""


@pytest.mark.parametrize("browser", ["invalid", ["invalid"], None])
def test_bad_solver_browser_is_an_identity_error_not_session_expiry(monkeypatch, browser):
    import httpx
    monkeypatch.setenv("GSS_LLM_SOLVER_URL", "http://127.0.0.1:8197")
    monkeypatch.setattr(httpx, "post", lambda *a, **k: httpx.Response(200, json={"ok": True, "browser": browser}))
    with pytest.raises(DomainError) as error:
        preflight_browser(fingerprint())
    assert error.value.detail["solver_error"] == "invalid_response"


def test_direct_har_preflights_before_restoring_account(monkeypatch):
    calls = []
    def preflight(self):
        calls.append(("preflight", self.language, self.timezone))
        raise identity_error("fixture mismatch")
    monkeypatch.setattr(ChatGPTClient, "preflight_browser", preflight)
    monkeypatch.setattr("gss_core.plus_har_protocol.restore_account", lambda *a, **k: calls.append(("restore",)))
    engine = PlusHarProtocol(session="access-only-fixture", country="PH")
    try:
        with pytest.raises(DomainError):
            engine._prepare()
        assert calls == [("preflight", "en-PH", "Asia/Manila")]
    finally:
        engine.close()


def test_har_context_sets_region_and_preflights_before_restore(monkeypatch):
    calls = []
    client = ChatGPTClient.from_raw_session("access-only-fixture")
    def preflight(self):
        calls.append(("preflight", self.browser_identity["locale"], self.browser_identity["timezone"]))
    def restore(current, expected):
        calls.append(("restore", current.browser_identity["locale"], current.browser_identity["timezone"]))
        return "fixture-account"
    monkeypatch.setattr(ChatGPTClient, "preflight_browser", preflight)
    monkeypatch.setattr("gss_core.plus_har_protocol.restore_account", restore)
    monkeypatch.setattr(PlusHarProtocol, "pay", lambda self: PaymentOutcome(state="pending", message="fixture"))
    context = {}
    try:
        result = run_har_context(client, context, {"country": "PH", "currency": "PHP"})
        assert result["state"] == "pending"
        assert calls[:2] == [("preflight", "en-PH", "Asia/Manila"), ("restore", "en-PH", "Asia/Manila")]
        assert context["har_device"]["locale"] == "en-PH"
    finally:
        client.close()


def test_sentinel_identity_rejection_stops_the_payment_flow(monkeypatch):
    client = ChatGPTClient.from_raw_session(json.dumps({"accessToken": "fixture", "fingerprint": fingerprint()}))
    def reject(**kwargs):
        raise identity_error("fixture worker identity conflict")
    monkeypatch.setattr(client, "mint_sentinel", reject)
    engine = PlusHarProtocol(session="", client=client)
    try:
        with pytest.raises(DomainError):
            engine._sentinel("chatgpt_checkout")
        assert not engine._operations.get("token_started")
        assert not engine._operations.get("app_confirmation_started")
    finally:
        engine.close()
        client.close()


@pytest.mark.parametrize("proxy", [None, "http://127.0.0.1:9", "socks5h://fixture:fixture@127.0.0.1:9"])
def test_all_curl_sessions_pin_proxy_and_disable_no_proxy_bypass(proxy, monkeypatch):
    from curl_cffi import CurlOpt
    monkeypatch.setenv("HTTPS_PROXY", "http://ambient.invalid:1")
    monkeypatch.setenv("NO_PROXY", "*")
    client = ChatGPTClient.from_raw_session(json.dumps({"accessToken": "fixture", "fingerprint": fingerprint()}), proxy=proxy)
    engine = PlusHarProtocol(session="", client=client, proxy=proxy)
    try:
        for transport in (client.http, client.stripe_http, engine._web_session(), engine._stripe_session(), engine._m_session()):
            assert transport.curl_options[CurlOpt.PROXY] == (proxy or "")
            assert transport.curl_options[CurlOpt.NOPROXY] == ""
    finally:
        engine.close()
        client.close()


def test_preflight_is_reused_only_for_the_same_snapshot_and_route(monkeypatch):
    calls = []
    monkeypatch.setattr("gss_core.chatgpt.preflight_browser", lambda identity, proxy: calls.append((identity, proxy)) or {"ok": True})
    client = ChatGPTClient.from_raw_session(json.dumps({"accessToken": "fixture", "fingerprint": fingerprint()}))
    assert client.preflight_browser() == client.preflight_browser() == {"ok": True}
    assert len(calls) == 1
    client.proxy = "http://127.0.0.1:9"
    client.preflight_browser()
    assert len(calls) == 2
