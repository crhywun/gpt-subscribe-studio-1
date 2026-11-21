"""Run one password/TOTP login in an isolated, bounded subprocess."""
from __future__ import annotations

import base64
import json
import os
import re
import signal
import subprocess
import sys
from dataclasses import dataclass, field


@dataclass
class LoginAccount:
    email: str
    password: str = field(repr=False)
    totp_secret: str = field(repr=False)


class LoginFailure(RuntimeError):
    def __init__(self, detail: dict):
        self.detail = detail
        super().__init__(str(detail.get("message") or "重登失败"))


def parse_credentials(lines: str) -> list[LoginAccount]:
    accounts = []
    seen = set()
    for line_number, raw in enumerate(str(lines or "").splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        fields = line.split("\t") if "\t" in line else line.split("----") if "----" in line else line.split()
        if len(fields) != 3:
            raise ValueError(f"第 {line_number} 行应为 邮箱、密码、2FA 密钥三列")
        email, password, secret = fields
        email, secret = email.strip().lower(), secret.strip().replace(" ", "").upper()
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email) or not password:
            raise ValueError(f"第 {line_number} 行邮箱或密码为空/格式错误")
        try:
            base64.b32decode(secret + "=" * (-len(secret) % 8))
        except (ValueError, TypeError):
            raise ValueError(f"第 {line_number} 行 2FA 密钥格式错误") from None
        if len(secret) < 16:
            raise ValueError(f"第 {line_number} 行 2FA 密钥过短")
        if email in seen:
            raise ValueError(f"第 {line_number} 行邮箱重复")
        seen.add(email)
        accounts.append(LoginAccount(email, password, secret))
    if not accounts or len(accounts) > 20:
        raise ValueError("每批请输入 1 至 20 个账号")
    return accounts


def run_login(account: LoginAccount, *, proxy: str, country: str, timeout: float = 240) -> dict:
    payload = {"email": account.email, "password": account.password, "totp_secret": account.totp_secret,
               "proxy": proxy, "country": country}
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(path for path in sys.path if path))
    env.update({"TOKENREFRESH_DEBUG_DIR": "", "TOKENREFRESH_SENTINEL_DUMP": "0",
                "TOKENREFRESH_SENTINEL_DUMP_DIR": "", "TOKENREFRESH_FP_FAMILY": "chrome"})
    process = subprocess.Popen([sys.executable, "-m", "gss_core.relogin.worker"],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, env=env, start_new_session=True)
    try:
        stdout, _stderr = process.communicate(json.dumps(payload), timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.communicate()
        raise LoginFailure({"stage": "timeout", "message": "重登超时，请查看出口连接状态"}) from None
    finally:
        payload.clear()
    try:
        result = json.loads(stdout)
    except (ValueError, TypeError):
        raise LoginFailure({"stage": "worker", "message": "重登进程未返回有效结果"}) from None
    if not isinstance(result, dict) or not result.get("ok"):
        raise LoginFailure(result.get("error", {}) if isinstance(result, dict) else {})
    return result
