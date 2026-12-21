"""Plus protocol checkout using the 2026-11-25 nonzero payment contract.

Reference SHA-256: 66ac0adae244469dff3111e8b589ffa509b99286be41a1682a9828891ce4425a.
Original 1-based record anchors:
    42 checkout create, 45 checkout read, 71 Elements,
    91/100/118 consumer lookup, 207 card metadata, 259 taxes,
    262 tax ID, 280 confirmation token, 319 ChatGPT confirm,
    328 PaymentIntent decline, 332 final checkout read.

This capture has one Elements session with an unchanged 2000 USD-minor quote.
The checkout's ordered payment-method list supplies both Elements and CToken.
Additional read-only quote/Intent checks protect financial writes; they are
implementation safeguards, not requests observed in this reference capture.
The live session supplies identity and ephemeral credentials. Historical
credentials are not replayed. Zero-total SetupIntent, successful subscription
settlement and interrupted-request recovery retain their separate contracts.
"""
from __future__ import annotations

import base64
import json
import logging
import math
import os
import random
import re
import time
import uuid
from decimal import Decimal
from threading import RLock
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, parse_qsl, unquote_plus, urlencode, urlsplit, urlunsplit

import httpx

from gss_contracts.errors import DomainError, ErrorCode
from gss_core.chatgpt import (
    APP_BASE,
    STRIPE_API_VERSION,
    STRIPE_BASE,
    ChatGPTClient,
    _PLAN_NAME,
    _PLAN_TYPE,
    _json,
    payment_intent_from_confirm,
    public_checkout_id,
    redact_sensitive,
    stripe_verify_url,
)
from gss_core.har_device import DeviceProfile, device_for_account, g_state_cookie, oai_telemetry_header
from gss_core.har_telemetry import (
    PHASE_CAPTCHA,
    PHASE_CARD_ENTRY,
    PHASE_CONFIRM,
    PHASE_ELEMENTS,
    PHASE_TAXES,
    PHASE_TAX_ID,
    PHASE_TOKEN,
    StripeTelemetry,
    TelemetryContext,
    sentinel_ping,
    session_actor,
)
from gss_core.saved_cards import restore_account
from gss_core.session_token import canonical_session_cookies, email_from_access_token
from gss_core.browser_identity import validate_transport, solver_control_url, solver_proxy
from gss_core.saved_card_protocol import _factor, _minor, _stripe_error, outcome
from gss_core.stripe_protocol import PaymentOutcome
from gss_core.checkout_telemetry import CheckoutTelemetry, ObservedSession, curl_timing_infos

logger = logging.getLogger("gss.plus_har")

_SESSION = re.compile(r"(oaics_[A-Za-z0-9]+|cs_(?:live|test)_[A-Za-z0-9]+)")
_ATTRIBUTION = {
    "merchant_integration_source": "elements",
    "merchant_integration_subtype": "payment-element",
    "merchant_integration_version": "2021",
    "payment_intent_creation_flow": "deferred",
    "payment_method_selection_flow": "merchant_specified",
}
_ADDITIONAL_ELEMENTS = ["expressCheckout", "payment", "linkSignup", "address"]
_LINK_DETAIL_TYPES = ["CARD", "BANK_ACCOUNT", "KLARNA", "BALANCE", "PIX", "CRYPTO",
                      "SEPA_BANK_ACCOUNT", "UPI"]
#: Plus 与三档 Pro 共用同一条 oaics_ 自定义收银台、CToken 与 Intent 确认链
#: （2026-12-18 chatgptpromax 抓包：confirm_return_url plan_type=promax，同一套 confirm/intent）。
PLUS_FAMILY = frozenset({"plus", "pro_lite", "pro", "pro_max"})
_SUBSCRIPTION_PLANS = {
    "plus": frozenset({"plus", "chatgptplusplan"}),
    "pro_lite": frozenset({"pro_lite", "prolite", "chatgptprolite"}),
    "pro": frozenset({"pro", "chatgptpro", "chatgptproplan"}),
    "pro_max": frozenset({"pro_max", "promax", "chatgptpromax"}),
}


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in {"0", "false", "off", "no"}


def har_recovery_stage(context: Dict[str, Any]) -> str:
    if any(context.get(key) for key in ("app_confirmation_started", "stripe_confirmation_started", "intent_id")):
        return "payment"
    if context.get("token_started") or context.get("confirmation_token"):
        return "setup"
    return "checkout"



def _chrome_http2_fp():
    """True Chrome HTTP/2 frame characteristics (transport-level risk signal)."""
    from curl_cffi.requests.session import ExtraFingerprints
    return ExtraFingerprints(
        http2_stream_weight=256,
        http2_stream_exclusive=False,
        http2_no_priority=False,
    )


