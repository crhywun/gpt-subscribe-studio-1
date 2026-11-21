"""Observed timings, real event gating and delivery isolation."""
import gzip
import json
from pathlib import Path
import runpy
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
import uuid

import pytest
from curl_cffi import CurlInfo

from gss_core.checkout_telemetry import CheckoutTelemetry, ObservedSession
from gss_core.plus_har_protocol import PlusHarProtocol


def test_observer_records_actual_curl_values_without_sensitive_input():
    state = CheckoutTelemetry("oaics_fixture")
    calls = []
    response = SimpleNamespace(status_code=402, headers={"request-id": "req_fixture"},
        infos={CurlInfo.TOTAL_TIME: 0.01, CurlInfo.APPCONNECT_TIME: 0.003})
    class HTTP:
        def post(self, url, **kwargs):
            calls.append((url, kwargs))
            return response
    clock = iter([1000000, 11000000])
    observed = ObservedSession(HTTP(), state, clock=lambda: next(clock), wall=lambda: 1700000000000000000)
    assert observed.post("https://api.stripe.com/v1/payment_intents/pi_private/confirm?client_secret=private_secret",
        json={"number": "4242424242424242", "cvc": "123"}) is response
    assert len(calls) == 1
    span = state.spans[0]
    assert span["duration_ms"] == 10
    assert span["outcome"] == "http_error"
    assert span["transport_timing"] == {"tls_complete_ms": 3, "total_ms": 10}
    assert span["request_id"] == "req_fixture"
    encoded = json.dumps(list(state.spans)) + json.dumps(state._queues)
    assert "4242424242424242" not in encoded and "private_secret" not in encoded
    assert "pi_private" not in encoded and '"cvc"' not in encoded


def test_network_error_is_observed_and_original_exception_is_preserved():
    state = CheckoutTelemetry()
    error = TimeoutError("fixture sensitive provider message")
    class HTTP:
        def get(self, *args, **kwargs):
            raise error
    observed = ObservedSession(HTTP(), state)
    with pytest.raises(TimeoutError) as caught:
        observed.get("https://api.stripe.com/v1/elements/sessions")
    assert caught.value is error
    assert state.spans[0]["outcome"] == "network_error"
    assert state.spans[0]["error_type"] == "TimeoutError"
    assert "sensitive provider message" not in json.dumps(state._queues)


def test_telemetry_transport_does_not_observe_itself():
    state = CheckoutTelemetry()
    calls = []
    http = SimpleNamespace(post=lambda url, **kwargs: calls.append(url))
    observed = ObservedSession(http, state)
    observed.post("https://chatgpt.com/ces/statsc/flush")
    observed.post("https://r.stripe.com/b")
    assert len(calls) == 2 and not state.spans


def test_event_ids_and_semantic_duplicates_and_false_success_are_gated():
    state = CheckoutTelemetry("oaics_fixture")
    event_id, document_id = str(uuid.uuid4()), str(uuid.uuid4())
    assert not state.ui_event("result_shown", event_id=event_id, document_id=document_id, paid=False)
    assert state.ui_event("result_shown", event_id=event_id, document_id=document_id, paid=True)
    assert not state.ui_event("result_shown", event_id=str(uuid.uuid4()), document_id=document_id, paid=True)
    assert state.summary()["pending"]["events"] == 1


def test_delivery_retry_retains_event_identity_and_acknowledges_202():
    state = CheckoutTelemetry("oaics_fixture")
    eid = str(uuid.uuid4())
    state.ui_event("submit", event_id=eid, document_id=str(uuid.uuid4()))
    sent = []
    class HTTP:
        status = 503
        def post(self, url, **kwargs):
            sent.append((url, kwargs))
            return SimpleNamespace(status_code=self.status)
    http = HTTP()
    state.flush(http)
    assert state.summary()["pending"]["events"] == 1
    http.status = 202
    state.flush(http)
    assert state.summary()["pending"]["events"] == 0
    assert state.summary()["failures"]["events"] == 1
    for url, kwargs in sent:
        body = json.loads(gzip.decompress(kwargs["data"]))
        assert body["events"][0]["metadata"]["eventId"] == eid
        assert body["statsigMetadata"]["sessionID"] == state.session_id
        assert parse_qs(urlsplit(url).query)["ec"] == ["1"]
        assert kwargs["headers"]["statsig-event-count"] == "1"


