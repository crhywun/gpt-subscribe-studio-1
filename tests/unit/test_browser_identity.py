"""A Session browser identity chooses TLS once and survives order handoffs."""
from dataclasses import replace
import json
import importlib.util
from pathlib import Path

import pytest

from gss_contracts.errors import DomainError, ErrorCode
from gss_core.browser_identity import (
    browser_metadata, browser_transport, complete_browser_identity, preflight_browser, validate_transport,
)
from gss_core.chatgpt import ChatGPTClient
from gss_core.har_device import DeviceProfile
from gss_core.plus_har_protocol import PlusHarProtocol
from gss_core.session_fingerprint import normalize_fingerprint


UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/150.0.7871.189 Safari/537.36"
HINTS = {"sec-ch-ua": '"Chromium";v="150", "Google Chrome";v="150"',
         "sec-ch-ua-platform": '"Windows"', "sec-ch-ua-mobile": "?0"}


def fingerprint():
    return {"ua": UA, "platform": "Win32", "client_hints": dict(HINTS),
            "locale": "zh-CN", "languages": ["zh-CN", "zh", "en-US"],
            "accept_language": "zh-CN,zh;q=0.9,en-US;q=0.6", "timezone": "Asia/Shanghai",
            "screen_w": 1536, "screen_h": 864, "avail_w": 1500, "avail_h": 824,
            "viewport_w": 1200, "viewport_h": 700, "dpr": 1.25, "cores": 12, "memory": 16,
            "max_touch_points": 2, "color_depth": 30, "pixel_depth": 30}


@pytest.fixture(autouse=True)
def isolated_identity(tmp_path, monkeypatch):
    monkeypatch.setenv("GSS_DEVICE_STORE", str(tmp_path / "devices.json"))
    monkeypatch.delenv("GSS_LLM_SOLVER_URL", raising=False)
    monkeypatch.delenv("GSS_DEVICE_FINGERPRINT", raising=False)
    monkeypatch.delenv("GSS_SOLVER_PROXY", raising=False)


@pytest.mark.parametrize(("ua", "target"), [
    (UA, "chrome150"),
    ("Mozilla/5.0 Chrome/133.0.0.0 Safari/537.36", "chrome133a"),
    ("Mozilla/5.0 Firefox/147.0", "firefox147"),
])
def test_transport_is_derived_from_recorded_browser(ua, target):
    assert browser_transport({"ua": ua})["impersonate"] == target


@pytest.mark.parametrize("hints", [
    {"sec-ch-ua": '"Chromium";v="136"'},
    {"sec-ch-ua-full-version": '"136.0.1.2"'},
    {"sec-ch-ua-full-version-list": '"Google Chrome";v="136.0.1.2"'},
])
def test_conflicting_major_is_rejected_before_transport(hints):
    with pytest.raises(DomainError) as error:
        browser_transport({"ua": UA, "client_hints": hints})
    assert error.value.detail["stage"] == "browser_identity"


def test_no_nearest_native_tls_fallback():
    with pytest.raises(DomainError) as error:
        validate_transport("chrome999")
    assert error.value.detail["impersonate"] == "chrome999"


def test_session_replaces_cached_tls_without_rotating_checkout_ids():
    base = DeviceProfile.random(seed="old-device-fixture")
    old = replace(base, impersonate="chrome136", chrome_major="136", chrome_build="136.0.7103.114",
                  ua="Mozilla/5.0 Chrome/136.0.7103.114 Safari/537.36")
    restored = old.with_session_fingerprint(fingerprint())
    assert restored.impersonate == "chrome150"
    assert restored.ua == UA
    assert restored.client_hint_headers() == HINTS
    for key in ("guid", "muid", "sid", "stripe_js_id", "elements_session_id"):
        assert getattr(restored, key) == getattr(old, key)
    for key in ("viewport_w", "viewport_h", "avail_w", "avail_h", "cores", "memory", "max_touch_points", "color_depth", "pixel_depth"):
        assert restored.browser_identity()[key] == fingerprint()[key]


def test_client_and_plus_transports_share_session_tls():
    client = ChatGPTClient.from_raw_session(json.dumps({"accessToken": "fixture", "fingerprint": fingerprint()}))
    engine = PlusHarProtocol(session="", client=client)
    try:
        assert client.transport_profile["impersonate"] == engine.device.impersonate == "chrome150"
        for transport in (client.http, client.stripe_http, engine._web_session(), engine._stripe_session(), engine._m_session()):
            assert transport.impersonate == "chrome150"
            assert transport.headers.get("User-Agent") == UA
    finally:
        engine.close()
        client.close()


