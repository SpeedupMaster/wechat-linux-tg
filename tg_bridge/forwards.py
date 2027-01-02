"""Telegram Native Forward (`fwd_from`) recognition, bridged WCDB source restoration, and multi-forward merging.

Implements Pure `tg-bridge` Option B:
- Indexes bridged Telegram messages in `Store.tg_fwd_index` so native Telegram Forwards resolve back to
  `(src_thread, src_msg_uid, src_svr_id)`.
- Queries read-only `GET /v1/messages/item` on `wechatd` to restore original WeChat URLs, structured cards,
  chat histories, and lossless local decrypted attachments — preventing 800px Pillow card PNG screenshots or
  Bot sender headers from being mistakenly sent as raw photos/text.
- Debounces multi-select Telegram forwards (`2..N` items, whether bridged WeChat messages or external Telegram
  channel/group/friend forwards) into a clean WeChat-style combined chat-history text block (`📋 ...聊天记录`)
  paired with a single `send_media_batch` call for any media attachments.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import html
import io
import json
import logging
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

import httpx
from telethon import Button, types, utils

from . import stickers as _stickers_mod
from .cards import render_chat_history_card
from .client import TargetMismatchError, WeChatdError
from .emojis import convert_wechat_emojis
from .formatting import escape_html
from .geocoding import format_outgoing_location_text
from .media import MediaConversionError, normalize_image_bytes_and_filename, tg_sticker_to_png_or_gif, wxgf_to_sticker

if TYPE_CHECKING:
    from .core import BridgeCore

log = logging.getLogger(__name__)

FWD_MAX_ITEMS = 100
FWD_MERGED_CHUNK_MAX_CHARS = 3500
_NATIVE_FWD_MAX_COMBINE_ITEMS = 30
_NATIVE_FWD_UNFORWARDABLE_TYPES = frozenset({"voice", "system", "pat", "transfer", "red_packet", "call"})
_NATIVE_SINGLE_RICH_CARD_TYPES = frozenset(
    {"chat_history", "link", "card", "channels", "channels_live", "location", "note"}
)
_NATIVE_FWD_FALLBACK_STATUSES = frozenset({400, 404, 422, 501})
_HTML_TAG_RE = re.compile(r"<[^>]+>")

_CARD_TEXT_ONLY_WX_TYPES = frozenset(
    {
        "text",
        "link",
        "card",
        "chat_history",
        "location",
        "location_sharing",
        "transfer",
        "red_packet",
        "split_bill",
        "channels",
        "channels_live",
        "note",
        "group_note",
        "group_announcement",
        "template_notification",
        "call",
        "pat",
        "system",
    }
)


def strip_html_plain(text: str | None) -> str:
    return html.unescape(_HTML_TAG_RE.sub("", text or "")).strip()


def extract_tg_msg_date(obj: Any) -> int:
    d = getattr(obj, "date", None)
    if isinstance(d, datetime):
        return int(d.timestamp())
    if isinstance(d, (int, float)) and not isinstance(d, bool):
        return int(d)
    return 0


def extract_tg_media_uid(msg: Any) -> str:
    """Return a stable Telegram media identifier (`photo:<id>`, `doc:<id>`, `geo:<lat>,<lng>`) for `tg_fwd_index`."""
    uid = getattr(msg, "_media_uid", "")
    if uid:
        return str(uid)
    media = getattr(msg, "media", None)
    if isinstance(media, types.MessageMediaPhoto):
        pid = getattr(getattr(media, "photo", None), "id", None)
        return f"photo:{pid}" if pid is not None else "photo:unknown"
    if isinstance(media, types.MessageMediaDocument):
        did = getattr(getattr(media, "document", None), "id", None)
        return f"doc:{did}" if did is not None else "doc:unknown"
    if isinstance(media, (types.MessageMediaGeo, types.MessageMediaVenue)):
        geo = getattr(media, "geo", None)
        lat = getattr(geo, "lat", None)
        lng = getattr(geo, "long", None)
        if isinstance(lat, (int, float)) and isinstance(lng, (int, float)):
            return f"geo:{lat:.5f},{lng:.5f}"

    photo = getattr(msg, "photo", None)
    if photo is not None and getattr(photo, "id", None) is not None:
        return f"photo:{photo.id}"
    doc = getattr(msg, "document", None)
    if doc is not None and getattr(doc, "id", None) is not None:
        return f"doc:{doc.id}"
    geo = getattr(msg, "geo", None)
    if geo is not None:
        lat = getattr(geo, "lat", None)
        lng = getattr(geo, "long", None)
        if isinstance(lat, (int, float)) and isinstance(lng, (int, float)):
            return f"geo:{lat:.5f},{lng:.5f}"
    return ""


def _entity_display_name(ent: Any) -> str:
    if ent is None:
        return ""
    first = str(getattr(ent, "first_name", "") or "").strip()
    last = str(getattr(ent, "last_name", "") or "").strip()
    full = " ".join(p for p in (first, last) if p).strip()
    if full:
        return full
    return str(getattr(ent, "title", "") or getattr(ent, "username", "") or "").strip()


def extract_tg_fwd_info(msg: Any) -> dict[str, Any] | None:
    """Extract normalized forward metadata from Telethon `msg.fwd_from`, or `None` if not a native forward."""
    fwd = getattr(msg, "fwd_from", None)
    if fwd is None:
        return None

    fwd_date = extract_tg_msg_date(fwd)
    from_user_id = getattr(fwd, "from_user_id", None)
    from_chat_id = getattr(fwd, "from_chat_id", None)
    direct_msg_id = getattr(fwd, "saved_from_msg_id", None) or getattr(fwd, "channel_post", None)
    from_name = str(getattr(fwd, "from_name", "") or getattr(fwd, "post_author", "") or "").strip()

    if from_user_id is None and from_chat_id is None:
        from_id = getattr(fwd, "from_id", None)
        if isinstance(from_id, types.PeerUser):
            from_user_id = int(from_id.user_id)
        elif isinstance(from_id, (types.PeerChannel, types.PeerChat)):
            with contextlib.suppress(Exception):
                from_chat_id = int(utils.get_peer_id(from_id))
        elif isinstance(from_id, int):
            from_user_id = from_id

    if from_chat_id is None:
        saved_peer = getattr(fwd, "saved_from_peer", None)
        if saved_peer is not None:
            with contextlib.suppress(Exception):
                from_chat_id = int(utils.get_peer_id(saved_peer))

    author_name = from_name
    if not author_name:
        fwd_helper = getattr(msg, "forward", None)
        if fwd_helper is not None:
            author_name = _entity_display_name(getattr(fwd_helper, "sender", None)) or _entity_display_name(
                getattr(fwd_helper, "chat", None)
            )

    origin_type = str(getattr(fwd, "origin_type", "") or "").strip()
    if not origin_type:
        if from_user_id is not None:
            origin_type = "user"
        elif from_name and from_chat_id is None:
            origin_type = "hidden_user"
        elif from_chat_id is not None:
            origin_type = "channel" if direct_msg_id else "chat"
        else:
            origin_type = "unknown"

    return {
        "date": fwd_date,
        "origin_type": origin_type,
        "from_user_id": int(from_user_id) if from_user_id is not None else None,
        "from_chat_id": int(from_chat_id) if from_chat_id is not None else None,
        "direct_msg_id": int(direct_msg_id) if direct_msg_id is not None else None,
        "from_name": from_name or None,
        "author_name": author_name,
    }


def strip_bot_sender_header(raw_text: str, *, is_group_source: bool = False) -> tuple[str, str]:
    """Strip bridge Bot's sender header (`我 (手机端)`, `🔔@我 · 张三`, or group `张三`) from forwarded plain text."""
    norm = (raw_text or "").replace("\r\n", "\n").replace("\r", "\n")
    if not norm.strip():
        return "", ""
    first, sep, rest = norm.partition("\n")
    f = first.strip()
    if f == "我 (手机端)":
        return "我", (rest if sep else "")
    if f.startswith("📱 "):
        who = "我" if "手机端" in f else (f[2:].strip() or "我")
        return who, (rest if sep else "")
    if f.startswith("🔔@我"):
        who = f.split("·", 1)[1].strip() if "·" in f else ""
        return who, (rest if sep else "")
    if is_group_source and sep and 0 < len(f) <= 64:
        return f, rest
    return "", norm