class PlusHarProtocol:
    """One pure-HTTP payment attempt that mirrors the captured browser flow."""

    def __init__(
        self,
        *,
        session: str,
        checkout_url: str = "",
        publishable_key: str = "",
        card: Optional[Dict[str, str]] = None,
        billing: Optional[Dict[str, str]] = None,
        proxy: Optional[str] = None,
        currency: str = "USD",
        timeout: float = 120.0,
        profile: Optional[Dict[str, Any]] = None,
        customer_session_client_secret: str = "",
        hcaptcha_token: str = "",
        email: str = "",
        country: str = "",
        plan: str = "plus",
        account_id: str = "",
        device_key: str = "",
        fingerprint_country: str = "",
        checkout_id: str = "",
        processor: str = "",
        confirm_return_url: str = "",
        device: Optional[DeviceProfile] = None,
        promo_campaign_id: str = "",
        telemetry: Optional[str] = None,
        client: Optional[ChatGPTClient] = None,
        read_only: bool = False,
        operation_context: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.session = session or ""
        self.checkout_url = checkout_url or ""
        self.publishable_key = publishable_key or ""
        self.card = card or {}
        self.billing = billing or {}
        self.proxy = proxy or None
        self.currency = (currency or "USD").upper()
        self.timeout = float(timeout or 120.0)
        self.plan = plan or "plus"
        # The card's billing country drives tax and AVS; the order country is
        # only a fallback (the capture taxed a JP checkout with a US address).
        self.country = (self.billing.get("country") or country or "US").upper()
        self.email = (email or self.billing.get("email") or "").strip()
        self.expected_account = account_id or ""
        self.cuss_secret = customer_session_client_secret or ""
        self.explicit_hcaptcha = hcaptcha_token or ""
        self.promo_campaign_id = promo_campaign_id or ""

        m = _SESSION.search(self.checkout_url or "")
        self.checkout_id = checkout_id or public_checkout_id(m.group(1) if m else "")
        self.processor = processor or self._processor_from_url(self.checkout_url) or "openai_llc"
        self.confirm_return_url = confirm_return_url or ""
        self.is_stripe_custom = self.checkout_id.startswith("cs_")

        identity_client = client
        if identity_client is None and self.session:
            identity_client = ChatGPTClient.from_raw_session(self.session, proxy=self.proxy)
        # Use the recorded session device even on the direct protocol entry point.
        key = str(device_key or getattr(identity_client, "device_id", "") or account_id or "")
        # The device must be derived from the country the order was created in, not
        # from the billing country chosen later, or the fingerprint forks in two.
        self.fingerprint_country = str(fingerprint_country or self.country).upper()
        if device is None and key:
            device = device_for_account(key, self.fingerprint_country)
        self.device = device or DeviceProfile.random(country=self.country)
        if isinstance(profile, dict) and profile.get("os_key"):
            # Only a full har_device dict restores an identity; the legacy
            # build/screen profile cannot describe a coherent device here.
            merged = dict(self.device.to_dict())
            merged.update({k: v for k, v in profile.items() if k in merged})
            self.device = DeviceProfile.from_dict(merged)
        if isinstance(identity_client, ChatGPTClient):
            identity_client.apply_region_defaults(self.country)
            identity = identity_client.browser_identity
        else:
            identity = getattr(identity_client, "fingerprint", {}) or {}
        self.device = self.device.with_session_fingerprint(identity)
        self._browser_identity = self.device.browser_identity()
        if isinstance(identity_client, ChatGPTClient):
            identity_client.use_browser_defaults(self._browser_identity)

        self.mode = (telemetry or os.environ.get("GSS_HAR_TELEMETRY", "full")).lower()
        self.read_only = bool(read_only)
        self.stage = "checkout"
        self._owns_client = client is None
        self.client: Optional[ChatGPTClient] = client
        self._web: Any = None
        self._stripe: Any = None
        self._m: Any = None
        self._sink = _capture_sink()
        self.telemetry: Optional[StripeTelemetry] = None
        self._operations = operation_context if operation_context is not None else {}
        # This is the first observed protocol attempt, not an inferred browser
        # navigation time. Reuse it across this order's quote continuations.
        now = time.time()
        started = self._operations.get("har_started_at")
        if (isinstance(started, (int, float)) and not isinstance(started, bool)
                and 0 < started <= now and math.isfinite(started)):
            self.t0 = float(started)
        else:
            self.t0 = now
            if not self.read_only:
                self._operations["har_started_at"] = now
        self.runtime = CheckoutTelemetry(self.checkout_id)
        self._phase_start_ns = time.perf_counter_ns()
        self.amount_minor = 0
        self.amount_verified = False
        # Zero is a confirmed free quote; None means no confirmed quote yet.
        self.expected_amount_minor: Optional[int] = None
        self.customer_id = ""
        self.elements_session_id = ""
        self.custom_payment_method_ids = []
        self.passive_captcha: Dict[str, str] = {}
        self.ctoken = ""
        self._radar_cached = ""
        self.confirmed: Dict[str, Any] = {}
        self.intent_id = ""
        self.intent_secret = ""
        self.last_error: Dict[str, str] = {}
        self.raw: Dict[str, Any] = {}
        self.customer_id = str(self._operations.get("customer_id") or "")
        self.payment_method_types = list(self._operations.get("plus_payment_method_types") or ["link", "card"])
        self._elements_quote: Optional[tuple] = None
        self._write_lock = self._operations.setdefault("har_write_lock", RLock())

    def _checkpoint(self) -> None:
        """Save recovery facts in the live order context before the next write."""
        self._operations["har_stage"] = self.stage
        self._operations["har_device"] = self.device.to_dict()
        if self.amount_verified:
            self._operations.update(amount_minor=self.amount_minor, currency=self.currency,
                amount=Decimal(self.amount_minor) / _factor(self.currency), quoted=True)
        if self.customer_id:
            self._operations["customer_id"] = self.customer_id
        if self.raw.get("payment_method_id"):
            self._operations["payment_method_id"] = self.raw["payment_method_id"]
        if self.ctoken:
            self._operations["confirmation_token"] = self.ctoken
        if self.intent_id:
            self._operations.update(intent_id=self.intent_id, intent_secret=self.intent_secret)
        if self.confirm_return_url:
            self._operations["intent_return_url"] = self.confirm_return_url

    def _begin_write(self, marker: str) -> bool:
        with self._write_lock:
            if self._operations.get(marker):
                return False
            self._checkpoint()
            self._operations["har_write_tracking"] = 1
            self._operations[marker] = True
            return True

    def _remember_result(self, result: PaymentOutcome) -> None:
        payload = outcome_from_payment(result, stage=self.stage)
        self._operations["har_last_result"] = payload
        if result.intent_status:
            self._operations["har_intent_status"] = result.intent_status
        if result.state in {"card_declined", "request_rejected", "integration_error"}:
            self._operations["har_terminal_result"] = payload

    # ── lifecycle ──────────────────────────────────────────────────
    def close(self) -> None:
        for handle in (self._web, self._stripe, self._m):
            try:
                if handle is not None:
                    handle.close()
            except Exception:  # noqa: BLE001
                pass
        self._web = None
        self._stripe = None
        self._m = None
        if self._owns_client and self.client is not None:
            try:
                self.client.close()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _processor_from_url(url: str) -> str:
        parts = urlsplit(url or "")
        match = re.search(r"/checkout/([a-z_]+)/", parts.path or "")
        return match.group(1) if match else ""

    def rotate_proxy_sid(self) -> None:
        from gss_core.proxies import rotate_proxy_sid

        if not self.proxy:
            return
        try:
            self.proxy = rotate_proxy_sid(self.proxy)
        except Exception:  # noqa: BLE001
            return
        logger.info("plus_har_proxy_rotated sid=%s", self.proxy.split("@")[-1])
        self.close()
        self.client = ChatGPTClient.from_raw_session(self.session, proxy=self.proxy)
        self.client.timeout = self.timeout
        self._web = None

    # ── HTTP sessions ──────────────────────────────────────────────
    def _web_session(self) -> Any:
        """curl_cffi session carrying exactly the captured browser headers."""
        if self._web is not None:
            return self._web
        from curl_cffi.requests import Session as CurlSession
        from curl_cffi import CurlOpt

        validate_transport(self.device.impersonate)
        try:
            from gss_core.tls_transport import Session as TlsSession
            session = TlsSession(impersonate=self.device.impersonate, timeout=self.timeout, proxy=self.proxy or "")
            session.headers.update(self.device.web_headers(referer="https://chatgpt.com/"))
            cookies = canonical_session_cookies(
                dict(getattr(self.client, "extra_cookies", {}) or {}),
                str(getattr(self.client, "session_token", "") or ""),
            )
            if getattr(self.client, "device_id", ""):
                cookies["oai-did"] = self.client.device_id
            cookies.setdefault("g_state", g_state_cookie(self.device))
            for name, value in cookies.items():
                if not name or value is None:
                    continue
                try:
                    session.cookies.set(str(name), str(value), domain="chatgpt.com")
                except Exception:
                    continue
            recorded = _RecordingSession(session, self._sink, "web") if self._sink else session
            self._web = ObservedSession(recorded, self.runtime) if self.mode != "off" else recorded
            return self._web
        except ImportError:
            pass
        session = CurlSession(impersonate=self.device.impersonate, default_headers=False,
                              curl_infos=curl_timing_infos(),
                              curl_options={CurlOpt.PROXY: self.proxy or "", CurlOpt.NOPROXY: ""},
                              extra_fp=_chrome_http2_fp())
        if hasattr(session, "trust_env"):
            session.trust_env = False
        if self.proxy:
            session.proxies = {"http": self.proxy, "https": self.proxy}
        session.headers.clear()
        session.headers.update(self.device.web_headers(referer="https://chatgpt.com/"))
        cookies = canonical_session_cookies(
            dict(getattr(self.client, "extra_cookies", {}) or {}),
            str(getattr(self.client, "session_token", "") or ""),
        )
        if getattr(self.client, "device_id", ""):
            cookies["oai-did"] = self.client.device_id
        cookies.setdefault("g_state", g_state_cookie(self.device))
        for name, value in cookies.items():
            if not name or value is None:
                continue
            try:
                session.cookies.set(str(name), str(value), domain="chatgpt.com")
            except Exception:  # noqa: BLE001
                continue
        recorded = _RecordingSession(session, self._sink, "web") if self._sink else session
        self._web = ObservedSession(recorded, self.runtime) if self.mode != "off" else recorded
        return self._web

    def _browser_session(self, headers: Dict[str, str]) -> Any:
        """curl_cffi session so api.stripe.com sees the same TLS as chatgpt.com."""
        from curl_cffi.requests import Session as CurlSession
        from curl_cffi import CurlOpt

        validate_transport(self.device.impersonate)
        try:
            from gss_core.tls_transport import Session as TlsSession
            session = TlsSession(impersonate=self.device.impersonate, timeout=self.timeout, proxy=self.proxy or "")
            session.headers.update(headers)
            recorded = _RecordingSession(session, self._sink, "stripe") if self._sink else session
            return ObservedSession(recorded, self.runtime) if self.mode != "off" else recorded
        except ImportError:
            pass
        session = CurlSession(impersonate=self.device.impersonate, timeout=self.timeout, default_headers=False,
                              curl_infos=curl_timing_infos(),
                              curl_options={CurlOpt.PROXY: self.proxy or "", CurlOpt.NOPROXY: ""},
                              extra_fp=_chrome_http2_fp())
        if hasattr(session, "trust_env"):
            session.trust_env = False
        if self.proxy:
            session.proxies = {"http": self.proxy, "https": self.proxy}
        session.headers.clear()
        session.headers.update(headers)
        recorded = _RecordingSession(session, self._sink, "stripe") if self._sink else session
        return ObservedSession(recorded, self.runtime) if self.mode != "off" else recorded

    def _stripe_session(self) -> Any:
        if self._stripe is None:
            self._stripe = self._browser_session(self.device.stripe_headers())
        return self._stripe

    def _m_session(self) -> Any:
        if self._m is None:
            self._m = self._browser_session(self.device.fingerprint_headers())
        return self._m

    # ── headers ────────────────────────────────────────────────────
    def _web_headers(self, *, referer: str = "https://chatgpt.com/",
                     json_body: bool = True, telemetry: Optional[str] = None) -> Dict[str, str]:
        headers = self.device.web_headers(referer=referer)
        if json_body:
            headers["content-type"] = "application/json"
        if self.client is None:
            return headers
        if self.client.access_token:
            headers["authorization"] = f"Bearer {self.client.access_token}"
        if self.client.account_id:
            headers["chatgpt-account-id"] = self.client.account_id
        device_id = self.client.device_id or self.device.guid
        headers["oai-did"] = device_id
        headers["oai-device-id"] = device_id
        headers["oai-language"] = self.device.locale
        if telemetry:
            # The capture only sends oai-telemetry on checkout create and confirm.
            headers["oai-telemetry"] = telemetry
        if self.client.sentinel_token:
            headers["openai-sentinel-token"] = self.client.sentinel_token
        if self.client.sentinel_so:
            headers["openai-sentinel-so-token"] = self.client.sentinel_so
        return headers

    def _app(self, method: str, route: str, *, json_body: Any = None,
             params: Optional[Dict[str, Any]] = None, telemetry: Optional[str] = None,
             referer: str = "https://chatgpt.com/",
             extra_headers: Optional[Dict[str, str]] = None) -> Any:
        url = f"{APP_BASE}{route}"
        headers = self._web_headers(referer=referer, json_body=json_body is not None,
                                    telemetry=telemetry)
        if extra_headers:
            headers.update(extra_headers)
        kwargs: Dict[str, Any] = {"headers": headers, "timeout": self.timeout}
        if json_body is not None:
            kwargs["json"] = json_body
        if params:
            kwargs["params"] = params
        return self._web_session().request(method, url, **kwargs)

    # ── 0. account + sentinel ──────────────────────────────────────
    def _prepare(self) -> None:
        if self.client is None:
            self.client = ChatGPTClient.from_raw_session(self.session, proxy=self.proxy)
            self.client.timeout = self.timeout
            self.client.use_browser_defaults(self._browser_identity)
            self.device = self.device.with_session_fingerprint(self.client.browser_identity)
            if not self.read_only:
                self.client.preflight_browser()
            try:
                restore_account(self.client, self.expected_account)
            except DomainError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise DomainError(ErrorCode.INVALID_SESSION,
                                  f"读取账号失败：{redact_sensitive(str(exc))[:120]}") from exc
        if not self.client.account_id and self.expected_account:
            self.client.account_id = self.expected_account
        # Use the account email when billing did not supply one, matching the
        # captured default-value field. This does not identify a decline cause.
        if not self.email and self.client.access_token:
            self.email = email_from_access_token(self.client.access_token)
        if isinstance(self.client, ChatGPTClient):
            self.client.use_browser_defaults(self.device.browser_identity())
        identity = (self.client.browser_identity if isinstance(self.client, ChatGPTClient)
                    else getattr(self.client, "fingerprint", {}) or {})
        self.device = self.device.with_session_fingerprint(identity)
        if not self.read_only and isinstance(self.client, ChatGPTClient):
            self.client.preflight_browser()
        self.client.language = self.device.locale
        self.client.timezone = self.device.timezone
        # Refresh cached default headers after restoring recorded browser metadata.
        for handle in (getattr(self.client, "_http", None), getattr(self.client, "_stripe_http", None)):
            if handle is not None:
                handle.headers.update({"User-Agent": self.device.ua,
                                       "Accept-Language": self.device.accept_language()})

        self.telemetry = StripeTelemetry(
            self._m_session(), TelemetryContext(
                device=self.device,
                key=self.publishable_key,
                currency=self.currency,
                amount=self.amount_minor,
                account_id=self.client.account_id,
                device_id=self.client.device_id or self.device.guid,
                email=self.email,
                country=self.country,
                page_url="https://chatgpt.com/",
                started_at=self.t0,
                actor=session_actor(self.client.access_token),
            ),
            # 2026-11-30 bank-reach capture: m.stripe.com/6 beacons run on the
            # successful path (4 POSTs + 2 mouse timings) and their server-
            # issued guid/muid/sid appear verbatim in the CToken. Enable the
            # fingerprint beacons by default so device IDs are server-issued.
            legacy_fingerprints=str(os.environ.get("GSS_LEGACY_FINGERPRINTS", "on")).lower()
            not in {"off", "0", "false", "no"},
        )
        budget = float(os.environ.get("GSS_HAR_TELEMETRY_BUDGET", "120") or 0)
        if budget > 0 and hasattr(self.telemetry, "deadline"):
            self.telemetry.deadline = time.time() + budget

    def _sentinel(self, flow: str) -> None:
        try:
            self.client.mint_sentinel(flow=flow, page_url="https://chatgpt.com/")
        except DomainError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("plus_har_sentinel_failed flow=%s err=%s", flow, str(exc)[:120])
            return
        sentinel_ping(self._web_session(), self.device, timeout=min(self.timeout, 20.0))

    def _prelude(self) -> None:
        if self.mode == "off":
            return
        self.runtime.configure(checkout_id=self.checkout_id, processor=self.processor, identity={
            **session_actor(self.client.access_token), "account_id": self.client.account_id,
            "device_id": self.client.device_id, "ua": self.device.ua, "locale": self.device.locale,
        })
        # Actual UI events are queued by the frontend; no synthetic viewport event.

    # ── 1. checkout create / read ──────────────────────────────────
    def _create_checkout(self) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "plan_name": _PLAN_NAME.get(self.plan, f"chatgpt{self.plan}plan"),
            "checkout_source": "chatgpt_web_merged",
            "entry_point": "all_plans_pricing_modal",
            "billing_details": {"country": self.country, "currency": self.currency},
            "supports_saved_payment_link": True,
            "checkout_ui_mode": "custom",
            "checkout_appearance": "light",
            "cancel_url": "https://chatgpt.com/?codex_upgrade_location=sidebar+profile#pricing",
            "purchase_attempt_id": str(uuid.uuid4()),
        }
        if self.promo_campaign_id:
            body["promo_campaign"] = {
                "promo_campaign_id": self.promo_campaign_id,
                "is_coupon_from_query_param": False,
            }
        response = self._app("POST", "/backend-api/payments/checkout", json_body=body,
                             telemetry=oai_telemetry_header(),
                             referer="https://chatgpt.com/?cta_tab=personal")
        payload = _json(response)
        status = int(getattr(response, "status_code", 0) or 0)
        if status == 401:
            raise DomainError(ErrorCode.INVALID_SESSION, "Session 无效或已过期")
        if status >= 400:
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR,
                              f"创建结账失败 HTTP {status}")
        self.checkout_id = public_checkout_id(str(payload.get("checkout_session_id") or ""))
        self.publishable_key = str(payload.get("publishable_key") or self.publishable_key)
        self.processor = str(payload.get("processor_entity") or self.processor)
        self.cuss_secret = str(payload.get("customer_session_client_secret") or self.cuss_secret)
        self.confirm_return_url = str(payload.get("confirm_return_url") or self.confirm_return_url)
        self.raw["create"] = payload
        return payload

    def _plus_family(self) -> bool:
        """Plus 与 Pro 三档共用同一条支付契约；Go 与 Team 不在此列。"""
        return str(self.plan).lower() in PLUS_FAMILY

    def _plus_payment_binding(self) -> Dict[str, Any]:
        return {"plan": self.plan, "checkout_id": self.checkout_id, "publishable_key": self.publishable_key,
                "account_id": self.expected_account, "processor": self.processor,
                "currency": self.currency, "amount_minor": self.amount_minor,
                "customer_id": self.customer_id}

    def _check_plus_token_binding(self, *, required: bool = True) -> None:
        binding = self._operations.get("plus_token_binding")
        if binding is None and not required:
            return
        if not isinstance(binding, dict) or binding != self._plus_payment_binding():
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Plus 原 CToken 的报价或付款身份不匹配")

    def _same_plus_payment_quote(self, page: Dict[str, Any]) -> None:
        self._validate_plus_checkout(page, check_amount=True)
        if not self.amount_verified or self.expected_amount_minor != self.amount_minor:
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Plus 报价等待当前金额确认")
        if page.get("status") == "complete":
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Plus 原结账已完成，请查询原付款结果")

    def _validate_plus_intent_reference(self, intent_id: str, secret: str) -> None:
        prefix = "pi_" if self.amount_minor else "seti_"
        bound = self._operations.get("plus_intent_bound") or self.intent_id
        if (not self.amount_verified or not intent_id.startswith(prefix)
                or not secret.startswith(intent_id + "_secret_")
                or (bound and intent_id != bound)
                or (self.intent_secret and secret != self.intent_secret)):
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Plus 商户确认与原付款 Intent 不匹配")

    def _validate_plus_return(self, value: str) -> None:
        parts = urlsplit(value)
        query = parse_qs(parts.query)
        expected = {"stripe_session_id": self.checkout_id,
                    "processor_entity": self.processor, "plan_type": _PLAN_TYPE.get(self.plan, "plus")}
        if (parts.scheme != "https" or parts.netloc != "chatgpt.com" or parts.path != "/checkout/verify"
                or any(query.get(key) != [value] for key, value in expected.items())):
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Plus 支付返回地址与原结账不匹配")

    def _validate_plus_checkout(self, payload: Dict[str, Any], *, check_amount: bool = False,
                                require_quote: bool = True) -> None:
        """Bind Plus responses to this order before accepting a quote or success."""
        if not self._plus_family():
            return
        if payload.get("checkout_session_id") != self.checkout_id:
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Plus 返回的结账会话与原订单不匹配")
        for key, expected in (("publishable_key", self.publishable_key),
                              ("account_id", self.expected_account), ("processor_entity", self.processor)):
            actual = payload.get(key)
            if actual and expected and actual != expected:
                raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Plus 原结账身份发生变化")
        state = payload.get("checkout_state") if isinstance(payload.get("checkout_state"), dict) else {}
        billing = payload.get("billing_details") if isinstance(payload.get("billing_details"), dict) else {}
        currencies = [str(value).upper() for value in (payload.get("currency"), state.get("currency"), billing.get("currency")) if value]
        if (require_quote and not currencies) or any(value != self.currency for value in currencies):
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Plus 结账报价币种与原订单不匹配")
        if require_quote or check_amount:
            amount = self._total_minor(payload)
            if amount < 0:
                raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Plus 结账应付总额未核实")
        if check_amount:
            expected = self.amount_minor if self.amount_verified else self.expected_amount_minor
            if expected is None or amount != expected:
                raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Plus 原结账金额与已确认报价不一致")
        intent_id, secret, return_url = payment_intent_from_confirm(payload)
        if self.intent_id and intent_id:
            self._validate_plus_intent_reference(intent_id, secret)
        if return_url:
            self._validate_plus_return(return_url)

    def _validate_plus_payment_references(self, payload: Dict[str, Any]) -> None:
        """Compare present references, including expanded methods inside errors.

        The current CToken preview has no id and a null customer; a declined PI
        also has a null payment_method. Its error objects carry the actual PM.
        Missing optional references add no identity claim; conflicting ones fail
        before any candidate is saved to the original order.
        """
        methods = {str(value) for value in (
            self._operations.get("payment_method_id"), self.raw.get("payment_method_id")) if value}
        customers = {str(value) for value in (
            self.customer_id, self._operations.get("customer_id")) if value}
        nodes = [payload]
        while nodes:
            node = nodes.pop()
            customer = node.get("customer")
            customer = customer.get("id") if isinstance(customer, dict) else customer
            if customer:
                customers.add(str(customer))
            for key in ("payment_method", "payment_method_preview"):
                method = node.get(key)
                if isinstance(method, dict):
                    if method.get("id"):
                        methods.add(str(method["id"]))
                    customer = method.get("customer")
                    customer = customer.get("id") if isinstance(customer, dict) else customer
                    if customer:
                        customers.add(str(customer))
                elif method:
                    methods.add(str(method))
            for key in ("error", "last_payment_error", "last_setup_error", "payment_intent", "setup_intent"):
                if isinstance(node.get(key), dict):
                    nodes.append(node[key])
        if len(customers) > 1 or any(not value.startswith("cus_") for value in customers):
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Plus 付款 Customer 与原结账不匹配")
        if len(methods) > 1 or any(not value.startswith("pm_") for value in methods):
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Plus 付款支付方式与原 CToken 不匹配")

    def _validate_plus_intent(self, intent: Dict[str, Any], *, candidate_id: Optional[str] = None,
                              candidate_secret: Optional[str] = None) -> None:
        intent_id = self.intent_id if candidate_id is None else candidate_id
        secret = self.intent_secret if candidate_secret is None else candidate_secret
        if (not isinstance(intent, dict) or intent.get("id") != intent_id or not self.amount_verified
                or not secret.startswith(intent_id + "_secret_")):
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Plus 原付款 Intent 尚未核实")
        self._validate_plus_intent_reference(intent_id, secret)
        if intent.get("client_secret") and intent["client_secret"] != secret:
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Plus 付款 Intent 凭据发生变化")
        expected_type = "payment_intent" if self.amount_minor else "setup_intent"
        if intent.get("object") and intent["object"] != expected_type:
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Plus 付款 Intent 类型与原报价不匹配")
        if intent_id.startswith("pi_"):
            amount = intent.get("amount")
            if (not isinstance(amount, int) or isinstance(amount, bool) or amount != self.amount_minor
                    or str(intent.get("currency") or "").upper() != self.currency):
                raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Plus 付款 Intent 金额或币种与原报价不一致")
        elif not intent_id.startswith("seti_") or self.amount_minor != 0:
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Plus SetupIntent 与原零元报价不匹配")
        self._validate_plus_payment_references(intent)

    def _recover_plus_intent(self, page: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not self._plus_family() or self.intent_id or not self._operations.get("app_confirmation_started"):
            return None
        intent_id, secret, return_url = payment_intent_from_confirm(page)
        if not intent_id:
            if page.get("status") == "complete":
                raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Plus 完成结账的原付款 Intent 尚未核实")
            return None
        self._validate_plus_intent_reference(intent_id, secret)
        if return_url:
            self._validate_plus_return(return_url)
        intent = self.client.retrieve_stripe_intent(intent_id=intent_id,
            client_secret=secret, publishable_key=self.publishable_key)
        self._validate_plus_intent(intent, candidate_id=intent_id, candidate_secret=secret)
        self._operations["plus_intent_bound"] = intent_id
        self.intent_id, self.intent_secret = intent_id, secret
        if return_url:
            self.confirm_return_url = return_url
        self._checkpoint()
        return intent

    def _load_plus_payment_methods(self, page: Dict[str, Any]) -> None:
        if not self._plus_family() or "payment_method_types" not in page:
            return
        methods = page["payment_method_types"]
        if (not isinstance(methods, list) or "card" not in methods
                or any(not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", value) for value in methods)
                or len(set(methods)) != len(methods)):
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Plus 结账付款方式列表未核实")
        original = self._operations.get("plus_payment_method_types")
        if self._operations.get("token_started") and original is not None and methods != original:
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Plus 原 CToken 的付款方式配置发生变化")
        self.payment_method_types = list(methods)
        self._operations["plus_payment_method_types"] = list(methods)

    def _elements_quote_binding(self) -> tuple:
        return (self.amount_minor, self.currency, tuple(self.payment_method_types), self.cuss_secret)

    def _read_checkout(self) -> Dict[str, Any]:
        route = f"/backend-api/payments/checkout/{self.processor}/{self.checkout_id}"
        response = self._app("GET", route, params={"supports_business_seat_offer": "true"})
        status = int(getattr(response, "status_code", 0) or 0)
        if status == 401:
            raise DomainError(ErrorCode.INVALID_SESSION, "Session 无效或已过期")
        payload = _json(response)
        if status >= 400:
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR,
                              f"读取结账失败 HTTP {status}")
        self._validate_plus_checkout(payload, check_amount=bool(self.intent_id or self.ctoken
            or self._operations.get("token_started") or self._operations.get("app_confirmation_started")
            or payload.get("status") == "complete"))
        self._load_plus_payment_methods(payload)
        if payload.get("publishable_key"):
            self.publishable_key = str(payload["publishable_key"])
        if payload.get("customer_session_client_secret"):
            self.cuss_secret = str(payload["customer_session_client_secret"])
        if payload.get("confirm_return_url"):
            self.confirm_return_url = str(payload["confirm_return_url"])
        self.custom_payment_method_ids = [
            str(item["id"]) for item in (payload.get("custom_payment_methods") or [])
            if isinstance(item, dict) and re.fullmatch(r"cpmt_[A-Za-z0-9_]+", str(item.get("id") or ""))
        ]
        self.raw["checkout"] = payload
        self._recover_plus_intent(payload)
        return payload

    @staticmethod
    def _total_minor(payload: Dict[str, Any]) -> int:
        state = payload.get("checkout_state") if isinstance(payload.get("checkout_state"), dict) else {}
        total = state.get("total") if isinstance(state.get("total"), dict) else {}
        inner = total.get("total") if isinstance(total.get("total"), dict) else {}
        value = inner.get("minorUnitsAmount")
        if isinstance(value, bool) or not isinstance(value, int):
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "结账缺少最终应付总额")
        return value

    # ── 2. Stripe Elements ─────────────────────────────────────────
    def _elements_params(self) -> Dict[str, str]:
        params = {
            "client_betas[0]": "elements_link_signup_beta_1",
            "deferred_intent[mode]": "subscription",
            "deferred_intent[amount]": str(self.amount_minor),
            "deferred_intent[currency]": self.currency.lower(),
            "deferred_intent[setup_future_usage]": "off_session",
            "currency": self.currency.lower(),
            "key": self.publishable_key,
            "_stripe_version": STRIPE_API_VERSION,
            "elements_init_source": "stripe.elements",
            "referrer_host": "chatgpt.com",
            "stripe_js_id": self.device.stripe_js_id,
            "locale": self.device.locale,
            "browser_timezone": self.device.timezone,
            "type": "deferred_intent",
        }
        methods = self.payment_method_types if self._plus_family() else ["card", "link"]
        for index, method in enumerate(methods):
            params[f"deferred_intent[payment_method_types][{index}]"] = method
        if self.cuss_secret:
            params["customer_session_client_secret"] = self.cuss_secret
        if self.elements_session_id:
            # Preserve the Elements session when refreshing its taxed amount.
            params["session_id"] = self.elements_session_id
            params.pop("currency", None)
        else:
            for index, method_id in enumerate(self.custom_payment_method_ids):
                params[f"custom_payment_methods[{index}]"] = method_id
        return params

    def _elements_session(self) -> None:
        try:
            inner = getattr(getattr(self.client, "stripe_http", None), "_client", None)
            logger.info("pay_elements_client proxy=%s stripe_proxies=%s js=%s",
                        bool(getattr(self.client, "proxy", None)),
                        bool(getattr(inner, "proxies", None)),
                        str(getattr(self.client, "stripe_js_id", "") or getattr(self, "_elements_customer_secret", ""))[:8])
        except Exception:  # noqa: BLE001
            pass
        logger.info("plus_har_elements amount=%s %s", self.amount_minor, self.currency)
        response = self._stripe_session().get(f"{STRIPE_BASE}/v1/elements/sessions",
                                              params=self._elements_params(),
                                              timeout=self.timeout)
        payload: Dict[str, Any] = {}
        if getattr(response, "content", b""):
            try:
                payload = response.json() or {}
            except Exception:  # noqa: BLE001
                payload = {}
        try:
            _params = self._elements_params()
            logger.info("pay_elements_req keys=%s status=%s customer=%s err=%s",
                        sorted(_params), int(getattr(response, "status_code", 0) or 0),
                        bool(payload.get("customer")), str(payload.get("customer_error"))[:80])
        except Exception:  # noqa: BLE001
            pass
        self.raw.setdefault("elements", []).append(payload)
        if int(getattr(response, "status_code", 0) or 0) >= 400 or not isinstance(payload, dict):
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Stripe Elements 读取失败")
        session_id = str(payload.get("session_id") or "")
        customer = payload.get("customer")
        customer_id = ""
        if isinstance(customer, str):
            customer_id = customer
        elif isinstance(customer, dict):
            # Live shape (2026-10-30): customer has no top-level id; the cus_ id
            # sits in customer.customer_session.customer.
            customer_id = str(customer.get("id") or "")
            if not customer_id.startswith("cus_"):
                session = customer.get("customer_session")
                if isinstance(session, dict):
                    inner = session.get("customer")
                    customer_id = str(inner.get("id") if isinstance(inner, dict) else inner or "")
        # Validate this response's candidate before changing the persisted identity.
        with self._write_lock:
            originals = (self.customer_id, self._operations.get("customer_id"))
            pinned = bool(self._operations.get("team_customer_pinned"))
            if not customer_id.startswith("cus_") or (
                    not pinned and any(value and customer_id != value for value in originals)):
                raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Stripe Elements 付款 Customer 缺失或与原结账不匹配")
            if pinned and self.customer_id.startswith("cus_"):
                # The creation flow already opened an Elements session; keep its
                # customer instead of letting a second session replace it.
                customer_id = self.customer_id
            self.customer_id = customer_id
            self._operations["customer_id"] = customer_id
        cap = payload.get("passive_captcha") if isinstance(payload.get("passive_captcha"), dict) else {}
        challenge = {"site_key": str(cap.get("site_key") or ""),
                     "rqdata": str(cap.get("rqdata") or "")}
        if challenge != self.passive_captcha or (session_id and session_id != self.elements_session_id):
            self._radar_cached = ""
            if self.telemetry is not None:
                self.telemetry.ctx.hcaptcha_token = ""
        self.passive_captcha = challenge
        if session_id:
            self.elements_session_id = session_id
            self.device.elements_session_id = session_id
        config_id = str(payload.get("config_id") or payload.get("elements_session_config_id") or "")
        if config_id:
            # The capture reuses this id in the confirmation token attribution.
            self.device.elements_session_config_id = config_id
        self._elements_quote = self._elements_quote_binding()
        if self.telemetry is not None:
            self.telemetry.ctx.customer_id = self.customer_id
            self.telemetry.ctx.amount = self.amount_minor

    def _consumers_lookup(self, surface: str) -> None:
        body: Dict[str, Any] = {"request_surface": surface}
        if surface == "web_link_authentication_in_payment_element":
            body["transaction_context[link_supported_payment_methods][0]"] = "CARD"
            body["transaction_context[is_recurring]"] = "true"
            body["transaction_context[link_mode]"] = "LINK_CARD_BRAND"
            for index, value in enumerate(_LINK_DETAIL_TYPES):
                body[f"supported_payment_details_types[{index}]"] = value
            if self.customer_id:
                body["customer_id"] = self.customer_id
        body["email_address"] = self.email
        body["email_source"] = "default_value"
        body["session_id"] = self.device.stripe_js_id
        body["key"] = self.publishable_key
        if surface == "web_link_authentication_in_payment_element":
            body["link_global_holdback_data[assignment]"] = "control"
            body["link_global_holdback_data[arb_id]"] = ""
        if surface == "web_elements_controller":
            body["do_not_log_consumer_funnel_event"] = "true"
        try:
            self._stripe_session().post(f"{STRIPE_BASE}/v1/consumers/sessions/lookup",
                                        content=urlencode(body), timeout=self.timeout)
        except Exception:  # noqa: BLE001
            pass

    def _card_metadata(self) -> None:
        number = re.sub(r"\D", "", str(self.card.get("number") or ""))
        if len(number) < 6:
            return
        try:
            self._stripe_session().get(
                f"{STRIPE_BASE}/edge-internal/card-metadata",
                params={"bin_prefix": number[:6], "key": self.publishable_key,
                        "_stripe_version": STRIPE_API_VERSION},
                timeout=self.timeout,
            )
        except Exception:  # noqa: BLE001
            pass

    # ── 3. tax quote ───────────────────────────────────────────────
    def _time_on_page_ms(self) -> int:
        """Elapsed dwell reported to Stripe; Team overrides it with a floor."""
        return max(0, int((time.time() - self.t0) * 1000))

    def _taxes(self) -> None:
        b = self.billing
        body = {
            "checkout_session_id": self.checkout_id,
            "processor_entity": self.processor,
            "billing_country": self.country,
            "billing_name": str(b.get("name") or ""),
            "billing_address": {
                "line1": str(b.get("line1") or ""),
                "line2": "",
                "city": str(b.get("city") or ""),
                "country": self.country,
                "postal_code": str(b.get("postal_code") or b.get("zip") or ""),
                "state": str(b.get("state") or ""),
            },
            "currency": self.currency.lower(),
            "checkout_email": self.email,
            "tax_id": None,
        }
        response = self._app("POST", "/backend-api/payments/checkout/taxes", json_body=body)
        payload = _json(response)
        if int(getattr(response, "status_code", 0) or 0) >= 400:
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "读取账单税费失败")
        session = payload.get("checkout_session") if isinstance(payload.get("checkout_session"), dict) else {}
        self._validate_plus_checkout(session or payload)
        self._load_plus_payment_methods(session or payload)
        if session.get("publishable_key"):
            self.publishable_key = str(session["publishable_key"])
        self.amount_minor = self._total_minor(session or payload)
        self.amount_verified = True
        if self.telemetry is not None:
            self.telemetry.ctx.amount = self.amount_minor
        self.raw["taxes"] = payload
        logger.info("plus_har_taxes total=%s %s", self.amount_minor, self.currency)

    def _update_tax_id(self) -> Optional[Dict[str, Any]]:
        body = {"checkout_session_id": self.checkout_id, "tax_id_info": None}
        response = self._app("POST", "/backend-api/payments/checkout/update_tax_id", json_body=body)
        if int(getattr(response, "status_code", 0) or 0) >= 400:
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Plus 税号更新未完成")
        payload = _json(response)
        self.raw["tax_id"] = payload
        if payload.get("success") is False:
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Plus 税号更新未完成")
        # HAR #262 contains the final checkout quote. Read again only for an
        # acknowledgement-only response, rather than replacing this fresh quote.
        session = payload.get("checkout_session")
        if not isinstance(session, dict) and "checkout_session_id" in payload:
            session = payload
        if isinstance(session, dict):
            self._validate_plus_checkout(session, require_quote=False)
            self._load_plus_payment_methods(session)
            try:
                self._total_minor(session)
            except DomainError:
                # A partial acknowledgement cannot replace a complete quote.
                # The caller will obtain and validate a fresh checkout before CToken.
                return
            state = session.get("checkout_state") if isinstance(session.get("checkout_state"), dict) else {}
            billing = session.get("billing_details") if isinstance(session.get("billing_details"), dict) else {}
            if not any((session.get("currency"), state.get("currency"), billing.get("currency"))):
                return None
            self._validate_plus_checkout(session)
            self.amount_minor = self._total_minor(session)
            self.amount_verified = True
            if session.get("customer_session_client_secret"):
                self.cuss_secret = str(session["customer_session_client_secret"])
            if self.telemetry is not None:
                self.telemetry.ctx.amount = self.amount_minor
            return session
        return None

    # ── 4. radar token + confirmation token ────────────────────────
    def _radar_token(self) -> str:
        if self.explicit_hcaptcha:
            return self.explicit_hcaptcha
        if self._radar_cached:
            return self._radar_cached
        solver = solver_control_url()
        if not solver:
            return ""
        identity = self.device.browser_identity()
        payload = {
            **identity,
            "sitekey": self.passive_captcha.get("site_key") or "24ed0064-62cf-4d42-9960-5dd1a41d4e29",
            "rqdata": self.passive_captcha.get("rqdata") or "",
            "host": "b.stripecdn.com",
            "proxy": self._solver_proxy(),
            "ua": self.device.ua,
            "platform": self.device.platform,
            "client_hints": self.device.client_hint_headers(),
            "languages": [value for value in self.device.languages.split(",") if value],
            "platform_label": self.device.os_label,
            "screen_w": self.device.screen_w,
            "screen_h": self.device.screen_h,
            "avail_h": self.device.avail_h,
            "dpr": self.device.dpr,
            "viewport_w": self.device.viewport_w,
            "viewport_h": self.device.viewport_h,
            "accept_language": self.device.accept_language(),
            "cores": self.device.cores,
            "locale": self.device.locale,
            "timezone": self.device.timezone,
        }
        last_error = ""
        for attempt in range(2):
            # 隧道偶发被上游拒绝（cliproxy 返回非 TLS 字节）；换新 SID 重试一次。
            if attempt:
                from gss_core.proxies import rotate_proxy_sid
                payload["proxy"] = rotate_proxy_sid(payload["proxy"])
            try:
                response = httpx.post(f"{solver}/solve", json=payload,
                                      timeout=httpx.Timeout(180.0, connect=15.0), trust_env=False)
                result = response.json()
                token = str((result or {}).get("token") or "") if isinstance(result, dict) else ""
                if response.status_code == 200 and token:
                    self._radar_cached = token
                    if self.telemetry is not None:
                        # The capture carries the passive token in its SDK events.
                        self.telemetry.ctx.hcaptcha_token = token
                    logger.info("plus_har_hcaptcha_token len=%s attempt=%s", len(token), attempt + 1)
                    return token
                last_error = str(result.get("error") or "missing_token")[:80] if isinstance(result, dict) else "invalid_response"
            except httpx.HTTPError as exc:
                last_error = type(exc).__name__
        raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR,
                          "验证码服务未完成当前 Session 验证：" + last_error,
                          {"stage": "captcha", "solver_error": last_error, "attempts": 2})

    def _solver_proxy(self) -> str:
        """Pass the same per-order upstream; the solver owns authenticated SOCKS relay."""
        return solver_proxy(self.proxy)

    @staticmethod
    def _format_card_number(raw: str) -> str:
        """Capture #1142 sends the PAN grouped in fours, e.g. 4242 4242 4242 4242."""
        digits = re.sub(r"\D", "", raw)
        return " ".join(digits[index:index + 4] for index in range(0, len(digits), 4)) or raw

    def _confirmation_token_form(self) -> Dict[str, Any]:
        """Build fields from this order; captured values are not replayed."""
        b = self.billing
        # Measured protocol elapsed time only. Do not add a fabricated delay
        # or reset the origin on a quote-only continuation.
        time_on_page = self._time_on_page_ms()
        # 抓包：真实扣款走 always 且带 linkSignup；应付 0 元走 SetupIntent，
        # 只有 limited 且不带 linkSignup。
        paid = bool(self.amount_minor and self.amount_minor > 0)
        form: Dict[str, Any] = {
            "payment_method_data[billing_details][email]": self.email,
            "payment_method_data[billing_details][address][line1]": str(b.get("line1") or ""),
            "payment_method_data[billing_details][address][city]": str(b.get("city") or ""),
            "payment_method_data[billing_details][address][country]": self.country,
            "payment_method_data[billing_details][address][postal_code]": str(
                b.get("postal_code") or b.get("zip") or ""),
            "payment_method_data[billing_details][address][state]": str(b.get("state") or ""),
            "payment_method_data[billing_details][name]": str(b.get("name") or ""),
            "payment_method_data[billing_details][phone]": str(b.get("phone") or ""),
            "payment_method_data[allow_redisplay]": "always" if paid else "limited",
            "payment_method_data[type]": "card",
            "payment_method_data[card][number]": self._format_card_number(str(self.card.get("number") or "")),
            "payment_method_data[card][cvc]": str(self.card.get("cvc") or ""),
            "payment_method_data[card][exp_year]": str(self.card.get("exp_year") or ""),
            "payment_method_data[card][exp_month]": str(self.card.get("exp_month") or ""),
            "payment_method_data[pasted_fields]": "number",
            "payment_method_data[payment_user_agent]": self.device.payment_user_agent(),
            "payment_method_data[referrer]": "https://chatgpt.com",
            "payment_method_data[time_on_page]": str(time_on_page),
            # 2026-11-30 抓包 #1142：真实浏览器的 CToken 带服务端签发的
            # guid/muid/sid（m/6 响应），42 字符，不再上报 NA。
            "payment_method_data[guid]": self.device.guid,
            "payment_method_data[muid]": self.device.muid,
            "payment_method_data[sid]": self.device.sid,
            "setup_future_usage": "off_session",
            "set_as_default_payment_method": "false",
            "client_context[currency]": self.currency.lower(),
            "client_context[mode]": "subscription",
            "client_attribution_metadata[client_session_id]": self.device.stripe_js_id,
            "client_attribution_metadata[merchant_integration_source]": "elements",
            "client_attribution_metadata[merchant_integration_subtype]": "payment-element",
            "client_attribution_metadata[merchant_integration_version]": "2021",
            "client_attribution_metadata[payment_intent_creation_flow]": "deferred",
            "client_attribution_metadata[payment_method_selection_flow]": "merchant_specified",
            "client_attribution_metadata[elements_session_id]": self.elements_session_id or self.device.elements_session_id,
            "client_attribution_metadata[elements_session_config_id]": self.device.elements_session_config_id,
            "key": self.publishable_key,
            "_stripe_version": STRIPE_API_VERSION,
        }
        for index, method in enumerate(self.payment_method_types):
            form[f"client_context[payment_method_types][{index}]"] = method
        elements = _ADDITIONAL_ELEMENTS if paid else [
            name for name in _ADDITIONAL_ELEMENTS if name != "linkSignup"]
        for index, name in enumerate(elements):
            form[f"client_attribution_metadata[merchant_integration_additional_elements][{index}]"] = name
            form[f"payment_method_data[client_attribution_metadata][merchant_integration_additional_elements][{index}]"] = name
        for key, value in _ATTRIBUTION.items():
            form[f"payment_method_data[client_attribution_metadata][{key}]"] = value
        form["payment_method_data[client_attribution_metadata][client_session_id]"] = self.device.stripe_js_id
        form["payment_method_data[client_attribution_metadata][elements_session_id]"] = (
            self.elements_session_id or self.device.elements_session_id)
        form["payment_method_data[client_attribution_metadata][elements_session_config_id]"] = (
            self.device.elements_session_config_id)
        if self.customer_id:
            form["client_context[customer]"] = self.customer_id
        # The supplied 2026-11-30 project.har request #1142 DOES include this
        # field. Restore the pre-patch contract; one SDK build alone cannot
        # establish that an optional field is absent in every checkout.
        radar = self._radar_token()
        if radar:
            form["payment_method_data[radar_options][hcaptcha_token]"] = radar
            if self.telemetry is not None:
                self.telemetry.ctx.hcaptcha_token = radar
        return form

    def _confirmation_token(self) -> str:
        if self.ctoken:
            if self._plus_family():
                self._check_plus_token_binding()
            return self.ctoken
        if self._plus_family():
            if (not self.amount_verified or self.expected_amount_minor != self.amount_minor
                    or not self.customer_id.startswith("cus_")):
                raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Plus CToken 报价或 Customer 尚未核实")
            with self._write_lock:
                self._check_plus_token_binding(required=False)
                self._operations.setdefault("plus_token_binding", self._plus_payment_binding())
        form = self._confirmation_token_form()
        self.stage = "setup"
        if not self._begin_write("token_started"):
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "原支付方式准备结果待核实，请查询原订单")
        response = self._stripe_session().post(f"{STRIPE_BASE}/v1/confirmation_tokens",
                                               content=urlencode(form), timeout=self.timeout)
        payload: Dict[str, Any] = {}
        if getattr(response, "content", b""):
            try:
                payload = response.json() or {}
            except Exception:  # noqa: BLE001
                payload = {}
        self.raw["ctoken"] = payload
        token = str(payload.get("id") or "")
        status = int(getattr(response, "status_code", 0) or 0)
        if self._plus_family():
            self._validate_plus_payment_references(payload)
        if status >= 400 or not token.startswith("ctoken_"):
            error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
            self.last_error = _stripe_error(payload)
            message = redact_sensitive(str(error.get("message") or "confirmation_tokens 失败"))[:200]
            declined = status == 402 or str(error.get("code") or "") in {
                "card_declined", "expired_card", "incorrect_cvc", "incorrect_number",
            }
            raise DomainError(ErrorCode.PAYMENT_DECLINED if declined else ErrorCode.CHECKOUT_UPSTREAM_ERROR,
                              message)
        self.ctoken = token
        self._checkpoint()
        logger.info("plus_har_ctoken %s…", token[:14])
        preview = payload.get("payment_method_preview")
        if isinstance(preview, dict) and str(preview.get("id") or "").startswith("pm_"):
            self.raw["payment_method_id"] = preview["id"]
            self._operations["payment_method_id"] = preview["id"]
        return token

    # ── 5. confirm ─────────────────────────────────────────────────
    def _checkout_attempt_id(self) -> str:
        """One confirm submission gets one fresh uuid4 (`crypto.randomUUID()` in the page).

        2026-12-18 captures (Team 7712, Pro Max 6734) carry `checkout_attempt_id` in
        the confirm body; the older 2026-11-30 / 12-03 Plus captures do not.  The page
        mints it at submit time; a lost response is still this same attempt (no resend).
        """
        attempt = str(uuid.uuid4())
        self._operations["checkout_attempt_id"] = attempt
        return attempt

    def _confirm_body(self) -> Dict[str, Any]:
        """checkout/confirm 请求体。

        2026-11-14 HAR：应付为 0 时上游只发 3 个字段（没有 save 标志），
        返回 setup_intent；非零结账才带 save_payment_method_for_reuse。
        2026-12-18 抓包：每次提交带新的 checkout_attempt_id（UUIDv4）。
        """
        body: Dict[str, Any] = {"checkout_session_id": self.checkout_id,
                                "checkout_attempt_id": self._checkout_attempt_id()}
        if self.amount_minor and self.amount_minor > 0:
            body["save_payment_method_for_reuse"] = True
        body["confirm_token"] = self.ctoken
        body["selected_payment_method_type"] = "card"
        return body

    def _app_confirm(self) -> Dict[str, Any]:
        if self._plus_family():
            self._check_plus_token_binding()
            self._same_plus_payment_quote(self._read_checkout())
        body = self._confirm_body()
        self.stage = "payment"
        if not self._begin_write("app_confirmation_started"):
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "原商户确认已发出，请查询原付款结果")
        response = self._app("POST", "/backend-api/payments/checkout/confirm", json_body=body,
                             telemetry=oai_telemetry_header((time.time() - self.t0) * 1000),
                             extra_headers={
                                 # Headers observed on the reference confirm request.
                                 "x-oaics-server-confirm-card": "true",
                                 "x-openai-checkout-method-retry": "1",
                                 "x-openai-codex-checkout-view": "1",
                                 "x-openai-rejoin-pro-cta": "1",
                             })
        payload = _json(response)
        status = int(getattr(response, "status_code", 0) or 0)
        self.raw["confirm"] = payload
        if status >= 400:
            self.last_error = _stripe_error(payload)
            message = redact_sensitive(str(payload.get("message") or f"confirm HTTP {status}"))[:200]
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, message)
        intent_id, secret, return_url = payment_intent_from_confirm(payload)
        if self._plus_family() and (intent_id or payload.get("status") == "success"):
            expected_type = "payment_intent" if self.amount_minor else "setup_intent"
            if payload.get("status") != "success" or payload.get("type") != expected_type:
                raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "Plus 商户确认 Intent 类型与原报价不匹配")
            self._validate_plus_intent_reference(intent_id, secret)
            self._validate_plus_return(return_url or self._return_url())
            self._operations["plus_intent_bound"] = intent_id
        self.confirmed = payload
        if return_url:
            self.confirm_return_url = return_url
        self.intent_id = intent_id
        self.intent_secret = secret
        self._checkpoint()
        logger.info("plus_har_confirm status=%s intent=%s keys=%s", payload.get("status"),
                    intent_id[:12], sorted(payload.keys())[:8])
        return payload

    def _return_url(self) -> str:
        value = self.confirm_return_url or stripe_verify_url(
            self.checkout_id, processor=self.processor, plan=self.plan)
        parts = urlsplit(value)
        if parts.scheme != "https" or parts.hostname != "chatgpt.com":
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "未取得可信的支付返回地址")
        if self._plus_family():
            self._validate_plus_return(value)
        if "source=" not in value:
            value += ("&" if "?" in value else "?") + "source=chatgpt_web_merged"
        return value

    def _intent_confirm(self) -> Dict[str, Any]:
        if not self.intent_id or not self.intent_secret:
            return {}
        if self._plus_family():
            self._check_plus_token_binding(required=False)
            page = self._read_checkout()
            intent = self.client.retrieve_stripe_intent(intent_id=self.intent_id,
                client_secret=self.intent_secret, publishable_key=self.publishable_key)
            if not isinstance(intent, dict):
                intent = {}
            self._validate_plus_intent(intent)
            self.raw["intent"] = intent
            if self.read_only or page.get("status") == "complete" or not self._intent_resume_allowed(intent):
                return intent
        kind = "payment_intents" if self.intent_id.startswith("pi_") else "setup_intents"
        form = {
            "return_url": self._return_url(),
            "confirmation_token": self.ctoken,
            # Ask Stripe to return the charge so a decline carries its outcome
            # (Radar block vs issuer) in the same response.
            "expand[]": "latest_charge",
            "key": self.publishable_key,
            "_stripe_version": STRIPE_API_VERSION,
            "client_attribution_metadata[client_session_id]": self.device.stripe_js_id,
            "client_attribution_metadata[merchant_integration_source]": "l1",
            "client_secret": self.intent_secret,
        }
        self.stage = "payment"
        if not self._begin_write("stripe_confirmation_started"):
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "原 Intent 确认已发出，请查询原付款结果")
        response = self._stripe_session().post(
            f"{STRIPE_BASE}/v1/{kind}/{self.intent_id}/confirm",
            content=urlencode(form), timeout=self.timeout,
        )
        payload: Dict[str, Any] = {}
        if getattr(response, "content", b""):
            try:
                payload = response.json() or {}
            except Exception:  # noqa: BLE001
                payload = {}
        if self._plus_family():
            if payload.get("id"):
                self._validate_plus_intent(payload)
            else:
                error = payload.get("error")
                if isinstance(error, dict):
                    for key in ("payment_intent", "setup_intent"):
                        nested = error.get(key)
                        if isinstance(nested, dict):
                            self._validate_plus_intent(nested)
            self._validate_plus_payment_references(payload)
        self.raw["intent"] = payload
        if int(getattr(response, "status_code", 0) or 0) >= 400:
            self.last_error = _stripe_error(payload)
        if self._plus_family() and not self.read_only and not self.last_error:
            self._three_ds()
        return payload

    # ── 5b. 3-D Secure 2（cookie 抓包 2026-12-18 chatgptpromax）────
    def _three_ds_form(self, sdk: Dict[str, Any], *, started_ms: int, completed_ms: int) -> Dict[str, Any]:
        """Build the /v1/3ds2/authenticate form from this order's device identity."""
        server_transaction_id = str(sdk.get("server_transaction_id") or "")
        fingerprint = json.dumps({"threeDSServerTransID": server_transaction_id}, separators=(",", ":"))
        browser = {
            "fingerprintAttempted": True,
            "fingerprintData": base64.b64encode(fingerprint.encode()).decode(),
            "challengeWindowSize": None,
            "threeDSCompInd": "Y",
            "browserJavaEnabled": False,
            "browserJavascriptEnabled": True,
            "browserLanguage": self.device.locale,
            "browserColorDepth": str(self.device.color_depth),
            "browserScreenHeight": str(self.device.screen_h),
            "browserScreenWidth": str(self.device.screen_w),
            # Date.getTimezoneOffset() sign: east of UTC is negative (Tokyo = -540).
            "browserTZ": str(-int(self.device.timezone_offset_min)),
            "browserUserAgent": self.device.ua,
        }
        execution = json.dumps({"fingerprintOutcome": "captured",
            "fingerprintCompletedAt": completed_ms, "fingerprintTimeout": 10,
            "fingerprintStartedAt": started_ms}, separators=(",", ":"))
        return {
            "source": str(sdk.get("three_d_secure_2_source") or ""),
            "browser": json.dumps(browser, separators=(",", ":")),
            "frontend_execution": base64.b64encode(execution.encode()).decode(),
            "one_click_authn_device_support[hosted]": "false",
            "one_click_authn_device_support[same_origin_frame]": "false",
            "one_click_authn_device_support[spc_eligible]": "true",
            "one_click_authn_device_support[webauthn_eligible]": "true",
            "one_click_authn_device_support[publickey_credentials_get_allowed]": "true",
            "key": self.publishable_key,
            "_stripe_version": STRIPE_API_VERSION,
        }

    def _three_ds(self) -> Optional[PaymentOutcome]:
        """Answer a requires_action/use_stripe_sdk 3DS2 step once, then re-read the Intent.

        Frictionless pass (transStatus Y, no challenge) continues to `_settle`.
        A mandated challenge stores its acsURL for the outcome and stops.
        A lost response is never re-sent; a later read sees the server state.
        """
        intent = self.raw.get("intent") if isinstance(self.raw.get("intent"), dict) else {}
        action = intent.get("next_action") if isinstance(intent.get("next_action"), dict) else {}
        sdk = action.get("use_stripe_sdk") if isinstance(action.get("use_stripe_sdk"), dict) else {}
        if (str(intent.get("status") or "") != "requires_action"
                or str(action.get("type") or "") != "use_stripe_sdk" or not sdk):
            return None
        if not self._begin_write("stripe_3ds_started"):
            return None
        now_ms = int(time.time() * 1000)
        started_ms = int(self._operations.get("stripe_3ds_started_at") or (now_ms - 5000))
        self._operations["stripe_3ds_started_at"] = started_ms
        form = self._three_ds_form(sdk, started_ms=started_ms, completed_ms=now_ms)
        try:
            response = self._stripe_session().post(
                f"{STRIPE_BASE}/v1/3ds2/authenticate", content=urlencode(form), timeout=self.timeout)
            payload: Dict[str, Any] = {}
            if getattr(response, "content", b""):
                try:
                    payload = response.json() or {}
                except Exception:  # noqa: BLE001
                    payload = {}
            if not isinstance(payload, dict):
                payload = {}
        except Exception as exc:  # noqa: BLE001
            logger.info("plus_har_3ds_transport_error err=%s", type(exc).__name__)
            return None
        self.raw["three_ds"] = payload
        ares = payload.get("ares") if isinstance(payload.get("ares"), dict) else {}
        result = {"state": str(payload.get("state") or ""),
                  "trans_status": str(ares.get("transStatus") or ""),
                  "challenge_mandated": str(ares.get("acsChallengeMandated") or ""),
                  "acs_url": str(ares.get("acsURL") or payload.get("fallback_redirect_url") or "")}
        self._operations["stripe_3ds_result"] = result
        self._checkpoint()
        logger.info("plus_har_3ds state=%s trans=%s challenge=%s",
                    result["state"], result["trans_status"], result["challenge_mandated"])
        if result["challenge_mandated"] == "Y" or result["trans_status"] in {"C", "R", "U"}:
            self._operations["stripe_3ds_challenge"] = result
            return PaymentOutcome(state="challenge_required", intent_status="requires_action",
                message="3DS 要求发卡行挑战，纯协议停在挑战页",
                next_action={"type": "three_ds_challenge", "url": result["acs_url"]})
        # Frictionless passed (or declined): re-read the Intent so _settle classifies it.
        try:
            fresh = self.client.retrieve_stripe_intent(intent_id=self.intent_id,
                client_secret=self.intent_secret, publishable_key=self.publishable_key)
        except Exception:  # noqa: BLE001
            fresh = None
        if isinstance(fresh, dict) and fresh.get("id") == self.intent_id:
            self._validate_plus_intent(fresh)
            self.raw["intent"] = fresh
        return None

    # ── 6. settle ──────────────────────────────────────────────────
    def _subscription_active(self) -> bool:
        try:
            payload = self.client.subscription_payload()
        except Exception:  # noqa: BLE001
            return False
        entitlement = payload.get("entitlement") if isinstance(payload.get("entitlement"), dict) else {}
        plan = str(payload.get("plan_type") or entitlement.get("subscription_plan") or "").lower()
        active = payload.get("is_active") is True or entitlement.get("has_active_subscription") is True
        if payload.get("is_active") is False or entitlement.get("has_active_subscription") is False:
            active = False
        accepted = _SUBSCRIPTION_PLANS.get(str(self.plan).lower(), _SUBSCRIPTION_PLANS["plus"])
        return (plan in accepted and active
                and payload.get("is_delinquent") is not True and entitlement.get("is_delinquent") is not True)

    def _ack_checkout(self) -> bool:
        body = {"stripe_checkout_session_id": self.checkout_id,
                "processor_entity": self.processor}
        try:
            response = self._app("POST", "/backend-api/payments/checkout_session", json_body=body)
            payload = _json(response)
            self.raw["ack"] = payload
            return int(getattr(response, "status_code", 0) or 0) < 400 and payload.get("success") is True
        except Exception:  # noqa: BLE001
            return False

    def _decline_outcome(self, secret: str) -> Dict[str, Any]:
        """Ask Stripe which layer declined: Radar block or the issuer.

        Only the four classification fields are kept; the client secret is never
        written to disk.
        """
        if not secret or "_secret_" not in secret:
            return {}
        intent_id = secret.split("_secret_", 1)[0]
        try:
            response = self._stripe_session().get(
                f"{STRIPE_BASE}/v1/payment_intents/{intent_id}",
                params={"client_secret": secret, "expand[]": "latest_charge",
                        "key": self.publishable_key}, timeout=self.timeout)
            payload = _json(response)
            charge = payload.get("latest_charge") if isinstance(payload.get("latest_charge"), dict) else {}
            outcome = charge.get("outcome") if isinstance(charge.get("outcome"), dict) else {}
            return {k: outcome.get(k) for k in ("type", "network_status", "reason", "risk_level") if outcome.get(k)}
        except Exception:  # noqa: BLE001
            return {}

    def _settle(self) -> PaymentOutcome:
        out = PaymentOutcome()
        out.raw = self.raw
        out.payment_method_id = str(self.raw.get("payment_method_id") or "")
        intent_payload = self.raw.get("intent") if isinstance(self.raw.get("intent"), dict) else {}
        intent_status = str(intent_payload.get("status") or "")
        error = intent_payload.get("last_payment_error") if isinstance(intent_payload.get("last_payment_error"), dict) else {}
        if not error and isinstance(intent_payload.get("last_setup_error"), dict):
            error = intent_payload["last_setup_error"]
        if not error and isinstance(intent_payload.get("error"), dict):
            error = intent_payload["error"]
        pi_obj = error.get("payment_intent") if isinstance(error.get("payment_intent"), dict) else {}
        if not pi_obj and isinstance(error.get("setup_intent"), dict):
            pi_obj = error["setup_intent"]
        if pi_obj:
            intent_status = str(pi_obj.get("status") or intent_status)
        if self._plus_family():
            self._validate_plus_payment_references(intent_payload)
        # HAR #332 reads the original checkout even after a verified decline.
        # A failed or conflicting status read must not erase that Stripe result.
        page: Dict[str, Any] = {}
        if self._plus_family() or not (error or self.last_error):
            try:
                page = self._read_checkout()
            except Exception:  # noqa: BLE001
                page = {}
        self.stage = "payment"
        if error:
            out.code = str(error.get("code") or "")
            out.decline_code = str(error.get("decline_code") or "")
            out.message = redact_sensitive(str(error.get("message") or "Stripe 拒绝本次付款"))[:240]
            out.intent_status = intent_status or "requires_payment_method"
            last_error = pi_obj.get("last_payment_error") if isinstance(pi_obj.get("last_payment_error"), dict) else {}
            charge = str(error.get("charge") or last_error.get("charge") or "")
            if charge:
                out.charge_id = charge
            outcome = self._decline_outcome(str(pi_obj.get("client_secret") or getattr(self, "intent_secret", "") or ""))
            if outcome:
                self.raw["decline_outcome"] = outcome
                out.raw = self.raw
            pm_obj = error.get("payment_method") or last_error.get("payment_method")
            pm_id = str(pm_obj.get("id") or "") if isinstance(pm_obj, dict) else str(pm_obj or "")
            if pm_id.startswith("pm_"):
                out.payment_method_id = pm_id
            amount = pi_obj.get("amount")
            if (isinstance(amount, int) and not isinstance(amount, bool)
                    and self.amount_minor is not None and amount != self.amount_minor):
                out.state = "unknown"
                out.message = f"Intent 金额 {amount} 与结账应付额 {self.amount_minor} 不一致；{out.message}"
                return out
            out.state = "card_declined"
            return out
        if self.last_error:
            out.code = self.last_error.get("code") or ""
            out.decline_code = self.last_error.get("decline_code") or ""
            out.message = self.last_error.get("message") or ""
            out.intent_status = intent_status or None
            out.state = "card_declined" if out.code or out.decline_code else "unknown"
            return out

        status = str(page.get("status") or "")
        payment_status = str(page.get("payment_status") or "")
        if (status == "complete" and payment_status in {"paid", "no_payment_required"}
                and (payment_status != "no_payment_required" or self.amount_minor == 0)):
            if self._plus_family() and self.intent_id:
                settled = self.client.retrieve_stripe_intent(intent_id=self.intent_id,
                    client_secret=self.intent_secret, publishable_key=self.publishable_key)
                if not isinstance(settled, dict):
                    settled = {}
                self._validate_plus_intent(settled)
                self.raw["intent"] = settled
                intent_status = str(settled.get("status") or "")
                if intent_status != "succeeded":
                    self._operations["har_intent_status"] = intent_status
                    if intent_status not in {"processing", "requires_capture"}:
                        raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "结账完成标志与原付款 Intent 状态不一致")
                    out.state = "pending"
                    out.intent_status = intent_status
                    out.message = "结账完成标志与原付款 Intent 状态尚未同时核实"
                    return out
            if not self.read_only:
                self._ack_checkout()
            if self._subscription_active():
                out.state = "paid"
                out.intent_status = intent_status or "succeeded"
                out.message = "Plus 订阅已生效"
            else:
                out.state = "pending"
                out.intent_status = intent_status or "succeeded"
                out.message = "付款已确认，等待 Plus 订阅生效"
            return out
        if intent_status in {"succeeded", "processing", "requires_capture"}:
            out.state = "pending"
            out.intent_status = intent_status
            out.message = "付款已确认，等待结账状态更新" if intent_status == "succeeded" else "原付款正在处理中"
            return out
        if intent_status in {"requires_payment_method", "canceled", "cancelled"}:
            out.state = "unknown" if intent_status == "requires_payment_method" else "card_declined"
            out.intent_status = intent_status
            out.message = out.message or "Stripe 未完成本次付款，请查询原付款结果"
            return out
        if intent_status == "requires_action":
            out.state = "challenge_required"
            out.intent_status = intent_status
            challenge = self._operations.get("stripe_3ds_challenge")
            if isinstance(challenge, dict) and challenge.get("acs_url"):
                out.next_action = {"type": "three_ds_challenge", "url": challenge["acs_url"]}
                out.message = "3DS 要求发卡行挑战，纯协议停在挑战页"
            else:
                out.message = "Stripe 要求继续验证，纯协议停在 requires_action"
            return out
        out.state = "unknown"
        out.intent_status = intent_status or None
        out.message = out.message or f"未预期的结案状态：{status or intent_status or '空'}"
        return out

    # ── main ───────────────────────────────────────────────────────
    def pay(self) -> PaymentOutcome:
        self.stage = har_recovery_stage(self._operations)
        if not self.read_only and not self.runtime.attempt_id and self.mode != "off":
            self.runtime.begin_attempt()
        try:
            result = self._pay()
        except Exception as exc:
            declined = isinstance(exc, DomainError) and str(exc.code) == str(ErrorCode.PAYMENT_DECLINED)
            failure = PaymentOutcome(state="card_declined" if declined else "unknown",
                code=str(exc.code) if isinstance(exc, DomainError) else None,
                message=redact_sensitive(str(exc))[:240],
                intent_status=self._operations.get("har_intent_status"))
            self._remember_result(failure)
            if self.mode != "off":
                self.runtime.result(failure.state, self.stage)
            raise
        self._remember_result(result)
        if self.mode != "off":
            self.runtime.result(result.state, self.stage)
        return result

    def _pay(self) -> PaymentOutcome:
        terminal = self._operations.get("har_terminal_result")
        if isinstance(terminal, dict):
            self.stage = terminal.get("stage") or self.stage
            fields = ("state", "code", "decline_code", "message", "intent_status", "charge_id", "payment_method_id")
            return PaymentOutcome(**{key: terminal[key] for key in fields if key in terminal})
        if not self.checkout_url and not self.checkout_id:
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "缺少结账会话")
        if self._plus_family():
            self._check_plus_token_binding(required=False)
        self._prepare()
        if not self.read_only:
            self._prelude()
            self._sentinel("chatgpt_checkout")

        if not self.checkout_id:
            raise DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "原结账 ID 缺失，付款流程保留原订单")
        payload = self._read_checkout()
        # capture entries 41/42: the checkout page re-mints the chatgpt_checkout
        # sentinel right after reading the session, before Elements boots.
        if not self.read_only:
            self._sentinel("chatgpt_checkout")
        if str(payload.get("status") or "") == "complete":
            if not self.amount_verified:
                self.amount_minor = self._total_minor(payload)
                self.amount_verified = True
            out = self._settle()
            if out.state == "unknown":
                out.state = "pending"
                out.message = "原结账已完成，正在核对订阅"
            return out
        recovering_payment = har_recovery_stage(self._operations) == "payment" or bool(self.intent_id)
        if not ((recovering_payment or self.ctoken) and self.amount_verified):
            self.amount_minor = self._total_minor(payload)
            self.amount_verified = True
        logger.info("plus_har_checkout id=%s status=%s total=%s %s",
                    self.checkout_id, payload.get("status"), self.amount_minor, self.currency)
        if self.telemetry is not None:
            self.telemetry.ctx.amount = self.amount_minor
        if self.read_only:
            return self._read_only_settle()
        if recovering_payment:
            recovered = self._read_only_settle()
            if recovered.resume_allowed:
                self._sentinel("checkout_session_approval")
                self._intent_confirm()
                self._flush(PHASE_CONFIRM)
                return self._settle()
            return recovered
        if self._operations.get("token_started") and not self.ctoken:
            self.stage = "setup"
            return PaymentOutcome(state="unknown", message="原支付方式准备结果待核实，请继续查询原订单")

        stopped = self._quote_guard()
        if stopped is not None:
            return stopped
        if not self.ctoken:
            self._elements_session()
            if self.mode != "off":
                self.telemetry.warm_assets()
            self._flush(PHASE_ELEMENTS)
            # Radar 行为流对齐真实浏览器：Elements 加载后遥测就开始后台流出，
            # 用户在页面上花几十秒填卡；CToken 之前已积累大量 200 送达的行为事件。
            self._radar_warmup_thread = None
            if self.mode != "off" and self.telemetry is not None:
                # 独立 HTTP 会话：主流程 engine.close() 不再截断遥测线程
                #（SessionClosed 曾把 cursor 卡在 51/271，仅 9/65 组送达）。
                device = self.device
                proxy = self.proxy
                timeout = self.timeout
                from gss_core.checkout_telemetry import curl_timing_infos
                def _warmup_http():
                    from curl_cffi.requests import Session as CurlSession
                    from curl_cffi import CurlOpt
                    session = CurlSession(impersonate=device.impersonate, timeout=timeout,
                                          default_headers=False, curl_infos=curl_timing_infos(),
                                          curl_options={CurlOpt.PROXY: proxy or "", CurlOpt.NOPROXY: ""})
                    if hasattr(session, "trust_env"):
                        session.trust_env = False
                    session.headers.update(device.stripe_headers())
                    return session
                self._radar_warmup_thread = self.telemetry.start_background_to(
                    PHASE_CARD_ENTRY - 1, http_factory=_warmup_http)
            self._consumers_lookup("web_payment_element")
            self._consumers_lookup("web_link_authentication_in_payment_element")
            if self.mode != "off":
                self.telemetry.register()
            self._consumers_lookup("web_elements_controller")
            self._flush(PHASE_CAPTCHA)
            self._card_metadata()
            self._flush(PHASE_CARD_ENTRY)

            self._taxes()
            self._flush(PHASE_TAXES)
            stopped = self._quote_guard()
            if stopped is not None:
                return stopped
            page = self._update_tax_id()
            self._flush(PHASE_TAX_ID)
            stopped = self._quote_guard()
            if stopped is not None:
                return stopped
            if page is None:
                page = self._read_checkout()
                self.amount_minor = self._total_minor(page)
                self.amount_verified = True
                stopped = self._quote_guard()
                if stopped is not None:
                    return stopped
            if page.get("status") == "complete":
                # The authoritative tax response may already show completion.
                # Settle it read-only, without transmitting card data or an ACK.
                self.raw["checkout"] = page
                return self._read_only_settle()
            # HAR #71 is reused by #280 when quote/configuration stay unchanged.
            # Refresh only a changed configuration, keeping the same session.
            if self._elements_quote != self._elements_quote_binding():
                self._elements_session()
            self._radar_warmup_gate()
            self.stage = "setup"
            self._confirmation_token()
            self._flush(PHASE_TOKEN)
        self.stage = "payment"

        # HAR #318 confirm 的令牌结构：主令牌（p/c）来自 checkout_session_approval
        # 的 chatreq，而 SO-Token 的 c 来自更早的 chatgpt_checkout chatreq（#39 token）。
        # 顺序必须是先 chatgpt_checkout（产 SO）再 approval（覆盖主令牌但保留 SO）。
        so_before = self.client.sentinel_so
        self._sentinel("chatgpt_checkout")
        if not self.client.sentinel_so:
            self.client.sentinel_so = so_before
        self._sentinel("checkout_session_approval")
        if not self.client.sentinel_so:
            self.client.sentinel_so = so_before
        if self.mode != "off":
            self.runtime.confirm_started()
        confirmed = self._app_confirm()
        if not self.intent_id:
            # 200 + status=blocked/failed 时上游不返回 Intent：这是明确拒绝，不是未知状态。
            reason = str((confirmed or {}).get("message")
                         or (confirmed or {}).get("error")
                         or (confirmed or {}).get("status") or "结账确认被上游拒绝")
            self.stage = "payment"
            out = PaymentOutcome()
            out.state = "request_rejected"
            out.message = redact_sensitive(reason)[:240]
            out.raw = self.raw
            logger.info("plus_har_confirm_rejected reason=%s", out.message[:120])
            return out
        self._sentinel("checkout_session_approval")
        self._intent_confirm()
        self._flush(PHASE_CONFIRM)

        out = self._settle()
        logger.info("plus_har_result state=%s intent=%s decline=%s",
                    out.state, out.intent_status, out.decline_code)
        if self.mode != "off" and self.telemetry is not None:
            self.telemetry.beat(2)
            # 支付已 settle：后台补发 233..361 尾段（pre-token 只发到 232）。
            # Bound tail delivery by its configured deadline. The numerical
            # phase limit alone does not impose a wall-clock timeout.
            tail_budget = float(os.environ.get("GSS_HAR_TELEMETRY_BUDGET", "120") or 0)
            if tail_budget > 0 and hasattr(self.telemetry, "deadline"):
                self.telemetry.deadline = time.time() + tail_budget
            self.telemetry.start_background_to(10 ** 9)
        return out

    def _quote_guard(self) -> Optional[PaymentOutcome]:
        """Only an exact, verified quote may proceed to payment preparation."""
        if self.amount_verified and self.expected_amount_minor == self.amount_minor:
            return None
        self.stage = har_recovery_stage(self._operations)
        self._checkpoint()
        out = PaymentOutcome()
        out.state = "pending"
        out.message = "账单税费已更新，请确认当前应付金额后再提交付款"
        out.raw = self.raw
        logger.info("plus_har_quote_changed expected=%s actual=%s",
                    self.expected_amount_minor, self.amount_minor)
        return out

    def _read_only_settle(self) -> PaymentOutcome:
        """Read existing state; a separate explicit POST may resume an unsent step."""
        out = PaymentOutcome(raw=self.raw)
        self.stage = har_recovery_stage(self._operations)
        if self.intent_id:
            self.stage = "payment"
        page = self.raw.get("checkout") if isinstance(self.raw.get("checkout"), dict) else {}
        status = str(page.get("status") or "")
        payment_status = str(page.get("payment_status") or "")
        if (status == "complete" and payment_status in {"paid", "no_payment_required"}
                and (payment_status != "no_payment_required" or self.amount_minor == 0)):
            self.stage = "payment"
            out.state = "paid" if self._subscription_active() else "pending"
            out.intent_status = "succeeded"
            out.message = "原结账已完成" if out.state == "paid" else "付款已确认，等待订阅生效"
            return out
        if self.stage == "payment" and not self.intent_id and page.get("checkout_session_id") == self.checkout_id:
            if self._plus_family():
                self._recover_plus_intent(page)
            else:
                intent_id, secret, return_url = payment_intent_from_confirm(page)
                if intent_id.startswith(("pi_", "seti_")) and secret.startswith(intent_id + "_secret_"):
                    self.intent_id, self.intent_secret = intent_id, secret
                    if return_url:
                        self.confirm_return_url = return_url
                    self._checkpoint()
        if self.intent_id and self.intent_secret:
            self.stage = "payment"
            try:
                intent = self.client.retrieve_stripe_intent(
                    intent_id=self.intent_id, client_secret=self.intent_secret,
                    publishable_key=self.publishable_key)
            except Exception:
                intent = {}
            if not isinstance(intent, dict) or intent.get("id") != self.intent_id:
                out.intent_status = self._operations.get("har_intent_status")
                out.message = "原 Intent 状态暂未核实，请继续查询原订单"
                return out
            if self._plus_family():
                self._validate_plus_intent(intent)
            self.raw["intent"] = intent
            state = str(intent.get("status") or "")
            out.intent_status = state or self._operations.get("har_intent_status")
            if state:
                self._operations["har_intent_status"] = state
            if state in {"succeeded", "processing", "requires_capture"}:
                out.state = "pending"
                out.message = "付款已确认，等待结账状态更新" if state == "succeeded" else "原付款正在处理中"
            elif state == "requires_action":
                out.state = "challenge_required"
                challenge = self._operations.get("stripe_3ds_challenge")
                if isinstance(challenge, dict) and challenge.get("acs_url"):
                    out.next_action = {"type": "three_ds_challenge", "url": challenge["acs_url"]}
                out.message = "原付款仍需继续验证，请查询原订单状态"
            elif state in {"requires_payment_method", "requires_confirmation", "canceled", "cancelled"}:
                error = _stripe_error(intent)
                if error or state in {"canceled", "cancelled"}:
                    out.state = "card_declined"
                    out.code, out.decline_code = error.get("code"), error.get("decline_code")
                    out.message = error.get("message") or "Stripe 未完成本次付款"
                else:
                    out.resume_allowed = self._intent_resume_allowed(intent)
                    out.state = "pending" if out.resume_allowed or state == "requires_confirmation" else "unknown"
                    out.message = "原 Intent 等待首次确认，可继续原支付" if out.resume_allowed else "原 Intent 确认结果待核实，请继续查询"
            else:
                out.message = "原 Intent 返回未核实状态，请继续查询原订单"
            return out
        if self.stage == "payment":
            out.intent_status = self._operations.get("har_intent_status")
            out.message = "原商户确认结果待核实，请继续查询原订单"
        elif self._operations.get("token_started"):
            self.stage = "setup"
            out.state = "pending" if self.ctoken else "unknown"
            out.resume_allowed = bool(self.ctoken and self.amount_verified
                and self.expected_amount_minor == self.amount_minor
                and self._operations.get("plus_token_binding") == self._plus_payment_binding())
            out.message = "原确认令牌已准备，可继续原支付" if out.resume_allowed else "原支付方式准备结果待核实，请继续查询"
        else:
            out.state = "pending"
            out.message = "原结账尚未提交付款"
        return out

    def _intent_resume_allowed(self, intent: Dict[str, Any]) -> bool:
        stripe_started = self._operations.get("stripe_confirmation_started")
        if (self._operations.get("har_write_tracking") != 1
                or self._operations.get("token_started") is not True
                or self._operations.get("app_confirmation_started") is not True
                or (stripe_started is not None and stripe_started is not False)
                or not self.ctoken.startswith("ctoken_")
                or self._operations.get("confirmation_token") != self.ctoken
                or not self.amount_verified or intent.get("id") != self.intent_id
                or self.expected_amount_minor != self.amount_minor
                or self._operations.get("plus_intent_bound") != self.intent_id
                or self._operations.get("plus_token_binding") != self._plus_payment_binding()
                or intent.get("status") not in {"requires_confirmation", "requires_payment_method"}
                or any(intent.get(key) for key in ("error", "last_payment_error", "last_setup_error"))):
            return False
        if intent.get("status") == "requires_payment_method" and any(
                intent.get(key) is not None for key in ("payment_method", "latest_charge", "latest_attempt")):
            return False
        if self.intent_id.startswith("pi_"):
            amount = intent.get("amount")
            return (isinstance(amount, int) and not isinstance(amount, bool) and amount == self.amount_minor
                    and str(intent.get("currency") or "").upper() == self.currency)
        return self.intent_id.startswith("seti_") and self.amount_minor == 0

    def _radar_warmup_gate(self) -> None:
        """Bridge the gap between script-speed checkout and a human-paced page.

        The capture shows ~97s between the first behaviour beacon and the
        confirmation token; Radar scores that timeline. We advance the same
        beacons in a background thread and hold the payment until a configured
        minimum dwell time (default 8s, override with GSS_RADAR_WARMUP_SECONDS)
        or until the pre-token telemetry has fully streamed, whichever comes
        first. time_on_page then reflects the true elapsed dwell.
        """
        if self.mode == "off" or self.telemetry is None:
            return
        min_seconds = float(os.environ.get("GSS_RADAR_WARMUP_SECONDS", "8") or 0)
        gate_timeout = float(os.environ.get("GSS_RADAR_WARMUP_TIMEOUT", "40") or 40)
        stats = self.telemetry.wait_until(PHASE_CARD_ENTRY - 1,
                                          min_seconds=min_seconds, timeout=gate_timeout)
        # join 后台线程：emit 锁互斥 + 主线程后续 flush 不再与后台并发。
        # Bound the join separately from the delivery wait. A timeout does
        # not cancel the background worker and is not a memory-leak diagnosis.
        if hasattr(self.telemetry, "join_background"):
            self.telemetry.join_background(timeout=max(0.0, gate_timeout))
        logger.info("plus_har_radar_warmup posts_ok=%s posts_failed=%s statuses=%s elapsed=%.1fs",
                    stats.get("posts_ok", 0), stats.get("posts_failed", 0),
                    json.dumps(stats.get("status_counts", {}), sort_keys=True),
                    time.time() - self.t0)

    def _flush(self, phase: int) -> None:
        if self.mode == "off":
            return
        phases = {PHASE_ELEMENTS: "elements_loaded", PHASE_CAPTCHA: "consumer_lookups",
                  PHASE_CARD_ENTRY: "card_metadata", PHASE_TAXES: "taxes",
                  PHASE_TAX_ID: "tax_id", PHASE_TOKEN: "confirmation_token", PHASE_CONFIRM: "intent_confirm"}
        now = time.perf_counter_ns()
        self.runtime.phase_completed(phases[phase], (now - self._phase_start_ns) / 1000000)
        self._phase_start_ns = now
        # Historical SDK/RUM records are reference schemas, not live observations.
        # The API flushes the measured outbox after the payment response.

    def pay_from_url(self, retries: int = 3) -> PaymentOutcome:
        last: Optional[Exception] = None
        for attempt in range(retries):
            try:
                return self.pay()
            except DomainError:
                raise
            except Exception as exc:  # noqa: BLE001
                last = exc
                message = str(exc)
                if not any(key in message for key in ("SSL", "EOF", "ConnectError", "TLS")):
                    raise
                if attempt == retries - 1:
                    raise
                logger.warning("plus_har_proxy_retry attempt=%s err=%s", attempt + 1, message[:120])
                self.rotate_proxy_sid()
        raise last if last else DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, "协议支付重试失败")


