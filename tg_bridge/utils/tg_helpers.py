"""Telegram HTML chunking, caption-limit guards, error classification, SSRF check & topic helpers."""
from __future__ import annotations

import html
import ipaddress
import re
from typing import Any
from urllib.parse import urlparse

import httpx
from telethon.errors import FloodWaitError, RPCError

from ..client import WeChatdError

_HTML_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_HTML_TOKEN_RE = re.compile(r"(<[^>]+>)")
_OPEN_TAG_NAME_RE = re.compile(r"^<\s*([a-zA-Z0-9_-]+)(?:\s[^>]*)?(/?)\s*>$")
_CLOSE_TAG_NAME_RE = re.compile(r"^<\s*/\s*([a-zA-Z0-9_-]+)\s*>$")

_TRANSIENT_TELETHON_NAMES = frozenset(
    {
        "TimedOutError",
        "ServerError",
        "RpcCallFailError",
        "RpcMcgetFailError",
        "InterdcCallErrorError",
        "FloodWaitError",
        "BotApiFloodWaitError",
    }
)
_TRANSIENT_HTTP_STATUS = frozenset({429, 500, 502, 503, 504})
_TRANSIENT_WECHATD_STATUS = frozenset({429, 502, 503, 504})
_VOID_HTML_TAGS = frozenset({"br", "hr", "img"})


def extract_topic_and_reply(message: Any) -> tuple[int, int | None]:
    """Extract `(topic_id, reply_to_msg_id)` from a Telethon message's `reply_to` header."""
    reply_hdr = getattr(message, "reply_to", None)
    topic_id = 0
    reply_msg_id: int | None = None
    if reply_hdr is not None:
        if getattr(reply_hdr, "forum_topic", False):
            topic_id = int(
                getattr(reply_hdr, "reply_to_top_id", None)
                or getattr(reply_hdr, "reply_to_msg_id", 0)
                or 0
            )
            raw_reply = getattr(reply_hdr, "reply_to_msg_id", None)
            if raw_reply and int(raw_reply) != topic_id:
                reply_msg_id = int(raw_reply)
        else:
            raw_reply = getattr(reply_hdr, "reply_to_msg_id", None)
            if raw_reply:
                reply_msg_id = int(raw_reply)
    return topic_id, reply_msg_id


def utf16_len(text: str) -> int:
    """Measure string length in UTF-16 code units (Telegram's text/caption length unit)."""
    if not text:
        return 0
    return len(text.encode("utf-16-le")) // 2


def utf16_len_of_html(rendered_html: str) -> int:
    """Measure Telegram visible text length in UTF-16 code units after stripping HTML tags."""
    plain = html.unescape(_HTML_TAG_STRIP_RE.sub("", rendered_html or ""))
    return len(plain.encode("utf-16-le")) // 2


def chunk_text_utf16(text: str, *, max_units: int = 3800) -> list[str]:
    """Split plain text into chunks whose UTF-16 code unit count never exceeds `max_units`."""
    if not text:
        return []
    limit = max(1, int(max_units))
    chunks: list[str] = []
    cur: list[str] = []
    cur_units = 0
    for ch in text:
        ch_units = 2 if ord(ch) > 0xFFFF else 1
        if cur and (cur_units + ch_units) > limit:
            chunks.append("".join(cur))
            cur = [ch]
            cur_units = ch_units
        else:
            cur.append(ch)
            cur_units += ch_units
    if cur:
        chunks.append("".join(cur))
    return chunks


def _close_tags_str(stack: list[tuple[str, str]]) -> str:
    return "".join(f"</{name}>" for name, _open_tok in reversed(stack))


def _reopen_tags_str(stack: list[tuple[str, str]]) -> str:
    return "".join(open_tok for _name, open_tok in stack)


