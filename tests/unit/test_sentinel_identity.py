"""Offline Sentinel browser/transport identity contract; no real SDK or requests."""
from __future__ import annotations

import base64
from copy import deepcopy
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest
from curl_cffi import CurlOpt

from gss_contracts.errors import DomainError, ErrorCode
from gss_core import sentinel
from gss_core.browser_identity import browser_metadata, browser_transport


ROOT = Path(__file__).resolve().parents[2]
HARNESS = ROOT / "tests/fixtures/sentinel_identity_vm.cjs"
HELPER = ROOT / "packages/core/src/gss_core/sentinel_assets/sentinel_curl_fetch.py"
NODE = shutil.which("node")
PROXIES = ["", "http://fixture:pass@proxy.invalid:8080", "https://proxy.invalid:8443", "socks5h://fixture:pass@proxy.invalid:1080"]
COOKIE = "oai-did=fixture-device; session=offline-fixture"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/150.0.7871.189 Safari/537.36")


def recorded_identity():
    return {
        "ua": UA, "platform": "Win32", "device_id": "fixture-device",
        "locale": "zh-CN", "languages": ["zh-CN", "zh", "en-US"],
        "accept_language": "zh-CN,zh;q=0.9,en-US;q=0.6",
        "timezone": "Asia/Shanghai", "screen_w": 1536, "screen_h": 960,
        "avail_w": 1500, "avail_h": 900, "viewport_w": 1111, "viewport_h": 777,
        "dpr": 1.75, "memory": 4, "cores": 6, "max_touch_points": 5,
        "color_depth": 30, "pixel_depth": 30,
        "client_hints": {
            "sec-ch-ua": '"Not_A Brand";v="99", "Chromium";v="150", "Google Chrome";v="150"',
            "sec-ch-ua-mobile": "?0", "sec-ch-ua-platform": '"Windows"',
            "sec-ch-ua-platform-version": '"19.0.0"', "sec-ch-ua-arch": '"x86"',
            "sec-ch-ua-bitness": '"64"', "sec-ch-ua-model": '""',
            "sec-ch-ua-full-version": '"150.0.7871.189"',
            "sec-ch-ua-full-version-list": '"Not_A Brand";v="99.0.0.0", "Chromium";v="150.0.7871.189", "Google Chrome";v="150.0.7871.189"',
        },
    }


def bridge_payload(identity=None, proxy=""):
    identity = recorded_identity() if identity is None else identity
    transport = browser_transport(identity)
    return {
        "ua": identity["ua"], "identity": identity,
        "metadata": browser_metadata(identity), "transport": transport,
        "impersonate": transport["impersonate"], "deviceId": "fixture-device",
        "flow": "chatgpt_checkout", "proxy": proxy, "cookieHeader": COOKIE,
        "pageUrl": "https://chatgpt.com/", "sentinelOrigin": "https://chatgpt.com",
    }


def run_vm(payload=None, *, mode="process", payloads=None):
    if NODE is None:
        pytest.skip("Node is required for the offline Sentinel VM contract")
    config = {"mode": mode, "payload": payload, "payloads": payloads}
    process = subprocess.run(
        [NODE, str(HARNESS)], input=json.dumps(config), text=True, capture_output=True,
        env={**os.environ, "TZ": "UTC"}, timeout=15, check=False,
    )
    assert process.returncode == 0, process.stderr
    return json.loads(process.stdout)


def observation(result):
    assert not result.get("error"), result
    return json.loads(json.loads(result["main"])["t"])


