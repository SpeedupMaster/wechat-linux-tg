"""Pure HTTP Telegram Bot API client (`httpx`) for zero-MTProto (`bot_only`) deployments."""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import mimetypes
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import httpx
from telethon.errors import RPCError
from telethon.tl import types

from .formatting import escape_html
from .media import format_human_bytes
from .utils.cache import BoundedLRUCache
from .utils.tg_helpers import send_html_chunked

if TYPE_CHECKING:
    from .store import Store

log = logging.getLogger(__name__)

OFFICIAL_BOT_API_URL = "https://api.telegram.org"

_ALLOWED_TOPIC_ICON_COLORS = frozenset(
    {
        0x6FB9F0,  # Light blue (TOPIC_COLOR_DIRECT)
        0xFFD67E,  # Yellow
        0xCB86DB,  # Violet (TOPIC_COLOR_OFFICIAL)
        0x8EEE98,  # Green (TOPIC_COLOR_GROUP)
        0xFF93B2,  # Rose
        0xFB6F5F,  # Red
    }
)

_IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".bmp"})
_VIDEO_EXTENSIONS = frozenset({".mp4", ".mov", ".m4v", ".mkv", ".webm"})
_AUDIO_EXTENSIONS = frozenset({".mp3", ".m4a", ".aac", ".flac", ".wav", ".opus"})


def normalize_httpx_proxy(proxy_url: str) -> str | None:
    """Normalize `TG_PROXY` (`socks5h://`, `socks4a://`, `http://`) for `httpx[socks]`."""
    raw = (proxy_url or "").strip()
    if not raw:
        return None
    if raw.lower().startswith("socks5h://"):
        return "socks5://" + raw[len("socks5h://") :]
    if raw.lower().startswith("socks4a://"):
        return "socks4://" + raw[len("socks4a://") :]
    return raw


class BotApiError(RPCError):
    """Telegram HTTP Bot API error subclassing `RPCError` for seamless fallback compatibility."""

    def __init__(
        self,
        method: str,
        description: str,
        *,
        status_code: int = 400,
        parameters: dict[str, Any] | None = None,
    ) -> None:
        self.method = method
        self.status_code = int(status_code or 400)
        self.description = str(description or f"Bot API {method} error")
        self.parameters = dict(parameters or {})
        super().__init__(None, self.description, code=self.status_code)

    def __str__(self) -> str:
        return f"Bot API {self.method} failed ({self.status_code}): {self.description}"


