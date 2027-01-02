"""Incoming WeChat media album aggregation, concurrent download, unlanded fallback & cursor durability."""
from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from ..client import WeChatdError
from ..formatting import format_sender_header
from ..media import normalize_image_bytes_and_filename, should_send_image_as_document
from ..utils.tg_helpers import (
    is_topic_deleted_error,
    is_transient_error,
    send_media_with_safe_caption,
)

log = logging.getLogger(__name__)


@dataclass
class _AlbumBuffer:
    thread_id: str
    tg_chat: int
    tg_topic: int
    items: list[dict[str, Any]] = field(default_factory=list)
    ev_ids: list[int] = field(default_factory=list)
    task: asyncio.Task[Any] | None = None


class InboundAlbumMixin:
    """Incoming WeChat image/video album debouncing with durable cursor watermark and unlanded fallback."""

    async def _enqueue_album_item(
        self,
        thread_id: str,
        tg_chat: int,
        tg_topic: int,
        data: dict[str, Any],
        *,
        ev_id: int | None = None,
    ) -> None:
        buf = self._album_buffers.get(thread_id)
        incoming_is_sender = bool(data.get("is_sender"))
        if (
            buf is None
            or buf.tg_chat != tg_chat
            or buf.tg_topic != tg_topic
            or (buf.items and bool(buf.items[0].get("is_sender")) != incoming_is_sender)
        ):
            if buf is not None:
                await self.flush_album(thread_id)
            buf = _AlbumBuffer(thread_id=thread_id, tg_chat=tg_chat, tg_topic=tg_topic)
            self._album_buffers[thread_id] = buf

        buf.items.append(data)
        if isinstance(ev_id, int) and ev_id > 0:
            buf.ev_ids.append(ev_id)
            self._dispatcher.defer_event(ev_id)

        if len(buf.items) >= 10:
            if buf.task and not buf.task.done():
                buf.task.cancel()
            await self.flush_album(thread_id)
            return

        if buf.task and not buf.task.done():
            buf.task.cancel()
        buf.task = self._spawn_bg_task(
            self._delayed_flush_album(thread_id),
            name=f"wx-album-{thread_id[:32]}",
        )

    async def _delayed_flush_album(self, thread_id: str) -> None:
        try:
            await asyncio.sleep(self.config.album_window_sec)
            await self.flush_album(thread_id)
        except asyncio.CancelledError:
            return
        except Exception:
            log.exception("Failed delayed flush of incoming album for %s", thread_id)

    async def _download_album_items_concurrent(
        self,
        items: list[dict[str, Any]],
        *,
        tg_chat: int = 0,
    ) -> tuple[list[tuple[dict[str, Any], io.BytesIO]], list[dict[str, Any]]]:
        """Download album items concurrently (up to 4), auto-fetching unlanded original images and eligible videos first."""
        fetch_fn = getattr(self.wechat, "fetch_media", None)
        if callable(fetch_fn):
            for item in items:
                mtype = str(item.get("msg_type") or "").lower()
                item_tid = str(item.get("thread_id") or "")
                media = item.get("media") if isinstance(item.get("media"), dict) else {}
                decl_sz = int(media.get("declared_size") or media.get("size") or 0)
                if not self._should_auto_fetch_media(
                    mtype,
                    item_tid,
                    is_sender=bool(item.get("is_sender")),
                    declared_size=decl_sz,
                    tg_chat=tg_chat,
                    data=item,
                ):
                    continue
                msg_uid = str(item.get("msg_uid") or "")
                avail = bool(media.get("available", True))
                need_fetch = (not avail) or (
                    mtype == "image" and "is_original" in media and not bool(media.get("is_original"))
                )
                if msg_uid and need_fetch:
                    fetch_timeout = 60.0 if mtype in ("video", "file") else 45.0
                    with contextlib.suppress(Exception):
                        fetch_res = await fetch_fn(
                            msg_uid,
                            thread_id=item_tid,
                            svr_id=str(item.get("svr_id") or ""),
                            timeout=fetch_timeout,
                        )
                        if isinstance(fetch_res, dict) and fetch_res.get("ok", True):
                            if fetch_res.get("msg_uid"):
                                item["msg_uid"] = str(fetch_res["msg_uid"])
                            if fetch_res.get("filename") and isinstance(item.get("media"), dict):
                                item["media"]["filename"] = str(fetch_res["filename"])

        sem = asyncio.Semaphore(4)

        async def _fetch_one(item: dict[str, Any]) -> tuple[dict[str, Any], io.BytesIO | None]:
            msg_uid = str(item.get("msg_uid") or "")
            media = item.get("media") if isinstance(item.get("media"), dict) else {}
            mtype = str(item.get("msg_type") or "").lower()
            async with sem:
                try:
                    raw, dl_mime = await self.wechat.download_media(msg_uid, tier="full")
                except WeChatdError:
                    return item, None
            ext = ".mp4" if mtype == "video" else ".jpg"
            fname = str(media.get("filename") or f"{msg_uid}{ext}")
            if mtype == "image":
                raw, _norm_mime, fname = await asyncio.to_thread(
                    normalize_image_bytes_and_filename,
                    raw,
                    dl_mime,
                    fname,
                    ffmpeg_bin=self.ffmpeg_bin,
                )
            bio = io.BytesIO(raw)
            bio.name = fname
            return item, bio

        results = await asyncio.gather(*(_fetch_one(it) for it in items))
        landed: list[tuple[dict[str, Any], io.BytesIO]] = []
        unlanded: list[dict[str, Any]] = []
        for item, bio in results:
            if bio is not None:
                landed.append((item, bio))
            else:
                unlanded.append(item)
        return landed, unlanded

    async def _deliver_unlanded_album_items(
        self,
        items: list[dict[str, Any]],
        *,
        thread_id: str,
        tg_chat: int,
        tg_topic: int,
    ) -> None:
        reply_to = tg_topic if tg_topic > 0 else None
        for item in items:
            is_sender = bool(item.get("is_sender"))
            mentioned_me = self._is_mentioned_me(item)
            is_muted_thread = self.config.sync_wechat_mute and self._is_thread_muted(thread_id, item)
            send_kw: dict[str, Any] = {"parse_mode": "html"}
            if reply_to:
                send_kw["reply_to"] = reply_to
            if (is_sender or is_muted_thread) and not mentioned_me:
                send_kw["silent"] = True

            mtype = str(item.get("msg_type") or "image").lower()
            fallback_label = "[视频]" if mtype == "video" else ("[图片]" if mtype == "image" else "[文件]")
            # Mark full media unavailable so `_deliver_media_item` goes straight to thumb + `[📥 让微信下载并回传]`
            item_copy = dict(item)
            media_copy = dict(item.get("media") or {}) if isinstance(item.get("media"), dict) else {}
            media_copy["available"] = False
            item_copy["media"] = media_copy

            try:
                await self._deliver_media_item(
                    data=item_copy,
                    thread_id=thread_id,
                    tg_chat=tg_chat,
                    tg_topic=tg_topic,
                    send_kw=send_kw,
                    fallback_label=fallback_label,
                    force_document=(mtype == "file"),
                    quote_mapped=False,
                    mentioned_me=mentioned_me,
                    allow_auto_fetch=False,
                )
            except Exception as exc:
                if is_transient_error(exc):
                    self.store.enqueue_outbox(
                        session_key=thread_id,
                        kind="message.created",
                        payload={"type": "message.created", "data": item},
                        dedupe_key=f"message.created:{thread_id}:{item.get('msg_uid') or item.get('svr_id')}",
                        next_retry_at=time.time() + max(1.0, float(getattr(exc, "seconds", 5.0))),
                        last_error=str(exc),
                        max_items=self.config.outbox_max_items,
                    )
                else:
                    log.exception("Failed delivering unlanded album item %s in %s", item.get("msg_uid"), thread_id)

    async def flush_album(self, thread_id: str) -> None:
        lock = self._album_flush_locks.get(thread_id)
        if lock is None:
            lock = asyncio.Lock()
            self._album_flush_locks[thread_id] = lock
        self._album_flush_refs[thread_id] = self._album_flush_refs.get(thread_id, 0) + 1

        try:
            async with lock:
                await self._flush_album_locked(thread_id)
        finally:
            rem = self._album_flush_refs.get(thread_id, 1) - 1
            if rem <= 0:
                self._album_flush_refs.pop(thread_id, None)
                if self._album_flush_locks.get(thread_id) is lock and not lock.locked():
                    self._album_flush_locks.pop(thread_id, None)
            else:
                self._album_flush_refs[thread_id] = rem

    async def _flush_album_locked(self, thread_id: str) -> None:
        buf = self._album_buffers.pop(thread_id, None)
        if buf is None or not buf.items:
            return
        if buf.task and not buf.task.done() and buf.task is not asyncio.current_task():
            buf.task.cancel()

        ev_ids = list(buf.ev_ids)
        try:
            if len(buf.items) == 1:
                item = buf.items[0]
                reply_to = buf.tg_topic if buf.tg_topic > 0 else None
                try:
                    await self._deliver_single_message(
                        data=item,
                        thread_id=thread_id,
                        tg_chat=buf.tg_chat,
                        tg_topic=buf.tg_topic,
                        reply_to=reply_to,
                        quote_mapped=False,
                    )
                except Exception as exc:
                    if is_transient_error(exc):
                        self.store.enqueue_outbox(
                            session_key=thread_id,
                            kind="message.created",
                            payload={"type": "message.created", "data": item},
                            dedupe_key=f"message.created:{thread_id}:{item.get('msg_uid') or item.get('svr_id')}",
                            next_retry_at=time.time() + max(1.0, float(getattr(exc, "seconds", 5.0))),
                            last_error=str(exc),
                            max_items=self.config.outbox_max_items,
                        )
                    else:
                        raise
                return

            landed, unlanded = await self._download_album_items_concurrent(buf.items, tg_chat=buf.tg_chat)

            if landed:
                valid_items = [it for it, _bio in landed]
                files = [bio for _it, bio in landed]
                first = valid_items[0]
                is_group = bool(first.get("is_group")) or thread_id.endswith("@chatroom")
                is_sender = bool(first.get("is_sender"))
                short_hdr = (
                    format_sender_header(
                        str(first.get("sender_name") or ""),
                        is_group=is_group,
                        is_sender=is_sender,
                    ).rstrip("\n")
                    or None
                )
                caption = short_hdr

                send_kw: dict[str, Any] = {"parse_mode": "html"}
                if buf.tg_topic > 0:
                    send_kw["reply_to"] = buf.tg_topic
                any_mentioned = any(self._is_mentioned_me(it) for it in valid_items)
                is_muted_thread = self.config.sync_wechat_mute and self._is_thread_muted(thread_id, first)
                if (is_sender or is_muted_thread) and not any_mentioned:
                    send_kw["silent"] = True

                target_chat = buf.tg_chat
                doc_pairs: list[tuple[dict[str, Any], io.BytesIO]] = []
                media_pairs: list[tuple[dict[str, Any], io.BytesIO]] = []
                for it, bio in landed:
                    mtype_l = str(it.get("msg_type") or "").lower()
                    if mtype_l == "file" or (
                        mtype_l == "image"
                        and await asyncio.to_thread(should_send_image_as_document, bio.getvalue())
                    ):
                        doc_pairs.append((it, bio))
                    else:
                        media_pairs.append((it, bio))

                sub_batches: list[tuple[list[dict[str, Any]], list[io.BytesIO], bool]] = []
                if media_pairs and doc_pairs:
                    sub_batches.append(([it for it, _ in media_pairs], [b for _, b in media_pairs], False))
                    sub_batches.append(([it for it, _ in doc_pairs], [b for _, b in doc_pairs], True))
                elif doc_pairs:
                    sub_batches.append((valid_items, files, True))
                else:
                    sub_batches.append((valid_items, files, False))

                use_user_for_album = bool(is_sender and self._can_send_as_user(need_file=True))
                for batch_idx, (b_items, b_files, b_force_doc) in enumerate(sub_batches):
                    file_arg: Any = b_files if len(b_files) >= 2 else b_files[0]
                    b_cap = caption if batch_idx == 0 else None
                    b_hdr = short_hdr if batch_idx == 0 else None
                    sent_by_user = False
                    sent_list: Any = None

                    if use_user_for_album:
                        u_reply_to = send_kw.get("reply_to")
                        u_silent = bool(send_kw.get("silent", False))
                        try:
                            sent_list = await self._send_user_media_with_safe_caption(
                                target_chat,
                                file_arg,
                                caption=None,
                                force_document=b_force_doc,
                                reply_to=u_reply_to,
                                silent=u_silent,
                            )
                            sent_by_user = True
                        except Exception as exc:
                            if is_transient_error(exc):
                                for item in b_items + unlanded:
                                    self.store.enqueue_outbox(
                                        session_key=thread_id,
                                        kind="message.created",
                                        payload={"type": "message.created", "data": item},
                                        dedupe_key=f"message.created:{thread_id}:{item.get('msg_uid') or item.get('svr_id')}",
                                        next_retry_at=time.time() + max(1.0, float(getattr(exc, "seconds", 5.0))),
                                        last_error=str(exc),
                                        max_items=self.config.outbox_max_items,
                                    )
                                return
                            if buf.tg_topic > 0 and is_topic_deleted_error(exc):
                                is_oa = self.is_official_account_thread(thread_id, first)
                                fallback_name = str(first.get("sender_name") or "") if not is_group else thread_id
                                target_chat, new_topic = await self._recreate_deleted_topic(
                                    thread_id,
                                    failed_binding=(target_chat, buf.tg_topic),
                                    is_group=is_group,
                                    is_official_account=is_oa,
                                    fallback_name=fallback_name,
                                )
                                for bio in b_files:
                                    bio.seek(0)
                                if new_topic > 0:
                                    send_kw["reply_to"] = new_topic
                                sent_list = await self._send_user_media_with_safe_caption(
                                    target_chat,
                                    file_arg,
                                    caption=None,
                                    force_document=b_force_doc,
                                    reply_to=new_topic if new_topic > 0 else None,
                                    silent=u_silent,
                                )
                                sent_by_user = True
                            else:
                                log.debug("Could not send mobile album via user client (%s); falling back to bot", exc)
                                for bio in b_files:
                                    bio.seek(0)
                                use_user_for_album = False

                    if not sent_by_user:
                        try:
                            sent_list = await send_media_with_safe_caption(
                                self.bot,
                                target_chat,
                                file_arg,
                                caption=b_cap,
                                short_header=b_hdr,
                                force_document=b_force_doc,
                                **send_kw,
                            )
                        except Exception as exc:
                            if is_transient_error(exc):
                                for item in b_items + unlanded:
                                    self.store.enqueue_outbox(
                                        session_key=thread_id,
                                        kind="message.created",
                                        payload={"type": "message.created", "data": item},
                                        dedupe_key=f"message.created:{thread_id}:{item.get('msg_uid') or item.get('svr_id')}",
                                        next_retry_at=time.time() + max(1.0, float(getattr(exc, "seconds", 5.0))),
                                        last_error=str(exc),
                                        max_items=self.config.outbox_max_items,
                                    )
                                return
                            if buf.tg_topic > 0 and is_topic_deleted_error(exc):
                                is_oa = self.is_official_account_thread(thread_id, first)
                                fallback_name = str(first.get("sender_name") or "") if not is_group else thread_id
                                target_chat, new_topic = await self._recreate_deleted_topic(
                                    thread_id,
                                    failed_binding=(target_chat, buf.tg_topic),
                                    is_group=is_group,
                                    is_official_account=is_oa,
                                    fallback_name=fallback_name,
                                )
                                for bio in b_files:
                                    bio.seek(0)
                                if new_topic > 0:
                                    send_kw["reply_to"] = new_topic
                                sent_list = await send_media_with_safe_caption(
                                    self.bot,
                                    target_chat,
                                    file_arg,
                                    caption=b_cap,
                                    short_header=b_hdr,
                                    force_document=b_force_doc,
                                    **send_kw,
                                )
                            else:
                                raise

                    sent_msgs = sent_list if isinstance(sent_list, list) else [sent_list]
                    for msg_obj, item in zip(sent_msgs, b_items, strict=False):
                        item_svr = str(item.get("svr_id") or "")
                        if sent_by_user:
                            self._record_user_card_msg(
                                msg_obj,
                                tg_chat=target_chat,
                                thread_id=thread_id,
                                msg_uid=str(item.get("msg_uid") or ""),
                                svr_id=item_svr,
                                sender_name="我",
                                snippet_text="[媒体]",
                            )
                        else:
                            self._record_tg_msg(
                                msg_obj,
                                tg_chat=target_chat,
                                thread_id=thread_id,
                                msg_uid=str(item.get("msg_uid") or ""),
                                svr_id=item_svr,
                                sender_name=str(item.get("sender_name") or ""),
                                snippet_text="[媒体]",
                            )
                        if bool(item.get("is_sender")) and item_svr:
                            self.store.add_sent(thread_id, item_svr)

            if unlanded:
                await self._deliver_unlanded_album_items(
                    unlanded,
                    thread_id=thread_id,
                    tg_chat=buf.tg_chat,
                    tg_topic=buf.tg_topic,
                )
        finally:
            if ev_ids:
                self._dispatcher.complete_deferred_events(ev_ids)
