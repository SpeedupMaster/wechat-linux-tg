"""Contact & group member caching, Telegram group/topic routing, migration, and `/sync`."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import time
from typing import TYPE_CHECKING, Any

from telethon.errors import ChatNotModifiedError
from telethon.tl import functions, types

from .media import normalize_avatar_jpeg
from .webapp.net import stream_public_http

if TYPE_CHECKING:
    from .core import BridgeCore

log = logging.getLogger(__name__)

# Telegram Forum Topic icon colors
TOPIC_COLOR_DIRECT = 0x6FB9F0
TOPIC_COLOR_GROUP = 0x8EEE98
TOPIC_COLOR_OFFICIAL = 0xCB86DB


class RoutingMixin:
    """Routing, contact lookup, group/topic creation, avatar hashing, and `/sync` for `BridgeCore`."""

    if TYPE_CHECKING:
        self_core: BridgeCore

    def _acquire_route_lock(self, thread_id: str) -> asyncio.Lock:
        lock = self._route_locks.get(thread_id)
        if lock is None:
            lock = asyncio.Lock()
            self._route_locks[thread_id] = lock
        self._route_lock_refs[thread_id] = self._route_lock_refs.get(thread_id, 0) + 1
        return lock

    def _release_route_lock(self, thread_id: str, lock: asyncio.Lock) -> None:
        rem = self._route_lock_refs.get(thread_id, 1) - 1
        if rem <= 0:
            self._route_lock_refs.pop(thread_id, None)
            if self._route_locks.get(thread_id) is lock and not lock.locked():
                self._route_locks.pop(thread_id, None)
        else:
            self._route_lock_refs[thread_id] = rem

    def _route_lock(self, thread_id: str) -> asyncio.Lock:
        lock = self._route_locks.get(thread_id)
        if lock is None:
            lock = asyncio.Lock()
            self._route_locks[thread_id] = lock
        return lock

    # --- contact & member caches ------------------------------------------
    async def refresh_contacts(self) -> list[dict[str, Any]]:
        contacts = await self.wechat.contacts()
        for c in contacts:
            wxid = str(c.get("wxid") or "").strip()
            if wxid:
                self._contacts[wxid] = c
        return contacts

    async def refresh_contacts_if_empty(self) -> None:
        if not self._contacts:
            with contextlib.suppress(Exception):
                await self.refresh_contacts()

    def contact_display_name(self, wx_id: str, fallback: str = "") -> str:
        c = self._contacts.get(wx_id)
        if c:
            name = str(c.get("remark") or c.get("nickname") or c.get("alias") or wx_id).strip()
            if name:
                return name
        return fallback or wx_id

    def format_chat_title(self, wx_id: str, *, is_group: bool = False, fallback: str = "") -> str:
        name = self.contact_display_name(wx_id, fallback=fallback)
        tmpl = (self.config.title_group if is_group else self.config.title_direct) or "{name}"
        if is_group and name.startswith("👥") and tmpl.lstrip().startswith("👥"):
            return name
        rendered = tmpl.replace("{name}", name).strip()
        return rendered or name

    async def get_group_members(self, room_id: str, *, max_age_sec: float = 300.0) -> list[dict[str, Any]]:
        now = time.monotonic()
        cached = self._group_members_cache.get(room_id)
        if cached and (now - cached[0]) < max_age_sec:
            return cached[1]
        try:
            res = await self.wechat.group_members(room_id)
            members = list(res.get("members") or [])
            self._group_members_cache.set(room_id, (now, members), ttl_sec=max(60.0, float(max_age_sec)))
            return members
        except Exception:
            log.debug("Failed to fetch group members for %s", room_id, exc_info=True)
            return cached[1] if cached else []

    # --- routing: oaforum > topics / groups -------------------------------
    @staticmethod
    def is_official_account_thread(thread_id: str, event_data: dict[str, Any] | None = None) -> bool:
        if event_data and event_data.get("is_official_account"):
            return True
        return thread_id.startswith("gh_")

    def handle_chat_migration(self, old_chat_id: int, new_chat_id: int) -> bool:
        """Seamlessly migrate SQLite bindings, msgmap, and caches when a Basic Group upgrades to a Supergroup."""
        old_raw = int(old_chat_id)
        new_raw = int(new_chat_id)
        old_chat = old_raw if old_raw < 0 else -abs(old_raw)
        new_s = str(abs(new_raw))
        if str(new_raw).startswith("-100"):
            new_chat = new_raw
        else:
            new_chat = int(f"-100{new_s}")
        if old_chat == new_chat:
            return False

        self.store.migrate_chat(old_chat, new_chat)
        if self.store.forum_chat == old_chat:
            self.store.forum_chat = new_chat
        if self.store.oa_forum_chat == old_chat:
            self.store.oa_forum_chat = new_chat

        for (cid, mid), val in list(self._msg_snippets.items()):
            if cid == old_chat:
                self._msg_snippets[(new_chat, mid)] = val
                self._msg_snippets.pop((cid, mid), None)

        for (cid, mid), sval in list(self._recent_stickers.items()):
            if cid == old_chat:
                self._recent_stickers[(new_chat, mid)] = sval
                self._recent_stickers.pop((cid, mid), None)

        for (cid, mid), hval in list(self._voice_headers.items()):
            if cid == old_chat:
                self._voice_headers[(new_chat, mid)] = hval
                self._voice_headers.pop((cid, mid), None)

        old_av_hash = self._avatar_hashes.pop(old_chat, None)
        if old_av_hash is not None:
            self._avatar_hashes[new_chat] = old_av_hash

        log.info("Migrated upgraded Telegram group %s -> %s", old_chat, new_chat)
        return True

    def resolve_existing_target(self, thread_id: str, *, is_official_account: bool = False) -> tuple[int, int] | None:
        """Non-creating lookup of existing `(tg_chat, tg_topic)` binding for fallback notices."""
        is_oa = is_official_account or thread_id.startswith("gh_")
        oa_forum = self.store.oa_forum_chat if self.config.oa_forum_enabled else None
        if is_oa and oa_forum:
            existing = self.store.topic_for_thread(thread_id)
            if existing and existing[0] == oa_forum and existing[1] > 0:
                return existing
        if self.mode == "topics":
            existing = self.store.topic_for_thread(thread_id)
            if existing:
                return existing
        chat_id = self.store.chat_for_thread(thread_id)
        if chat_id is not None:
            return chat_id, 0
        existing = self.store.topic_for_thread(thread_id)
        return existing

    async def resolve_target(
        self,
        thread_id: str,
        *,
        is_group: bool = False,
        is_official_account: bool = False,
        fallback_name: str = "",
    ) -> tuple[int, int]:
        """Resolve `(tg_chat, tg_topic)` for a WeChat `thread_id`, creating group/topic as needed.

        Priority:
        1. If `is_official_account` and `oa_forum_enabled` and `oa_forum_chat` is configured -> topic in `oa_forum_chat`
           (EVEN WHEN `mode == "groups"`!).
        2. If `mode == "topics"` -> existing topic/standalone group in `topics`, or create topic in `forum_chat`.
        3. If `mode == "groups"` -> existing chat in `threads`, or create Telegram Basic Group silently via `user`.
        """
        lock = self._acquire_route_lock(thread_id)
        try:
            async with lock:
                is_oa = is_official_account or thread_id.startswith("gh_")
                title = self.format_chat_title(thread_id, is_group=is_group, fallback=fallback_name)

                # 1. Official Account diversion to oa_forum_chat (active in BOTH groups & topics modes when enabled!)
                oa_forum = self.store.oa_forum_chat if self.config.oa_forum_enabled else None
                if is_oa and oa_forum:
                    existing = self.store.topic_for_thread(thread_id)
                    if existing and existing[0] == oa_forum and existing[1] > 0:
                        return existing
                    topic_id = await self._create_forum_topic(oa_forum, title, icon_color=TOPIC_COLOR_OFFICIAL)
                    self.store.link_topic(thread_id, oa_forum, topic_id, title)
                    return oa_forum, topic_id

                # 2. Topics mode
                if self.mode == "topics":
                    existing = self.store.topic_for_thread(thread_id)
                    if existing:
                        return existing
                    forum_chat = self.store.forum_chat
                    if not forum_chat:
                        owner = self.store.owner
                        if owner:
                            return owner, 0
                        raise RuntimeError("topics mode requires /forum to be configured first")
                    color = TOPIC_COLOR_OFFICIAL if is_oa else (TOPIC_COLOR_GROUP if is_group else TOPIC_COLOR_DIRECT)
                    topic_id = await self._create_forum_topic(forum_chat, title, icon_color=color)
                    self.store.link_topic(thread_id, forum_chat, topic_id, title)
                    return forum_chat, topic_id

                # 3. Groups mode
                existing_chat = self.store.chat_for_thread(thread_id)
                if existing_chat is not None:
                    return existing_chat, 0

                chat_id = await self._create_bridge_group(thread_id, title)
                self.store.link(thread_id, chat_id, title)
                return chat_id, 0
        finally:
            self._release_route_lock(thread_id, lock)

    async def _recreate_deleted_topic(
        self,
        thread_id: str,
        *,
        is_group: bool = False,
        is_official_account: bool = False,
        fallback_name: str = "",
    ) -> tuple[int, int]:
        """Unlink a deleted Telegram Forum Topic and create a replacement topic transparently."""
        self.store.unlink_topic(thread_id)
        return await self.resolve_target(
            thread_id,
            is_group=is_group,
            is_official_account=is_official_account,
            fallback_name=fallback_name,
        )

    async def _create_forum_topic(self, forum_chat: int, title: str, *, icon_color: int) -> int:
        clean_title = (title or "WeChat")[:128]
        creator = getattr(self.bot, "create_forum_topic", None)
        if callable(creator):
            res = await creator(forum_chat, title=clean_title, icon_color=icon_color)
            if isinstance(res, int):
                return res
            return int(getattr(res, "id", getattr(res, "top_message", 1)))

        updates = await self.bot(
            functions.channels.CreateForumTopicRequest(
                channel=forum_chat,
                title=clean_title,
                icon_color=icon_color,
            )
        )
        for upd in getattr(updates, "updates", []):
            msg = getattr(upd, "message", None)
            if msg is not None and getattr(msg, "id", None):
                return int(msg.id)
        top_id = getattr(updates, "id", None)
        if top_id:
            return int(top_id)
        raise RuntimeError(f"Could not determine created topic id in forum {forum_chat}")

    async def _ensure_bot_identity(self) -> Any:
        if self._bot_entity is None:
            me = await self.bot.get_me()
            self._bot_entity = me
            self._bot_id = getattr(me, "id", None)
        return self._bot_entity

    async def _get_bot_username(self) -> str:
        with contextlib.suppress(Exception):
            me = await self._ensure_bot_identity()
            return str(getattr(me, "username", "") or "")
        return ""

    @staticmethod
    def _extract_created_chat(result: Any) -> Any:
        chats = getattr(result, "chats", None)
        if not chats:
            inner = getattr(result, "updates", None)
            chats = getattr(inner, "chats", None)
        return chats[0] if chats else None

    async def _create_bridge_group(self, thread_id: str, title: str) -> int:
        if self.user is None:
            raise RuntimeError("groups mode auto-creation requires an authenticated Telethon `user` client")

        async with self._group_create_lock:
            now = time.monotonic()
            wait = self.config.group_create_min_interval_sec - (now - self._last_group_created_at)
            if wait > 0:
                await asyncio.sleep(wait)

            clean_title = (title or thread_id)[:128]
            bot_me = await self._ensure_bot_identity()
            bot_ref = getattr(bot_me, "username", None) or bot_me

            # Support custom test helper OR real Telethon MTProto Basic Group creation
            helper = getattr(self.user, "create_bridge_group", None)
            if callable(helper):
                chat_id = int(await helper(clean_title, bot=bot_ref))
            else:
                bot_input = await self.user.get_input_entity(bot_ref)
                chat_id = 0
                try:
                    # Prefer Basic Group (CreateChatRequest) so we don't consume the 500 supergroup/channel quota!
                    created_basic = await self.user(
                        functions.messages.CreateChatRequest(
                            users=[bot_input],
                            title=clean_title,
                        )
                    )
                    basic_chat = self._extract_created_chat(created_basic)
                    if basic_chat is not None and getattr(basic_chat, "id", None):
                        raw_cid = abs(int(basic_chat.id))
                        chat_id = -raw_cid
                        with contextlib.suppress(Exception):
                            await self.user(
                                functions.messages.EditChatAdminRequest(
                                    chat_id=raw_cid,
                                    user_id=bot_input,
                                    is_admin=True,
                                )
                            )
                except Exception:
                    log.debug("CreateChatRequest failed for %s; falling back to supergroup", thread_id, exc_info=True)

                if chat_id == 0:
                    created = await self.user(
                        functions.channels.CreateChannelRequest(
                            title=clean_title,
                            about=f"WeChat bridge: {thread_id}",
                            megagroup=True,
                        )
                    )
                    channel = self._extract_created_chat(created)
                    chat_id = int(f"-100{channel.id}")
                    await self.user(functions.channels.InviteToChannelRequest(channel=channel, users=[bot_input]))
                    with contextlib.suppress(Exception):
                        await self.user(
                            functions.channels.EditAdminRequest(
                                channel=channel,
                                user_id=bot_input,
                                admin_rights=types.ChatAdminRights(
                                    change_info=True,
                                    post_messages=True,
                                    edit_messages=True,
                                    delete_messages=True,
                                    invite_users=True,
                                    pin_messages=True,
                                    manage_topics=True,
                                ),
                                rank="WeChat Bridge",
                            )
                        )

            self._last_group_created_at = time.monotonic()

        # Best-effort avatar sync from wechatd
        await self._sync_chat_avatar(chat_id, thread_id)
        return chat_id

    async def _fetch_contact_avatar_bytes(
        self,
        wx_id: str,
        fallback_url: str = "",
        *,
        normalize_for_tg: bool = False,
    ) -> bytes | None:
        clean_id = (wx_id or "").strip()
        if clean_id and not self._contacts:
            await self.refresh_contacts_if_empty()

        url = (fallback_url or str((self._contacts.get(clean_id) or {}).get("avatar_url") or "")).strip()
        ffmpeg_bin = getattr(self, "ffmpeg_bin", "ffmpeg")

        def _validate_or_normalize(raw_bytes: bytes) -> bytes:
            if normalize_for_tg:
                return normalize_avatar_jpeg(raw_bytes, ffmpeg_bin=ffmpeg_bin)
            if (len(raw_bytes) >= 4 and raw_bytes[:4] == b"wxgf") or (
                len(raw_bytes) >= 8 and raw_bytes[1:5] == b"wxgf"
            ):
                from .media import MediaConversionError, transcode_wxgf_to_png_or_gif

                wxgf_raw = raw_bytes if raw_bytes[:4] == b"wxgf" else raw_bytes[1:]
                conv = transcode_wxgf_to_png_or_gif(wxgf_raw, ffmpeg_bin=ffmpeg_bin)
                if conv is None:
                    raise MediaConversionError("Failed to transcode WXGF avatar")
                return conv[0]
            import io

            from PIL import Image

            with Image.open(io.BytesIO(raw_bytes)) as img:
                img.verify()
            return raw_bytes

        # 1. Prefer high-resolution `contact.db` `big_head_url` (`640x640`) when available and valid
        if url.startswith(("http://", "https://")):
            got = await stream_public_http(
                url,
                http_client=self._get_http_client(),
                max_bytes=4 * 1024 * 1024,
                timeout=6.0,
                headers={"User-Agent": "Mozilla/5.0 (compatible; WeChatLinuxBridge/0.2)"},
                abort_on_overflow=True,
            )
            if got is not None and got[0]:
                try:
                    return await asyncio.to_thread(_validate_or_normalize, got[0])
                except Exception:
                    log.debug("Avatar URL decode failed for %s (%s); falling back to head_image.db", clean_id, url)

        # 2. Fall back to `GET /v1/avatars/{wx_id}` (`head_image.db` for `filehelper`, group mosaics, offline)
        if clean_id:
            with contextlib.suppress(Exception):
                raw_avatar = await self.wechat.avatar(clean_id)
                if raw_avatar:
                    try:
                        return await asyncio.to_thread(_validate_or_normalize, raw_avatar)
                    except Exception:
                        log.warning("Failed decoding WeChat head_image avatar for %s", clean_id, exc_info=True)
        return None

    def _avatar_hash_key(self, chat_id: int) -> str:
        return f"avatar_sha256:{int(chat_id)}"

    def _get_synced_avatar_hash(self, chat_id: int) -> str:
        cached = self._avatar_hashes.get(int(chat_id))
        if cached is not None:
            return cached
        val = self.store.get(self._avatar_hash_key(chat_id)) or ""
        if val:
            self._avatar_hashes[int(chat_id)] = val
        return val

    def _set_synced_avatar_hash(self, chat_id: int, digest: str) -> None:
        self._avatar_hashes[int(chat_id)] = digest
        self.store.set(self._avatar_hash_key(chat_id), digest)

    async def _sync_chat_avatar_with_reason(
        self,
        chat_id: int,
        wx_id: str,
        *,
        force: bool = False,
    ) -> tuple[bool, str]:
        jpeg_bytes = await self._fetch_contact_avatar_bytes(wx_id, normalize_for_tg=True)
        if not jpeg_bytes:
            return False, "no_avatar"

        digest = hashlib.sha256(jpeg_bytes).hexdigest()
        if not force and self._get_synced_avatar_hash(chat_id) == digest:
            return False, "unchanged"

        client = self.bot if hasattr(self.bot, "set_chat_photo") else (self.user or self.bot)
        helper = getattr(client, "set_chat_photo", None)
        if callable(helper):
            try:
                await helper(chat_id, jpeg_bytes)
                self._set_synced_avatar_hash(chat_id, digest)
                return True, "updated"
            except ChatNotModifiedError:
                self._set_synced_avatar_hash(chat_id, digest)
                return True, "unchanged"
            except Exception as exc:
                log.warning("Failed to update photo for chat %s (%s): %s", chat_id, wx_id, exc)
                return False, f"rpc_error:{exc}"

        try:
            uploaded = await client.upload_file(jpeg_bytes, file_name="avatar.jpg")
            entity = await client.get_input_entity(chat_id)
            if isinstance(entity, types.InputPeerChannel):
                await client(
                    functions.channels.EditPhotoRequest(
                        channel=entity,
                        photo=types.InputChatUploadedPhoto(file=uploaded),
                    )
                )
            else:
                await client(
                    functions.messages.EditChatPhotoRequest(
                        chat_id=abs(int(chat_id)),
                        photo=types.InputChatUploadedPhoto(file=uploaded),
                    )
                )
            self._set_synced_avatar_hash(chat_id, digest)
            return True, "updated"
        except ChatNotModifiedError:
            self._set_synced_avatar_hash(chat_id, digest)
            return True, "unchanged"
        except Exception as exc:
            log.warning("Failed to update photo for chat %s (%s): %s", chat_id, wx_id, exc)
            return False, f"rpc_error:{exc}"

    async def _sync_chat_avatar(self, chat_id: int, wx_id: str, *, force: bool = False) -> bool:
        ok, _reason = await self._sync_chat_avatar_with_reason(chat_id, wx_id, force=force)
        return ok

    async def _edit_chat_title(self, chat_id: int, title: str, *, topic_id: int = 0) -> None:
        clean_title = title[:128]
        if topic_id > 0:
            helper = getattr(self.bot, "edit_forum_topic_title", None)
            if callable(helper):
                await helper(chat_id, topic_id, clean_title)
                return
            await self.bot(
                functions.channels.EditForumTopicRequest(
                    channel=chat_id,
                    topic_id=topic_id,
                    title=clean_title,
                )
            )
            return

        client = self.bot if hasattr(self.bot, "edit_chat_title") else (self.user or self.bot)
        helper = getattr(client, "edit_chat_title", None)
        if callable(helper):
            await helper(chat_id, clean_title)
            return
        entity = await client.get_input_entity(chat_id)
        if isinstance(entity, types.InputPeerChannel):
            await client(functions.channels.EditTitleRequest(channel=entity, title=clean_title))
        else:
            await client(functions.messages.EditChatTitleRequest(chat_id=abs(int(chat_id)), title=clean_title))

    async def sync_bindings(self) -> dict[str, int]:
        """Implement `/sync`: update bound group/topic titles & avatars from latest `/v1/contacts`."""
        contacts = await self.refresh_contacts()
        stats = {"contacts": len(contacts), "titles_updated": 0, "avatars_updated": 0, "errors": 0}

        for wx_thread, tg_chat, old_title, _created in self.store.list_threads():
            contact = self._contacts.get(wx_thread)
            is_group = bool(contact.get("is_group")) if contact else wx_thread.endswith("@chatroom")
            new_title = self.format_chat_title(wx_thread, is_group=is_group, fallback=old_title)
            try:
                if new_title and new_title != old_title:
                    await self._edit_chat_title(tg_chat, new_title)
                    self.store.update_title(wx_thread, new_title)
                    stats["titles_updated"] += 1
                if await self._sync_chat_avatar(tg_chat, wx_thread, force=False):
                    stats["avatars_updated"] += 1
            except Exception:
                stats["errors"] += 1
                log.warning("Sync failed for thread %s (chat %s)", wx_thread, tg_chat, exc_info=True)

        for wx_thread, tg_chat, tg_topic, old_title, _created in self.store.list_all_topics():
            contact = self._contacts.get(wx_thread)
            is_group = bool(contact.get("is_group")) if contact else wx_thread.endswith("@chatroom")
            new_title = self.format_chat_title(wx_thread, is_group=is_group, fallback=old_title)
            try:
                if new_title and new_title != old_title:
                    await self._edit_chat_title(tg_chat, new_title, topic_id=tg_topic)
                    self.store.update_topic_title(wx_thread, new_title)
                    stats["titles_updated"] += 1
                if tg_topic == 0 and await self._sync_chat_avatar(tg_chat, wx_thread, force=False):
                    stats["avatars_updated"] += 1
            except Exception:
                stats["errors"] += 1
                log.warning("Sync failed for topic %s (%s:%s)", wx_thread, tg_chat, tg_topic, exc_info=True)

        return stats

    def resolve_thread_for_tg(self, tg_chat: int, tg_topic: int = 0) -> str | None:
        if tg_topic > 0:
            hit = self.store.thread_for_topic(tg_chat, tg_topic)
            if hit:
                return hit
        # In a forum supergroup (`forum_chat` / `oa_forum_chat`), General topic (0) is NOT bound unless explicitly linked
        hit = self.store.thread_for_topic(tg_chat, 0)
        if hit:
            return hit
        return self.store.thread_for_chat(tg_chat)