def outcome_from_payment(result: PaymentOutcome, *, stage: str = "payment") -> Dict[str, Any]:
    """Map the engine result onto the dict contract the API routers already use."""
    payload = outcome(result.state, stage, result.message or "", intent_status=result.intent_status)
    if result.code:
        payload["code"] = result.code
    if result.decline_code:
        payload["decline_code"] = result.decline_code
    if result.charge_id:
        payload["charge_id"] = result.charge_id
    if result.payment_method_id:
        payload["payment_method_id"] = result.payment_method_id
    if result.resume_allowed:
        payload["resume_allowed"] = True
    if result.next_action:
        payload["next_action"] = result.next_action
    return payload


__all__ = ["PlusHarProtocol", "outcome_from_payment", "run_har_context", "har_engine_enabled", "har_recovery_stage"]


def run_har_context(
    client: ChatGPTClient,
    context: Dict[str, Any],
    spec: Dict[str, Any],
    *,
    card: Optional[Dict[str, str]] = None,
    billing: Optional[Dict[str, str]] = None,
    read_only: bool = False,
) -> Dict[str, Any]:
    """Drive one HAR-faithful attempt on an existing checkout context.

    Returns the dict contract (`state` / `stage` / `message` / ...) that the
    `bind-and-pay-protocol` router already speaks, and keeps the device plus the
    Stripe ids in `context` so a follow-up status query uses the same device.
    """
    team_binding = None
    engine_type = PlusHarProtocol
    if spec.get("plan") == "team" or context.get("plan") == "team":
        from gss_core.team_payment_protocol import run_team_payment, team_protocol_enabled
        if team_protocol_enabled():
            return run_team_payment(client, context, spec, card=card, billing=billing, read_only=read_only)
        from gss_core.team_har_protocol import TeamHarProtocol, bind_team_spec
        try:
            team_binding = bind_team_spec(context, spec)
        except DomainError as exc:
            return outcome("unknown", har_recovery_stage(context), redact_sensitive(exc.message)[:240], code=str(exc.code))
        engine_type = TeamHarProtocol
    terminal = context.get("har_terminal_result")
    if isinstance(terminal, dict):
        return dict(terminal)
    binding = context.get("plus_token_binding")
    if team_binding is None and binding is not None:
        # Reject changed inputs before account restoration or the final context
        # update can replace the original currency/customer/quote.
        identity = {"plan": str(spec.get("plan") or "plus"),
            "checkout_id": str(context.get("checkout_id") or spec.get("checkout_id") or ""),
            "publishable_key": str(spec.get("publishable_key") or ""),
            "account_id": str(spec.get("account_id") or context.get("account_id") or ""),
            "processor": str(spec.get("processor") or PlusHarProtocol._processor_from_url(
                str(spec.get("checkout_url") or "")) or "openai_llc"),
            "currency": str(spec.get("currency") or "USD").upper()}
        if (not isinstance(binding, dict) or any(binding.get(key) != value for key, value in identity.items())
                or (spec.get("checkout_id") and spec["checkout_id"] != binding.get("checkout_id"))
                or any(context[key] != value for key, value in binding.items() if key in context)):
            return outcome("unknown", har_recovery_stage(context), "Plus 原 CToken 的订单身份或报价发生变化",
                code=str(ErrorCode.CHECKOUT_UPSTREAM_ERROR), intent_status=context.get("har_intent_status"))
    if (context.get("confirmation_token") or context.get("intent_id")) and context.get("har_write_tracking") != 1:
        # Earlier revisions did not persist dispatch boundaries. Missing proof
        # of an unsent operation is not permission to send the operation again.
        context["app_confirmation_started"] = True
        if context.get("intent_id"):
            context["stripe_confirmation_started"] = True
    if context.get("confirmation_token"):
        context["token_started"] = True
    if context.get("intent_id"):
        context["app_confirmation_started"] = True
    recovery_stage = har_recovery_stage(context)
    runtime = context.get("runtime_telemetry") or spec.get("runtime_telemetry")
    if not isinstance(runtime, CheckoutTelemetry):
        runtime = CheckoutTelemetry(str(spec.get("checkout_id") or ""))
    context["runtime_telemetry"] = runtime
    country = str(spec.get("country") or (billing or {}).get("country") or "US").upper()
    device = None
    stored = context.get("har_device")
    if isinstance(stored, dict) and stored:
        device = DeviceProfile.from_dict(stored)
        if isinstance(client, ChatGPTClient):
            client.use_browser_defaults(device.browser_identity())
    try:
        if isinstance(client, ChatGPTClient):
            client.apply_region_defaults(country)
            if not read_only:
                client.preflight_browser()
        restore_account(client, str(spec.get("account_id") or ""))
    except DomainError as exc:
        payload = outcome("unknown", recovery_stage, redact_sensitive(exc.message)[:240],
                          code=str(exc.code), intent_status=context.get("har_intent_status"))
        payload["stage"] = recovery_stage
        return payload
    except Exception as exc:  # noqa: BLE001
        payload = outcome("unknown", recovery_stage, redact_sensitive(str(exc))[:240],
                          intent_status=context.get("har_intent_status"))
        payload["stage"] = recovery_stage
        return payload
    if client.account_id:
        context["account_id"] = client.account_id
    currency = str(spec.get("currency") or "USD").upper()
    engine = engine_type(
        **({"team_terms": spec["team_terms"], "team_context": team_binding} if team_binding is not None else {}),
        plan=str(spec.get("plan") or "plus"),
        client=client,
        session="",
        checkout_url=str(spec.get("checkout_url") or ""),
        checkout_id=str(context.get("checkout_id") or spec.get("checkout_id") or ""),
        publishable_key=str(spec.get("publishable_key") or ""),
        card=card or {},
        billing=billing or {},
        proxy=getattr(client, "proxy", None),
        currency=currency,
        # Pin the device derivation to the country the order was created in;
        # billing may switch to a US address later and must not fork the device.
        fingerprint_country=str(context.get("country") or ""),
        customer_session_client_secret=str(spec.get("customer_session_client_secret") or ""),
        email=str((billing or {}).get("email") or ""),
        country=country,
        account_id=str(client.account_id or spec.get("account_id") or ""),
        device_key=str(getattr(client, "device_id", "") or ""),
        processor=str(spec.get("processor") or ""),
        confirm_return_url=str(spec.get("confirm_return_url") or ""),
        device=device,
        read_only=read_only,
        hcaptcha_token=str(context.get("hcaptcha_token") or ""),
        operation_context=context,
    )
    engine.runtime = runtime
    if context.get("intent_id"):
        engine.intent_id = str(context["intent_id"])
        engine.intent_secret = str(context.get("intent_secret") or "")
    if context.get("confirmation_token"):
        engine.ctoken = str(context["confirmation_token"])
    if context.get("amount_minor") is not None:
        engine.amount_minor = int(context["amount_minor"])
        engine.amount_verified = True
        if team_binding is not None or isinstance(binding, dict):
            engine.expected_amount_minor = engine.amount_minor
    if context.get("intent_return_url"):
        engine.confirm_return_url = str(context["intent_return_url"])
    confirmed_amount = spec.get("expected_amount")
    if confirmed_amount is None:
        confirmed_amount = spec.get("amount")
    try:
        if confirmed_amount is not None:
            engine.expected_amount_minor = _minor(confirmed_amount, currency)
        result = engine.pay()
    except DomainError as exc:
        declined = str(exc.code) == str(ErrorCode.PAYMENT_DECLINED)
        payload = dict(context["har_terminal_result"]) if isinstance(context.get("har_terminal_result"), dict) else outcome(
            "card_declined" if declined else "unknown", engine.stage,
            redact_sensitive(exc.message)[:240], code=str(exc.code), intent_status=context.get("har_intent_status"))
        payload["stage"] = engine.stage
        if engine.mode != "off":
            runtime.result(payload["state"], engine.stage)
        return payload
    except Exception as exc:
        payload = outcome("unknown", engine.stage, redact_sensitive(str(exc))[:240],
                          intent_status=context.get("har_intent_status"))
        payload["stage"] = engine.stage
        if engine.mode != "off":
            runtime.result("unknown", engine.stage)
        return payload
    finally:
        context["har_device"] = engine.device.to_dict()
        if engine.ctoken:
            context["confirmation_token"] = engine.ctoken
        if engine.intent_id:
            context["intent_id"] = engine.intent_id
            context["intent_secret"] = engine.intent_secret
        if engine.amount_verified:
            context["amount_minor"] = engine.amount_minor
            # 税费后的应付额回写给订单视图（HAR 里 UI 也是按税后金额收款）
            context["quoted"] = True
            context["amount"] = Decimal(engine.amount_minor) / _factor(currency)
            context["currency"] = currency
        if engine.customer_id:
            context["customer_id"] = engine.customer_id
        pm = (engine.raw or {}).get("payment_method_id")
        if pm:
            context["payment_method_id"] = pm
        context["har_stage"] = engine.stage
        if engine.confirmed:
            context["app_confirmation_started"] = True
        engine.close()
    payload = outcome_from_payment(result, stage=engine.stage)
    payload["stage"] = engine.stage
    return payload


