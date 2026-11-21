"""A login batch exposes status separately from private session handoff."""
from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

from gss_api import session_logins
from gss_api.main import create_app
from gss_api.store import store
from gss_core.vault import vault


@pytest.fixture
def client(monkeypatch):
    class InlinePool:
        def submit(self, fn, *args):
            fn(*args)
    monkeypatch.setenv("GSS_USE_FAKE", "1")
    monkeypatch.setattr(session_logins, "_POOL", InlinePool())
    monkeypatch.setattr(session_logins, "session_proxy", lambda *args: "http://fixture-proxy.invalid:3010")
    session_logins._JOBS.clear()
    session_logins._SESSIONS.clear()
    store.clear()
    bundle = json.dumps({"accessToken": "private-fixture-access", "sessionToken": "private-fixture-session",
                         "deviceId": "fixture-device", "fingerprint": {"ua": "Fixture UA", "timezone": "Asia/Tokyo"}})
    monkeypatch.setattr(session_logins, "run_login", lambda *args, **kwargs: {
        "session": bundle, "fingerprint": {"ua": "Fixture UA", "timezone": "Asia/Tokyo"}, "seconds": 1,
    })
    yield TestClient(create_app())
    session_logins._JOBS.clear()
    session_logins._SESSIONS.clear()


def login(client):
    response = client.post("/api/session-logins", json={"lines": "a@example.com\tprivate-fixture-password\tJBSWY3DPEHPK3PXP", "country": "US"})
    assert response.status_code == 202, response.text
    return response.json()


def test_batch_status_omits_credentials_and_allows_explicit_session_import(client):
    job = login(client)
    assert job["state"] == "completed"
    assert job["entries"][0]["state"] == "succeeded"
    assert "private-fixture-password" not in json.dumps(job)
    assert "JBSWY3DPEHPK3PXP" not in json.dumps(job)
    assert "private-fixture-access" not in json.dumps(job)
    entry = job["entries"][0]
    response = client.get(f"/api/session-logins/{job['id']}/sessions/{entry['id']}")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert json.loads(response.json()["session"])["fingerprint"]["ua"] == "Fixture UA"
    assert response.json()["session_login_id"] == entry["id"]


def test_create_order_reuses_private_login_session_and_proxy(client):
    job = login(client)
    entry_id = job["entries"][0]["id"]
    response = client.post("/api/orders", json={"plan": "plus", "billing_country": "US", "session_login_id": entry_id})
    assert response.status_code == 201, response.text
    secrets = vault.get(response.json()["id"])
    assert secrets.proxy == "http://fixture-proxy.invalid:3010"
    assert json.loads(secrets.session)["accessToken"] == "private-fixture-access"
    assert "private-fixture-access" not in response.text
    assert "private-fixture-session" not in response.text


def test_checkout_country_change_requires_matching_login_exit(client):
    job = login(client)
    response = client.post("/api/orders", json={"plan": "plus", "billing_country": "PH", "session_login_id": job["entries"][0]["id"]})
    assert response.status_code == 409
    assert "相同结账地区" in response.text
    assert store.orders == {}


def test_expired_memory_slot_does_not_return_stale_session(client):
    job = login(client)
    entry_id = job["entries"][0]["id"]
    session_logins._SESSIONS[entry_id].expires_at = time.time()-1
    response = client.get(f"/api/session-logins/{job['id']}/sessions/{entry_id}")
    assert response.status_code == 409
    assert "private-fixture-access" not in response.text
    status = client.get(f"/api/session-logins/{job['id']}").json()
    assert status["entries"][0]["session_ready"] is False


def test_invalid_import_rejects_before_starting_a_job(client):
    response = client.post("/api/session-logins", json={"lines": "a@example.com secret-password invalid-secret", "country": "US"})
    assert response.status_code == 400
    assert "secret-password" not in response.text
    assert session_logins._JOBS == {}
