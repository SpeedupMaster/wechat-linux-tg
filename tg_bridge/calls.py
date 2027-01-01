"""Read-only 1-on-1 WeChat incoming call notifications & call card lifecycle manager.

Design invariants:
- Notification-only: never answers, rejects, dials, or bridges call media via Telegram.
- Official WeChat client handles all answering/rejecting/talking.
- Preserves the clean blockquote call card UI:
  - On `call.offered`: posts a ringing card prompting the user to answer on their phone.
  - On `call.ended`: updates the card in place to a neutral ringing-ended state (avoiding
    false "caller canceled" text while the user is talking on their phone).
  - On WeChat `type=50` call record (`message.created` with `msg_type="call"`): merges into
    the matching call card in place with the exact final status and duration.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from .formatting import escape_html

if TYPE_CHECKING:
    from .core import BridgeCore

log = logging.getLogger(__name__)

_CALL_RECORD_MERGE_WINDOW_SEC = 90.0
_CALL_DURATION_RE = re.compile(
    r"(?:(?:通话时长|通話時長|聊天时长|duration)\s*[:：]?\s*|^)(\d{1,3}):(\d{2})(?::(\d{2}))?\b",
    re.IGNORECASE,
)
_DEFAULT_CALL_TZ = timezone(timedelta(hours=8))
_MIN_VALID_WALL_TS = 946_684_800  # 2000-01-01T00:00:00Z
_CST_TZ_ALIASES = frozenset(
    {
        "asia/shanghai",
        "asia/chongqing",
        "asia/hong_kong",
        "asia/taipei",
        "prc",
        "cst-8",
    }
)


def _extract_call_duration_seconds(call_info: dict[str, Any]) -> int | None:
    """Parse positive call duration seconds from `duration_sec`, `duration_text`, or `text`."""
    raw_sec = call_info.get("duration_sec")
    if isinstance(raw_sec, (int, float)) and not isinstance(raw_sec, bool) and int(raw_sec) > 0:
        return int(raw_sec)
    for field_name in ("duration_text", "text"):
        raw = str(call_info.get(field_name) or "").strip()
        if not raw:
            continue
        m = _CALL_DURATION_RE.search(raw)
        if m:
            a, b, c = int(m.group(1)), int(m.group(2)), m.group(3)
            sec = a * 3600 + b * 60 + int(c) if c is not None else a * 60 + b
            if sec > 0:
                return sec
    return None


def _resolve_call_tz() -> tzinfo:
    tz_name = (os.environ.get("TZ") or "").strip()
    if tz_name:
        low = tz_name.lower()
        if low in _CST_TZ_ALIASES:
            return _DEFAULT_CALL_TZ
        if low in {"utc", "etc/utc", "gmt"}:
            return UTC
        with contextlib.suppress(Exception):
            return ZoneInfo(tz_name)
    local_tz = datetime.now().astimezone().tzinfo
    if local_tz is not None:
        off = local_tz.utcoffset(None)
        if off and off.total_seconds() != 0:
            return local_tz
    return _DEFAULT_CALL_TZ


def _format_call_duration(seconds: int) -> str:
    """Format call duration compactly as `m:ss` (e.g. `0:46`, `3:45`) or `h:mm:ss`."""
    sec = max(0, int(seconds))
    mins, rem = divmod(sec, 60)
    hrs, mins = divmod(mins, 60)
    if hrs > 0:
        return f"{hrs}:{mins:02d}:{rem:02d}"
    return f"{mins}:{rem:02d}"


def _format_connect_hhmm(wall_ts: float | int | None) -> str:
    if wall_ts is None:
        return ""
    ts = float(wall_ts)
    if ts < _MIN_VALID_WALL_TS:
        return ""
    return datetime.fromtimestamp(ts, tz=_resolve_call_tz()).strftime("%H:%M")


def _format_call_duration_line(
    seconds: int,
    *,
    connected_wall_ts: float | int | None = None,
) -> str:
    dur_txt = _format_call_duration(seconds)
    hhmm = _format_connect_hhmm(connected_wall_ts)
    if hhmm:
        return f"时长：<b>{dur_txt}</b>（<code>{hhmm}</code> 接通）"
    return f"时长：<b>{dur_txt}</b>"


@dataclass
class IncomingCallSession:
    """Tracks one incoming 1-on-1 WeChat call notification card for in-place updates."""

    call_id: str
    thread_id: str
    peer_name: str
    media: str = "voice"  # voice | video
    owner_id: int = 0
    card_chat_id: int = 0
    card_topic_id: int = 0
    card_msg_id: int | None = None
    started_at: float = field(default_factory=time.monotonic)
    ended_at_mono: float | None = None
    ended_wall_ts: float | None = None
    wx_revision: int = 0
    closing: bool = False
    record_merged: bool = False
    answered_elsewhere: bool = False
    duration_merged: bool = False
    last_render_text: str = ""
    card_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class CallBridgeManager:
    """Manages incoming 1-on-1 call notification cards and `type=50` call record merging."""

    def __init__(self, core: BridgeCore) -> None:
        self.core = core
        self._lock = asyncio.Lock()
        self._session: IncomingCallSession | None = None
        self._recent_calls: OrderedDict[str, IncomingCallSession] = OrderedDict()
        self._ended_call_ids: OrderedDict[str, float] = OrderedDict()
        self._stale_ringing_sec: float = 90.0

    @property
    def active_session(self) -> IncomingCallSession | None:
        return self._session

    @staticmethod
    def _render_call_card(
        sess: IncomingCallSession,
        *,
        headline: str,
        duration_line: str = "",
        detail: str = "",
    ) -> str:
        is_video = sess.media == "video"
        icon = "📹" if is_video else "📞"
        peer = escape_html(sess.peer_name or sess.thread_id or "微信好友")
        title = f"{icon} <b>{'微信视频来电' if is_video else '微信语音来电'}</b>"
        quote_lines = [f"来电人：<b>{peer}</b>", f"状态：{headline}"]
        if duration_line:
            quote_lines.append(duration_line)
        text = f"{title}\n<blockquote>" + "\n".join(quote_lines) + "</blockquote>"
        if detail:
            text = f"{text}\n{detail}"
        return text

    @staticmethod
    def render_call_record_card(
        peer_name: str,
        call_info: dict[str, Any],
        *,
        is_outgoing: bool = False,
        create_time: int = 0,
    ) -> str:
        """Render a standalone WeChat `type=50` 1-on-1 call record in the blockquote call-card format."""
        media = str(call_info.get("media") or "").strip().lower()
        is_video = media == "video"
        icon = "📹" if is_video else "📞"
        peer = escape_html(peer_name or "微信好友")
        if is_outgoing:
            title = f"{icon} <b>{'微信视频通话' if is_video else '微信语音通话'}</b>"
            who_line = f"呼叫：<b>{peer}</b>"
        else:
            title = f"{icon} <b>{'微信视频来电' if is_video else '微信语音来电'}</b>"
            who_line = f"来电人：<b>{peer}</b>"

        raw_text = str(call_info.get("text") or "").strip()
        dur_sec = _extract_call_duration_seconds(call_info)
        status_raw = str(call_info.get("status") or "").strip().lower()
        quote_lines = [who_line]
        if dur_sec is not None and dur_sec > 0:
            if status_raw == "answered_elsewhere" or "其他设备" in raw_text:
                quote_lines.append("状态：⚪ 已在其他设备接听")
            else:
                quote_lines.append("状态：⚪ 通话已结束")
            conn_ts = (
                float(max(_MIN_VALID_WALL_TS, int(create_time) - dur_sec))
                if int(create_time or 0) >= _MIN_VALID_WALL_TS
                else None
            )
            quote_lines.append(_format_call_duration_line(dur_sec, connected_wall_ts=conn_ts))
        elif status_raw in ("canceled", "cancelled") or raw_text == "已取消":
            quote_lines.append("状态：⚪ 已取消" if is_outgoing else "状态：⚪ 对方已取消")
        elif raw_text in ("通话结束", "通话已结束"):
            quote_lines.append("状态：⚪ 通话已结束")
        elif raw_text:
            clean_status = escape_html(raw_text)
            prefix = "状态：" if clean_status.startswith("⚪") else "状态：⚪ "
            quote_lines.append(f"{prefix}{clean_status}")
        else:
            quote_lines.append("状态：⚪ 通话已结束")
        return f"{title}\n<blockquote>" + "\n".join(quote_lines) + "</blockquote>"

    @classmethod
    def render_outgoing_call_record_card(
        cls,
        peer_name: str,
        call_info: dict[str, Any],
        *,
        create_time: int = 0,
    ) -> str:
        """Render a standalone outgoing WeChat call record (e.g. dialed on phone) as a clean right-side card."""
        return cls.render_call_record_card(
            peer_name,
            call_info,
            is_outgoing=True,
            create_time=create_time,
        )

    def _remember_ended_call_id(self, call_id: str) -> None:
        clean = (call_id or "").strip()
        if not clean:
            return
        self._ended_call_ids[clean] = time.monotonic()
        self._ended_call_ids.move_to_end(clean)
        while len(self._ended_call_ids) > 64:
            self._ended_call_ids.popitem(last=False)

    def _remember_recent_call(self, sess: IncomingCallSession) -> None:
        if sess.ended_at_mono is None:
            sess.ended_at_mono = time.monotonic()
        if sess.ended_wall_ts is None:
            sess.ended_wall_ts = time.time()
        self._recent_calls[sess.call_id] = sess
        self._recent_calls.move_to_end(sess.call_id)
        while len(self._recent_calls) > 32:
            self._recent_calls.popitem(last=False)

    def _pop_stale_ringing_session_locked(self) -> IncomingCallSession | None:
        cur = self._session
        if (
            cur is not None
            and not cur.closing
            and (time.monotonic() - cur.started_at) >= self._stale_ringing_sec
        ):
            self._session = None
            return cur
        return None

    def _resolve_fast_notify_target(self, thread_id: str) -> tuple[int, int]:
        """Non-blocking O(1) lookup of an existing bound chat/topic, falling back to owner DM."""
        owner = int(self.core.store.owner or 0)
        if thread_id and not thread_id.endswith(("@chatroom", "@im.chatroom")) and not thread_id.startswith("gh_"):
            existing_fn = getattr(self.core, "resolve_existing_target", None)
            if callable(existing_fn):
                with contextlib.suppress(Exception):
                    hit = existing_fn(thread_id, is_official_account=False)
                    if hit and hit[0]:
                        return int(hit[0]), int(hit[1] or 0)
        return owner, 0

    async def _send_or_update_card(
        self,
        sess: IncomingCallSession,
        *,
        headline: str,
        duration_line: str = "",
        detail: str = "",
        ended: bool = False,
    ) -> None:
        if not sess.card_chat_id or self.core.bot is None:
            return
        async with sess.card_lock:
            text = self._render_call_card(
                sess,
                headline=headline,
                duration_line=duration_line,
                detail=detail,
            )
            if sess.last_render_text == text and sess.card_msg_id is not None:
                return
            if sess.card_msg_id is not None:
                try:
                    await self.core.bot.edit_message(
                        sess.card_chat_id,
                        sess.card_msg_id,
                        text,
                        buttons=None,
                        parse_mode="html",
                    )
                    sess.last_render_text = text
                    return
                except Exception:
                    if ended:
                        return
            send_kw: dict[str, Any] = {"parse_mode": "html"}
            if sess.card_topic_id:
                send_kw["reply_to"] = sess.card_topic_id
            with contextlib.suppress(Exception):
                sent = await self.core.bot.send_message(sess.card_chat_id, text, **send_kw)
                sess.card_msg_id = getattr(sent, "id", None)
                sess.last_render_text = text

    async def _finish_ringing_session(
        self,
        sess: IncomingCallSession,
        *,
        reason: str = "ringing_ended",
    ) -> None:
        if sess.closing:
            return
        sess.closing = True
        sess.ended_at_mono = time.monotonic()
        sess.ended_wall_ts = time.time()
        if sess.call_id:
            self._remember_ended_call_id(sess.call_id)
        if self._session is sess:
            self._session = None
        self._remember_recent_call(sess)

        headline = "⚪ 微信已离线" if reason == "wechat_offline" else "⚪ 响铃已结束"
        await self._send_or_update_card(sess, headline=headline, ended=True)

    # --- SSE event handlers from wechatd -----------------------------------

    async def on_call_offered(self, data: dict[str, Any], *, event_timestamp: int = 0) -> None:
        """Handle `call.offered` SSE event for an incoming 1-on-1 WeChat call."""
        if event_timestamp > 0 and (time.time() - event_timestamp) > 65:
            log.info("Ignoring stale replayed call.offered event (%ss old)", int(time.time() - event_timestamp))
            return

        thread_id = str(data.get("thread_id") or "").strip()
        if thread_id.endswith(("@chatroom", "@im.chatroom")) or thread_id.startswith("gh_"):
            return

        owner = int(self.core.store.owner or 0)
        if not owner:
            return

        call_id = str(data.get("call_id") or "").strip()
        if not call_id:
            return
        peer_name = str(data.get("peer_name") or thread_id or "微信好友").strip()
        media = "video" if str(data.get("media") or "") == "video" else "voice"
        init_rev = int(data.get("revision") or 0)

        stale_sess: IncomingCallSession | None = None
        sess: IncomingCallSession | None = None

        async with self._lock:
            if call_id in self._ended_call_ids:
                return
            stale_sess = self._pop_stale_ringing_session_locked()
            if self._session is not None and not self._session.closing:
                if self._session.call_id == call_id:
                    return
                # Replace any previous ringing session cleanly so back-to-back calls are never dropped
                stale_sess = self._session
                self._session = None

            chat_id, topic_id = self._resolve_fast_notify_target(thread_id)
            sess = IncomingCallSession(
                call_id=call_id,
                thread_id=thread_id,
                peer_name=peer_name,
                media=media,
                owner_id=owner,
                card_chat_id=chat_id,
                card_topic_id=topic_id,
                wx_revision=init_rev,
            )
            self._session = sess

        if stale_sess is not None:
            await self._finish_ringing_session(stale_sess, reason="ringing_ended")

        if sess is None or sess.closing:
            return

        await self._send_or_update_card(
            sess,
            headline="🟡 正在响铃",
            detail="📱 请在手机上接听。",
        )

    async def on_call_updated(self, data: dict[str, Any]) -> None:
        """Handle `call.updated` SSE event when caller name/thread/media refines while ringing."""
        call_id = str(data.get("call_id") or "").strip()
        should_update_card = False

        async with self._lock:
            sess = self._session
            if sess is None or sess.closing:
                return
            if call_id and call_id != sess.call_id:
                return
            ev_rev = int(data.get("revision") or 0)
            if ev_rev > 0 and ev_rev < sess.wx_revision:
                return
            if ev_rev > sess.wx_revision:
                sess.wx_revision = ev_rev

            if not sess.thread_id and data.get("thread_id"):
                sess.thread_id = str(data["thread_id"]).strip()
            if data.get("peer_name") and str(data["peer_name"]).strip() != sess.peer_name:
                sess.peer_name = str(data["peer_name"]).strip()
                should_update_card = True
            if data.get("media") in ("voice", "video") and str(data["media"]) != sess.media:
                sess.media = str(data["media"])
                should_update_card = True

        if should_update_card and not sess.closing:
            await self._send_or_update_card(
                sess,
                headline="🟡 正在响铃",
                detail="📱 请在手机上接听。",
            )

    async def on_call_ended(self, data: dict[str, Any]) -> None:
        """Handle `call.ended` SSE event when the Linux WeChat incoming call banner closes."""
        call_id = str(data.get("call_id") or "").strip()
        async with self._lock:
            if call_id:
                self._remember_ended_call_id(call_id)
            sess = self._session
            if sess is None or sess.closing:
                return
            if call_id and call_id != sess.call_id:
                return

        reason = str(data.get("reason") or "ringing_ended").strip() or "ringing_ended"
        await self._finish_ringing_session(sess, reason=reason)

    async def try_merge_call_record(self, data: dict[str, Any]) -> bool:
        """Merge a `type=50` incoming call record into the corresponding call card in place."""
        thread_id = str(data.get("thread_id") or "").strip()
        if not thread_id or thread_id.endswith(("@chatroom", "@im.chatroom")) or bool(data.get("is_group")):
            return False

        # Outgoing phone-dialed call records are never merged into an inbound ringing card
        if bool(data.get("is_sender")):
            return False

        call_info = data.get("call") if isinstance(data.get("call"), dict) else {}
        status_raw = str(call_info.get("status") or "").strip().lower()
        raw_text = str(call_info.get("text") or "").strip()
        dur_sec = _extract_call_duration_seconds(call_info)
        sender_name = str(data.get("sender_name") or "").strip()
        display_name = str(self.core.contact_display_name(thread_id, fallback=sender_name) or "").strip()
        now = time.monotonic()

        match: IncomingCallSession | None = None
        is_duration_record = dur_sec is not None and dur_sec > 0

        async with self._lock:
            candidates: list[IncomingCallSession] = []
            if self._session is not None and not self._session.closing:
                candidates.append(self._session)
            candidates.extend(reversed(self._recent_calls.values()))

            for sess in candidates:
                if not sess.card_chat_id or sess.card_msg_id is None:
                    continue
                if sess.thread_id:
                    if sess.thread_id != thread_id:
                        continue
                else:
                    peer_clean = sess.peer_name.strip()
                    if not peer_clean or peer_clean not in {sender_name, display_name}:
                        continue

                ref_ts = sess.ended_at_mono or sess.started_at
                elapsed = max(0.0, now - ref_ts)

                if sess.record_merged:
                    # Allow upgrading a prior "已在其他设备接听" card with final call duration
                    if (
                        is_duration_record
                        and sess.answered_elsewhere
                        and not sess.duration_merged
                        and abs(elapsed - dur_sec) <= _CALL_RECORD_MERGE_WINDOW_SEC
                    ):
                        match = sess
                        break
                    continue

                if is_duration_record:
                    if abs(elapsed - dur_sec) <= _CALL_RECORD_MERGE_WINDOW_SEC or elapsed <= _CALL_RECORD_MERGE_WINDOW_SEC:
                        match = sess
                        break
                elif elapsed <= _CALL_RECORD_MERGE_WINDOW_SEC:
                    match = sess
                    break

            if match is None:
                return False

            # If type=50 arrived before call.ended finished polling, close the active session immediately
            if self._session is match:
                self._session = None
            match.closing = True
            if match.ended_at_mono is None:
                match.ended_at_mono = now
            if match.ended_wall_ts is None:
                match.ended_wall_ts = time.time()
            if match.call_id:
                self._remember_ended_call_id(match.call_id)
            self._remember_recent_call(match)

            if not match.thread_id:
                match.thread_id = thread_id
            if (not match.peer_name or match.peer_name == "微信好友") and (display_name or sender_name):
                match.peer_name = display_name or sender_name
            if call_info.get("media") in ("voice", "video"):
                match.media = str(call_info["media"])

            match.record_merged = True
            if status_raw == "answered_elsewhere" or "其他设备" in raw_text or is_duration_record:
                match.answered_elsewhere = True
            if is_duration_record:
                match.duration_merged = True

        create_time = int(data.get("create_time") or 0)
        new_headline = ""
        new_duration_line = ""
        if is_duration_record and dur_sec is not None:
            new_headline = "⚪ 已在其他设备接听"
            conn_ts = (
                float(max(_MIN_VALID_WALL_TS, create_time - dur_sec))
                if create_time >= _MIN_VALID_WALL_TS
                else None
            )
            new_duration_line = _format_call_duration_line(dur_sec, connected_wall_ts=conn_ts)
        elif status_raw == "answered_elsewhere" or "其他设备" in raw_text:
            new_headline = "⚪ 已在其他设备接听"
        elif status_raw in ("canceled", "cancelled") or raw_text == "已取消":
            new_headline = "⚪ 对方已取消"
        elif raw_text in ("通话结束", "通话已结束"):
            new_headline = "⚪ 通话已结束"
        elif raw_text:
            clean_txt = escape_html(raw_text)
            new_headline = clean_txt if clean_txt.startswith("⚪") else f"⚪ {clean_txt}"
        else:
            new_headline = "⚪ 通话已结束"

        await self._send_or_update_card(
            match,
            headline=new_headline,
            duration_line=new_duration_line,
            ended=True,
        )

        msg_uid = str(data.get("msg_uid") or "")
        svr_id = str(data.get("svr_id") or "")
        if (msg_uid or svr_id) and match.card_msg_id is not None:
            self.core.store.map_message(
                match.card_chat_id,
                "bot",
                match.card_msg_id,
                thread_id,
                msg_uid or None,
                svr_id or None,
            )
            if match.card_chat_id < -1000000000000:
                self.core.store.map_message(
                    match.card_chat_id,
                    "user",
                    match.card_msg_id,
                    thread_id,
                    msg_uid or None,
                    svr_id or None,
                )
        return True

    async def stop(self) -> None:
        async with self._lock:
            sess = self._session
            self._session = None
        if sess is not None and not sess.closing:
            await self._finish_ringing_session(sess, reason="ringing_ended")
