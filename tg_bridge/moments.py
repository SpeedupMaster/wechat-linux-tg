"""WeChat Moments (`朋友圈`) real-time notices, `/moments` (`/pyq`) commands, & compatibility re-exports.

The Mini App HTTP controller, auth helpers, and SSRF-safe network layer live in `tg_bridge.webapp`
(`auth.py`, `net.py`, `moments_ctrl.py`); this module keeps `MomentsService` and re-exports all
public and semi-private symbols for backward compatibility.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections import OrderedDict
from typing import TYPE_CHECKING, Any

import httpx
from telethon import Button

from .client import WeChatdError
from .emojis import convert_wechat_emojis
from .formatting import escape_html
from .pinyin import search_contacts_ranked
from .webapp.auth import (
    DEFAULT_JSON_MAX_BYTES,
    HANDOFF_TICKET_TTL,
    INIT_DATA_FUTURE_SKEW,
    INIT_DATA_MAX_AGE,
    MOMENTS_PREFIX,
    MOMENTS_SIG_TTL,
    STABLE_TICKET_BUCKET_SECS,
    STABLE_TICKET_MIN_REMAIN,
    _read_json_limited,
    make_handoff_ticket,
    make_moments_sig,
    make_stable_handoff_ticket,
    read_json_payload,
    render_miniapp_shell,
    verify_handoff_ticket,
    verify_init_data,
    verify_moments_sig,
)
from .webapp.moments_ctrl import (
    MOMENT_ERRORS,
    MomentsWebController,
    StaticAsset,
    _check_moment_video_upload,
    _detect_music_platform,
    _extract_html_link_meta,
    _extract_video_poster_jpeg,
    _has_disallowed_control_chars,
    _is_oa_article_url,
    _is_ordinary_wx_friend,
    _LinkMetaParser,
    _parse_single_http_range,
    _prepare_moment_image_upload,
    _sniff_web_image_mime,
    _split_music_title_artist,
    format_moment_location,
    format_wx_moment_rel_time,
    get_moments_static_asset,
    is_group_wxid,
    load_moments_html_bytes,
    load_moments_shell_bytes,
    moment_error_message,
    share_meta,
)
from .webapp.net import (
    _fetch_public_bytes,
    _is_public_ip,
    _pin_url_to_ip,
    _resolve_public_url,
    _safe_http_url,
)

if TYPE_CHECKING:
    from .core import BridgeCore

log = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_JSON_MAX_BYTES",
    "HANDOFF_TICKET_TTL",
    "INIT_DATA_FUTURE_SKEW",
    "INIT_DATA_MAX_AGE",
    "MOMENTS_PREFIX",
    "MOMENTS_SIG_TTL",
    "MOMENT_ERRORS",
    "STABLE_TICKET_BUCKET_SECS",
    "STABLE_TICKET_MIN_REMAIN",
    "MomentsService",
    "MomentsWebController",
    "StaticAsset",
    "_LinkMetaParser",
    "_check_moment_video_upload",
    "_detect_music_platform",
    "_extract_html_link_meta",
    "_extract_video_poster_jpeg",
    "_fetch_public_bytes",
    "_has_disallowed_control_chars",
    "_is_oa_article_url",
    "_is_ordinary_wx_friend",
    "_is_public_ip",
    "_parse_single_http_range",
    "_pin_url_to_ip",
    "_prepare_moment_image_upload",
    "_read_json_limited",
    "_resolve_public_url",
    "_safe_http_url",
    "_sniff_web_image_mime",
    "_split_music_title_artist",
    "extract_first_http_url",
    "format_moment_location",
    "format_moment_notice_html",
    "format_wx_moment_rel_time",
    "get_moments_static_asset",
    "is_group_wxid",
    "load_moments_html_bytes",
    "load_moments_shell_bytes",
    "make_handoff_ticket",
    "make_moments_sig",
    "make_stable_handoff_ticket",
    "moment_error_message",
    "moment_post_snippet",
    "read_json_payload",
    "render_miniapp_shell",
    "share_meta",
    "split_leading_url",
    "verify_handoff_ticket",
    "verify_init_data",
    "verify_moments_sig",
]

_SELF_TOKENS = frozenset({"me", "self", "我", "自己"})
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"'\]\)]+")
_URL_TRIM_TAIL = ".,;:!?，。；：！？、》】）'\""
_MOMENTS_OPEN_PROMPT = "点击下方按钮在 Mini App 中打开"
_MOMENTS_NO_WEB_APP = (
    "没有配置 Mini App 服务地址（<code>WEB_APP_URL</code>），无法在 Telegram 浏览微信朋友圈。\n"
    "请在 <code>.env</code> 或 <code>config.toml</code> 中配置 <code>WEB_APP_URL</code> 后重启。"
)


def split_leading_url(raw: str) -> tuple[str, str]:
    s = (raw or "").strip()
    if not s.lower().startswith(("http://", "https://")):
        return "", ""
    parts = s.split(None, 1)
    url = parts[0].rstrip(_URL_TRIM_TAIL)
    if not url.lower().startswith(("http://", "https://")):
        return "", ""
    rest = parts[1].strip() if len(parts) > 1 else ""
    return url, rest


def extract_first_http_url(text: str) -> str:
    m = _URL_IN_TEXT_RE.search(text or "")
    if not m:
        return ""
    url = m.group(0).rstrip(_URL_TRIM_TAIL)
    return url if url.lower().startswith(("http://", "https://")) else ""


def _short(text: str, limit: int = 60) -> str:
    s = (text or "").strip()
    if len(s) <= limit:
        return s
    return s[: max(1, limit - 1)].rstrip() + "…"


def _fmt_wx_html(text: str) -> str:
    return escape_html(convert_wechat_emojis(text or ""))


def moment_post_snippet(post: dict[str, Any] | None) -> str:
    if not isinstance(post, dict) or post.get("deleted"):
        return ""
    raw_text = " ".join(str(post.get("text") or "").split())
    if raw_text:
        return _fmt_wx_html(_short(raw_text, 60))
    if isinstance(post.get("share"), dict):
        sh = post["share"]
        icon, label, _ = share_meta(sh)
        stitle = " ".join(str(sh.get("title") or sh.get("subtitle") or "").split())
        return f"{icon} {_fmt_wx_html(_short(stitle, 50))}" if stitle else f"{icon} {label}"
    media = [m for m in (post.get("media") or []) if isinstance(m, dict)]
    if media:
        if any(m.get("kind") == "video" for m in media):
            return "🎬 视频动态"
        return f"📷 {len(media)} 张图片" if len(media) > 1 else "📷 图片动态"
    return ""


def format_moment_notice_html(
    kind: str,
    from_name: str,
    comment_text: str,
    reply_target: str,
    post_snippet: str,
    *,
    with_open_prompt: bool = False,
) -> str:
    """Render a real-time Moments interaction notification into concise Telegram HTML."""
    who = f"<b>{escape_html(from_name)}</b>"
    body_text = _fmt_wx_html(_short(comment_text, 400)) if comment_text else ""

    if kind == "like":
        lines = ["❤️ <b>朋友圈点赞</b>", f"{who} 赞了你的朋友圈"]
        if post_snippet:
            lines.append(f"<blockquote>{post_snippet}</blockquote>")
    elif kind == "reply":
        target = "你" if not reply_target or reply_target == "你" else f"<b>{escape_html(reply_target)}</b>"
        lines = ["💬 <b>朋友圈回复</b>", f"{who} 回复了{target}" + ("：" if body_text else "")]
        if body_text:
            lines.append(f"<blockquote>{body_text}</blockquote>")
        if post_snippet:
            lines.append(f"<i>动态：{post_snippet}</i>")
    elif kind == "comment":
        lines = ["💬 <b>朋友圈评论</b>", f"{who} 评论了你的朋友圈" + ("：" if body_text else "")]
        if body_text:
            lines.append(f"<blockquote>{body_text}</blockquote>")
        if post_snippet:
            lines.append(f"<i>动态：{post_snippet}</i>")
    elif kind == "mention":
        lines = ["🔔 <b>朋友圈提醒</b>", f"{who} 在朋友圈提到了你" + ("：" if body_text else "")]
        if body_text:
            lines.append(f"<blockquote>{body_text}</blockquote>")
            if post_snippet:
                lines.append(f"<i>动态：{post_snippet}</i>")
        elif post_snippet:
            lines.append(f"<blockquote>{post_snippet}</blockquote>")
    else:
        lines = ["🔔 <b>朋友圈互动</b>", f"{who} 与你的朋友圈有新互动" + ("：" if body_text else "")]
        if body_text:
            lines.append(f"<blockquote>{body_text}</blockquote>")
            if post_snippet:
                lines.append(f"<i>动态：{post_snippet}</i>")
        elif post_snippet:
            lines.append(f"<blockquote>{post_snippet}</blockquote>")

    body = "\n".join(lines)
    if with_open_prompt:
        sep = "\n" if body.endswith("</blockquote>") else "\n\n"
        return f"{body}{sep}{_MOMENTS_OPEN_PROMPT}"
    return body


# ---------------------------------------------------------------------------
# MomentsService: Real-time Telegram notice pushes, TTL cleanup & commands
# ---------------------------------------------------------------------------


class MomentsService:
    """Coordinates real-time `moment_notice.*` Telegram notifications and `/moments` (`/pyq`) commands."""

    def __init__(self, core: BridgeCore) -> None:
        self.core = core
        self.self_wxid: str = ""
        self.self_nickname: str = ""
        self._notices_read_up_to: int = 0
        self._feed_read_up_to: int = 0
        self.feed_wakeup: dict[str, Any] | None = None
        self.self_published: dict[str, Any] | None = None
        self._self_seen_ids: OrderedDict[str, None] = OrderedDict()
        self._self_seen_up_to: int = 0

    @property
    def web(self) -> MomentsWebController | None:
        reader = getattr(self.core, "reader", None)
        if reader is None or not reader.enabled:
            return None
        return reader.moments

    async def ensure_self_status(self) -> dict[str, Any]:
        try:
            st = await self.core.wechat.status()
        except (WeChatdError, httpx.HTTPError, OSError):
            return {"login_state": "", "wxid": self.self_wxid, "nickname": self.self_nickname, "db_ready": False}
        wxid = str(st.get("wxid") or "").strip()
        nick = str(st.get("nickname") or "").strip()
        if wxid:
            self.self_wxid = wxid
        if nick:
            self.self_nickname = nick
        return st

    async def person_name(self, uid: str | None, fallback: str | None = None) -> str:
        uid_s = str(uid or "").strip()
        fb = str(fallback or "").strip()
        if uid_s and self.self_wxid and uid_s == self.self_wxid:
            return "我"
        if uid_s and not is_group_wxid(uid_s):
            await self.core.refresh_contacts_if_empty()
            c = self.core._contacts.get(uid_s)
            if isinstance(c, dict):
                name = str(c.get("remark") or c.get("display_name") or c.get("nickname") or "").strip()
                if name:
                    return name
        return fb or uid_s or "未知用户"

    def clear_feed_wakeup(self, *, latest_id: str = "", up_to: int = 0) -> None:
        if up_to > 0 and up_to > self._feed_read_up_to:
            self._feed_read_up_to = up_to
        if isinstance(self.feed_wakeup, dict):
            w_id = str(self.feed_wakeup.get("latestMomentId") or "")
            w_ts = int(self.feed_wakeup.get("createdAt") or 0)
            if (latest_id and w_id == latest_id) or (up_to > 0 and (w_ts <= 0 or up_to >= w_ts)):
                self.feed_wakeup = None

    def mark_self_moment_seen(self, *, moment_id: str = "", up_to: int = 0) -> None:
        mid = str(moment_id or "").strip()
        if mid:
            self._self_seen_ids[mid] = None
            self._self_seen_ids.move_to_end(mid)
            while len(self._self_seen_ids) > 64:
                self._self_seen_ids.popitem(last=False)
        if up_to > 0 and up_to > self._self_seen_up_to:
            self._self_seen_up_to = up_to
        if isinstance(self.self_published, dict):
            p_id = str(self.self_published.get("momentId") or "")
            p_ts = int(self.self_published.get("createdAt") or 0)
            if (mid and p_id == mid) or (up_to > 0 and (p_ts <= 0 or up_to >= p_ts)):
                self.self_published = None

    # --- TTL auto-delete scheduling ---------------------------------------

    def _schedule_delete_notice(self, notice_id: str, chat_id: int, msg_id: int, delay: float) -> None:
        wait = max(0.0, float(delay))

        async def _drop() -> None:
            if wait > 0:
                await asyncio.sleep(wait)
            with contextlib.suppress(Exception):
                await self.core.bot.delete_messages(chat_id, [msg_id])
            if not getattr(self.core.store, "_closed", False):
                self.core.store.mark_moment_notice_deleted(notice_id)

        task = asyncio.create_task(_drop())
        self.core._notice_tasks.add(task)
        task.add_done_callback(self.core._notice_tasks.discard)

    def resume_notice_cleanups(self) -> None:
        ttl = self.core.config.moment_notice_ttl_sec
        if ttl is None or ttl < 0:
            return
        now = time.time()
        for rec in self.core.store.pending_moment_notices():
            remaining = max(0.0, float(rec["created_at"]) + float(ttl) - now)
            self._schedule_delete_notice(rec["notice_id"], int(rec["tg_chat"]), int(rec["tg_msg"]), remaining)

    # --- SSE event handlers -----------------------------------------------

    async def on_moment_notice_committed(self, data: dict[str, Any]) -> None:
        owner = self.core.store.owner
        if owner is None:
            return
        nid = str(data.get("id") or "").strip()
        mid = str(data.get("momentId") or "").strip()
        if not nid or not mid:
            return
        if self.core.store.get_moment_notice(nid) is not None:
            return
        if data.get("unread") is False:
            return

        if not self.self_wxid:
            await self.ensure_self_status()

        frm = str(data.get("from") or "").strip()
        if frm and self.self_wxid and frm == self.self_wxid:
            return
        try:
            at_ts = int(data["at"]) if data.get("at") is not None else 0
        except (TypeError, ValueError):
            at_ts = 0
        if at_ts > 0 and self._notices_read_up_to > 0 and at_ts <= self._notices_read_up_to:
            return

        kind = str(data.get("kind") or "other").strip().lower()
        from_name = await self.person_name(frm, data.get("fromName"))
        comment_text = str(data.get("text") or "").strip()
        reply_target = ""
        if kind == "reply" and isinstance(data.get("replyTo"), dict):
            rt_user = str(data["replyTo"].get("user") or "").strip()
            if rt_user:
                reply_target = "你" if (self.self_wxid and rt_user == self.self_wxid) else await self.person_name(rt_user)

        post_snippet = ""
        with contextlib.suppress(WeChatdError, httpx.HTTPError, OSError):
            post = await self.core.wechat.moment(mid, refresh=False)
            post_snippet = moment_post_snippet(post)

        buttons = None
        if self.web is not None:
            bot_uname = await self.core._get_bot_username()
            url = self.web.moments_link(moment_id=mid, bot_username=bot_uname)
            if url:
                buttons = [[Button.url("📸 查看动态", url)]]

        msg_html = format_moment_notice_html(
            kind,
            from_name,
            comment_text,
            reply_target,
            post_snippet,
            with_open_prompt=bool(buttons),
        )
        sent = await self.core.bot.send_message(
            int(owner),
            msg_html,
            parse_mode="html",
            buttons=buttons,
            link_preview=False,
        )
        sent_id = getattr(sent, "id", None)
        if sent_id is not None:
            self.core.store.save_moment_notice(
                nid,
                mid,
                str(data.get("commentId") or "").strip(),
                int(owner),
                int(sent_id),
                msg_html,
            )
            ttl = self.core.config.moment_notice_ttl_sec
            if ttl is not None and ttl >= 0:
                self._schedule_delete_notice(nid, int(owner), int(sent_id), float(ttl))

    async def on_moment_notice_read(self, data: dict[str, Any]) -> None:
        try:
            up_to = int(data["upTo"]) if data.get("upTo") is not None else 0
        except (TypeError, ValueError):
            up_to = 0
        if up_to > self._notices_read_up_to:
            self._notices_read_up_to = up_to

    async def on_moment_feed_updated(self, data: dict[str, Any]) -> None:
        latest_id = str(data.get("latestMomentId") or "").strip()
        if not latest_id:
            return
        author = str(data.get("author") or "").strip()
        if author and self.self_wxid and author == self.self_wxid:
            return
        created_at = int(data.get("createdAt") or 0)
        if created_at > 0 and self._feed_read_up_to > 0 and created_at <= self._feed_read_up_to:
            return
        self.feed_wakeup = {
            "latestMomentId": latest_id,
            "author": author,
            "authorName": str(data.get("authorName") or "").strip(),
            "createdAt": created_at,
        }

    async def on_moment_feed_read(self, data: dict[str, Any]) -> None:
        up_to = int(data.get("upTo") or 0)
        self.clear_feed_wakeup(up_to=up_to)

    async def on_moment_published(self, data: dict[str, Any]) -> None:
        mid = str(data.get("momentId") or "").strip()
        if not mid or mid in self._self_seen_ids:
            return
        created_at = int(data.get("createdAt") or 0)
        if created_at > 0 and self._self_seen_up_to > 0 and created_at <= self._self_seen_up_to:
            return
        self.self_published = {
            "momentId": mid,
            "author": str(data.get("author") or self.self_wxid or "").strip(),
            "authorName": str(data.get("authorName") or "").strip(),
            "createdAt": created_at,
            "origin": str(data.get("origin") or "local"),
        }

    # --- `/moments` & `/pyq` Telegram command handlers --------------------

    async def handle_command(
        self,
        *,
        arg: str,
        chat_id: int,
        topic_id: int = 0,
        is_private: bool = True,
        reply_to_msg_id: int | None = None,
    ) -> str:
        async def _reply(text: str, *, buttons: Any = None) -> str:
            kwargs: dict[str, Any] = {"parse_mode": "html", "link_preview": False}
            if buttons is not None:
                kwargs["buttons"] = buttons
            target_reply = reply_to_msg_id or (topic_id if topic_id > 0 else None)
            if target_reply:
                kwargs["reply_to"] = target_reply
            await self.core.bot.send_message(chat_id, text, **kwargs)
            return text

        web_ctrl = self.web
        if web_ctrl is None:
            return await _reply(_MOMENTS_NO_WEB_APP)

        st = await self.ensure_self_status()
        if st.get("login_state") not in ("online", "") and not st.get("db_ready", True):
            return await _reply("🔐 微信尚未登录，请先发送 <code>/login</code> 完成微信登录后再查看或发表朋友圈。")

        bot_uname = await self.core._get_bot_username()
        raw = (arg or "").strip()

        if not is_private:
            return await self._handle_bridged_chat_command(
                raw=raw,
                chat_id=chat_id,
                topic_id=topic_id,
                reply_to_msg_id=reply_to_msg_id,
                bot_uname=bot_uname,
                reply_fn=_reply,
            )

        if not raw:
            link = web_ctrl.moments_link(bot_username=bot_uname)
            return await _reply(_MOMENTS_OPEN_PROMPT, buttons=[[Button.url("📸 朋友圈", link)]])

        low = raw.lower()
        if low in ("help", "?", "帮助"):
            return await _reply(
                "<b>📸 微信朋友圈（Mini App）</b>\n\n"
                "• <code>/moments</code> — 打开朋友圈时间线（别名 <code>/pyq</code>）\n"
                "• <code>/moments 好友名或拼音首字母</code> — 打开指定好友的朋友圈\n"
                "• <code>/moments me</code> — 打开我的朋友圈\n"
                "• <code>/moments 动态ID</code> — 打开指定朋友圈动态\n"
                "• <code>/pyq https://... [配文]</code> — 分享网页或公众号文章到朋友圈\n\n"
                "💡 在朋友圈页面右上角点击相机按钮即可发纯文字、1～9 张图片或视频动态；"
                "在任意已绑定会话中回复链接消息发送 <code>/pyq</code> 可一键转发到朋友圈。"
            )

        share_url, share_caption = split_leading_url(raw)
        if share_url:
            did = await web_ctrl.create_moments_share_draft(url=share_url, text=share_caption, auto_resolve=True)
            slink = web_ctrl.moments_share_link(did, bot_username=bot_uname)
            return await _reply(
                f"点击下方按钮在朋友圈发布页中预览并发表：\n<code>{escape_html(_short(share_url, 80))}</code>",
                buttons=[[Button.url("📸 分享链接到朋友圈", slink)]],
            )

        if raw.isdigit() and len(raw) >= 10:
            link = web_ctrl.moments_link(moment_id=raw, bot_username=bot_uname)
            return await _reply(_MOMENTS_OPEN_PROMPT, buttons=[[Button.url("查看朋友圈动态", link)]])

        if low in _SELF_TOKENS:
            if not self.self_wxid:
                return await _reply("⚠️ 暂时无法获取你的微信账号 ID，请稍后重试。")
            link = web_ctrl.moments_link(author=self.self_wxid, bot_username=bot_uname)
            return await _reply(_MOMENTS_OPEN_PROMPT, buttons=[[Button.url("我的朋友圈", link)]])

        if raw.startswith("wxid_"):
            name = await self.person_name(raw)
            link = web_ctrl.moments_link(author=raw, bot_username=bot_uname)
            return await _reply(_MOMENTS_OPEN_PROMPT, buttons=[[Button.url(f"{_short(name, 24)}的朋友圈", link)]])

        await self.core.refresh_contacts_if_empty()
        ranked = search_contacts_ranked(list(self.core._contacts.values()), raw, limit=8)
        cands = [
            c
            for c in ranked
            if isinstance(c, dict)
            and c.get("wxid")
            and _is_ordinary_wx_friend(str(c["wxid"]))
            and not c.get("is_group")
            and not c.get("is_official_account")
        ]
        if not cands:
            return await _reply(
                f"没有找到匹配「<b>{escape_html(raw)}</b>」的微信好友。\n\n"
                "发送 <code>/moments</code> 打开朋友圈时间线，或换个好友备注/昵称/拼音首字母重试。"
            )
        if len(cands) == 1:
            cid = str(cands[0]["wxid"])
            cname = str(cands[0].get("remark") or cands[0].get("display_name") or cands[0].get("nickname") or cid)
            link = web_ctrl.moments_link(author=cid, bot_username=bot_uname)
            return await _reply(_MOMENTS_OPEN_PROMPT, buttons=[[Button.url(f"{_short(cname, 22)}的朋友圈", link)]])

        buttons = []
        for c in cands:
            cid = str(c["wxid"])
            cname = str(c.get("remark") or c.get("display_name") or c.get("nickname") or cid)
            link = web_ctrl.moments_link(author=cid, bot_username=bot_uname)
            buttons.append([Button.url(f"{_short(cname, 22)}的朋友圈", link)])
        return await _reply(f"找到 {len(cands)} 位匹配「<b>{escape_html(raw)}</b>」的好友：", buttons=buttons)

    async def _handle_bridged_chat_command(
        self,
        *,
        raw: str,
        chat_id: int,
        topic_id: int,
        reply_to_msg_id: int | None,
        bot_uname: str,
        reply_fn: Any,
    ) -> str:
        web_ctrl = self.web
        assert web_ctrl is not None

        direct_url, direct_caption = split_leading_url(raw)
        if direct_url:
            did = await web_ctrl.create_moments_share_draft(url=direct_url, text=direct_caption, auto_resolve=True)
            slink = web_ctrl.moments_share_link(did, bot_username=bot_uname)
            return await reply_fn(
                f"点击下方按钮在朋友圈发布页中预览并发表：\n<code>{escape_html(_short(direct_url, 80))}</code>",
                buttons=[[Button.url("📸 分享链接到朋友圈", slink)]],
            )

        if reply_to_msg_id:
            snippet = self.core._msg_snippets.get((chat_id, reply_to_msg_id))
            replied_text = snippet[1] if snippet else ""
            if not replied_text and hasattr(self.core.bot, "get_messages"):
                with contextlib.suppress(Exception):
                    msgs = await self.core.bot.get_messages(chat_id, ids=[reply_to_msg_id])
                    if msgs and msgs[0] is not None:
                        replied_text = str(getattr(msgs[0], "raw_text", "") or getattr(msgs[0], "message", "") or "")
            share_url = extract_first_http_url(replied_text)
            if not share_url:
                return await reply_fn("这条消息不包含可分享的网页或公众号文章链接。")
            first_line = replied_text.splitlines()[0].strip() if replied_text else ""
            title = first_line if (first_line and not first_line.startswith(("http://", "https://"))) else ""
            did = await web_ctrl.create_moments_share_draft(
                url=share_url,
                title=title,
                text=raw,
                auto_resolve=not bool(title),
            )
            slink = web_ctrl.moments_share_link(did, bot_username=bot_uname)
            preview = _fmt_wx_html(_short(title, 60)) if title else f"<code>{escape_html(_short(share_url, 60))}</code>"
            return await reply_fn(
                f"已准备好分享卡片：{preview}\n点击下方按钮在朋友圈发布页中配文并发表：",
                buttons=[[Button.url("📸 转发到朋友圈", slink)]],
            )

        wx_thread = (
            self.core.store.thread_for_topic(chat_id, topic_id)
            if topic_id > 0
            else (self.core.store.thread_for_chat(chat_id) or self.core.store.thread_for_topic_group(chat_id))
        )
        if not wx_thread:
            link = web_ctrl.moments_link(bot_username=bot_uname)
            return await reply_fn(_MOMENTS_OPEN_PROMPT, buttons=[[Button.url("📸 朋友圈", link)]])
        if is_group_wxid(wx_thread):
            return await reply_fn(
                "👥 这是微信群聊，没有群朋友圈。请私聊机器人发送 <code>/moments</code> 打开朋友圈，"
                "或在群里回复链接/公众号文章消息发送 <code>/pyq</code> 转发到朋友圈。"
            )
        name = await self.person_name(wx_thread)
        link = web_ctrl.moments_link(author=wx_thread, bot_username=bot_uname)
        return await reply_fn(_MOMENTS_OPEN_PROMPT, buttons=[[Button.url(f"{_short(name, 24)}的朋友圈", link)]])