def har_engine_enabled() -> bool:
    """`GSS_PLUS_ENGINE=legacy` keeps the previous checkout_v2 implementation."""
    return os.environ.get("GSS_PLUS_ENGINE", "har").strip().lower() != "legacy"


class _RecordingSession:
    """Transparent wrapper that dumps every Stripe/ChatGPT exchange.

    Enabled with `GSS_HAR_CAPTURE=/some/dir`; one JSON line per request with the
    status, the form/JSON body that went out and the body that came back.  Card
    data, CVC, emails and bearer/sentinel tokens are masked before writing.
    """

    def __init__(self, inner: Any, sink: Any, label: str) -> None:
        self._inner = inner
        self._sink = sink
        self._label = label

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def _dump(self, method: str, url: str, kwargs: Dict[str, Any], response: Any,
              error: Optional[Exception] = None) -> None:
        if self._sink is None:
            return
        try:
            # Observability is best-effort. Never consume an iterator/stream or
            # let serialization replace a response after a financial write.
            body: Any = ""
            for key in ("content", "data", "json"):
                if key in kwargs and kwargs[key] is not None:
                    body = kwargs[key]
                    break
            if isinstance(body, bytes):
                body = body.decode("utf-8", "replace")
            elif isinstance(body, (dict, list, tuple)):
                body = json.dumps(body, ensure_ascii=False)
            elif not isinstance(body, str):
                body = "<non-text body omitted>"
            if error is not None:
                # Preserve the real exception for the caller. Log its type, not
                # its message, which can contain a URL or upstream credentials.
                status = 0
                text = json.dumps({"transport_error": type(error).__name__})
            else:
                status = int(getattr(response, "status_code", 0) or 0)
                text = str(getattr(response, "text", "") or "")
            self._sink(self._label, method, _mask_capture_url(url), status,
                       _mask_payload(body), _mask_payload(text))
        except Exception:  # noqa: BLE001
            pass

    def _record(self, send: Any, method: str, url: str, kwargs: Dict[str, Any]) -> Any:
        try:
            response = send()
        except Exception as exc:
            self._dump(method, url, kwargs, None, error=exc)
            raise
        self._dump(method, url, kwargs, response)
        return response

    def get(self, url: str, **kwargs: Any) -> Any:
        return self._record(lambda: self._inner.get(url, **kwargs), "GET", url, kwargs)

    def post(self, url: str, **kwargs: Any) -> Any:
        return self._record(lambda: self._inner.post(url, **kwargs), "POST", url, kwargs)

    def request(self, method: str, url: str, **kwargs: Any) -> Any:
        return self._record(lambda: self._inner.request(method, url, **kwargs), method, url, kwargs)