def test_plain_session_defaults_are_exported_and_frozen():
    original = ChatGPTClient.from_raw_session("plain-access-fixture")
    original.apply_region_defaults("PH")
    identity = original.browser_identity
    original.apply_region_defaults("JP")
    restored = ChatGPTClient.from_raw_session(original.export_session())
    assert identity == original.browser_identity == restored.browser_identity
    assert identity["locale"] == "en-PH"
    assert original.transport_profile == restored.transport_profile


def test_exact_recorded_fields_survive_canonical_snapshot():
    recorded = fingerprint()
    completed = complete_browser_identity(recorded, {"ua": UA, "locale": "en-US", "timezone": "UTC"})
    for key, value in recorded.items():
        assert completed[key] == value
    metadata = browser_metadata(completed)
    assert metadata["brands"] == [{"brand": "Chromium", "version": "150"}, {"brand": "Google Chrome", "version": "150"}]
    assert metadata["platform"] == "Windows"


def test_partial_hints_determine_missing_ua_major():
    completed = complete_browser_identity(
        {"client_hints": HINTS}, {"ua": "Mozilla/5.0 Chrome/136.0.7103.114 Safari/537.36"})
    assert "Chrome/150.0.0.0" in completed["ua"]
    assert browser_transport(completed)["impersonate"] == "chrome150"


def test_empty_recorded_hints_and_zero_touch_are_preserved():
    result = normalize_fingerprint({"ua": UA, "client_hints": {}, "navigator": {"maxTouchPoints": 0},
                                    "screen": {"availWidth": 1400, "colorDepth": 30, "pixelDepth": 30}})
    assert result["client_hints"] == {}
    assert result["max_touch_points"] == 0
    assert result["avail_w"] == 1400
    assert result["color_depth"] == result["pixel_depth"] == 30


def test_solver_preflight_uses_same_identity_proxy_and_no_environment_proxy(monkeypatch):
    import httpx
    monkeypatch.setenv("GSS_LLM_SOLVER_URL", "http://127.0.0.1:8197")
    seen = {}
    def post(url, **kwargs):
        seen.update(url=url, **kwargs)
        return httpx.Response(200, json={"ok": True, "browser": {"family": "chromium", "major": 150, "version": "150.0.7871.189"}})
    monkeypatch.setattr(httpx, "post", post)
    value = preflight_browser(fingerprint(), "socks5h://fixture-user:fixture-pass@proxy.invalid:1080")
    assert value["solver_checked"] is True
    assert seen["url"].endswith("/preflight")
    assert seen["json"]["proxy"].startswith("socks5h://")
    assert seen["json"]["client_hints"] == HINTS
    assert seen["trust_env"] is False


def test_solver_preflight_mismatch_blocks_before_checkout(monkeypatch):
    import httpx
    monkeypatch.setenv("GSS_LLM_SOLVER_URL", "http://127.0.0.1:8197")
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: httpx.Response(200, json={
        "ok": True, "browser": {"family": "chromium", "major": 157, "version": "157.0.8103.78"}}))
    with pytest.raises(DomainError) as error:
        preflight_browser(fingerprint())
    assert error.value.detail["solver_error"] == "browser_version_mismatch"


@pytest.mark.parametrize("hints", [None, {}, HINTS, {**HINTS,
    "sec-ch-ua-full-version": '"150.0.7871.189"',
    "sec-ch-ua-full-version-list": '"Chromium";v="150.0.7871.189", "Google Chrome";v="150.0.7871.189"',
    "sec-ch-ua-platform-version": '"19.0.0"', "sec-ch-ua-arch": '"x86"', "sec-ch-ua-bitness": '"64"'}])
def test_sentinel_and_browser_worker_complete_metadata_identically(hints):
    path = Path(__file__).resolve().parents[2] / "tools/llm-solver/server.py"
    spec = importlib.util.spec_from_file_location("shared_identity_solver_fixture", path)
    solver = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(solver)
    identity = {"ua": UA}
    if hints is not None:
        identity["client_hints"] = hints
    assert browser_metadata(identity) == solver.browser_metadata(identity)


def test_recorded_platform_label_is_not_replaced_by_a_different_spelling():
    ua = UA.replace("Windows NT 10.0; Win64; x64", "Macintosh; Intel Mac OS X 10_15_7")
    identity = complete_browser_identity({"ua": ua, "platform_label": "MacOS"}, {"ua": UA})
    assert identity["platform_label"] == "MacOS"


def test_refresh_does_not_relabel_identity_failure_as_expired_session(monkeypatch):
    client = ChatGPTClient.from_raw_session(json.dumps({"accessToken": "fixture", "sessionToken": "fixture-cookie",
                                                     "fingerprint": {"ua": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Safari/537.36"}}))
    with pytest.raises(DomainError) as error:
        client.refresh_session()
    assert error.value.code == ErrorCode.CHECKOUT_UPSTREAM_ERROR
    assert error.value.detail["stage"] == "browser_identity"
