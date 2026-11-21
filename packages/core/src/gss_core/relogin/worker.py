"""Private subprocess protocol: credentials on stdin; one result on stdout."""
from __future__ import annotations

import base64
import contextlib
import io
import json
import re
import sys
import time
from urllib.parse import urlsplit


class Discard(io.TextIOBase):
    def write(self, text):
        return len(text)
    def flush(self):
        pass


class Observer:
    def __init__(self):
        self.requests = []
        self.last_path = ""
        self.last_status = 0

    def check(self):
        pass

    def wrap_session(self, session):
        observer = self
        class ObservedSession:
            def __getattr__(self, name):
                return getattr(session, name)
            def _call(self, method, *args, **kwargs):
                index = 1 if method == "request" else 0
                url = args[index] if len(args) > index else kwargs.get("url", "")
                observer.last_path = urlsplit(str(url)).path
                observer.last_status = 0
                response = getattr(session, method)(*args, **kwargs)
                observer.last_status = int(getattr(response, "status_code", 0) or 0)
                observer.requests.append({"method": method.upper(), "path": observer.last_path,
                                          "status": observer.last_status})
                return response
            def get(self, *args, **kwargs):
                return self._call("get", *args, **kwargs)
            def post(self, *args, **kwargs):
                return self._call("post", *args, **kwargs)
            def request(self, method, *args, **kwargs):
                return self._call("request", method, *args, **kwargs)
        return ObservedSession()


def jwt_email(token):
    try:
        part = token.split(".")[1]
        payload = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        profile = payload.get("https://api.openai.com/profile") or {}
        return str(payload.get("email") or profile.get("email") or "").lower()
    except (ValueError, TypeError, IndexError, AttributeError):
        return ""


def safe_error(exc, observer):
    text = str(exc)
    status_match = re.search(r"HTTP[= :]+([1-5][0-9]{2})", text, re.I)
    status = int(status_match.group(1)) if status_match else observer.last_status
    path = observer.last_path
    stage = "mfa" if "/mfa/" in path else "password" if "/password/" in path else "authorize" if "authorize" in text.lower() else "session" if "/api/auth/session" in path else "login"
    if "browser_challenge" in text:
        message = "登录授权页返回浏览器验证挑战"
    elif "without AT/ST" in text or "完整会话" in text:
        stage, message = "session_export", "登录后未取得包含 accessToken 和 session cookie 的完整会话"
    elif "账号不一致" in text:
        stage, message = "account_mismatch", "登录返回的账号与输入邮箱不一致"
    else:
        labels = {"mfa": "2FA 验证", "password": "密码验证", "authorize": "登录授权", "session": "读取 session", "login": "重登"}
        message = labels[stage] + (f"接口返回 HTTP {status}" if status else "连接或运行中断")
    return {"stage": stage, "message": message, "http_status": status, "endpoint": path,
            "error_type": type(exc).__name__}


def execute(data):
    from .protocol import login_with_password_totp
    observer = Observer()
    started = time.monotonic()
    try:
        tokens = login_with_password_totp(data["email"], password=data["password"],
                                          totp_secret=data["totp_secret"], proxy=data.get("proxy", ""),
                                          profile_region=data.get("country", "JP"),
                                          log=lambda message: None, checkpoint=observer)
        access = str(tokens.get("access_token") or "")
        session_token = str(tokens.get("st") or "")
        if not access or not session_token:
            raise RuntimeError("登录后缺少完整会话")
        actual_email = jwt_email(access)
        if actual_email and actual_email != str(data["email"]).lower():
            raise RuntimeError("登录返回账号不一致")
        cookies = [item for item in tokens.get("cookies", [])
                   if str(item.get("domain") or "").lstrip(".").lower() == "chatgpt.com"]
        did = next((str(item["value"]) for item in cookies if item.get("name") == "oai-did"),
                   str(tokens.get("device_id") or ""))
        fingerprint = dict(tokens.get("fingerprint") or {})
        fingerprint["device_id"] = did
        bundle = {"accessToken": access, "sessionToken": session_token, "cookies": cookies,
                  "deviceId": did, "sessionId": str(tokens.get("session_id") or ""),
                  "fingerprint": fingerprint}
        return {"ok": True, "email": data["email"], "session": json.dumps(bundle, ensure_ascii=False),
                "fingerprint": fingerprint, "seconds": round(time.monotonic()-started, 1),
                "requests": observer.requests[-100:]}
    except Exception as exc:
        return {"ok": False, "email": data.get("email", ""), "error": safe_error(exc, observer),
                "seconds": round(time.monotonic()-started, 1), "requests": observer.requests[-100:]}
    finally:
        data.clear()


def main():
    data = json.load(sys.stdin)
    with contextlib.redirect_stdout(Discard()), contextlib.redirect_stderr(Discard()):
        result = execute(data)
    sys.stdout.write(json.dumps(result, ensure_ascii=False))
    sys.stdout.flush()


if __name__ == "__main__":
    main()