def chunk_html_utf16(rendered_html: str, *, max_units: int = 3800) -> list[str]:
    """Split Telegram HTML into chunks with visible UTF-16 length <= `max_units`, keeping tags balanced."""
    if not rendered_html:
        return []
    limit = max(1, int(max_units))
    if utf16_len_of_html(rendered_html) <= limit:
        return [rendered_html]

    chunks: list[str] = []
    buf: list[str] = []
    cur_units = 0
    open_stack: list[tuple[str, str]] = []

    def _flush() -> None:
        nonlocal cur_units
        if not buf and cur_units == 0:
            return
        body = "".join(buf)
        if open_stack:
            body += _close_tags_str(open_stack)
        visible = html.unescape(_HTML_TAG_STRIP_RE.sub("", body))
        if visible.strip() or (not chunks and visible):
            chunks.append(body)
        buf.clear()
        cur_units = 0
        if open_stack:
            buf.append(_reopen_tags_str(open_stack))

    for token in _HTML_TOKEN_RE.split(rendered_html):
        if not token:
            continue
        if token.startswith("<") and token.endswith(">"):
            close_m = _CLOSE_TAG_NAME_RE.match(token)
            if close_m:
                tag_name = close_m.group(1).lower()
                # Pop matching open tag if present on stack
                for idx in range(len(open_stack) - 1, -1, -1):
                    if open_stack[idx][0] == tag_name:
                        open_stack.pop(idx)
                        break
                buf.append(token)
                continue
            open_m = _OPEN_TAG_NAME_RE.match(token)
            if open_m:
                tag_name = open_m.group(1).lower()
                self_closing = bool(open_m.group(2)) or tag_name in _VOID_HTML_TAGS
                if not self_closing:
                    open_stack.append((tag_name, token))
                buf.append(token)
                continue
            # Malformed angle-bracket text: escape it as visible text
            token = html.escape(token, quote=False)

        plain_seg = html.unescape(token)
        seg_units = utf16_len(plain_seg)
        if cur_units + seg_units <= limit:
            buf.append(html.escape(plain_seg, quote=False))
            cur_units += seg_units
            continue

        # Split text segment cleanly across chunks
        for ch in plain_seg:
            ch_units = 2 if ord(ch) > 0xFFFF else 1
            if cur_units > 0 and (cur_units + ch_units) > limit:
                _flush()
            buf.append(html.escape(ch, quote=False))
            cur_units += ch_units

    if cur_units > 0 or (buf and not chunks):
        _flush()
    return chunks or [rendered_html]


async def send_html_chunked(
    bot: Any,
    chat_id: int,
    rendered_html: str,
    *,
    max_units: int = 3800,
    **send_kw: Any,
) -> Any:
    """Send HTML text to Telegram, automatically splitting at `<= max_units` UTF-16 units with balanced tags."""
    if utf16_len_of_html(rendered_html) <= max_units:
        return await bot.send_message(chat_id, rendered_html, **send_kw)

    chunks = chunk_html_utf16(rendered_html, max_units=max_units)
    if len(chunks) <= 1:
        return await bot.send_message(chat_id, chunks[0] if chunks else rendered_html, **send_kw)

    buttons = send_kw.get("buttons")
    first_kw = {k: v for k, v in send_kw.items() if k != "buttons"}
    first_sent = await bot.send_message(chat_id, chunks[0], **first_kw)
    first_id = getattr(first_sent, "id", None)

    for idx, chunk in enumerate(chunks[1:], start=1):
        follow_kw = {k: v for k, v in send_kw.items() if k not in ("buttons", "silent", "reply_to")}
        follow_kw["silent"] = True
        if first_id is not None:
            follow_kw["reply_to"] = first_id
        elif "reply_to" in send_kw:
            follow_kw["reply_to"] = send_kw["reply_to"]
        if idx == len(chunks) - 1 and buttons is not None:
            follow_kw["buttons"] = buttons
        await bot.send_message(chat_id, chunk, **follow_kw)

    return first_sent


def is_photo_rejected_error(exc: BaseException) -> bool:
    """Return True when Telegram rejects an uploaded file as an inline Photo (dimensions/size/format)."""
    cls_name = type(exc).__name__
    if cls_name in {
        "PhotoInvalidDimensionsError",
        "PhotoSaveFileInvalidError",
        "PhotoExtInvalidError",
        "PhotoCropSizeSmallError",
        "ImageProcessFailedError",
    }:
        return True
    msg = str(getattr(exc, "message", "") or str(exc) or "").upper()
    return any(
        tok in msg
        for tok in (
            "PHOTO_INVALID_DIMENSIONS",
            "PHOTO_DIMENSIONS",
            "PHOTO_SAVE_FILE_INVALID",
            "PHOTO_EXT_INVALID",
            "PHOTO_CROP_SIZE_SMALL",
            "IMAGE_PROCESS_FAILED",
        )
    )


def _rewind_file_arg(file_arg: Any) -> None:
    items = file_arg if isinstance(file_arg, list) else (file_arg,)
    for item in items:
        seek_fn = getattr(item, "seek", None)
        if callable(seek_fn):
            try:
                seek_fn(0)
            except Exception:
                pass