@pytest.fixture
def helper():
    spec = importlib.util.spec_from_file_location("sentinel_curl_identity_test", HELPER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_mint_passes_recorded_identity_metadata_target_and_timezone(monkeypatch):
    identity = recorded_identity()
    captured = {}
    checked = []
    native_validate = sentinel.validate_transport

    def validate(target):
        checked.append(target)
        return native_validate(target)

    def run(command, **kwargs):
        captured.update(json.loads(kwargs["input"]))
        captured["env"] = kwargs["env"]
        return SimpleNamespace(stdout=json.dumps({"main": json.dumps({"p": "offline-p", "c": "offline-c"})}).encode())

    monkeypatch.setattr(sentinel, "validate_transport", validate)
    monkeypatch.setattr(sentinel.subprocess, "run", run)
    token = sentinel.mint(
        flow="chatgpt_checkout", device_id="fixture-device", user_agent=UA,
        identity=identity, impersonate="chrome150", cookie_header=COOKIE, proxy=PROXIES[1],
        language="unused-language", screen_w=1920, cores=8,
    )
    assert token == {"p": "offline-p", "c": "offline-c"}
    assert checked == ["chrome150"]
    assert captured["identity"] == identity
    assert captured["metadata"] == browser_metadata(identity)
    assert captured["transport"] == browser_transport(identity)
    assert captured["impersonate"] == "chrome150"
    assert captured["env"]["TZ"] == "Asia/Shanghai"
    assert captured["cookieHeader"] == COOKIE
    assert captured["proxy"] == PROXIES[1]
    assert identity == recorded_identity()


@pytest.mark.parametrize("problem", ["missing-target", "wrong-target", "wrong-ua", "missing-ua", "wrong-ch", "unsupported", "wrong-device"])
def test_mint_rejects_identity_before_subprocess(monkeypatch, problem):
    identity = recorded_identity()
    target = "chrome150"
    ua = UA
    if problem == "missing-target":
        target = ""
    elif problem == "wrong-target":
        target = "chrome136"
    elif problem == "wrong-ua":
        ua = UA.replace("150", "136")
    elif problem == "missing-ua":
        identity.pop("ua")
    elif problem == "wrong-ch":
        identity["client_hints"]["sec-ch-ua"] = '"Chromium";v="136"'
    elif problem == "unsupported":
        ua = identity["ua"] = UA.replace("150.0", "999.0")
        identity["client_hints"] = {}
        target = "chrome999"
    elif problem == "wrong-device":
        identity["device_id"] = "different-device"
    monkeypatch.setattr(sentinel.subprocess, "run", lambda *args, **kwargs: pytest.fail("Node started before identity validation"))
    with pytest.raises(DomainError) as exc:
        sentinel.mint(flow="chatgpt_checkout", device_id="fixture-device", user_agent=ua,
                      identity=identity, impersonate=target)
    assert exc.value.code == ErrorCode.CHECKOUT_UPSTREAM_ERROR


def test_mint_legacy_arguments_derive_exact_transport(monkeypatch):
    captured = {}

    def run(command, **kwargs):
        captured.update(json.loads(kwargs["input"]))
        return SimpleNamespace(stdout=b'{"main":"{\\"p\\":\\"offline-p\\",\\"c\\":\\"offline-c\\"}"}')

    monkeypatch.setattr(sentinel.subprocess, "run", run)
    assert sentinel.mint(flow="chatgpt_checkout", device_id="fixture-device", user_agent=UA,
                         language="ja-JP", timezone="Asia/Tokyo", screen_w=1440, screen_h=900,
                         avail_h=850, platform="Win32", cores=12)["c"] == "offline-c"
    assert captured["impersonate"] == "chrome150"
    assert captured["identity"]["languages"] == ["ja-JP"]
    assert captured["identity"]["screen_w"] == 1440
    assert captured["identity"]["cores"] == 12


def test_mint_surfaces_child_transport_identity_error(monkeypatch):
    monkeypatch.setattr(sentinel.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(stdout=b'{"error":"offline mismatch","identity_error":true}'))
    with pytest.raises(DomainError) as exc:
        sentinel.mint(flow="chatgpt_checkout", device_id="fixture-device", user_agent=UA,
                      identity=recorded_identity(), impersonate="chrome150")
    assert exc.value.code == ErrorCode.CHECKOUT_UPSTREAM_ERROR


@pytest.mark.parametrize("proxy", PROXIES)
@pytest.mark.parametrize("mode", ["process", "daemon"])
def test_vm_preserves_recorded_fields_and_dispatches_exact_target(proxy, mode):
    payload = bridge_payload(proxy=proxy)
    identity = payload["identity"]
    output = run_vm(payload, mode=mode)
    seen = observation(output["results"][0])
    assert seen["ua"] == UA
    assert seen["platform"] == "Win32"
    assert seen["language"] == identity["locale"]
    assert seen["languages"] == identity["languages"]
    assert seen["cores"] == 6
    assert seen["memory"] == 4
    assert seen["touch"] == 5
    assert seen["dpr"] == 1.75
    assert seen["screen"] == {"width": 1536, "height": 960, "availWidth": 1500, "availHeight": 900,
                              "colorDepth": 30, "pixelDepth": 30, "availLeft": 0, "availTop": 0}
    assert seen["viewport"] == [1111, 777]
    assert seen["visualViewport"]["width"] == 1111
    assert seen["visualViewport"]["height"] == 777
    metadata = browser_metadata(identity)
    assert seen["uaData"] == {key: metadata[key] for key in ("brands", "mobile", "platform")}
    assert seen["high"] == {**{key: value for key, value in metadata.items() if key != "fullVersion"},
                            "uaFullVersion": metadata["fullVersion"]}
    assert seen["cookie"] == COOKIE
    actual = [call for call in output["calls"] if not call["payload"].get("validate_only")]
    assert len(actual) == 1
    assert actual[0]["via"] == mode
    sent = actual[0]["payload"]
    assert sent["impersonate"] == "chrome150"
    assert sent["transport"] == payload["transport"]
    assert sent["proxy"] == proxy
    assert sent["body"] == "offline-fixture-body"
    assert sent["headers"]["cookie"] == COOKIE
    assert sent["headers"]["user-agent"] == UA
    assert sent["headers"]["accept-language"] == identity["accept_language"]
    assert {key: value for key, value in sent["headers"].items() if key.startswith("sec-ch-ua")} == identity["client_hints"]
    if mode == "daemon":
        assert output["spawned"] == []
        assert output["calls"][0]["payload"] == {"validate_only": True, "impersonate": "chrome150", "transport": payload["transport"]}
    else:
        assert output["spawned"][0]["daemonSocket"] == ""
        assert output["spawned"][0]["argv"][0].endswith("sentinel_curl_fetch.py")


def test_vm_preserves_empty_hints_for_firefox():
    identity = recorded_identity()
    identity["ua"] = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:147.0) Gecko/20100101 Firefox/147.0"
    identity["client_hints"] = {}
    output = run_vm(bridge_payload(identity))
    seen = observation(output["results"][0])
    assert seen["uaData"] is None
    assert seen["high"] is None
    assert seen["vendor"] == ""
    assert seen["hasChrome"] is False
    sent = output["calls"][0]["payload"]
    assert sent["impersonate"] == "firefox147"
    assert not any(key.startswith("sec-ch-ua") for key in sent["headers"])


