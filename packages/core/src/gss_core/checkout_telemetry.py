"""Bounded, credential-free facts for an actual checkout execution.

Browser actions, protocol HTTP spans and conditional browser reports retain
separate sources. Delivery never executes a checkout operation or retries one.
"""
from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import gzip
import json
import math
import re
from threading import RLock
import time
from typing import Any
from urllib.parse import urlsplit
import uuid

from .har_telemetry import STATSIG_CLIENT_KEY, STATSIG_SDK_TYPE, STATSIG_SDK_VERSION

EVENT_TYPES = {
    "page_shown": "ChatgptCheckoutPageShown",
    "billing_completed": "ChatgptCheckoutBillingAddressInfoCompleted",
    "payment_method_completed": "ChatgptCheckoutPaymentMethodInfoCompleted",
    "submit": "ChatgptCheckoutSubscribeClickAttempt",
    "result_shown": "ChatgptCheckoutPaymentSuccessPage",
}
TYPE_PREFIX = "openai.buf.dev/openai/protobuf-analytics-events/protobuf_analytics_events.v1."
ENDPOINTS = {
    "events": "https://chatgpt.com/ces/v1/rgstr",
    "metrics": "https://chatgpt.com/ces/statsc/flush",
    "logs": "https://chatgpt.com/ces/v1/telemetry/intake",
    "reports": "https://chatgpt.com/ces/v1/telemetry/intake",
}
_ID = re.compile(r"(?:oaics_|cs_|ctoken_|pi_|seti_|cus_|pm_|cuss_)[A-Za-z0-9_]+")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f-]{27,}", re.I)


def enabled() -> bool:
    import os
    return os.environ.get("GSS_HAR_TELEMETRY", "full").lower() != "off"


def curl_timing_infos() -> list:
    from curl_cffi import CurlInfo
    return [CurlInfo.NAMELOOKUP_TIME, CurlInfo.CONNECT_TIME, CurlInfo.APPCONNECT_TIME,
            CurlInfo.STARTTRANSFER_TIME, CurlInfo.TOTAL_TIME]


def safe_route(url: str) -> str:
    parts = urlsplit(url)
    path = _UUID.sub("{id}", _ID.sub("{id}", parts.path))
    return (parts.hostname or "") + path


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (ValueError, TypeError):
        return None
    return result if math.isfinite(result) and result >= 0 else None


