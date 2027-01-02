"""Core bidirectional WeChat <-> Telegram MTProto bridge engine."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
import time
from collections import OrderedDict
from collections.abc import Coroutine
from typing import Any

import httpx
from telethon.errors import FloodWaitError
from telethon.tl import functions, types

from .actions import ActionsMixin
from .calls import CallBridgeManager
from .client import WeChatdClient
from .commands import GROUP_BOT_COMMANDS, PRIVATE_BOT_COMMANDS, CommandRouter
from .config import BridgeConfig, load_config, parse_dotenv, parse_proxy_url
from .forwards import ForwardAggregator, extract_tg_media_uid, extract_tg_msg_date
from .geocoding import ReverseGeocoder
from .inbound.albums import InboundAlbumMixin, _AlbumBuffer
from .inbound.dispatcher import SSEDispatcher
from .inbound.handlers import SNIPPET_MAX_CHARS, InboundHandlersMixin
from .login import (
    WX_AUTH_CALLBACK_PREFIX,
    PairingGuard,
    TelegramLoginFlow,
    WeChatLoginFlow,
)
from .media import (
    VoiceSendHook,
    silk_to_opus,
    tg_voice_to_audio_file,
    wxgf_to_sticker,
)
from .mem import configure_pil_plugins, maybe_trim_memory_async
from .moments import MomentsService
from .outbound.albums import (
    OutboundAlbumMixin,
    _TgOutAlbumBuffer,
    _TgOutAlbumEntry,
    album_retry_entry_bytes,
)
from .outbound.sender import OutboundSenderMixin
from .reader import ReaderServer
from .routing import (
    TOPIC_COLOR_DIRECT,
    TOPIC_COLOR_GROUP,
    TOPIC_COLOR_OFFICIAL,
    RoutingMixin,
)
from .social import SocialLinkFetcher
from .sticker_packs import StickerPackManager
from .stickers import StickerDiskCache, set_default_reverse_sticker_cache
from .store import Store
from .user_cards import UserCardsMixin
from .utils.cache import BoundedLRUCache
from .utils.tasks import TaskSupervisor
from .utils.tg_helpers import (
    chunk_text_utf16 as _chunk_text_utf16,
)
from .utils.tg_helpers import (
    is_basic_group_peer_error as _is_basic_group_peer_error,
)
from .utils.tg_helpers import (
    is_topic_deleted_error as _is_topic_deleted_error,
)
from .utils.tg_helpers import (
    is_transient_error as _is_transient_error,
)
from .utils.tg_helpers import (
    utf16_len_of_html as _utf16_len_of_html,
)

log = logging.getLogger(__name__)

PAY_CALLBACK_PREFIX = "wxpay:"
ALBUM_RETRY_CALLBACK_PREFIX = "wxmb:"
VOICE_STT_CALLBACK_PREFIX = "wxstt:"
MEDIA_FETCH_CALLBACK_PREFIX = "wxmf:"
FRIEND_REQ_CALLBACK_PREFIX = "wxfr:"

_TRANSIENT_ERRORS = (FloodWaitError, ConnectionError, TimeoutError, OSError)
_ALL_MENTION_TOKENS = frozenset({"notify@all", "@all", "all"})

__all__ = [
    "ALBUM_RETRY_CALLBACK_PREFIX",
    "FRIEND_REQ_CALLBACK_PREFIX",
    "MEDIA_FETCH_CALLBACK_PREFIX",
    "PAY_CALLBACK_PREFIX",
    "TOPIC_COLOR_DIRECT",
    "TOPIC_COLOR_GROUP",
    "TOPIC_COLOR_OFFICIAL",
    "VOICE_STT_CALLBACK_PREFIX",
    "BridgeConfig",
    "BridgeCore",
    "_AlbumBuffer",
    "_TgOutAlbumBuffer",
    "_TgOutAlbumEntry",
    "_chunk_text_utf16",
    "_is_topic_deleted_error",
    "_is_transient_error",
    "_utf16_len_of_html",
    "load_config",
    "parse_dotenv",
    "parse_proxy_url",
    "silk_to_opus",
    "tg_voice_to_audio_file",
    "wxgf_to_sticker",
]


class BridgeCore(
    RoutingMixin,
    InboundHandlersMixin,
    InboundAlbumMixin,
    OutboundSenderMixin,
    OutboundAlbumMixin,
    ActionsMixin,
    UserCardsMixin,
):
    """Orchestrates WeChat SSE consumption, routing, deduplication, media, albums, outbox, and TG -> WeChat."""

    def __init__(
        self,
        config: BridgeConfig,
        store: Store,
        wechat: WeChatdClient,
        bot: Any,
        user: Any | None = None,
        *,
        user_authorized: bool | None = None,
        voice_send_hook: VoiceSendHook | None = None,
        pilk_module: Any = None,
        ffmpeg_bin: str = "ffmpeg",
        link_http_client: httpx.AsyncClient | None = None,
        sticker_pack_manager: StickerPackManager | None = None,
        geocoder: ReverseGeocoder | None = None,
    ) -> None:
        self.config = config
        self.store = store
        if config.bot_only and self.store.get("mode") is None:
            self.store.set_mode(config.bridge_mode)
        self.store.seed_forum_slot_if_unset("forum_chat", config.forum_chat)
        self.store.seed_forum_slot_if_unset("main_forum_chat", config.main_forum_chat)
        self.store.seed_forum_slot_if_unset("oa_forum_chat", config.oa_forum_chat)
        self.wechat = wechat
        self.bot = bot
        self.user = user
        self.user_authorized: bool | None = user_authorized
        self.voice_send_hook = voice_send_hook
        self.pilk_module = pilk_module
        self.ffmpeg_bin = ffmpeg_bin
        self.link_http_client = link_http_client
        self._shared_http_client: httpx.AsyncClient | None = None
        self._xhs_http_client: httpx.AsyncClient | None = None
        self._stt_http_client: httpx.AsyncClient | None = None
        configure_pil_plugins()

        self._supervisor = TaskSupervisor(name="bridge-core")
        self._bg_tasks: set[asyncio.Task[Any]] = self._supervisor.tasks
        self._notice_tasks: set[asyncio.Task[Any]] = set()
        self._stop_event = asyncio.Event()

        self.pairing = PairingGuard()
        self.wx_login = WeChatLoginFlow(wechat, bot, store, config=config)
        self.tg_login = TelegramLoginFlow(
            user,
            bot,
            on_authorized=self._mark_user_authorized,
            done_buttons_provider=self._tg_login_done_buttons,
            owner_id_provider=lambda: self.store.owner,
        )
        self.calls = CallBridgeManager(self)
        self.commands = CommandRouter(self)
        self.moments = MomentsService(self)
        self.forwards = ForwardAggregator(self)
        self.sticker_cache = StickerDiskCache(config.data_dir / "sticker_cache")
        set_default_reverse_sticker_cache(self.sticker_cache)
        self.sticker_packs = sticker_pack_manager or StickerPackManager(
            store,
            bot_token=config.tg_bot_token,
            proxy=config.tg_proxy,
            api_url=config.bot_api_base_url,
            ffmpeg_bin=ffmpeg_bin,
        )
        self.social = SocialLinkFetcher(
            store,
            http_client=link_http_client,
        )
        self.geocoder = geocoder or ReverseGeocoder(
            tencent_map_key=config.tencent_map_key,
            amap_key=config.amap_key,
            proxy=config.tg_proxy,
        )
        self.reader = ReaderServer(
            store,
            self.social,
            core=self,
            listen=config.web_app_listen,
            public_url=config.web_app_url,
            web_app_name=config.web_app_name,
        )

        # Bounded in-memory caches & concurrency guards
        self._contacts: dict[str, dict[str, Any]] = {}
        self._group_members_cache: BoundedLRUCache[str, tuple[float, list[dict[str, Any]]]] = BoundedLRUCache(
            max_items=256,
            ttl_sec=600.0,
        )
        self._avatar_hashes: BoundedLRUCache[int, str] = BoundedLRUCache(max_items=2000)
        self._chat_invite_links: BoundedLRUCache[int, str] = BoundedLRUCache(max_items=512, ttl_sec=3600.0)
        self._route_locks: dict[str, asyncio.Lock] = {}
        self._route_lock_refs: dict[str, int] = {}
        self._group_create_lock = asyncio.Lock()
        self._last_group_created_at: float = 0.0

        # In-flight TG -> WeChat send guards (prevents SSE echo before HTTP response returns)
        self._inflight_sends: dict[str, list[asyncio.Event]] = {}

        # Bounded dedupe cache for outgoing (tg_chat, tg_msg_id) seen by both `user` and `bot`
        self._handled_tg_msgs: OrderedDict[tuple[int, int], None] = OrderedDict()
        self._handled_tg_msgs_cap = 2000
        # Cross-side dedupe cache for Basic Groups where `user` and `bot` have separate msg_id spaces
        self._basic_group_cross_claims: OrderedDict[tuple[int, int, int, str], tuple[str, float]] = OrderedDict()

        # Right-aligned user-owned card self-echo suppression & Bot Inline Mode state
        self._self_sent_user_msgs: OrderedDict[tuple[int, int], float] = OrderedDict()
        self._self_edited_user_msgs: OrderedDict[tuple[int, int], float] = OrderedDict()
        self._pending_self_user_sends: dict[int, list[dict[str, Any]]] = {}
        self._inline_cards: dict[str, dict[str, Any]] = {}
        self._inline_card_targets: dict[str, tuple[str, float]] = {}
        self._captured_inline_msgs: dict[str, tuple[str, float]] = {}
        self._inline_disabled_logged: bool = False

        # Incoming WeChat media album aggregation buffers (thread_id -> _AlbumBuffer) & per-thread flush locks
        self._album_buffers: dict[str, _AlbumBuffer] = {}
        self._album_flush_locks: dict[str, asyncio.Lock] = {}
        self._album_flush_refs: dict[str, int] = {}

        # Outgoing Telegram media album aggregation buffers ((tg_chat, tg_topic) -> _TgOutAlbumBuffer)
        self._tg_out_albums: dict[tuple[int, int], _TgOutAlbumBuffer] = {}
        self._tg_out_album_locks: dict[tuple[int, int], asyncio.Lock] = {}
        self._tg_out_album_inflight: dict[tuple[int, int], asyncio.Task[Any]] = {}
        self._album_retries: BoundedLRUCache[str, dict[str, Any]] = BoundedLRUCache(
            max_items=24,
            max_bytes=64 * 1024 * 1024,
            ttl_sec=1800.0,
            size_fn=album_retry_entry_bytes,
        )
        self._album_retries_cap = 24
        self._album_retry_inflight: set[str] = set()

        # Cached bot username/id for group invitation & sticker pack short_name
        self._bot_entity: Any = None
        self._bot_id: int | None = None

        # Recent text snippets for outgoing reply quote context: (tg_chat, tg_msg) -> (sender_name, text)
        self._msg_snippets: BoundedLRUCache[tuple[int, int], tuple[str, str]] = BoundedLRUCache(max_items=5000)
        # Side-scoped snippets for Basic Groups where `bot` and `user` have independent tg_msg ID spaces
        self._msg_snippets_by_side: BoundedLRUCache[tuple[int, str, int], tuple[str, str]] = BoundedLRUCache(
            max_items=5000
        )
        # Short-lived mirror queue when the opposite Basic Group side receives an update before tg_fwd_index writes
        self._pending_basic_group_mirrors: OrderedDict[
            tuple[int, str, int], tuple[int, str, str, str, float]
        ] = OrderedDict()

        # Tiny bounded cache of recent sticker bytes for instant `/addsticker`
        self._recent_stickers: BoundedLRUCache[tuple[int, int], tuple[bytes, str]] = BoundedLRUCache(
            max_items=32,
            max_bytes=16 * 1024 * 1024,
            size_fn=lambda pair: len(pair[0]),
        )
        self._recent_stickers_cap = 32

        # In-flight manual payment/red-packet callback tokens preventing double-tap races
        self._pay_inflight: set[str] = set()

        # Pluggable Speech-to-Text (`📝 转文字`) state & bounded caches
        self._voice_headers: BoundedLRUCache[tuple[int, int], str] = BoundedLRUCache(max_items=500)
        self._voice_headers_cap = 500
        self._voice_transcripts: BoundedLRUCache[str, str] = BoundedLRUCache(max_items=500)
        self._stt_inflight: set[tuple[int, int]] = set()
        self._auto_stt_sem = asyncio.Semaphore(4)

        # Remote recall / pat / edit / media-fetch / friend-request state
        self._tg_recalls: set[tuple[str, str]] = set()
        self._recent_tg_recall_threads: dict[str, float] = {}
        self._handled_tg_deletes: OrderedDict[tuple[int, int], None] = OrderedDict()
        self._handled_recall_cmds: OrderedDict[tuple[int, int], None] = OrderedDict()
        self._handled_pat_cmds: OrderedDict[tuple[int, int], None] = OrderedDict()
        self._handled_reaction_pats: OrderedDict[tuple[int, int], None] = OrderedDict()
        self._handled_tg_edits: OrderedDict[tuple[int, int, str], None] = OrderedDict()
        self._outgoing_reply_ctx: OrderedDict[tuple[int, int], tuple[int | None, str, str]] = OrderedDict()
        self._media_fetch_inflight: set[tuple[int, int]] = set()
        self._unlanded_media_meta: BoundedLRUCache[tuple[int, int], dict[str, str]] = BoundedLRUCache(max_items=500)
        self._friend_req_inflight: set[str] = set()
        self._pending_friend_remark: dict[int, tuple[str, int, int]] = {}
        self._recent_tg_pats: dict[str, float] = {}
        self._pending_self_title_edits: dict[tuple[int, int], dict[str, float]] = {}
        self._pending_unnamed_groups: dict[str, dict[str, Any]] = {}
        self._recent_tg_media_out: dict[str, float] = {}
        self._tg_media_out_echo_guard_sec: float = 45.0

        # Per-thread ordered concurrent SSE dispatcher + contiguous cursor watermark
        self._dispatcher = SSEDispatcher(self, max_concurrency=4)
        self._restore_pending_unnamed_groups()

    def _spawn_bg_task(self, coro: Coroutine[Any, Any, Any], *, name: str | None = None) -> asyncio.Task[Any]:
        return self._supervisor.create_task(coro, name=name)

    async def wait_background_tasks(self, *, timeout: float | None = None) -> None:
        """Await all currently supervised background tasks (e.g. async sticker collection)."""
        await self._supervisor.drain(timeout=timeout)

    def _get_http_client(self) -> httpx.AsyncClient:
        """Return injected `link_http_client` or lazily-created SSRF-pinned shared `httpx.AsyncClient`."""
        if self.link_http_client is not None:
            return self.link_http_client
        if self._shared_http_client is None:
            from .webapp.net import build_public_http_client

            self._shared_http_client = build_public_http_client(
                follow_redirects=True,
                timeout=httpx.Timeout(15.0, connect=8.0),
            )
        return self._shared_http_client

    def _get_xhs_http_client(self) -> httpx.AsyncClient:
        """Return injected `link_http_client` or lazily-created persistent direct `httpx.AsyncClient` for XHS CDN."""
        if self.link_http_client is not None:
            return self.link_http_client
        if self._xhs_http_client is None:
            self._xhs_http_client = httpx.AsyncClient(
                follow_redirects=False,
                timeout=httpx.Timeout(20.0, connect=6.0),
                trust_env=False,
            )
        return self._xhs_http_client

    def _get_stt_http_client(self) -> httpx.AsyncClient:
        """Return injected `link_http_client` or lazily-created direct `httpx.AsyncClient` for trusted STT endpoints."""
        if self.link_http_client is not None:
            return self.link_http_client
        if self._stt_http_client is None:
            timeout_sec = max(5.0, float(getattr(self.config, "voice_stt_timeout_sec", 60.0) or 60.0))
            self._stt_http_client = httpx.AsyncClient(
                follow_redirects=True,
                timeout=httpx.Timeout(timeout_sec, connect=10.0),
                trust_env=False,
            )
        return self._stt_http_client

    def _mark_user_authorized(self) -> None:
        self.user_authorized = True

    def _tg_login_done_buttons(self) -> list[list[Any]] | None:
        if self.wx_login._last_state == "online":
            return None
        from telethon import Button

        return [[Button.inline("📱 下一步：扫码登录微信", f"{WX_AUTH_CALLBACK_PREFIX}manual")]]

    def start_pairing(self, *, bot_username: str = "") -> str:
        """Arm the one-time pairing guard when no owner is bound yet."""
        return self.pairing.start(
            bot_username=bot_username,
            reason=f"wechat-linux-tg has no owner yet (mode={self.mode}).",
        )

    async def register_bot_commands(self) -> bool:
        """Register scoped Telegram `/` command menus for private chats and groups/forums."""
        scopes = (
            (types.BotCommandScopeUsers(), PRIVATE_BOT_COMMANDS),
            (types.BotCommandScopeChats(), GROUP_BOT_COMMANDS),
        )
        custom_setter = getattr(self.bot, "set_bot_commands", None)
        if callable(custom_setter):
            await custom_setter(scopes)
            return True

        if not callable(self.bot):
            return False

        ok = True
        for scope, items in scopes:
            cmds = [types.BotCommand(command=cmd, description=desc) for cmd, desc in items]
            try:
                await self.bot(functions.bots.SetBotCommandsRequest(scope=scope, lang_code="", commands=cmds))
            except Exception as exc:
                ok = False
                log.warning("Could not set bot commands for %s: %s", type(scope).__name__, exc)
        return ok

    @property
    def mode(self) -> str:
        return self.store.get_mode(default=self.config.bridge_mode)

    @property
    def user_ready(self) -> bool:
        if self.user is None:
            return False
        if self.tg_login.session.stage == "done":
            return True
        if self.user_authorized is not None:
            return bool(self.user_authorized)
        fn = getattr(self.user, "is_connected", None)
        return bool(fn()) if callable(fn) else True

    def is_skipped_thread(self, thread_id: str) -> bool:
        tid = (thread_id or "").strip()
        return bool(tid and tid in self.config.skip_threads)

    def mark_recent_tg_media_out(self, thread_id: str) -> None:
        """Record completion/attempt timestamp of a TG -> WeChat media send to guard against self-image UI echo loops."""
        clean_tid = (thread_id or "").strip()
        if not clean_tid:
            return
        now_m = time.monotonic()
        horizon = max(90.0, float(self._tg_media_out_echo_guard_sec) * 2.0)
        stale = [tid for tid, ts in self._recent_tg_media_out.items() if (now_m - ts) > horizon]
        for tid in stale:
            self._recent_tg_media_out.pop(tid, None)
        self._recent_tg_media_out[clean_tid] = now_m

    def _should_auto_fetch_image(self, thread_id: str, *, is_sender: bool) -> bool:
        if not is_sender:
            return True
        if not bool(getattr(self.config, "auto_fetch_self_images", False)):
            return False
        clean_tid = (thread_id or "").strip()
        if clean_tid and self._inflight_sends.get(clean_tid):
            return False
        last_out = self._recent_tg_media_out.get(clean_tid) if clean_tid else None
        if last_out is not None and (time.monotonic() - last_out) < float(self._tg_media_out_echo_guard_sec):
            return False
        return True

    def _is_archive_forum_chat(self, tg_chat: int) -> bool:
        if not tg_chat:
            return False
        main_fc = self.store.main_forum_chat
        arc_fc = self.store.forum_chat
        return bool(main_fc and arc_fc and int(tg_chat) == int(arc_fc))

    def _max_auto_fetch_bytes(self, msg_type: str) -> int:
        mtype = (msg_type or "").strip().lower()
        if mtype == "video":
            mb = float(getattr(self.config, "auto_fetch_video_max_mb", 50.0) or 0.0)
        elif mtype == "file":
            mb = float(getattr(self.config, "auto_fetch_file_max_mb", 20.0) or 0.0)
        else:
            return 0
        if mb <= 0:
            return 0
        cap_bytes = int(mb * 1024 * 1024)
        max_bot_upload = int(getattr(self.bot, "max_upload_bytes", 0) or 0)
        if max_bot_upload > 0:
            cap_bytes = min(cap_bytes, max_bot_upload)
        return max(0, cap_bytes)

    def _should_auto_fetch_media(
        self,
        msg_type: str,
        thread_id: str,
        *,
        is_sender: bool,
        declared_size: int = 0,
        tg_chat: int = 0,
        data: dict[str, Any] | None = None,
        mentioned_me: bool = False,
    ) -> bool:
        mtype = (msg_type or "").strip().lower()
        if mtype == "image":
            return self._should_auto_fetch_image(thread_id, is_sender=is_sender)
        if mtype not in ("video", "file"):
            return False
        clean_tid = (thread_id or "").strip()
        if is_sender or clean_tid.startswith("gh_"):
            return False
        cap_bytes = self._max_auto_fetch_bytes(mtype)
        if cap_bytes <= 0:
            return False
        size_val = int(declared_size or 0)
        if size_val <= 0 or size_val > cap_bytes:
            return False
        effective_mentioned = mentioned_me or (isinstance(data, dict) and self._is_mentioned_me(data))
        if not effective_mentioned and self._is_archive_forum_chat(tg_chat):
            return False
        return True

    def _is_mentioned_me(self, data: dict[str, Any]) -> bool:
        if bool(data.get("is_sender")):
            return False
        thread_id = str(data.get("thread_id") or "").strip()
        is_group = bool(data.get("is_group")) or thread_id.endswith("@chatroom")
        if not is_group:
            return False
        self_wxid = (self.store.get("self_wxid") or getattr(self.moments, "self_wxid", "") or "").strip()
        raw_mentions = data.get("mentions")
        if isinstance(raw_mentions, list):
            for item in raw_mentions:
                tok = str(item or "").strip()
                if not tok:
                    continue
                if tok.lower() in _ALL_MENTION_TOKENS:
                    return True
                if self_wxid and tok == self_wxid:
                    return True
        text = str(data.get("text") or "")
        if "@所有人" in text or "@All" in text:
            return True
        return False

    def _is_thread_muted(self, thread_id: str, data: dict[str, Any] | None = None) -> bool:
        if isinstance(data, dict) and data.get("is_muted") is not None:
            return bool(data["is_muted"])
        c = self._contacts.get(thread_id)
        return bool(c.get("is_muted")) if isinstance(c, dict) else False

    def _claim_tg_msg(self, tg_chat: int, tg_msg_id: int) -> bool:
        key = (int(tg_chat), int(tg_msg_id))
        if key in self._handled_tg_msgs:
            return False
        self._handled_tg_msgs[key] = None
        while len(self._handled_tg_msgs) > self._handled_tg_msgs_cap:
            self._handled_tg_msgs.popitem(last=False)
        return True

    def _claim_basic_group_cross_side(
        self,
        *,
        tg_chat: int,
        side: str,
        sender_id: int | None,
        tg_date: int,
        fingerprint: str,
        window_sec: float = 10.0,
    ) -> bool:
        """Secondary cross-side dedup for Basic Groups (`-1000000000000 < tg_chat < 0`) with dual msg_id spaces.

        Suppresses a message ONLY if the exact same `(tg_chat, sender_id, tg_date, fingerprint)` was already
        claimed by the *other* side (`'user'` vs `'bot'`) within `window_sec`. Same-side consecutive messages
        (e.g. user sending `'收到'` twice in 1 second) are never suppressed.
        """
        cid = int(tg_chat)
        if not (-1000000000000 < cid < 0) or not fingerprint:
            return True
        now = time.monotonic()
        key = (cid, int(sender_id or 0), int(tg_date), fingerprint)
        existing = self._basic_group_cross_claims.get(key)
        if existing is not None:
            prev_side, ts = existing
            if (now - ts) <= window_sec and prev_side != side:
                return False
        self._basic_group_cross_claims[key] = (side, now)
        while len(self._basic_group_cross_claims) > 1000:
            self._basic_group_cross_claims.popitem(last=False)
        return True

    @staticmethod
    def _is_basic_group_chat(tg_chat: int) -> bool:
        cid = int(tg_chat)
        return -1000000000000 < cid < 0

    def _remember_snippet_for_side(
        self,
        tg_chat: int,
        side: str,
        tg_msg_id: int,
        sender_name: str,
        snippet_text: str,
    ) -> None:
        cid = int(tg_chat)
        mid = int(tg_msg_id)
        trimmed = (snippet_text or "")[:SNIPPET_MAX_CHARS]
        val = (sender_name, trimmed)
        self._msg_snippets_by_side[(cid, side, mid)] = val
        if not self._is_basic_group_chat(cid):
            other_side = "bot" if side == "user" else "user"
            self._msg_snippets_by_side[(cid, other_side, mid)] = val
        self._msg_snippets[(cid, mid)] = val

    def _get_msg_snippet(
        self,
        tg_chat: int,
        tg_msg_id: int,
        *,
        side: str | None = None,
        allow_cross_side: bool = True,
    ) -> tuple[str, str] | None:
        cid = int(tg_chat)
        mid = int(tg_msg_id)
        if side is not None:
            hit = self._msg_snippets_by_side.get((cid, side, mid))
            if hit is not None:
                return hit
            if self._is_basic_group_chat(cid):
                if not allow_cross_side:
                    return None
                other_side = "bot" if side == "user" else "user"
                if (cid, other_side, mid) in self._msg_snippets_by_side:
                    return self._msg_snippets_by_side.get((cid, other_side, mid))
        return self._msg_snippets.get((cid, mid))

    def _flush_pending_basic_group_mirrors(
        self,
        tg_chat: int,
        *,
        source_side: str,
        source_msg_id: int,
        tg_date: int,
        sender_kind: str,
        media_uid: str,
        text_hash: str,
        wx_thread: str,
        wx_msg: str | None,
        wx_server: str | None,
        sender_name: str = "",
        snippet_text: str = "",
    ) -> None:
        """Complete any queued Basic Group opposite-side mirror that arrived before `tg_fwd_index` was written."""
        cid = int(tg_chat)
        if not self._is_basic_group_chat(cid) or int(tg_date) <= 0 or not (media_uid or text_hash):
            return
        target_side = "user" if source_side == "bot" else "bot"
        now_m = time.monotonic()
        matched_key: tuple[int, str, int] | None = None
        for key, (p_date, p_kind, p_media, p_thash, p_ts) in list(self._pending_basic_group_mirrors.items()):
            if (now_m - p_ts) > 60.0:
                self._pending_basic_group_mirrors.pop(key, None)
                continue
            if key[0] != cid or key[1] != target_side:
                continue
            if p_kind and sender_kind and p_kind != sender_kind:
                continue
            if abs(int(p_date) - int(tg_date)) > 2:
                continue
            if (media_uid and p_media and p_media == media_uid) or (text_hash and p_thash and p_thash == text_hash):
                matched_key = key
                break
        if matched_key is None:
            return
        self._pending_basic_group_mirrors.pop(matched_key, None)
        target_mid = int(matched_key[2])
        with self.store._tx():
            self.store.map_message(cid, target_side, target_mid, wx_thread, wx_msg, wx_server)
        eff_sender = sender_name
        eff_snippet = snippet_text
        if not (eff_sender or eff_snippet):
            src_snip = self._msg_snippets_by_side.get((cid, source_side, int(source_msg_id)))
            if src_snip is not None:
                eff_sender, eff_snippet = src_snip
        if eff_sender or eff_snippet:
            self._remember_snippet_for_side(cid, target_side, target_mid, eff_sender, eff_snippet)

    def mirror_basic_group_message(
        self,
        msg: Any,
        *,
        tg_chat: int,
        side: str,
        expected_sender_kind: str,
    ) -> bool:
        """Map an opposite-side Basic Group message ID into `msgmap` and side-scoped snippets."""
        cid = int(tg_chat)
        if not self._is_basic_group_chat(cid):
            return False
        thread_id = self.resolve_thread_for_tg(cid, 0)
        if not thread_id:
            return False
        raw_id = getattr(msg, "id", None)
        if raw_id is None:
            return False
        mid = int(raw_id)
        if self.store.wx_entry_for_tg(cid, mid, side=side) is not None:
            return True

        tg_date = extract_tg_msg_date(msg)
        media_uid = extract_tg_media_uid(msg)
        raw_plain = getattr(msg, "message", None) or getattr(msg, "raw_text", None) or ""
        text_hash = self.store.normalize_fwd_text_hash(raw_plain) if isinstance(raw_plain, str) else ""
        if tg_date <= 0 or not (media_uid or text_hash):
            return False

        other_side = "bot" if side == "user" else "user"
        hit = self.store.lookup_chat_msg_by_fingerprint(
            cid,
            tg_date=tg_date,
            sender_kind=expected_sender_kind,
            media_uid=media_uid,
            text_hash=text_hash,
            wx_thread=thread_id,
            side=other_side,
        )
        if hit is not None:
            wx_thread, wx_msg, wx_server, other_mid = hit
            with self.store._tx():
                self.store.map_message(cid, side, mid, wx_thread, wx_msg, wx_server)
            src_snip = self._msg_snippets_by_side.get((cid, other_side, other_mid)) or self._msg_snippets.get(
                (cid, other_mid)
            )
            if src_snip is not None:
                self._remember_snippet_for_side(cid, side, mid, src_snip[0], src_snip[1])
            return True

        now_m = time.monotonic()
        self._pending_basic_group_mirrors[(cid, side, mid)] = (
            tg_date,
            expected_sender_kind,
            media_uid,
            text_hash,
            now_m,
        )
        while len(self._pending_basic_group_mirrors) > 200:
            self._pending_basic_group_mirrors.popitem(last=False)
        return False

    # --- SSE event dispatch -----------------------------------------------
    async def handle_event(self, event: dict[str, Any], *, from_outbox: bool = False) -> None:
        ev_type = str(event.get("type") or "")
        ev_id = event.get("id") if isinstance(event.get("id"), int) else None
        raw_sub_mono = event.get("_submitted_mono")
        submitted_mono = float(raw_sub_mono) if isinstance(raw_sub_mono, (int, float)) else None
        data = event.get("data") if isinstance(event.get("data"), dict) else {}

        try:
            if ev_type == "message.created":
                await self._handle_message_created(
                    data,
                    from_outbox=from_outbox,
                    ev_id=ev_id,
                    submitted_mono=submitted_mono,
                )
            elif ev_type == "message.revoked":
                await self._handle_message_revoked(data)
            elif ev_type == "message.updated":
                await self._handle_message_updated(data)
            elif ev_type == "contact.updated":
                wxid = str(data.get("wxid") or "").strip()
                if wxid:
                    self._contacts[wxid] = data
                    await self._maybe_auto_sync_contact_title(wxid)
            elif ev_type == "session.read":
                await self._handle_session_read(data)
            elif ev_type == "friend_request.created":
                await self._handle_friend_request_created(data)
            elif ev_type == "auth.changed":
                if data.get("wxid"):
                    self.moments.self_wxid = str(data["wxid"]).strip()
                if data.get("nickname"):
                    self.moments.self_nickname = str(data["nickname"]).strip()
                if data.get("login_state") == "online" and not self._contacts:
                    self._spawn_bg_task(self.refresh_contacts_if_empty(), name="contacts-on-online")
                await self.wx_login.on_auth_changed(data)
            elif ev_type == "call.offered":
                ev_ts = int(event.get("timestamp") or 0)
                await self.calls.on_call_offered(data, event_timestamp=ev_ts)
            elif ev_type == "call.updated":
                await self.calls.on_call_updated(data)
            elif ev_type == "call.ended":
                await self.calls.on_call_ended(data)
            elif ev_type == "moment_notice.committed":
                await self.moments.on_moment_notice_committed(data)
            elif ev_type == "moment_notice.read":
                await self.moments.on_moment_notice_read(data)
            elif ev_type == "moment_feed.updated":
                await self.moments.on_moment_feed_updated(data)
            elif ev_type == "moment_feed.read":
                await self.moments.on_moment_feed_read(data)
            elif ev_type == "moment.published":
                await self.moments.on_moment_published(data)
        except Exception as exc:
            if not _is_transient_error(exc):
                raise
            if from_outbox:
                raise
            thread_id = str(data.get("thread_id") or data.get("wxid") or data.get("momentId") or ev_type or "default")
            msg_uid = str(data.get("msg_uid") or data.get("svr_id") or data.get("id") or data.get("wxid") or "")
            dedupe = f"{ev_type}:{thread_id}:{msg_uid}" if msg_uid else ""
            flood_secs = getattr(exc, "seconds", None)
            delay = float(flood_secs) if isinstance(flood_secs, (int, float)) and flood_secs > 0 else 5.0
            self.store.enqueue_outbox(
                session_key=thread_id,
                kind=ev_type,
                payload=event,
                dedupe_key=dedupe,
                next_retry_at=time.time() + max(1.0, delay),
                last_error=str(exc),
                max_items=self.config.outbox_max_items,
            )
            log.warning("Transient error on %s; enqueued into tg_outbox: %s", ev_type, exc)

    async def _handle_message_created(
        self,
        data: dict[str, Any],
        *,
        from_outbox: bool = False,
        ev_id: int | None = None,
        submitted_mono: float | None = None,
    ) -> None:
        thread_id = str(data.get("thread_id") or "").strip()
        if not thread_id or self.is_skipped_thread(thread_id):
            return
        msg_uid = str(data.get("msg_uid") or "").strip()
        svr_id = str(data.get("svr_id") or "").strip()
        is_sender = bool(data.get("is_sender"))
        is_group = bool(data.get("is_group")) or thread_id.endswith("@chatroom")
        is_oa = self.is_official_account_thread(thread_id, data)
        sender_name = str(data.get("sender_name") or "").strip()
        msg_type = str(data.get("msg_type") or "unknown").lower()
        if msg_type in ("ignored", "message.ignored"):
            return

        # Self-sent deduplication (including concurrent SSE-before-HTTP-return & svr_id="0" msg_uid guard!)
        if is_sender:
            await self._wait_inflight_sends(thread_id)
            if (svr_id or msg_uid) and self.store.claim_echo(thread_id, svr_id, msg_uid):
                log.debug("Suppressed TG-originated echo thread=%s svr_id=%s msg_uid=%s", thread_id, svr_id, msg_uid)
                return

        # Skip already-delivered messages on cursor replay (matching by svr_id when present so
        # cleared chats that restart local_id at 1 don't collide with historical msg_uid rows)
        if (msg_uid or svr_id) and self.store.seen_wx_msg(msg_uid, svr_id, wx_thread=thread_id):
            return

        # Suppress duplicate plain-text local 10000 recall/pat notice right after a TG-initiated action
        now_mono = time.monotonic()
        if msg_type == "system" and self._recent_tg_recall_threads.get(thread_id, 0.0) > now_mono:
            sys_txt = str(data.get("text") or "").lower()
            if any(k in sys_txt for k in ("你撤回了一条消息", "you recalled a message")):
                self._recent_tg_recall_threads.pop(thread_id, None)
                return
        if msg_type == "pat" and self._recent_tg_pats.get(thread_id, 0.0) > now_mono:
            self._recent_tg_pats.pop(thread_id, None)
            return

        # Preserve strict per-thread FIFO if this thread already has pending outbox rows
        if not from_outbox and self.store.outbox_has_session(thread_id):
            dedupe = f"message.created:{thread_id}:{msg_uid or svr_id}" if (msg_uid or svr_id) else ""
            self.store.enqueue_outbox(
                session_key=thread_id,
                kind="message.created",
                payload={"type": "message.created", "data": data},
                dedupe_key=dedupe,
                next_retry_at=time.time(),
                max_items=self.config.outbox_max_items,
            )
            return

        fallback_name = sender_name if not is_group else thread_id
        tg_chat, tg_topic = await self.resolve_target(
            thread_id,
            is_group=is_group,
            is_official_account=is_oa,
            fallback_name=fallback_name,
        )

        # Resolve Telegram reply_to if quoting a mapped message
        quote = data.get("quote") if isinstance(data.get("quote"), dict) else None
        reply_to: int | None = tg_topic if tg_topic > 0 else None
        quote_mapped = False
        if quote and (quote.get("svr_id") or quote.get("msg_uid")):
            q_uid = str(quote.get("msg_uid") or "").strip() or None
            q_svr = str(quote.get("svr_id") or "").strip() or None
            if q_uid and q_svr:
                self.store.backfill_wx_server(thread_id, q_uid, q_svr)
            hit = self.store.tg_for_wx(thread_id, q_uid, q_svr, side="bot", tg_chat=tg_chat)
            if hit:
                reply_to = hit[1]
                quote_mapped = True

        # Album aggregation for rapid consecutive images/videos without quotes
        media_meta = data.get("media") if isinstance(data.get("media"), dict) else {}
        can_album_buffer = bool(media_meta.get("available", True)) or (
            msg_type == "video"
            and callable(getattr(self.wechat, "fetch_media", None))
            and self._should_auto_fetch_media(
                msg_type,
                thread_id,
                is_sender=is_sender,
                declared_size=int(media_meta.get("declared_size") or media_meta.get("size") or 0),
                tg_chat=tg_chat,
                data=data,
            )
        )
        if (
            not from_outbox
            and self.config.album_window_sec > 0
            and msg_type in ("image", "video")
            and not quote
            and can_album_buffer
        ):
            already_aged_alone = bool(
                submitted_mono is not None
                and thread_id not in self._album_buffers
                and (time.monotonic() - float(submitted_mono)) >= float(self.config.album_window_sec)
                and not self._dispatcher.has_queued_events_for_thread(thread_id)
            )
            if not already_aged_alone:
                await self._enqueue_album_item(thread_id, tg_chat, tg_topic, data, ev_id=ev_id)
                return

        # Flush or await any pending/in-flight album for this thread before sending a non-album message to keep FIFO
        if thread_id in self._album_buffers or thread_id in self._album_flush_locks:
            await self.flush_album(thread_id)

        try:
            await self._deliver_single_message(
                data=data,
                thread_id=thread_id,
                tg_chat=tg_chat,
                tg_topic=tg_topic,
                reply_to=reply_to,
                quote_mapped=quote_mapped,
            )
        except Exception as exc:
            if tg_topic > 0 and _is_topic_deleted_error(exc):
                log.info("Forum topic %s:%s deleted; recreating topic for %s", tg_chat, tg_topic, thread_id)
                tg_chat, tg_topic = await self._recreate_deleted_topic(
                    thread_id,
                    failed_binding=(tg_chat, tg_topic),
                    is_group=is_group,
                    is_official_account=is_oa,
                    fallback_name=fallback_name,
                )
                new_reply_to = tg_topic if (tg_topic > 0 and not quote_mapped) else reply_to
                await self._deliver_single_message(
                    data=data,
                    thread_id=thread_id,
                    tg_chat=tg_chat,
                    tg_topic=tg_topic,
                    reply_to=new_reply_to,
                    quote_mapped=quote_mapped,
                )
            elif tg_topic == 0 and _is_basic_group_peer_error(exc):
                migrated_chat = await self._try_recover_migrated_basic_group(tg_chat)
                if migrated_chat is not None and migrated_chat != tg_chat:
                    log.info(
                        "Recovered offline basic-group migration %s -> %s for %s; retrying delivery",
                        tg_chat,
                        migrated_chat,
                        thread_id,
                    )
                    tg_chat = migrated_chat
                    await self._deliver_single_message(
                        data=data,
                        thread_id=thread_id,
                        tg_chat=tg_chat,
                        tg_topic=tg_topic,
                        reply_to=reply_to,
                        quote_mapped=quote_mapped,
                    )
                else:
                    raise
            else:
                raise

        if is_sender and svr_id:
            self.store.add_sent(thread_id, svr_id)

    # --- durable tg_outbox worker -----------------------------------------
    async def process_outbox_once(self, *, now: float | None = None, limit: int = 16) -> int:
        """Process one batch of due `tg_outbox` head rows. Returns count of successfully delivered items."""
        ts = float(time.time()) if now is None else float(now)
        self.store.prune_outbox(
            ts,
            max_age_seconds=self.config.outbox_max_age_sec,
            max_items=self.config.outbox_max_items,
        )
        due = self.store.outbox_due_heads(now=ts, limit=limit)
        delivered = 0
        for row in due:
            row_id = int(row["id"])
            attempts = int(row["attempts"])
            payload = row["payload"]
            try:
                await self.handle_event(payload, from_outbox=True)
                self.store.outbox_complete(row_id)
                delivered += 1
            except Exception as exc:
                if _is_transient_error(exc):
                    if self.config.outbox_max_retries > 0 and (attempts + 1) >= self.config.outbox_max_retries:
                        log.warning(
                            "Outbox row %s reached max_retries=%d; dropping",
                            row_id,
                            self.config.outbox_max_retries,
                        )
                        self.store.outbox_complete(row_id)
                        continue
                    base = max(0.5, float(self.config.outbox_base_backoff_sec))
                    max_b = max(base, float(self.config.outbox_max_backoff_sec))
                    backoff = min(max_b, base * (2.0 ** min(attempts, 8)))
                    flood_secs = getattr(exc, "seconds", None)
                    if isinstance(flood_secs, (int, float)) and flood_secs > 0:
                        backoff = max(backoff, float(flood_secs) + 1.0)
                    self.store.outbox_reschedule(
                        row_id,
                        next_retry_at=ts + backoff,
                        last_error=str(exc),
                    )
                else:
                    log.exception("Permanent failure processing outbox row %s; dropping", row_id)
                    self.store.outbox_complete(row_id)
        return delivered

    async def run_outbox_loop(self) -> None:
        poll_cap = max(0.5, float(self.config.outbox_poll_interval_sec))
        while not self._stop_event.is_set():
            try:
                await self.process_outbox_once()
            except Exception:
                log.exception("Outbox worker iteration failed")
            next_at = self.store.outbox_next_retry_at()
            wait = poll_cap if next_at is None else max(0.5, min(poll_cap, next_at - time.time()))
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=wait)

    async def run_unnamed_group_poll_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.poll_pending_unnamed_groups_once()
            except Exception:
                log.exception("Unnamed group title poll iteration failed")
            now_ts = time.time()
            if self._pending_unnamed_groups:
                earliest = min(float(st["next_check_at"]) for st in self._pending_unnamed_groups.values())
                wait = max(0.5, min(5.0, earliest - now_ts))
            else:
                wait = 5.0
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=wait)

    async def run_memory_hygiene_once(self) -> None:
        """Prune expired TTL caches, shrink SQLite page caches, release idle fonts, and trim glibc arenas."""
        now_m = time.monotonic()
        self._group_members_cache.prune_expired(now=now_m)
        self._album_retries.prune_expired(now=now_m)
        for key, (_side, ts) in list(self._basic_group_cross_claims.items()):
            if (now_m - ts) > 30.0:
                self._basic_group_cross_claims.pop(key, None)
        for key, entry in list(self._pending_basic_group_mirrors.items()):
            if (now_m - entry[4]) > 60.0:
                self._pending_basic_group_mirrors.pop(key, None)
        for key, exp in list(self._self_sent_user_msgs.items()):
            if now_m >= exp:
                self._self_sent_user_msgs.pop(key, None)
        for tid, exp in list(self._recent_tg_recall_threads.items()):
            if now_m >= exp:
                self._recent_tg_recall_threads.pop(tid, None)
        for tid, exp in list(self._recent_tg_pats.items()):
            if now_m >= exp:
                self._recent_tg_pats.pop(tid, None)
        horizon = max(90.0, float(self._tg_media_out_echo_guard_sec) * 2.0)
        for tid, ts in list(self._recent_tg_media_out.items()):
            if (now_m - ts) > horizon:
                self._recent_tg_media_out.pop(tid, None)
        self.reader.prune_caches(now=now_m)
        self.store.shrink_memory()
        for client in (self.bot, self.user):
            sess = getattr(client, "session", None)
            conn = getattr(sess, "_conn", None)
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.execute("PRAGMA shrink_memory")
        web_mod = sys.modules.get("tg_bridge.web")
        clear_web = getattr(web_mod, "clear_web_cache", None) if web_mod is not None else None
        if callable(clear_web):
            clear_web()
        regions_mod = sys.modules.get("tg_bridge.regions")
        clear_regions = getattr(regions_mod, "clear_region_cache", None) if regions_mod is not None else None
        if callable(clear_regions):
            clear_regions(idle_sec=300.0)
        cards_mod = sys.modules.get("tg_bridge.cards")
        clear_fonts = getattr(cards_mod, "clear_font_caches", None) if cards_mod is not None else None
        if callable(clear_fonts):
            clear_fonts(idle_sec=600.0)
        await maybe_trim_memory_async(min_interval=0.0, collect=True)

    async def run_memory_hygiene_loop(self, interval_sec: float = 300.0) -> None:
        """Periodic background loop reclaiming idle heap and SQLite page cache memory."""
        wait_s = max(30.0, float(interval_sec))
        while not self._stop_event.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=wait_s)
            if self._stop_event.is_set():
                break
            try:
                await self.run_memory_hygiene_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.debug("Memory hygiene iteration failed", exc_info=True)

    # --- SSE event consumption loop ---------------------------------------
    async def run_sse_loop(self) -> None:
        backoff = 1.0
        while not self._stop_event.is_set():
            cursor = self._dispatcher.sync_cursor_from_store()
            try:
                async for ev in self.wechat.iter_events(after=cursor):
                    if self._stop_event.is_set():
                        break
                    backoff = 1.0
                    await self._dispatcher.submit(ev)
                await self._dispatcher.drain()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await self._dispatcher.drain()
                log.warning("wechatd SSE stream disconnected (%s); reconnecting in %.1fs", exc, backoff)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                backoff = min(30.0, backoff * 2.0)

    async def stop(self) -> None:
        self._stop_event.set()
        await self.tg_login.stop()
        await self.wx_login.stop()
        await self.calls.stop()
        await self._dispatcher.cancel_all()
        for tid in list(self._album_buffers):
            with contextlib.suppress(Exception):
                await self.flush_album(tid)
        for out_chat, out_topic in list(self._tg_out_albums):
            with contextlib.suppress(Exception):
                await self.flush_tg_outgoing_album(out_chat, out_topic)
        for fwd_chat, fwd_topic in self.forwards.pending_keys():
            with contextlib.suppress(Exception):
                await self.flush_tg_forwards(fwd_chat, fwd_topic)
        for task in list(self._notice_tasks):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._notice_tasks.clear()
        await self._supervisor.cancel_all()
        if self._shared_http_client is not None:
            client, self._shared_http_client = self._shared_http_client, None
            with contextlib.suppress(Exception):
                await client.aclose()
        if self._xhs_http_client is not None:
            xhs_client, self._xhs_http_client = self._xhs_http_client, None
            with contextlib.suppress(Exception):
                await xhs_client.aclose()
        if self._stt_http_client is not None:
            stt_client, self._stt_http_client = self._stt_http_client, None
            with contextlib.suppress(Exception):
                await stt_client.aclose()
        await self.reader.stop()
        await self.geocoder.close()
        await self.social.close()
        await self.sticker_packs.close()
