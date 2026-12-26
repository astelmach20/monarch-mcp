import asyncio
import base64
import hashlib
import hmac
import logging
import os
import struct
import tempfile
import time
from calendar import monthrange
from datetime import date
from email.utils import parsedate_to_datetime
from io import StringIO

import httpx
from dotenv import dotenv_values
from dotenv.parser import parse_stream

from tools.token_cache import TokenCache
from tools.web_session import WebSession, cookie_value

GRAPHQL_URL = "https://api.monarch.com/graphql"
CSRF_URL = "https://api.monarch.com/auth/csrf/"
LOGIN_URL = "https://api.monarch.com/auth/web/login/"

_seed = os.getenv("MONARCH_TOKEN", "")
_path = os.getenv("MONARCH_TOKEN_CACHE")
_cache = TokenCache(_path, os.getenv("MONARCH_EMAIL", ""), _seed) if _path else None
_initial = _cache.load(_seed) if _cache else _seed
_state = {"token": _initial if WebSession.decode(_initial) else _seed}


def _base_headers() -> dict:
    return {
        "referer": "https://app.monarch.com/",
        "content-type": "application/json",
        "monarch-client": "monarch-mcp-server",
        "monarch-client-version": "v1.0.7380",
        "client-platform": "web",
        "origin": "https://app.monarch.com",
    }


def _headers() -> dict:
    session = WebSession.decode(_state["token"])
    if session is None or session.expired:
        raise ExpiredToken("Monarch sign-in required")
    return {**_base_headers(), **session.headers()}