def test_conditional_browser_reports_and_jsonl_logs_have_distinct_encodings():
    state = CheckoutTelemetry()
    state.begin_attempt()
    state.browser_report({"effectiveDirective": "script-src-elem", "disposition": "enforce",
        "documentURL": "https://app.example.test/?token=private", "blockedURL": "inline"}, event_id="report-fixture")
    calls = []
    def post(url, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(status_code=202)
    state.flush(SimpleNamespace(post=post))
    reports = next(call for call in calls if call["headers"]["content-type"] == "application/reports+json")
    assert json.loads(reports["data"])[0]["type"] == "csp-violation"
    assert b"private" not in reports["data"]
    logs = next(call for call in calls if call["headers"]["content-type"] == "text/plain")
    assert all(json.loads(line)["source"] == "gss" for line in logs["data"].splitlines())


def test_attempt_reuse_and_read_only_results_do_not_create_new_submissions():
    state = CheckoutTelemetry()
    first = state.begin_attempt("attempt-one", "document-one")
    assert state.begin_attempt("ignored", continuation=True) == first
    state.result("pending", "payment")
    state.result("pending", "payment")
    accepted = [m for m in state._queues["metrics"] if m["payload"]["metric"] == "checkout.attempt.accepted"]
    outcomes = [m for m in state._queues["metrics"] if m["payload"]["metric"] == "checkout.outcome"]
    assert len(accepted) == len(outcomes) == 1


def test_live_payment_path_records_facts_without_replaying_sdk_or_rum_catalog():
    harness = runpy.run_path(str(Path(__file__).with_name("test_plus_har_protocol.py")))
    engine = harness["build_harness"]()
    engine._prelude = PlusHarProtocol._prelude.__get__(engine)
    engine._flush = PlusHarProtocol._flush.__get__(engine)
    stripe = ObservedSession(engine.stripe, engine.runtime)
    engine._stripe_session = lambda: stripe
    result = engine.pay()
    assert result.state == "paid"
    assert not any(call[0] in {"ces", "emit"} for call in engine.telemetry.calls)
    assert sum(route == "/v1/confirmation_tokens" for _, route in engine.stripe.calls) == 1
    assert engine.runtime.spans
    encoded = json.dumps(engine.runtime._queues)
    assert "rum.stripejs" not in encoded and "resourceTiming" not in encoded
    assert '"outcome": "paid"' in encoded


def test_real_curl_transport_sends_four_channels_and_exposes_actual_timings(monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from curl_cffi.requests import Session
    from gss_core import checkout_telemetry as module
    received = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_GET(self):
            self.send_response(200)
            self.send_header("content-length", "0")
            self.end_headers()
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("content-length", "0")))
            received.append((self.path, self.headers.get("content-type"), body))
            self.send_response(202)
            self.send_header("content-length", "0")
            self.end_headers()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f"http://127.0.0.1:{server.server_port}"
    for channel, path in {"events": "/ces/v1/rgstr", "metrics": "/ces/statsc/flush",
                          "logs": "/ces/v1/telemetry/intake", "reports": "/ces/v1/telemetry/intake"}.items():
        monkeypatch.setitem(module.ENDPOINTS, channel, origin + path)
    state = CheckoutTelemetry("oaics_fixture")
    state.begin_attempt()
    state.ui_event("page_shown", event_id=str(uuid.uuid4()), document_id=str(uuid.uuid4()))
    state.browser_report({"effectiveDirective": "script-src-elem", "blockedURL": "inline"}, event_id="report")
    try:
        with Session(curl_infos=module.curl_timing_infos()) as http:
            observed = ObservedSession(http, state)
            assert observed.get(origin + "/health", timeout=1).status_code == 200
            assert state.spans[-1]["transport_timing"]["total_ms"] > 0
            assert state.spans[-1]["duration_ms"] > 0
            state.flush(observed)
        assert len(received) == 4
        assert all(count > 0 for count in state.summary()["sent"].values())
        assert not any(state.summary()["pending"].values())
        event_body = json.loads(gzip.decompress(next(body for path, _, body in received if "/rgstr?" in path)))
        assert event_body["events"][0]["metadata"]["eventParams"]["checkoutId"] == "oaics_fixture"
        assert any(mime == "application/reports+json" for _, mime, _ in received)
        assert any(mime == "text/plain" for _, mime, _ in received)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_outbox_and_deduplication_memory_are_bounded():
    state = CheckoutTelemetry()
    for index in range(2600):
        state.ui_event("submit", event_id=str(uuid.uuid4()), document_id="document", attempt_id=str(index))
    assert state.summary()["pending"]["events"] <= state.LIMIT
    assert len(state._seen) <= 2048
    assert state.dropped > 0
