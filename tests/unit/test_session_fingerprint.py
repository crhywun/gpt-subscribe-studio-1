"""Recorded session browser metadata must survive the whole checkout handoff."""
import importlib.util
import json
from pathlib import Path
import pytest

from gss_core.chatgpt import ChatGPTClient
from gss_core.har_device import DeviceProfile
from gss_core.plus_har_protocol import PlusHarProtocol, run_har_context
from gss_core.saved_cards import verification_session
from gss_core.session_token import parse_session_bundle
from gss_core.stripe_protocol import PaymentOutcome
from gss_core.browser_identity import identity_error
from gss_contracts.errors import DomainError


UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/150.0.7871.189 Safari/537.36")
HINTS = {
    "sec-ch-ua": '"Chromium";v="150", "Recorded Browser";v="150"',
    "sec-ch-ua-platform": '"Windows"',
    "sec-ch-ua-platform-version": '"15.0.0"',
    "sec-ch-ua-mobile": "?0",
}
LANGUAGE = "zh-CN,zh;q=0.9,en-US;q=0.6"


def session_export():
    return {
        "accessToken": "access-fixture", "sessionToken": "session-fixture",
        "deviceId": "recorded-device-fixture", "sessionId": "recorded-session-fixture",
        "fingerprint": {
            "navigator": {"userAgent": UA, "platform": "Win32", "language": "zh-CN",
                          "languages": ["zh-CN", "zh", "en-US"], "hardwareConcurrency": 12,
                          "deviceMemory": 16},
            "timezone": "Asia/Shanghai",
            "screen": {"width": 1536, "height": 864, "availHeight": 824},
            "viewport": {"width": 1280, "height": 720}, "devicePixelRatio": 1.25,
            "headers": {"Accept-Language": LANGUAGE, **HINTS,
                        "Authorization": "ignored-secret", "Cookie": "ignored-cookie"},
        },
    }


@pytest.fixture(autouse=True)
def isolated_devices(tmp_path, monkeypatch):
    monkeypatch.setenv("GSS_DEVICE_STORE", str(tmp_path / "devices.json"))


def native_statsig_export(key="statsigContext"):
    return {
        "accessToken": "native-access-fixture", "sessionToken": "native-session-fixture",
        key: {"userAgent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36",
              "locale": "en-US", "deviceId": "native-statsig-device-fixture",
              "ip": "198.51.100.17", "country": "JP", "region": "Tokyo", "adsSegmentId": 5618,
              "accessToken": "ignored-statsig-secret"},
    }


@pytest.mark.parametrize("key", ["statsigContext", "statsig_context"])
def test_native_statsig_browser_metadata_retained_without_tls_fallback(key, monkeypatch):
    raw = native_statsig_export(key)
    bundle = parse_session_bundle(json.dumps(raw))
    assert bundle.fingerprint["ua"] == raw[key]["userAgent"]
    assert bundle.fingerprint["locale"] == "en-US"
    assert bundle.device_id == "native-statsig-device-fixture"
    assert not {"ip", "country", "region", "adsSegmentId", "timezone", "screen_w", "screen_h"}.intersection(bundle.fingerprint)
    assert "ignored-statsig-secret" not in json.dumps(bundle.fingerprint)
    client = ChatGPTClient.from_raw_session(json.dumps(raw))
    requested = []
    def unsupported(target):
        requested.append(target)
        raise identity_error("synthetic unavailable native profile", impersonate=target)
    monkeypatch.setattr("gss_core.chatgpt.validate_transport", unsupported)
    try:
        client.apply_region_defaults("PH")
        assert client.language == "en-US"
        headers = client._identity_headers()
        assert headers["User-Agent"] == raw[key]["userAgent"]
        assert 'v="152"' in headers["sec-ch-ua"]
        assert headers["Accept-Language"].startswith("en-US")
        for name in ("http", "stripe_http"):
            with pytest.raises(DomainError):
                getattr(client, name)
        assert requested == ["chrome157", "chrome157"]
        assert client._identity_headers()["oai-device-id"] == bundle.device_id
    finally:
        client.close()