def render_wcdb_item_text(item: dict[str, Any]) -> str:
    """Render a parsed WCDB message dict into clean WeChat-ready plain text (never a static card screenshot)."""
    msg_type = str(item.get("msg_type") or "text")
    text = str(item.get("text") or "").strip()

    if msg_type == "text":
        quote = item.get("quote") if isinstance(item.get("quote"), dict) else None
        if quote and quote.get("text"):
            q_who = str(quote.get("sender_name") or "").strip()
            q_txt = " ".join(str(quote.get("text") or "").split())[:80]
            q_hdr = f"「{q_who}: {q_txt}」" if q_who else f"「{q_txt}」"
            return f"{q_hdr}\n- - - - - - - - - - - - - - -\n{text}".strip()
        return text

    if msg_type == "link":
        link = item.get("link") if isinstance(item.get("link"), dict) else {}
        title = str(link.get("title") or text or "").strip()
        desc = str(link.get("description") or "").strip()
        url = str(link.get("url") or "").strip()
        mp = link.get("mini_program") if isinstance(link.get("mini_program"), dict) else None
        if mp and not url:
            app_name = str(mp.get("display_name") or link.get("source_name") or "小程序").strip()
            lines = [f"🧩 [{app_name}] {title}".strip()]
            if desc and desc != title:
                lines.append(desc[:240])
            return "\n".join(lines)
        lines = []
        if title:
            lines.append(f"🔗 {title}")
        if desc and desc != title:
            lines.append(desc[:240])
        if url:
            lines.append(url)
        return "\n".join(lines).strip() or text or "[链接]"

    if msg_type == "card":
        card = item.get("card") if isinstance(item.get("card"), dict) else {}
        nick = str(card.get("nickname") or text or "").strip()
        ident = str(card.get("alias") or card.get("wxid") or "").strip()
        org = str(card.get("organization") or card.get("cert_info") or "").strip()
        lines = [f"🪪 [名片] {nick}".strip()]
        if org:
            lines.append(org)
        if ident:
            lines.append(f"微信号：{ident}")
        return "\n".join(lines)

    if msg_type == "chat_history":
        ch = item.get("chat_history") if isinstance(item.get("chat_history"), dict) else {}
        title = str(ch.get("title") or "聊天记录").strip()
        sub_items = list(ch.get("items") or [])
        lines = [f"📋 {title}"]
        for sub in sub_items[:30]:
            if not isinstance(sub, dict):
                continue
            who = str(sub.get("sender") or "").strip()
            tm = str(sub.get("time") or "").strip()
            cnt = str(sub.get("content") or "").strip()
            hdr = f"{who} ({tm})" if (who and tm) else (who or tm)
            lines.append(f"{hdr}: {cnt}" if hdr else cnt)
        if len(sub_items) > 30:
            lines.append(f"…（共 {len(sub_items)} 条）")
        elif not sub_items and ch.get("desc"):
            lines.append(str(ch["desc"]).strip())
        return "\n".join(lines)

    if msg_type == "location":
        loc = item.get("location") if isinstance(item.get("location"), dict) else {}
        poi = str(loc.get("poi_name") or "").strip()
        lbl = str(loc.get("label") or "").strip()
        lat, lng = loc.get("lat"), loc.get("lng")
        if isinstance(lat, (int, float)) and isinstance(lng, (int, float)) and not (lat == 0 and lng == 0):
            return format_outgoing_location_text(
                float(lat),
                float(lng),
                title=poi or lbl or text,
                address=lbl if poi else "",
                coord_system="gcj02",
                include_map_link=True,
            )
        head = f"{poi} - {lbl}" if (poi and lbl and lbl != poi) else (poi or lbl or text or "位置")
        return f"📍 {head}"

    if msg_type in ("channels", "channels_live"):
        ch_info = item.get("channels") if isinstance(item.get("channels"), dict) else {}
        tag = "视频号直播" if msg_type == "channels_live" else "视频号"
        author = str(ch_info.get("author") or ch_info.get("nickname") or "").strip()
        desc = str(ch_info.get("title") or ch_info.get("desc") or text or "").strip()
        body = f"{author}：{desc}" if (author and desc) else (desc or author)
        return f"🎬 [{tag}] {body}".strip()

    if msg_type in ("note", "group_note", "group_announcement"):
        note = item.get("note") if isinstance(item.get("note"), dict) else {}
        if msg_type == "group_announcement":
            return f"📢 [群公告]\n{str(note.get('text') or text).strip()}".strip()
        if msg_type == "group_note":
            ntitle = str(note.get("title") or "群接龙").strip()
            entries = [str(x).strip() for x in (note.get("entries") or []) if str(x).strip()]
            body = "\n".join(entries) if entries else str(note.get("raw") or text).strip()
            return f"📝 {ntitle}\n{body}".strip()
        ntitle = str(note.get("title") or "收藏笔记").strip()
        excerpt = str(note.get("excerpt") or text).strip()
        return f"📒 [{ntitle}]\n{excerpt}".strip()

    if msg_type == "transfer":
        payment = item.get("payment") if isinstance(item.get("payment"), dict) else {}
        fee = str(payment.get("feedesc") or "").strip()
        memo = str(payment.get("memo") or "").strip()
        return " ".join(p for p in ("[微信转账]", fee, memo) if p) or text or "[微信转账]"

    if msg_type == "red_packet":
        payment = item.get("payment") if isinstance(item.get("payment"), dict) else {}
        rpt = str(payment.get("title") or text or "恭喜发财").strip()
        return f"[微信红包] {rpt}"

    if msg_type == "voice":
        media = item.get("media") if isinstance(item.get("media"), dict) else {}
        dur = int(round(float(media.get("duration_sec") or 0)))
        return f"[语音 {dur}s]"

    return text or f"[{msg_type}]"


def format_merged_forward_chunks(
    title: str,
    entries: list[dict[str, Any]],
    *,
    max_chars: int = FWD_MERGED_CHUNK_MAX_CHARS,
) -> list[str]:
    """Format `2..N` forwarded entries into WeChat-style combined chat-history text block(s)."""
    if not entries:
        return []

    valid_dates = [
        datetime.fromtimestamp(int(e["ts"]))
        for e in entries
        if int(e.get("ts") or 0) > 0
    ]
    multi_day = len({(d.year, d.month, d.day) for d in valid_dates}) > 1

    blocks: list[str] = []
    for e in entries:
        who = str(e.get("sender") or "转发").strip() or "转发"
        ts = int(e.get("ts") or 0)
        if ts > 0:
            dt = datetime.fromtimestamp(ts)
            t_str = dt.strftime("%m-%d %H:%M") if multi_day else dt.strftime("%H:%M")
            hdr = f"▪ {who} ({t_str})"
        else:
            hdr = f"▪ {who}"
        body = str(e.get("body") or "[消息]").strip() or "[消息]"
        blocks.append(f"{hdr}\n{body}")

    base_header = f"{title}\n────────────"
    joined = base_header + "\n" + "\n\n".join(blocks)
    if len(joined) <= max_chars:
        return [joined]

    raw_pages: list[list[str]] = []
    cur_page: list[str] = []
    cur_len = len(base_header) + 12
    for blk in blocks:
        blk_fit = blk[: max(200, max_chars - len(base_header) - 24)]
        add_len = len(blk_fit) + (2 if cur_page else 0)
        if cur_page and (cur_len + add_len) > max_chars:
            raw_pages.append(cur_page)
            cur_page = [blk_fit]
            cur_len = len(base_header) + 12 + len(blk_fit)
        else:
            cur_page.append(blk_fit)
            cur_len += add_len
    if cur_page:
        raw_pages.append(cur_page)

    total_pages = len(raw_pages)
    return [
        f"{title} ({idx}/{total_pages})\n────────────\n" + "\n\n".join(page)
        for idx, page in enumerate(raw_pages, start=1)
    ]


