"""Outgoing Telegram media album aggregation, concurrent downloads, and bounded retry cache."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from telethon import Button

from ..client import TargetMismatchError, WeChatdError
from ..formatting import escape_html

log = logging.getLogger(__name__)


@dataclass
class _TgOutAlbumEntry:
    tg_msg_id: int
    side: str
    media_kind: str
    media_bytes: bytes | None = None
    download_fn: Callable[[], Awaitable[bytes]] | None = None
    media_filename: str = ""
    media_mime: str = ""
    text: str = ""
    reply_to_msg_id: int | None = None
    reply_sender_name: str = ""
    reply_text: str = ""


@dataclass
class _TgOutAlbumBuffer:
    grouped_id: str
    thread_id: str
    tg_chat: int
    tg_topic: int
    started_at: float
    items: list[_TgOutAlbumEntry] = field(default_factory=list)
    task: asyncio.Task[Any] | None = None


def album_retry_entry_bytes(rec: dict[str, Any]) -> int:
    """Compute approximate RAM byte size of a cached album retry record for `BoundedLRUCache`."""
    total = len(str(rec.get("caption") or "").encode("utf-8"))
    for item in rec.get("batch_items") or ():
        data = item.get("data") if isinstance(item, dict) else None
        if isinstance(data, (bytes, bytearray, memoryview)):
            total += len(data)
        elif isinstance(data, Path):
            with contextlib.suppress(OSError):
                total += data.stat().st_size
    return total


def _normalize_album_media_kind(raw: object) -> str:
    k = str(raw or "").strip().lower()
    if k in ("photo", "image", "sticker", "animation"):
        return "image"
    if k in ("video",):
        return "video"
    if k in ("file", "document", "audio"):
        return "file"
    return ""


def _has_album_kind_order_mismatch(
    batch_items: list[dict[str, Any]],
    confirmed_hits: list[dict[str, Any]],
) -> bool:
    for item, hit in zip(batch_items, confirmed_hits, strict=False):
        if not isinstance(item, dict) or not isinstance(hit, dict):
            continue
        exp = _normalize_album_media_kind(item.get("kind"))
        got = _normalize_album_media_kind(hit.get("msg_type") or hit.get("type") or hit.get("kind"))
        if exp and got and exp != got:
            return True
    return False


class OutboundAlbumMixin:
    """Outgoing Telegram grouped media album batching & retry callbacks composed into `BridgeCore`."""

    def _register_album_retry(
        self,
        *,
        tg_chat: int,
        tg_topic: int,
        thread_id: str,
        entries: list[_TgOutAlbumEntry],
        batch_items: list[dict[str, Any]],
        caption: str = "",
        quote_prefix: str = "",
        mentions: list[dict[str, str]] | None = None,
    ) -> str:
        tok = secrets.token_urlsafe(8)[:12]
        self._album_retries[tok] = {
            "tg_chat": int(tg_chat),
            "tg_topic": int(tg_topic),
            "thread_id": thread_id,
            "entries": list(entries),
            "batch_items": list(batch_items),
            "caption": caption,
            "quote_prefix": quote_prefix,
            "mentions": list(mentions or []),
        }
        return tok

    async def _enqueue_tg_outgoing_album_item(
        self,
        *,
        grouped_id: str,
        thread_id: str,
        tg_chat: int,
        tg_topic: int,
        entry: _TgOutAlbumEntry,
    ) -> None:
        key = (int(tg_chat), int(tg_topic))
        existing = self._tg_out_albums.get(key)
        if existing is not None and (existing.grouped_id != grouped_id or existing.thread_id != thread_id):
            await self.flush_tg_outgoing_album(tg_chat, tg_topic)
            existing = None

        now = time.monotonic()
        if existing is None:
            buf = _TgOutAlbumBuffer(
                grouped_id=grouped_id,
                thread_id=thread_id,
                tg_chat=int(tg_chat),
                tg_topic=int(tg_topic),
                started_at=now,
            )
            self._tg_out_albums[key] = buf
        else:
            buf = existing

        buf.items.append(entry)
        if buf.task and not buf.task.done():
            buf.task.cancel()
        buf.task = None

        if len(buf.items) >= 10:
            self._spawn_tg_out_album_flush(key, buf)
            return

        debounce = max(0.01, float(self.config.tg_album_window_sec))
        max_wait = max(debounce, float(self.config.tg_album_max_wait_sec))
        remaining = max(0.0, max_wait - (now - buf.started_at))
        delay = min(debounce, remaining)

        async def _delayed(target_buf: _TgOutAlbumBuffer = buf, wait_s: float = delay) -> None:
            try:
                if wait_s > 0:
                    await asyncio.sleep(wait_s)
                if self._tg_out_albums.get(key) is target_buf:
                    self._tg_out_albums.pop(key, None)
                    target_buf.task = None
                    await self._run_tg_out_album_serialized(key, target_buf)
            except asyncio.CancelledError:
                return
            except Exception:
                log.exception("Outgoing Telegram album batch failed for %s -> %s", tg_chat, thread_id)

        buf.task = self._spawn_bg_task(_delayed(), name=f"tg-out-album-{tg_chat}-{tg_topic}")

    def _spawn_tg_out_album_flush(self, key: tuple[int, int], buf: _TgOutAlbumBuffer) -> asyncio.Task[Any]:
        if self._tg_out_albums.get(key) is buf:
            self._tg_out_albums.pop(key, None)
        if buf.task and not buf.task.done():
            buf.task.cancel()
        buf.task = None
        return self._spawn_bg_task(
            self._run_tg_out_album_serialized(key, buf),
            name=f"tg-out-album-flush-{key[0]}-{key[1]}",
        )

    async def flush_tg_outgoing_album(self, tg_chat: int, tg_topic: int = 0) -> None:
        """Flush any buffered or in-flight outgoing Telegram album for `(tg_chat, tg_topic)` to preserve ordering."""
        key = (int(tg_chat), int(tg_topic))
        buf = self._tg_out_albums.pop(key, None)
        if buf is not None:
            if buf.task and not buf.task.done() and buf.task is not asyncio.current_task():
                buf.task.cancel()
            buf.task = None
            await self._run_tg_out_album_serialized(key, buf)
            return
        inflight = self._tg_out_album_inflight.get(key)
        if inflight is not None and not inflight.done() and inflight is not asyncio.current_task():
            with contextlib.suppress(Exception):
                await asyncio.shield(inflight)

    async def _run_tg_out_album_serialized(self, key: tuple[int, int], buf: _TgOutAlbumBuffer) -> None:
        lock = self._tg_out_album_locks.setdefault(key, asyncio.Lock())
        cur = asyncio.current_task()
        if cur is not None:
            self._tg_out_album_inflight[key] = cur
        try:
            async with lock:
                await self._deliver_tg_outgoing_album(buf)
        finally:
            if self._tg_out_album_inflight.get(key) is cur:
                self._tg_out_album_inflight.pop(key, None)
            if not lock.locked() and key not in self._tg_out_albums and key not in self._tg_out_album_inflight:
                if self._tg_out_album_locks.get(key) is lock:
                    self._tg_out_album_locks.pop(key, None)

    async def _deliver_tg_outgoing_album(self, buf: _TgOutAlbumBuffer) -> dict[str, Any] | None:
        entries = sorted(buf.items, key=lambda e: int(e.tg_msg_id))
        if not entries:
            return None

        async def _warn_file_too_big(tg_mid: int, fname: str) -> None:
            safe_name = escape_html(fname or "文件")
            with contextlib.suppress(Exception):
                await self.bot.send_message(
                    buf.tg_chat,
                    f"⚠️ 无法下载相册附件 <code>{safe_name}</code>：该文件超过 Telegram 官方 Bot API 的 <b>20 MB</b> 下载上限，未能发往微信。\n"
                    "• 请拆分为较小文件，或在 <code>config.toml</code> 配置自建 Local Bot API（<code>[telegram].bot_api_base_url</code>）。",
                    reply_to=tg_mid if tg_mid > 0 else (buf.tg_topic if buf.tg_topic > 0 else None),
                    parse_mode="html",
                )

        # Single-item fallback: send through standard single-item media path
        if len(entries) == 1:
            one = entries[0]
            raw_bytes = one.media_bytes
            if raw_bytes is None and one.download_fn is not None:
                try:
                    raw_bytes = await one.download_fn()
                except Exception as exc:
                    if type(exc).__name__ == "BotApiFileTooBigError":
                        await _warn_file_too_big(one.tg_msg_id, one.media_filename)
                        return None
                    raise
            return await self.handle_tg_outgoing(
                tg_chat=buf.tg_chat,
                tg_msg_id=one.tg_msg_id,
                text=one.text,
                tg_topic=buf.tg_topic,
                reply_to_msg_id=one.reply_to_msg_id,
                reply_sender_name=one.reply_sender_name,
                reply_text=one.reply_text,
                media_kind=one.media_kind,
                media_bytes=raw_bytes,
                media_filename=one.media_filename,
                media_mime=one.media_mime,
                side=one.side,
                grouped_id=None,
            )

        sem = asyncio.Semaphore(4)
        too_big_warned = False

        async def _prepare_entry(entry: _TgOutAlbumEntry) -> tuple[_TgOutAlbumEntry, dict[str, Any]] | None:
            nonlocal too_big_warned
            async with sem:
                raw = entry.media_bytes
                if raw is None and entry.download_fn is not None:
                    try:
                        raw = await entry.download_fn()
                    except Exception as exc:
                        if type(exc).__name__ == "BotApiFileTooBigError":
                            if not too_big_warned:
                                too_big_warned = True
                                await _warn_file_too_big(entry.tg_msg_id, entry.media_filename)
                        else:
                            log.warning("Failed downloading TG album item %s: %s", entry.tg_msg_id, exc)
                        return None
                if raw is None:
                    return None
                entry.media_bytes = raw
                wx_kind, fname = await self._classify_outgoing_wx_media_async(
                    entry.media_kind,
                    entry.media_mime,
                    entry.media_filename,
                    raw,
                )
                return entry, {"data": raw, "filename": fname, "kind": wx_kind}

        prepared = await asyncio.gather(*(_prepare_entry(e) for e in entries))
        ready_entries: list[_TgOutAlbumEntry] = []
        batch_items: list[dict[str, Any]] = []
        for item_pair in prepared:
            if item_pair is not None:
                ready_entries.append(item_pair[0])
                batch_items.append(item_pair[1])

        if not batch_items:
            return None

        caption_parts = [self._normalize_outgoing_text(e.text.strip()) for e in ready_entries if e.text.strip()]
        combined_caption = "\n".join(p for p in caption_parts if p)
        quote_prefix = ""
        for e in ready_entries:
            if e.reply_to_msg_id:
                quote_prefix = self._build_reply_quote_prefix(
                    buf.tg_chat,
                    e.reply_to_msg_id,
                    thread_id=buf.thread_id,
                    side=e.side,
                    reply_sender_name=e.reply_sender_name,
                    reply_text=e.reply_text,
                )
                if quote_prefix:
                    break
        mentions = await self._extract_group_mentions(buf.thread_id, combined_caption) if combined_caption else []

        return await self._execute_album_batch_send(
            tg_chat=buf.tg_chat,
            tg_topic=buf.tg_topic,
            thread_id=buf.thread_id,
            entries=ready_entries,
            batch_items=batch_items,
            caption=combined_caption,
            quote_prefix=quote_prefix,
            mentions=mentions,
        )

    async def _execute_album_batch_send(
        self,
        *,
        tg_chat: int,
        tg_topic: int,
        thread_id: str,
        entries: list[_TgOutAlbumEntry],
        batch_items: list[dict[str, Any]],
        caption: str = "",
        quote_prefix: str = "",
        mentions: list[dict[str, str]] | None = None,
    ) -> dict[str, Any] | None:
        import tg_bridge.core as _core_mod

        first_msg_id = entries[0].tg_msg_id
        inflight_ev = self._begin_inflight_send(thread_id)
        self.mark_recent_tg_media_out(thread_id)
        try:
            try:
                res = await self.wechat.send_media_batch(
                    thread_id,
                    batch_items,
                    caption=caption,
                    quote_prefix=quote_prefix,
                    mentions=mentions,
                )
            finally:
                self.mark_recent_tg_media_out(thread_id)
            confirmed = list(res.get("items") or [])
            for entry, hit in zip(entries, confirmed, strict=False):
                self._record_outgoing_wx_mapping(
                    tg_chat=tg_chat,
                    tg_msg_id=entry.tg_msg_id,
                    side=entry.side,
                    thread_id=thread_id,
                    msg_uid=str(hit.get("msg_uid") or ""),
                    svr_id=str(hit.get("svr_id") or ""),
                    text=entry.text,
                )

            cap_res = res.get("caption_result")
            if isinstance(cap_res, dict) and (cap_res.get("svr_id") or cap_res.get("msg_uid")):
                self.store.add_sent(
                    thread_id,
                    str(cap_res.get("svr_id") or ""),
                    wx_msg=str(cap_res.get("msg_uid") or "") or None,
                )

            confirmed_n = len(confirmed)
            total_n = len(entries)
            has_trailing_text = bool(caption.strip() or quote_prefix.strip() or mentions)
            cap_unconfirmed = (
                str(res.get("caption_status") or "") == "unconfirmed"
                or (has_trailing_text and not cap_res and not bool(res.get("partial")) and confirmed_n >= total_n)
            )
            if bool(res.get("partial")) or confirmed_n < total_n:
                rem_entries = entries[confirmed_n:]
                rem_items = batch_items[confirmed_n:]
                rem_count = len(rem_items)
                order_warn = (
                    "\n⚠️ <i>检测到微信端落库类型顺序与发送顺序不一致，点击补发前请先核对微信聊天窗口以免重发或漏发。</i>"
                    if _has_album_kind_order_mismatch(batch_items[:confirmed_n], confirmed)
                    else ""
                )
                tok = self._register_album_retry(
                    tg_chat=tg_chat,
                    tg_topic=tg_topic,
                    thread_id=thread_id,
                    entries=rem_entries,
                    batch_items=rem_items,
                    caption=caption if not cap_res else "",
                    quote_prefix=quote_prefix if not cap_res else "",
                    mentions=mentions if not cap_res else None,
                )
                await self.bot.send_message(
                    tg_chat,
                    f"⚠️ <b>相册批量发送部分完成</b>：成功 {confirmed_n} 项，未确认 {rem_count} 项。{order_warn}",
                    reply_to=rem_entries[0].tg_msg_id if rem_entries else first_msg_id,
                    buttons=[
                        [Button.inline(f"🔄 重试未发送项 ({rem_count})", f"{_core_mod.ALBUM_RETRY_CALLBACK_PREFIX}{tok}")]
                    ],
                    parse_mode="html",
                )
            elif cap_unconfirmed:
                tok = self._register_album_retry(
                    tg_chat=tg_chat,
                    tg_topic=tg_topic,
                    thread_id=thread_id,
                    entries=[],
                    batch_items=[],
                    caption=caption,
                    quote_prefix=quote_prefix,
                    mentions=mentions,
                )
                await self.bot.send_message(
                    tg_chat,
                    f"⚠️ <b>相册媒体已全部发出</b>（共 {confirmed_n} 项），但<b>附带配文未能确认落库</b>，请核对微信窗口或点击仅补发配文。",
                    reply_to=first_msg_id,
                    buttons=[
                        [Button.inline("🔄 仅补发配文", f"{_core_mod.ALBUM_RETRY_CALLBACK_PREFIX}{tok}")]
                    ],
                    parse_mode="html",
                )
            return res
        except TargetMismatchError as exc:
            await self.bot.send_message(
                tg_chat,
                f"⛔ 相册发送已中止（防发错群校验未通过）：<code>{escape_html(exc.message)}</code>",
                reply_to=first_msg_id,
                parse_mode="html",
            )
            return None
        except (httpx.TimeoutException, TimeoutError) as exc:
            log.warning("Timed out sending TG album batch %s -> %s: %s", tg_chat, thread_id, exc)
            rem_count = len(batch_items)
            tok = self._register_album_retry(
                tg_chat=tg_chat,
                tg_topic=tg_topic,
                thread_id=thread_id,
                entries=entries,
                batch_items=batch_items,
                caption=caption,
                quote_prefix=quote_prefix,
                mentions=mentions,
            )
            await self.bot.send_message(
                tg_chat,
                "⏱️ 相册发送到微信超时（已自动取消排队请求），请确认微信状态后按需点击重试。",
                reply_to=first_msg_id,
                buttons=[
                    [Button.inline(f"🔄 重试发送相册 ({rem_count})", f"{_core_mod.ALBUM_RETRY_CALLBACK_PREFIX}{tok}")]
                ],
                parse_mode="html",
            )
            return None
        except WeChatdError as exc:
            rem_count = len(batch_items)
            tok = self._register_album_retry(
                tg_chat=tg_chat,
                tg_topic=tg_topic,
                thread_id=thread_id,
                entries=entries,
                batch_items=batch_items,
                caption=caption,
                quote_prefix=quote_prefix,
                mentions=mentions,
            )
            await self.bot.send_message(
                tg_chat,
                f"❌ 相册发送到微信失败：<code>{escape_html(exc.message)}</code>",
                reply_to=first_msg_id,
                buttons=[
                    [Button.inline(f"🔄 重试发送相册 ({rem_count})", f"{_core_mod.ALBUM_RETRY_CALLBACK_PREFIX}{tok}")]
                ],
                parse_mode="html",
            )
            return None
        finally:
            self._end_inflight_send(thread_id, inflight_ev)

    async def handle_album_retry_callback(
        self,
        callback_data: str | bytes,
        *,
        sender_id: int | None,
        chat_id: int,
        msg_id: int,
    ) -> dict[str, Any]:
        """Handle `[🔄 重试未发送项 (N)]` inline button clicks (`wxmb:<token>`)."""
        import tg_bridge.core as _core_mod

        raw = callback_data.decode("utf-8", errors="ignore") if isinstance(callback_data, bytes) else str(callback_data)
        if not raw.startswith(_core_mod.ALBUM_RETRY_CALLBACK_PREFIX):
            return {"status": "ignored", "toast": ""}

        from ..webapp.auth import is_strict_owner

        if not is_strict_owner(self.store.owner, sender_id):
            return {"status": "forbidden", "toast": "⛔ 无权操作此重试按钮", "alert": True}

        tok = raw[len(_core_mod.ALBUM_RETRY_CALLBACK_PREFIX) :].strip()
        rec = self._album_retries.get(tok)
        if rec is None:
            return {"status": "expired", "toast": "⚠️ 该相册重试缓存已过期，请重新发送", "alert": True}
        if tok in self._album_retry_inflight:
            return {"status": "busy", "toast": "⏳ 正在重试发送中，请稍候…"}

        self._album_retry_inflight.add(tok)
        try:
            entries: list[_TgOutAlbumEntry] = list(rec["entries"])
            batch_items: list[dict[str, Any]] = list(rec["batch_items"])
            thread_id = str(rec["thread_id"])
            tg_chat = int(rec["tg_chat"])
            caption = str(rec.get("caption") or "")
            quote_prefix = str(rec.get("quote_prefix") or "")
            mentions = list(rec.get("mentions") or [])

            inflight_ev = self._begin_inflight_send(thread_id)
            edit_fn = getattr(self.bot, "edit_message", None)
            if not batch_items:
                try:
                    txt_res = await self.wechat.send_text(
                        thread_id,
                        caption,
                        quote_prefix=quote_prefix,
                        mentions=mentions,
                    )
                finally:
                    self._end_inflight_send(thread_id, inflight_ev)
                if isinstance(txt_res, dict) and (txt_res.get("svr_id") or txt_res.get("msg_uid")):
                    self.store.add_sent(
                        thread_id,
                        str(txt_res.get("svr_id") or ""),
                        wx_msg=str(txt_res.get("msg_uid") or "") or None,
                    )
                self._album_retries.pop(tok, None)
                if callable(edit_fn):
                    with contextlib.suppress(Exception):
                        await edit_fn(
                            chat_id,
                            msg_id,
                            "✅ <b>相册附带配文已补发成功</b>",
                            buttons=None,
                            parse_mode="html",
                        )
                return {"status": "retried_ok", "toast": "✅ 配文已补发成功"}

            self.mark_recent_tg_media_out(thread_id)
            try:
                res = await self.wechat.send_media_batch(
                    thread_id,
                    batch_items,
                    caption=caption,
                    quote_prefix=quote_prefix,
                    mentions=mentions,
                )
            finally:
                self.mark_recent_tg_media_out(thread_id)
                self._end_inflight_send(thread_id, inflight_ev)

            confirmed = list(res.get("items") or [])
            for entry, hit in zip(entries, confirmed, strict=False):
                self._record_outgoing_wx_mapping(
                    tg_chat=tg_chat,
                    tg_msg_id=entry.tg_msg_id,
                    side=entry.side,
                    thread_id=thread_id,
                    msg_uid=str(hit.get("msg_uid") or ""),
                    svr_id=str(hit.get("svr_id") or ""),
                    text=entry.text,
                )
            cap_res = res.get("caption_result")
            if isinstance(cap_res, dict) and (cap_res.get("svr_id") or cap_res.get("msg_uid")):
                self.store.add_sent(
                    thread_id,
                    str(cap_res.get("svr_id") or ""),
                    wx_msg=str(cap_res.get("msg_uid") or "") or None,
                )

            confirmed_n = len(confirmed)
            total_n = len(entries)
            has_trailing_text = bool(caption.strip() or quote_prefix.strip() or mentions)
            cap_unconfirmed = (
                str(res.get("caption_status") or "") == "unconfirmed"
                or (has_trailing_text and not cap_res and not bool(res.get("partial")) and confirmed_n >= total_n)
            )
            if not bool(res.get("partial")) and confirmed_n >= total_n and not cap_unconfirmed:
                self._album_retries.pop(tok, None)
                done_text = f"✅ <b>剩余 {confirmed_n} 项相册媒体已补发成功</b>"
                if callable(edit_fn):
                    with contextlib.suppress(Exception):
                        await edit_fn(chat_id, msg_id, done_text, buttons=None, parse_mode="html")
                return {"status": "retried_ok", "toast": "✅ 相册已补发成功"}

            if not bool(res.get("partial")) and confirmed_n >= total_n and cap_unconfirmed:
                rec["entries"] = []
                rec["batch_items"] = []
                self._album_retries[tok] = rec
                if callable(edit_fn):
                    with contextlib.suppress(Exception):
                        await edit_fn(
                            chat_id,
                            msg_id,
                            f"⚠️ <b>剩余 {confirmed_n} 项相册媒体已发出</b>，但<b>附带配文仍未确认落库</b>。",
                            buttons=[
                                [Button.inline("🔄 仅补发配文", f"{_core_mod.ALBUM_RETRY_CALLBACK_PREFIX}{tok}")]
                            ],
                            parse_mode="html",
                        )
                return {"status": "partial_caption", "toast": "⚠️ 媒体已齐，配文待补发"}

            rec["entries"] = entries[confirmed_n:]
            rec["batch_items"] = batch_items[confirmed_n:]
            if cap_res:
                rec["caption"] = ""
                rec["quote_prefix"] = ""
                rec["mentions"] = []
            # Re-insert to update tracked byte size & TTL in BoundedLRUCache
            self._album_retries[tok] = rec
            rem_left = len(rec["batch_items"])
            if callable(edit_fn):
                with contextlib.suppress(Exception):
                    await edit_fn(
                        chat_id,
                        msg_id,
                        f"⚠️ <b>补发部分完成</b>：本次成功 {confirmed_n} 项，仍余 {rem_left} 项未确认。",
                        buttons=[
                            [Button.inline(f"🔄 继续重试 ({rem_left})", f"{_core_mod.ALBUM_RETRY_CALLBACK_PREFIX}{tok}")]
                        ],
                        parse_mode="html",
                    )
            return {"status": "partial", "toast": f"⚠️ 仍余 {rem_left} 项未确认"}
        except (httpx.TimeoutException, TimeoutError):
            return {"status": "error", "toast": "⏱️ 重试发送超时，请稍后再试", "alert": True}
        except WeChatdError as exc:
            return {"status": "error", "toast": f"❌ 重试失败：{exc.message[:40]}", "alert": True}
        finally:
            self._album_retry_inflight.discard(tok)
