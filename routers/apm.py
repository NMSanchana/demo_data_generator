"""APM targets (where rows can be pushed) and the sessions made by logging in to them.

A target holds no password. Connect logs in with the password typed by the person and returns a session id; the browser
sends that id (X-Apm-Session) with every /save-row, and the server attaches the real Login header to the APM call.
"""

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from service import apm_auth, apm_targets

router = APIRouter(prefix="/apm", tags=["apm"])


class TargetBody(BaseModel):
    name: str = ""
    login_url: str = ""
    api_host: str = ""
    database_name: str = ""
    user_code: str = ""
    header_overrides: dict = Field(default_factory=dict)


class PasswordBody(BaseModel):
    password: str = ""


class ConnectBody(BaseModel):
    target_id: str
    password: str = ""


class DisconnectBody(BaseModel):
    session_id: str = ""


@router.get("/targets", summary="Every saved APM target (no passwords are ever stored)")
async def list_targets() -> dict:
    return {"targets": await apm_targets.list_targets()}


@router.post("/targets", summary="Save a new APM target")
async def create_target(body: TargetBody) -> dict:
    try:
        return await apm_targets.create_target(body.model_dump())
    except apm_targets.TargetError as e:
        raise HTTPException(status_code=400, detail=str(e))


# POST (not PUT): the API's CORS settings allow GET, POST and DELETE.
@router.post("/targets/{target_id}", summary="Change a saved APM target")
async def update_target(target_id: str, body: TargetBody) -> dict:
    try:
        updated = await apm_targets.update_target(target_id, body.model_dump())
    except apm_targets.TargetError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if updated is None:
        raise HTTPException(status_code=404, detail="That APM target no longer exists.")
    apm_auth.end_sessions_of_target(target_id)  # connections made with the old details end
    return updated


@router.delete("/targets/{target_id}", summary="Delete a saved APM target (data already pushed to APM is not touched)")
async def delete_target(target_id: str) -> dict:
    if not await apm_targets.delete_target(target_id):
        raise HTTPException(status_code=404, detail="That APM target no longer exists.")
    apm_auth.end_sessions_of_target(target_id)
    return {"deleted": True}


@router.post("/targets/{target_id}/test", summary="Try the login of a target. Nothing is kept: no session, no password")
async def test_target(target_id: str, body: PasswordBody) -> dict:
    target = await apm_targets.get_target(target_id)
    if target is None:
        raise HTTPException(status_code=404, detail="That APM target no longer exists.")
    try:
        login_result, header = await apm_auth.login(target, body.password)
    except apm_auth.ApmLoginError as e:
        return {"ok": False, "error": str(e)}
    return {
        "ok": True,
        "database": login_result.get("DatabaseName"),
        "user": login_result.get("UserCode"),
        "user_name": (login_result.get("UserName") or "").strip() or None,
        "ou_name": login_result.get("OuName"),
        "valid_minutes": apm_auth.session_minutes(login_result),
        "header_fields": len(header),
    }


@router.post("/connect", summary="Log in to a saved target with the user's password and start a push session")
async def connect(body: ConnectBody) -> dict:
    target = await apm_targets.get_target(body.target_id)
    if target is None:
        raise HTTPException(status_code=404, detail="That APM target no longer exists.")
    try:
        login_result, header = await apm_auth.login(target, body.password)
    except apm_auth.ApmLoginError as e:
        return {"ok": False, "error": str(e)}
    session = apm_auth.create_session(target, login_result, header)
    return {"ok": True, "session": apm_auth.summary(session)}


@router.post("/disconnect", summary="End a push session")
async def disconnect(body: DisconnectBody) -> dict:
    apm_auth.end_session(body.session_id)
    return {"ok": True}


@router.get("/session", summary="Is this push session still alive? (send it in the X-Apm-Session header)")
async def session_status(x_apm_session: str | None = Header(default=None)) -> dict:
    session = apm_auth.get_session(x_apm_session)
    if session is None:
        return {"active": False}
    return {"active": True, "session": apm_auth.summary(session)}