@dataclass
class ForwardEntry:
    tg_msg_id: int
    side: str
    msg: Any
    fwd_info: dict[str, Any]
    raw_text: str
    tg_media_kind: str | None = None
    tg_media_filename: str = ""
    tg_media_mime: str = ""
    tg_voice_duration: float = 0.0
    tg_location: tuple[float, float, str] | tuple[float, float, str, str] | None = None
    download_fn: Callable[[], Awaitable[bytes]] | None = None
    sticker_thumb_fn: Callable[[], Awaitable[bytes | None]] | None = None


@dataclass
class _ForwardBuffer:
    thread_id: str
    tg_chat: int
    tg_topic: int
    started_at: float
    items: list[ForwardEntry] = field(default_factory=list)
    task: asyncio.Task[Any] | None = None


class ForwardAggregator:
    """Debounces native Telegram forwards per `(tg_chat, tg_topic)` and restores bridged WCDB sources."""

    def __init__(self, core: BridgeCore) -> None:
        self.core = core
        self._buffers: dict[tuple[int, int], _ForwardBuffer] = {}
        self._locks: dict[tuple[int, int], asyncio.Lock] = {}
        self._inflight: dict[tuple[int, int], asyncio.Task[Any]] = {}

    def has_pending(self, tg_chat: int, tg_topic: int) -> bool:
        key = (int(tg_chat), int(tg_topic))
        return key in self._buffers or key in self._inflight

    def pending_keys(self) -> list[tuple[int, int]]:
        return list({*self._buffers.keys(), *self._inflight.keys()})

    def _lock_for(self, key: tuple[int, int]) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    async def enqueue(
        self,
        *,
        thread_id: str,
        tg_chat: int,
        tg_topic: int,
        entry: ForwardEntry,
    ) -> dict[str, Any]:
        key = (int(tg_chat), int(tg_topic))
        existing = self._buffers.get(key)
        if existing is not None and existing.thread_id != thread_id:
            await self.flush(tg_chat, tg_topic)
            existing = None

        now = time.monotonic()
        if existing is None:
            buf = _ForwardBuffer(
                thread_id=thread_id,
                tg_chat=int(tg_chat),
                tg_topic=int(tg_topic),
                started_at=now,
            )
            self._buffers[key] = buf
        else:
            buf = existing

        buf.items.append(entry)
        if buf.task and not buf.task.done():
            buf.task.cancel()
        buf.task = None

        if len(buf.items) >= FWD_MAX_ITEMS:
            self._spawn_flush(key, buf)
            return {"status": "buffered_forward", "count": len(buf.items)}

        debounce = max(0.01, float(self.core.config.tg_forward_window_sec))
        max_wait = max(debounce, float(self.core.config.tg_forward_max_wait_sec))
        remaining = max(0.0, max_wait - (now - buf.started_at))
        delay = min(debounce, remaining)

        async def _delayed(target_buf: _ForwardBuffer = buf, wait_s: float = delay) -> None:
            try:
                if wait_s > 0:
                    await asyncio.sleep(wait_s)
                if self._buffers.get(key) is target_buf:
                    self._buffers.pop(key, None)
                    target_buf.task = None
                    await self._run_serialized(key, target_buf)
            except asyncio.CancelledError:
                return
            except Exception:
                log.exception("Failed flushing native Telegram forward batch for %s", key)

        task = asyncio.create_task(_delayed(), name=f"tg-fwd-{tg_chat}-{tg_topic}")
        buf.task = task
        self.core._bg_tasks.add(task)
        task.add_done_callback(self.core._bg_tasks.discard)
        return {"status": "buffered_forward", "count": len(buf.items)}

    def _spawn_flush(self, key: tuple[int, int], buf: _ForwardBuffer) -> None:
        if self._buffers.get(key) is buf:
            self._buffers.pop(key, None)
        if buf.task and not buf.task.done():
            buf.task.cancel()
        buf.task = None
        task = asyncio.create_task(self._run_serialized(key, buf))
        self.core._bg_tasks.add(task)
        task.add_done_callback(self.core._bg_tasks.discard)

    async def flush(self, tg_chat: int, tg_topic: int = 0) -> dict[str, Any] | None:
        key = (int(tg_chat), int(tg_topic))
        buf = self._buffers.pop(key, None)
        if buf is not None:
            if buf.task and not buf.task.done() and buf.task is not asyncio.current_task():
                buf.task.cancel()
            buf.task = None
            return await self._run_serialized(key, buf)

        inflight = self._inflight.get(key)
        if inflight is not None and not inflight.done() and inflight is not asyncio.current_task():
            await asyncio.shield(inflight)
        return None

    async def _run_serialized(self, key: tuple[int, int], buf: _ForwardBuffer) -> dict[str, Any] | None:
        lock = self._lock_for(key)
        cur_task = asyncio.current_task()
        if cur_task is not None:
            self._inflight[key] = cur_task
        try:
            async with lock:
                return await self._flush_buffer(buf)
        finally:
            if self._inflight.get(key) is cur_task:
                self._inflight.pop(key, None)
            if not lock.locked() and key not in self._buffers and key not in self._inflight:
                if self._locks.get(key) is lock:
                    self._locks.pop(key, None)

    def _lookup_candidates(self, entry: ForwardEntry) -> list[tuple[int, int, str, str | None, str | None]]:
        info = entry.fwd_info
        store = self.core.store

        # Tier 0: direct source chat + message id (Saved Messages / channel / supergroup forward header)
        if info.get("from_chat_id") is not None and info.get("direct_msg_id") is not None:
            fc = int(info["from_chat_id"])
            fmid = int(info["direct_msg_id"])
            for s in ("bot", "user"):
                hit = store.wx_entry_for_tg(fc, fmid, side=s)
                if hit:
                    return [(fc, fmid, hit[0], hit[1], hit[2])]

        fwd_date = int(info.get("date") or 0)
        if fwd_date <= 0:
            return []

        otype = str(info.get("origin_type") or "")
        bot_id = self.core._bot_id
        owner_id = store.owner

        if otype == "user":
            uid = info.get("from_user_id")
            if uid is None:
                return []
            if bot_id is not None and int(uid) == int(bot_id):
                sender_kind = "bot"
            elif owner_id is not None and int(uid) == int(owner_id):
                sender_kind = "user"
            else:
                return []
        elif otype == "hidden_user":
            sender_kind = "user"
        else:
            return []

        return store.lookup_native_forward(
            tg_date=fwd_date,
            sender_kind=sender_kind,
            media_uid=extract_tg_media_uid(entry.msg),
            text_hash=store.normalize_fwd_text_hash(entry.raw_text),
        )

    async def _prepare_sticker_bytes(
        self,
        raw: bytes,
        mime: str,
        *,
        sticker_thumb_fn: Callable[[], Awaitable[bytes | None]] | None = None,
    ) -> tuple[bytes, str, str]:
        is_wxgf = (
            raw[:4] == b"wxgf"
            or (len(raw) >= 8 and raw[1:5] == b"wxgf")
            or "wxgf" in (mime or "").lower()
        )
        if is_wxgf:
            wxgf_payload = raw[1:] if (len(raw) >= 8 and raw[1:5] == b"wxgf") else raw
            raw, mime = await wxgf_to_sticker(wxgf_payload, ffmpeg_bin=self.core.ffmpeg_bin)
        sticker_cache = getattr(self.core, "sticker_cache", None)
        try:
            return await tg_sticker_to_png_or_gif(
                raw,
                mime or "image/webp",
                ffmpeg_bin=self.core.ffmpeg_bin,
                cache=sticker_cache,
            )
        except MediaConversionError:
            if sticker_thumb_fn is not None:
                thumb_bytes = await sticker_thumb_fn()
                if thumb_bytes:
                    return await tg_sticker_to_png_or_gif(
                        thumb_bytes,
                        "image/webp",
                        ffmpeg_bin=self.core.ffmpeg_bin,
                        cache=sticker_cache,
                    )
            raise

    async def _resolve_item(
        self,
        entry: ForwardEntry,
        chosen_cand: tuple[int, int, str, str | None, str | None] | None,
    ) -> dict[str, Any]:
        """Resolve one `ForwardEntry` into normalized `{src_thread, sender, ts, wcdb_item, text, media_tuple}`."""
        fwd_ts = int(entry.fwd_info.get("date") or 0)
        wcdb_item: dict[str, Any] | None = None
        src_thread = ""
        src_uid = ""
        src_svr = ""

        if chosen_cand is not None:
            _sc, _sm, src_thread, uid_opt, svr_opt = chosen_cand
            src_uid = str(uid_opt or "")
            src_svr = str(svr_opt or "")
            with contextlib.suppress(Exception):
                wcdb_item = await self.core.wechat.get_message_item(
                    src_thread,
                    msg_uid=src_uid,
                    svr_id=src_svr,
                )

        if wcdb_item is not None:
            wtype = str(wcdb_item.get("msg_type") or "text")
            is_self = bool(wcdb_item.get("is_sender"))
            sender = "我" if is_self else (str(wcdb_item.get("sender_name") or "").strip() or self.core.contact_display_name(src_thread))
            item_ts = int(wcdb_item.get("create_time") or fwd_ts or 0)

            if wtype in _CARD_TEXT_ONLY_WX_TYPES:
                return {
                    "entry": entry,
                    "src_thread": src_thread,
                    "sender": sender or "微信消息",
                    "ts": item_ts,
                    "kind": "text",
                    "text": render_wcdb_item_text(wcdb_item),
                    "media": None,
                    "wcdb_item": wcdb_item,
                }

            if wtype in ("image", "video", "file"):
                media_meta = wcdb_item.get("media") if isinstance(wcdb_item.get("media"), dict) else {}
                eff_uid = str(wcdb_item.get("msg_uid") or src_uid)
                raw_bytes: bytes | None = None
                dl_mime = ""
                if eff_uid:
                    with contextlib.suppress(Exception):
                        raw_bytes, dl_mime = await self.core.wechat.download_media(eff_uid, tier="full")
                if not raw_bytes and entry.download_fn is not None:
                    with contextlib.suppress(Exception):
                        raw_bytes = await entry.download_fn()
                        dl_mime = entry.tg_media_mime
                default_ext = ".jpg" if wtype == "image" else (".mp4" if wtype == "video" else ".bin")
                fname = str(media_meta.get("filename") or entry.tg_media_filename or f"forward{default_ext}")
                if raw_bytes and wtype == "image":
                    raw_bytes, dl_mime, fname = await asyncio.to_thread(
                        normalize_image_bytes_and_filename,
                        raw_bytes,
                        dl_mime,
                        fname,
                        ffmpeg_bin=self.core.ffmpeg_bin,
                    )
                if raw_bytes:
                    return {
                        "entry": entry,
                        "src_thread": src_thread,
                        "sender": sender or "微信消息",
                        "ts": item_ts,
                        "kind": "media",
                        "text": str(wcdb_item.get("text") or "").strip(),
                        "media": {"data": raw_bytes, "filename": fname, "kind": wtype},
                        "wcdb_item": wcdb_item,
                    }
                return {
                    "entry": entry,
                    "src_thread": src_thread,
                    "sender": sender or "微信消息",
                    "ts": item_ts,
                    "kind": "text",
                    "text": f"[文件: {fname}]",
                    "media": None,
                    "wcdb_item": wcdb_item,
                }

            if wtype == "sticker":
                eff_uid = str(wcdb_item.get("msg_uid") or src_uid)
                wcdb_media = wcdb_item.get("media") if isinstance(wcdb_item.get("media"), dict) else {}
                wcdb_md5 = str(wcdb_media.get("md5") or "").strip().lower()
                sticker_cache = getattr(self.core, "sticker_cache", None)

                def _cache_resolved_sticker(payload_bytes: bytes) -> None:
                    if sticker_cache is None or not payload_bytes:
                        return
                    put_md5 = getattr(sticker_cache, "put_by_wechat_md5", None)
                    if not callable(put_md5):
                        return
                    if wcdb_md5:
                        put_md5(wcdb_md5, payload_bytes)
                    put_md5(hashlib.md5(payload_bytes).hexdigest(), payload_bytes)

                candidates_stk: list[tuple[bytes, str]] = []
                if eff_uid:
                    with contextlib.suppress(Exception):
                        raw_wcdb_stk, wcdb_stk_mime = await self.core.wechat.download_media(eff_uid, tier="full")
                        if raw_wcdb_stk:
                            candidates_stk.append((raw_wcdb_stk, wcdb_stk_mime))
                for raw_stk, stk_mime in candidates_stk:
                    with contextlib.suppress(Exception):
                        # Never fall back to `entry.sticker_thumb_fn` on WeChat cache decode failure:
                        # WeChat 4.x local `cache/.../Emoticon/<md5>` files can be encrypted ciphertext,
                        # and short-circuiting into a static 320px thumbnail would skip `entry.download_fn()`
                        # (which holds the full animated TG sticker) AND poison `sticker_cache`.
                        conv_bytes, conv_name, wx_kind = await self._prepare_sticker_bytes(
                            raw_stk,
                            stk_mime,
                            sticker_thumb_fn=None,
                        )
                        _cache_resolved_sticker(conv_bytes)
                        return {
                            "entry": entry,
                            "src_thread": src_thread,
                            "sender": sender or "微信消息",
                            "ts": item_ts,
                            "kind": "media",
                            "text": "",
                            "media": {"data": conv_bytes, "filename": conv_name, "kind": wx_kind},
                            "wcdb_item": wcdb_item,
                        }
                if entry.download_fn is not None:
                    raw_tg_stk: bytes | None = None
                    with contextlib.suppress(Exception):
                        raw_tg_stk = await entry.download_fn()
                    if raw_tg_stk:
                        try:
                            conv_bytes, conv_name, wx_kind = await self._prepare_sticker_bytes(
                                raw_tg_stk,
                                entry.tg_media_mime,
                                sticker_thumb_fn=None,
                            )
                            _cache_resolved_sticker(conv_bytes)
                            return {
                                "entry": entry,
                                "src_thread": src_thread,
                                "sender": sender or "微信消息",
                                "ts": item_ts,
                                "kind": "media",
                                "text": "",
                                "media": {"data": conv_bytes, "filename": conv_name, "kind": wx_kind},
                                "wcdb_item": wcdb_item,
                            }
                        except Exception:
                            # Last resort: degraded static thumbnail for Option B send only — do NOT
                            # poison `sticker_cache` under `wcdb_md5` with a static thumbnail.
                            if entry.sticker_thumb_fn is not None:
                                with contextlib.suppress(Exception):
                                    thumb_bytes = await entry.sticker_thumb_fn()
                                    if thumb_bytes:
                                        conv_bytes, conv_name, wx_kind = await self._prepare_sticker_bytes(
                                            thumb_bytes,
                                            "image/webp",
                                            sticker_thumb_fn=None,
                                        )
                                        return {
                                            "entry": entry,
                                            "src_thread": src_thread,
                                            "sender": sender or "微信消息",
                                            "ts": item_ts,
                                            "kind": "media",
                                            "text": "",
                                            "media": {"data": conv_bytes, "filename": conv_name, "kind": wx_kind},
                                            "wcdb_item": wcdb_item,
                                        }
                return {
                    "entry": entry,
                    "src_thread": src_thread,
                    "sender": sender or "微信消息",
                    "ts": item_ts,
                    "kind": "text",
                    "text": "[动画表情]",
                    "media": None,
                    "wcdb_item": wcdb_item,
                }

            if wtype == "voice":
                return {
                    "entry": entry,
                    "src_thread": src_thread,
                    "sender": sender or "微信消息",
                    "ts": item_ts,
                    "kind": "voice",
                    "text": render_wcdb_item_text(wcdb_item),
                    "media": None,
                    "wcdb_item": wcdb_item,
                }

        # Fallback: either external Telegram forward OR bridged row whose WCDB body wasn't returned
        clean_text = entry.raw_text
        sender = str(entry.fwd_info.get("author_name") or "").strip()
        if src_thread:
            stripped_who, stripped_body = strip_bot_sender_header(
                clean_text,
                is_group_source=src_thread.endswith("@chatroom"),
            )
            clean_text = stripped_body
            sender = stripped_who or sender or self.core.contact_display_name(src_thread, fallback="微信消息")
        elif not sender:
            uid = entry.fwd_info.get("from_user_id")
            if uid is not None and self.core.store.owner is not None and int(uid) == int(self.core.store.owner):
                sender = "我"
            else:
                sender = "Telegram 转发"

        if entry.tg_media_kind == "location" and entry.tg_location is not None:
            loc_txt = await self.core.format_outgoing_location(entry.tg_location)
            return {
                "entry": entry,
                "src_thread": src_thread,
                "sender": sender,
                "ts": fwd_ts,
                "kind": "text",
                "text": loc_txt,
                "media": None,
                "wcdb_item": None,
            }

        async def _download_entry_or_warn() -> bytes | None:
            if entry.download_fn is None:
                return None
            try:
                return await entry.download_fn()
            except Exception as exc:
                if type(exc).__name__ == "BotApiFileTooBigError":
                    tgt_chat = getattr(entry.msg, "chat_id", None)
                    if tgt_chat:
                        safe_n = escape_html(entry.tg_media_filename or "文件")
                        with contextlib.suppress(Exception):
                            await self.core.bot.send_message(
                                int(tgt_chat),
                                f"⚠️ 无法下载转发文件 <code>{safe_n}</code>：该文件超过 Telegram 官方 Bot API 的 <b>20 MB</b> 下载上限。\n"
                                "• 请拆分为较小文件，或在 <code>config.toml</code> 配置自建 Local Bot API（<code>[telegram].bot_api_base_url</code>）。",
                                reply_to=entry.tg_msg_id if entry.tg_msg_id > 0 else None,
                                parse_mode="html",
                            )
                return None

        if entry.tg_media_kind == "gif" and entry.download_fn is not None:
            raw_gif = await _download_entry_or_warn()
            if raw_gif:
                eff_mime = (entry.tg_media_mime or "video/mp4").split(";", 1)[0].strip().lower()
                conv_g = await _stickers_mod.gif_to_wechat_sticker(
                    raw_gif,
                    eff_mime,
                    cache=getattr(self.core, "sticker_cache", None),
                    ffmpeg_bin=self.core.ffmpeg_bin,
                )
                if not isinstance(conv_g, str):
                    _, g_bytes = conv_g
                    g_mime, g_name = _stickers_mod.wechat_sticker_media_info(g_bytes)
                    g_kind = "image" if g_mime == "image/png" else "sticker"
                    return {
                        "entry": entry,
                        "src_thread": src_thread,
                        "sender": sender,
                        "ts": fwd_ts,
                        "kind": "media",
                        "text": clean_text.strip(),
                        "media": {"data": g_bytes, "filename": g_name, "kind": g_kind},
                        "wcdb_item": None,
                    }
                fb_kind = "file" if eff_mime == "image/gif" else "video"
                fb_name = entry.tg_media_filename or ("animation.gif" if fb_kind == "file" else "video.mp4")
                return {
                    "entry": entry,
                    "src_thread": src_thread,
                    "sender": sender,
                    "ts": fwd_ts,
                    "kind": "media",
                    "text": clean_text.strip(),
                    "media": {"data": raw_gif, "filename": fb_name, "kind": fb_kind},
                    "wcdb_item": None,
                }

        if entry.tg_media_kind in ("photo", "video", "document") and entry.download_fn is not None:
            raw_dl = await _download_entry_or_warn()
            if raw_dl:
                wx_kind, fname = self.core._classify_outgoing_wx_media(
                    entry.tg_media_kind,
                    entry.tg_media_mime,
                    entry.tg_media_filename,
                    raw_dl,
                )
                return {
                    "entry": entry,
                    "src_thread": src_thread,
                    "sender": sender,
                    "ts": fwd_ts,
                    "kind": "media",
                    "text": clean_text.strip(),
                    "media": {"data": raw_dl, "filename": fname, "kind": wx_kind},
                    "wcdb_item": None,
                }

        if entry.tg_media_kind == "sticker" and entry.download_fn is not None:
            raw_stk2 = await _download_entry_or_warn()
            if raw_stk2:
                with contextlib.suppress(Exception):
                    c_bytes, c_name, c_kind = await self._prepare_sticker_bytes(
                        raw_stk2,
                        entry.tg_media_mime,
                        sticker_thumb_fn=entry.sticker_thumb_fn,
                    )
                    return {
                        "entry": entry,
                        "src_thread": src_thread,
                        "sender": sender,
                        "ts": fwd_ts,
                        "kind": "media",
                        "text": clean_text.strip(),
                        "media": {"data": c_bytes, "filename": c_name, "kind": c_kind},
                        "wcdb_item": None,
                    }

        if entry.tg_media_kind == "voice":
            return {
                "entry": entry,
                "src_thread": src_thread,
                "sender": sender,
                "ts": fwd_ts,
                "kind": "voice",
                "text": clean_text.strip() or f"[语音 {int(round(entry.tg_voice_duration or 1))}s]",
                "media": None,
                "wcdb_item": None,
            }

        return {
            "entry": entry,
            "src_thread": src_thread,
            "sender": sender,
            "ts": fwd_ts,
            "kind": "text",
            "text": clean_text,
            "media": None,
            "wcdb_item": None,
        }

    async def _build_batch_title(self, resolved_items: list[dict[str, Any]]) -> str:
        total = len(resolved_items)
        non_empty_threads = {str(r.get("src_thread") or "") for r in resolved_items if str(r.get("src_thread") or "")}
        if len(non_empty_threads) == 1:
            only_tid = next(iter(non_empty_threads))
            if only_tid.endswith("@chatroom"):
                return f"群聊的聊天记录（共 {total} 条）"
            await self.core.refresh_contacts_if_empty()
            peer = self.core.contact_display_name(only_tid, fallback="")
            if not peer or peer == only_tid:
                peer = (
                    (self.core.store.thread_title(only_tid) or "").strip()
                    or (self.core.store.topic_title(only_tid) or "").strip()
                )
            if (not peer or peer == only_tid) and resolved_items:
                peer = next(
                    (
                        str(r.get("sender") or "").strip()
                        for r in resolved_items
                        if str(r.get("sender") or "").strip() not in ("", "我", "微信消息")
                    ),
                    "",
                )
            if peer and peer != only_tid:
                return f"{peer}的聊天记录（共 {total} 条）"
            return f"聊天记录（共 {total} 条）"
        return f"转发的聊天记录（共 {total} 条）"

    @staticmethod
    def _extract_wcdb_msg_ref(resolved: dict[str, Any]) -> dict[str, str] | None:
        wcdb_item = resolved.get("wcdb_item")
        if not isinstance(wcdb_item, dict):
            return None
        uid = str(wcdb_item.get("msg_uid") or "").strip()
        svr = str(wcdb_item.get("svr_id") or "").strip()
        if not uid and not svr:
            return None
        return {"msg_uid": uid, "svr_id": svr}

    async def _send_single_resolved(
        self,
        buf: _ForwardBuffer,
        resolved: dict[str, Any],
    ) -> dict[str, Any] | None:
        entry: ForwardEntry = resolved["entry"]
        dest_tid = buf.thread_id
        tg_chat = buf.tg_chat
        inflight_ev = self.core._begin_inflight_send(dest_tid)
        try:
            res: dict[str, Any] | None = None
            src_thread = str(resolved.get("src_thread") or "").strip()
            wcdb_item = resolved.get("wcdb_item")
            wtype = str(wcdb_item.get("msg_type") or "").strip().lower() if isinstance(wcdb_item, dict) else ""
            msg_ref = self._extract_wcdb_msg_ref(resolved)
            forward_native_fn = getattr(self.core.wechat, "forward_native", None)

            if (
                callable(forward_native_fn)
                and src_thread
                and msg_ref is not None
                and wtype in _NATIVE_SINGLE_RICH_CARD_TYPES
            ):
                try:
                    n_res = await forward_native_fn(
                        src_thread,
                        dest_tid,
                        [msg_ref],
                        mode="single",
                    )
                    if isinstance(n_res, dict) and n_res.get("ok") and n_res.get("native") is True:
                        self.core._record_outgoing_wx_mapping(
                            tg_chat=tg_chat,
                            tg_msg_id=entry.tg_msg_id,
                            side=entry.side,
                            thread_id=dest_tid,
                            msg_uid=str(n_res.get("msg_uid") or ""),
                            svr_id=str(n_res.get("svr_id") or ""),
                            text=str(resolved.get("text") or ""),
                        )
                        return n_res
                except TargetMismatchError:
                    raise
                except WeChatdError as exc:
                    if exc.status_code not in _NATIVE_FWD_FALLBACK_STATUSES:
                        raise
                    log.info(
                        "Native single forward unavailable (%s %s), falling back to clipboard send: %s",
                        exc.status_code,
                        exc.code,
                        exc.message,
                    )

            kind = resolved["kind"]
            if kind == "media" and resolved.get("media") is not None:
                m = resolved["media"]
                cap = self.core._normalize_outgoing_text(str(resolved.get("text") or ""))
                self.core.mark_recent_tg_media_out(dest_tid)
                try:
                    res = await self.core.wechat.send_media(
                        dest_tid,
                        m["kind"],
                        m["data"],
                        filename=m["filename"],
                        caption=cap,
                    )
                finally:
                    self.core.mark_recent_tg_media_out(dest_tid)
            elif kind == "voice" and entry.download_fn is not None:
                raw_v = await entry.download_fn()
                res = await self.core._send_outgoing_voice(
                    dest_tid,
                    raw_v,
                    voice_duration=entry.tg_voice_duration,
                    caption=self.core._normalize_outgoing_text(entry.raw_text),
                )
            else:
                out_txt = self.core._normalize_outgoing_text(str(resolved.get("text") or ""))
                if not out_txt.strip():
                    return None
                res = await self.core.wechat.send_text(dest_tid, out_txt)

            if res:
                self.core._record_outgoing_wx_mapping(
                    tg_chat=tg_chat,
                    tg_msg_id=entry.tg_msg_id,
                    side=entry.side,
                    thread_id=dest_tid,
                    msg_uid=str(res.get("msg_uid") or ""),
                    svr_id=str(res.get("svr_id") or ""),
                    text=str(resolved.get("text") or ""),
                )
            return res
        except TargetMismatchError as exc:
            await self.core.bot.send_message(
                tg_chat,
                f"⛔ 转发已中止（防发错群校验未通过）：<code>{escape_html(exc.message)}</code>",
                reply_to=entry.tg_msg_id,
                parse_mode="html",
            )
            return None
        except (httpx.TimeoutException, TimeoutError):
            await self.core.bot.send_message(
                tg_chat,
                "⏱️ 转发到微信超时（已自动取消排队请求），请确认微信状态后按需重发。",
                reply_to=entry.tg_msg_id,
                parse_mode="html",
            )
            return None
        except WeChatdError as exc:
            await self.core.bot.send_message(
                tg_chat,
                f"❌ 转发到微信失败：<code>{escape_html(exc.message)}</code>",
                reply_to=entry.tg_msg_id,
                parse_mode="html",
            )
            return None
        finally:
            self.core._end_inflight_send(dest_tid, inflight_ev)

    async def _delete_raw_forwarded_msgs(self, tg_chat: int, msg_ids: list[int]) -> None:
        clean_ids = [int(m) for m in msg_ids if int(m) > 0]
        if not clean_ids:
            return
        user_client = getattr(self.core, "user", None)
        if self.core.user_ready and user_client is not None and hasattr(user_client, "delete_messages"):
            try:
                await user_client.delete_messages(tg_chat, clean_ids)
                return
            except Exception as exc:
                log.debug("Could not delete raw forwarded msgs via user client (%s); trying bot", exc)
        bot = getattr(self.core, "bot", None)
        if bot is not None and hasattr(bot, "delete_messages"):
            with contextlib.suppress(Exception):
                await bot.delete_messages(tg_chat, clean_ids)

    async def _repost_merged_forward_card_as_user(
        self,
        *,
        dest_tid: str,
        tg_chat: int,
        tg_topic: int,
        title: str,
        merged_entries: list[dict[str, Any]],
        raw_msg_ids_to_delete: list[int],
        wx_uid: str,
        wx_svr: str,
        native_ch_payload: dict[str, Any] | None = None,
    ) -> Any | None:
        """Replace raw TG forwarded messages with one right-aligned WeChat-style merged chat-history card."""
        if not self.core.config.render_image_cards or not self.core._can_send_as_user(need_file=True):
            return None

        use_native = (
            isinstance(native_ch_payload, dict)
            and isinstance(native_ch_payload.get("items"), list)
            and bool(native_ch_payload.get("items"))
        )
        if use_native and native_ch_payload is not None:
            clean_title = convert_wechat_emojis(str(native_ch_payload.get("title") or title or "聊天记录").strip())
            items = list(native_ch_payload["items"])
            preview_lines = []
            for it in items[:6]:
                if isinstance(it, dict):
                    who = str(it.get("sender") or "").strip()
                    body = convert_wechat_emojis(str(it.get("content") or "").strip())
                    line = f"{who}: {body}" if (who and body) else (body or who)
                    if line:
                        preview_lines.append(line)
            ch_payload = dict(native_ch_payload)
        else:
            clean_title = convert_wechat_emojis(title.lstrip("📋 ").strip() or "聊天记录")
            items = []
            preview_lines = []
            for entry in merged_entries:
                who = str(entry.get("sender") or "转发").strip() or "转发"
                ts = int(entry.get("ts") or 0)
                t_str = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts > 0 else ""
                body = convert_wechat_emojis(str(entry.get("body") or "[消息]").strip() or "[消息]")
                item_obj: dict[str, Any] = {"sender": who, "time": t_str, "content": body}
                if ts > 0:
                    item_obj["timestamp"] = ts
                for extra_k in ("sender_id", "avatar_url", "type", "md5", "from_svr_id"):
                    extra_v = str(entry.get(extra_k) or "").strip()
                    if extra_v:
                        item_obj[extra_k] = extra_v
                items.append(item_obj)
                if len(preview_lines) < 6:
                    preview_lines.append(f"{who}: {body}" if who else body)

            ch_payload = {"title": clean_title, "items": items}
        hist_key = wx_uid or (f"{dest_tid}:{wx_svr}" if wx_svr else f"{dest_tid}:fwd:{int(time.time() * 1000)}")
        hid = self.core.store.history_id(
            hist_key,
            dest_tid,
            wx_svr or None,
            source_json=json.dumps(ch_payload, ensure_ascii=False),
        )
        hist_url = ""
        hist_buttons: list[list[Any]] | None = None
        if self.core.reader.enabled and hid:
            bot_uname = await self.core._get_bot_username()
            hist_url = self.core.reader.build_history_url(hid, bot_username=bot_uname) or ""
            if hist_url:
                hist_buttons = [[Button.url("📜 查看聊天记录", hist_url)]]

        card_png = await asyncio.to_thread(
            render_chat_history_card,
            title=clean_title,
            preview_lines=preview_lines[:6],
            item_count=len(items),
        )
        if card_png is None:
            return None

        reply_to = tg_topic if tg_topic > 0 else None
        sent: Any | None = None
        inline_ok = False
        if hist_buttons:
            inline_ok, inline_msg = await self.core._send_user_inline_card(
                tg_chat,
                card_png=card_png,
                caption_html="",
                buttons=hist_buttons,
                title=clean_title,
                reply_to=reply_to,
                silent=True,
                file_name="chat_history_card.png",
            )
            if inline_ok:
                sent = inline_msg

        if not inline_ok:
            link_html = f'<a href="{escape_html(hist_url)}"><b>📜 查看聊天记录</b></a>' if hist_url else ""
            buf = io.BytesIO(card_png)
            buf.name = "chat_history_card.png"
            try:
                sent = await self.core._send_as_user_guarded(
                    tg_chat,
                    lambda: self.core.user.send_file(
                        tg_chat,
                        buf,
                        caption=link_html or None,
                        parse_mode="html",
                        reply_to=reply_to,
                        silent=True,
                        force_document=False,
                    ),
                    has_media=True,
                    html_text=link_html,
                    url=hist_url,
                )
            except Exception as exc:
                log.debug("Could not send right-aligned merged forward card (%s)", exc)
                return None

        if raw_msg_ids_to_delete:
            await self._delete_raw_forwarded_msgs(tg_chat, raw_msg_ids_to_delete)

        if sent is not None:
            self.core._record_user_card_msg(
                sent,
                tg_chat=tg_chat,
                thread_id=dest_tid,
                msg_uid=wx_uid or None,
                svr_id=wx_svr or None,
                sender_name="我",
                snippet_text=clean_title,
            )
        return sent

    async def _flush_buffer(self, buf: _ForwardBuffer) -> dict[str, Any] | None:
        if not buf.items:
            return None

        ordered = sorted(buf.items, key=lambda it: it.tg_msg_id)
        await self.core._ensure_bot_identity()

        # Pass 1: find `tg_fwd_index` candidates and compute dominant source thread for disambiguation
        cand_lists = [self._lookup_candidates(it) for it in ordered]
        unambig = Counter(cands[0][2] for cands in cand_lists if len(cands) == 1)
        dominant_tid = unambig.most_common(1)[0][0] if unambig else ""

        chosen_cands: list[tuple[int, int, str, str | None, str | None] | None] = []
        for cands in cand_lists:
            chosen = None
            if len(cands) == 1:
                chosen = cands[0]
            elif len(cands) > 1 and dominant_tid:
                filt = [c for c in cands if c[2] == dominant_tid]
                if len(filt) == 1:
                    chosen = filt[0]
            chosen_cands.append(chosen)

        if len(ordered) == 1:
            resolved_list = [await self._resolve_item(ordered[0], chosen_cands[0])]
        else:
            sem = asyncio.Semaphore(4)

            async def _resolve_bounded(
                entry: ForwardEntry,
                chosen: tuple[int, int, str, str | None, str | None] | None,
            ) -> dict[str, Any]:
                async with sem:
                    return await self._resolve_item(entry, chosen)

            resolved_list = list(
                await asyncio.gather(
                    *(
                        _resolve_bounded(entry, chosen)
                        for entry, chosen in zip(ordered, chosen_cands, strict=False)
                    )
                )
            )

        if len(resolved_list) == 1:
            return await self._send_single_resolved(buf, resolved_list[0])

        # Chronological ordering for multi-message forwards (prevents delayed stickers/media from appearing out of order)
        resolved_list.sort(
            key=lambda r: (
                0 if int(r.get("ts") or 0) > 0 else 1,
                int(r.get("ts") or 0),
                r["entry"].tg_msg_id,
            )
        )

        # Multi-message forward (`len >= 2`): prefer native WeChat `Combine and Forward`, fallback to merged text + media
        dest_tid = buf.thread_id
        tg_chat = buf.tg_chat
        first_msg_id = ordered[0].tg_msg_id

        batch_media_items: list[dict[str, Any]] = []
        media_entry_refs: list[ForwardEntry] = []
        merged_entries: list[dict[str, Any]] = []
        has_non_media_text = False
        img_idx = 0
        vid_idx = 0

        self_wxid = str(getattr(getattr(self.core, "moments", None), "self_wxid", "") or "").strip()
        contacts_map = getattr(self.core, "_contacts", None)
        if not isinstance(contacts_map, dict):
            contacts_map = {}

        for r in resolved_list:
            entry_obj: ForwardEntry = r["entry"]
            w_item = r.get("wcdb_item") if isinstance(r.get("wcdb_item"), dict) else None
            r_src_tid = str(r.get("src_thread") or "").strip()
            r_sender_id = str((w_item or {}).get("sender_id") or "").strip()
            if not r_sender_id:
                if (w_item is not None and bool(w_item.get("is_sender"))) or str(r.get("sender") or "") == "我":
                    r_sender_id = self_wxid
                elif r_src_tid and not r_src_tid.endswith(("@chatroom", "@im.chatroom")):
                    r_sender_id = r_src_tid
            r_avatar_url = str((contacts_map.get(r_sender_id) or {}).get("avatar_url") or "").strip() if r_sender_id else ""
            r_from_svr_id = str((w_item or {}).get("svr_id") or "").strip()
            r_item_type = ""
            r_md5 = ""

            if r["kind"] == "media" and r.get("media") is not None:
                m = r["media"]
                batch_media_items.append(m)
                media_entry_refs.append(entry_obj)
                mkind = m["kind"]
                r_item_type = mkind
                if mkind == "image":
                    img_idx += 1
                    anchor = f"[图片 {img_idx}]"
                elif mkind == "video":
                    vid_idx += 1
                    anchor = f"[视频 {vid_idx}]"
                elif mkind == "sticker":
                    anchor = "[动画表情]"
                    r_md5 = (
                        str(((w_item or {}).get("media") or {}).get("md5") or "").strip().lower()
                        or hashlib.md5(m["data"]).hexdigest()
                    )
                else:
                    anchor = f"[文件: {m['filename']}]"
                extra_txt = self.core._normalize_outgoing_text(str(r.get("text") or "").strip())
                if extra_txt:
                    has_non_media_text = True
                    body_txt = f"{anchor} {extra_txt}"
                else:
                    body_txt = anchor
            else:
                if w_item is not None:
                    r_item_type = str(w_item.get("msg_type") or "").strip().lower()
                    if r_item_type == "sticker":
                        r_md5 = str((w_item.get("media") or {}).get("md5") or "").strip().lower()
                raw_t = self.core._normalize_outgoing_text(str(r.get("text") or "").strip())
                if raw_t:
                    has_non_media_text = True
                body_txt = raw_t or "[消息]"

            merged_entries.append(
                {
                    "sender": r["sender"],
                    "sender_id": r_sender_id,
                    "avatar_url": r_avatar_url,
                    "ts": r["ts"],
                    "body": body_txt,
                    "type": r_item_type,
                    "md5": r_md5,
                    "from_svr_id": r_from_svr_id,
                }
            )

        distinct_senders = {str(e["sender"]) for e in merged_entries if e.get("sender")}
        should_send_merged_text = has_non_media_text or not batch_media_items or len(distinct_senders) > 1
        title = await self._build_batch_title(resolved_list)

        # Check native WeChat `Combine and Forward` eligibility (all messages from same WeChat chat & forwardable)
        forward_native_fn = getattr(self.core.wechat, "forward_native", None)
        native_src_thread = ""
        native_refs: list[dict[str, str]] = []
        if callable(forward_native_fn) and 2 <= len(resolved_list) <= _NATIVE_FWD_MAX_COMBINE_ITEMS:
            src_threads = {str(r.get("src_thread") or "").strip() for r in resolved_list}
            if len(src_threads) == 1:
                cand_src = next(iter(src_threads))
                if cand_src:
                    all_ok = True
                    for r in resolved_list:
                        w_item = r.get("wcdb_item")
                        w_type = str(w_item.get("msg_type") or "").strip().lower() if isinstance(w_item, dict) else ""
                        m_ref = self._extract_wcdb_msg_ref(r)
                        if m_ref is None or w_type in _NATIVE_FWD_UNFORWARDABLE_TYPES:
                            all_ok = False
                            break
                        native_refs.append(m_ref)
                    if all_ok and len(native_refs) >= 2:
                        native_src_thread = cand_src

        inflight_ev = self.core._begin_inflight_send(dest_tid)
        last_res: dict[str, Any] | None = None
        try:
            if native_src_thread and callable(forward_native_fn):
                try:
                    n_res = await forward_native_fn(
                        native_src_thread,
                        dest_tid,
                        native_refs,
                        mode="combine",
                    )
                    if isinstance(n_res, dict) and n_res.get("ok") and n_res.get("native") is True:
                        n_svr = str(n_res.get("svr_id") or "")
                        n_uid = str(n_res.get("msg_uid") or "")
                        if n_svr or n_uid:
                            self.core.store.add_sent(dest_tid, n_svr, wx_msg=n_uid or None)
                        for r in resolved_list:
                            e_ref: ForwardEntry = r["entry"]
                            self.core._record_outgoing_wx_mapping(
                                tg_chat=tg_chat,
                                tg_msg_id=e_ref.tg_msg_id,
                                side=e_ref.side,
                                thread_id=dest_tid,
                                msg_uid=n_uid,
                                svr_id=n_svr,
                                text=str(r.get("text") or ""),
                            )
                        live_native_ch: dict[str, Any] | None = None
                        if (n_uid or n_svr) and callable(getattr(self.core.wechat, "get_message_item", None)):
                            with contextlib.suppress(Exception):
                                live_msg = await self.core.wechat.get_message_item(
                                    dest_tid,
                                    msg_uid=n_uid,
                                    svr_id=n_svr,
                                )
                                if isinstance(live_msg, dict) and isinstance(live_msg.get("chat_history"), dict):
                                    if live_msg["chat_history"].get("items"):
                                        live_native_ch = live_msg["chat_history"]
                        await self._repost_merged_forward_card_as_user(
                            dest_tid=dest_tid,
                            tg_chat=tg_chat,
                            tg_topic=buf.tg_topic,
                            title=title,
                            merged_entries=merged_entries,
                            raw_msg_ids_to_delete=[r["entry"].tg_msg_id for r in resolved_list],
                            wx_uid=n_uid,
                            wx_svr=n_svr,
                            native_ch_payload=live_native_ch,
                        )
                        return n_res
                except TargetMismatchError:
                    raise
                except WeChatdError as exc:
                    if exc.status_code not in _NATIVE_FWD_FALLBACK_STATUSES:
                        raise
                    log.info(
                        "Native Combine and Forward unavailable (%s %s), falling back to merged text+media: %s",
                        exc.status_code,
                        exc.code,
                        exc.message,
                    )

            if should_send_merged_text:
                chunks = format_merged_forward_chunks(title, merged_entries)
                first_uid = ""
                first_svr = ""
                for chunk_idx, chunk in enumerate(chunks):
                    t_res = await self.core.wechat.send_text(dest_tid, chunk)
                    last_res = t_res
                    svr = str(t_res.get("svr_id") or "")
                    uid = str(t_res.get("msg_uid") or "")
                    if svr or uid:
                        self.core.store.add_sent(dest_tid, svr, wx_msg=uid or None)
                    if chunk_idx == 0:
                        first_uid = uid
                        first_svr = svr
                        for r in resolved_list:
                            if r["kind"] != "media":
                                e_ref = r["entry"]
                                self.core._record_outgoing_wx_mapping(
                                    tg_chat=tg_chat,
                                    tg_msg_id=e_ref.tg_msg_id,
                                    side=e_ref.side,
                                    thread_id=dest_tid,
                                    msg_uid=uid,
                                    svr_id=svr,
                                    text=str(r.get("text") or ""),
                                )

                raw_delete_ids = (
                    [r["entry"].tg_msg_id for r in resolved_list if r["kind"] != "media"]
                    if batch_media_items
                    else [e.tg_msg_id for e in ordered]
                )
                await self._repost_merged_forward_card_as_user(
                    dest_tid=dest_tid,
                    tg_chat=tg_chat,
                    tg_topic=buf.tg_topic,
                    title=title,
                    merged_entries=merged_entries,
                    raw_msg_ids_to_delete=raw_delete_ids,
                    wx_uid=first_uid,
                    wx_svr=first_svr,
                )

            if batch_media_items:
                # Partition stickers from images/videos/files so WeChat desktop never downgrades mixed clipboard pastes
                media_groups: list[tuple[list[dict[str, Any]], list[ForwardEntry]]] = []
                for m_item, e_ref in zip(batch_media_items, media_entry_refs, strict=False):
                    is_stk = str(m_item.get("kind") or "") == "sticker"
                    if media_groups and (str(media_groups[-1][0][0].get("kind") or "") == "sticker") == is_stk:
                        media_groups[-1][0].append(m_item)
                        media_groups[-1][1].append(e_ref)
                    else:
                        media_groups.append(([m_item], [e_ref]))

                self.core.mark_recent_tg_media_out(dest_tid)
                try:
                    for grp_items, grp_refs in media_groups:
                        m_res = await self.core.wechat.send_media_batch(dest_tid, grp_items)
                        last_res = m_res
                        confirmed = list(m_res.get("items") or [])
                        for e_ref, hit in zip(grp_refs, confirmed, strict=False):
                            self.core._record_outgoing_wx_mapping(
                                tg_chat=tg_chat,
                                tg_msg_id=e_ref.tg_msg_id,
                                side=e_ref.side,
                                thread_id=dest_tid,
                                msg_uid=str(hit.get("msg_uid") or ""),
                                svr_id=str(hit.get("svr_id") or ""),
                            )
                finally:
                    self.core.mark_recent_tg_media_out(dest_tid)
            return last_res
        except TargetMismatchError as exc:
            await self.core.bot.send_message(
                tg_chat,
                f"⛔ 合并转发已中止（防发错群校验未通过）：<code>{escape_html(exc.message)}</code>",
                reply_to=first_msg_id,
                parse_mode="html",
            )
            return None
        except (httpx.TimeoutException, TimeoutError):
            await self.core.bot.send_message(
                tg_chat,
                "⏱️ 合并转发到微信超时（已自动取消排队请求），请确认微信状态后按需重发。",
                reply_to=first_msg_id,
                parse_mode="html",
            )
            return None
        except WeChatdError as exc:
            await self.core.bot.send_message(
                tg_chat,
                f"❌ 合并转发到微信失败：<code>{escape_html(exc.message)}</code>",
                reply_to=first_msg_id,
                parse_mode="html",
            )
            return None
        finally:
            self.core._end_inflight_send(dest_tid, inflight_ev)