def _totp() -> str | None:
    secret = os.environ.get("MONARCH_TOTP_SECRET", "")
    if not secret:
        return None
    key = base64.b32decode(secret.upper())
    msg = struct.pack(">Q", int(time.time()) // 30)
    h = hmac.new(key, msg, hashlib.sha1).digest()
    offset = h[-1] & 0xF
    code = (struct.unpack(">I", h[offset : offset + 4])[0] & 0x7FFFFFFF) % 1_000_000
    return f"{code:06d}"


log = logging.getLogger(__name__)
log.setLevel(logging.INFO)
_auth_lock = asyncio.Lock()
_generation = 0
_last_manual_login = 0
_auth_until = 0.0
_retry_until = 0.0
_COOLDOWN = 60
_MAX_WAIT = 8


class MonarchError(RuntimeError):
    """Only fixed messages and numeric statuses may reach tool callers."""


def _retry_after(response: httpx.Response) -> float:
    value = response.headers.get("Retry-After", "").strip()
    if not value:
        return 0
    try:
        if value.isascii() and value.isdigit():
            return float(value)
        return max(0, parsedate_to_datetime(value).timestamp() - time.time())
    except (ValueError, TypeError, OverflowError, OSError):
        return 0


def _signals(data: dict) -> set[str]:
    errors = data.get("errors")
    items = [data, *(errors if isinstance(errors, list) else [])]
    result = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        for obj in (item, item.get("extensions")):
            if isinstance(obj, dict):
                for key in ("code", "error", "detail", "message"):
                    value = obj.get(key)
                    if isinstance(value, str):
                        result.add(
                            value.strip()
                            .rstrip(".")
                            .upper()
                            .replace(" ", "_")
                            .replace("-", "_")
                        )
    return result


class RetryCooldown(MonarchError):
    pass


def _check_account(started):
    if started < _last_manual_login:
        raise MonarchError("Monarch account changed during request")


async def _post(client, url, headers, body, *, read=False):
    global _retry_until
    started = _generation
    endpoint = {LOGIN_URL: "login", CSRF_URL: "csrf", GRAPHQL_URL: "graphql"}[url]
    for attempt in range(3):
        _check_account(started)
        if time.monotonic() < _retry_until:
            raise RetryCooldown("Monarch Retry-After cooldown active")
        try:
            if url == CSRF_URL:
                resp = await client.get(url, headers=headers, timeout=30)
            else:
                resp = await client.post(url, headers=headers, json=body, timeout=30)
        except httpx.RequestError:
            log.warning(
                "monarch.transport_failure endpoint=%s attempt=%d",
                endpoint,
                attempt + 1,
            )
            if read and attempt < 2:
                await asyncio.sleep(2**attempt)
                continue
            raise MonarchError("Temporary Monarch transport failure") from None

        _check_account(started)
        status = resp.status_code
        try:
            data = resp.json()
        except ValueError:
            data = None
        signals = _signals(data) if isinstance(data, dict) else set()
        limited = status == 429 or bool(
            signals & {"RATE_LIMITED", "RATE_LIMIT_EXCEEDED", "TOO_MANY_REQUESTS"}
        )
        delay = _retry_after(resp)
        if not resp.is_success or limited:
            log.warning(
                "monarch.response endpoint=%s status=%d attempt=%d retry_after_s=%.1f",
                endpoint,
                status,
                attempt + 1,
                delay,
            )
        if delay and (not resp.is_success or limited):
            _retry_until = max(_retry_until, time.monotonic() + delay)
        # GraphQL can report field errors after a write has committed.
        if (
            url == GRAPHQL_URL
            and not read
            and isinstance(data, dict)
            and resp.is_success
            and isinstance(data.get("data"), dict)
            and any(value is not None for value in data["data"].values())
        ):
            return data
        if limited or status >= 500 or status == 408:
            if read and attempt < 2 and delay <= _MAX_WAIT:
                log.info(
                    "monarch.retry endpoint=%s delay_s=%.1f",
                    endpoint,
                    max(delay, 2**attempt),
                )
                await asyncio.sleep(max(delay, 2**attempt))
                continue
            reason = "rate limited" if limited else "temporary upstream failure"
            raise MonarchError(f"Monarch {reason} (HTTP {status})")

        if status in (200, 400, 401, 403) and (
            signals
            & {
                "MFA_REQUIRED",
                "MFA_IS_REQUIRED_TO_PROCEED",
                "TOTP_REQUIRED",
                "MULTI_FACTOR_AUTHENTICATION_REQUIRED",
                "MULTI_FACTOR_AUTH_REQUIRED",
                "MULTIFACTOR_AUTH_REQUIRED",
                "MULTIFACTOR_AUTHENTICATION_REQUIRED",
            }
            or isinstance(data, dict)
            and (data.get("mfa_required") is True or data.get("mfaRequired") is True)
        ):
            log.info("monarch.mfa_required endpoint=%s", endpoint)
            raise MFARequired("Monarch MFA required")

        if (
            url == GRAPHQL_URL
            and not read
            and status in (401, 403)
            and isinstance(data, dict)
            and "data" in data
        ):
            raise MonarchError(
                "Monarch mutation outcome unknown. Verify before retrying."
            )
        if url == GRAPHQL_URL and (
            status == 401
            or (
                (status == 403 or (status == 200 and read))
                and signals
                & {"UNAUTHENTICATED", "TOKEN_EXPIRED", "EXPIRED_TOKEN", "INVALID_TOKEN"}
                and isinstance(data, dict)
                and (read or not data.get("data"))
            )
        ):
            raise ExpiredToken("Monarch authentication rejected")
        if status == 403:
            raise MonarchError("Monarch access denied (HTTP 403)")
        if not resp.is_success:
            raise MonarchError(f"Monarch request rejected (HTTP {status})")
        if url in (CSRF_URL, LOGIN_URL):
            return resp
        if not isinstance(data, dict):
            raise MonarchError("Invalid Monarch response")
        return data


class MFARequired(MonarchError):
    pass


class ExpiredToken(MonarchError):
    pass


async def _login(email: str, password: str) -> str:
    body = {
        "username": email,
        "password": password,
        "supports_mfa": True,
        "web_stay_signed_in": True,
    }
    async with httpx.AsyncClient() as client:
        initial = await _post(client, CSRF_URL, _base_headers(), None)
        csrf = initial.cookies.get("csrftoken")
        if not cookie_value(csrf):
            raise MonarchError("Monarch did not issue a CSRF cookie")
        headers = {**_base_headers(), "x-csrftoken": csrf}
        try:
            result = await _post(client, LOGIN_URL, headers, body)
        except MFARequired:
            code = _totp()
            if not code:
                raise
            csrf = client.cookies.get("csrftoken", csrf)
            if not cookie_value(csrf):
                raise MonarchError("Invalid Monarch CSRF cookie")
            headers = {**_base_headers(), "x-csrftoken": csrf}
            result = await _post(client, LOGIN_URL, headers, {**body, "totp": code})
        cookies = [
            cookie for cookie in result.cookies.jar if cookie.name == "session_id"
        ]
        if (
            len(cookies) != 1
            or not cookies[0].secure
            or not cookies[0].value
            or cookies[0].is_expired()
        ):
            raise MonarchError("Monarch did not issue a secure session")
        session = WebSession(
            cookies[0].value, result.cookies.get("csrftoken", csrf), cookies[0].expires
        )
        return session.encode()


async def login_with_stored_credentials(*, generation=None, credentials=None) -> str:
    """Serialize manual login and refresh in the shared MCP process."""
    global _generation, _auth_until, _last_manual_login
    if generation is None:
        generation = _generation
    async with _auth_lock:
        if generation != _generation and credentials is None:
            if generation < _last_manual_login:
                raise MonarchError("Monarch account changed during request")
            log.info("monarch.auth_reused generation=%d", _generation)
            return _state["token"]
        if time.monotonic() < _auth_until:
            raise MonarchError("Monarch authentication cooldown active")
        email, password = credentials or (
            os.getenv("MONARCH_EMAIL", ""),
            os.getenv("MONARCH_PASSWORD", ""),
        )
        if _cache and email != _cache.email:
            raise MonarchError(
                "Managed Monarch credentials must match the configured account"
            )
        if not email or not password:
            raise MonarchError("Monarch login credentials missing")
        try:
            log.info("monarch.auth_started generation=%d", _generation)
            token = await _login(email, password)
            values = {"MONARCH_TOKEN": token}
            if credentials:
                values.update(MONARCH_EMAIL=email, MONARCH_PASSWORD=password)
            if _cache:
                try:
                    _cache.save(token)
                except OSError:
                    if credentials is not None:
                        raise
                    log.warning("monarch.cache_write_failed session=memory_only")
            else:
                write_env_values(values)
            os.environ.update(values)
        except RetryCooldown:
            raise
        except (Exception, asyncio.CancelledError) as exc:
            _auth_until = max(time.monotonic() + _COOLDOWN, _retry_until)
            log.warning(
                "monarch.auth_failed cooldown_s=%.1f", _auth_until - time.monotonic()
            )
            if isinstance(exc, (MonarchError, asyncio.CancelledError)):
                raise
            raise MonarchError(
                "Monarch authentication or local credential storage failed"
            ) from None
        _state["token"] = token
        _generation += 1
        if credentials:
            _last_manual_login = _generation
        log.info("monarch.auth_success generation=%d", _generation)
        return token


async def query(
    operation_name: str, query_text: str, variables: dict | None = None
) -> dict:
    global _auth_until
    body = {
        "operationName": operation_name,
        "query": query_text,
        "variables": variables or {},
    }
    # Never replay a mutation after an ambiguous response or transport failure.
    read = query_text.lstrip().startswith(("query ", "query\n", "{"))
    started = _generation
    current = WebSession.decode(_state["token"])
    refreshed = current is None or current.expired
    if refreshed:
        await login_with_stored_credentials(generation=_generation)
    async with httpx.AsyncClient() as client:
        while True:
            _check_account(started)
            generation = _generation
            try:
                result = await _post(client, GRAPHQL_URL, _headers(), body, read=read)
                break
            except ExpiredToken:
                if refreshed:
                    if generation == _generation:
                        _auth_until = max(_auth_until, time.monotonic() + _COOLDOWN)
                    raise
                await login_with_stored_credentials(generation=generation)
                refreshed = True
    _check_account(started)
    return result


def month_range(month: str | None = None) -> tuple[str, str]:
    """Return (start_date, end_date) for a YYYY-MM month string."""
    if not month:
        month = date.today().strftime("%Y-%m")
    year, mo = int(month[:4]), int(month[5:])
    last_day = monthrange(year, mo)[1]
    return f"{month}-01", f"{month}-{last_day}"


def month_start(month: str) -> str:
    """Normalize a YYYY-MM or YYYY-MM-DD value to Monarch's month start date."""
    return month if len(month) == 10 else f"{month}-01"


def drop_none(data: dict) -> dict:
    """Remove unset values while preserving explicit falsey edits."""
    return {key: value for key, value in data.items() if value is not None}


def write_env_values(values: dict[str, str]) -> None:
    env_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env")
    env_path = os.path.realpath(env_path)
    assignments = {}
    for key, value in values.items():
        if "\n" in value or "\r" in value or "${" in value or "\0" in value:
            raise MonarchError("Unsupported Monarch credential format")
        escaped = value.replace("\\", "\\\\").replace("'", "\\'")
        # A trailing backslash can escape the closing quote in dotenv.
        encoded = value if value.endswith("\\") else f"'{escaped}'"
        assignments[key] = f"{key}={encoded}\n"

    lines = []
    seen = set()
    if os.path.exists(env_path):
        with open(env_path) as f:
            for binding in parse_stream(f):
                if binding.key in assignments:
                    lines.append(assignments[binding.key])
                    seen.add(binding.key)
                else:
                    lines.append(binding.original.string)
    # Insert new credentials together, preserving multiline entries and
    # the order of existing assignments used by dotenv interpolation.
    lines = [line for key, line in assignments.items() if key not in seen] + lines
    parsed = dotenv_values(stream=StringIO("".join(lines)), interpolate=False)
    if any(parsed.get(key) != value for key, value in values.items()):
        raise MonarchError("Cannot safely persist Monarch credentials")
    # Replace atomically, with owner-only permissions even on first login.
    with tempfile.NamedTemporaryFile(
        mode="w", prefix=".env.tmp-", dir=os.path.dirname(env_path), delete=False
    ) as tmp:
        try:
            tmp.writelines(lines)
            tmp.flush()
            os.replace(tmp.name, env_path)
        finally:
            if os.path.exists(tmp.name):
                os.unlink(tmp.name)


def payload_error_fields() -> str:
    return "errors { fieldErrors { field messages } message code }"


def transaction_mutation_fields() -> str:
    return """
      transaction {
        id
        amount
        pending
        date
        hideFromReports
        notes
        isRecurring
        reviewStatus
        needsReview
        isSplitTransaction
        category { id name icon systemCategory group { id type __typename } __typename }
        merchant { id name transactionCount logoUrl __typename }
        tags { id name color order __typename }
        account { id displayName icon logoUrl __typename }
        __typename
      }
      errors {
        fieldErrors { field messages __typename }
        message
        code
        __typename
      }
      __typename
    """
