"""Capture must redact copies, preserve transport semantics, and never replay a write."""
from __future__ import annotations

import json
from types import SimpleNamespace
from urllib.parse import parse_qsl, unquote_plus, urlencode

import pytest

from gss_core.plus_har_protocol import _RecordingSession, _mask_payload

PAN = "4242424242424242"
CVC = "735"
TOKEN = "fixture_private_captcha_token"
SECRET = "pi_fixture_secret_private"


@pytest.mark.parametrize("encoded", [False, True, "lowercase"])
def test_nested_form_values_are_redacted_without_losing_field_names(encoded):
    pairs = [
        ("payment_method_data[card][number]", PAN),
        ("payment_method_data[card][cvc]", CVC),
        ("payment_method_data[card][exp_month]", "11"),
        ("payment_method_data[radar_options][hcaptcha_token]", TOKEN),
        ("payment_method_data[billing_details][email]", "fixture-holder@example.invalid"),
        ("client_secret", SECRET),
        ("client_context[currency]", "usd"),
        ("client_context[payment_method_types][0]", "link"),
        ("client_context[payment_method_types][1]", "card"),
        ("blank", ""), ("repeat", "one"), ("repeat", "two"),
    ]
    raw = urlencode(pairs) if encoded else "&".join(f"{k}={v}" for k, v in pairs)
    if encoded == "lowercase":
        raw = raw.replace("%5B", "%5b").replace("%5D", "%5d")
    clean = _mask_payload(raw)
    decoded = unquote_plus(clean)
    for value in (PAN, CVC, TOKEN, SECRET, "fixture-holder@example.invalid"):
        assert value not in decoded
    parsed = parse_qsl(clean, keep_blank_values=True)
    assert [key for key, _ in parsed] == [key for key, _ in pairs]
    assert ("client_context[currency]", "usd") in parsed
    assert [(key, value) for key, value in parsed if key == "repeat"] == [("repeat", "one"), ("repeat", "two")]
    assert ("blank", "") in parsed
    assert PAN in unquote_plus(raw), "redaction must not mutate the transmitted value"


def test_json_masks_nested_secrets_and_preserves_status_evidence():
    source = {"id": "pi_fixture", "status": "requires_payment_method", "amount": 2300, "currency": "usd",
        "client_secret": SECRET,
        "error": {"code": "card_declined", "decline_code": "generic_decline", "charge": "ch_fixture",
                  "payment_method": {"id": "pm_fixture", "card": {"number": PAN, "cvc": CVC, "last4": "4242"}}},
        "billing_details": {"email": "fixture-holder@example.invalid", "name": "Fixture Person",
                            "address": {"line1": "1 Fixture Street", "country": "US"}},
        "nested": [{"accessToken": "fixture_access_token", "hcaptcha_token": TOKEN, "cookie": "fixture=secret"}]}
    raw = json.dumps(source)
    clean = _mask_payload(raw)
    for value in (PAN, CVC, SECRET, TOKEN, "fixture_access_token", "fixture-holder@example.invalid", "Fixture Person", "1 Fixture Street", "fixture=secret"):
        assert value not in clean
    payload = json.loads(clean)
    assert payload["id"] == "pi_fixture"
    assert payload["amount"] == 2300
    assert payload["error"]["decline_code"] == "generic_decline"
    assert payload["error"]["charge"] == "ch_fixture"
    assert payload["error"]["payment_method"]["card"]["last4"] == "4242"
    assert payload["billing_details"]["address"]["country"] == "US"
    assert source["client_secret"] == SECRET


def test_numeric_json_card_fields_are_masked():
    clean = _mask_payload(json.dumps({"card": {"number": int(PAN), "cvc": int(CVC)}, "amount": 73500}))
    assert PAN not in clean and f'"cvc": {CVC}' not in clean
    assert json.loads(clean)["amount"] == 73500


def test_double_encoded_keys_and_json_flat_keys_cannot_hide_card_data():
    for raw in (urlencode({"payment_method_data%5Bcard%5D%5Bnumber%5D": PAN}),
                json.dumps({"payment_method_data[card][cvc]": CVC, "payment_method_data[radar_options][hcaptcha_token]": TOKEN})):
        clean = unquote_plus(unquote_plus(_mask_payload(raw)))
        assert PAN not in clean and CVC not in clean and TOKEN not in clean


class Transport:
    def __init__(self, response=None, error=None):
        self.response = response or SimpleNamespace(status_code=200, text='{"status":"accepted"}')
        self.error = error
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if self.error:
            raise self.error
        return self.response

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)


def test_capture_serialization_failure_does_not_replace_real_response_or_consume_stream():
    transport = Transport()
    records = []
    session = _RecordingSession(transport, lambda *row: records.append(row), "stripe")
    body = iter([b"fixture-body"])
    response = session.post("https://api.stripe.com/v1/confirmation_tokens", content=body, timeout=12)
    assert response is transport.response
    assert len(transport.calls) == 1
    assert transport.calls[0][2]["content"] is body
    assert list(body) == [b"fixture-body"]


@pytest.mark.parametrize("method", ["get", "post", "request"])
def test_transport_exception_is_preserved_and_recorded_once(method):
    error = TimeoutError("fixture response lost " + SECRET)
    transport = Transport(error=error)
    records = []
    session = _RecordingSession(transport, lambda *row: records.append(row), "stripe")
    url = "https://api.stripe.com/v1/payment_intents/pi_fixture?client_secret=" + SECRET
    with pytest.raises(TimeoutError) as caught:
        if method == "request":
            session.request("PUT", url, content=urlencode({"card[number]": PAN}))
        else:
            getattr(session, method)(url, content=urlencode({"card[number]": PAN}))
    assert caught.value is error
    assert len(transport.calls) == len(records) == 1
    assert records[0][3] == 0
    assert json.loads(records[0][5])["transport_error"] == "TimeoutError"
    assert SECRET not in str(records) and PAN not in str(records)


def test_capture_url_is_redacted_without_changing_actual_request():
    transport = Transport()
    records = []
    session = _RecordingSession(transport, lambda *row: records.append(row), "stripe")
    url = "https://api.stripe.com/v1/payment_intents/pi_fixture?client_secret=" + SECRET + "&expand=payment_method"
    response = session.get(url, headers={"Authorization": "Bearer fixture_private_auth"})
    assert response is transport.response
    assert transport.calls[0][1] == url
    assert transport.calls[0][2]["headers"]["Authorization"] == "Bearer fixture_private_auth"
    assert SECRET not in records[0][2]
    assert "expand=payment_method" in records[0][2]
    assert "fixture_private_auth" not in str(records)


def test_diagnostic_sink_failure_never_changes_response_or_retries():
    transport = Transport()
    def broken_sink(*args):
        raise OSError("fixture disk unavailable")
    session = _RecordingSession(transport, broken_sink, "stripe")
    assert session.post("https://api.stripe.com/v1/confirmation_tokens", content="amount=2300") is transport.response
    assert len(transport.calls) == 1


def test_unstructured_sensitive_body_is_not_written_verbatim():
    value = f"an unexpected card dump {PAN} and security code {CVC} with {TOKEN}"
    clean = _mask_payload(value)
    assert PAN not in clean and CVC not in clean and TOKEN not in clean


def test_encoded_blob_body_is_not_treated_as_plain_safe_text():
    clean = _mask_payload("data=" + "%7B%22client_secret%22%3A%22" + SECRET + "%22%7D")
    assert SECRET not in unquote_plus(clean)
