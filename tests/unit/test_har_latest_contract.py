"""Contracts supported by the 2026-11-14 Plus half-price capture."""
import json
import runpy
from pathlib import Path
from urllib.parse import parse_qsl

import httpx

from gss_core.har_device import DeviceProfile
from gss_core.har_telemetry import StripeTelemetry, TelemetryContext


def test_sdk_build_is_independent_of_the_device():
    first = DeviceProfile.random(country="PH", seed="first")
    second = DeviceProfile.random(country="PH", seed="second")
    assert first.fingerprint_id != second.fingerprint_id
    assert first._js_hash() == second._js_hash() == "334e88f07c"
    assert "stripe.js/334e88f07c; stripe-js-v3/334e88f07c" in first.payment_user_agent()


def test_emitted_configuration_uses_current_quote_and_recorded_browser():
    requests = []
    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={})
    device = DeviceProfile.random(country="PH", seed="configuration").with_session_fingerprint({
        "ua": "Mozilla/5.0 Firefox/160.0", "locale": "en-US",
    })
    telemetry = StripeTelemetry(httpx.Client(transport=httpx.MockTransport(handler)), TelemetryContext(
        device=device, key="pk_fixture", currency="PHP", amount=49107,
    ))
    telemetry.flush()
    events = [event for request in requests
              for event in json.loads(dict(parse_qsl(request.content.decode()))["events"])]
    assert events
    assert {event["browserFamily"] for event in events if "browserFamily" in event} == {"Firefox"}
    options = [event for event in events if "options-amount" in event]
    assert options and all(event["options-amount"] == "49107" for event in options)
    assert all(event["options-currency"] == "php" for event in options)
    assert {event["version"] for event in events if "version" in event} == {"334e88f07c", "3"}


def test_schema_defaults_are_not_added_to_another_event_type(monkeypatch):
    import gss_core.har_telemetry as module
    monkeypatch.setattr(module, "_CATALOG", {
        "defaults": {"event_name": "first", "sdk_specific": "value", "created": "{{created}}"},
        "sequence": [{"name": "second", "post": 1, "params": {}, "omit": ["sdk_specific"]}],
    })
    device = DeviceProfile.random(country="PH", seed="schema")
    telemetry = StripeTelemetry(None, TelemetryContext(device=device, key="pk_fixture", currency="PHP", amount=1))
    events = telemetry._next_post_group(1)
    assert events == [{"event_name": "second", "created": "{{created}}"}]


def test_latest_profile_omits_legacy_fingerprint_beacons():
    requests = []
    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={})
    device = DeviceProfile.random(country="PH", seed="no-beacons")
    telemetry = StripeTelemetry(httpx.Client(transport=httpx.MockTransport(handler)), TelemetryContext(
        device=device, key="pk_fixture", currency="PHP", amount=49107,
    ))
    telemetry.register()
    telemetry.beat(2)
    assert requests == []


def test_unbound_historical_ids_are_omitted_instead_of_fabricated():
    device = DeviceProfile.random(country="PH", seed="unbound")
    telemetry = StripeTelemetry(None, TelemetryContext(device=device, key="pk_fixture", currency="PHP", amount=1))
    rendered = telemetry._materialise({"id": "{{stripe_id}}", "items": ["{{stripe_id}}", "observed"]}, {})
    assert rendered == {"items": ["observed"]}


def test_session_actor_uses_identity_claims_only():
    import base64
    from gss_core.har_telemetry import session_actor
    payload = {"https://api.openai.com/auth": {"chatgpt_user_id": "user_fixture"},
               "https://api.openai.com/profile": {"email": "owner@example.test"}}
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    assert session_actor("header." + encoded + ".fixture") == {
        "user_id": "user_fixture", "email": "owner@example.test",
    }
    assert session_actor("opaque-fixture") == {}


def test_ces_registration_matches_sdk4_and_current_session_identity():
    import gzip
    requests = []
    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={})
    device = DeviceProfile.random(country="PH", seed="ces4")
    telemetry = StripeTelemetry(httpx.Client(transport=httpx.MockTransport(handler)), TelemetryContext(
        device=device, key="pk_fixture", currency="PHP", amount=49107,
        email="billing@example.test", country="US", account_id="account_fixture",
        actor={"user_id": "user_fixture", "email": "owner@example.test"},
    ))
    telemetry.ces_register()
    request = requests[0]
    payload = json.loads(gzip.decompress(request.content))
    assert request.url.params["sv"] == request.headers["statsig-sdk-version"] == "4.0.0"
    assert payload["statsigMetadata"]["sdkVersion"] == "4.0.0"
    user = payload["events"][0]["user"]
    assert user["userID"] == "user_fixture"
    assert user["email"] == "owner@example.test"
    assert "country" not in user
    assert "appVersion" not in user
    assert "ads_segment_id" not in user["customIDs"]
    assert "ads_segment_id" not in user["custom"]
    assert "plan_type" not in user["custom"]


def test_unknown_session_identity_does_not_generate_a_user_id():
    device = DeviceProfile.random(country="PH", seed="anonymous")
    telemetry = StripeTelemetry(None, TelemetryContext(device=device, key="pk_fixture", currency="PHP", amount=1))
    user = telemetry._ces_user()
    assert "userID" not in user and "email" not in user
    assert "account_id" not in user["customIDs"]


def test_extractor_replaces_captured_configuration_amounts():
    script = Path(__file__).resolve().parents[2] / "scripts" / "har_extract_stripe_events.py"
    scrub = runpy.run_path(str(script))["_scrub"]
    assert scrub({"options-amount": "55000", "options-currency": "php"}) == {
        "options-amount": "{{amount}}", "options-currency": "{{currency}}",
    }
