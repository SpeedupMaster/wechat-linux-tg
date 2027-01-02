"""Mini App auth helpers: Telegram `initData` HMAC, handoff tickets, expiring links, & CSP shell."""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from typing import Any
from urllib.parse import parse_qsl

from aiohttp import web

MOMENTS_PREFIX = "m_"
CONTACT_PREFIX = "c_"
DIRECTORY_PREFIX = "d_"
INIT_DATA_MAX_AGE = 24 * 3600
INIT_DATA_FUTURE_SKEW = 60.0
HANDOFF_TICKET_TTL = 1800.0
STABLE_TICKET_BUCKET_SECS = 600
STABLE_TICKET_MIN_REMAIN = 600.0
MOMENTS_SIG_TTL = 24 * 3600
CONTACT_SIG_TTL = 24 * 3600
DIRECTORY_SIG_TTL = 24 * 3600
DEFAULT_JSON_MAX_BYTES = 256 * 1024
_MINIAPP_FRAME_ANCESTORS = "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org;"


def is_strict_owner(owner: int | None, sender_id: int | None) -> bool:
    """Fail-closed owner authorization check: rejects missing `owner`, missing `sender_id`, or mismatch."""
    return owner is not None and sender_id is not None and int(sender_id) == int(owner)


def _salted_bot_token(bot_token: str, salt: str = "") -> str:
    return f"{bot_token}:{salt}" if salt else bot_token


def verify_init_data(
    init_data: str,
    bot_token: str,
    *,
    max_age: float = INIT_DATA_MAX_AGE,
    now: float | None = None,
) -> int | None:
    """Verify Telegram Mini App `initData` (HMAC-SHA256 keyed by `bot_token`); return user id or None."""
    if not init_data or not bot_token:
        return None
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return None
    data = dict(pairs)
    received = data.pop("hash", "")
    if not received or len(data) + 1 != len(pairs):
        return None
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received):
        return None
    try:
        auth_date = int(data.get("auth_date", "0"))
        user = json.loads(data.get("user") or "{}")
        uid = int(user["id"])
    except (ValueError, KeyError, TypeError):
        return None
    cur = time.time() if now is None else now
    if max_age and (auth_date > cur + INIT_DATA_FUTURE_SKEW or cur - auth_date > max_age):
        return None
    return uid


def make_handoff_ticket(
    token: str,
    bot_token: str,
    *,
    ttl: float = HANDOFF_TICKET_TTL,
    now: float | None = None,
    salt: str = "",
) -> str:
    exp = int((time.time() if now is None else now) + ttl)
    payload = f"{token}:{exp}"
    key_material = _salted_bot_token(bot_token, salt)
    secret = hmac.new(b"CallHandoff", key_material.encode(), hashlib.sha256).digest()
    sig = hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def verify_handoff_ticket(
    ticket: str,
    token: str,
    bot_token: str,
    *,
    now: float | None = None,
    salt: str = "",
) -> bool:
    if not ticket or not token or not bot_token:
        return False
    exp_s, sep, sig = ticket.partition(".")
    if not sep or not exp_s.isdigit() or not sig:
        return False
    exp = int(exp_s)
    cur = time.time() if now is None else now
    if cur > exp:
        return False
    payload = f"{token}:{exp}"
    key_material = _salted_bot_token(bot_token, salt)
    secret = hmac.new(b"CallHandoff", key_material.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig)


