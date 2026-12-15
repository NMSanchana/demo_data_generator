import json
import logging
import time

import httpx

from localedata.apm_modules import swagger_url, call_url
from service import apm_errors
from service.apm_session import clean_header

logger = logging.getLogger(__name__)

_SPEC_CACHE: dict[str, dict] = {}
_SPEC_CACHE_AT: dict[str, float] = {}
SPEC_CACHE_SECONDS = 300
REQUEST_TIMEOUT = 20


async def get_swagger_spec(path_prefix: str, module_name: str, force_refresh: bool = False, api_host: str | None = None) -> dict:
    url = (f"{api_host.rstrip('/')}/{path_prefix}/swagger/{module_name}/swagger.json"
           if api_host else swagger_url(path_prefix, module_name))
    key = url
    now = time.time()
    if (
        not force_refresh
        and key in _SPEC_CACHE
        and (now - _SPEC_CACHE_AT.get(key, 0)) < SPEC_CACHE_SECONDS
    ):
        return _SPEC_CACHE[key]

    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        spec = resp.json()

    _SPEC_CACHE[key] = spec
    _SPEC_CACHE_AT[key] = now
    return spec


def _extract_detail(parsed) -> str | None:
    """APM reports a failure in several shapes: the HTTP-200 envelope (Body.GeneralErrors), the HTTP-400 body
    ({"Message": "One or more errors occurred!", "Errors": {"Field": ["reason"]}}), or plain text. The REAL reason is
    in the details, not in the headline, so everything is read (service/apm_errors.py), shown as plain 'Field: reason'
    pairs, and followed by a plain-language hint when the error is a known kind."""
    text = apm_errors.describe(parsed)
    if text:
        return text
    if isinstance(parsed, str) and parsed.strip():
        return parsed.strip()[:600]
    return None


def business_error(parsed, *, nested=False) -> str | None:
    """Read explicit ERP failure markers, including envelopes inside HTTP 200."""
    if not isinstance(parsed, dict):
        return None
    for key in ("Status", "StatusCode", "statusCode"):
        # A record inside Body can have a domain Status (active/inactive).
        # Only interpret it there when the object is itself an envelope.
        if nested and key == "Status" and not any(k in parsed for k in ("Body", "ResponseObject", "Message", "Errors")):
            continue
        status = parsed.get(key)
        if status is None:
            continue
        success = status is True or (not isinstance(status, bool) and str(status).strip().casefold()
                                    in {"ok", "success", "succeeded", "200", "201", "202", "204"})
        if not success:
            return _extract_detail(parsed) or f"APM {key}={status}"
    if any(parsed.get(key) is False for key in ("ok", "Ok", "success", "Success")):
        return _extract_detail(parsed) or "APM reported failure"
    for key in ("Errors", "errors", "GeneralErrors", "ErrorBody", "ErrorInnerException"):
        if parsed.get(key):
            return _extract_detail(parsed) or "APM returned errors"
    for key in ("Body", "ResponseObject"):
        body = parsed.get(key)
        if isinstance(body, str) and body.strip().startswith("{"):
            try:
                body = json.loads(body)
            except ValueError:
                continue
        if isinstance(body, dict):
            error = business_error(body, nested=True)
            if error:
                return error
    return None


async def execute_save(path_prefix: str, endpoint_path: str, login_header: str, body: dict, api_host: str | None = None) -> dict:
    """POST a single row to a real APM Save* endpoint. Returns
    {"ok", "status_code", "response", "error", "detail", "url"}.

    The Login header is sent exactly as given (only stray newlines removed) and encoded as
    UTF-8 bytes, so a login holding non-ASCII characters (e.g. a user name) cannot crash httpx.
    api_host is the APM server of the chosen target; without it the host from .env is used."""
    url = call_url(path_prefix, endpoint_path, api_host)
    header_value = clean_header(login_header).encode("utf-8")
    logger.info("apm save -> %s  body=%s", url, json.dumps(body, default=str)[:1500])

    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            resp = await client.post(
                url,
                headers={"Login": header_value, "Content-Type": "application/json", "accept": "application/json"},
                json=body,
            )
    except httpx.HTTPError as e:
        logger.warning("apm save failed to connect to %s: %s", url, e)
        return {"ok": False, "status_code": None, "response": None, "error": str(e), "detail": None, "url": url}

    try:
        parsed = resp.json()
    except ValueError:
        parsed = resp.text

    if resp.is_error:
        detail = _extract_detail(parsed)
        logger.warning("apm save HTTP %s from %s: %s", resp.status_code, url, str(parsed)[:1500])
        error = f"HTTP {resp.status_code}" + (f": {detail}" if detail else "")
        return {"ok": False, "status_code": resp.status_code, "response": parsed, "error": error, "detail": detail, "url": url}

    # APM can answer HTTP 200 with a failure code inside its envelope.
    error = business_error(parsed)
    if error:
        return {"ok": False, "status_code": resp.status_code, "response": parsed, "error": error, "detail": error, "url": url}

    logger.info("apm save OK from %s", url)
    return {"ok": True, "status_code": resp.status_code, "response": parsed, "error": None, "detail": None, "url": url}