def test_explicit_fingerprint_and_device_override_statsig_fallback():
    raw = session_export()
    raw["statsigContext"] = native_statsig_export()["statsigContext"]
    bundle = parse_session_bundle(json.dumps(raw))
    assert bundle.fingerprint["ua"] == UA
    assert bundle.fingerprint["locale"] == "zh-CN"
    assert bundle.fingerprint["client_hints"] == HINTS
    assert bundle.device_id == "recorded-device-fixture"


def test_root_browser_metadata_overrides_statsig_fallback():
    raw = native_statsig_export()
    raw.update(userAgent=UA, locale="ja-JP")
    bundle = parse_session_bundle(json.dumps(raw))
    assert bundle.fingerprint["ua"] == UA
    assert bundle.fingerprint["locale"] == "ja-JP"
    assert bundle.device_id == "native-statsig-device-fixture"


def test_nested_statsig_export_survives_direct_protocol_handoff():
    raw = {"session": native_statsig_export(), "fingerprint": {"timezone": "Europe/London"}}
    engine = PlusHarProtocol(session=json.dumps(raw), country="PH")
    try:
        assert engine.device.ua == raw["session"]["statsigContext"]["userAgent"]
        assert engine.device.locale == "en-US"
        assert engine.device.timezone == "Europe/London"
    finally:
        engine.close()


def test_nested_export_and_header_metadata_survive_without_auth_headers():
    raw = {"session": session_export(), "fingerprint": {"viewport": {"width": 1200}}}
    bundle = parse_session_bundle(json.dumps(raw))
    assert bundle.device_id == "recorded-device-fixture"
    assert bundle.fingerprint["ua"] == UA
    assert bundle.fingerprint["viewport_w"] == 1200
    assert bundle.fingerprint["viewport_h"] == 720
    assert bundle.fingerprint["languages"] == ["zh-CN", "zh", "en-US"]
    assert bundle.fingerprint["client_hints"] == HINTS
    assert "ignored-secret" not in json.dumps(bundle.fingerprint)
    assert "ignored-cookie" not in json.dumps(bundle.fingerprint)


def test_recorded_headers_override_root_metadata():
    raw = session_export()
    raw["userAgent"] = "old-root-UA"
    raw["fingerprint"].pop("navigator")
    raw["fingerprint"]["headers"]["User-Agent"] = UA
    bundle = parse_session_bundle(json.dumps(raw))
    assert bundle.fingerprint["ua"] == UA
    assert bundle.fingerprint["locale"] == "zh-CN"


def test_client_retains_recorded_browser_when_billing_country_changes():
    client = ChatGPTClient.from_raw_session(json.dumps(session_export()))
    client.apply_region_defaults("PH")
    assert client.language == "zh-CN"
    assert client.timezone == "Asia/Shanghai"
    assert client.browser_timezone_offset_min == -480
    headers = client._identity_headers()
    assert headers["User-Agent"] == UA
    assert headers["Accept-Language"] == LANGUAGE
    assert headers["oai-device-id"] == "recorded-device-fixture"
    assert {key: headers[key] for key in HINTS} == HINTS
    assert client.sentinel_profile["platform"] == "Win32"
    assert client.sentinel_profile["screen_w"] == 1536
    assert client.sentinel_profile["screen_h"] == 864
    assert client.sentinel_profile["cores"] == 12


def test_both_http_clients_use_recorded_headers_without_network():
    client = ChatGPTClient.from_raw_session(json.dumps(session_export()))
    try:
        for http in (client.http, client.stripe_http):
            assert http.headers["User-Agent"] == UA
            assert http.headers["Accept-Language"] == LANGUAGE
            assert http.headers["sec-ch-ua"] == HINTS["sec-ch-ua"]
    finally:
        client.close()