def make_stable_handoff_ticket(
    token: str,
    bot_token: str,
    incoming: str = "",
    *,
    bucket_secs: int = STABLE_TICKET_BUCKET_SECS,
    min_remain: float = STABLE_TICKET_MIN_REMAIN,
    ttl: float = HANDOFF_TICKET_TTL,
    now: float | None = None,
    salt: str = "",
) -> str:
    cur = time.time() if now is None else now
    if incoming and verify_handoff_ticket(incoming, token, bot_token, now=cur + min_remain, salt=salt):
        return incoming
    bucket_now = float((int(cur) // bucket_secs) * bucket_secs)
    return make_handoff_ticket(token, bot_token, ttl=ttl, now=bucket_now, salt=salt)


def make_moments_sig(
    eid: str,
    bot_token: str,
    *,
    expires_in: int | None = None,
    now: float | None = None,
    salt: str = "",
) -> str:
    """Create a Moments fallback browser signature.

    - 2-arg `make_moments_sig(eid, bot_token)` remains backward-compatible (legacy 24-hex HMAC).
    - Passing `expires_in` (e.g. `MOMENTS_SIG_TTL` = 24h) emits a timestamped `<exp>.<hmac>` token.
    """
    key_material = _salted_bot_token(bot_token, salt)
    secret = hmac.new(b"MomentsLink", key_material.encode(), hashlib.sha256).digest()
    if expires_in is None:
        return hmac.new(secret, eid.encode(), hashlib.sha256).hexdigest()[:24]
    exp = int((time.time() if now is None else float(now)) + int(expires_in))
    mac = hmac.new(secret, f"{eid}:{exp}".encode(), hashlib.sha256).hexdigest()[:24]
    return f"{exp}.{mac}"


def verify_moments_sig(
    sig: str,
    eid: str,
    bot_token: str,
    *,
    now: float | None = None,
    allow_legacy: bool = True,
    salt: str = "",
) -> bool:
    """Verify either an expiring `<exp>.<hmac>` signature or a legacy 24-hex signature."""
    if not sig or not eid or not bot_token:
        return False
    key_material = _salted_bot_token(bot_token, salt)
    secret = hmac.new(b"MomentsLink", key_material.encode(), hashlib.sha256).digest()
    if "." in sig:
        exp_s, _, mac = sig.partition(".")
        if not exp_s.isdigit() or not mac:
            return False
        exp = int(exp_s)
        cur = time.time() if now is None else float(now)
        if cur > exp:
            return False
        expected = hmac.new(secret, f"{eid}:{exp}".encode(), hashlib.sha256).hexdigest()[:24]
        return hmac.compare_digest(expected, mac)
    if not allow_legacy:
        return False
    expected = hmac.new(secret, eid.encode(), hashlib.sha256).hexdigest()[:24]
    return hmac.compare_digest(expected, sig)


def _make_scoped_link_sig(
    purpose: bytes,
    eid: str,
    bot_token: str,
    *,
    expires_in: int | None = None,
    now: float | None = None,
    salt: str = "",
) -> str:
    key_material = _salted_bot_token(bot_token, salt)
    secret = hmac.new(purpose, key_material.encode(), hashlib.sha256).digest()
    if expires_in is None:
        return hmac.new(secret, eid.encode(), hashlib.sha256).hexdigest()[:24]
    exp = int((time.time() if now is None else float(now)) + int(expires_in))
    mac = hmac.new(secret, f"{eid}:{exp}".encode(), hashlib.sha256).hexdigest()[:24]
    return f"{exp}.{mac}"


def _verify_scoped_link_sig(
    purpose: bytes,
    sig: str,
    eid: str,
    bot_token: str,
    *,
    now: float | None = None,
    allow_legacy: bool = True,
    salt: str = "",
) -> bool:
    if not sig or not eid or not bot_token:
        return False
    key_material = _salted_bot_token(bot_token, salt)
    secret = hmac.new(purpose, key_material.encode(), hashlib.sha256).digest()
    if "." in sig:
        exp_s, _, mac = sig.partition(".")
        if not exp_s.isdigit() or not mac:
            return False
        exp = int(exp_s)
        cur = time.time() if now is None else float(now)
        if cur > exp:
            return False
        expected = hmac.new(secret, f"{eid}:{exp}".encode(), hashlib.sha256).hexdigest()[:24]
        return hmac.compare_digest(expected, mac)
    if not allow_legacy:
        return False
    expected = hmac.new(secret, eid.encode(), hashlib.sha256).hexdigest()[:24]
    return hmac.compare_digest(expected, sig)


def make_contact_sig(
    eid: str,
    bot_token: str,
    *,
    expires_in: int | None = CONTACT_SIG_TTL,
    now: float | None = None,
    salt: str = "",
) -> str:
    return _make_scoped_link_sig(b"ContactLink", eid, bot_token, expires_in=expires_in, now=now, salt=salt)


def verify_contact_sig(
    sig: str,
    eid: str,
    bot_token: str,
    *,
    now: float | None = None,
    allow_legacy: bool = True,
    salt: str = "",
) -> bool:
    return _verify_scoped_link_sig(b"ContactLink", sig, eid, bot_token, now=now, allow_legacy=allow_legacy, salt=salt)


def make_directory_sig(
    eid: str,
    bot_token: str,
    *,
    expires_in: int | None = DIRECTORY_SIG_TTL,
    now: float | None = None,
    salt: str = "",
) -> str:
    return _make_scoped_link_sig(b"DirectoryLink", eid, bot_token, expires_in=expires_in, now=now, salt=salt)


def verify_directory_sig(
    sig: str,
    eid: str,
    bot_token: str,
    *,
    now: float | None = None,
    allow_legacy: bool = True,
    salt: str = "",
) -> bool:
    return _verify_scoped_link_sig(
        b"DirectoryLink", sig, eid, bot_token, now=now, allow_legacy=allow_legacy, salt=salt
    )


def should_sign_inapp_nav(init_data: str, sig: str, bot_token: str) -> bool:
    """Return True when the caller is browsing via a signed URL rather than Telegram `initData`."""
    if sig and not init_data:
        return True
    if init_data and verify_init_data(init_data, bot_token) is not None:
        return False
    return bool(sig)


async def read_json_payload(
    request: web.Request,
    *,
    max_bytes: int = DEFAULT_JSON_MAX_BYTES,
) -> tuple[dict[str, Any], web.Response | None]:
    cl_hdr = request.headers.get("Content-Length")
    if cl_hdr and cl_hdr.isdigit() and int(cl_hdr) > max_bytes:
        return {}, web.json_response(
            {"error": "请求内容过大"}, status=413, headers={"Cache-Control": "no-store"},
        )
    buf = bytearray()
    try:
        async for chunk in request.content.iter_chunked(64 * 1024):
            if not chunk:
                continue
            if len(buf) + len(chunk) > max_bytes:
                return {}, web.json_response(
                    {"error": "请求内容过大"}, status=413, headers={"Cache-Control": "no-store"},
                )
            buf.extend(chunk)
    except web.HTTPRequestEntityTooLarge:
        return {}, web.json_response(
            {"error": "请求内容过大"}, status=413, headers={"Cache-Control": "no-store"},
        )
    if not buf:
        return {}, None
    try:
        data = json.loads(buf.decode("utf-8"))
    except Exception:
        return {}, None
    return (data if isinstance(data, dict) else {}), None


_read_json_limited = read_json_payload


def render_miniapp_shell(
    raw_html: bytes,
    cfg: dict[str, Any],
    *,
    allow_media: bool = True,
    allow_same_origin_frames: bool = False,
) -> web.Response:
    nonce = secrets.token_urlsafe(12)
    cfg_bytes = (
        json.dumps(cfg, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .encode("utf-8")
    )
    body = raw_html.replace(b"__NONCE__", nonce.encode("ascii")).replace(b"__CFG__", cfg_bytes)
    media_part = "media-src 'self' blob:; " if allow_media else ""
    frame_part = "frame-src 'self'; " if allow_same_origin_frames else ""
    csp = (
        "default-src 'none'; "
        f"script-src 'nonce-{nonce}' 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "connect-src 'self'; "
        "img-src 'self' data: blob:; "
        f"{media_part}"
        f"{frame_part}"
        "base-uri 'none'; "
        "form-action 'none'; "
        f"{_MINIAPP_FRAME_ANCESTORS}"
    )
    return web.Response(
        body=body,
        content_type="text/html",
        charset="utf-8",
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": csp,
        },
    )
