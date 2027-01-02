"""Contact & group member caching, Telegram group/topic routing, migration, and `/sync`."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import time
from typing import TYPE_CHECKING, Any

from telethon import utils as tl_utils
from telethon.errors import (
    ChannelPrivateError,
    ChatAdminRequiredError,
    ChatIdInvalidError,
    ChatNotModifiedError,
    ChatWriteForbiddenError,
)
from telethon.tl import functions, types

from .media import normalize_avatar_jpeg, render_group_mosaic_avatar
from .system_avatars import render_builtin_system_avatar
from .utils.tg_helpers import extract_topic_and_reply
from .webapp.net import stream_public_http

if TYPE_CHECKING:
    from .core import BridgeCore

log = logging.getLogger(__name__)

# Telegram Forum Topic icon colors
TOPIC_COLOR_DIRECT = 0x6FB9F0
TOPIC_COLOR_GROUP = 0x8EEE98
TOPIC_COLOR_OFFICIAL = 0xCB86DB

_BOT_ONLY_GROUP_CREATE_HINT = (
    "纯 Bot API 模式下机器人无法自动新建 Telegram 群组："
    "推荐发送 /mode topics 并在话题超级群执行 /mainforum 与 /forum 开启话题分流，"
    "或手动建群将机器人设为管理员后在群内发送 /link 绑定。"
)

UNNAMED_GROUP_MAX_POLL_AGE_SEC = 3600.0


def _is_unnamed_placeholder_title(room_id: str, title: str) -> bool:
    clean_room = (room_id or "").strip()
    return bool(clean_room and clean_room.endswith("@chatroom") and clean_room in (title or ""))


def _unnamed_group_poll_interval(age_sec: float) -> float | None:
    age = max(0.0, float(age_sec))
    if age < 300.0:
        return 15.0
    if age < 1800.0:
        return 60.0
    if age < UNNAMED_GROUP_MAX_POLL_AGE_SEC:
        return 300.0
    return None


def _build_create_forum_topic_request(forum_chat: int, *, title: str, icon_color: int) -> Any:
    """Build Telethon CreateForumTopicRequest compatible with both 1.46+ (`messages.*`) and legacy (`channels.*`)."""
    req_cls = getattr(functions.messages, "CreateForumTopicRequest", None)
    if req_cls is not None:
        return req_cls(peer=forum_chat, title=title, icon_color=icon_color)
    return functions.channels.CreateForumTopicRequest(
        channel=forum_chat,
        title=title,
        icon_color=icon_color,
    )


def _build_edit_forum_topic_request(
    chat_id: int,
    *,
    topic_id: int,
    title: str | None = None,
    closed: bool | None = None,
) -> Any:
    """Build Telethon EditForumTopicRequest compatible with both 1.46+ (`messages.*`) and legacy (`channels.*`)."""
    kw: dict[str, Any] = {"topic_id": topic_id}
    if title is not None:
        kw["title"] = title
    if closed is not None:
        kw["closed"] = closed
    req_cls = getattr(functions.messages, "EditForumTopicRequest", None)
    if req_cls is not None:
        return req_cls(peer=chat_id, **kw)
    return functions.channels.EditForumTopicRequest(
        channel=chat_id,
        **kw,
    )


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
        if self.store.main_forum_chat == old_chat:
            self.store.main_forum_chat = new_chat
        if self.store.oa_forum_chat == old_chat:
            self.store.oa_forum_chat = new_chat

        for (cid, mid), val in list(self._msg_snippets.items()):
            if cid == old_chat:
                self._msg_snippets[(new_chat, mid)] = val
                self._msg_snippets.pop((cid, mid), None)

        if hasattr(self, "_msg_snippets_by_side"):
            for (cid, s, mid), val in list(self._msg_snippets_by_side.items()):
                if cid == old_chat:
                    self._msg_snippets_by_side[(new_chat, s, mid)] = val
                    self._msg_snippets_by_side.pop((cid, s, mid), None)

        if hasattr(self, "_pending_basic_group_mirrors"):
            for key in list(self._pending_basic_group_mirrors):
                if key[0] == old_chat:
                    self._pending_basic_group_mirrors.pop(key, None)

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

        if hasattr(self, "_chat_invite_links"):
            self._chat_invite_links.pop(old_chat, None)

        pending_edit = self._pending_self_title_edits.pop((old_chat, 0), None)
        if pending_edit is not None:
            self._pending_self_title_edits[(new_chat, 0)] = pending_edit

        log.info("Migrated upgraded Telegram group %s -> %s", old_chat, new_chat)
        return True

    async def _try_recover_migrated_basic_group(self, tg_chat: int) -> int | None:
        """Inspect a Basic Group ID for offline migration to a Supergroup (`Chat.migrated_to`) and migrate DB state."""
        cid = int(tg_chat)
        if cid >= 0 or str(cid).startswith("-100"):
            return None
        raw_cid = abs(cid)

        clients: list[Any] = []
        if self.user is not None and getattr(self, "user_ready", True):
            clients.append(self.user)
        if self.bot is not None:
            clients.append(self.bot)

        for client in clients:
            ent: Any = None
            getter = getattr(client, "get_entity", None)
            if callable(getter):
                with contextlib.suppress(Exception):
                    ent = await getter(cid)
            migrated_to = getattr(ent, "migrated_to", None) if ent is not None else None
            if migrated_to is None and callable(client):
                with contextlib.suppress(Exception):
                    res = await client(functions.messages.GetChatsRequest(id=[raw_cid]))
                    chats = getattr(res, "chats", None) or []
                    if chats:
                        migrated_to = getattr(chats[0], "migrated_to", None)
            chan_id = getattr(migrated_to, "channel_id", None) if migrated_to is not None else None
            if chan_id:
                new_chat = int(f"-100{abs(int(chan_id))}")
                self.handle_chat_migration(cid, new_chat)
                return new_chat
        return None

    def _configured_forums(self) -> set[int]:
        oa_forum = self.store.oa_forum_chat if self.config.oa_forum_enabled else None
        return {
            c
            for c in (self.store.forum_chat, self.store.main_forum_chat, oa_forum)
            if c is not None
        }

    def resolve_existing_target(self, thread_id: str, *, is_official_account: bool = False) -> tuple[int, int] | None:
        """Non-creating lookup of existing `(tg_chat, tg_topic)` binding for fallback notices."""
        is_oa = is_official_account or thread_id.startswith("gh_")
        oa_forum = self.store.oa_forum_chat if self.config.oa_forum_enabled else None
        existing = self.store.topic_for_thread(thread_id)
        if self.mode == "topics" and existing is not None:
            if existing[1] == 0:
                return existing
            if existing[1] > 0 and existing[0] not in (self.store.forum_chat, oa_forum):
                return existing
        if is_oa and oa_forum:
            if existing and existing[0] == oa_forum and existing[1] > 0:
                return existing
        if self.mode == "topics":
            if existing:
                return existing
        chat_id = self.store.chat_for_thread(thread_id)
        if chat_id is not None:
            return chat_id, 0
        return existing

    @staticmethod
    def _normalize_tg_invite_link(raw: Any) -> str:
        if not isinstance(raw, str):
            return ""
        cand = raw.strip()
        if cand.startswith("http://t.me/"):
            return "https://" + cand[len("http://") :]
        if cand.startswith("https://t.me/"):
            return cand
        return ""

    async def _chat_invite_link(self, chat_id: int) -> str | None:
        """Fetch and cache the primary `https://t.me/+...` invite link for a private Telegram group."""
        cid = int(chat_id)
        if cid >= 0:
            return None
        cache = getattr(self, "_chat_invite_links", None)
        if cache is not None:
            cached = cache.get(cid)
            if cached:
                return cached

        bot_exporter = getattr(self.bot, "export_chat_invite_link", None) if self.bot is not None else None
        if callable(bot_exporter):
            with contextlib.suppress(Exception):
                bot_link = self._normalize_tg_invite_link(await bot_exporter(cid))
                if bot_link:
                    if cache is not None:
                        cache.set(cid, bot_link, ttl_sec=3600.0)
                    return bot_link

        clients: list[Any] = []
        if self.user is not None and getattr(self, "user_ready", True):
            clients.append(self.user)
        if self.bot is not None and callable(self.bot):
            clients.append(self.bot)
        if not clients:
            return None

        is_super = cid < -1000000000000
        bare_id = tl_utils.resolve_id(cid)[0]
        link = ""
        for client in clients:
            try:
                if is_super:
                    peer = await client.get_input_entity(cid)
                    full = await client(functions.channels.GetFullChannelRequest(channel=peer))
                else:
                    full = await client(functions.messages.GetFullChatRequest(chat_id=bare_id))
                inv = getattr(getattr(full, "full_chat", None), "exported_invite", None)
                if inv is not None and not getattr(inv, "revoked", False):
                    link = self._normalize_tg_invite_link(getattr(inv, "link", None))
            except (
                ChatAdminRequiredError,
                ChatWriteForbiddenError,
                ChatIdInvalidError,
                ChannelPrivateError,
            ):
                continue
            except Exception as exc:
                log.debug("Could not inspect existing invite link for chat %s: %s", cid, exc)

            if not link:
                try:
                    peer = (
                        await client.get_input_entity(cid)
                        if is_super
                        else types.InputPeerChat(chat_id=bare_id)
                    )
                    inv = await client(functions.messages.ExportChatInviteRequest(peer=peer))
                    link = self._normalize_tg_invite_link(getattr(inv, "link", None))
                except (
                    ChatAdminRequiredError,
                    ChatWriteForbiddenError,
                    ChatIdInvalidError,
                    ChannelPrivateError,
                ):
                    continue
                except Exception as exc:
                    log.debug("Could not export invite link for chat %s: %s", cid, exc)

            if link:
                break

        if not link:
            return None
        if cache is not None:
            cache.set(cid, link, ttl_sec=3600.0)
        return link

    async def resolve_chat_jump_url(
        self,
        tg_chat: int,
        tg_topic: int = 0,
        *,
        wx_thread: str = "",
    ) -> str | None:
        """Build a direct Telegram jump URL for both Supergroups/Topics (`t.me/c/...`) and Basic Groups (`t.me/+...`)."""
        from .formatting import format_telegram_jump_url

        cid = int(tg_chat)
        topic = int(tg_topic or 0)
        if cid < -1000000000000:
            latest_fn = getattr(self.store, "latest_tg_msg", None)
            if topic > 0:
                last_msg = latest_fn(cid, wx_thread or None) if callable(latest_fn) else None
                msg_id = last_msg if (last_msg is not None and last_msg > topic) else 0
                return format_telegram_jump_url(cid, topic, msg_id)
            last_msg = latest_fn(cid, wx_thread or None) if callable(latest_fn) else None
            if last_msg is not None and last_msg > 0:
                return format_telegram_jump_url(cid, 0, last_msg)
            if inv := await self._chat_invite_link(cid):
                return inv
            return format_telegram_jump_url(cid, 0, 1)
        if cid < 0:
            return await self._chat_invite_link(cid)
        return None

    async def resolve_target(
        self,
        thread_id: str,
        *,
        is_group: bool = False,
        is_official_account: bool = False,
        fallback_name: str = "",
        allow_owner_fallback: bool = True,
    ) -> tuple[int, int]:
        """Resolve `(tg_chat, tg_topic)` for a WeChat `thread_id`, creating group/topic as needed.

        Priority:
        0. If `mode == "topics"` and an explicit standalone group `(tg_chat, 0)` or curated non-default
           forum topic (`tg_chat not in (forum_chat, oa_forum_chat)`, e.g. `main_forum_chat`) exists -> return it.
        1. If `is_official_account` and `oa_forum_enabled` and `oa_forum_chat` is configured -> topic in `oa_forum_chat`
           (EVEN WHEN `mode == "groups"`!).
        2. If `mode == "topics"` -> existing topic in `topics`, or create topic in `forum_chat` (Archive; falls back
           to `main_forum_chat` when `forum_chat` is unset).
        3. If `mode == "groups"` -> existing chat in `threads`, or create Telegram Basic Group silently via `user`.
        """
        lock = self._acquire_route_lock(thread_id)
        try:
            async with lock:
                is_oa = is_official_account or thread_id.startswith("gh_")
                oa_forum = self.store.oa_forum_chat if self.config.oa_forum_enabled else None
                title = self.format_chat_title(thread_id, is_group=is_group, fallback=fallback_name)
                existing_topic = self.store.topic_for_thread(thread_id)

                # 0. Explicit standalone group or curated non-default forum (Main / custom) in topics mode
                if self.mode == "topics" and existing_topic is not None:
                    if existing_topic[1] == 0:
                        return existing_topic
                    if existing_topic[1] > 0 and existing_topic[0] not in (self.store.forum_chat, oa_forum):
                        return existing_topic

                # 1. Official Account diversion to oa_forum_chat (active in BOTH groups & topics modes when enabled!)
                if is_oa and oa_forum:
                    if existing_topic and existing_topic[0] == oa_forum and existing_topic[1] > 0:
                        return existing_topic
                    topic_id = await self._create_forum_topic(oa_forum, title, icon_color=TOPIC_COLOR_OFFICIAL)
                    self.store.link_topic(thread_id, oa_forum, topic_id, title)
                    return oa_forum, topic_id

                # 2. Topics mode (Archive / default forum fallback)
                if self.mode == "topics":
                    if existing_topic:
                        return existing_topic
                    default_forum = self.store.forum_chat or self.store.main_forum_chat
                    if not default_forum:
                        owner = self.store.owner
                        if allow_owner_fallback and owner:
                            return owner, 0
                        raise RuntimeError(
                            "topics 模式尚未绑定话题总群：请先在开启话题的超级群内将机器人设为管理员并发送 /mainforum 或 /forum。"
                        )
                    color = TOPIC_COLOR_OFFICIAL if is_oa else (TOPIC_COLOR_GROUP if is_group else TOPIC_COLOR_DIRECT)
                    topic_id = await self._create_forum_topic(default_forum, title, icon_color=color)
                    self.store.link_topic(thread_id, default_forum, topic_id, title)
                    if _is_unnamed_placeholder_title(thread_id, title):
                        self._register_pending_unnamed_group(thread_id)
                    return default_forum, topic_id

                # 3. Groups mode
                existing_chat = self.store.chat_for_thread(thread_id)
                if existing_chat is not None:
                    return existing_chat, 0

                if self.config.bot_only and self.user is None:
                    owner = self.store.owner
                    if allow_owner_fallback and owner:
                        await self._maybe_notify_bot_only_groups_fallback(int(owner))
                        return int(owner), 0
                    raise RuntimeError(_BOT_ONLY_GROUP_CREATE_HINT)

                chat_id = await self._create_bridge_group(thread_id, title)
                self.store.link(thread_id, chat_id, title)
                if _is_unnamed_placeholder_title(thread_id, title):
                    self._register_pending_unnamed_group(thread_id)
                return chat_id, 0
        finally:
            self._release_route_lock(thread_id, lock)

    async def _recreate_deleted_topic(
        self,
        thread_id: str,
        *,
        failed_binding: tuple[int, int] | None = None,
        is_group: bool = False,
        is_official_account: bool = False,
        fallback_name: str = "",
    ) -> tuple[int, int]:
        """Recreate a deleted Telegram Forum Topic in its active configured forum under route lock."""
        clean_id = (thread_id or "").strip()
        lock = self._acquire_route_lock(clean_id)
        try:
            async with lock:
                cur = self.store.topic_for_thread(clean_id)
                if (
                    failed_binding is not None
                    and cur is not None
                    and cur != (int(failed_binding[0]), int(failed_binding[1]))
                ):
                    return cur
                is_oa = is_official_account or clean_id.startswith("gh_")
                oa_forum = self.store.oa_forum_chat if self.config.oa_forum_enabled else None
                if (
                    cur is not None
                    and cur[1] > 0
                    and cur[0] in self._configured_forums()
                    and not (is_oa and oa_forum and cur[0] == self.store.forum_chat)
                ):
                    try:
                        title = self.format_chat_title(clean_id, is_group=is_group, fallback=fallback_name)
                        color = (
                            TOPIC_COLOR_OFFICIAL
                            if is_oa
                            else (TOPIC_COLOR_GROUP if is_group else TOPIC_COLOR_DIRECT)
                        )
                        new_tid = await self._create_forum_topic(cur[0], title, icon_color=color)
                        self.store.link_topic(clean_id, cur[0], new_tid, title)
                        self.on_binding_updated(clean_id)
                        if _is_unnamed_placeholder_title(clean_id, title):
                            self._register_pending_unnamed_group(clean_id)
                        return cur[0], new_tid
                    except Exception:
                        log.warning(
                            "In-place topic recreation failed for %s in %s; falling back to default target",
                            clean_id,
                            cur[0],
                            exc_info=True,
                        )
                self.store.unlink_topic(clean_id)
        finally:
            self._release_route_lock(clean_id, lock)

        return await self.resolve_target(
            clean_id,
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
            _build_create_forum_topic_request(
                forum_chat,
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

    async def _close_forum_topic(self, chat_id: int, topic_id: int) -> bool:
        """Best-effort close a Telegram Forum Topic (preserves history while preventing accidental sends)."""
        if int(topic_id) <= 0:
            return False
        helper = getattr(self.bot, "close_forum_topic", None)
        if callable(helper):
            try:
                await helper(int(chat_id), int(topic_id))
                return True
            except Exception as exc:
                log.debug("Failed to close forum topic %s:%s via helper: %s", chat_id, topic_id, exc)
                return False
        if not callable(self.bot):
            return False
        try:
            await self.bot(
                _build_edit_forum_topic_request(
                    int(chat_id),
                    topic_id=int(topic_id),
                    closed=True,
                )
            )
            return True
        except Exception as exc:
            log.debug("Failed to close forum topic %s:%s: %s", chat_id, topic_id, exc)
            return False

    async def promote_thread_to_standalone_group(
        self,
        thread_id: str,
        *,
        is_group: bool = False,
        fallback_name: str = "",
    ) -> dict[str, Any]:
        """In `topics` mode, create a standalone Telegram group and bind `thread_id` to `(tg_chat, 0)`."""
        clean_id = (thread_id or "").strip()
        if not clean_id:
            raise ValueError("thread_id is required")
        lock = self._acquire_route_lock(clean_id)
        try:
            async with lock:
                existing = self.store.topic_for_thread(clean_id)
                forums = self._configured_forums()
                if existing is not None and existing[1] == 0 and existing[0] not in forums:
                    jump = await self.resolve_chat_jump_url(existing[0], 0, wx_thread=clean_id)
                    stored_title = self.store.topic_title(clean_id) or self.format_chat_title(
                        clean_id,
                        is_group=is_group,
                        fallback=fallback_name,
                    )
                    return {
                        "status": "already_group",
                        "tg_chat": existing[0],
                        "tg_topic": 0,
                        "old_topic": None,
                        "title": stored_title,
                        "jump_url": jump,
                    }

                if self.user is None or not self.user_ready:
                    if self.config.bot_only:
                        raise RuntimeError(_BOT_ONLY_GROUP_CREATE_HINT)
                    raise RuntimeError(
                        "自动创建独立群需要已登录 Telegram 个人号（请先私聊发送 /login tg），"
                        "或者你也可以手动新建群组拉入机器人后在群内发送 /link 绑定。"
                    )

                old_topic = existing if (existing is not None and existing[1] > 0) else None
                title = self.format_chat_title(clean_id, is_group=is_group, fallback=fallback_name)
                chat_id = await self._create_bridge_group(clean_id, title)
                self.store.link_topic_group(clean_id, chat_id, title)
                self.on_binding_updated(clean_id)
                if _is_unnamed_placeholder_title(clean_id, title):
                    self._register_pending_unnamed_group(clean_id)
                jump = await self.resolve_chat_jump_url(chat_id, 0, wx_thread=clean_id)
                return {
                    "status": "promoted",
                    "tg_chat": chat_id,
                    "tg_topic": 0,
                    "old_topic": old_topic,
                    "title": title,
                    "jump_url": jump,
                }
        finally:
            self._release_route_lock(clean_id, lock)

    async def move_thread_to_forum_topic(
        self,
        thread_id: str,
        *,
        target_forum: int,
        is_group: bool = False,
        is_official_account: bool = False,
        fallback_name: str = "",
        force_recreate: bool = False,
    ) -> dict[str, Any]:
        """Create or reuse a forum topic for `thread_id` in `target_forum` under per-thread route lock."""
        clean_id = (thread_id or "").strip()
        if not clean_id:
            raise ValueError("thread_id is required")
        dest_forum = int(target_forum)
        if dest_forum >= 0:
            raise ValueError("target_forum must be a negative supergroup ID")
        lock = self._acquire_route_lock(clean_id)
        try:
            async with lock:
                is_oa = is_official_account or clean_id.startswith("gh_")
                existing = self.store.topic_for_thread(clean_id)
                if (
                    not force_recreate
                    and existing is not None
                    and existing[0] == dest_forum
                    and existing[1] > 0
                ):
                    jump = await self.resolve_chat_jump_url(existing[0], existing[1], wx_thread=clean_id)
                    stored_title = self.store.topic_title(clean_id) or self.format_chat_title(
                        clean_id,
                        is_group=is_group,
                        fallback=fallback_name,
                    )
                    return {
                        "status": "already_in_forum",
                        "tg_chat": existing[0],
                        "tg_topic": existing[1],
                        "old_binding": None,
                        "title": stored_title,
                        "jump_url": jump,
                    }

                old_binding = existing
                title = self.format_chat_title(clean_id, is_group=is_group, fallback=fallback_name)
                color = TOPIC_COLOR_OFFICIAL if is_oa else (TOPIC_COLOR_GROUP if is_group else TOPIC_COLOR_DIRECT)
                new_tid = await self._create_forum_topic(dest_forum, title, icon_color=color)
                self.store.link_topic(clean_id, dest_forum, new_tid, title)
                self.on_binding_updated(clean_id)
                if _is_unnamed_placeholder_title(clean_id, title):
                    self._register_pending_unnamed_group(clean_id)
                jump = await self.resolve_chat_jump_url(dest_forum, new_tid, wx_thread=clean_id)
                return {
                    "status": "moved",
                    "tg_chat": dest_forum,
                    "tg_topic": new_tid,
                    "old_binding": old_binding,
                    "title": title,
                    "jump_url": jump,
                }
        finally:
            self._release_route_lock(clean_id, lock)

    async def demote_thread_to_topic(
        self,
        thread_id: str,
        *,
        is_group: bool = False,
        is_official_account: bool = False,
        fallback_name: str = "",
    ) -> dict[str, Any]:
        """In `topics` mode, move `thread_id` (e.g. from a standalone group) back into its default/OA forum topic."""
        clean_id = (thread_id or "").strip()
        if not clean_id:
            raise ValueError("thread_id is required")
        is_oa = is_official_account or clean_id.startswith("gh_")
        oa_forum = self.store.oa_forum_chat if self.config.oa_forum_enabled else None
        target_forum = oa_forum if (is_oa and oa_forum) else (self.store.forum_chat or self.store.main_forum_chat)
        if not target_forum:
            raise RuntimeError("尚未配置默认话题总群，请先在目标话题超级群执行 /forum 或 /mainforum。")
        res = await self.move_thread_to_forum_topic(
            clean_id,
            target_forum=target_forum,
            is_group=is_group,
            is_official_account=is_official_account,
            fallback_name=fallback_name,
        )
        mapped_status = "already_topic" if res["status"] == "already_in_forum" else "demoted"
        return {**res, "status": mapped_status}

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

    async def _maybe_notify_bot_only_groups_fallback(self, owner_id: int) -> None:
        now_m = time.monotonic()
        last_ts = float(getattr(self, "_last_bot_only_groups_hint_ts", 0.0) or 0.0)
        if last_ts > 0.0 and (now_m - last_ts) < 3600.0:
            return
        self._last_bot_only_groups_hint_ts = now_m
        with contextlib.suppress(Exception):
            await self.bot.send_message(
                int(owner_id),
                "💡 当前为<b>纯 HTTP Bot API + groups 模式</b>，机器人无法自动新建群组，未绑定会话的新消息已临时投递至本私聊。\n"
                "• 推荐发送 <code>/mode topics</code> 并在话题超级群执行 <code>/mainforum</code> / <code>/forum</code> 开启自动话题分流；\n"
                "• 或手动新建群组将机器人设为管理员后在群内发送 <code>/link</code> 绑定。",
                parse_mode="html",
                silent=True,
            )

    async def _create_bridge_group(self, thread_id: str, title: str) -> int:
        if self.user is None:
            if self.config.bot_only:
                raise RuntimeError(_BOT_ONLY_GROUP_CREATE_HINT)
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
                    missing_basic = list(getattr(created_basic, "missing_invitees", None) or [])
                    if basic_chat is not None and getattr(basic_chat, "id", None):
                        raw_cid = abs(int(basic_chat.id))
                        if missing_basic:
                            log.warning(
                                "CreateChatRequest for %s left bot in missing_invitees (chat -%s); "
                                "deleting unusable basic group and falling back to supergroup",
                                thread_id,
                                raw_cid,
                            )
                            with contextlib.suppress(Exception):
                                await self.user(functions.messages.DeleteChatRequest(chat_id=raw_cid))
                        else:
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
                    invited = await self.user(functions.channels.InviteToChannelRequest(channel=channel, users=[bot_input]))
                    missing_channel = list(getattr(invited, "missing_invitees", None) or [])
                    if missing_channel:
                        with contextlib.suppress(Exception):
                            await self.user(functions.channels.DeleteChannelRequest(channel=channel))
                        raise RuntimeError(
                            f"Failed to invite bridge bot into Telegram group for {thread_id} "
                            f"(missing_invitees={len(missing_channel)}); check BotFather /setjoingroups."
                        )
                    chat_id = int(f"-100{channel.id}")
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

    async def _synthesize_group_avatar_bytes(
        self,
        room_id: str,
        *,
        size: int = 256,
    ) -> bytes | None:
        members = await self.get_group_members(room_id)
        if not members:
            return None

        candidates: list[tuple[str, str]] = []
        seen: set[str] = set()
        for m in members:
            if not isinstance(m, dict):
                continue
            m_wxid = str(m.get("wxid") or m.get("username") or "").strip()
            if not m_wxid or m_wxid in seen or m_wxid.endswith(("@chatroom", "@im.chatroom")):
                continue
            seen.add(m_wxid)
            m_url = str(m.get("avatar_url") or (self._contacts.get(m_wxid) or {}).get("avatar_url") or "").strip()
            candidates.append((m_wxid, m_url))
            if len(candidates) >= 15:
                break
        if not candidates:
            return None

        sem = asyncio.Semaphore(4)

        async def _fetch_member(m_wxid: str, m_url: str) -> bytes | None:
            async with sem:
                with contextlib.suppress(Exception):
                    local_raw = await self.wechat.avatar(m_wxid)
                    if local_raw:
                        return local_raw
                return await self._fetch_contact_avatar_bytes(
                    m_wxid,
                    fallback_url=m_url,
                    normalize_for_tg=False,
                    _allow_group_mosaic=False,
                )

        collected: list[bytes] = []
        first_results = await asyncio.gather(
            *(_fetch_member(w, u) for w, u in candidates[:9]),
            return_exceptions=True,
        )
        for item in first_results:
            if isinstance(item, bytes) and item:
                collected.append(item)
        if len(collected) < 9 and len(candidates) > 9:
            extra_results = await asyncio.gather(
                *(_fetch_member(w, u) for w, u in candidates[9:15]),
                return_exceptions=True,
            )
            for item in extra_results:
                if isinstance(item, bytes) and item:
                    collected.append(item)
                    if len(collected) >= 9:
                        break
        if not collected:
            return None

        ffmpeg_bin = getattr(self, "ffmpeg_bin", "ffmpeg")
        return await asyncio.to_thread(
            render_group_mosaic_avatar,
            collected[:9],
            size=size,
            ffmpeg_bin=ffmpeg_bin,
        )

    async def _fetch_contact_avatar_bytes(
        self,
        wx_id: str,
        fallback_url: str = "",
        *,
        normalize_for_tg: bool = False,
        _allow_group_mosaic: bool = True,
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

            # 3. For uncached groups (`@chatroom` / `@im.chatroom`), synthesize a 1..9 tile mosaic from member avatars
            if _allow_group_mosaic and clean_id.endswith(("@chatroom", "@im.chatroom")):
                with contextlib.suppress(Exception):
                    mosaic_raw = await self._synthesize_group_avatar_bytes(
                        clean_id,
                        size=512 if normalize_for_tg else 256,
                    )
                    if mosaic_raw:
                        try:
                            return await asyncio.to_thread(_validate_or_normalize, mosaic_raw)
                        except Exception:
                            log.warning("Failed normalizing synthesized group avatar for %s", clean_id, exc_info=True)

            # 4. Fall back to builtin system session icons (e.g. `notifymessage` / Service Notifications,
            #    whose orange megaphone icon is client-bundled rather than stored in contact.db/head_image.db)
            builtin_raw = await asyncio.to_thread(render_builtin_system_avatar, clean_id)
            if builtin_raw:
                try:
                    return await asyncio.to_thread(_validate_or_normalize, builtin_raw)
                except Exception:
                    log.warning("Failed normalizing builtin system avatar for %s", clean_id, exc_info=True)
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

    def _record_pending_self_title_edit(self, chat_id: int, topic_id: int, clean_title: str) -> None:
        now_m = time.monotonic()
        for key in list(self._pending_self_title_edits):
            title_map = self._pending_self_title_edits[key]
            for t_str, exp in list(title_map.items()):
                if exp <= now_m:
                    title_map.pop(t_str, None)
            if not title_map:
                self._pending_self_title_edits.pop(key, None)
        self._pending_self_title_edits.setdefault((int(chat_id), int(topic_id)), {})[clean_title] = now_m + 15.0

    async def _edit_chat_title(self, chat_id: int, title: str, *, topic_id: int = 0) -> None:
        clean_title = title[:128]
        self._record_pending_self_title_edit(chat_id, topic_id, clean_title)
        if topic_id > 0:
            helper = getattr(self.bot, "edit_forum_topic_title", None)
            if callable(helper):
                await helper(chat_id, topic_id, clean_title)
                return
            await self.bot(
                _build_edit_forum_topic_request(
                    chat_id,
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

    def note_telegram_title_edited(self, chat_id: int, new_title: str, *, topic_id: int = 0) -> bool:
        """Mark binding `title_custom=True` when a user manually renames a TG group or forum topic."""
        clean_new = (new_title or "").strip()[:128]
        if not clean_new:
            return False
        key = (int(chat_id), int(topic_id))
        pending_map = self._pending_self_title_edits.get(key)
        if pending_map is not None and pending_map.get(clean_new, 0.0) > time.monotonic():
            return False

        if topic_id > 0 or self.store.thread_for_topic(chat_id, 0) is not None:
            wx_thread = self.store.thread_for_topic(chat_id, topic_id)
            if wx_thread:
                stored = (self.store.topic_title(wx_thread) or "").strip()[:128]
                if clean_new == stored:
                    return False
                self.store.set_topic_title_custom(wx_thread, True)
                self._discard_pending_unnamed_group(wx_thread)
                return True

        wx_thread = self.store.thread_for_chat(chat_id)
        if wx_thread:
            stored = (self.store.thread_title(wx_thread) or "").strip()[:128]
            if clean_new == stored:
                return False
            self.store.set_thread_title_custom(wx_thread, True)
            self._discard_pending_unnamed_group(wx_thread)
            return True
        return False

    def handle_telethon_raw_service_update(self, upd: Any) -> bool:
        """Process raw Telethon `MessageService` updates (migrations & manual group/topic title edits)."""
        msg = getattr(upd, "message", None)
        if not isinstance(msg, types.MessageService):
            return False
        action = getattr(msg, "action", None)
        peer = getattr(msg, "peer_id", None)
        if action is None or peer is None:
            return False
        try:
            chat_id = int(tl_utils.get_peer_id(peer))
        except Exception:
            return False

        if isinstance(action, types.MessageActionChatMigrateTo) and getattr(action, "channel_id", None):
            self.handle_chat_migration(chat_id, int(f"-100{action.channel_id}"))
            return True
        if isinstance(action, types.MessageActionChannelMigrateFrom) and getattr(action, "chat_id", None):
            self.handle_chat_migration(-abs(int(action.chat_id)), chat_id)
            return True
        if isinstance(action, types.MessageActionChatEditTitle):
            edited_title = str(getattr(action, "title", "") or "").strip()
            if edited_title:
                self.note_telegram_title_edited(chat_id, edited_title, topic_id=0)
            return True
        if isinstance(action, types.MessageActionTopicEdit):
            edited_title = getattr(action, "title", None)
            if isinstance(edited_title, str) and edited_title.strip():
                t_id, reply_id = extract_topic_and_reply(msg)
                if t_id == 0 and reply_id and self.store.thread_for_topic(chat_id, int(reply_id)) is not None:
                    t_id = int(reply_id)
                if t_id == 0:
                    msg_id = int(getattr(msg, "id", 0) or 0)
                    if msg_id > 0 and self.store.thread_for_topic(chat_id, msg_id) is not None:
                        t_id = msg_id
                if t_id > 0:
                    self.note_telegram_title_edited(chat_id, edited_title.strip(), topic_id=t_id)
            return True
        return False

    async def _check_offline_group_manual_rename(self, chat_id: int, stored_title: str) -> bool:
        clean_stored = (stored_title or "").strip()[:128]
        if not clean_stored:
            return False
        for client in (self.bot, self.user):
            getter = getattr(client, "get_entity", None)
            if not callable(getter):
                continue
            with contextlib.suppress(Exception):
                ent = await getter(chat_id)
                live_title = getattr(ent, "title", None)
                if isinstance(live_title, str) and live_title.strip():
                    return live_title.strip()[:128] != clean_stored
        return False

    def _has_meaningful_contact_name(self, wx_id: str, contact: dict[str, Any] | None) -> bool:
        if not isinstance(contact, dict):
            return False
        is_group = bool(contact.get("is_group")) or wx_id.endswith("@chatroom")
        if is_group:
            eff = str(contact.get("remark") or contact.get("nickname") or "").strip()
        else:
            eff = str(contact.get("remark") or contact.get("nickname") or contact.get("alias") or "").strip()
        return bool(eff and eff != wx_id)

    async def _maybe_auto_sync_contact_title(self, wx_id: str) -> bool:
        """Scheme B: sync latest WeChat remark/name to bound TG group/topic unless manually renamed."""
        clean_id = (wx_id or "").strip()
        if not clean_id or self.is_skipped_thread(clean_id):
            return False
        contact = self._contacts.get(clean_id)
        if not self._has_meaningful_contact_name(clean_id, contact):
            return False

        is_group = bool(contact.get("is_group")) if isinstance(contact, dict) else clean_id.endswith("@chatroom")
        lock = self._acquire_route_lock(clean_id)
        try:
            async with lock:
                chat_id = self.store.chat_for_thread(clean_id)
                topic_hit = self.store.topic_for_thread(clean_id)
                if chat_id is None and topic_hit is None:
                    self._discard_pending_unnamed_group(clean_id)
                    return False

                new_title = self.format_chat_title(clean_id, is_group=is_group)[:128]
                changed = False

                if chat_id is not None and not self.store.is_thread_title_custom(clean_id):
                    old_title = (self.store.thread_title(clean_id) or "")[:128]
                    if new_title and new_title != old_title:
                        if await self._check_offline_group_manual_rename(chat_id, old_title):
                            self.store.set_thread_title_custom(clean_id, True)
                        else:
                            await self._edit_chat_title(chat_id, new_title)
                            self.store.update_title(clean_id, new_title)
                            changed = True

                if topic_hit is not None and not self.store.is_topic_title_custom(clean_id):
                    t_chat, t_topic = topic_hit
                    old_t_title = (self.store.topic_title(clean_id) or "")[:128]
                    if new_title and new_title != old_t_title:
                        if t_topic == 0 and await self._check_offline_group_manual_rename(t_chat, old_t_title):
                            self.store.set_topic_title_custom(clean_id, True)
                        else:
                            await self._edit_chat_title(t_chat, new_title, topic_id=t_topic)
                            self.store.update_topic_title(clean_id, new_title)
                            changed = True

                self._discard_pending_unnamed_group(clean_id)
                return changed
        finally:
            self._release_route_lock(clean_id, lock)

    def _register_pending_unnamed_group(
        self,
        room_id: str,
        *,
        created_at: float | None = None,
        now: float | None = None,
    ) -> None:
        clean_room = (room_id or "").strip()
        if not clean_room.endswith("@chatroom") or self.is_skipped_thread(clean_room):
            return
        now_ts = float(time.time()) if now is None else float(now)
        created_ts = float(created_at) if created_at is not None else now_ts
        age = max(0.0, now_ts - created_ts)
        interval = _unnamed_group_poll_interval(age)
        if interval is None:
            self._pending_unnamed_groups.pop(clean_room, None)
            return
        first_due = max(now_ts, created_ts + interval) if age < interval else (now_ts + min(15.0, interval))
        self._pending_unnamed_groups[clean_room] = {
            "created_at": created_ts,
            "next_check_at": first_due,
            "fail_attempts": 0,
        }

    def _discard_pending_unnamed_group(self, room_id: str) -> None:
        self._pending_unnamed_groups.pop((room_id or "").strip(), None)

    def _is_still_pending_unnamed_binding(self, room_id: str) -> tuple[bool, int | None]:
        chat_id = self.store.chat_for_thread(room_id)
        if chat_id is not None and not self.store.is_thread_title_custom(room_id):
            t_title = self.store.thread_title(room_id) or ""
            if _is_unnamed_placeholder_title(room_id, t_title):
                return True, self.store.thread_created_at(room_id)
        topic_hit = self.store.topic_for_thread(room_id)
        if topic_hit is not None and not self.store.is_topic_title_custom(room_id):
            tp_title = self.store.topic_title(room_id) or ""
            if _is_unnamed_placeholder_title(room_id, tp_title):
                return True, self.store.topic_created_at(room_id)
        return False, None

    def on_binding_updated(self, wx_thread: str, *, now: float | None = None) -> None:
        clean_id = (wx_thread or "").strip()
        if not clean_id.endswith("@chatroom"):
            self._discard_pending_unnamed_group(clean_id)
            return
        still_pending, created_at = self._is_still_pending_unnamed_binding(clean_id)
        if still_pending:
            self._register_pending_unnamed_group(
                clean_id,
                created_at=float(created_at) if created_at is not None else None,
                now=now,
            )
        else:
            self._discard_pending_unnamed_group(clean_id)

    def _restore_pending_unnamed_groups(self, *, now: float | None = None) -> None:
        now_ts = float(time.time()) if now is None else float(now)
        for wx_thread, _tg_chat, title, created_at in self.store.list_threads():
            if (
                wx_thread.endswith("@chatroom")
                and not self.store.is_thread_title_custom(wx_thread)
                and _is_unnamed_placeholder_title(wx_thread, title)
                and (now_ts - float(created_at)) < UNNAMED_GROUP_MAX_POLL_AGE_SEC
            ):
                self._register_pending_unnamed_group(wx_thread, created_at=float(created_at), now=now_ts)

        for wx_thread, _tg_chat, _tg_topic, title, created_at in self.store.list_all_topics():
            if (
                wx_thread.endswith("@chatroom")
                and wx_thread not in self._pending_unnamed_groups
                and not self.store.is_topic_title_custom(wx_thread)
                and _is_unnamed_placeholder_title(wx_thread, title)
                and (now_ts - float(created_at)) < UNNAMED_GROUP_MAX_POLL_AGE_SEC
            ):
                self._register_pending_unnamed_group(wx_thread, created_at=float(created_at), now=now_ts)

    async def poll_pending_unnamed_groups_once(self, *, now: float | None = None) -> int:
        ts = float(time.time()) if now is None else float(now)
        for rid, st in list(self._pending_unnamed_groups.items()):
            still_pending, _ = self._is_still_pending_unnamed_binding(rid)
            if not still_pending or (ts - float(st["created_at"])) >= UNNAMED_GROUP_MAX_POLL_AGE_SEC:
                self._pending_unnamed_groups.pop(rid, None)

        due_ids = [
            rid
            for rid, st in self._pending_unnamed_groups.items()
            if ts >= float(st["next_check_at"])
        ]
        if not due_ids:
            return 0

        if any(not self._has_meaningful_contact_name(rid, self._contacts.get(rid)) for rid in due_ids):
            try:
                await self.refresh_contacts()
            except Exception as exc:
                log.debug("Pending unnamed group contacts refresh failed: %s", exc)
                for rid in due_ids:
                    st = self._pending_unnamed_groups.get(rid)
                    if st is not None:
                        st["fail_attempts"] = int(st.get("fail_attempts", 0)) + 1
                        backoff = min(300.0, 15.0 * (2 ** min(st["fail_attempts"] - 1, 5)))
                        st["next_check_at"] = ts + backoff
                return 0

        updated = 0
        for rid in due_ids:
            st = self._pending_unnamed_groups.get(rid)
            if st is None:
                continue
            if self._has_meaningful_contact_name(rid, self._contacts.get(rid)):
                try:
                    if await self._maybe_auto_sync_contact_title(rid):
                        updated += 1
                except Exception as exc:
                    st["fail_attempts"] = int(st.get("fail_attempts", 0)) + 1
                    raw_flood = getattr(exc, "seconds", None)
                    flood_s = float(raw_flood) if isinstance(raw_flood, (int, float)) and raw_flood > 0 else 0.0
                    backoff = min(
                        300.0,
                        max(flood_s + 1.0, 15.0 * (2 ** min(st["fail_attempts"] - 1, 5))),
                    )
                    st["next_check_at"] = ts + backoff
                    log.warning("Deferred title sync for unnamed group %s (retry in %.0fs): %s", rid, backoff, exc)
            else:
                interval = _unnamed_group_poll_interval(ts - float(st["created_at"]))
                if interval is None:
                    self._pending_unnamed_groups.pop(rid, None)
                else:
                    st["next_check_at"] = ts + interval
        return updated

    async def sync_bindings(self) -> dict[str, int]:
        """Implement `/sync`: update bound group/topic titles & avatars from latest `/v1/contacts`."""
        contacts = await self.refresh_contacts()
        stats = {"contacts": len(contacts), "titles_updated": 0, "avatars_updated": 0, "errors": 0}

        for wx_thread, tg_chat, old_title, _created in self.store.list_threads():
            contact = self._contacts.get(wx_thread)
            is_group = bool(contact.get("is_group")) if contact else wx_thread.endswith("@chatroom")
            has_name = self._has_meaningful_contact_name(wx_thread, contact)
            new_title = self.format_chat_title(wx_thread, is_group=is_group, fallback=old_title)
            lock = self._acquire_route_lock(wx_thread)
            try:
                async with lock:
                    if has_name and new_title and (new_title != old_title or self.store.is_thread_title_custom(wx_thread)):
                        await self._edit_chat_title(tg_chat, new_title)
                        self.store.update_title(wx_thread, new_title, reset_custom=True)
                        stats["titles_updated"] += 1
                    self.on_binding_updated(wx_thread)
                if await self._sync_chat_avatar(tg_chat, wx_thread, force=False):
                    stats["avatars_updated"] += 1
            except Exception:
                stats["errors"] += 1
                log.warning("Sync failed for thread %s (chat %s)", wx_thread, tg_chat, exc_info=True)
            finally:
                self._release_route_lock(wx_thread, lock)

        for wx_thread, tg_chat, tg_topic, old_title, _created in self.store.list_all_topics():
            contact = self._contacts.get(wx_thread)
            is_group = bool(contact.get("is_group")) if contact else wx_thread.endswith("@chatroom")
            has_name = self._has_meaningful_contact_name(wx_thread, contact)
            new_title = self.format_chat_title(wx_thread, is_group=is_group, fallback=old_title)
            lock = self._acquire_route_lock(wx_thread)
            try:
                async with lock:
                    if has_name and new_title and (new_title != old_title or self.store.is_topic_title_custom(wx_thread)):
                        await self._edit_chat_title(tg_chat, new_title, topic_id=tg_topic)
                        self.store.update_topic_title(wx_thread, new_title, reset_custom=True)
                        stats["titles_updated"] += 1
                    self.on_binding_updated(wx_thread)
                if tg_topic == 0 and await self._sync_chat_avatar(tg_chat, wx_thread, force=False):
                    stats["avatars_updated"] += 1
            except Exception:
                stats["errors"] += 1
                log.warning("Sync failed for topic %s (%s:%s)", wx_thread, tg_chat, tg_topic, exc_info=True)
            finally:
                self._release_route_lock(wx_thread, lock)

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
