"""
Logging in to an APM target and keeping the result for as long as APM allows.

Every APM endpoint needs a `Login` header. It is not typed or pasted any more: the person picks a saved target
(service/apm_targets.py), types that user's password, and THIS module

  1. calls the target's APM login (AuthenticateUserNative) with {UserCode, Password, ConnectionName, PushNotificationToken};
  2. reads the login out of APM's answer (an envelope whose Body is a JSON text);
  3. builds the Login header the way APM's own front end does (same fields, secrets left out);
  4. keeps it in memory under a random session id, until the login's own ExpiryTime is over.

The password is used for the one login call and is then gone: it is not stored, not logged, not put in the session.
Sessions live in this process only, so a server restart ends them (the person is asked to connect again).
"""

import json
import logging
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlparse

import httpx

from service import apm_errors

logger = logging.getLogger(__name__)

LOGIN_TIMEOUT = 25
DEFAULT_SESSION_MINUTES = 480       # used when the login does not say how long it lasts
MIN_SESSION_MINUTES = 5
MAX_SESSION_MINUTES = 24 * 60
MAX_SESSIONS = 200


class ApmLoginError(Exception):
    """The login did not work. The message is written for the person (wrong password, server not reachable, ...)."""


# Fields of the login result that APM's own front end passes on in the Login header unchanged.
# (Tokens, the developer keys and the MFA fields are deliberately NOT here.)
_KEPT_FROM_LOGIN = (
    "AdminRights", "CounterOperationId", "UserCode", "DatabaseName", "UserId", "UserPrimaryMailId", "ServerId",
    "RoleId", "AppId", "DeviceId", "WorkOUId", "WorkPeriodId", "WorkPartyBranchId", "WorkStoreId", "Realm",
    "ModeOfOperation", "UserName", "TimeZone", "DatabaseOffset", "DatabaseType", "UserCriteriaConfigId", "ClientId",
    "SourceType", "DateFormat", "CurrencyFormat", "TimeFormat", "QuantityFormat", "IsAdmin", "ServerConfigId",
    "ModeOfWorking", "Geo", "LoginEventLogId", "ServerMachineName", "ServerName", "ServerIP", "ServerUniqueDetails",
    "ServerPopup", "WorkFinanceBookId", "OuCode", "OuName", "LastLoginUsedTime", "ExpiryTime", "GraceTime",
    "ServerConfigOffset", "ServerConfigMaxValue", "TimeZoneId", "TimeZoneDisplayName", "ServiceOffSet",
    "FinalOffSetValue", "TimeZoneIanaId", "IsIpBasedCheckingRequired", "IsForcePasswordChange", "Delimiter",
    "LanguageId", "AttachmentOption", "KeycloakUrl",
)

# Fields the front end adds itself (they are not in the login result). Values copied from a real Login header of
# APM's front end; a target can override any of them (service/apm_targets.py: header_overrides), e.g. BaseUri.
_FRONTEND_DEFAULTS = {
    "SessionId": 0,
    "ValidToTime": "",
    "ValidityOfSession": "",
    "ImgPath": "../images/user/",
    "MachineIP": "192.168.0.1",
    "StartTime": "311145515",
    "FromMailMenuId": "-1",
    "FromMailvalueId": "-1",
    "ModeApplicable": 1,
    "BaseUri": "newserver:81",
    "SelectlistOperationType": 6,
    "ReportBaseUri": "",
    "FEVersion": 4.5,
    "BaseURL": "http://newserver:81/gb4",
    "TempBaseURI": "http://newserver:81/gb4",
    "IsValidationRequired": 1,
    "GB5Enabled": 0,
    "ModeofApplicable": 1,
}


def build_login_header(login: dict, login_url: str, overrides: dict | None = None) -> dict:
    """The Login header (as a dict) for a login result: the identity fields as APM returned them, the fields the front
    end adds, then the target's own overrides."""
    header = {k: login[k] for k in _KEPT_FROM_LOGIN if k in login}
    header.update(_FRONTEND_DEFAULTS)
    if "ServerDate" in login:
        header["LoginServerDate"] = login["ServerDate"]
    tz = login.get("TimeZone")
    if isinstance(tz, (int, float)) and not isinstance(tz, bool):
        header["FETIMEZONEOFFSET"] = -int(tz)
    path = urlparse(login_url).path
    if path and path != "/":
        header["FEUri"] = path
    if overrides:
        header.update(overrides)
    return header


def _why(parsed) -> str | None:
    """APM's own words about a failed login, from whichever place it put them."""
    try:
        text = apm_errors.describe(parsed)
    except Exception:  # noqa: BLE001 -- reading an error must never raise
        text = None
    if text:
        return text
    if isinstance(parsed, dict):
        for key in ("ErrorBody", "ErrorInnerException", "Message", "message"):
            value = parsed.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()[:400]
            if isinstance(value, (dict, list)) and value:
                return json.dumps(value, default=str)[:400]
    if isinstance(parsed, str) and parsed.strip():
        return parsed.strip()[:400]
    return None


