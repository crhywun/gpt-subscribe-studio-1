"""Bounded password/TOTP jobs and private in-memory session handoff."""
from __future__ import annotations

import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from gss_core.proxies import align_proxy_region, configured_proxy, session_proxy
from gss_core.relogin.client import LoginAccount, LoginFailure, parse_credentials, run_login


@dataclass
class SessionLogin:
    session: str = field(repr=False)
    proxy: str = field(repr=False)
    country: str
    expires_at: float


_LOCK = threading.RLock()
_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="session-login")
_JOBS: dict[str, dict] = {}
_SESSIONS: dict[str, SessionLogin] = {}
_TTL = 3600


def _purge():
    now = time.time()
    for key in list(_SESSIONS):
        if _SESSIONS[key].expires_at < now:
            del _SESSIONS[key]
    for key in list(_JOBS):
        if _JOBS[key]["state"] == "completed" and _JOBS[key]["updated_at"] + _TTL < now:
            del _JOBS[key]


def start_job(lines: str, country: str) -> dict:
    accounts = parse_credentials(lines)
    with _LOCK:
        _purge()
        if any(job["state"] == "running" for job in _JOBS.values()):
            raise ValueError("当前重登任务仍在运行，请等待本批完成")
        job_id = str(uuid.uuid4())
        entries = [{"id": str(uuid.uuid4()), "email": account.email, "state": "queued", "message": "排队",
                    "session_ready": False, "fingerprint": None} for account in accounts]
        _JOBS[job_id] = {"id": job_id, "state": "running", "country": country,
                         "created_at": time.time(), "updated_at": time.time(), "entries": entries}
        for entry, account in zip(entries, accounts):
            _POOL.submit(_run_account, job_id, entry["id"], account, country)
        return snapshot(job_id)


def _run_account(job_id: str, entry_id: str, account: LoginAccount, country: str):
    with _LOCK:
        entry = next(item for item in _JOBS[job_id]["entries"] if item["id"] == entry_id)
        entry.update(state="running", message="正在登录并验证 2FA")
    try:
        proxy = align_proxy_region(session_proxy("checkout", country) or configured_proxy("checkout"), country) or ""
        result = run_login(account, proxy=proxy, country=country)
        with _LOCK:
            _SESSIONS[entry_id] = SessionLogin(result["session"], proxy, country, time.time() + _TTL)
            fingerprint = result.get("fingerprint") or {}
            entry.update(state="succeeded", message="已取得 session 和登录指纹", session_ready=True,
                         seconds=result.get("seconds"), fingerprint={name: fingerprint[name] for name in
                         ("ua", "locale", "timezone", "screen_w", "screen_h", "dpr") if name in fingerprint},
                         requests=result.get("requests", []))
    except LoginFailure as exc:
        with _LOCK:
            entry.update(state="failed", message=str(exc), error=dict(exc.detail))
    except Exception as exc:
        with _LOCK:
            entry.update(state="failed", message="重登运行中断", error={"stage": "runtime", "error_type": type(exc).__name__})
    finally:
        account.password = ""
        account.totp_secret = ""
        with _LOCK:
            job = _JOBS[job_id]
            job["updated_at"] = time.time()
            if all(item["state"] in {"succeeded", "failed"} for item in job["entries"]):
                job["state"] = "completed"


def snapshot(job_id: str) -> dict:
    with _LOCK:
        _purge()
        job = _JOBS.get(job_id)
        if job is None:
            raise KeyError(job_id)
        return {**job, "entries": [{**entry, "session_ready": entry["id"] in _SESSIONS} for entry in job["entries"]]}


def resolve_session(entry_id: str, country: str = "") -> SessionLogin:
    with _LOCK:
        _purge()
        session = _SESSIONS.get(entry_id)
        if session is None:
            raise ValueError("重登结果已释放，请重新获取 session")
        if country and session.country != country:
            raise ValueError(f"本次重登使用 {session.country} 出口，请选择相同结账地区或重新重登")
        return session