class CheckoutTelemetry:
    """Per-order state; safe to retain after the credential vault entry expires."""
    LIMIT = 256

    def __init__(self, checkout_id: str = "") -> None:
        self.checkout_id = checkout_id
        self.session_id = str(uuid.uuid4())
        self.attempt_id = ""
        self.document_id = ""
        self.identity: dict[str, str] = {}
        self.processor = ""
        self._lock = RLock()
        self._sending = False
        self._seen: set[str] = set()
        self._seen_order: deque[str] = deque()
        self._queues: dict[str, list[dict]] = {key: [] for key in ENDPOINTS}
        self.spans: deque[dict] = deque(maxlen=128)
        self.sent = {key: 0 for key in ENDPOINTS}
        self.failures = {key: 0 for key in ENDPOINTS}
        self.dropped = 0

    def configure(self, *, checkout_id: str = "", identity: dict | None = None, processor: str = "") -> None:
        with self._lock:
            if checkout_id:
                self.checkout_id = checkout_id
            if processor:
                self.processor = processor
            if identity:
                # No access tokens, cookies, proxy credentials or card fields.
                for key in ("user_id", "email", "account_id", "device_id", "ua", "locale"):
                    if isinstance(identity.get(key), str) and identity[key]:
                        self.identity[key] = identity[key]

    def _once(self, key: str) -> bool:
        if key in self._seen:
            return False
        self._seen.add(key)
        self._seen_order.append(key)
        while len(self._seen_order) > 2048:
            self._seen.discard(self._seen_order.popleft())
        return True

    def _put(self, channel: str, payload: dict) -> None:
        queue = self._queues[channel]
        if len(queue) >= self.LIMIT:
            queue.pop(0)
            self.dropped += 1
        queue.append({"id": str(uuid.uuid4()), "payload": payload})

    def begin_attempt(self, attempt_id: str = "", document_id: str = "", *, continuation: bool = False) -> str:
        with self._lock:
            if not self.attempt_id or not continuation:
                self.attempt_id = attempt_id or str(uuid.uuid4())
            if document_id:
                self.document_id = document_id
            key = "accepted:" + self.attempt_id
            if self._once(key):
                self._metric("checkout.attempt.accepted", {"runtime": "protocol"})
                self._log("checkout", "start", "accepted")
            return self.attempt_id

    def _metric(self, name: str, tags: dict, duration: float | None = None) -> None:
        payload = {"namespace": "payments", "metric": name, "tags": tags}
        if duration is None:
            payload["value"] = 1
        else:
            payload["values"] = [duration]
        self._put("metrics", payload)

    def _log(self, operation: str, phase: str, outcome: str) -> None:
        self._put("logs", {"schema_version": 1, "web_frontend": "gss_protocol",
            "attempt_id": self.attempt_id, "document_id": self.document_id,
            "operation": operation, "phase": phase, "outcome": outcome,
            "date": int(time.time() * 1000), "status": "info",
            "message": "checkout operation " + phase, "logger": {"name": "gss.checkout"},
            "source": "gss", "service": "gss-protocol"})

    def phase_completed(self, phase: str, duration_ms: float) -> None:
        with self._lock:
            tags = {"runtime": "protocol", "phase": phase}
            self._metric("checkout.protocol_phase", tags)
            self._metric("checkout.protocol_phase_duration_ms", tags, duration_ms)

    def confirm_started(self) -> None:
        with self._lock:
            if self._once("confirm:" + self.attempt_id):
                self._metric("checkout.confirm.started", {"runtime": "protocol"})
                self._log("confirm_payment", "start", "started")

    def result(self, state: str, stage: str) -> None:
        with self._lock:
            if self._once("result:" + self.attempt_id + ":" + stage + ":" + state):
                self._metric("checkout.outcome", {"runtime": "protocol", "outcome": state, "phase": stage})
                if stage == "payment" and "confirm:" + self.attempt_id in self._seen:
                    self._metric("checkout.confirm.outcome", {"runtime": "protocol", "outcome": state})
                self._log("checkout", "outcome", state)

    def operation_started(self, operation: str) -> None:
        with self._lock:
            self._metric("stripe_client_operation_started", {"runtime": "protocol", "operation": operation, "kind": "http"})

    def ui_event(self, name: str, *, event_id: str, document_id: str, attempt_id: str = "",
                 revision: int = 0, paid: bool = False, billing_country: str = "", observed_at_ms: int | None = None) -> bool:
        if name not in EVENT_TYPES or (name == "result_shown" and not paid):
            return False
        with self._lock:
            semantic = f"ui:{document_id}:{name}:{attempt_id if name in {'submit', 'result_shown'} else revision}"
            if event_id in self._seen or semantic in self._seen:
                return False
            self._once(event_id)
            self._once(semantic)
            params: dict[str, Any] = {"@type": TYPE_PREFIX + EVENT_TYPES[name],
                "checkoutId": self.checkout_id, "source": "gss_web"}
            if name != "result_shown":
                params.update(checkoutKind="custom", isCheckoutModalEnabled=False)
            if name in {"billing_completed", "payment_method_completed"}:
                params["isExpressCheckout"] = False
            if name in {"page_shown", "submit", "result_shown"} and self.processor:
                params["processorEntity"] = self.processor
            if name == "billing_completed" and re.fullmatch(r"[A-Z]{2}", billing_country):
                params["billingCountry"] = billing_country
            if name == "result_shown":
                params.update(checkoutPlanType="plus", webFrontend="gss_web")
            if name in {"submit", "billing_completed"}:
                params["selectedPaymentMethodType"] = "card"
            if name == "payment_method_completed":
                params["paymentMethodType"] = "card"
            if name == "page_shown":
                params.update(checkoutPlanType="plus", checkoutUiMode="protocol")
            if name == "submit":
                params.update(checkoutPlanType="plus", isExpressCheckout=False)
            received = int(time.time() * 1000)
            created = observed_at_ms if observed_at_ms is not None and abs(observed_at_ms - received) <= 3600000 else received
            self._put("events", {"eventName": "__protobuf_structured_event__",
                "metadata": {"eventId": event_id,
                    "eventCreatedAt": datetime.fromtimestamp(created / 1000, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                    "eventType": "web", "deviceParams": {}, "eventParams": params},
                "time": created, "statsigMetadata": {"source": "gss_web", "documentID": document_id,
                    "attemptID": attempt_id, "receivedAt": received,
                    "timestampSource": "browser" if created == observed_at_ms else "server_received"}})
            return True

    def browser_sample(self, sample: dict, *, event_id: str, document_id: str) -> bool:
        operation = sample.get("operation")
        duration = _number(sample.get("duration_ms"))
        if operation not in {"submit_request", "status_request"} or duration is None or duration > 600000:
            return False
        with self._lock:
            if not self._once("sample:" + event_id):
                return False
            span = {"runtime": "browser", "source": "gss_web", "operation": operation,
                "duration_ms": duration, "document_id": document_id}
            # These are the browser's own API resources, never Stripe resources.
            origin = _number(sample.get("time_origin_ms"))
            timing = sample.get("resource_timing")
            if origin is not None and isinstance(timing, dict):
                allowed = ("startTime", "duration", "fetchStart", "domainLookupStart", "domainLookupEnd",
                    "connectStart", "secureConnectionStart", "connectEnd", "requestStart", "responseStart", "responseEnd",
                    "redirectStart", "redirectEnd")
                span["time_origin_ms"] = origin
                span["resource_timing"] = {key: number for key in allowed
                    if (number := _number(timing.get(key))) is not None}
            self.spans.append(span)
            self._metric("checkout.browser_request_duration_ms", {"runtime": "browser", "operation": operation}, duration)
            return True

    def browser_report(self, report: dict, *, event_id: str) -> bool:
        with self._lock:
            if not self._once("report:" + event_id):
                return False
            directive = str(report.get("effectiveDirective") or "")
            if not re.fullmatch(r"[a-z-]{1,80}", directive):
                return False
            disposition = report.get("disposition")
            self._put("reports", {"age": 0, "type": "csp-violation",
                "url": self._browser_url(str(report.get("documentURL") or "")),
                "body": {"documentURL": self._browser_url(str(report.get("documentURL") or "")),
                    "blockedURL": self._browser_url(str(report.get("blockedURL") or "")),
                    "effectiveDirective": directive,
                    "disposition": disposition if disposition in {"report", "enforce"} else "report"}})
            return True

    @staticmethod
    def _browser_url(raw: str) -> str:
        if raw in {"inline", "eval", "self"}:
            return raw
        try:
            parts = urlsplit(raw)
        except ValueError:
            return ""
        if parts.scheme not in {"https", "http"} or not parts.hostname:
            return ""
        # Reporting URLs contain neither queries nor captured per-order IDs.
        return parts.scheme + "://" + safe_route(raw)

    def http_span(self, span: dict) -> None:
        with self._lock:
            self.spans.append(span)
            tags = {"runtime": "protocol", "operation": span["operation"], "outcome": span["outcome"]}
            self._metric("checkout.http_request", tags)
            self._metric("checkout.http_request_duration_ms", tags, span["duration_ms"])
            if span.get("client_operation"):
                client_tags = {**tags, "operation": span["client_operation"], "kind": "http"}
                self._metric("stripe_client_operation", client_tags)
                self._metric("stripe_client_operation_duration_ms", client_tags, span["duration_ms"])
            if span["outcome"] != "http_success":
                self._log(span["operation"], "end", span["outcome"])

    def summary(self) -> dict:
        with self._lock:
            return {"attempt_id": self.attempt_id, "pending": {key: len(value) for key, value in self._queues.items()},
                "sent": dict(self.sent), "failures": dict(self.failures), "dropped": self.dropped,
                "span_count": len(self.spans)}

    def _user(self) -> dict:
        identity = self.identity
        user: dict = {"custom": {"client_type": "web", "source": "gss_web"}}
        if identity.get("user_id"):
            user["userID"] = identity["user_id"]
        if identity.get("email"):
            user["email"] = identity["email"]
        ids = {}
        if identity.get("device_id"):
            ids.update({key: identity["device_id"] for key in ("WebAnonymousCookieID", "stableID", "DeviceId", "source_surface_stable_id")})
        if identity.get("account_id"):
            ids.update(account_id=identity["account_id"], workspace_id=identity["account_id"])
        user["customIDs"] = ids
        if identity.get("ua"):
            user["userAgent"] = identity["ua"]
        if identity.get("locale"):
            user["locale"] = identity["locale"]
        return user

    def flush(self, http: Any, headers: dict | None = None, *, timeout: float = 1.5) -> None:
        """One bounded attempt per channel. Failed messages remain in the outbox."""
        with self._lock:
            if self._sending:
                return
            self._sending = True
            batches = {key: list(value[:128 if key == "metrics" else 32]) for key, value in self._queues.items()}
        try:
            for channel, batch in batches.items():
                if not batch:
                    continue
                wire_headers = dict(headers or {})
                url = ENDPOINTS[channel]
                payloads = [item["payload"] for item in batch]
                if channel == "events":
                    for event in payloads:
                        event["user"] = self._user()
                    metadata = {"sdkVersion": STATSIG_SDK_VERSION, "sdkType": STATSIG_SDK_TYPE,
                        "appIdentifier": "gss-web", "systemName": "web", "sessionID": self.session_id,
                        "stableID": self.identity.get("device_id", self.session_id)}
                    from urllib.parse import urlencode
                    url += "?" + urlencode({"k": STATSIG_CLIENT_KEY, "st": STATSIG_SDK_TYPE,
                        "sv": STATSIG_SDK_VERSION, "sid": self.session_id, "ec": len(payloads), "gz": "1", "t": int(time.time() * 1000)})
                    content = gzip.compress(json.dumps({"events": payloads, "statsigMetadata": metadata}).encode())
                    wire_headers.update({"content-type": "application/json", "statsig-event-count": str(len(payloads)),
                        "statsig-sdk-type": STATSIG_SDK_TYPE, "statsig-sdk-version": STATSIG_SDK_VERSION})
                elif channel == "metrics":
                    aggregates: dict[tuple, dict] = {}
                    for metric in payloads:
                        kind = "values" if "values" in metric else "value"
                        key = (metric["namespace"], metric["metric"], json.dumps(metric["tags"], sort_keys=True), kind)
                        if key not in aggregates:
                            aggregates[key] = {**metric, kind: list(metric[kind]) if kind == "values" else metric[kind]}
                        elif kind == "values":
                            aggregates[key][kind].extend(metric[kind])
                        else:
                            aggregates[key][kind] += metric[kind]
                    content = json.dumps({"client_type": "web", "counters": [p for p in aggregates.values() if "value" in p],
                        "histograms": [p for p in aggregates.values() if "values" in p]}).encode()
                    wire_headers["content-type"] = "application/json"
                elif channel == "reports":
                    content = json.dumps(payloads).encode()
                    wire_headers["content-type"] = "application/reports+json"
                else:
                    content = ("\n".join(json.dumps(p) for p in payloads) + "\n").encode()
                    wire_headers["content-type"] = "text/plain"
                try:
                    response = http.post(url, data=content, headers=wire_headers, timeout=timeout)
                    accepted = 200 <= int(response.status_code) < 300
                except Exception:
                    accepted = False
                with self._lock:
                    if accepted:
                        ids = {item["id"] for item in batch}
                        self._queues[channel] = [item for item in self._queues[channel] if item["id"] not in ids]
                        self.sent[channel] += len(batch)
                    else:
                        self.failures[channel] += 1
        finally:
            with self._lock:
                self._sending = False


class ObservedSession:
    """Observe get/post/request without inspecting their bodies or retrying."""
    def __init__(self, inner: Any, telemetry: CheckoutTelemetry, *, clock=time.perf_counter_ns, wall=time.time_ns) -> None:
        self._inner, self._telemetry, self._clock, self._wall = inner, telemetry, clock, wall

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def _invoke(self, method: str, url: str, call: Any) -> Any:
        parsed = urlsplit(url)
        if parsed.path.startswith("/ces/") or parsed.hostname in {"r.stripe.com", "m.stripe.com"}:
            return call()
        start, wall = self._clock(), self._wall() // 1000000
        client_operation = ""
        if parsed.hostname == "api.stripe.com" and method == "POST":
            if parsed.path == "/v1/confirmation_tokens":
                client_operation = "create_confirmation_token"
            elif re.fullmatch(r"/v1/payment_intents/[^/]+/confirm", parsed.path):
                client_operation = "confirm_payment"
            elif re.fullmatch(r"/v1/setup_intents/[^/]+/confirm", parsed.path):
                client_operation = "confirm_setup"
        try:
            if client_operation:
                self._telemetry.operation_started(client_operation)
            if method == "POST" and parsed.path == "/backend-api/payments/checkout/confirm":
                self._telemetry.confirm_started()
        except Exception:
            pass
        response, error = None, None
        try:
            response = call()
            return response
        except Exception as exc:
            error = type(exc).__name__
            raise
        finally:
            try:
                duration = (self._clock() - start) / 1000000
                status = int(getattr(response, "status_code", 0) or 0)
                span = {"runtime": "protocol", "source": "gss_protocol", "method": method,
                    "operation": safe_route(url), "start_epoch_ms": wall,
                    "duration_ms": duration, "end_epoch_ms": self._wall() // 1000000,
                    "span_id": str(uuid.uuid4()), "attempt_id": self._telemetry.attempt_id,
                    "document_id": self._telemetry.document_id, "status": status,
                    "outcome": "network_error" if error else ("http_success" if 200 <= status < 300 else "http_error")}
                if client_operation:
                    span["client_operation"] = client_operation
                if error:
                    span["error_type"] = error
                request_id = str((getattr(response, "headers", {}) or {}).get("request-id") or "")
                if re.fullmatch(r"req_[A-Za-z0-9]{1,100}", request_id):
                    span["request_id"] = request_id
                infos = getattr(response, "infos", {}) or {}
                keys = zip(curl_timing_infos(), ("lookup_complete_ms", "connect_complete_ms", "tls_complete_ms", "first_byte_ms", "total_ms"))
                timings = {name: number * 1000 for key, name in keys if (number := _number(infos.get(key))) is not None}
                if timings:
                    span["transport_timing"] = timings
                self._telemetry.http_span(span)
            except Exception:
                pass

    def get(self, url: str, **kwargs: Any) -> Any:
        return self._invoke("GET", url, lambda: self._inner.get(url, **kwargs))

    def post(self, url: str, **kwargs: Any) -> Any:
        return self._invoke("POST", url, lambda: self._inner.post(url, **kwargs))

    def request(self, method: str, url: str, **kwargs: Any) -> Any:
        return self._invoke(method, url, lambda: self._inner.request(method, url, **kwargs))
