"""Order-scoped telemetry outboxes independent of the credential vault.

Only non-credential identities and whitelisted observations survive delivery.
Network delivery runs as a response background task, never as a payment retry.
"""
from __future__ import annotations

import os
from threading import RLock
import time

from gss_core.checkout_telemetry import CheckoutTelemetry, enabled
from gss_core.chatgpt import ChatGPTClient
from gss_core.har_telemetry import session_actor

_states: dict[str, tuple[float, CheckoutTelemetry]] = {}
_lock = RLock()
TTL = 1800


def state_for(order_id: str, checkout_id: str = "") -> CheckoutTelemetry:
    with _lock:
        now = time.monotonic()
        for key in [key for key, (expiry, _) in _states.items() if expiry <= now]:
            _states.pop(key, None)
        existing = _states.get(order_id)
        if existing is None:
            if len(_states) >= 2048:
                _states.pop(next(iter(_states)))
            state = CheckoutTelemetry(checkout_id)
            _states[order_id] = (now + TTL, state)
        else:
            state = existing[1]
            state.configure(checkout_id=checkout_id)
        return state


def schedule_delivery(tasks, state: CheckoutTelemetry, secrets=None) -> None:
    setting = os.environ.get("GSS_CHECKOUT_TELEMETRY_DELIVERY", "on").lower()
    if enabled() and setting not in {"off", "0", "false"}:
        tasks.add_task(deliver, state, secrets)


def deliver(state: CheckoutTelemetry, secrets=None) -> None:
    """Delivery acknowledgement is measured; no acceptance is assumed."""
    client = None
    http = None
    try:
        if secrets is not None:
            client = ChatGPTClient.from_raw_session(secrets.session, proxy=secrets.proxy or None)
            identity = {**session_actor(client.access_token), "account_id": client.account_id or secrets.account_id,
                "device_id": getattr(client, "device_id", "")}
            try:
                identity.update(ua=client.ua, locale=client.language)
            except AttributeError:
                pass
            state.configure(identity=identity)
            http = client.http
            headers = client._route_headers("/ces/v1/rgstr", page_url="https://chatgpt.com/")
        else:
            # The successful order already erased its vault entry. Public event
            # collection uses only the retained non-credential identity; neither
            # a session nor its proxy credentials are retained in this outbox.
            from curl_cffi.requests import Session
            http = Session(timeout=1.5)
            headers = {"user-agent": state.identity.get("ua") or "gss-protocol/0.1"}
        state.flush(http, headers, timeout=1.5)
    except Exception:
        # Delivery is optional; the bounded outbox retains unsent facts.
        pass
    finally:
        try:
            if client is not None:
                client.close()
            elif http is not None:
                http.close()
        except Exception:
            pass
