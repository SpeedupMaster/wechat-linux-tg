"""Outgoing Telegram -> WeChat text, media, voice, location & echo-guard pipeline."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import re
import shutil
import tempfile
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
from telethon.tl import types

from .. import stickers as _stickers_mod
from ..client import (
    TargetMismatchError,
    VoiceUnavailableError,
    WeChatdError,
    format_wechatd_unreachable_notice,
    is_wechatd_unreachable_error,
)
from ..formatting import (
    build_wechat_quote_prefix,
    convert_unicode_to_wechat_emojis,
    escape_html,
)
from ..forwards import (
    ForwardEntry,
    extract_tg_fwd_info,
    extract_tg_media_uid,
    extract_tg_msg_date,
)
from ..geocoding import format_outgoing_location_text
from ..media import (
    MediaConversionError,
    is_static_image_document,
    tg_sticker_to_png_or_gif,
    tg_voice_to_wav_segments,
)
from ..tgtransfer import download_file_fast
from ..utils.tg_helpers import extract_topic_and_reply, utf16_len
from .albums import _TgOutAlbumEntry

log = logging.getLogger(__name__)

OUTGOING_STREAM_THRESHOLD_BYTES = 8 * 1024 * 1024  # 8 MiB


def _select_best_sticker_raster_thumb(msg: Any) -> Any:
    """Return the largest raster thumbnail descriptor for a Telegram sticker document,
    skipping vector `PhotoPathSize`, `PhotoSizeEmpty`, and `VideoSize` entries.
    """
    doc = getattr(msg, "document", None) or getattr(msg, "sticker", None)
    thumbs = getattr(doc, "thumbs", None) or []
    best: tuple[int, int, Any] | None = None
    for thumb in thumbs:
        if isinstance(thumb, (types.PhotoPathSize, types.PhotoSizeEmpty, types.VideoSize)):
            continue
        if isinstance(thumb, types.PhotoSize):
            rank = (3, int(getattr(thumb, "size", 0) or 0))
        elif isinstance(thumb, types.PhotoSizeProgressive):
            sizes = getattr(thumb, "sizes", None) or []
            rank = (3, int(max(sizes) if sizes else 0))
        elif isinstance(thumb, types.PhotoCachedSize):
            rank = (2, len(getattr(thumb, "bytes", b"") or b""))
        elif isinstance(thumb, types.PhotoStrippedSize):
            rank = (1, len(getattr(thumb, "bytes", b"") or b""))
        else:
            continue
        if best is None or rank > (best[0], best[1]):
            best = (rank[0], rank[1], thumb)
    return best[2] if best is not None else None


async def _download_sticker_raster_thumb(downloader: Any, msg: Any) -> bytes | None:
    """Best-effort download of a sticker's raster preview thumbnail (WebP/JPEG/PNG)."""
    if downloader is None or not hasattr(downloader, "download_media"):
        return None
    chosen = _select_best_sticker_raster_thumb(msg)
    if chosen is None:
        return None
    thumb_arg = chosen.type if isinstance(chosen, types.PhotoSizeProgressive) else chosen
    try:
        raw = await downloader.download_media(msg, thumb=thumb_arg, file=bytes)
    except Exception:
        return None
    return bytes(raw) if raw else None