_CAPTURE_PRIVATE = {
    "number", "cardnumber", "pan", "cvc", "cvv", "cvv2", "expmonth", "expyear",
    "email", "name", "phone", "line1", "line2", "city", "postalcode",
    "authorization", "cookie", "setcookie", "password", "passwd", "apikey",
    "clientsecret", "customersessionclientsecret", "accesstoken", "refreshtoken",
    "sessiontoken", "session", "hcaptchatoken", "passivecaptchatoken", "captchatoken",
    "rqdata", "ekey", "sentineltoken", "sentinelsotoken", "openaisentineltoken",
    "openaisentinelsotoken", "confirmtoken", "confirmationtoken", "rvtimestamp",
}
_CAPTURE_BLOBS = {"data", "payload", "content", "body", "requestbody", "responsebody"}
_CAPTURE_PAN = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
_CAPTURE_SECRET = re.compile(r"\b[A-Za-z0-9_]+_secret_[A-Za-z0-9_]+\b")
_CAPTURE_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


def _capture_key_parts(key: Any) -> list[str]:
    value = str(key)
    # Inspect nested form keys regardless of hex casing or an extra encoding
    # layer. Excessively encoded names are opaque rather than trusted.
    for _ in range(3):
        decoded = unquote_plus(value)
        if decoded == value:
            break
        value = decoded
    if "%" in value:
        return ["payload"]
    return [re.sub(r"[^a-z0-9]", "", item.lower())
            for item in re.split(r"[\[\].]+", value) if item]


