"""Passive token service using browser settings supplied with the session."""
from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional
from urllib.parse import unquote, urlsplit

PORT = int(os.environ.get("GSS_LLM_SOLVER_PORT", "8197"))
BIND = os.environ.get("GSS_LLM_SOLVER_BIND", "0.0.0.0")
CHROME = os.environ.get("GSS_CHROME_PATH", "/usr/bin/google-chrome")

LOCK = threading.Lock()

PAGE = """<!doctype html><html><head><meta charset="utf-8"></head>
<body style="margin:0;padding:20px;background:#fff"><div id="hc"></div></body></html>"""


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def proxy_cfg(url: str) -> Optional[Dict[str, str]]:
    if not url:
        return None
    u = urlsplit(url)
    if not u.hostname:
        return None
    cfg = {"server": f"{u.scheme or 'http'}://{u.hostname}:{u.port or 3010}"}
    if u.username:
        cfg["username"] = unquote(u.username)
        cfg["password"] = unquote(u.password or "")
    return cfg






def browser_context_options(identity: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Use recorded context settings supplied by the protocol client."""
    identity = identity or {}
    options: Dict[str, Any] = {"viewport": {"width": 1280, "height": 900}}
    for source, target in (("ua", "user_agent"), ("locale", "locale"), ("timezone", "timezone_id")):
        value = identity.get(source)
        if isinstance(value, str) and value:
            options[target] = value
    def dimension(name: str, fallback: int) -> int:
        value = identity.get(name)
        return int(value) if isinstance(value, (int, float)) and 1 <= value <= 20000 else fallback
    if identity.get("screen_w") and identity.get("screen_h"):
        width, height = dimension("screen_w", 1280), dimension("screen_h", 900)
        options["screen"] = {"width": width, "height": height}
        options["viewport"] = {"width": min(width, 1280), "height": min(height, 900)}
    options["viewport"]["width"] = dimension("viewport_w", options["viewport"]["width"])
    options["viewport"]["height"] = dimension("viewport_h", options["viewport"]["height"])
    scale = identity.get("dpr")
    if isinstance(scale, (int, float)) and 0.1 <= scale <= 10:
        options["device_scale_factor"] = scale
    headers = {key: str(value) for key, value in (identity.get("client_hints") or {}).items()
               if key.startswith("sec-ch-ua")}
    if identity.get("accept_language"):
        headers["Accept-Language"] = str(identity["accept_language"])
    if headers:
        options["extra_http_headers"] = headers
    return options


async def apply_browser_identity(context, page, identity: Optional[Dict[str, Any]] = None) -> None:
    """Apply recorded UA metadata and language order with the browser's CDP API."""
    identity = identity or {}
    ua = str(identity.get("ua") or "")
    if not ua:
        return
    params: Dict[str, Any] = {"userAgent": ua}
    if identity.get("platform"):
        params["platform"] = str(identity["platform"])
    languages = identity.get("languages")
    if isinstance(languages, list) and languages:
        params["acceptLanguage"] = ",".join(str(value) for value in languages)
    elif identity.get("locale"):
        params["acceptLanguage"] = str(identity["locale"])
    hints = identity.get("client_hints") or {}
    if hints.get("sec-ch-ua"):
        metadata: Dict[str, Any] = {
            "platform": str(hints.get("sec-ch-ua-platform") or "").strip('"'),
            "platformVersion": str(hints.get("sec-ch-ua-platform-version") or "").strip('"'),
            "architecture": str(hints.get("sec-ch-ua-arch") or "").strip('"'),
            "model": str(hints.get("sec-ch-ua-model") or "").strip('"'),
            "mobile": hints.get("sec-ch-ua-mobile") == "?1",
        }
        for header, field in (("sec-ch-ua", "brands"), ("sec-ch-ua-full-version-list", "fullVersionList")):
            if hints.get(header):
                metadata[field] = [{"brand": brand, "version": version}
                                   for brand, version in re.findall(r'"([^"]+)";\s*v="([^"]+)"', str(hints[header]))]
        for header, field in (("sec-ch-ua-full-version", "fullVersion"), ("sec-ch-ua-bitness", "bitness")):
            if hints.get(header):
                metadata[field] = str(hints[header]).strip('"')
        params["userAgentMetadata"] = metadata
    session = await context.new_cdp_session(page)
    await session.send("Network.setUserAgentOverride", params)


async def solve_passive(sitekey: str, rqdata: str, proxy: str, host: str,
                        identity: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """只做被动验证（invisible），不答题。

    HAR 里 Stripe 的 hCaptcha 是 pd:0 被动模式：渲染 invisible 组件后
    直接拿到 P1_ 令牌，没有任何 challenge 交互。
    """
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            executable_path=CHROME, headless=False,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--window-size=1280,900"],
        )
        ctx = await browser.new_context(proxy=proxy_cfg(proxy), **browser_context_options(identity))
        page = await ctx.new_page()
        try:
            await apply_browser_identity(ctx, page, identity)
            ok = False
            for attempt in range(3):
                try:
                    await page.goto("https://example.com", wait_until="domcontentloaded",
                                    timeout=45000)
                    await page.set_content(PAGE, wait_until="load")
                    ok = True
                    break
                except Exception as exc:  # noqa: BLE001
                    log(f"   页面加载失败({attempt+1}/3): {str(exc)[:70]}")
                    await page.wait_for_timeout(2500)
            if not ok:
                return {"error": "page_load_failed"}

            await page.add_script_tag(
                url="https://js.hcaptcha.com/1/api.js?render=explicit&enterprise=1")
            for _ in range(120):
                try:
                    if await page.evaluate("typeof window.hcaptcha !== 'undefined'"):
                        break
                except Exception:
                    pass
                await page.wait_for_timeout(200)
            else:
                return {"error": "api_js_not_loaded"}

            widget = await page.evaluate(
                """([sk, rq, hst]) => {
                     window.__token = '';
                     window.__err = '';
                     return hcaptcha.render('hc', {
                       sitekey: sk, size: 'invisible', host: hst || 'b.stripecdn.com',
                       rqdata: rq || undefined,
                       callback: (t) => { window.__token = t || ''; },
                       'error-callback': (e) => { window.__err = String(e || 'error'); },
                     });
                   }""", [sitekey, rqdata, host])
            try:
                await page.evaluate("(id) => hcaptcha.execute(id)", widget)
            except Exception as exc:  # noqa: BLE001
                log(f"   execute 失败: {str(exc)[:70]}")

            for _ in range(120):  # 最多等 60s
                token = await page.evaluate("window.__token || ''")
                if token:
                    log(f"   被动令牌 len={len(token)}")
                    return {"token": token, "mode": "passive"}
                err = await page.evaluate("window.__err || ''")
                if err:
                    return {"error": f"hcaptcha_error:{err[:80]}"}
                await page.wait_for_timeout(500)
            return {"error": "passive_timeout"}
        finally:
            await browser.close()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # noqa: D401
        log(f"{self.address_string()} {fmt % args}")

    def _send(self, code: int, payload: Dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            return self._send(200, {"ok": True, "mode": "passive"})
        self._send(404, {"error": "not_found"})

    def _allowed(self) -> bool:
        """只接受内网来源（容器经 docker bridge 访问）。"""
        ip = str(self.client_address[0] or "")
        return ip.startswith(("127.", "10.", "172.", "192.168.", "::1"))

    def do_POST(self):
        if not self._allowed():
            return self._send(403, {"error": "forbidden"})
        if self.path != "/solve":
            return self._send(404, {"error": "not_found"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self._send(400, {"error": "bad_json"})
        sitekey = str(body.get("sitekey") or "")
        rqdata = str(body.get("rqdata") or "")
        proxy = str(body.get("proxy") or "")
        host = str(body.get("host") or "b.stripecdn.com")
        if not sitekey:
            return self._send(400, {"error": "need_sitekey"})
        if not LOCK.acquire(timeout=240):
            return self._send(429, {"error": "busy"})
        try:
            out = asyncio.run(solve_passive(sitekey, rqdata, proxy, host, identity=body))
        except Exception as exc:  # noqa: BLE001
            out = {"error": f"exception:{str(exc)[:160]}"}
        finally:
            LOCK.release()
        return self._send(200, out)


def main() -> None:
    log(f"passive hCaptcha solver listening on {BIND}:{PORT}（仅内网来源）")
    ThreadingHTTPServer((BIND, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
