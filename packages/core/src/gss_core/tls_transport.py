"""HTTP compatibility adapter for tls_client.

The preset name exposed to callers is retained for compatibility. Mapping a
preset does not establish byte-for-byte equivalence to a captured browser.
"""
from __future__ import annotations

from collections.abc import Iterator, Mapping, MutableMapping
import math
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

from tls_client import Session as TlsClientSession


class Response:
    """Materialized response exposing the fields used by HTTP callers."""

    def __init__(self, inner: Any) -> None:
        self.status_code = inner.status_code
        self.headers = inner.headers
        self.text = inner.text
        self.content = inner.content if isinstance(inner.content, bytes) else inner.text.encode()
        self.url = inner.url
        self.cookies = getattr(inner, "cookies", None)
        self.history = getattr(inner, "history", [])
        self._inner = inner

    def json(self) -> Any:
        import json
        return json.loads(self.text)

    def close(self) -> None:
        close = getattr(self._inner, "close", None)
        if callable(close):
            close()


def _qa_mode() -> bool:
    import os
    return os.environ.get("GSS_USE_FAKE", "").strip() == "1" or \
           os.environ.get("GSS_TLS_TRANSPORT", "").strip().lower() == "off"


class Session:
    """Adapter for the subset of curl_cffi Session used by this project."""

    def __init__(self, *, impersonate: str = "chrome150", timeout: float = 30.0,
                 default_headers: bool = False, proxy: str = "",
                 curl_options: Optional[Dict[int, Any]] = None,
                 curl_infos: Any = None, trust_env: bool = False, **kwargs: Any) -> None:
        if _qa_mode():
            raise ImportError("tls_transport disabled by fake mode or GSS_TLS_TRANSPORT=off")
        self._timeout = self._validate_timeout(timeout)
        proxy_str = str(proxy or "").strip()
        if not proxy_str and curl_options:
            for key, value in curl_options.items():
                # CURLOPT_PROXY is 10004; 10002 is CURLOPT_URL.
                if key == 10004 or str(key) == "CURLOPT_PROXY":
                    proxy_str = str(value or "").strip()
        self._client = TlsClientSession(client_identifier=self._map_impersonate(impersonate))
        self._client.timeout_seconds = self._timeout
        if not default_headers:
            self._client.headers.clear()
        if proxy_str:
            self._client.proxies = {"http": proxy_str, "https": proxy_str}
        self.headers = _HeaderProxy(self._client)
        self.cookies = _CookieProxy(self._client)
        self.trust_env = False
        self._impersonate_original = impersonate
        self.curl_options = dict(curl_options or {})
        self._closed = False

    @staticmethod
    def _validate_timeout(value: Any) -> float:
        timeout = float(value)
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be a finite positive number")
        return timeout

    def set_cookies(self, url: str, cookies: Mapping[str, str]) -> None:
        domain = urlsplit(url).hostname or ""
        for name, value in cookies.items():
            self.cookies.set(str(name), value, domain=domain, path="/")

    def set_cookie(self, name: str, value: str, **kwargs: Any) -> None:
        self.cookies.set(name, value, **kwargs)

    @staticmethod
    def _map_impersonate(impersonate: str) -> str:
        """Retain the existing preset mapping; this is not capture validation."""
        mapping = {
            "chrome150": "chrome_152",
            "chrome152": "chrome_152",
            "chrome146": "chrome_146",
            "chrome145": "chrome_146",
            "chrome142": "chrome_152",
            "chrome136": "chrome_152",
            "chrome133a": "chrome_133",
            "chrome133": "chrome_133",
            "firefox147": "chrome_152",
            "firefox144": "chrome_152",
        }
        return mapping.get(str(impersonate), "chrome_152")

    def set(self, key: str, value: str) -> None:
        self.headers[key] = value

    def _build_kwargs(self, kwargs: Dict[str, Any]) -> Dict[str, Any]:
        if self._closed:
            raise RuntimeError("Session is closed")
        timeout = kwargs.get("timeout")
        if timeout is None:
            timeout = kwargs.get("timeout_seconds", self._timeout)
        out: Dict[str, Any] = {"timeout_seconds": self._validate_timeout(timeout)}
        # The native session owns default headers and its scoped cookie jar.
        # Keep None header values so the backend can remove headers per request.
        headers = kwargs.get("headers")
        if headers is not None:
            out["headers"] = {str(key): None if value is None else str(value)
                              for key, value in headers.items()}
        if kwargs.get("json") is not None:
            out["json"] = kwargs["json"]
        data = kwargs.get("data")
        if data is None:
            data = kwargs.get("content")
        if data is not None:
            out["data"] = data
        for key in ("params", "cookies", "allow_redirects", "proxy", "files"):
            if key in kwargs and kwargs[key] is not None:
                out[key] = kwargs[key]
        if "verify" in kwargs:
            out["insecure_skip_verify"] = kwargs["verify"] is False
        return out

    def get(self, url: str, **kwargs: Any) -> Response:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> Response:
        return self.request("POST", url, **kwargs)

    def request(self, method: str, url: str, **kwargs: Any) -> Response:
        clean = self._build_kwargs(kwargs)
        method_upper = method.upper()
        if method_upper in {"GET", "HEAD"}:
            clean.pop("data", None)
            clean.pop("json", None)
        return Response(self._client.execute_request(method=method_upper, url=url, **clean))

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._client.close()

    def __enter__(self) -> "Session":
        if self._closed:
            raise RuntimeError("Session is closed")
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    @property
    def impersonate(self) -> str:
        return self._impersonate_original