def read_login_result(parsed) -> tuple[dict | None, str | None]:
    """(login, None) from APM's login answer, or (None, what went wrong in plain words)."""
    if not isinstance(parsed, dict):
        snippet = parsed.strip()[:200] if isinstance(parsed, str) else ""
        return None, "APM's login answer was not in the expected form" + (f": {snippet}" if snippet else ".")
    status = parsed.get("Status")
    if isinstance(status, int) and not isinstance(status, bool) and status not in (200, 201, 202, 204):
        return None, _why(parsed) or f"APM refused the login (Status {status})."
    body = parsed.get("Body")
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            body = None
    if not isinstance(body, dict) or body.get("UserId") in (None, "") or not body.get("DatabaseName"):
        return None, _why(parsed) or (
            "APM answered, but the login result holds no user or database. "
            "Check the user code, the password and the database name of this target."
        )
    return body, None


async def login(target: dict, password: str) -> tuple[dict, dict]:
    """Log in to a saved target. Returns (login result, Login header dict). Raises ApmLoginError."""
    if not password:
        raise ApmLoginError("Enter the password for this user.")
    url = target["login_url"]
    payload = {
        "UserCode": target["user_code"],
        "Password": password,
        "ConnectionName": target["database_name"],
        "PushNotificationToken": "",
    }
    try:
        async with httpx.AsyncClient(timeout=LOGIN_TIMEOUT) as client:
            resp = await client.post(url, json=payload, headers={"accept": "application/json"})
    except httpx.HTTPError as e:
        logger.warning("apm login: could not reach %s: %s", url, e)
        raise ApmLoginError(f"Could not reach the APM login at {url}: {e}") from None

    try:
        parsed = resp.json()
    except ValueError:
        parsed = resp.text

    if resp.is_error:
        logger.warning("apm login: HTTP %s from %s", resp.status_code, url)
        raise ApmLoginError(f"HTTP {resp.status_code}" + (f": {_why(parsed)}" if _why(parsed) else ""))

    result, problem = read_login_result(parsed)
    if result is None:
        logger.warning("apm login: refused by %s (%s)", url, problem)
        raise ApmLoginError(problem or "The login did not work.")

    header = build_login_header(result, url, target.get("header_overrides"))
    logger.info("apm login OK: target=%r db=%r user=%r", target.get("name"), result.get("DatabaseName"), result.get("UserCode"))
    return result, header


# ------------------------------------------------------------------ sessions

@dataclass
class ApmSession:
    token: str
    target_id: str
    target_name: str
    api_host: str
    database: str | None
    user: str | None
    user_name: str | None
    ou_name: str | None
    header: dict            # the Login header, as the dict row mapping reads its system fields from
    header_text: str        # the same, as the text sent in the Login header of every APM call
    expires_at: float       # epoch seconds


_SESSIONS: dict[str, ApmSession] = {}


def _purge() -> None:
    now = time.time()
    for token in [t for t, s in _SESSIONS.items() if s.expires_at <= now]:
        _SESSIONS.pop(token, None)
    if len(_SESSIONS) > MAX_SESSIONS:
        for token in sorted(_SESSIONS, key=lambda t: _SESSIONS[t].expires_at)[: len(_SESSIONS) - MAX_SESSIONS]:
            _SESSIONS.pop(token, None)


def session_minutes(login: dict) -> int:
    value = login.get("ExpiryTime")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return int(min(MAX_SESSION_MINUTES, max(MIN_SESSION_MINUTES, value)))
    return DEFAULT_SESSION_MINUTES


def create_session(target: dict, login_result: dict, header: dict) -> ApmSession:
    _purge()
    session = ApmSession(
        token=secrets.token_urlsafe(32),
        target_id=target["id"],
        target_name=target["name"],
        api_host=target["api_host"],
        database=login_result.get("DatabaseName"),
        user=login_result.get("UserCode"),
        user_name=(login_result.get("UserName") or "").strip() or None,
        ou_name=login_result.get("OuName"),
        header=header,
        header_text=json.dumps(header, separators=(",", ":"), default=str),
        expires_at=time.time() + session_minutes(login_result) * 60,
    )
    _SESSIONS[session.token] = session
    return session


def get_session(token: str | None) -> ApmSession | None:
    if not token:
        return None
    _purge()
    return _SESSIONS.get(token)


def end_session(token: str | None) -> None:
    if token:
        _SESSIONS.pop(token, None)


def end_sessions_of_target(target_id: str) -> int:
    """A target was edited or deleted: sessions made with the old details end, so nothing keeps using them."""
    tokens = [t for t, s in _SESSIONS.items() if s.target_id == target_id]
    for t in tokens:
        _SESSIONS.pop(t, None)
    return len(tokens)


def summary(session: ApmSession) -> dict:
    return {
        "session_id": session.token,
        "target_id": session.target_id,
        "target_name": session.target_name,
        "database": session.database,
        "user": session.user,
        "user_name": session.user_name,
        "ou_name": session.ou_name,
        "expires_at": datetime.fromtimestamp(session.expires_at, tz=timezone.utc).isoformat(timespec="seconds"),
    }