def test_vm_accepts_parent_chrome133_native_variant():
    identity = recorded_identity()
    identity["ua"] = UA.replace("150.0", "133.0")
    identity["client_hints"] = {}
    output = run_vm(bridge_payload(identity))
    observation(output["results"][0])
    assert output["calls"][0]["payload"]["impersonate"] == "chrome133a"


@pytest.mark.parametrize("problem", ["missing-identity", "missing-target", "wrong-target", "wrong-ua", "wrong-major", "wrong-hints", "invalid-timezone"])
def test_vm_rejects_inconsistent_identity_before_sdk_or_transport(problem):
    payload = bridge_payload()
    if problem == "missing-identity":
        payload.pop("identity")
    elif problem == "missing-target":
        payload.pop("impersonate")
    elif problem == "wrong-target":
        payload["impersonate"] = "chrome136"
    elif problem == "wrong-ua":
        payload["ua"] = UA.replace("150", "136")
    elif problem == "wrong-major":
        payload["transport"]["major"] = 136
    elif problem == "wrong-hints":
        payload["identity"]["client_hints"]["sec-ch-ua"] = '"Chromium";v="136"'
    elif problem == "invalid-timezone":
        payload["identity"]["timezone"] = "Invalid/Fixture"
    output = run_vm(payload)
    assert output["results"][0]["identity_error"] is True
    assert output["calls"] == []
    assert output["spawned"] == []
    assert output["sdkLoads"] == 0


def test_vm_old_daemon_probes_without_url_then_uses_same_target_in_process():
    output = run_vm(bridge_payload(proxy=PROXIES[1]), mode="old-daemon")
    observation(output["results"][0])
    assert len(output["calls"]) == 2
    probe, request = output["calls"]
    assert probe["via"] == "daemon"
    assert probe["payload"]["validate_only"] is True
    assert "url" not in probe["payload"]
    assert request["via"] == "process"
    assert probe["payload"]["impersonate"] == request["payload"]["impersonate"] == "chrome150"
    assert request["payload"]["proxy"] == PROXIES[1]
    assert output["spawned"][0]["daemonSocket"] == ""


@pytest.mark.parametrize("mode", ["reject-daemon", "conflicting-daemon", "reject-process"])
def test_vm_transport_identity_errors_stop_without_fallback(mode):
    output = run_vm(bridge_payload(), mode=mode)
    assert output["results"][0]["identity_error"] is True
    assert len(output["calls"]) == 1
    if mode.endswith("daemon"):
        assert output["spawned"] == []
        assert "url" not in output["calls"][0]["payload"]