async def send_media_with_safe_caption(
    bot: Any,
    chat_id: int,
    file_arg: Any,
    *,
    caption: str | None = None,
    short_header: str | None = None,
    max_caption_units: int = 1024,
    max_body_units: int = 3800,
    **send_kw: Any,
) -> Any:
    """Send Telegram media guarding against the 1,024 UTF-16 caption limit.

    When `caption` exceeds `max_caption_units`, sends the media with `short_header` (or no caption)
    and delivers the full HTML body as silent follow-up reply message(s) via `send_html_chunked`.
    Automatically falls back to `force_document=True` if Telegram rejects an inline Photo upload.
    """

    async def _send_with_photo_fallback(cap_val: str | None) -> Any:
        try:
            return await bot.send_file(chat_id, file_arg, caption=cap_val, **send_kw)
        except Exception as exc:
            if send_kw.get("force_document", False) or not is_photo_rejected_error(exc):
                raise
            _rewind_file_arg(file_arg)
            fallback_kw = {**send_kw, "force_document": True}
            return await bot.send_file(chat_id, file_arg, caption=cap_val, **fallback_kw)

    if not caption or utf16_len_of_html(caption) <= max_caption_units:
        return await _send_with_photo_fallback(caption)

    safe_hdr = (short_header or "").strip() or None
    if safe_hdr and utf16_len_of_html(safe_hdr) > max_caption_units:
        safe_hdr = chunk_html_utf16(safe_hdr, max_units=max_caption_units)[0]

    sent = await _send_with_photo_fallback(safe_hdr)
    primary = sent[0] if isinstance(sent, list) and sent else sent
    reply_id = getattr(primary, "id", None) or send_kw.get("reply_to")

    follow_kw: dict[str, Any] = {"parse_mode": send_kw.get("parse_mode", "html"), "silent": True}
    if reply_id is not None:
        follow_kw["reply_to"] = reply_id
    await send_html_chunked(bot, chat_id, caption, max_units=max_body_units, **follow_kw)
    return sent


def is_transient_error(exc: BaseException) -> bool:
    """Return True for retryable network/server/rate-limit errors across Telethon, httpx, and wechatd."""
    if isinstance(exc, (FloodWaitError, ConnectionError, TimeoutError, OSError)):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        status = getattr(getattr(exc, "response", None), "status_code", 0)
        return int(status or 0) in _TRANSIENT_HTTP_STATUS
    if isinstance(exc, httpx.HTTPError):
        return True
    if isinstance(exc, WeChatdError):
        return int(getattr(exc, "status_code", 0) or 0) in _TRANSIENT_WECHATD_STATUS
    if type(exc).__name__ in _TRANSIENT_TELETHON_NAMES:
        return True
    if isinstance(exc, RPCError):
        code = int(getattr(exc, "code", 0) or 0)
        if code >= 500 or code in (420, 429):
            return True
    return False


def is_topic_deleted_error(exc: BaseException) -> bool:
    """Return True when Telegram reports that a Forum Topic was deleted or invalid."""
    cls_name = type(exc).__name__
    if cls_name == "TopicDeletedError":
        return True
    msg = str(getattr(exc, "message", "") or str(exc) or "").upper()
    if any(tok in msg for tok in ("TOPIC_DELETED", "TOPIC_ID_INVALID", "TOPIC_CLOSED", "MESSAGE THREAD NOT FOUND")):
        return True
    return isinstance(exc, RPCError) and getattr(exc, "code", 0) == 400 and "TOPIC" in msg and "DELETED" in msg


def is_basic_group_peer_error(exc: BaseException) -> bool:
    """Return True when Telegram rejects sending to a Basic Group peer (e.g. offline supergroup migration)."""
    cls_name = type(exc).__name__
    if cls_name in {"PeerIdInvalidError", "ChatWriteForbiddenError"}:
        return True
    msg = str(getattr(exc, "message", "") or str(exc) or "").upper()
    return any(tok in msg for tok in ("PEER_ID_INVALID", "CHAT_WRITE_FORBIDDEN"))


def is_safe_public_url(url: str) -> bool:
    """Block non-HTTP(S) schemes and private/loopback/link-local SSRF targets."""
    raw = (url or "").strip()
    if not raw:
        return False
    try:
        parsed = urlparse(raw)
    except ValueError:
        return False
    if (parsed.scheme or "").lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    if host in ("localhost", "localhost.localdomain", "metadata.google.internal", "metadata"):
        return False
    if host.endswith((".localhost", ".local", ".internal")):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # Also block numeric integer IPv4 encodings like http://2130706433/ or http://0x7f000001/
        if host.isdigit() or host.startswith("0x"):
            try:
                ip = ipaddress.ip_address(int(host, 0))
            except ValueError:
                return False
        else:
            return True

    # Check IPv4-mapped IPv6 addresses (e.g. ::ffff:127.0.0.1)
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )
