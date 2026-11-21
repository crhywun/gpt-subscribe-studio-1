"""Password + TOTP login jobs for complete session imports."""
from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from gss_core.countries import is_supported, normalize_country
from ..session_logins import resolve_session, snapshot, start_job

router = APIRouter(prefix="/api/session-logins", tags=["session-logins"])


class LoginBatchIn(BaseModel):
    lines: str = Field(min_length=1, max_length=65536, repr=False)
    country: str = Field(min_length=2, max_length=2)


@router.post("", status_code=202)
def create_login_job(payload: LoginBatchIn):
    country = normalize_country(payload.country)
    if not is_supported(country):
        raise HTTPException(400, "请选择支持的结账地区")
    try:
        return start_job(payload.lines, country)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@router.get("/{job_id}")
def get_login_job(job_id: str):
    try:
        return snapshot(job_id)
    except KeyError:
        raise HTTPException(404, "重登任务不存在或已释放") from None


@router.get("/{job_id}/sessions/{entry_id}")
def get_login_session(job_id: str, entry_id: str):
    try:
        job = snapshot(job_id)
        if not any(entry["id"] == entry_id for entry in job["entries"]):
            raise KeyError(entry_id)
        session = resolve_session(entry_id)
    except KeyError:
        raise HTTPException(404, "重登结果不存在") from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    return JSONResponse({"session": session.session, "session_login_id": entry_id, "country": session.country},
                        headers={"Cache-Control": "no-store"})