def test_vm_timezones_stay_isolated_across_concurrent_sessions():
    first = bridge_payload()
    second = deepcopy(first)
    second["identity"]["timezone"] = "America/New_York"
    output = run_vm(payloads=[first, second])
    shanghai, new_york = [observation(result) for result in output["results"]]
    assert output["hostTZ"] == "UTC"
    assert shanghai["timezone"] == "Asia/Shanghai"
    assert new_york["timezone"] == "America/New_York"
    assert shanghai["explicitTimezone"] == new_york["explicitTimezone"] == "UTC"
    assert shanghai["winterOffset"] == shanghai["summerOffset"] == -480
    assert new_york["winterOffset"] == 300
    assert new_york["summerOffset"] == 240
    assert (shanghai["winterHour"], shanghai["winterDay"]) == (8, 15)
    assert (new_york["winterHour"], new_york["winterDay"]) == (19, 14)
    assert shanghai["localizedTime"] == "08:00:00"
    assert new_york["localizedTime"] == "19:00:00"
    assert "GMT+0800" in shanghai["winterText"]
    assert "GMT-0500" in new_york["winterText"]
    assert "Asia/Shanghai" in shanghai["dateFunction"]
    assert "America/New_York" in new_york["dateFunction"]
    assert shanghai["localEpoch"] == shanghai["parsedLocal"] == shanghai["stringLocal"] == 1705276800000
    assert new_york["localEpoch"] == new_york["parsedLocal"] == new_york["stringLocal"] == 1705323600000
    assert shanghai["explicitUTC"] == new_york["explicitUTC"] == 1705305600000
    assert shanghai["changedHour"] == new_york["changedHour"] == 9


def test_vm_config_array_uses_recorded_languages_screen_and_cores():
    output = run_vm(bridge_payload())
    main = json.loads(output["results"][0]["main"])
    config = json.loads(base64.b64decode(main["p"][7:-2]))
    assert config[0] == 1536 + 960
    assert config[4] == UA
    assert config[7] == "zh-CN"
    assert config[8] == "zh-CN,zh,en-US"
    assert config[16] == 6


def helper_payload(proxy=""):
    payload = bridge_payload(proxy=proxy)
    return {
        "url": "https://sentinel.invalid/offline-fixture", "method": "POST", "body": "fixture-body",
        "headers": {"user-agent": UA, "accept-language": payload["identity"]["accept_language"],
                    "cookie": COOKIE, **payload["identity"]["client_hints"]},
        "proxy": proxy, "identity": payload["identity"], "transport": payload["transport"],
        "impersonate": payload["impersonate"],
    }


@pytest.mark.parametrize("proxy", PROXIES)
def test_curl_wrapper_keeps_exact_target_headers_and_proxy(helper, monkeypatch, proxy):
    calls = []

    def request(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(status_code=200, text="fixture-response")

    monkeypatch.setattr(helper.requests, "request", request)
    payload = helper_payload(proxy)
    assert helper.handle(payload) == {"status": 200, "body": "fixture-response", "impersonate": "chrome150"}
    assert len(calls) == 1
    sent = calls[0]
    assert sent["impersonate"] == "chrome150"
    assert sent["headers"] == payload["headers"]
    assert sent["proxy"] == (proxy or None)
    assert sent["curl_options"][CurlOpt.PROXY] == proxy
    assert sent["curl_options"][CurlOpt.NOPROXY] == ""
    assert sent["default_headers"] is False
    assert sent["data"] == "fixture-body"


@pytest.mark.parametrize("problem", ["missing-target", "unsupported", "alias-target", "conflicting-target", "conflicting-bound-browser", "conflicting-ua", "duplicate-ua", "conflicting-language", "conflicting-hints"])
def test_curl_wrapper_rejects_identity_before_request(helper, monkeypatch, problem):
    payload = helper_payload()
    if problem == "missing-target":
        payload.pop("impersonate")
    elif problem == "unsupported":
        payload["impersonate"] = payload["transport"]["impersonate"] = "chrome999"
    elif problem == "alias-target":
        payload["impersonate"] = payload["transport"]["impersonate"] = "chrome"
    elif problem == "conflicting-target":
        payload["impersonate"] = "chrome136"
    elif problem == "conflicting-bound-browser":
        payload["impersonate"] = payload["transport"]["impersonate"] = "chrome136"
        payload["transport"]["major"] = 136
    elif problem == "conflicting-ua":
        payload["headers"]["user-agent"] = "stale-UA"
    elif problem == "duplicate-ua":
        payload["headers"]["User-Agent"] = "stale-UA"
    elif problem == "conflicting-language":
        payload["headers"]["accept-language"] = "stale-language"
    elif problem == "conflicting-hints":
        payload["headers"]["sec-ch-ua"] = '"Chromium";v="136"'
    monkeypatch.setattr(helper.requests, "request", lambda **kwargs: pytest.fail("Request started before identity validation"))
    with pytest.raises(helper.TransportIdentityError):
        helper.handle(payload)


def test_curl_wrapper_daemon_preflight_only_validates_native_target(helper, monkeypatch):
    monkeypatch.setattr(helper.requests, "request", lambda **kwargs: pytest.fail("Preflight performed a network request"))
    assert helper.handle({"validate_only": True, "impersonate": "chrome150"}) == {"validated": True, "impersonate": "chrome150"}