class BotApiFloodWaitError(BotApiError):
    """HTTP 429 rate-limit error exposing `.seconds` matching Telethon `FloodWaitError`."""

    def __init__(
        self,
        method: str,
        description: str,
        *,
        retry_after: int = 5,
        parameters: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(method, description, status_code=429, parameters=parameters)
        self.seconds = max(1, int(retry_after or 5))


class BotApiPayloadTooLargeError(BotApiError):
    """Raised when an uploaded media file exceeds `bot_api_max_upload_mb` or returns HTTP 413."""

    def __init__(self, method: str, description: str) -> None:
        super().__init__(method, description, status_code=413)


class BotApiFileTooBigError(BotApiError):
    """Raised when `getFile` rejects downloading a >20 MB file on official Bot API."""

    def __init__(self, description: str = "Bad Request: file is too big") -> None:
        super().__init__("getFile", description, status_code=400)


class BotApiPhotoSize(types.PhotoSize):
    """`types.PhotoSize` subclass carrying Bot API `file_id` for `_select_best_sticker_raster_thumb`."""

    __slots__ = ("file_id", "file_unique_id")


@dataclass(slots=True)
class BotApiUser:
    id: int
    bot: bool = False
    username: str = ""
    first_name: str = ""
    last_name: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BotApiUser:
        return cls(
            id=int(data.get("id") or 0),
            bot=bool(data.get("is_bot")),
            username=str(data.get("username") or ""),
            first_name=str(data.get("first_name") or ""),
            last_name=str(data.get("last_name") or ""),
        )


@dataclass(slots=True)
class BotApiChat:
    id: int
    type: str = "private"
    title: str = ""
    username: str = ""
    forum: bool = False
    invite_link: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BotApiChat:
        return cls(
            id=int(data.get("id") or 0),
            type=str(data.get("type") or "private"),
            title=str(data.get("title") or ""),
            username=str(data.get("username") or ""),
            forum=bool(data.get("is_forum")),
            invite_link=str(data.get("invite_link") or ""),
        )


@dataclass(slots=True)
class _BotApiLocalUpload:
    """Zero-copy upload handle returned by `HttpBotClient.upload_file`."""

    data: bytes | Path
    file_name: str


class BotApiMessage:
    """Duck-typed Telegram message wrapping a Bot API `Message` JSON object."""

    def __init__(self, raw: dict[str, Any]) -> None:
        self._raw = raw
        self.id = int(raw.get("message_id") or 0)
        self.date = int(raw.get("date") or 0)

        chat_d = raw.get("chat") if isinstance(raw.get("chat"), dict) else {}
        self.chat = BotApiChat.from_dict(chat_d)
        self.chat_id = self.chat.id

        from_d = raw.get("from") if isinstance(raw.get("from"), dict) else None
        self.sender = BotApiUser.from_dict(from_d) if from_d else None
        sender_chat_d = raw.get("sender_chat") if isinstance(raw.get("sender_chat"), dict) else None
        self.sender_id: int | None = (
            self.sender.id
            if self.sender is not None
            else (int(sender_chat_d["id"]) if sender_chat_d and sender_chat_d.get("id") is not None else None)
        )
        self.out = False
        self.action = None

        has_text = raw.get("text") is not None
        self.raw_text = str(raw.get("text") if has_text else (raw.get("caption") or ""))
        self.message = self.raw_text
        self.is_media_caption = not has_text and any(
            k in raw for k in ("photo", "video", "document", "voice", "audio", "animation")
        )
        self.grouped_id = str(raw["media_group_id"]) if raw.get("media_group_id") is not None else None

        self.entities: list[Any] = []
        for ent in raw.get("entities") or raw.get("caption_entities") or ():
            if not isinstance(ent, dict):
                continue
            etype = str(ent.get("type") or "")
            off = int(ent.get("offset") or 0)
            length = int(ent.get("length") or 0)
            if etype == "bold":
                self.entities.append(types.MessageEntityBold(offset=off, length=length))
            elif etype == "text_link" and ent.get("url"):
                self.entities.append(
                    types.MessageEntityTextUrl(offset=off, length=length, url=str(ent["url"]))
                )

        raw_thread_id = int(raw.get("message_thread_id") or 0)
        is_topic = bool(raw.get("is_topic_message")) or (raw_thread_id > 0 and self.chat.forum)
        self.message_thread_id = raw_thread_id if is_topic else 0

        replied_d = raw.get("reply_to_message") if isinstance(raw.get("reply_to_message"), dict) else None
        self.reply_to_message: BotApiMessage | None = (
            BotApiMessage.from_dict(replied_d) if replied_d is not None else None
        )
        replied_mid = int(replied_d["message_id"]) if (replied_d and replied_d.get("message_id")) else 0
        if is_topic and raw_thread_id > 0:
            self.reply_to: Any = SimpleNamespace(
                forum_topic=True,
                reply_to_top_id=raw_thread_id,
                reply_to_msg_id=replied_mid or raw_thread_id,
            )
        elif replied_mid > 0:
            self.reply_to = SimpleNamespace(
                forum_topic=False,
                reply_to_top_id=None,
                reply_to_msg_id=replied_mid,
            )
        else:
            self.reply_to = None

        self.fwd_from = self._parse_forward_origin(raw)
        self.forward = None

        # Media slots expected by BridgeCore
        self.media: Any = None
        self.photo: Any = None
        self.sticker: Any = None
        self.voice: Any = None
        self.gif: Any = None
        self.video: Any = None
        self.document: Any = None
        self.geo: Any = None
        self.venue: Any = None
        self.file: Any = None
        self._file_id: str = ""
        self._thumb_file_id: str = ""
        self._media_uid: str = ""
        self.oversize_degraded: bool = False
        self._populate_media(raw)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BotApiMessage:
        return cls(data)

    async def get_sender(self) -> BotApiUser | None:
        return self.sender

    @staticmethod
    def _parse_forward_origin(raw: dict[str, Any]) -> Any:
        origin = raw.get("forward_origin")
        if isinstance(origin, dict):
            otype = str(origin.get("type") or "")
            fdate = int(origin.get("date") or 0)
            if otype == "user":
                su = origin.get("sender_user") if isinstance(origin.get("sender_user"), dict) else {}
                full = " ".join(
                    str(p).strip() for p in (su.get("first_name"), su.get("last_name")) if p
                ).strip()
                return SimpleNamespace(
                    date=fdate,
                    origin_type="user",
                    from_user_id=int(su["id"]) if su.get("id") is not None else None,
                    from_chat_id=None,
                    saved_from_msg_id=None,
                    channel_post=None,
                    from_name=full,
                )
            if otype == "hidden_user":
                return SimpleNamespace(
                    date=fdate,
                    origin_type="hidden_user",
                    from_user_id=None,
                    from_chat_id=None,
                    saved_from_msg_id=None,
                    channel_post=None,
                    from_name=str(origin.get("sender_user_name") or "").strip(),
                )
            if otype == "chat":
                sc = origin.get("sender_chat") if isinstance(origin.get("sender_chat"), dict) else {}
                return SimpleNamespace(
                    date=fdate,
                    origin_type="chat",
                    from_user_id=None,
                    from_chat_id=int(sc["id"]) if sc.get("id") is not None else None,
                    saved_from_msg_id=None,
                    channel_post=None,
                    from_name=str(origin.get("author_signature") or sc.get("title") or "").strip(),
                )
            if otype == "channel":
                ch = origin.get("chat") if isinstance(origin.get("chat"), dict) else {}
                mid = int(origin["message_id"]) if origin.get("message_id") is not None else None
                return SimpleNamespace(
                    date=fdate,
                    origin_type="channel",
                    from_user_id=None,
                    from_chat_id=int(ch["id"]) if ch.get("id") is not None else None,
                    saved_from_msg_id=mid,
                    channel_post=mid,
                    from_name=str(origin.get("author_signature") or ch.get("title") or "").strip(),
                )

        if raw.get("forward_date") is not None:
            fdate = int(raw.get("forward_date") or 0)
            ff_u = raw.get("forward_from") if isinstance(raw.get("forward_from"), dict) else None
            ff_c = raw.get("forward_from_chat") if isinstance(raw.get("forward_from_chat"), dict) else None
            if ff_u is not None:
                full = " ".join(
                    str(p).strip() for p in (ff_u.get("first_name"), ff_u.get("last_name")) if p
                ).strip()
                return SimpleNamespace(
                    date=fdate,
                    origin_type="user",
                    from_user_id=int(ff_u["id"]) if ff_u.get("id") is not None else None,
                    from_chat_id=None,
                    saved_from_msg_id=None,
                    channel_post=None,
                    from_name=full,
                )
            if ff_c is not None:
                fmid = int(raw["forward_from_message_id"]) if raw.get("forward_from_message_id") else None
                return SimpleNamespace(
                    date=fdate,
                    origin_type="channel" if fmid else "chat",
                    from_user_id=None,
                    from_chat_id=int(ff_c["id"]) if ff_c.get("id") is not None else None,
                    saved_from_msg_id=fmid,
                    channel_post=fmid,
                    from_name=str(raw.get("forward_signature") or ff_c.get("title") or "").strip(),
                )
            if raw.get("forward_sender_name"):
                return SimpleNamespace(
                    date=fdate,
                    origin_type="hidden_user",
                    from_user_id=None,
                    from_chat_id=None,
                    saved_from_msg_id=None,
                    channel_post=None,
                    from_name=str(raw.get("forward_sender_name") or "").strip(),
                )
        return None

    def _populate_media(self, raw: dict[str, Any]) -> None:
        if isinstance(raw.get("venue"), dict):
            ven = raw["venue"]
            loc = ven.get("location") if isinstance(ven.get("location"), dict) else (raw.get("location") or {})
            lat = float(loc.get("latitude") or 0.0)
            lng = float(loc.get("longitude") or 0.0)
            self.geo = SimpleNamespace(lat=lat, long=lng)
            self.venue = SimpleNamespace(
                title=str(ven.get("title") or ""),
                address=str(ven.get("address") or ""),
            )
            self._media_uid = f"geo:{lat:.5f},{lng:.5f}"
            return

        if isinstance(raw.get("location"), dict):
            loc = raw["location"]
            lat = float(loc.get("latitude") or 0.0)
            lng = float(loc.get("longitude") or 0.0)
            self.geo = SimpleNamespace(lat=lat, long=lng)
            self._media_uid = f"geo:{lat:.5f},{lng:.5f}"
            return

        photos = raw.get("photo")
        if isinstance(photos, list) and photos:
            valid_p = [p for p in photos if isinstance(p, dict) and p.get("file_id")]
            if valid_p:
                best = max(
                    valid_p,
                    key=lambda p: (
                        int(p.get("file_size") or 0),
                        int(p.get("width") or 0) * int(p.get("height") or 0),
                    ),
                )
                self._file_id = str(best["file_id"])
                uq = str(best.get("file_unique_id") or self._file_id)
                sz = int(best.get("file_size") or 0)
                self.photo = SimpleNamespace(id=uq, file_id=self._file_id, file_unique_id=uq)
                self.file = SimpleNamespace(name="photo.jpg", mime_type="image/jpeg", size=sz)
                self._media_uid = f"photo:{uq}"
                self.is_media_caption = True
                return

        if isinstance(raw.get("sticker"), dict):
            stk = raw["sticker"]
            self._file_id = str(stk.get("file_id") or "")
            uq = str(stk.get("file_unique_id") or self._file_id)
            sz = int(stk.get("file_size") or 0)
            is_anim = bool(stk.get("is_animated"))
            is_vid = bool(stk.get("is_video"))
            mime = "application/x-tgsticker" if is_anim else ("video/webm" if is_vid else "image/webp")
            ext = ".tgs" if is_anim else (".webm" if is_vid else ".webp")
            thumbs: list[Any] = []
            th_d = stk.get("thumbnail") or stk.get("thumb")
            if isinstance(th_d, dict) and th_d.get("file_id"):
                ps = BotApiPhotoSize(
                    type="m",
                    w=int(th_d.get("width") or 128),
                    h=int(th_d.get("height") or 128),
                    size=int(th_d.get("file_size") or 1024),
                )
                ps.file_id = str(th_d["file_id"])
                ps.file_unique_id = str(th_d.get("file_unique_id") or "")
                thumbs.append(ps)
                self._thumb_file_id = ps.file_id
            self.sticker = SimpleNamespace(id=uq, file_id=self._file_id, size=sz, thumbs=thumbs, attributes=[])
            self.document = self.sticker
            self.file = SimpleNamespace(name=f"sticker{ext}", mime_type=mime, size=sz)
            self._media_uid = f"doc:{uq}"
            return

        if isinstance(raw.get("voice"), dict):
            vc = raw["voice"]
            self._file_id = str(vc.get("file_id") or "")
            uq = str(vc.get("file_unique_id") or self._file_id)
            sz = int(vc.get("file_size") or 0)
            dur = int(vc.get("duration") or 0)
            attrs = [types.DocumentAttributeAudio(duration=dur, voice=True)]
            self.voice = SimpleNamespace(id=uq, file_id=self._file_id, duration=dur)
            self.document = SimpleNamespace(id=uq, file_id=self._file_id, size=sz, attributes=attrs, thumbs=[])
            self.file = SimpleNamespace(
                name="voice.ogg",
                mime_type=str(vc.get("mime_type") or "audio/ogg"),
                size=sz,
            )
            self._media_uid = f"doc:{uq}"
            self.is_media_caption = True
            return

        if isinstance(raw.get("animation"), dict):
            anim = raw["animation"]
            self._file_id = str(anim.get("file_id") or "")
            uq = str(anim.get("file_unique_id") or self._file_id)
            sz = int(anim.get("file_size") or 0)
            fname = str(anim.get("file_name") or "animation.mp4")
            mime = str(anim.get("mime_type") or ("image/gif" if fname.lower().endswith(".gif") else "video/mp4"))
            self.gif = SimpleNamespace(id=uq, file_id=self._file_id)
            self.document = SimpleNamespace(id=uq, file_id=self._file_id, size=sz, attributes=[], thumbs=[])
            self.file = SimpleNamespace(name=fname, mime_type=mime, size=sz)
            self._media_uid = f"doc:{uq}"
            self.is_media_caption = True
            return

        vid = raw.get("video") if isinstance(raw.get("video"), dict) else (
            raw.get("video_note") if isinstance(raw.get("video_note"), dict) else None
        )
        if vid is not None:
            self._file_id = str(vid.get("file_id") or "")
            uq = str(vid.get("file_unique_id") or self._file_id)
            sz = int(vid.get("file_size") or 0)
            fname = str(vid.get("file_name") or "video.mp4")
            mime = str(vid.get("mime_type") or "video/mp4")
            self.video = SimpleNamespace(id=uq, file_id=self._file_id)
            self.document = SimpleNamespace(id=uq, file_id=self._file_id, size=sz, attributes=[], thumbs=[])
            self.file = SimpleNamespace(name=fname, mime_type=mime, size=sz)
            self._media_uid = f"doc:{uq}"
            self.is_media_caption = True
            return

        doc = raw.get("document") if isinstance(raw.get("document"), dict) else (
            raw.get("audio") if isinstance(raw.get("audio"), dict) else None
        )
        if doc is not None:
            self._file_id = str(doc.get("file_id") or "")
            uq = str(doc.get("file_unique_id") or self._file_id)
            sz = int(doc.get("file_size") or 0)
            default_name = "audio.mp3" if "audio" in raw else "file.bin"
            fname = str(doc.get("file_name") or default_name)
            mime = str(doc.get("mime_type") or "")
            self.document = SimpleNamespace(id=uq, file_id=self._file_id, size=sz, attributes=[], thumbs=[])
            self.file = SimpleNamespace(name=fname, mime_type=mime, size=sz)
            self._media_uid = f"doc:{uq}"
            self.is_media_caption = True


def _serialize_single_inline_button(btn: Any) -> dict[str, Any] | None:
    if isinstance(btn, dict):
        return btn
    inner = getattr(btn, "button", btn)
    btn_type = getattr(inner, "type", None)
    text = str(getattr(inner, "text", None) or getattr(btn, "text", "") or "")
    raw_data = getattr(btn_type, "data", None)
    if raw_data is None:
        raw_data = getattr(inner, "data", None)
    if raw_data is None:
        raw_data = getattr(btn, "data", None)
    if raw_data is not None:
        cb_str = (
            raw_data.decode("utf-8", errors="replace")
            if isinstance(raw_data, (bytes, bytearray))
            else str(raw_data)
        )
        return {"text": text, "callback_data": cb_str}

    url = getattr(btn_type, "url", None) or getattr(inner, "url", None) or getattr(btn, "url", None)
    if url:
        is_webview = "webview" in type(inner).__name__.lower() or (
            btn_type is not None and "webview" in type(btn_type).__name__.lower()
        )
        if is_webview:
            return {"text": text, "web_app": {"url": str(url)}}
        return {"text": text, "url": str(url)}
    return None


def serialize_reply_markup(buttons: Any, *, is_edit: bool = False) -> dict[str, Any] | None:
    """Convert Telethon `Button` matrices, `ReplyKeyboardMarkup`, and `ReplyKeyboardHide` to Bot API JSON."""
    if buttons is None or buttons == []:
        return {"inline_keyboard": []} if is_edit else None
    if isinstance(buttons, dict):
        return buttons
    if isinstance(buttons, types.ReplyKeyboardHide):
        return {"remove_keyboard": True}
    if isinstance(buttons, types.ReplyKeyboardMarkup):
        kb_rows: list[list[dict[str, Any]]] = []
        for row_obj in getattr(buttons, "rows", None) or ():
            out_row: list[dict[str, Any]] = []
            for b in getattr(row_obj, "buttons", None) or ():
                b_text = str(getattr(b, "text", "") or "")
                b_type = getattr(b, "type", None)
                web_url = getattr(b_type, "url", None) or getattr(b, "url", None)
                if web_url:
                    out_row.append({"text": b_text, "web_app": {"url": str(web_url)}})
                else:
                    out_row.append({"text": b_text})
            if out_row:
                kb_rows.append(out_row)
        out_kb: dict[str, Any] = {"keyboard": kb_rows}
        if getattr(buttons, "resize", False):
            out_kb["resize_keyboard"] = True
        if getattr(buttons, "persistent", False):
            out_kb["is_persistent"] = True
        if getattr(buttons, "single_use", False):
            out_kb["one_time_keyboard"] = True
        return out_kb

    if isinstance(buttons, types.ReplyInlineMarkup):
        inline_rows: list[list[dict[str, Any]]] = []
        for row_obj in getattr(buttons, "rows", None) or ():
            row_items = [
                item
                for item in (_serialize_single_inline_button(b) for b in (getattr(row_obj, "buttons", None) or ()))
                if item is not None
            ]
            if row_items:
                inline_rows.append(row_items)
        return {"inline_keyboard": inline_rows}

    if isinstance(buttons, Sequence) and not isinstance(buttons, (str, bytes)):
        seq = list(buttons)
        if not seq:
            return {"inline_keyboard": []} if is_edit else None
        if not isinstance(seq[0], Sequence) or isinstance(seq[0], (str, bytes, dict)):
            seq = [seq]
        out_rows: list[list[dict[str, Any]]] = []
        for row in seq:
            if not isinstance(row, Sequence) or isinstance(row, (str, bytes)):
                continue
            parsed_row = [
                item for item in (_serialize_single_inline_button(cell) for cell in row) if item is not None
            ]
            if parsed_row:
                out_rows.append(parsed_row)
        return {"inline_keyboard": out_rows}
    return None


def _inspect_local_file(
    file_arg: Any,
    *,
    default_name: str = "file.bin",
    mime_hint: str = "",
) -> tuple[str, int, str]:
    """Return `(file_name, byte_size, mime_type)` without copying large `Path` payloads into RAM."""
    if isinstance(file_arg, _BotApiLocalUpload):
        fname = file_arg.file_name or (file_arg.data.name if isinstance(file_arg.data, Path) else default_name)
        size = file_arg.data.stat().st_size if isinstance(file_arg.data, Path) else len(file_arg.data)
    elif isinstance(file_arg, Path):
        fname = file_arg.name or default_name
        size = file_arg.stat().st_size
    elif isinstance(file_arg, (bytes, bytearray)):
        fname = default_name
        size = len(file_arg)
    elif hasattr(file_arg, "read"):
        fname = str(getattr(file_arg, "name", "") or default_name)
        fname = Path(fname).name or default_name
        pos = file_arg.tell() if hasattr(file_arg, "tell") else 0
        if hasattr(file_arg, "seek"):
            file_arg.seek(0, io.SEEK_END)
            size = int(file_arg.tell())
            file_arg.seek(pos)
        else:
            raw = file_arg.read()
            size = len(raw)
    else:
        fname = default_name
        size = 0

    clean_mime = (mime_hint or "").split(";", 1)[0].strip().lower()
    if not clean_mime:
        guessed, _ = mimetypes.guess_type(fname)
        clean_mime = (guessed or "application/octet-stream").lower()
    return fname, size, clean_mime


def _open_multipart_part(
    file_arg: Any,
    *,
    file_name: str,
    mime_type: str,
    opened_handles: list[io.BufferedReader],
) -> tuple[str, Any, str]:
    if isinstance(file_arg, _BotApiLocalUpload):
        inner = file_arg.data
        if isinstance(inner, Path):
            fh = inner.open("rb")
            opened_handles.append(fh)
            return (file_name, fh, mime_type)
        return (file_name, inner, mime_type)
    if isinstance(file_arg, Path):
        fh = file_arg.open("rb")
        opened_handles.append(fh)
        return (file_name, fh, mime_type)
    if isinstance(file_arg, (bytes, bytearray)):
        return (file_name, bytes(file_arg), mime_type)
    if hasattr(file_arg, "seek"):
        with contextlib.suppress(Exception):
            file_arg.seek(0)
    return (file_name, file_arg, mime_type)


class HttpBotClient:
    """Duck-typed `self.bot` implementation over pure HTTP Telegram Bot API (`httpx`).

    Intentionally NOT callable (`callable(self.bot) == False`) so all raw MTProto TL fallbacks
    in `BridgeCore` cleanly short-circuit to the explicit helper methods below.
    """

    def __init__(
        self,
        *,
        bot_token: str,
        store: Store | None = None,
        base_url: str = OFFICIAL_BOT_API_URL,
        proxy: str = "",
        max_upload_mb: int = 50,
        http_client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._token = (bot_token or "").strip()
        if not self._token:
            raise ValueError("TG_BOT_TOKEN is required for HttpBotClient")
        self.store = store
        self._base_url = (base_url or OFFICIAL_BOT_API_URL).strip().rstrip("/")
        self._proxy = normalize_httpx_proxy(proxy)
        self.max_upload_mb = max(1, min(2000, int(max_upload_mb)))
        self.max_upload_bytes = self.max_upload_mb * 1024 * 1024

        self._external_http = http_client is not None
        self._http = http_client
        self._transport = transport
        self._me: BotApiUser | None = None

        self._known_topics: set[tuple[int, int]] = set()
        self._forum_chats: set[int] = set()
        self._msg_threads: BoundedLRUCache[tuple[int, int], int] = BoundedLRUCache(max_items=4000)
        self._msg_cache: BoundedLRUCache[tuple[int, int], BotApiMessage] = BoundedLRUCache(max_items=2000)

    def _ensure_http(self) -> httpx.AsyncClient:
        if self._http is None:
            kw: dict[str, Any] = {
                "timeout": httpx.Timeout(120.0, connect=15.0),
                "limits": httpx.Limits(max_connections=20, max_keepalive_connections=10),
                "trust_env": False,
            }
            if self._transport is not None:
                kw["transport"] = self._transport
            elif self._proxy:
                kw["proxy"] = self._proxy
            self._http = httpx.AsyncClient(**kw)
        return self._http

    async def start(self) -> BotApiUser:
        me = await self.get_me()
        with contextlib.suppress(Exception):
            await self._call("deleteWebhook", json_body={"drop_pending_updates": False})
        return me

    async def close(self) -> None:
        if self._http is not None and not self._external_http:
            client, self._http = self._http, None
            await client.aclose()

    async def disconnect(self) -> None:
        await self.close()

    def remember_message(self, msg: BotApiMessage) -> BotApiMessage:
        if msg.chat_id:
            cid = int(msg.chat_id)
            if msg.chat.forum or msg.message_thread_id > 0:
                self._forum_chats.add(cid)
            if msg.message_thread_id > 0:
                self._known_topics.add((cid, int(msg.message_thread_id)))
            if msg.id > 0:
                key = (cid, int(msg.id))
                self._msg_cache[key] = msg
                if msg.message_thread_id > 1:
                    self._msg_threads[key] = int(msg.message_thread_id)
        if msg.reply_to_message is not None and msg.reply_to_message.id > 0:
            r_msg = msg.reply_to_message
            r_cid = int(r_msg.chat_id or msg.chat_id)
            if r_cid:
                if r_msg.chat.forum or r_msg.message_thread_id > 0:
                    self._forum_chats.add(r_cid)
                if r_msg.message_thread_id > 0:
                    self._known_topics.add((r_cid, int(r_msg.message_thread_id)))
                r_key = (r_cid, int(r_msg.id))
                self._msg_cache[r_key] = r_msg
                if r_msg.message_thread_id > 1:
                    self._msg_threads[r_key] = int(r_msg.message_thread_id)
                elif msg.message_thread_id > 1:
                    self._msg_threads[r_key] = int(msg.message_thread_id)
        return msg

    async def _call(
        self,
        method: str,
        *,
        json_body: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        timeout: float | httpx.Timeout | None = None,
    ) -> Any:
        http = self._ensure_http()
        url = f"{self._base_url}/bot{self._token}/{method}"
        req_kw: dict[str, Any] = {}
        if timeout is not None:
            req_kw["timeout"] = timeout

        if files is not None:
            encoded_data = {
                k: (
                    json.dumps(v, ensure_ascii=False, separators=(",", ":"))
                    if isinstance(v, (dict, list))
                    else ("true" if v is True else ("false" if v is False else str(v)))
                )
                for k, v in (data or {}).items()
                if v is not None
            }
            resp = await http.post(url, data=encoded_data, files=files, **req_kw)
        else:
            clean_json = {k: v for k, v in (json_body or {}).items() if v is not None}
            resp = await http.post(url, json=clean_json, **req_kw)

        if resp.status_code == 413:
            raise BotApiPayloadTooLargeError(method, "Request Entity Too Large (HTTP 413)")

        try:
            payload = resp.json()
        except ValueError as exc:
            if resp.status_code >= 500:
                raise BotApiError(method, f"HTTP {resp.status_code}", status_code=resp.status_code) from exc
            raise BotApiError(
                method,
                f"Non-JSON response (HTTP {resp.status_code}): {resp.text[:200]}",
                status_code=resp.status_code,
            ) from exc

        if not isinstance(payload, dict) or not payload.get("ok"):
            err_code = int((payload.get("error_code") if isinstance(payload, dict) else None) or resp.status_code or 400)
            desc = str(
                (payload.get("description") if isinstance(payload, dict) else None) or f"HTTP {err_code}"
            )
            params = (
                payload.get("parameters")
                if (isinstance(payload, dict) and isinstance(payload.get("parameters"), dict))
                else {}
            )
            if err_code == 429:
                retry_after = int(params.get("retry_after") or 5)
                raise BotApiFloodWaitError(method, desc, retry_after=retry_after, parameters=params)
            if err_code == 413 or "request entity too large" in desc.lower():
                raise BotApiPayloadTooLargeError(method, desc)
            raise BotApiError(method, desc, status_code=err_code, parameters=params)

        return payload.get("result")

    def _resolve_thread_and_reply(
        self,
        chat_id: int,
        reply_to: int | None,
    ) -> tuple[int | None, dict[str, Any] | None]:
        """Disambiguate Telethon `reply_to` into Bot API `(message_thread_id, reply_parameters)`."""
        if reply_to is None:
            return None, None
        rid = int(reply_to)
        if rid <= 0:
            return None, None
        cid = int(chat_id)

        is_forum_chat = cid in self._forum_chats or (
            self.store is not None
            and cid
            in {
                c
                for c in (
                    self.store.forum_chat,
                    self.store.main_forum_chat,
                    self.store.oa_forum_chat,
                )
                if c is not None
            }
        )
        is_topic_root = (
            (cid, rid) in self._known_topics
            or (rid == 1 and is_forum_chat)
            or (self.store is not None and self.store.thread_for_topic(cid, rid) is not None)
        )
        if is_topic_root:
            # General topic (`topic_id == 1`) posts cleanly when `message_thread_id` is omitted
            return (rid if rid > 1 else None), None

        reply_params: dict[str, Any] = {
            "message_id": rid,
            "allow_sending_without_reply": True,
        }
        thread_id: int | None = None
        cached_tid = self._msg_threads.get((cid, rid))
        if cached_tid is not None and cached_tid > 1:
            thread_id = int(cached_tid)
        elif self.store is not None:
            entry = self.store.wx_entry_for_tg(cid, rid, side="bot") or self.store.wx_entry_for_tg(
                cid,
                rid,
                side="user",
            )
            if entry and entry[0]:
                t_hit = self.store.topic_for_thread(str(entry[0]))
                if t_hit is not None and int(t_hit[0]) == cid and int(t_hit[1]) > 1:
                    thread_id = int(t_hit[1])
        return thread_id, reply_params

    async def get_me(self) -> BotApiUser:
        if self._me is None:
            res = await self._call("getMe")
            self._me = BotApiUser.from_dict(res if isinstance(res, dict) else {})
        return self._me

    async def get_entity(self, chat_id: int) -> BotApiChat:
        res = await self._call("getChat", json_body={"chat_id": int(chat_id)})
        return BotApiChat.from_dict(res if isinstance(res, dict) else {"id": int(chat_id)})

    async def export_chat_invite_link(self, chat_id: int) -> str:
        cid = int(chat_id)
        with contextlib.suppress(Exception):
            chat = await self.get_entity(cid)
            if chat.invite_link:
                return chat.invite_link
        res = await self._call("exportChatInviteLink", json_body={"chat_id": cid})
        return str(res or "").strip()

    async def set_bot_commands(self, scopes: Sequence[tuple[Any, Sequence[tuple[str, str]]]]) -> bool:
        ok = True
        for scope_obj, items in scopes:
            cls_name = type(scope_obj).__name__
            if "Users" in cls_name:
                scope_json = {"type": "all_private_chats"}
            elif "Chats" in cls_name:
                scope_json = {"type": "all_group_chats"}
            else:
                scope_json = {"type": "default"}
            cmds = [{"command": cmd, "description": desc} for cmd, desc in items]
            try:
                await self._call("setMyCommands", json_body={"scope": scope_json, "commands": cmds})
            except Exception as exc:
                ok = False
                log.warning("Could not set Bot API commands for %s: %s", scope_json["type"], exc)
        return ok

    async def create_forum_topic(self, forum_chat: int, *, title: str, icon_color: int = 0) -> int:
        cid = int(forum_chat)
        body: dict[str, Any] = {
            "chat_id": cid,
            "name": (title or "WeChat")[:128],
        }
        if int(icon_color or 0) in _ALLOWED_TOPIC_ICON_COLORS:
            body["icon_color"] = int(icon_color)
        res = await self._call("createForumTopic", json_body=body)
        tid = int((res or {}).get("message_thread_id") or 1)
        self._known_topics.add((cid, tid))
        return tid

    async def close_forum_topic(self, chat_id: int, topic_id: int) -> None:
        if int(topic_id) <= 1:
            return
        try:
            await self._call(
                "closeForumTopic",
                json_body={"chat_id": int(chat_id), "message_thread_id": int(topic_id)},
            )
        except BotApiError as exc:
            if "topic_not_modified" in exc.description.lower() or "topic_closed" in exc.description.lower():
                return
            raise

    async def edit_forum_topic_title(self, chat_id: int, topic_id: int, title: str) -> None:
        if int(topic_id) <= 0:
            return
        try:
            await self._call(
                "editForumTopic",
                json_body={
                    "chat_id": int(chat_id),
                    "message_thread_id": int(topic_id),
                    "name": (title or "WeChat")[:128],
                },
            )
        except BotApiError as exc:
            if "not_modified" in exc.description.lower() or "not modified" in exc.description.lower():
                return
            raise

    async def edit_chat_title(self, chat_id: int, title: str) -> None:
        try:
            await self._call(
                "setChatTitle",
                json_body={"chat_id": int(chat_id), "title": (title or "WeChat")[:128]},
            )
        except BotApiError as exc:
            if "not_modified" in exc.description.lower() or "not modified" in exc.description.lower():
                return
            raise

    async def set_chat_photo(self, chat_id: int, jpeg_bytes: bytes) -> None:
        await self._call(
            "setChatPhoto",
            data={"chat_id": int(chat_id)},
            files={"photo": ("avatar.jpg", jpeg_bytes, "image/jpeg")},
        )

    async def upload_file(self, file_data: bytes | Path, *, file_name: str = "") -> _BotApiLocalUpload:
        resolved = file_name or (file_data.name if isinstance(file_data, Path) else "file.bin")
        return _BotApiLocalUpload(data=file_data, file_name=resolved)

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        parse_mode: str | None = "html",
        reply_to: int | None = None,
        buttons: Any = None,
        silent: bool = False,
        link_preview: bool = True,
        **_extra: Any,
    ) -> BotApiMessage:
        cid = int(chat_id)
        thread_id, reply_params = self._resolve_thread_and_reply(cid, reply_to)
        body: dict[str, Any] = {
            "chat_id": cid,
            "text": text or "\u200b",
            "disable_notification": bool(silent),
            "link_preview_options": {"is_disabled": not bool(link_preview)},
        }
        if parse_mode and parse_mode.lower() == "html":
            body["parse_mode"] = "HTML"
        if thread_id is not None:
            body["message_thread_id"] = thread_id
        if reply_params is not None:
            body["reply_parameters"] = reply_params
        markup = serialize_reply_markup(buttons, is_edit=False)
        if markup is not None:
            body["reply_markup"] = markup

        res = await self._call("sendMessage", json_body=body)
        msg = BotApiMessage.from_dict(res if isinstance(res, dict) else {"chat": {"id": cid}})
        if thread_id is not None and msg.message_thread_id == 0:
            msg.message_thread_id = thread_id
        return self.remember_message(msg)

    async def _send_oversize_fallback_notice(
        self,
        chat_id: int,
        *,
        file_name: str,
        byte_size: int,
        caption: str | None,
        reply_to: int | None,
        silent: bool,
    ) -> BotApiMessage:
        limit_hint = (
            "可在 <code>config.toml</code> 将 <code>[telegram].bot_api_base_url</code> 指向自建 Local Bot API 并调大 "
            "<code>bot_api_max_upload_mb</code>"
            if self._base_url == OFFICIAL_BOT_API_URL
            else "可在 <code>config.toml</code> 调大 <code>[telegram].bot_api_max_upload_mb</code>"
        )
        notice = (
            f"⚠️ <b>大文件暂未上传至 Telegram</b>：<code>{escape_html(file_name)}</code>"
            f"（{escape_html(format_human_bytes(byte_size))}，超出当前 Bot API 上限 <code>{self.max_upload_mb} MB</code>）\n"
            f"请在微信端查看原文件，或{limit_hint}。"
        )
        full_html = f"{caption}\n{notice}" if (caption and caption.strip()) else notice
        sent_notice = await self.send_message(
            chat_id,
            full_html,
            parse_mode="html",
            reply_to=reply_to,
            silent=silent,
            link_preview=False,
        )
        sent_notice.oversize_degraded = True
        return sent_notice

    @staticmethod
    def _classify_bot_api_upload_method(
        *,
        file_name: str,
        mime_type: str,
        force_document: bool,
        voice_note: bool,
        nosound_video: bool,
        attributes: Sequence[Any] | None,
        caption: str | None,
    ) -> tuple[str, str, dict[str, Any]]:
        """Return `(bot_api_method, multipart_field_name, extra_form_fields)`."""
        attrs = list(attributes or ())
        has_sticker_attr = any(isinstance(a, types.DocumentAttributeSticker) for a in attrs)
        audio_attr = next((a for a in attrs if isinstance(a, types.DocumentAttributeAudio)), None)
        video_attr = next((a for a in attrs if isinstance(a, types.DocumentAttributeVideo)), None)
        ext = Path(file_name).suffix.lower()

        if not force_document and has_sticker_attr:
            return "sendSticker", "sticker", {}

        if not force_document and (voice_note or (audio_attr is not None and getattr(audio_attr, "voice", False))):
            extra_v: dict[str, Any] = {}
            dur = int(getattr(audio_attr, "duration", 0) or 0) if audio_attr is not None else 0
            if dur > 0:
                extra_v["duration"] = dur
            return "sendVoice", "voice", extra_v

        if force_document:
            return "sendDocument", "document", {}

        if ext == ".gif" or mime_type == "image/gif" or (nosound_video and ext == ".mp4"):
            return "sendAnimation", "animation", {}

        if ext in _IMAGE_EXTENSIONS or (
            mime_type.startswith("image/") and mime_type not in ("image/gif", "image/webp", "image/svg+xml")
        ):
            return "sendPhoto", "photo", {}

        if video_attr is not None or ext in _VIDEO_EXTENSIONS or mime_type.startswith("video/"):
            extra_vid: dict[str, Any] = {}
            if video_attr is not None:
                for src_k, dst_k in (("duration", "duration"), ("w", "width"), ("h", "height")):
                    val = int(getattr(video_attr, src_k, 0) or 0)
                    if val > 0:
                        extra_vid[dst_k] = val
            return "sendVideo", "video", extra_vid

        if audio_attr is not None and ext in _AUDIO_EXTENSIONS:
            extra_aud: dict[str, Any] = {}
            dur_a = int(getattr(audio_attr, "duration", 0) or 0)
            if dur_a > 0:
                extra_aud["duration"] = dur_a
            return "sendAudio", "audio", extra_aud

        return "sendDocument", "document", {}

    async def _send_media_group(
        self,
        chat_id: int,
        items: Sequence[Any],
        *,
        caption: str | None,
        parse_mode: str | None,
        force_document: bool,
        reply_to: int | None,
        silent: bool,
    ) -> list[BotApiMessage]:
        cid = int(chat_id)
        if len(items) == 1:
            single = await self.send_file(
                cid,
                items[0],
                caption=caption,
                parse_mode=parse_mode,
                force_document=force_document,
                reply_to=reply_to,
                silent=silent,
            )
            return [single] if not isinstance(single, list) else single

        inspected: list[tuple[Any, str, int, str]] = []
        total_bytes = 0
        has_single_oversize = False
        for idx, item in enumerate(items):
            fname, sz, mime = _inspect_local_file(item, default_name=f"item_{idx + 1}.bin")
            total_bytes += sz
            if sz > self.max_upload_bytes:
                has_single_oversize = True
            inspected.append((item, fname, sz, mime))

        async def _deliver_items_individually() -> list[BotApiMessage]:
            results: list[BotApiMessage] = []
            for idx, (item, _fname, _sz, _mime) in enumerate(inspected):
                item_cap = caption if idx == 0 else None
                sent_one = await self.send_file(
                    cid,
                    item,
                    caption=item_cap,
                    parse_mode=parse_mode,
                    force_document=force_document,
                    reply_to=reply_to,
                    silent=silent if idx == 0 else True,
                )
                if isinstance(sent_one, list):
                    results.extend(sent_one)
                else:
                    results.append(sent_one)
            return results

        # When any single item or combined album payload exceeds the per-request upload limit,
        # deliver item-by-item so valid siblings still arrive and msgmap preserves 1:1 alignment.
        if has_single_oversize or total_bytes > self.max_upload_bytes:
            return await _deliver_items_individually()

        thread_id, reply_params = self._resolve_thread_and_reply(cid, reply_to)
        types_in_group: list[str] = []
        for _item, fname, _sz, mime in inspected:
            ext = Path(fname).suffix.lower()
            if force_document:
                types_in_group.append("document")
            elif ext in _IMAGE_EXTENSIONS or (
                mime.startswith("image/")
                and ext not in (".gif", ".webp", ".svg")
                and mime not in ("image/gif", "image/webp", "image/svg+xml")
            ):
                types_in_group.append("photo")
            elif ext in _VIDEO_EXTENSIONS or mime.startswith("video/"):
                types_in_group.append("video")
            else:
                types_in_group.append("document")

        # Telegram forbids mixing `document` with `photo`/`video` in one `sendMediaGroup`
        if "document" in types_in_group and any(t != "document" for t in types_in_group):
            types_in_group = ["document"] * len(inspected)

        media_json: list[dict[str, Any]] = []
        files_dict: dict[str, Any] = {}
        opened: list[io.BufferedReader] = []
        hit_413 = False
        res: Any = None
        try:
            for idx, ((item, fname, _sz, mime), mtype) in enumerate(zip(inspected, types_in_group, strict=True)):
                attach_key = f"file{idx}"
                files_dict[attach_key] = _open_multipart_part(
                    item,
                    file_name=fname,
                    mime_type=mime,
                    opened_handles=opened,
                )
                entry: dict[str, Any] = {"type": mtype, "media": f"attach://{attach_key}"}
                if mtype == "video":
                    entry["supports_streaming"] = True
                if idx == 0 and caption:
                    entry["caption"] = caption
                    if parse_mode and parse_mode.lower() == "html":
                        entry["parse_mode"] = "HTML"
                media_json.append(entry)

            form: dict[str, Any] = {
                "chat_id": cid,
                "media": media_json,
                "disable_notification": bool(silent),
            }
            if thread_id is not None:
                form["message_thread_id"] = thread_id
            if reply_params is not None:
                form["reply_parameters"] = reply_params

            try:
                res = await self._call("sendMediaGroup", data=form, files=files_dict)
            except BotApiPayloadTooLargeError:
                hit_413 = True
        finally:
            for fh in opened:
                with contextlib.suppress(Exception):
                    fh.close()

        if hit_413:
            return await _deliver_items_individually()

        out_msgs: list[BotApiMessage] = []
        for raw_m in res if isinstance(res, list) else []:
            if isinstance(raw_m, dict):
                m = BotApiMessage.from_dict(raw_m)
                if thread_id is not None and m.message_thread_id == 0:
                    m.message_thread_id = thread_id
                out_msgs.append(self.remember_message(m))
        return out_msgs

    async def send_file(
        self,
        chat_id: int,
        file_arg: Any,
        *,
        caption: str | None = None,
        parse_mode: str | None = "html",
        force_document: bool = False,
        reply_to: int | None = None,
        buttons: Any = None,
        silent: bool = False,
        voice_note: bool = False,
        supports_streaming: bool = False,
        attributes: Sequence[Any] | None = None,
        mime_type: str | None = None,
        nosound_video: bool = False,
        **_extra: Any,
    ) -> Any:
        cid = int(chat_id)

        if isinstance(file_arg, list):
            return await self._send_media_group(
                cid,
                file_arg,
                caption=caption,
                parse_mode=parse_mode,
                force_document=force_document,
                reply_to=reply_to,
                silent=silent,
            )

        thread_id, reply_params = self._resolve_thread_and_reply(cid, reply_to)
        markup = serialize_reply_markup(buttons, is_edit=False)

        if isinstance(file_arg, types.InputMediaVenue):
            gp = file_arg.geo_point
            v_body: dict[str, Any] = {
                "chat_id": cid,
                "latitude": float(getattr(gp, "lat", 0.0)),
                "longitude": float(getattr(gp, "long", 0.0)),
                "title": str(getattr(file_arg, "title", "") or "位置"),
                "address": str(getattr(file_arg, "address", "") or "位置"),
                "disable_notification": bool(silent),
            }
            if thread_id is not None:
                v_body["message_thread_id"] = thread_id
            if reply_params is not None:
                v_body["reply_parameters"] = reply_params
            if markup is not None:
                v_body["reply_markup"] = markup
            res_v = await self._call("sendVenue", json_body=v_body)
            msg_v = BotApiMessage.from_dict(res_v if isinstance(res_v, dict) else {"chat": {"id": cid}})
            if thread_id is not None and msg_v.message_thread_id == 0:
                msg_v.message_thread_id = thread_id
            return self.remember_message(msg_v)

        if isinstance(file_arg, types.InputMediaGeoPoint):
            gp = file_arg.geo_point
            g_body: dict[str, Any] = {
                "chat_id": cid,
                "latitude": float(getattr(gp, "lat", 0.0)),
                "longitude": float(getattr(gp, "long", 0.0)),
                "disable_notification": bool(silent),
            }
            if thread_id is not None:
                g_body["message_thread_id"] = thread_id
            if reply_params is not None:
                g_body["reply_parameters"] = reply_params
            if markup is not None and not caption:
                g_body["reply_markup"] = markup
            res_g = await self._call("sendLocation", json_body=g_body)
            msg_g = BotApiMessage.from_dict(res_g if isinstance(res_g, dict) else {"chat": {"id": cid}})
            if thread_id is not None and msg_g.message_thread_id == 0:
                msg_g.message_thread_id = thread_id
            self.remember_message(msg_g)
            if caption and caption.strip():
                follow_kw: dict[str, Any] = {
                    "parse_mode": parse_mode or "html",
                    "silent": True,
                    "reply_to": msg_g.id or reply_to,
                }
                if buttons is not None:
                    follow_kw["buttons"] = buttons
                await send_html_chunked(self, cid, caption, **follow_kw)
            return msg_g

        fname, byte_size, resolved_mime = _inspect_local_file(
            file_arg,
            default_name="voice.ogg" if voice_note else "file.bin",
            mime_hint=mime_type or "",
        )
        if byte_size > self.max_upload_bytes:
            return await self._send_oversize_fallback_notice(
                cid,
                file_name=fname,
                byte_size=byte_size,
                caption=caption,
                reply_to=reply_to,
                silent=silent,
            )

        method, field_name, extra_fields = self._classify_bot_api_upload_method(
            file_name=fname,
            mime_type=resolved_mime,
            force_document=force_document,
            voice_note=voice_note,
            nosound_video=nosound_video,
            attributes=attributes,
            caption=caption,
        )

        form_data: dict[str, Any] = {
            "chat_id": cid,
            "disable_notification": bool(silent),
            **extra_fields,
        }
        if method == "sendVideo" and supports_streaming:
            form_data["supports_streaming"] = True
        if method != "sendSticker" and caption:
            form_data["caption"] = caption
            if parse_mode and parse_mode.lower() == "html":
                form_data["parse_mode"] = "HTML"
        if thread_id is not None:
            form_data["message_thread_id"] = thread_id
        if reply_params is not None:
            form_data["reply_parameters"] = reply_params
        if markup is not None:
            form_data["reply_markup"] = markup

        opened_single: list[io.BufferedReader] = []
        try:
            part = _open_multipart_part(
                file_arg,
                file_name=fname,
                mime_type=resolved_mime,
                opened_handles=opened_single,
            )
            try:
                res = await self._call(method, data=form_data, files={field_name: part})
            except BotApiPayloadTooLargeError:
                return await self._send_oversize_fallback_notice(
                    cid,
                    file_name=fname,
                    byte_size=byte_size or (self.max_upload_bytes + 1),
                    caption=caption,
                    reply_to=reply_to,
                    silent=silent,
                )
        finally:
            for fh in opened_single:
                with contextlib.suppress(Exception):
                    fh.close()

        sent = BotApiMessage.from_dict(res if isinstance(res, dict) else {"chat": {"id": cid}})
        if thread_id is not None and sent.message_thread_id == 0:
            sent.message_thread_id = thread_id
        return self.remember_message(sent)

    async def edit_message(
        self,
        chat_id: int,
        msg_id: int,
        text: str | None = None,
        *,
        file: Any = None,
        force_document: bool = False,
        buttons: Any = None,
        parse_mode: str | None = "html",
        supports_streaming: bool = False,
        **_extra: Any,
    ) -> BotApiMessage | None:
        cid = int(chat_id)
        mid = int(msg_id)
        markup = serialize_reply_markup(buttons, is_edit=True)

        if file is not None:
            fname, byte_size, mime = _inspect_local_file(file)
            if byte_size > self.max_upload_bytes:
                raise BotApiPayloadTooLargeError(
                    "editMessageMedia",
                    f"File {fname} ({byte_size} bytes) exceeds {self.max_upload_mb} MB cap",
                )
            ext = Path(fname).suffix.lower()
            if force_document:
                mtype = "document"
            elif ext in _IMAGE_EXTENSIONS or (mime.startswith("image/") and ext not in (".gif", ".webp")):
                mtype = "photo"
            elif ext in _VIDEO_EXTENSIONS or mime.startswith("video/"):
                mtype = "video"
            else:
                mtype = "document"

            media_obj: dict[str, Any] = {"type": mtype, "media": "attach://media0"}
            if text is not None:
                media_obj["caption"] = text
                if parse_mode and parse_mode.lower() == "html" and text:
                    media_obj["parse_mode"] = "HTML"
            if mtype == "video" and supports_streaming:
                media_obj["supports_streaming"] = True

            form: dict[str, Any] = {
                "chat_id": cid,
                "message_id": mid,
                "media": media_obj,
            }
            if markup is not None:
                form["reply_markup"] = markup

            opened_edit: list[io.BufferedReader] = []
            try:
                part = _open_multipart_part(
                    file,
                    file_name=fname,
                    mime_type=mime,
                    opened_handles=opened_edit,
                )
                res_m = await self._call("editMessageMedia", data=form, files={"media0": part})
            except BotApiError as exc:
                if "message is not modified" in exc.description.lower():
                    return self._msg_cache.get((cid, mid))
                raise
            finally:
                for fh in opened_edit:
                    with contextlib.suppress(Exception):
                        fh.close()
            if isinstance(res_m, dict):
                return self.remember_message(BotApiMessage.from_dict(res_m))
            return self._msg_cache.get((cid, mid))

        cached = self._msg_cache.get((cid, mid))
        prefer_caption = bool(cached is not None and cached.is_media_caption)

        async def _try_text() -> BotApiMessage | None:
            body_t: dict[str, Any] = {
                "chat_id": cid,
                "message_id": mid,
                "text": text or "\u200b",
                "link_preview_options": {"is_disabled": True},
            }
            if parse_mode and parse_mode.lower() == "html":
                body_t["parse_mode"] = "HTML"
            if markup is not None:
                body_t["reply_markup"] = markup
            res_t = await self._call("editMessageText", json_body=body_t)
            if isinstance(res_t, dict):
                return self.remember_message(BotApiMessage.from_dict(res_t))
            return cached

        async def _try_caption() -> BotApiMessage | None:
            body_c: dict[str, Any] = {
                "chat_id": cid,
                "message_id": mid,
                "caption": text or "",
            }
            if parse_mode and parse_mode.lower() == "html" and text:
                body_c["parse_mode"] = "HTML"
            if markup is not None:
                body_c["reply_markup"] = markup
            res_c = await self._call("editMessageCaption", json_body=body_c)
            if isinstance(res_c, dict):
                return self.remember_message(BotApiMessage.from_dict(res_c))
            return cached

        primary, secondary = (_try_caption, _try_text) if prefer_caption else (_try_text, _try_caption)
        try:
            return await primary()
        except BotApiError as exc:
            low = exc.description.lower()
            if "message is not modified" in low:
                return cached
            if "no text in the message" in low or "no caption in the message" in low or "message_empty" in low:
                try:
                    return await secondary()
                except BotApiError as exc2:
                    if "message is not modified" in exc2.description.lower():
                        return cached
                    raise
            raise

    async def delete_messages(self, chat_id: int, msg_ids: Sequence[int] | int) -> None:
        cid = int(chat_id)
        ids = [int(msg_ids)] if isinstance(msg_ids, int) else [int(x) for x in msg_ids if int(x) > 0]
        if not ids:
            return
        if len(ids) == 1:
            await self._call("deleteMessage", json_body={"chat_id": cid, "message_id": ids[0]})
            return
        for start in range(0, len(ids), 100):
            chunk = ids[start : start + 100]
            await self._call("deleteMessages", json_body={"chat_id": cid, "message_ids": chunk})

    async def get_messages(
        self,
        chat_id: int,
        *,
        ids: Sequence[int] | int,
    ) -> list[BotApiMessage | None] | BotApiMessage | None:
        cid = int(chat_id)
        if isinstance(ids, int):
            return self._msg_cache.get((cid, int(ids)))
        return [self._msg_cache.get((cid, int(mid))) for mid in ids]

    async def download_media(
        self,
        msg_or_media: Any,
        *,
        thumb: Any = None,
        file: Any = bytes,
    ) -> bytes | Path:
        file_id = ""
        if thumb is not None:
            file_id = str(getattr(thumb, "file_id", "") or getattr(msg_or_media, "_thumb_file_id", "") or "")
        if not file_id:
            file_id = str(
                getattr(msg_or_media, "_file_id", "")
                or getattr(msg_or_media, "file_id", "")
                or ""
            )
        if not file_id:
            raise BotApiError("getFile", "Message carries no downloadable Bot API file_id", status_code=400)

        try:
            info = await self._call("getFile", json_body={"file_id": file_id})
        except BotApiError as exc:
            if "file is too big" in exc.description.lower():
                raise BotApiFileTooBigError(exc.description) from exc
            raise

        file_path = str((info or {}).get("file_path") or "").strip()
        if not file_path:
            raise BotApiError("getFile", f"Empty file_path returned for {file_id}", status_code=500)

        out_path: Path | None = Path(file) if isinstance(file, (str, Path)) else None

        # Self-hosted Local Bot API Server returns absolute local filesystem paths directly
        local_cand = Path(file_path)
        if local_cand.is_absolute() and await asyncio.to_thread(local_cand.is_file):
            if out_path is not None:
                await asyncio.to_thread(shutil.copyfile, local_cand, out_path)
                return out_path
            return await asyncio.to_thread(local_cand.read_bytes)

        http = self._ensure_http()
        dl_url = f"{self._base_url}/file/bot{self._token}/{file_path.lstrip('/')}"
        if out_path is not None:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            async with http.stream("GET", dl_url) as resp:
                if resp.status_code >= 400:
                    raise BotApiError(
                        "downloadFile",
                        f"HTTP {resp.status_code} downloading {file_path}",
                        status_code=resp.status_code,
                    )
                with out_path.open("wb") as fh:
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        fh.write(chunk)
            return out_path

        resp = await http.get(dl_url)
        if resp.status_code >= 400:
            raise BotApiError(
                "downloadFile",
                f"HTTP {resp.status_code} downloading {file_path}",
                status_code=resp.status_code,
            )
        return resp.content

    async def get_updates(
        self,
        *,
        offset: int | None = None,
        timeout: int = 30,
        allowed_updates: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        body: dict[str, Any] = {
            "timeout": max(0, int(timeout)),
            "allowed_updates": list(
                allowed_updates
                or ("message", "edited_message", "callback_query", "message_reaction")
            ),
        }
        if offset is not None:
            body["offset"] = int(offset)
        res = await self._call(
            "getUpdates",
            json_body=body,
            timeout=httpx.Timeout(float(timeout) + 20.0, connect=15.0),
        )
        return [u for u in res if isinstance(u, dict)] if isinstance(res, list) else []

    async def answer_callback_query(
        self,
        callback_query_id: str,
        text: str = "",
        *,
        show_alert: bool = False,
    ) -> None:
        cb_id = (callback_query_id or "").strip()
        if not cb_id:
            return
        body: dict[str, Any] = {
            "callback_query_id": cb_id,
            "show_alert": bool(show_alert),
        }
        if text:
            body["text"] = text[:200]
        with contextlib.suppress(Exception):
            await self._call("answerCallbackQuery", json_body=body)


class BotApiMessageEvent:
    """Duck-typed message event matching Telethon `events.NewMessage.Event` / `MessageEdited.Event`."""

    def __init__(self, bot: HttpBotClient, message: BotApiMessage) -> None:
        self.bot = bot
        self.message = message
        self.chat_id = message.chat_id
        self.sender_id = message.sender_id
        self.raw_text = message.raw_text
        self.is_private = (message.chat.type == "private") or (message.chat_id > 0)

    async def get_chat(self) -> BotApiChat:
        return self.message.chat

    async def get_reply_message(self) -> BotApiMessage | None:
        from .utils.tg_helpers import extract_topic_and_reply

        _topic_id, reply_msg_id = extract_topic_and_reply(self.message)
        if reply_msg_id is None:
            return None
        if self.message.reply_to_message is not None and self.message.reply_to_message.id == int(reply_msg_id):
            return self.message.reply_to_message
        res = await self.bot.get_messages(self.chat_id, ids=int(reply_msg_id))
        return res if isinstance(res, BotApiMessage) else None

    async def delete(self) -> None:
        if self.message.id > 0:
            await self.bot.delete_messages(self.chat_id, [self.message.id])


_IGNORED_BOT_SERVICE_KEYS = frozenset(
    {
        "forum_topic_created",
        "forum_topic_closed",
        "forum_topic_reopened",
        "general_forum_topic_hidden",
        "general_forum_topic_unhidden",
        "pinned_message",
        "new_chat_photo",
        "delete_chat_photo",
        "new_chat_members",
        "left_chat_member",
        "group_chat_created",
        "supergroup_chat_created",
        "channel_chat_created",
    }
)


class BotApiPoller:
    """Concurrent per-chat FIFO `getUpdates` long-polling dispatcher with at-most-once offset persistence."""

    def __init__(
        self,
        bot: HttpBotClient,
        core: Any,
        *,
        poll_timeout_sec: int = 30,
    ) -> None:
        self.bot = bot
        self.core = core
        self.poll_timeout_sec = max(0, int(poll_timeout_sec))

        raw_offset = self.core.store.get("bot_api_update_offset")
        self._next_offset: int | None = (
            int(raw_offset) if (isinstance(raw_offset, str) and raw_offset.strip().isdigit()) else None
        )
        self._chat_queues: dict[int, asyncio.Queue[tuple[str, dict[str, Any]]]] = {}
        self._chat_workers: dict[int, asyncio.Task[None]] = {}
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self._closing: bool = False

    def stop_polling(self) -> None:
        """Freeze new update enqueueing and disable worker respawns during shutdown."""
        self._closing = True

    async def cancel_all(self) -> None:
        """Cancel and await all active lane workers and callback/reaction tasks immediately."""
        self._closing = True
        for q in self._chat_queues.values():
            while not q.empty():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
                    q.task_done()
        tasks = list(self._chat_workers.values()) + list(self._bg_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._chat_workers.clear()
        self._bg_tasks.clear()
        self._chat_queues.clear()

    def _spawn_bg(self, coro: Any, *, name: str) -> None:
        if self._closing:
            if hasattr(coro, "close"):
                coro.close()
            return
        task = asyncio.create_task(coro, name=name)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def _enqueue_chat_item(self, chat_id: int, kind: str, payload: dict[str, Any]) -> None:
        if self._closing:
            return
        cid = int(chat_id)
        queue = self._chat_queues.get(cid)
        if queue is None:
            queue = asyncio.Queue()
            self._chat_queues[cid] = queue
        queue.put_nowait((kind, payload))
        worker = self._chat_workers.get(cid)
        if worker is None or worker.done():
            t = asyncio.create_task(self._run_chat_lane(cid, queue), name=f"botapi-lane-{cid}")
            self._chat_workers[cid] = t

    async def _run_chat_lane(
        self,
        chat_id: int,
        queue: asyncio.Queue[tuple[str, dict[str, Any]]],
    ) -> None:
        try:
            while not queue.empty() and not self._closing:
                kind, payload = await queue.get()
                try:
                    if kind == "message":
                        await self._handle_message_dict(payload)
                    elif kind == "edited_message":
                        await self._handle_edited_message_dict(payload)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("Unhandled error in BotApiPoller chat lane %s (%s)", chat_id, kind)
                finally:
                    queue.task_done()
        finally:
            if self._chat_workers.get(chat_id) is asyncio.current_task():
                self._chat_workers.pop(chat_id, None)
            if (queue.empty() or self._closing) and self._chat_queues.get(chat_id) is queue:
                self._chat_queues.pop(chat_id, None)
            elif not self._closing and not queue.empty() and chat_id not in self._chat_workers:
                t = asyncio.create_task(self._run_chat_lane(chat_id, queue), name=f"botapi-lane-{chat_id}")
                self._chat_workers[chat_id] = t

    async def process_updates(self, updates: Sequence[dict[str, Any]]) -> int:
        """Claim a batch of Bot API updates, persist at-most-once offset immediately, and dispatch concurrently."""
        if self._closing:
            return 0
        dispatched = 0
        ordered = sorted(
            (u for u in updates if isinstance(u, dict) and isinstance(u.get("update_id"), int)),
            key=lambda u: int(u["update_id"]),
        )
        for upd in ordered:
            uid = int(upd["update_id"])
            if self._next_offset is not None and uid < self._next_offset:
                continue
            self._next_offset = uid + 1
            self.core.store.set("bot_api_update_offset", str(self._next_offset))
            dispatched += 1

            if isinstance(upd.get("callback_query"), dict):
                self._spawn_bg(
                    self._handle_callback_query(upd["callback_query"]),
                    name=f"botapi-cb-{uid}",
                )
            elif isinstance(upd.get("message_reaction"), dict):
                self._spawn_bg(
                    self._handle_message_reaction(upd["message_reaction"]),
                    name=f"botapi-react-{uid}",
                )
            elif isinstance(upd.get("message"), dict):
                msg_d = upd["message"]
                cid = int((msg_d.get("chat") or {}).get("id") or 0)
                self._enqueue_chat_item(cid, "message", msg_d)
            elif isinstance(upd.get("edited_message"), dict):
                edit_d = upd["edited_message"]
                cid = int((edit_d.get("chat") or {}).get("id") or 0)
                self._enqueue_chat_item(cid, "edited_message", edit_d)
        return dispatched

    async def drain(self) -> None:
        """Wait for all currently queued per-chat lanes and concurrent callback/reaction tasks to finish."""
        while self._chat_workers or self._bg_tasks:
            active = list(self._chat_workers.values()) + list(self._bg_tasks)
            if not active:
                break
            await asyncio.gather(*active, return_exceptions=True)

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        fail_streak = 0
        try:
            while not stop_event.is_set():
                try:
                    updates = await self.bot.get_updates(
                        offset=self._next_offset,
                        timeout=self.poll_timeout_sec,
                    )
                    fail_streak = 0
                    if updates:
                        await self.process_updates(updates)
                except asyncio.CancelledError:
                    raise
                except BotApiFloodWaitError as exc:
                    wait_s = float(exc.seconds) + 1.0
                    log.warning("Bot API getUpdates rate-limited (429); sleeping %.1fs", wait_s)
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(stop_event.wait(), timeout=wait_s)
                except BotApiError as exc:
                    fail_streak += 1
                    if exc.status_code == 409:
                        wait_s = min(15.0, 2.0 * (1.5 ** min(fail_streak - 1, 5)))
                        log.warning(
                            "Bot API getUpdates 409 Conflict (another poller or rolling restart active); retrying in %.1fs",
                            wait_s,
                        )
                    else:
                        wait_s = min(15.0, 1.0 * (2.0 ** min(fail_streak - 1, 4)))
                        log.warning("Bot API getUpdates error (%s); retrying in %.1fs", exc, wait_s)
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(stop_event.wait(), timeout=wait_s)
                except Exception as exc:
                    fail_streak += 1
                    wait_s = min(15.0, 1.0 * (2.0 ** min(fail_streak - 1, 4)))
                    log.warning("Bot API getUpdates transport error (%s); retrying in %.1fs", exc, wait_s)
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(stop_event.wait(), timeout=wait_s)
        finally:
            # Leave active lane/callback draining to the caller so cancelling the HTTP long-poll
            # stops accepting new batches immediately without aborting already-claimed updates.
            pass

    async def _handle_message_dict(self, raw_msg: dict[str, Any]) -> None:
        from .utils.tg_helpers import extract_topic_and_reply

        chat_d = raw_msg.get("chat") if isinstance(raw_msg.get("chat"), dict) else {}
        cid = int(chat_d.get("id") or 0)
        if not cid:
            return

        # 1. Service messages: group migrations & manual group/topic title edits
        if raw_msg.get("migrate_to_chat_id"):
            self.core.handle_chat_migration(cid, int(raw_msg["migrate_to_chat_id"]))
            return
        if raw_msg.get("migrate_from_chat_id"):
            self.core.handle_chat_migration(int(raw_msg["migrate_from_chat_id"]), cid)
            return
        if isinstance(raw_msg.get("new_chat_title"), str) and raw_msg["new_chat_title"].strip():
            self.core.note_telegram_title_edited(cid, raw_msg["new_chat_title"].strip(), topic_id=0)
            return
        if isinstance(raw_msg.get("forum_topic_edited"), dict):
            edited_name = str(raw_msg["forum_topic_edited"].get("name") or "").strip()
            tid = int(raw_msg.get("message_thread_id") or raw_msg.get("message_id") or 0)
            if edited_name and tid > 0:
                self.core.note_telegram_title_edited(cid, edited_name, topic_id=tid)
            return
        if any(k in raw_msg for k in _IGNORED_BOT_SERVICE_KEYS):
            return

        msg = self.bot.remember_message(BotApiMessage.from_dict(raw_msg))
        event = BotApiMessageEvent(self.bot, msg)
        raw_text = (msg.raw_text or "").strip()

        # 2. Private friend-accept remark text reply
        if event.is_private and raw_text and not raw_text.startswith("/"):
            if await self.core.handle_private_friend_remark_input(
                sender_id=msg.sender_id,
                chat_id=msg.chat_id,
                text=raw_text,
            ):
                return

        # 3. Non-forwarded slash commands
        if msg.fwd_from is None and raw_text.startswith("/") and not raw_text.startswith("//"):
            topic_id, reply_msg_id = extract_topic_and_reply(msg)
            cmd_token = raw_text.split(maxsplit=1)[0].split("@", 1)[0].lower()
            if not event.is_private and cmd_token in ("/recall", "/revoke"):
                owner = self.core.store.owner
                if owner is not None and msg.sender_id is not None and int(msg.sender_id) == int(owner):
                    await self.core.handle_recall_command(
                        tg_chat=msg.chat_id,
                        cmd_msg_id=msg.id,
                        tg_topic=topic_id,
                        reply_to_msg_id=reply_msg_id,
                        side="bot",
                    )
                return

            reply_media_bytes: bytes | None = None
            reply_media_mime = ""
            owner = self.core.store.owner
            if (
                cmd_token == "/addsticker"
                and reply_msg_id
                and owner is not None
                and msg.sender_id is not None
                and int(msg.sender_id) == int(owner)
            ):
                cached = self.core._recent_stickers.get((msg.chat_id, int(reply_msg_id)))
                if cached is None:
                    replied = await event.get_reply_message()
                    if replied is not None and replied._file_id:
                        with contextlib.suppress(Exception):
                            reply_media_bytes = bytes(await self.bot.download_media(replied, file=bytes))
                            reply_media_mime = str(getattr(replied.file, "mime_type", "") or "")

            await self.core.commands.handle_command(
                text=raw_text,
                chat_id=msg.chat_id,
                sender_id=int(msg.sender_id or 0),
                topic_id=topic_id,
                is_private=event.is_private,
                is_forum=msg.chat.forum,
                cmd_msg_id=msg.id,
                reply_to_msg_id=reply_msg_id,
                reply_media_bytes=reply_media_bytes,
                reply_media_mime=reply_media_mime,
            )
            return

        # 4. Outgoing group / supergroup / forum topic message -> WeChat
        if not event.is_private:
            try:
                await self.core.handle_telethon_outgoing_event(event, via_bot=True)
            except BotApiFileTooBigError:
                fname = escape_html(str(getattr(msg.file, "name", "") or "文件"))
                await self.bot.send_message(
                    msg.chat_id,
                    f"⚠️ 无法下载 <code>{fname}</code>：该文件超过 Telegram 官方 Bot API 的 <b>20 MB</b> 下载上限，未能发往微信。\n"
                    "• 请拆分为较小文件，或在 <code>config.toml</code> 配置自建 Local Bot API（<code>[telegram].bot_api_base_url</code>）。",
                    reply_to=msg.id,
                    parse_mode="html",
                )

    async def _handle_edited_message_dict(self, raw_msg: dict[str, Any]) -> None:
        msg = self.bot.remember_message(BotApiMessage.from_dict(raw_msg))
        event = BotApiMessageEvent(self.bot, msg)
        if event.is_private:
            return
        await self.core.handle_telethon_edit_event(event, via_bot=True)

    async def _handle_callback_query(self, cb: dict[str, Any]) -> None:
        from .client import format_wechatd_unreachable_notice, is_wechatd_unreachable_error
        from .commands import UI_CALLBACK_PREFIX
        from .core import (
            ALBUM_RETRY_CALLBACK_PREFIX,
            FRIEND_REQ_CALLBACK_PREFIX,
            MEDIA_FETCH_CALLBACK_PREFIX,
            PAY_CALLBACK_PREFIX,
            VOICE_STT_CALLBACK_PREFIX,
        )
        from .login import NUMPAD_PREFIX, WX_AUTH_CALLBACK_PREFIX

        cb_id = str(cb.get("id") or "")
        data = str(cb.get("data") or "")
        from_d = cb.get("from") if isinstance(cb.get("from"), dict) else {}
        sender_id = int(from_d["id"]) if from_d.get("id") is not None else None
        msg_d = cb.get("message") if isinstance(cb.get("message"), dict) else {}
        if msg_d:
            self.bot.remember_message(BotApiMessage.from_dict(msg_d))
        msg_id = int(msg_d.get("message_id") or 0)
        chat_d = msg_d.get("chat") if isinstance(msg_d.get("chat"), dict) else {}
        chat_id = int(chat_d.get("id") or 0)

        toast = ""
        alert = False
        acked = False

        async def _ack_early(msg: str = "", show_alert: bool = False) -> None:
            nonlocal acked
            if not acked:
                acked = True
                await self.bot.answer_callback_query(cb_id, msg, show_alert=show_alert)

        def _fmt_err(label: str, prefix: str, exc: Exception) -> tuple[str, bool]:
            if is_wechatd_unreachable_error(exc):
                log.warning("%s (wechatd unavailable: %s)", label, exc)
                return format_wechatd_unreachable_notice(exc, short=True), True
            log.exception("%s", label)
            return f"⚠️ {prefix}：{str(exc)[:40]}", True

        try:
            if data.startswith(NUMPAD_PREFIX):
                toast = "ℹ️ 当前为纯 HTTP Bot API 模式，如需登录 TG 个人号请先配置 TG_API_ID 与 TG_API_HASH"
                alert = True
            elif data.startswith(PAY_CALLBACK_PREFIX):
                res = await self.core.handle_pay_callback(data, sender_id=sender_id, chat_id=chat_id, msg_id=msg_id)
                toast, alert = str(res.get("toast") or ""), bool(res.get("alert"))
            elif data.startswith(UI_CALLBACK_PREFIX):
                res = await self.core.commands.handle_ui_callback(
                    data,
                    sender_id=sender_id,
                    chat_id=chat_id,
                    msg_id=msg_id,
                    ack_fn=_ack_early,
                )
                toast, alert = str(res.get("toast") or ""), bool(res.get("alert"))
            elif data.startswith(WX_AUTH_CALLBACK_PREFIX):
                res = await self.core.wx_login.handle_callback(data, sender_id=sender_id, chat_id=chat_id, msg_id=msg_id)
                toast, alert = str(res.get("toast") or ""), bool(res.get("alert"))
            elif data.startswith(ALBUM_RETRY_CALLBACK_PREFIX):
                res = await self.core.handle_album_retry_callback(data, sender_id=sender_id, chat_id=chat_id, msg_id=msg_id)
                toast, alert = str(res.get("toast") or ""), bool(res.get("alert"))
            elif data.startswith(VOICE_STT_CALLBACK_PREFIX):
                res = await self.core.handle_voice_stt_callback(data, sender_id=sender_id, chat_id=chat_id, msg_id=msg_id)
                toast, alert = str(res.get("toast") or ""), bool(res.get("alert"))
            elif data.startswith(MEDIA_FETCH_CALLBACK_PREFIX):
                res = await self.core.handle_media_fetch_callback(data, sender_id=sender_id, chat_id=chat_id, msg_id=msg_id)
                toast, alert = str(res.get("toast") or ""), bool(res.get("alert"))
            elif data.startswith(FRIEND_REQ_CALLBACK_PREFIX):
                res = await self.core.handle_friend_request_callback(data, sender_id=sender_id, chat_id=chat_id, msg_id=msg_id)
                toast, alert = str(res.get("toast") or ""), bool(res.get("alert"))
        except Exception as exc:
            toast, alert = _fmt_err("Bot API callback handler failed", "操作失败", exc)
        finally:
            if not acked:
                await self.bot.answer_callback_query(cb_id, toast, show_alert=alert)

    async def _handle_message_reaction(self, upd: dict[str, Any]) -> None:
        chat_d = upd.get("chat") if isinstance(upd.get("chat"), dict) else {}
        chat_id = int(chat_d.get("id") or 0)
        msg_id = int(upd.get("message_id") or 0)
        if not chat_id or msg_id <= 0:
            return
        user_d = upd.get("user") if isinstance(upd.get("user"), dict) else {}
        actor_id = int(user_d["id"]) if user_d.get("id") is not None else None

        old_emojis = {
            str(r.get("emoji") or "")
            for r in (upd.get("old_reaction") or ())
            if isinstance(r, dict) and r.get("type") == "emoji"
        }
        for r_item in upd.get("new_reaction") or ():
            if not isinstance(r_item, dict) or r_item.get("type") != "emoji":
                continue
            emo = str(r_item.get("emoji") or "")
            if emo == "👋" and emo not in old_emojis:
                await self.core.handle_tg_reaction(
                    tg_chat=chat_id,
                    tg_msg_id=msg_id,
                    emoji=emo,
                    sender_id=actor_id,
                )
                return