def test_direct_protocol_reads_session_before_selecting_device():
    engine = PlusHarProtocol(session=json.dumps(session_export()), country="PH")
    try:
        device = engine.device
        assert device.ua == UA
        assert device.platform == "Win32"
        assert device.locale == "zh-CN"
        assert device.timezone == "Asia/Shanghai"
        assert (device.screen_w, device.screen_h, device.avail_h, device.dpr) == (1536, 864, 824, 1.25)
        assert device.accept_language() == LANGUAGE
        assert device.client_hint_headers() == HINTS
        assert device.stripe_headers()["sec-ch-ua"] == HINTS["sec-ch-ua"]
        assert device.frame_size.endswith("1.25r")
    finally:
        engine.close()


def test_restored_context_keeps_checkout_ids_and_recorded_browser(monkeypatch):
    client = ChatGPTClient.from_raw_session(json.dumps(session_export()))
    old = DeviceProfile.random(country="US", seed="legacy")
    context = {"har_device": old.to_dict(), "intent_id": "pi_fixture", "intent_secret": "pi_fixture_secret"}
    monkeypatch.setattr("gss_core.plus_har_protocol.restore_account", lambda *args: "account-fixture")

    def inspect(self):
        assert self.read_only
        assert self.device.ua == UA
        assert self.device.timezone == "Asia/Shanghai"
        assert self.device.guid == old.guid
        assert self.device.stripe_js_id == old.stripe_js_id
        assert self.intent_id == "pi_fixture"
        return PaymentOutcome(state="pending", message="still pending")

    monkeypatch.setattr(PlusHarProtocol, "pay", inspect)
    result = run_har_context(client, context, {"country": "PH", "currency": "PHP"}, read_only=True)
    assert result["state"] == "pending"
    assert context["har_device"]["ua"] == UA
    assert context["har_device"]["guid"] == old.guid


def test_verification_session_round_trip_preserves_browser(monkeypatch):
    client = ChatGPTClient.from_raw_session(json.dumps(session_export()))
    monkeypatch.setattr("gss_core.saved_cards.restore_account", lambda *args: "account-fixture")
    restored = ChatGPTClient.from_raw_session(verification_session(client, "account-fixture"))
    assert restored.browser_identity == client.browser_identity
    assert restored.ua == UA
    assert restored._identity_headers()["Accept-Language"] == LANGUAGE


def test_firefox_export_does_not_get_chromium_hints():
    raw = session_export()
    raw["fingerprint"] = {
        "userAgent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:160.0) Gecko/20100101 Firefox/160.0",
        "language": "en-GB", "timezone": "Europe/London",
    }
    client = ChatGPTClient.from_raw_session(json.dumps(raw))
    assert not any(key.startswith("sec-ch-ua") for key in client._identity_headers())
    engine = PlusHarProtocol(session="", client=client, country="PH")
    assert engine.device.ua == client.ua
    assert not any(key.startswith("sec-ch-ua") for key in engine.device.web_headers(referer="https://chatgpt.com/"))


def test_plain_sessions_keep_existing_region_defaults():
    client = ChatGPTClient.from_raw_session("access-only-fixture")
    client.apply_region_defaults("PH")
    assert client.language == "en-PH"
    assert client.timezone == "Asia/Manila"
    assert client.fingerprint == {}
    assert client.ua.startswith("Mozilla/5.0")


def test_solver_consumes_recorded_browser_context():
    path = Path(__file__).resolve().parents[2] / "tools" / "llm-solver" / "server.py"
    spec = importlib.util.spec_from_file_location("passive_solver_fixture", path)
    solver = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(solver)
    fp = parse_session_bundle(json.dumps(session_export())).fingerprint
    options = solver.browser_context_options(fp)
    assert options["user_agent"] == UA
    assert options["locale"] == "zh-CN"
    assert options["timezone_id"] == "Asia/Shanghai"
    assert options["screen"] == {"width": 1536, "height": 864}
    assert options["viewport"] == {"width": 1280, "height": 720}
    assert options["device_scale_factor"] == 1.25
    assert options["extra_http_headers"]["Accept-Language"] == LANGUAGE
    assert {key: options["extra_http_headers"][key] for key in HINTS} == HINTS


def test_outer_partial_hints_keep_nested_recorded_hints():
    raw = {"session": session_export(),
           "fingerprint": {"client_hints": {"sec-ch-ua-mobile": "?1"}}}
    fingerprint = parse_session_bundle(json.dumps(raw)).fingerprint
    assert fingerprint["client_hints"] == {**HINTS, "sec-ch-ua-mobile": "?1"}


@pytest.mark.parametrize("partial", [{}, {"timezone": "Asia/Tokyo"}])
def test_partial_session_keeps_restored_browser_before_account_refresh(monkeypatch, partial):
    original = PlusHarProtocol(session=json.dumps(session_export()), country="PH").device
    raw = session_export()
    raw["fingerprint"] = partial
    client = ChatGPTClient.from_raw_session(json.dumps(raw))
    context = {"har_device": original.to_dict()}

    def restore(client, expected):
        assert client.ua == UA
        assert client.sentinel_profile["screen_w"] == 1536
        assert client.timezone == partial.get("timezone", "Asia/Shanghai")
        return "account-fixture"

    def inspect(self):
        assert self.device.ua == UA
        assert self.device.guid == original.guid
        assert self.device.screen_w == 1536
        assert self.device.timezone == partial.get("timezone", "Asia/Shanghai")
        return PaymentOutcome(state="pending", message="pending")

    monkeypatch.setattr("gss_core.plus_har_protocol.restore_account", restore)
    monkeypatch.setattr(PlusHarProtocol, "pay", inspect)
    assert run_har_context(client, context, {"country": "PH"}, read_only=True)["state"] == "pending"


@pytest.mark.parametrize("firefox", [False, True])
def test_outgoing_headers_keep_recorded_hints_on_the_wire(firefox):
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class EchoHeaders(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            body = json.dumps({key.lower(): value for key, value in self.headers.items()}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    raw = session_export()
    if firefox:
        raw["fingerprint"] = {
            "userAgent": "Mozilla/5.0 (X11; Linux x86_64; rv:147.0) Gecko/20100101 Firefox/147.0",
            "language": "en-GB", "timezone": "Europe/London",
        }
    client = ChatGPTClient.from_raw_session(json.dumps(raw))
    engine = PlusHarProtocol(session="", client=client)
    server = ThreadingHTTPServer(("127.0.0.1", 0), EchoHeaders)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/headers"
        for transport in (client.http, client.stripe_http, engine._web_session(), engine._stripe_session()):
            headers = transport.get(url, timeout=5).json()
            assert headers["user-agent"] == client.ua
            actual_hints = {key: value for key, value in headers.items() if key.startswith("sec-ch-ua")}
            if firefox:
                assert actual_hints == {}
            else:
                assert actual_hints == HINTS
                assert headers["accept-language"] == LANGUAGE
    finally:
        engine.close()
        client.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_solver_applies_recorded_brands_and_language_order():
    import asyncio

    path = Path(__file__).resolve().parents[2] / "tools" / "llm-solver" / "server.py"
    spec = importlib.util.spec_from_file_location("passive_solver_cdp_fixture", path)
    solver = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(solver)
    sent = {}

    class CDP:
        async def send(self, method, params):
            sent.update(method=method, params=params)

    class Context:
        async def new_cdp_session(self, page):
            return CDP()

    fp = parse_session_bundle(json.dumps(session_export())).fingerprint
    asyncio.run(solver.apply_browser_identity(Context(), object(), fp))
    assert sent["method"] == "Network.setUserAgentOverride"
    assert sent["params"]["acceptLanguage"] == LANGUAGE
    assert sent["params"]["platform"] == "Win32"
    assert sent["params"]["userAgentMetadata"]["brands"] == [
        {"brand": "Chromium", "version": "150"},
        {"brand": "Recorded Browser", "version": "150"},
    ]