def _mask_capture_scalar(value: str) -> str:
    clean = redact_sensitive(value)
    clean = _CAPTURE_SECRET.sub("<secret>", clean)
    clean = _CAPTURE_PAN.sub("<pan>", clean)
    return _CAPTURE_EMAIL.sub("<email>", clean)


def _mask_capture_value(key: Any, value: Any, *, path: tuple[str, ...] = (), depth: int = 0) -> Any:
    parts = _capture_key_parts(key) if key != "" else []
    current = path + tuple(parts)
    if (any(part in _CAPTURE_PRIVATE or part.endswith("token") or part.endswith("secret") for part in parts)
            or ("state" in parts and any(part in {"address", "billingdetails", "billing"} for part in current))):
        return "<redacted>"
    if depth >= 32:
        return "<nested value omitted>"
    if isinstance(value, dict):
        return {str(k): _mask_capture_value(k, v, path=current, depth=depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_mask_capture_value("", item, path=current, depth=depth + 1) for item in value]
    if any(part in _CAPTURE_BLOBS for part in parts):
        return "<opaque value omitted>"
    if isinstance(value, str):
        return _mask_capture_scalar(value)
    return value


def _mask_payload(text: str) -> str:
    """Redact a diagnostic copy; unsupported/oversize payloads stay omitted."""
    if not text:
        return text
    if len(text) > 200000:
        return "<oversize payload omitted>"
    try:
        payload = json.loads(text)
    except (ValueError, TypeError):
        payload = None
    if isinstance(payload, (dict, list)):
        return json.dumps(_mask_capture_value("", payload), ensure_ascii=False)
    if isinstance(payload, str):
        return json.dumps("<text value omitted>")
    # Only recognized form syntax is parsed. Unknown text/binary diagnostics
    # can contain an unlabelled CVC or token, so they are not written verbatim.
    if "=" in text and not any(char in text for char in "\r\n"):
        try:
            pairs = parse_qsl(text, keep_blank_values=True, strict_parsing=True, max_num_fields=4096)
            if pairs and all(key and not re.search(r"\s", key) for key, _ in pairs):
                return urlencode([(key, _mask_capture_value(key, value)) for key, value in pairs])
        except (ValueError, TypeError):
            pass
    return "<unstructured payload omitted>"


def _mask_capture_url(url: str) -> str:
    try:
        parts = urlsplit(str(url))
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            return "<url omitted>"
        host = parts.hostname
        if ":" in host:
            host = "[" + host + "]"
        if parts.port is not None:
            host += ":" + str(parts.port)
        query = _mask_payload(parts.query) if parts.query else ""
        return urlunsplit((parts.scheme, host, _mask_capture_scalar(parts.path), query, ""))
    except (ValueError, TypeError):
        return "<url omitted>"


def _capture_sink():
    target = os.environ.get("GSS_HAR_CAPTURE", "").strip()
    if not target:
        return None
    from pathlib import Path

    path = Path(target)
    if path.suffix.lower() in {".jsonl", ".log"}:
        path.parent.mkdir(parents=True, exist_ok=True)
        file = path.open("a", encoding="utf-8")

        def write(label: str, method: str, url: str, status: int, body: str, response: str) -> None:
            file.write(json.dumps({
                "ts": round(time.time(), 3), "label": label, "method": method,
                "url": url, "status": status, "request_body": body, "response_body": response,
            }, ensure_ascii=False) + "\n")
            file.flush()

        return write
    path.mkdir(parents=True, exist_ok=True)

    def write_dir(label: str, method: str, url: str, status: int, body: str, response: str) -> None:
        name = re.sub(r"[^A-Za-z0-9]+", "_", f"{label}_{method}_{url.split('?')[0]}")[:120]
        stamp = f"{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}"
        (path / f"{stamp}_{name}.json").write_text(json.dumps({
            "ts": round(time.time(), 3), "label": label, "method": method, "url": url,
            "status": status, "request_body": body, "response_body": response,
        }, ensure_ascii=False, indent=1), encoding="utf-8")

    return write_dir