class OutboundSenderMixin:
    """Outgoing Telegram -> WeChat delivery & inflight echo race guard composed into `BridgeCore`."""

    # --- self-sent deduplication race guard -------------------------------
    def _begin_inflight_send(self, thread_id: str) -> asyncio.Event:
        ev = asyncio.Event()
        self._inflight_sends.setdefault(thread_id, []).append(ev)
        return ev

    def _end_inflight_send(self, thread_id: str, ev: asyncio.Event) -> None:
        ev.set()
        lst = self._inflight_sends.get(thread_id)
        if lst:
            with contextlib.suppress(ValueError):
                lst.remove(ev)
            if not lst:
                self._inflight_sends.pop(thread_id, None)

    async def _wait_inflight_sends(self, thread_id: str, *, timeout: float | None = None) -> None:
        """Wait for any actively in-flight outbound sends on `thread_id` (returns in 0ms when none active)."""
        events = list(self._inflight_sends.get(thread_id) or ())
        if not events:
            return
        max_wait = float(self.config.inflight_send_wait_sec if timeout is None else timeout)
        deadline = time.monotonic() + max(0.05, max_wait)
        while True:
            events = list(self._inflight_sends.get(thread_id) or ())
            if not events:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            try:
                await asyncio.wait_for(asyncio.gather(*(e.wait() for e in events)), timeout=remaining)
            except TimeoutError:
                return

    async def _extract_group_mentions(self, thread_id: str, text: str) -> list[dict[str, str]]:
        if not thread_id.endswith(("@chatroom", "@im.chatroom")) or "@" not in text:
            return []

        found: list[tuple[int, dict[str, str]]] = []
        occupied: list[tuple[int, int]] = []
        seen_wxids: set[str] = set()

        all_re = re.compile(r"(?<![A-Za-z0-9._%+-])@(所有人|全体成员|[Aa][Ll][Ll](?![A-Za-z0-9_.-]))")
        m_all = all_re.search(text)
        if m_all is not None:
            raw_tok = m_all.group(1)
            occupied.append((m_all.start(), m_all.end()))
            seen_wxids.add("notify@all")
            all_entry: dict[str, str] = {"wxid": "notify@all", "display_name": "所有人"}
            if raw_tok != "所有人":
                all_entry["matched_token"] = raw_tok
            found.append((m_all.start(), all_entry))

        members = await self.get_group_members(thread_id)
        if members:
            token_candidates: list[tuple[str, str, str]] = []
            for m in members:
                wxid = str(m.get("wxid") or "").strip()
                if not wxid:
                    continue
                disp = str(m.get("display_name") or m.get("nickname") or "").strip()
                nick = str(m.get("nickname") or "").strip()
                if disp:
                    token_candidates.append((disp, wxid, disp))
                if nick and nick != disp:
                    token_candidates.append((nick, wxid, disp or nick))

            token_candidates.sort(key=lambda item: len(item[0]), reverse=True)
            for tok, wxid, disp in token_candidates:
                if wxid in seen_wxids:
                    continue
                needle = f"@{tok}"
                start = 0
                while True:
                    idx = text.find(needle, start)
                    if idx < 0:
                        break
                    end = idx + len(needle)
                    start = idx + 1
                    if idx > 0 and text[idx - 1].isascii() and (
                        text[idx - 1].isalnum() or text[idx - 1] in "._%+-"
                    ):
                        continue
                    if tok.isascii() and tok[-1].isalnum() and end < len(text):
                        nxt = text[end]
                        if nxt.isascii() and (nxt.isalnum() or nxt == "_"):
                            continue
                    if any(idx < oe and end > os for os, oe in occupied):
                        continue
                    occupied.append((idx, end))
                    seen_wxids.add(wxid)
                    m_entry: dict[str, str] = {"wxid": wxid, "display_name": disp}
                    if tok != disp:
                        m_entry["matched_token"] = tok
                    found.append((idx, m_entry))
                    break

        found.sort(key=lambda item: item[0])
        return [entry for _pos, entry in found]

    def _build_reply_quote_prefix(
        self,
        tg_chat: int,
        reply_to_msg_id: int | None,
        *,
        thread_id: str = "",
        side: str = "user",
        reply_sender_name: str = "",
        reply_text: str = "",
        allow_cross_side: bool = True,
    ) -> str:
        if not reply_to_msg_id:
            return ""
        if self.store.thread_for_topic(tg_chat, reply_to_msg_id) is not None:
            return ""
        snippet = self._get_msg_snippet(
            tg_chat,
            int(reply_to_msg_id),
            side=side,
            allow_cross_side=allow_cross_side,
        )
        mapped = self.store.wx_entry_for_tg(tg_chat, int(reply_to_msg_id), side=side)
        if mapped is None and (not self._is_basic_group_chat(tg_chat) or allow_cross_side):
            alt_side = "bot" if side == "user" else "user"
            mapped = self.store.wx_entry_for_tg(tg_chat, int(reply_to_msg_id), side=alt_side)
        if snippet is None and mapped is None and not reply_text:
            return ""
        eff_thread = thread_id or (mapped[0] if mapped else "")
        fallback_thread_who = ""
        if eff_thread and not eff_thread.endswith("@chatroom"):
            fallback_thread_who = (
                self.store.thread_title(eff_thread) or self.store.topic_title(eff_thread) or ""
            ).strip()
        who = (
            (snippet[0] if snippet and snippet[0] else "")
            or reply_sender_name
            or fallback_thread_who
            or "对方"
        )
        excerpt = (snippet[1] if snippet and snippet[1] else reply_text) or "[消息]"
        return build_wechat_quote_prefix(who, excerpt)

    def _resolve_reply_wx_target(
        self,
        tg_chat: int,
        thread_id: str,
        reply_to_msg_id: int | None,
        *,
        side: str = "user",
        allow_cross_side: bool = True,
    ) -> tuple[str, str]:
        """Resolve `(wx_msg_uid, wx_svr_id)` for native WeChat `49/57` quote reply when mapped."""
        if not reply_to_msg_id or not self.config.native_quote_reply:
            return ("", "")
        if self.store.thread_for_topic(tg_chat, int(reply_to_msg_id)) is not None:
            return ("", "")
        entry = self.store.wx_entry_for_tg(tg_chat, int(reply_to_msg_id), side=side)
        if entry is None and (not self._is_basic_group_chat(tg_chat) or allow_cross_side):
            alt_side = "bot" if side == "user" else "user"
            entry = self.store.wx_entry_for_tg(tg_chat, int(reply_to_msg_id), side=alt_side)
        if not entry or entry[0] != thread_id:
            return ("", "")
        return (str(entry[1] or ""), str(entry[2] or ""))

    def _normalize_outgoing_text(self, text: str) -> str:
        if self.config.emoji_to_wechat:
            return convert_unicode_to_wechat_emojis(text or "")
        return text or ""

    def _classify_outgoing_wx_media(
        self,
        media_kind: str,
        media_mime: str,
        media_filename: str,
        media_bytes: bytes | Path,
    ) -> tuple[str, str]:
        if media_kind == "photo":
            wx_kind = "image"
        elif media_kind == "video":
            wx_kind = "video"
        elif isinstance(media_bytes, bytes) and is_static_image_document(media_mime, media_filename, media_bytes):
            wx_kind = "image"
        elif isinstance(media_bytes, Path):
            head = b""
            size = 0
            with contextlib.suppress(OSError):
                size = media_bytes.stat().st_size
                if size <= 25 * 1024 * 1024:
                    with media_bytes.open("rb") as fh:
                        head = fh.read(65536)
            wx_kind = "image" if (head and size <= 25 * 1024 * 1024 and is_static_image_document(media_mime, media_filename, head)) else "file"
        else:
            wx_kind = "file"
        fname = media_filename or (
            "photo.jpg" if wx_kind == "image" else ("video.mp4" if wx_kind == "video" else "file.bin")
        )
        return wx_kind, fname

    async def _classify_outgoing_wx_media_async(
        self,
        media_kind: str,
        media_mime: str,
        media_filename: str,
        media_data: bytes | Path,
    ) -> tuple[str, str]:
        if media_kind in ("photo", "video"):
            return self._classify_outgoing_wx_media(media_kind, media_mime, media_filename, media_data)
        return await asyncio.to_thread(
            self._classify_outgoing_wx_media,
            media_kind,
            media_mime,
            media_filename,
            media_data,
        )

    def _record_outgoing_wx_mapping(
        self,
        *,
        tg_chat: int,
        tg_msg_id: int,
        side: str,
        thread_id: str,
        msg_uid: str,
        svr_id: str,
        text: str = "",
    ) -> None:
        with self.store._tx():
            if svr_id or msg_uid:
                self.store.add_sent(thread_id, svr_id, wx_msg=msg_uid)
            self.store.map_message(tg_chat, side, tg_msg_id, thread_id, msg_uid or None, svr_id or None)
            if int(tg_chat) < -1000000000000:
                other_side = "bot" if side == "user" else "user"
                self.store.map_message(tg_chat, other_side, tg_msg_id, thread_id, msg_uid or None, svr_id or None)
        if text:
            self._remember_snippet_for_side(tg_chat, side, tg_msg_id, "我", text)

    async def handle_tg_outgoing(
        self,
        *,
        tg_chat: int,
        tg_msg_id: int,
        text: str = "",
        tg_topic: int = 0,
        reply_to_msg_id: int | None = None,
        reply_sender_name: str = "",
        reply_text: str = "",
        media_kind: str | None = None,  # photo | sticker | video | document | voice | location
        media_bytes: bytes | Path | None = None,
        media_filename: str = "",
        media_mime: str = "",
        voice_duration: float = 0.0,
        location: tuple[float, float, str] | tuple[float, float, str, str] | None = None,
        side: str = "user",
        grouped_id: str | int | None = None,
        sticker_thumb_fn: Callable[[], Awaitable[bytes | None]] | None = None,
        _reply_cross_side_allowed: bool = True,
    ) -> dict[str, Any] | None:
        """Forward an outgoing Telegram message to WeChat via `wechatd` with echo dedup guard."""
        if (text or "").lstrip().startswith("//"):
            return None

        thread_id = self.resolve_thread_for_tg(tg_chat, tg_topic)
        if not thread_id:
            return None

        gid_clean = str(grouped_id).strip() if grouped_id is not None else ""
        if (
            gid_clean
            and self.config.tg_album_window_sec > 0
            and media_kind in ("photo", "video", "document")
            and isinstance(media_bytes, bytes)
        ):
            await self._enqueue_tg_outgoing_album_item(
                grouped_id=gid_clean,
                thread_id=thread_id,
                tg_chat=tg_chat,
                tg_topic=tg_topic,
                entry=_TgOutAlbumEntry(
                    tg_msg_id=int(tg_msg_id),
                    side=side,
                    media_kind=media_kind,
                    media_bytes=media_bytes,
                    media_filename=media_filename,
                    media_mime=media_mime,
                    text=text,
                    reply_to_msg_id=reply_to_msg_id,
                    reply_sender_name=reply_sender_name,
                    reply_text=reply_text,
                ),
            )
            return {"status": "buffered_album", "grouped_id": gid_clean}

        if (int(tg_chat), int(tg_topic)) in self._tg_out_albums or (
            int(tg_chat),
            int(tg_topic),
        ) in self._tg_out_album_inflight:
            await self.flush_tg_outgoing_album(tg_chat, tg_topic)
        if self.forwards.has_pending(tg_chat, tg_topic):
            await self.flush_tg_forwards(tg_chat, tg_topic)

        inflight_ev = self._begin_inflight_send(thread_id)
        try:
            res: dict[str, Any] | None = None
            norm_caption = self._normalize_outgoing_text(text)
            if media_kind == "location" and location is not None:
                loc_text = await self.format_outgoing_location(location)
                if norm_caption:
                    loc_text = f"{loc_text}\n{norm_caption}"
                quote_prefix = self._build_reply_quote_prefix(
                    tg_chat,
                    reply_to_msg_id,
                    thread_id=thread_id,
                    side=side,
                    reply_sender_name=reply_sender_name,
                    reply_text=reply_text,
                    allow_cross_side=_reply_cross_side_allowed,
                )
                r_uid, r_svr = self._resolve_reply_wx_target(
                    tg_chat,
                    thread_id,
                    reply_to_msg_id,
                    side=side,
                    allow_cross_side=_reply_cross_side_allowed,
                )
                loc_kw: dict[str, Any] = {"quote_prefix": quote_prefix}
                if r_uid:
                    loc_kw["reply_msg_uid"] = r_uid
                if r_svr:
                    loc_kw["reply_svr_id"] = r_svr
                res = await self.wechat.send_text(thread_id, loc_text, **loc_kw)
            elif media_kind == "voice" and media_bytes is not None:
                raw_voice = (
                    await asyncio.to_thread(media_bytes.read_bytes) if isinstance(media_bytes, Path) else media_bytes
                )
                res = await self._send_outgoing_voice(
                    thread_id,
                    raw_voice,
                    voice_duration=voice_duration,
                    caption=norm_caption,
                )
            elif media_kind == "sticker" and media_bytes is not None:
                raw_stk = (
                    await asyncio.to_thread(media_bytes.read_bytes) if isinstance(media_bytes, Path) else media_bytes
                )
                sticker_cache = getattr(self, "sticker_cache", None)
                try:
                    conv_bytes, conv_name, wx_kind = await tg_sticker_to_png_or_gif(
                        raw_stk,
                        media_mime,
                        ffmpeg_bin=self.ffmpeg_bin,
                        cache=sticker_cache,
                    )
                except MediaConversionError as first_exc:
                    thumb_bytes = await sticker_thumb_fn() if sticker_thumb_fn is not None else None
                    if not thumb_bytes:
                        raise
                    log.warning(
                        "TG sticker conversion failed (%s); falling back to raster thumbnail (%d bytes)",
                        first_exc,
                        len(thumb_bytes),
                    )
                    conv_bytes, conv_name, wx_kind = await tg_sticker_to_png_or_gif(
                        thumb_bytes,
                        "image/webp",
                        ffmpeg_bin=self.ffmpeg_bin,
                        cache=sticker_cache,
                    )
                if sticker_cache is not None and conv_bytes:
                    sticker_cache.put_by_wechat_md5(hashlib.md5(conv_bytes).hexdigest(), conv_bytes)
                self.mark_recent_tg_media_out(thread_id)
                try:
                    res = await self.wechat.send_media(
                        thread_id,
                        wx_kind,
                        conv_bytes,
                        filename=conv_name,
                        caption=norm_caption,
                    )
                finally:
                    self.mark_recent_tg_media_out(thread_id)
            elif (
                media_bytes is not None
                and (
                    media_kind == "gif"
                    or (
                        media_kind == "document"
                        and (
                            (media_mime or "").split(";", 1)[0].strip().lower() == "image/gif"
                            or (isinstance(media_bytes, bytes) and media_bytes[:6] in (b"GIF87a", b"GIF89a"))
                            or str(media_filename or "").lower().endswith(".gif")
                        )
                    )
                )
            ):
                eff_gif_mime = (media_mime or "").split(";", 1)[0].strip().lower()
                if not eff_gif_mime or eff_gif_mime == "application/octet-stream":
                    ext_l = Path(media_filename or "").suffix.lower()
                    eff_gif_mime = {".gif": "image/gif", ".mp4": "video/mp4", ".webm": "video/webm"}.get(
                        ext_l,
                        "image/gif" if (isinstance(media_bytes, bytes) and media_bytes[:6] in (b"GIF87a", b"GIF89a")) else "video/mp4",
                    )
                sticker_cache = getattr(self, "sticker_cache", None)
                if isinstance(media_bytes, Path):
                    conv_gif = await _stickers_mod.gif_to_wechat_sticker(
                        b"",
                        eff_gif_mime,
                        cache=sticker_cache,
                        path=media_bytes,
                        ffmpeg_bin=self.ffmpeg_bin,
                    )
                else:
                    conv_gif = await _stickers_mod.gif_to_wechat_sticker(
                        media_bytes,
                        eff_gif_mime,
                        cache=sticker_cache,
                        ffmpeg_bin=self.ffmpeg_bin,
                    )
                if not isinstance(conv_gif, str):
                    _, out_gif_bytes = conv_gif
                    if sticker_cache is not None and out_gif_bytes:
                        sticker_cache.put_by_wechat_md5(hashlib.md5(out_gif_bytes).hexdigest(), out_gif_bytes)
                    out_gif_mime, out_gif_name = _stickers_mod.wechat_sticker_media_info(out_gif_bytes)
                    out_wx_kind = "image" if out_gif_mime == "image/png" else "sticker"
                    self.mark_recent_tg_media_out(thread_id)
                    try:
                        res = await self.wechat.send_media(
                            thread_id,
                            out_wx_kind,
                            out_gif_bytes,
                            filename=out_gif_name,
                            caption=norm_caption,
                        )
                    finally:
                        self.mark_recent_tg_media_out(thread_id)
                else:
                    fb_kind = "file" if eff_gif_mime == "image/gif" else "video"
                    fb_name = media_filename or ("animation.gif" if fb_kind == "file" else "video.mp4")
                    log.info(
                        "Telegram GIF -> WeChat sticker failed (%s); falling back to %s",
                        conv_gif,
                        fb_kind,
                    )
                    self.mark_recent_tg_media_out(thread_id)
                    try:
                        res = await self.wechat.send_media(
                            thread_id,
                            fb_kind,
                            media_bytes,
                            filename=fb_name,
                            caption=norm_caption,
                        )
                    finally:
                        self.mark_recent_tg_media_out(thread_id)
            elif media_kind in ("photo", "video", "document") and media_bytes is not None:
                wx_kind, fname = await self._classify_outgoing_wx_media_async(
                    media_kind,
                    media_mime,
                    media_filename,
                    media_bytes,
                )
                self.mark_recent_tg_media_out(thread_id)
                try:
                    res = await self.wechat.send_media(
                        thread_id,
                        wx_kind,
                        media_bytes,
                        filename=fname,
                        caption=norm_caption,
                    )
                finally:
                    self.mark_recent_tg_media_out(thread_id)
            else:
                out_text = norm_caption
                quote_prefix = self._build_reply_quote_prefix(
                    tg_chat,
                    reply_to_msg_id,
                    thread_id=thread_id,
                    side=side,
                    reply_sender_name=reply_sender_name,
                    reply_text=reply_text,
                    allow_cross_side=_reply_cross_side_allowed,
                )
                r_uid, r_svr = self._resolve_reply_wx_target(
                    tg_chat,
                    thread_id,
                    reply_to_msg_id,
                    side=side,
                    allow_cross_side=_reply_cross_side_allowed,
                )
                mentions = await self._extract_group_mentions(thread_id, out_text)
                txt_kw: dict[str, Any] = {
                    "quote_prefix": quote_prefix,
                    "mentions": mentions,
                }
                if r_uid:
                    txt_kw["reply_msg_uid"] = r_uid
                if r_svr:
                    txt_kw["reply_svr_id"] = r_svr
                res = await self.wechat.send_text(
                    thread_id,
                    out_text,
                    **txt_kw,
                )
                if reply_to_msg_id:
                    self._outgoing_reply_ctx[(int(tg_chat), int(tg_msg_id))] = (
                        int(reply_to_msg_id),
                        reply_sender_name,
                        reply_text,
                    )
                    while len(self._outgoing_reply_ctx) > 500:
                        self._outgoing_reply_ctx.popitem(last=False)

            if res:
                svr_id = str(res.get("svr_id") or "")
                msg_uid = str(res.get("msg_uid") or "")
                self._record_outgoing_wx_mapping(
                    tg_chat=tg_chat,
                    tg_msg_id=tg_msg_id,
                    side=side,
                    thread_id=thread_id,
                    msg_uid=msg_uid,
                    svr_id=svr_id,
                    text=text,
                )
                cap_res = res.get("caption_result")
                if isinstance(cap_res, dict) and (cap_res.get("svr_id") or cap_res.get("msg_uid")):
                    self.store.add_sent(
                        thread_id,
                        str(cap_res.get("svr_id") or ""),
                        wx_msg=str(cap_res.get("msg_uid") or "") or None,
                    )
                if str(res.get("caption_status") or "") == "unconfirmed":
                    await self.bot.send_message(
                        tg_chat,
                        "⚠️ 媒体已发送到微信，但附带说明文字未能确认落库，请检查微信窗口避免漏发（无需重发媒体本身）。",
                        reply_to=tg_msg_id,
                        parse_mode="html",
                    )
            return res
        except TargetMismatchError as exc:
            await self.bot.send_message(
                tg_chat,
                f"⛔ 发送已中止（防发错群校验未通过）：<code>{escape_html(exc.message)}</code>",
                reply_to=tg_msg_id,
                parse_mode="html",
            )
            return None
        except (httpx.TimeoutException, TimeoutError) as exc:
            log.warning("Timed out sending outgoing TG message %s:%s -> %s: %s", tg_chat, tg_msg_id, thread_id, exc)
            await self.bot.send_message(
                tg_chat,
                "⏱️ 发送到微信超时（已自动取消排队请求），请确认微信桌面状态后按需重发。",
                reply_to=tg_msg_id,
                parse_mode="html",
            )
            return None
        except (httpx.TransportError, OSError) as exc:
            if not is_wechatd_unreachable_error(exc):
                raise
            log.warning("wechatd unreachable sending outgoing TG message %s:%s -> %s: %s", tg_chat, tg_msg_id, thread_id, exc)
            await self.bot.send_message(
                tg_chat,
                format_wechatd_unreachable_notice(exc),
                reply_to=tg_msg_id,
                parse_mode="html",
            )
            return None
        except MediaConversionError as exc:
            log.warning("Failed to convert outgoing TG media %s:%s -> %s: %s", tg_chat, tg_msg_id, thread_id, exc)
            await self.bot.send_message(
                tg_chat,
                f"❌ 媒体转换失败，无法发送到微信：<code>{escape_html(str(exc))}</code>",
                reply_to=tg_msg_id,
                parse_mode="html",
            )
            return None
        except WeChatdError as exc:
            await self.bot.send_message(
                tg_chat,
                f"❌ 发送到微信失败：<code>{escape_html(exc.message)}</code>",
                reply_to=tg_msg_id,
                parse_mode="html",
            )
            return None
        finally:
            self._end_inflight_send(thread_id, inflight_ev)

    async def _send_outgoing_voice(
        self,
        thread_id: str,
        media_bytes: bytes,
        *,
        voice_duration: float = 0.0,
        caption: str = "",
    ) -> dict[str, Any]:
        """Send an outgoing TG voice note as native WeChat voice bar(s), falling back to `.m4a`/`.mp3`."""
        import tg_bridge.core as _core_mod

        if self.voice_send_hook is not None:
            hook_res = await self.voice_send_hook.send_voice(thread_id, media_bytes, voice_duration)
            if hook_res is not None:
                return hook_res

        max_native_sec = float(self.config.native_voice_max_sec)
        within_duration_cap = max_native_sec <= 0 or voice_duration <= max_native_sec

        if self.config.native_voice_out and within_duration_cap:
            sent_any_segment = False
            try:
                segments = await tg_voice_to_wav_segments(media_bytes, ffmpeg_bin=self.ffmpeg_bin)
                total_seg_dur = sum(dur for _, dur in segments)
                if max_native_sec <= 0 or total_seg_dur <= max_native_sec + 2.0:
                    last_res: dict[str, Any] | None = None
                    for idx, (seg_wav, _seg_dur) in enumerate(segments):
                        seg_res = await self.wechat.send_voice(
                            thread_id,
                            seg_wav,
                            filename=f"voice_{idx + 1}.wav",
                        )
                        sent_any_segment = True
                        seg_svr = str(seg_res.get("svr_id") or "")
                        seg_uid = str(seg_res.get("msg_uid") or "")
                        if seg_svr or seg_uid:
                            self.store.add_sent(thread_id, seg_svr, wx_msg=seg_uid)
                        last_res = seg_res

                    if caption.strip():
                        cap_res = await self.wechat.send_text(
                            thread_id,
                            self._normalize_outgoing_text(caption.strip()),
                        )
                        cap_svr = str(cap_res.get("svr_id") or "")
                        cap_uid = str(cap_res.get("msg_uid") or "")
                        if cap_svr or cap_uid:
                            self.store.add_sent(thread_id, cap_svr, wx_msg=cap_uid)

                    if last_res is not None:
                        return last_res
            except (VoiceUnavailableError, MediaConversionError) as exc:
                if sent_any_segment:
                    raise
                log.warning(
                    "Native WeChat voice bar unavailable (%s); falling back to .%s file attachment",
                    exc,
                    self.config.voice_out_format,
                )

        audio_bytes, audio_name = await _core_mod.tg_voice_to_audio_file(
            media_bytes,
            fmt=self.config.voice_out_format,
            ffmpeg_bin=self.ffmpeg_bin,
        )
        self.mark_recent_tg_media_out(thread_id)
        try:
            return await self.wechat.send_media(
                thread_id,
                "file",
                audio_bytes,
                filename=audio_name,
                caption=caption,
            )
        finally:
            self.mark_recent_tg_media_out(thread_id)

    @staticmethod
    def _sender_display_name(sender: Any) -> str:
        if sender is None:
            return ""
        first = str(getattr(sender, "first_name", "") or "").strip()
        last = str(getattr(sender, "last_name", "") or "").strip()
        full = " ".join(p for p in (first, last) if p).strip()
        if full:
            return full
        return str(getattr(sender, "title", "") or getattr(sender, "username", "") or "").strip()

    @staticmethod
    def _infer_reply_media_placeholder(msg: Any) -> str:
        if msg is None:
            return ""
        if getattr(msg, "geo", None) is not None or getattr(msg, "venue", None) is not None:
            return "[位置]"
        if getattr(msg, "voice", None) is not None:
            return "[语音]"
        if getattr(msg, "sticker", None) is not None:
            return "[表情]"
        if getattr(msg, "photo", None) is not None:
            return "[图片]"
        if getattr(msg, "video", None) is not None or getattr(msg, "gif", None) is not None:
            return "[视频]"
        if getattr(msg, "document", None) is not None:
            return "[文件]"
        return ""

    @classmethod
    def _extract_bot_reply_sender_and_text(
        cls,
        replied: Any,
        raw_text: str,
    ) -> tuple[str, str]:
        """Extract `(sender_name, body_text)` from a bot-delivered Telegram message without using the Bot's name."""
        text = (raw_text or "").strip()
        if "\n" in text:
            first_line, rest = text.split("\n", 1)
            first_clean = first_line.strip()
            rest_clean = rest.strip()
            if first_clean == "我 (手机端)":
                return ("我", rest_clean)
            if first_clean.startswith("🔔@我 · "):
                return (first_clean[len("🔔@我 · ") :].strip(), rest_clean)
            if first_clean == "🔔@我":
                return ("", rest_clean)
            first_u16 = utf16_len(first_line)
            entities = getattr(replied, "entities", None) or ()
            for ent in entities:
                if (
                    isinstance(ent, types.MessageEntityBold)
                    and int(getattr(ent, "offset", -1)) == 0
                    and int(getattr(ent, "length", -1)) == first_u16
                    and first_clean
                ):
                    return (first_clean, rest_clean)
        if not text:
            return ("", cls._infer_reply_media_placeholder(replied))
        return ("", text)

    async def flush_tg_forwards(self, tg_chat: int, tg_topic: int = 0) -> dict[str, Any] | None:
        """Flush any buffered native Telegram forward batch for `(tg_chat, tg_topic)` immediately."""
        return await self.forwards.flush(tg_chat, tg_topic)

    def _download_fast_kwargs(self) -> dict[str, Any]:
        return {
            "workers": self.config.transfer_parallel_connections,
            "part_size": self.config.transfer_part_size_bytes,
        }

    async def handle_telethon_outgoing_event(self, event: Any, *, via_bot: bool = False) -> dict[str, Any] | None:
        """Adapter converting a real Telethon `events.NewMessage.Event` into `handle_tg_outgoing`."""
        msg = event.message
        tg_chat = int(event.chat_id)
        tg_msg_id = int(msg.id)

        action = getattr(msg, "action", None)
        if action is not None:
            mig_to = getattr(action, "channel_id", None)
            if isinstance(action, types.MessageActionChatMigrateTo) and mig_to:
                self.handle_chat_migration(tg_chat, int(f"-100{mig_to}"))
                return None
            mig_from = getattr(action, "chat_id", None)
            if isinstance(action, types.MessageActionChannelMigrateFrom) and mig_from:
                self.handle_chat_migration(-abs(int(mig_from)), tg_chat)
                return None
            return None

        await self._ensure_bot_identity()
        sender_id = getattr(msg, "sender_id", None)
        if sender_id is None:
            sender_id = getattr(event, "sender_id", None)
        if self._bot_id is not None and sender_id == self._bot_id:
            return None

        if self._consume_self_sent_user_msg(tg_chat, msg):
            return None

        if via_bot:
            owner = self.store.owner
            if owner is None or sender_id is None or int(sender_id) != int(owner):
                return None

        fwd_info = extract_tg_fwd_info(msg)
        text = str(getattr(msg, "raw_text", "") or "")
        if fwd_info is None and (text.startswith("/") or text.lstrip().startswith("//")):
            return None

        tg_topic, reply_to_msg_id = extract_topic_and_reply(msg)
        # In Basic Groups (`-1000000000000 < tg_chat < 0`), `user` and `bot` have separate msg_id spaces.
        # When `user_ready` is True, `user` is the sole outgoing listener for Basic Groups.
        if via_bot and self.user_ready and -1000000000000 < tg_chat < 0 and tg_topic == 0:
            return None

        if not self._claim_tg_msg(tg_chat, tg_msg_id):
            return None

        side = "bot" if via_bot else "user"
        if -1000000000000 < tg_chat < 0:
            fp_media = extract_tg_media_uid(msg)
            fp_text = self.store.normalize_fwd_text_hash(text)
            fp_gid = str(getattr(msg, "grouped_id", "") or "")
            fp = f"{fp_media}|{fp_text}|{fp_gid}"
            if (fp_media or fp_text or fp_gid) and not self._claim_basic_group_cross_side(
                tg_chat=tg_chat,
                side=side,
                sender_id=int(sender_id) if sender_id is not None else None,
                tg_date=extract_tg_msg_date(msg),
                fingerprint=fp,
            ):
                return None

        downloader = self.bot if via_bot else (self.user or self.bot)
        dl_kw = self._download_fast_kwargs()

        if fwd_info is not None:
            if (int(tg_chat), int(tg_topic)) in self._tg_out_albums or (
                int(tg_chat),
                int(tg_topic),
            ) in self._tg_out_album_inflight:
                await self.flush_tg_outgoing_album(tg_chat, tg_topic)
            thread_id = self.resolve_thread_for_tg(tg_chat, tg_topic)
            if not thread_id:
                return None

            f_kind: str | None = None
            f_fname = ""
            f_mime = ""
            f_voice_dur = 0.0
            f_loc: tuple[float, float, str] | tuple[float, float, str, str] | None = None
            f_dl: Callable[[], Awaitable[bytes]] | None = None
            f_stk_thumb: Callable[[], Awaitable[bytes | None]] | None = None

            if getattr(msg, "geo", None) is not None:
                f_kind = "location"
                geo = msg.geo
                venue_obj = getattr(msg, "venue", None)
                v_title = str(getattr(venue_obj, "title", "") or "")
                v_addr = str(getattr(venue_obj, "address", "") or "")
                f_loc = (float(geo.lat), float(geo.long), v_title, v_addr)
            elif getattr(msg, "voice", None) is not None:
                f_kind = "voice"
                for attr in getattr(getattr(msg, "document", None), "attributes", []) or []:
                    if isinstance(attr, types.DocumentAttributeAudio):
                        f_voice_dur = float(getattr(attr, "duration", 0) or 0)

                async def _dl_v() -> bytes:
                    return bytes(await download_file_fast(downloader, msg, **dl_kw))

                f_dl = _dl_v
            elif getattr(msg, "sticker", None) is not None:
                f_kind = "sticker"
                f_mime = str(getattr(getattr(msg, "file", None), "mime_type", "image/webp") or "image/webp")

                async def _dl_s() -> bytes:
                    return bytes(await download_file_fast(downloader, msg, **dl_kw))

                async def _dl_s_thumb() -> bytes | None:
                    return await _download_sticker_raster_thumb(downloader, msg)

                f_dl = _dl_s
                f_stk_thumb = _dl_s_thumb
            elif getattr(msg, "gif", None) is not None:
                f_kind = "gif"
                f_fname = str(getattr(getattr(msg, "file", None), "name", "") or "animation.mp4")
                f_mime = str(getattr(getattr(msg, "file", None), "mime_type", "video/mp4") or "video/mp4")

                async def _dl_gif() -> bytes:
                    return bytes(await download_file_fast(downloader, msg, **dl_kw))

                f_dl = _dl_gif
            elif getattr(msg, "photo", None) is not None:
                f_kind = "photo"
                f_fname = "photo.jpg"

                async def _dl_p() -> bytes:
                    return bytes(await download_file_fast(downloader, msg, **dl_kw))

                f_dl = _dl_p
            elif getattr(msg, "video", None) is not None:
                f_kind = "video"
                f_fname = str(getattr(getattr(msg, "file", None), "name", "") or "video.mp4")

                async def _dl_vid() -> bytes:
                    return bytes(await download_file_fast(downloader, msg, **dl_kw))

                f_dl = _dl_vid
            elif getattr(msg, "document", None) is not None:
                f_kind = "document"
                f_fname = str(getattr(getattr(msg, "file", None), "name", "") or "file.bin")
                f_mime = str(getattr(getattr(msg, "file", None), "mime_type", "") or "")

                async def _dl_doc() -> bytes:
                    return bytes(await download_file_fast(downloader, msg, **dl_kw))

                f_dl = _dl_doc

            return await self.forwards.enqueue(
                thread_id=thread_id,
                tg_chat=tg_chat,
                tg_topic=tg_topic,
                entry=ForwardEntry(
                    tg_msg_id=tg_msg_id,
                    side=side,
                    msg=msg,
                    fwd_info=fwd_info,
                    raw_text=text,
                    tg_media_kind=f_kind,
                    tg_media_filename=f_fname,
                    tg_media_mime=f_mime,
                    tg_voice_duration=f_voice_dur,
                    tg_location=f_loc,
                    download_fn=f_dl,
                    sticker_thumb_fn=f_stk_thumb,
                ),
            )

        reply_sender = ""
        reply_text = ""
        reply_cross_side_allowed = True
        if reply_to_msg_id:
            thread_id_hint = self.resolve_thread_for_tg(tg_chat, tg_topic) or ""
            with contextlib.suppress(Exception):
                replied = await event.get_reply_message()
                if replied:
                    raw_reply_text = str(getattr(replied, "raw_text", "") or getattr(replied, "message", "") or "")
                    r_sender_id = getattr(replied, "sender_id", None)
                    sender_obj = getattr(replied, "sender", None)
                    is_replied_bot = bool(
                        (self._bot_id is not None and r_sender_id is not None and int(r_sender_id) == int(self._bot_id))
                        or getattr(sender_obj, "bot", False)
                    )
                    if not is_replied_bot and sender_obj is None and callable(getattr(replied, "get_sender", None)):
                        with contextlib.suppress(Exception):
                            sender_obj = await replied.get_sender()
                        if getattr(sender_obj, "bot", False):
                            is_replied_bot = True
                            if r_sender_id is None:
                                r_sender_id = getattr(sender_obj, "id", None)
                    owner = self.store.owner
                    is_replied_owner = not is_replied_bot and (
                        bool(getattr(replied, "out", False))
                        or (owner is not None and r_sender_id is not None and int(r_sender_id) == int(owner))
                    )

                    if self._is_basic_group_chat(tg_chat) and (
                        self.store.wx_entry_for_tg(tg_chat, int(reply_to_msg_id), side=side) is None
                    ):
                        r_date = extract_tg_msg_date(replied)
                        r_media = extract_tg_media_uid(replied)
                        r_plain = getattr(replied, "message", None)
                        if not isinstance(r_plain, str) or not r_plain:
                            r_plain = raw_reply_text
                        r_text_hash = self.store.normalize_fwd_text_hash(r_plain)
                        r_sender_kind = "bot" if is_replied_bot else ("user" if is_replied_owner else "")
                        other_side = "bot" if side == "user" else "user"
                        hit = self.store.lookup_chat_msg_by_fingerprint(
                            tg_chat,
                            tg_date=r_date,
                            sender_kind=r_sender_kind,
                            media_uid=r_media,
                            text_hash=r_text_hash,
                            wx_thread=thread_id_hint or None,
                            side=other_side,
                        )
                        if hit is not None:
                            wx_t, wx_m, wx_s, other_mid = hit
                            with self.store._tx():
                                self.store.map_message(tg_chat, side, int(reply_to_msg_id), wx_t, wx_m, wx_s)
                            other_snip = self._msg_snippets_by_side.get(
                                (int(tg_chat), other_side, other_mid)
                            ) or self._msg_snippets.get((int(tg_chat), other_mid))
                            if other_snip is not None:
                                self._remember_snippet_for_side(
                                    tg_chat,
                                    side,
                                    int(reply_to_msg_id),
                                    other_snip[0],
                                    other_snip[1],
                                )
                        else:
                            reply_cross_side_allowed = False

                    if is_replied_bot:
                        reply_sender, reply_text = self._extract_bot_reply_sender_and_text(replied, raw_reply_text)
                        if not reply_sender and thread_id_hint and not thread_id_hint.endswith("@chatroom"):
                            reply_sender = (
                                self.store.thread_title(thread_id_hint)
                                or self.store.topic_title(thread_id_hint)
                                or ""
                            ).strip()
                    elif is_replied_owner:
                        reply_sender = "我"
                        reply_text = raw_reply_text.strip() or self._infer_reply_media_placeholder(replied)
                    else:
                        reply_text = raw_reply_text.strip() or self._infer_reply_media_placeholder(replied)
                        reply_sender = self._sender_display_name(sender_obj)

        media_kind: str | None = None
        media_data: bytes | Path | None = None
        media_filename = ""
        media_mime = ""
        voice_duration = 0.0
        location: tuple[float, float, str] | tuple[float, float, str, str] | None = None
        sticker_thumb_fn: Callable[[], Awaitable[bytes | None]] | None = None

        raw_gid = getattr(msg, "grouped_id", None)
        gid_clean = str(raw_gid).strip() if raw_gid is not None else ""

        if gid_clean and self.config.tg_album_window_sec > 0:
            alb_kind: str | None = None
            alb_fname = ""
            alb_mime = ""
            if getattr(msg, "photo", None) is not None:
                alb_kind = "photo"
                alb_fname = "photo.jpg"
            elif getattr(msg, "video", None) is not None and getattr(msg, "gif", None) is None:
                alb_kind = "video"
                alb_fname = str(getattr(msg.file, "name", "") or "video.mp4")
            elif (
                getattr(msg, "document", None) is not None
                and getattr(msg, "voice", None) is None
                and getattr(msg, "sticker", None) is None
                and getattr(msg, "gif", None) is None
            ):
                alb_kind = "document"
                alb_fname = str(getattr(msg.file, "name", "") or "file.bin")
                alb_mime = str(getattr(msg.file, "mime_type", "") or "")

            if alb_kind is not None:
                thread_id = self.resolve_thread_for_tg(tg_chat, tg_topic)
                if not thread_id:
                    return None

                async def _lazy_dl() -> bytes:
                    return bytes(await download_file_fast(downloader, msg, **dl_kw))

                await self._enqueue_tg_outgoing_album_item(
                    grouped_id=gid_clean,
                    thread_id=thread_id,
                    tg_chat=tg_chat,
                    tg_topic=tg_topic,
                    entry=_TgOutAlbumEntry(
                        tg_msg_id=tg_msg_id,
                        side="bot" if via_bot else "user",
                        media_kind=alb_kind,
                        download_fn=_lazy_dl,
                        media_filename=alb_fname,
                        media_mime=alb_mime,
                        text=text,
                        reply_to_msg_id=reply_to_msg_id,
                        reply_sender_name=reply_sender,
                        reply_text=reply_text,
                    ),
                )
                return {"status": "buffered_album", "grouped_id": gid_clean}

        tmp_out_dir: str | None = None
        doc_size = int(getattr(getattr(msg, "document", None), "size", 0) or 0)
        can_stream_out = bool(
            doc_size > OUTGOING_STREAM_THRESHOLD_BYTES
            and getattr(self.wechat, "staging_dir", None) is not None
        )

        try:
            if getattr(msg, "geo", None) is not None:
                media_kind = "location"
                geo = msg.geo
                venue_obj = getattr(msg, "venue", None)
                venue_title = str(getattr(venue_obj, "title", "") or "")
                venue_addr = str(getattr(venue_obj, "address", "") or "")
                location = (float(geo.lat), float(geo.long), venue_title, venue_addr)
            elif getattr(msg, "voice", None) is not None:
                media_kind = "voice"
                media_data = bytes(await download_file_fast(downloader, msg, **dl_kw))
                for attr in getattr(msg.document, "attributes", []):
                    if isinstance(attr, types.DocumentAttributeAudio):
                        voice_duration = float(getattr(attr, "duration", 0) or 0)
            elif getattr(msg, "sticker", None) is not None:
                media_kind = "sticker"
                media_mime = str(getattr(msg.file, "mime_type", "image/webp") or "image/webp")
                media_data = bytes(await download_file_fast(downloader, msg, **dl_kw))

                async def _dl_out_stk_thumb() -> bytes | None:
                    return await _download_sticker_raster_thumb(downloader, msg)

                sticker_thumb_fn = _dl_out_stk_thumb
            elif getattr(msg, "gif", None) is not None:
                media_kind = "gif"
                media_filename = str(getattr(msg.file, "name", "") or "animation.mp4")
                media_mime = str(getattr(msg.file, "mime_type", "video/mp4") or "video/mp4")
                if can_stream_out:
                    tmp_out_dir = await asyncio.to_thread(tempfile.mkdtemp, prefix="wxbridge_out_")
                    out_file = Path(tmp_out_dir) / (Path(media_filename).name or "animation.mp4")
                    media_data = await download_file_fast(downloader, msg, out_path=out_file, **dl_kw)
                else:
                    media_data = bytes(await download_file_fast(downloader, msg, **dl_kw))
            elif getattr(msg, "photo", None) is not None:
                media_kind = "photo"
                media_filename = "photo.jpg"
                media_data = bytes(await download_file_fast(downloader, msg, **dl_kw))
            elif getattr(msg, "video", None) is not None:
                media_kind = "video"
                media_filename = str(getattr(msg.file, "name", "") or "video.mp4")
                if can_stream_out:
                    tmp_out_dir = await asyncio.to_thread(tempfile.mkdtemp, prefix="wxbridge_out_")
                    out_file = Path(tmp_out_dir) / (Path(media_filename).name or "video.mp4")
                    media_data = await download_file_fast(downloader, msg, out_path=out_file, **dl_kw)
                else:
                    media_data = bytes(await download_file_fast(downloader, msg, **dl_kw))
            elif getattr(msg, "document", None) is not None:
                media_kind = "document"
                media_filename = str(getattr(msg.file, "name", "") or "file.bin")
                media_mime = str(getattr(msg.file, "mime_type", "") or "")
                if can_stream_out:
                    tmp_out_dir = await asyncio.to_thread(tempfile.mkdtemp, prefix="wxbridge_out_")
                    out_file = Path(tmp_out_dir) / (Path(media_filename).name or "file.bin")
                    media_data = await download_file_fast(downloader, msg, out_path=out_file, **dl_kw)
                else:
                    media_data = bytes(await download_file_fast(downloader, msg, **dl_kw))

            out_res = await self.handle_tg_outgoing(
                tg_chat=tg_chat,
                tg_msg_id=tg_msg_id,
                text=text,
                tg_topic=tg_topic,
                reply_to_msg_id=reply_to_msg_id,
                reply_sender_name=reply_sender,
                reply_text=reply_text,
                media_kind=media_kind,
                media_bytes=media_data,
                media_filename=media_filename,
                media_mime=media_mime,
                voice_duration=voice_duration,
                location=location,
                side=side,
                sticker_thumb_fn=sticker_thumb_fn,
                _reply_cross_side_allowed=reply_cross_side_allowed,
            )
            if out_res and out_res.get("thread_id"):
                tg_date = extract_tg_msg_date(msg)
                media_uid = extract_tg_media_uid(msg)
                text_hash = self.store.normalize_fwd_text_hash(text)
                out_thread = str(out_res["thread_id"])
                out_uid = str(out_res.get("msg_uid") or "") or None
                out_svr = str(out_res.get("svr_id") or "") or None
                if tg_date > 0 and (media_uid or text_hash):
                    self.store.index_tg_forward(
                        tg_chat,
                        side,
                        tg_msg_id,
                        tg_date=tg_date,
                        sender_kind="user",
                        media_uid=media_uid,
                        text_hash=text_hash,
                        wx_thread=out_thread,
                        wx_msg=out_uid,
                        wx_server=out_svr,
                    )
                    self._flush_pending_basic_group_mirrors(
                        tg_chat,
                        source_side=side,
                        source_msg_id=tg_msg_id,
                        tg_date=tg_date,
                        sender_kind="user",
                        media_uid=media_uid,
                        text_hash=text_hash,
                        wx_thread=out_thread,
                        wx_msg=out_uid,
                        wx_server=out_svr,
                        sender_name="我",
                        snippet_text=text,
                    )
            return out_res
        finally:
            if tmp_out_dir is not None:
                await asyncio.to_thread(shutil.rmtree, tmp_out_dir, True)

    async def format_outgoing_location(
        self,
        location: tuple[float, float, str] | tuple[float, float, str, str],
    ) -> str:
        """Resolve reverse-geocoded POI/address for plain coordinate pins and format WeChat location text."""
        lat = float(location[0])
        lng = float(location[1])
        title = str(location[2] or "").strip() if len(location) >= 3 else ""
        address = str(location[3] or "").strip() if len(location) >= 4 else ""

        if not title and not address and self.config.location_reverse_geocode:
            resolved = await self.geocoder.resolve(
                lat,
                lng,
                coord_system=self.config.location_coord_system,
            )
            if resolved is not None:
                title, address = resolved

        return format_outgoing_location_text(
            lat,
            lng,
            title=title,
            address=address,
            coord_system=self.config.location_coord_system,
            include_map_link=self.config.location_map_link,
        )
