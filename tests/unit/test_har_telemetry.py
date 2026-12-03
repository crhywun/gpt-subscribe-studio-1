"""Stripe/ChatGPT telemetry replayed from the 2026-10-29 capture."""
from __future__ import annotations

import base64
import json
import urllib.parse

import httpx

from gss_core.har_device import DeviceProfile
from gss_core.har_telemetry import (
    PHASE_ELEMENTS,
    PHASE_TAX_ID,
    StripeTelemetry,
    TelemetryContext,
    catalog_info,
)

HAR_SHA = "bc41b1b7d1b217685d6de05e508788c34fc440ff2ad4baa800f5bf6440a0b9a5"
CAPTURED_STRIPE_JS_ID = "22b274fb-1ad3-4d9c-b600-bc766c663b91"
CAPTURED_EMAIL = "fixture@example.test"


class Recorder:
    def __init__(self):
        self.requests = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "m.stripe.com":
            return httpx.Response(200, json={"guid": "srv-guid", "muid": "srv-muid", "sid": "srv-sid"})
        return httpx.Response(200, json={})

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler))


def build(recorder: Recorder, *, legacy_fingerprints=False, **kwargs):
    device = DeviceProfile.random(country="JP", seed="telemetry")
    ctx = TelemetryContext(
        device=device,
        key="pk_live_fixture",
        currency="JPY",
        amount=1499,
        email="fixture@example.test",
        country="JP",
        customer_id="cus_fixture",
        **kwargs,
    )
    return device, StripeTelemetry(recorder.client(), ctx, legacy_fingerprints=legacy_fingerprints)


def _decode_fingerprint(request: httpx.Request) -> dict:
    raw = base64.b64decode(request.content.decode()).decode()
    return json.loads(urllib.parse.unquote(raw))


def test_catalog_matches_capture():
    info = catalog_info()
    assert info["har_sha256"] == HAR_SHA
    assert info["events"] == 269
    assert info["unique_events"] == 144
    assert info["stripe_event_posts"] == 82
    assert info["stripe_js_build"] == "01fea00c60"


def test_fingerprint_registration_shape():
    recorder = Recorder()
    device, telemetry = build(recorder, legacy_fingerprints=True)
    original = (device.guid, device.muid, device.sid)
    telemetry.register()

    posts = [r for r in recorder.requests if r.url.host == "m.stripe.com" and r.url.path == "/6"]
    assert len(posts) == 4

    first = _decode_fingerprint(posts[0])
    assert first["v2"] == 1 and first["a"] is None
    assert first["b"]["d"] == original[1] and first["b"]["e"] == original[2]
    assert first["b"]["u"] == "chatgpt.com"
    assert len(first["h"]) == 20

    second = _decode_fingerprint(posts[1])
    assert second["v2"] == 2
    assert second["a"]["d"]["v"] == device.platform
    assert second["a"]["f"]["v"] == device.frame_size
    assert second["a"]["l"]["v"] == device.ua

    mouse = _decode_fingerprint(posts[2])
    assert mouse["source"] == "mouse-timings-10-v2" and mouse["data"] == []
    mouse10 = _decode_fingerprint(posts[3])
    assert mouse10["source"] == "mouse-timings-10" and len(mouse10["data"]) == 10

    # the server-assigned ids win once returned, and the device adopts them
    assert telemetry.guid == "srv-guid"
    assert (device.guid, device.muid, device.sid) == ("srv-guid", "srv-muid", "srv-sid")
    assert posts[0].headers["cookie"] == f"m={original[0]}"


def test_events_are_batched_in_capture_order():
    recorder = Recorder()
    device, telemetry = build(recorder)
    telemetry.emit_through(PHASE_ELEMENTS)

    posts = [r for r in recorder.requests if r.url.host == "r.stripe.com"]
    assert posts, "expected r.stripe.com batches"
    assert all(r.url.path == "/b" for r in posts)

    seen = []
    for request in posts:
        fields = dict(urllib.parse.parse_qsl(request.content.decode()))
        assert fields["client_id"] == "stripe-js"
        events = json.loads(fields["events"])
        assert int(fields["num_requests"]) == len(events)
        seen.extend(events)

    names = [event["event_name"] for event in seen]
    assert names[0] == "elements.controller.load"
    assert names[1] == "elements.cdn.load"
    # every event keeps the capture's common fields
    for event in seen:
        assert event["os"] == device.os_label
        assert event["browserFamily"] == "Chrome"
        assert event["stripe_js_id"] == device.stripe_js_id
        assert isinstance(event["created"], int)


def test_no_captured_device_or_identity_survives():
    recorder = Recorder()
    device, telemetry = build(recorder, legacy_fingerprints=True)
    original = (device.guid, device.muid, device.sid)
    telemetry.register()
    telemetry.emit_through(PHASE_TAX_ID)

    event_blob = "".join(
        urllib.parse.unquote(r.content.decode())
        for r in recorder.requests if r.url.host == "r.stripe.com"
    )
    fingerprint_blob = "".join(
        urllib.parse.unquote(base64.b64decode(r.content.decode()).decode())
        for r in recorder.requests if r.url.host == "m.stripe.com"
    )
    blob = event_blob + fingerprint_blob

    for leaked in (CAPTURED_STRIPE_JS_ID, CAPTURED_EMAIL, "51HOrSwC6h1nxGoI3",
                   "237d4886-0547-4227-89ae-35e884abc758a53e3c"):
        assert leaked not in blob

    # the beacons carry the freshly generated device
    assert device.stripe_js_id in event_blob
    assert device.muid in fingerprint_blob


def test_all_events_materialise_without_placeholders():
    recorder = Recorder()
    _, telemetry = build(recorder)
    telemetry.flush()
    for request in recorder.requests:
        if request.url.host != "r.stripe.com":
            continue
        events = json.loads(dict(urllib.parse.parse_qsl(request.content.decode()))["events"])
        text = json.dumps(events)
        assert "{{" not in text


def test_passive_captcha_token_reaches_events():
    recorder = Recorder()
    _, telemetry = build(recorder)
    telemetry.ctx.hcaptcha_token = "P1_fixture_token"
    telemetry.flush()

    seen = 0
    for request in recorder.requests:
        if request.url.host != "r.stripe.com":
            continue
        events = json.loads(dict(urllib.parse.parse_qsl(request.content.decode()))["events"])
        seen += sum(1 for e in events if e.get("passive_captcha_token") == "P1_fixture_token")
    assert seen > 0


def test_rum_schema_version_is_not_a_stripe_js_build():
    recorder = Recorder()
    _, telemetry = build(recorder)
    telemetry.flush()
    rum = []
    for request in recorder.requests:
        if request.url.host != "r.stripe.com":
            continue
        events = json.loads(dict(urllib.parse.parse_qsl(request.content.decode()))["events"])
        rum.extend(event for event in events if event.get("event_name") == "rum.stripejs")
    assert len(rum) == 7
    assert {event["version"] for event in rum} == {"3"}