class _HeaderProxy(MutableMapping[str, Any]):
    """Case-insensitive mapping backed by the headers actually sent."""

    def __init__(self, client: Any) -> None:
        self._store = client.headers

    def __getitem__(self, key: str) -> Any:
        return self._store[str(key).lower()]

    def __setitem__(self, key: str, value: Any) -> None:
        self._store[str(key).lower()] = value

    def __delitem__(self, key: str) -> None:
        del self._store[str(key).lower()]

    def __iter__(self) -> Iterator[str]:
        return iter(self._store)

    def __len__(self) -> int:
        return len(self._store)

    def clear(self) -> None:
        self._store.clear()


class _CookieProxy:
    """Mapping-style access to the backend's domain/path-aware cookie jar."""

    def __init__(self, client: Any) -> None:
        self._client = client

    def set(self, name: str, value: Optional[str], **kwargs: Any) -> None:
        self._client.cookies.set(str(name), None if value is None else str(value), **kwargs)

    def update(self, mapping: Mapping[str, str]) -> None:
        self._client.cookies.update(mapping)

    def get(self, name: str, default: Any = None, **kwargs: Any) -> Any:
        return self._client.cookies.get(name, default, **kwargs)

    def get_dict(self, **kwargs: Any) -> Dict[str, str]:
        return self._client.cookies.get_dict(**kwargs)

    def delete(self, name: str, domain: Optional[str] = None, path: Optional[str] = None) -> None:
        jar = self._client.cookies
        for cookie in list(jar):
            if (cookie.name == name and (domain is None or cookie.domain == domain)
                    and (path is None or cookie.path == path)):
                jar.clear(cookie.domain, cookie.path, cookie.name)

    def clear(self, **kwargs: Any) -> None:
        self._client.cookies.clear(**kwargs)

    def __contains__(self, name: str) -> bool:
        return name in self._client.cookies

    def __getitem__(self, name: str) -> str:
        return self._client.cookies[name]

    def __setitem__(self, name: str, value: Optional[str]) -> None:
        self.set(name, value)

    def __delitem__(self, name: str) -> None:
        self.delete(name)

    def keys(self):
        return self._client.cookies.keys()

    def items(self):
        return self._client.cookies.items()

    def __iter__(self) -> Iterator[str]:
        return iter(self.keys())

    def __len__(self) -> int:
        return len(self._client.cookies)
