"""Owner bot commands & interactive inline pickers (`/find`, `/open`, `/chats`, `/wx`, `/members`, `/rename`, `/avatar`, `/link`, `/addsticker`, etc.)."""
from __future__ import annotations

import contextlib
import io
import logging
import secrets
from collections import OrderedDict
from typing import TYPE_CHECKING, Any

from telethon import Button
from telethon.tl import types

from .client import format_wechatd_unreachable_notice, is_wechatd_unreachable_error
from .commands_forums import LINKMANY_CALLBACK_SUBPREFIX, ForumCommandsMixin
from .formatting import escape_html, format_telegram_jump_url
from .login import NUMPAD_PREFIX, WX_AUTH_CALLBACK_PREFIX
from .pinyin import match_contact_score, search_contacts_ranked
from .webapp.contacts_ctrl import (
    format_contact_added_at_zh,
    format_contact_region_zh,
    format_contact_source_zh,
)

if TYPE_CHECKING:
    from .core import BridgeCore

log = logging.getLogger(__name__)

UI_CALLBACK_PREFIX = "wxui:"
_TG_PAGE_CHAR_CAP = 3600

PRIVATE_BOT_COMMANDS: tuple[tuple[str, str], ...] = (
    ("contacts", "打开微信通讯录 Mini App（别名 /txl）"),
    ("moments", "浏览与发表微信朋友圈 Mini App（别名 /pyq）"),
    ("menu", "显示或隐藏输入框下方的朋友圈/通讯录快捷按钮"),
    ("revoke_web", "一键吊销并轮换 WebView 签名链接（/revoke_web all 含历史记录）"),
    ("find", "搜索微信联系人/群聊（支持拼音首字母）并一键打开会话"),
    ("open", "主动为好友或微信群创建/打开 Telegram 会话"),
    ("chats", "查看已绑定的微信会话列表与跳转链接"),
    ("login", "微信扫码 / TG个人号 (/login tg)"),
    ("status", "查看微信守护进程、虚拟声卡与队列状态"),
    ("screen", "实时截取 Linux 微信虚拟桌面 PNG 排障"),
    ("vnc", "查看 noVNC 本地 SSH 隧道安全访问命令"),
    ("mode", "查看或切换 groups / topics 路由模式"),
    ("linkmany", "多选批量勾选联系人/群聊绑定到主话题群"),
    ("tomain", "将指定会话迁入 Main 主话题群"),
    ("toarchive", "将指定会话归档至默认 Archive 话题群"),
    ("togroup", "topics 模式下将指定会话拆出为独立群组"),
    ("totopic", "topics 模式下将独立群会话迁回话题"),
    ("sync", "批量同步所有已绑定会话的微信备注/群名与头像"),
    ("addsticker", "回复表情/图片收藏到专属 Telegram 贴纸包"),
    ("help", "查看完整命令帮助"),
)

GROUP_BOT_COMMANDS: tuple[tuple[str, str], ...] = (
    ("info", "打开当前好友资料 Mini App 或查看微信会话详情"),
    ("wx", "查看当前群/话题绑定的微信会话详情"),
    ("contacts", "打开微信通讯录 Mini App（别名 /txl）"),
    ("pyq", "查看好友朋友圈或回复链接消息转发到朋友圈"),
    ("members", "列出微信群成员（点击即可复制 @昵称）"),
    ("pat", "回复消息拍一拍对方（单聊可直接发送 /pat）"),
    ("recall", "回复自己发出的消息撤回对应微信消息"),
    ("addsticker", "回复表情/图片收藏到专属 Telegram 贴纸包"),
    ("rename", "同步最新微信备注/群名为当前群或话题标题"),
    ("avatar", "重新拉取微信头像同步为当前独立群头像"),
    ("link", "绑定或交互式选择要绑定的微信会话"),
    ("linkmany", "多选批量勾选微信会话绑定到当前或主话题群"),
    ("unlink", "解除当前群或话题的微信绑定"),
    ("tomain", "将当前或指定会话迁入 Main 主话题群"),
    ("toarchive", "将当前或指定会话归档回 Archive 话题群"),
    ("togroup", "topics 模式下将当前或指定会话拆出为独立群组"),
    ("totopic", "topics 模式下将当前或指定独立群迁回话题"),
    ("mainforum", "将当前开启话题的超级群设为 Main 主话题群"),
    ("forum", "将当前开启话题的超级群设为默认/Archive 话题群"),
    ("oaforum", "将当前话题超级群设为公众号 (gh_*) 聚合群"),
    ("help", "查看命令帮助"),
)

HELP_TEXT = """🤖 <b>wechat-linux-tg 桥接命令</b>

<b>📒 导航、通讯录、朋友圈与会话</b>
• /contacts — 打开仿微信通讯录 Mini App 浏览好友、群聊、标签、企微、公众号与新朋友（别名 /txl）
• /moments [好友|me|动态ID|help] — 打开微信朋友圈 Mini App 浏览或发动态（别名 /pyq）
• /menu [off] — 在 Bot 私聊输入框下方显示或隐藏「朋友圈 / 通讯录」常驻 Mini App 快捷按钮
• /revoke_web [all] — 轮换签名秘钥，立即作废已泄露的朋友圈/通讯录 WebView 链接（加 <code>all</code> 连同历史合并聊天记录页一并作废）
• /pyq https://... [配文] — 分享链接/公众号文章到朋友圈（群/话题内也可直接回复链接发送 <code>/pyq</code>）
• /find [关键词] — 搜索联系人/群聊（支持拼音首字母如 <code>zs</code>），一键打开会话（别名 /search）
• /open &lt;关键词|wxid&gt; — 主动为未发来消息的好友/群创建 Telegram 群或话题
• /chats [关键词] — 查看所有已绑定会话与直达链接（别名 /list）
• /info / /wx — 在已绑定群/话题内打开好友资料 Mini App 或查看完整微信资料与原始 ID
• /members [关键词] — 在微信群内列出群成员，点击复制 <code>@昵称</code>（别名 /at）

<b>🔗 绑定、外观与特色</b>
• /link [关键词|wxid] — 在群/话题内交互式点选或直接绑定微信会话（topics 模式下在独立群内绑定会自动同步头像并关闭旧话题）
• /linkmany [关键词] — 多选批量勾选微信好友/群聊一键迁入 Main 主话题群（或当前所在话题超级群）
• /unlink — 解除当前群组或话题绑定
• /tomain [关键词|wxid] — 将当前话题或指定会话迁入 Main 主话题群（关闭旧 Archive 话题保留历史）
• /toarchive [关键词|wxid] — 将当前话题或指定会话归档至默认 Archive 话题群（公众号归档回 oaforum）
• /togroup [关键词|wxid] — topics 模式下按需将当前话题或指定会话自动创建为独立群组（关闭原话题保留历史）
• /totopic [关键词|wxid] — topics 模式下将独立群会话迁回默认话题群（公众号回 oaforum）
• /rename — 刷新当前群/话题标题为最新微信备注或群名（别名 /title）
• /avatar — 刷新当前独立群的微信头像
• /sync — 批量同步全部已绑定会话的标题与头像
• /recall — 回复自己发出的消息撤回微信消息（直接删单条消息也会自动联动撤回；编辑文本自动撤回重发）
• /pat — 回复某人消息触发微信原生「拍一拍」（单聊可直接发送，也可给消息点 👋 表情触发）
• /addsticker [包名] [Emoji] — 回复表情/图片收藏到 Telegram 贴纸包
• <i>提示：群/话题内以 <code>//</code> 开头的消息仅作内部备忘，不会发往微信</i>

<b>⚙️ 登录与运维</b>
• /login [tg] [qr] — 获取微信二维码/重登；<code>tg</code> 登录个人号
• /mode [groups|topics] — 查看或切换独立群 / 话题模式
• /mainforum [off] — 在话题超级群内设为 Main 主话题群（核心会话开启通知）
• /forum — 在话题超级群内设为默认/Archive 话题群（建议静音兜底其余会话）
• /oaforum [off] — 在话题超级群内设为公众号 (<code>gh_*</code>) 聚合群
• /status — 查看 wechatd 状态、虚拟声卡与绑定统计
• /screen — 实时截取 Linux 微信虚拟桌面 PNG 排障
• /vnc — 获取 noVNC 本地 SSH 端口转发访问命令
• /help — 显示此帮助"""


def _looks_like_raw_wxid(token: str) -> bool:
    s = (token or "").strip()
    if not s or " " in s:
        return False
    return s.startswith(("wxid_", "gh_")) or s.endswith(("@chatroom", "@openim", "@im.chatroom")) or s == "filehelper"


def _contact_badge(contact: dict[str, Any]) -> str:
    wxid = str(contact.get("wxid") or "")
    if contact.get("is_group") or wxid.endswith("@chatroom"):
        return "👥"
    if contact.get("is_official_account") or wxid.startswith("gh_"):
        return "📰"
    return "👤"


def _build_simple_webview_button(text: str, url: str) -> Any:
    """Build a Telethon Reply Keyboard WebApp button compatible with both 1.46+ and legacy schemas."""
    btn_type_cls = getattr(types, "ButtonTypeSimpleWebView", None)
    if btn_type_cls is not None:
        return types.KeyboardButton(text=text, type=btn_type_cls(url=url))
    legacy_cls = getattr(types, "KeyboardButtonSimpleWebView", None)
    if legacy_cls is not None:
        return legacy_cls(text=text, url=url)
    raise RuntimeError("Installed Telethon version does not support simple webview keyboard buttons")


def build_miniapp_reply_keyboard(moments_url: str, directory_url: str) -> types.ReplyKeyboardMarkup:
    """Build a persistent single-row ReplyKeyboardMarkup with Moments & Contacts Mini App buttons."""
    return types.ReplyKeyboardMarkup(
        rows=[
            types.KeyboardButtonRow(
                buttons=[
                    _build_simple_webview_button("📸 朋友圈", moments_url),
                    _build_simple_webview_button("📒 通讯录", directory_url),
                ]
            )
        ],
        resize=True,
        persistent=True,
    )


class CommandRouter(ForumCommandsMixin):
    """Routes slash commands and interactive picker callbacks from Telegram owner to BridgeCore."""

    def __init__(self, core: BridgeCore) -> None:
        self.core = core
        self._ui_tokens: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._ui_tokens_cap = 300

    def _is_owner(self, sender_id: int) -> bool:
        owner = self.core.store.owner
        if owner is None:
            return not self.core.pairing.active
        return int(sender_id) == int(owner)

    def _register_ui_token(self, payload: dict[str, Any]) -> str:
        tok = secrets.token_hex(6)
        self._ui_tokens[tok] = payload
        while len(self._ui_tokens) > self._ui_tokens_cap:
            self._ui_tokens.popitem(last=False)
        return f"{UI_CALLBACK_PREFIX}{tok}"

    async def handle_command(
        self,
        *,
        text: str,
        chat_id: int,
        sender_id: int,
        topic_id: int = 0,
        is_private: bool = True,
        is_forum: bool = False,
        cmd_msg_id: int = 0,
        reply_to_msg_id: int | None = None,
        reply_media_bytes: bytes | None = None,
        reply_media_mime: str = "",
    ) -> str | None:
        """Dispatch a slash command. Returns text reply (also sent via bot)."""
        raw = (text or "").strip()
        if not raw.startswith("/"):
            return None

        parts = raw.split(maxsplit=1)
        cmd_token = parts[0].split("@", 1)[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        # Security pairing gate when bridge has no owner and pairing guard is active
        if self.core.store.owner is None and self.core.pairing.active:
            if not is_private:
                return None
            if cmd_token == "/login":
                return await self._handle_pairing_attempt(arg=arg, chat_id=chat_id, sender_id=sender_id)
            if cmd_token in ("/start", "/help"):
                return await self._reply(
                    chat_id,
                    "🔐 <b>桥接尚未完成安全配对</b>\n"
                    "请查看服务器日志中的一次性配对码，发送：\n"
                    "<code>/login 配对码</code>",
                )
            return None

        if cmd_token == "/start":
            return await self._cmd_start(chat_id=chat_id, sender_id=sender_id, is_private=is_private)

        if not self._is_owner(sender_id):
            return None

        if cmd_token in ("/moments", "/pyq"):
            return await self.core.moments.handle_command(
                arg=arg,
                chat_id=chat_id,
                topic_id=topic_id,
                is_private=is_private,
                reply_to_msg_id=reply_to_msg_id,
            )

        if cmd_token == "/addsticker":
            res = await self.core.handle_addsticker_command(
                arg=arg,
                tg_chat=chat_id,
                cmd_msg_id=cmd_msg_id,
                tg_topic=topic_id,
                reply_to_msg_id=reply_to_msg_id,
                reply_media_bytes=reply_media_bytes,
                reply_media_mime=reply_media_mime,
            )
            return str(res.get("status") or "ok")

        if cmd_token == "/pat":
            if is_private:
                return await self._reply(
                    chat_id,
                    "请在已绑定微信会话的群组或话题内回复对方消息发送 <code>/pat</code>（单聊会话内可直接发送 <code>/pat</code>，或给对方消息贴 👋 表情）。",
                    topic_id=topic_id,
                )
            pat_res = await self.core.handle_pat_command(
                tg_chat=chat_id,
                cmd_msg_id=cmd_msg_id,
                tg_topic=topic_id,
                reply_to_msg_id=reply_to_msg_id,
                side="bot" if not self.core.user_ready else "user",
            )
            return str(pat_res.get("status") or "ok")

        if cmd_token == "/cancel" and is_private:
            if await self.core.tg_login.cancel_active():
                return await self._reply(chat_id, "已取消 Telegram 个人号登录。")
            consumed = await self.core.handle_private_friend_remark_input(
                sender_id=sender_id,
                chat_id=chat_id,
                text="/cancel",
            )
            if consumed:
                return "cancelled"

        handlers = {
            "/help": self._cmd_help,
            "/menu": self._cmd_menu,
            "/keyboard": self._cmd_menu,
            "/revoke_web": self._cmd_revoke_web,
            "/login": self._cmd_login,
            "/wxlogin": self._cmd_wxlogin,
            "/screen": self._cmd_screen,
            "/vnc": self._cmd_vnc,
            "/status": self._cmd_status,
            "/search": self._cmd_search,
            "/find": self._cmd_find,
            "/contacts": self._cmd_contacts,
            "/txl": self._cmd_contacts,
            "/open": self._cmd_open,
            "/chats": self._cmd_chats,
            "/list": self._cmd_chats,
            "/info": self._cmd_info,
            "/wx": self._cmd_wx,
            "/members": self._cmd_members,
            "/at": self._cmd_members,
            "/rename": self._cmd_rename,
            "/title": self._cmd_rename,
            "/avatar": self._cmd_avatar,
            "/mode": self._cmd_mode,
            "/mainforum": self._cmd_mainforum,
            "/forum": self._cmd_forum,
            "/oaforum": self._cmd_oaforum,
            "/link": self._cmd_link,
            "/linkmany": self._cmd_linkmany,
            "/unlink": self._cmd_unlink,
            "/tomain": self._cmd_tomain,
            "/toarchive": self._cmd_toarchive,
            "/togroup": self._cmd_togroup,
            "/totopic": self._cmd_totopic,
            "/recall": self._cmd_recall_private_hint,
            "/revoke": self._cmd_recall_private_hint,
            "/sync": self._cmd_sync,
        }
        handler = handlers.get(cmd_token)
        if handler is None:
            return None

        return await handler(
            arg=arg,
            chat_id=chat_id,
            sender_id=sender_id,
            topic_id=topic_id,
            is_private=is_private,
            is_forum=is_forum,
            cmd_msg_id=cmd_msg_id,
        )

    async def handle_ui_callback(
        self,
        callback_data: str | bytes,
        *,
        sender_id: int | None,
        chat_id: int,
        msg_id: int,
        ack_fn: Any = None,
    ) -> dict[str, Any]:
        """Handle interactive inline button clicks (`wxui:<token>`)."""
        raw = callback_data.decode("utf-8", errors="ignore") if isinstance(callback_data, bytes) else str(callback_data)
        if not raw.startswith(UI_CALLBACK_PREFIX):
            return {"status": "ignored", "toast": ""}

        sub_raw = raw[len(UI_CALLBACK_PREFIX) :].strip()
        if sub_raw.startswith(LINKMANY_CALLBACK_SUBPREFIX):
            return await self._handle_linkmany_callback(
                sub_raw[len(LINKMANY_CALLBACK_SUBPREFIX) :],
                sender_id=sender_id,
                chat_id=chat_id,
                msg_id=msg_id,
                ack_fn=ack_fn,
            )

        if sender_id is None or not self._is_owner(int(sender_id)):
            return {"status": "forbidden", "toast": "⛔ 无权操作此面板"}

        tok = raw[len(UI_CALLBACK_PREFIX) :].strip()
        payload = self._ui_tokens.get(tok)
        if not payload:
            return {"status": "expired", "toast": "⚠️ 该选择面板已过期，请重新发送命令"}

        action = str(payload.get("action") or "")
        if action == "cancel":
            self._ui_tokens.pop(tok, None)
            await self._edit_or_send(chat_id, msg_id, "已取消操作。")
            return {"status": "cancelled", "toast": "已取消"}

        if action == "open":
            wxid = str(payload.get("wxid") or "").strip()
            self._ui_tokens.pop(tok, None)
            text, buttons = await self._open_wxid_and_format(wxid)
            await self._edit_or_send(chat_id, msg_id, text, buttons=buttons)
            return {"status": "opened", "toast": "✅ 会话已就绪", "wxid": wxid}

        if action == "link":
            wxid = str(payload.get("wxid") or "").strip()
            target_chat = int(payload.get("chat_id") or chat_id)
            target_topic = int(payload.get("topic_id") or 0)
            self._ui_tokens.pop(tok, None)
            bound_text = await self._bind_chat_or_topic(wxid=wxid, chat_id=target_chat, topic_id=target_topic)
            await self._edit_or_send(chat_id, msg_id, bound_text)
            return {"status": "linked", "toast": "✅ 绑定成功", "wxid": wxid}

        if action == "togroup":
            wxid = str(payload.get("wxid") or "").strip()
            invoke_chat = int(payload.get("chat_id") or chat_id)
            invoke_topic = int(payload.get("topic_id") or 0)
            self._ui_tokens.pop(tok, None)
            text, buttons, close_after = await self._execute_togroup(
                wxid,
                invoke_chat_id=invoke_chat,
                invoke_topic_id=invoke_topic,
            )
            await self._edit_or_send(chat_id, msg_id, text, buttons=buttons)
            if close_after is not None:
                await self.core._close_forum_topic(close_after[0], close_after[1])
            return {"status": "togroup", "toast": "✅ 已拆出独立群", "wxid": wxid}

        if action == "totopic":
            wxid = str(payload.get("wxid") or "").strip()
            invoke_chat = int(payload.get("chat_id") or chat_id)
            invoke_topic = int(payload.get("topic_id") or 0)
            self._ui_tokens.pop(tok, None)
            text, buttons = await self._execute_totopic(
                wxid,
                invoke_chat_id=invoke_chat,
                invoke_topic_id=invoke_topic,
            )
            await self._edit_or_send(chat_id, msg_id, text, buttons=buttons)
            return {"status": "totopic", "toast": "✅ 已迁回话题", "wxid": wxid}

        if action in ("tomain", "toarchive"):
            wxid = str(payload.get("wxid") or "").strip()
            invoke_chat = int(payload.get("chat_id") or chat_id)
            invoke_topic = int(payload.get("topic_id") or 0)
            tier = "main" if action == "tomain" else "archive"
            self._ui_tokens.pop(tok, None)
            text, buttons, close_after = await self._execute_forum_tier_move(
                wxid,
                tier=tier,
                invoke_chat_id=invoke_chat,
                invoke_topic_id=invoke_topic,
            )
            await self._edit_or_send(chat_id, msg_id, text, buttons=buttons)
            if close_after is not None:
                await self.core._close_forum_topic(close_after[0], close_after[1])
            toast_msg = "✅ 已迁入主群" if tier == "main" else "✅ 已归档"
            return {"status": action, "toast": toast_msg, "wxid": wxid}

        return {"status": "unknown", "toast": ""}

    async def _edit_or_send(
        self,
        chat_id: int,
        msg_id: int,
        text: str,
        *,
        buttons: list[list[Any]] | None = None,
    ) -> None:
        edit_fn = getattr(self.core.bot, "edit_message", None)
        if callable(edit_fn) and msg_id > 0:
            try:
                await edit_fn(chat_id, msg_id, text, buttons=buttons, parse_mode="html")
                return
            except Exception:
                log.debug("edit_message failed; falling back to send_message", exc_info=True)
        await self.core.bot.send_message(chat_id, text, buttons=buttons, parse_mode="html")

    async def _reply(
        self,
        chat_id: int,
        text: str,
        *,
        topic_id: int = 0,
        buttons: Any = None,
    ) -> str:
        kwargs: dict[str, Any] = {"parse_mode": "html"}
        if topic_id > 0:
            kwargs["reply_to"] = topic_id
        if buttons is not None and buttons != []:
            kwargs["buttons"] = buttons
        await self.core.bot.send_message(chat_id, text, **kwargs)
        return text

    def _miniapp_reply_keyboard(self) -> types.ReplyKeyboardMarkup | None:
        urls = self.core.reader.miniapp_keyboard_urls()
        if not urls:
            return None
        return build_miniapp_reply_keyboard(urls[0], urls[1])

    def _onboarding_buttons(self) -> list[list[Any]]:
        rows: list[list[Any]] = []
        if not self.core.config.bot_only and not self.core.user_ready:
            rows.append([Button.inline("📷 扫码登录 Telegram 个人号（推荐）", f"{NUMPAD_PREFIX}qr")])
            rows.append([Button.inline("🔢 数字键盘登录 Telegram 个人号", f"{NUMPAD_PREFIX}phone")])
            rows.append([Button.inline("📱 跳过，直接扫码登录微信", f"{WX_AUTH_CALLBACK_PREFIX}manual")])
        else:
            rows.append([Button.inline("📱 扫码登录微信", f"{WX_AUTH_CALLBACK_PREFIX}manual")])
        return rows

    async def _handle_pairing_attempt(self, *, arg: str, chat_id: int, sender_id: int) -> str:
        ok, notice = self.core.pairing.verify(arg, sender_id=sender_id)
        if not ok:
            return await self._reply(chat_id, notice)
        self.core.store.owner = sender_id
        self.core.store.set("greeted", "1")
        if self.core.config.bot_only:
            next_step = (
                "点击下方按钮或发送 <code>/login</code> 获取微信二维码；"
                "推荐创建两个开启话题的超级群（将机器人设为管理员并开启管理话题权限），"
                "分别在群内发送 <code>/mainforum</code> 与 <code>/forum</code> 启用双群分流。"
            )
        elif not self.core.user_ready:
            next_step = "点击下方按钮（或发送 <code>/login tg qr</code> / <code>/login tg</code>）登录 Telegram 个人号，随后扫码登录微信。"
        else:
            next_step = "点击下方按钮或发送 <code>/login</code> 获取微信二维码完成登录。"
        msg = (
            f"{notice}\n"
            f"👋 已绑定主人账号：<code>{sender_id}</code>（当前模式：<code>{self.core.mode}</code>）\n"
            f"{next_step}"
        )
        out = await self._reply(chat_id, msg, buttons=self._onboarding_buttons())
        kb = self._miniapp_reply_keyboard()
        if kb is not None:
            await self._reply(
                chat_id,
                "⌨️ 底部快捷按钮已就绪：点击输入框下方的「📸 朋友圈」或「📒 通讯录」即可直达 Mini App（发 <code>/menu off</code> 可隐藏）。",
                buttons=kb,
            )
        return out

    async def _cmd_start(self, *, chat_id: int, sender_id: int, is_private: bool) -> str:
        if self.core.store.owner is None and is_private:
            self.core.store.owner = sender_id
        if not self._is_owner(sender_id):
            return ""
        self.core.store.set("greeted", "1")
        mode = self.core.mode
        if self.core.config.bot_only:
            tg_line = "• TG 接入模式：<code>HTTP Bot API（免 API_ID）</code>"
            need_onboarding = not bool(self.core.store.get("self_wxid"))
        else:
            tg_badge = "✅ 已登录" if self.core.user_ready else "⏳ 未登录"
            tg_line = f"• Telegram 个人号：{tg_badge}"
            need_onboarding = not self.core.user_ready or not bool(self.core.store.get("self_wxid"))
        wx_badge = "✅ 已绑定" if self.core.store.get("self_wxid") else "⏳ 待扫码"
        msg = (
            "👋 <b>wechat-linux-tg 已就绪</b>\n"
            f"• 路由模式：<code>{mode}</code>\n"
            f"{tg_line}\n"
            f"• 微信账号：{wx_badge}\n"
            "发送 /login 扫码登录微信，/find 搜索联系人，/status 查看状态，/help 查看全部命令。"
        )
        inline_buttons = self._onboarding_buttons() if (is_private and need_onboarding) else None
        kb = self._miniapp_reply_keyboard() if is_private else None
        if inline_buttons is not None:
            out = await self._reply(chat_id, msg, buttons=inline_buttons)
            if kb is not None:
                await self._reply(
                    chat_id,
                    "⌨️ 底部快捷按钮已就绪：点击输入框下方的「📸 朋友圈」或「📒 通讯录」即可直达 Mini App（发 <code>/menu off</code> 可隐藏）。",
                    buttons=kb,
                )
            return out
        return await self._reply(chat_id, msg, buttons=kb)

    async def _cmd_menu(
        self,
        *,
        arg: str,
        chat_id: int,
        topic_id: int = 0,
        is_private: bool = True,
        **_kw: Any,
    ) -> str:
        if not is_private or chat_id < 0:
            return await self._reply(
                chat_id,
                "ℹ️ 输入框下方的 Mini App 快捷按钮仅支持在机器人私聊中使用。",
                topic_id=topic_id,
            )
        sub = arg.strip().lower()
        if sub in ("off", "hide", "close", "0"):
            return await self._reply(
                chat_id,
                "✅ 已隐藏输入框下方的快捷按钮，随时发送 <code>/menu</code> 可重新显示。",
                buttons=types.ReplyKeyboardHide(),
            )
        kb = self._miniapp_reply_keyboard()
        if kb is None:
            if self.core.reader.enabled:
                return await self._reply(
                    chat_id,
                    "ℹ️ 输入框下方的 Mini App 快捷按钮要求 <code>bridge.web_app_url</code> 使用 <b>HTTPS</b> 地址。",
                )
            return await self._reply(
                chat_id,
                "ℹ️ 输入框下方的 Mini App 快捷按钮需要先在 <code>config.toml</code> 配置公网 HTTPS 的 <code>bridge.web_app_url</code>。",
            )
        return await self._reply(
            chat_id,
            "⌨️ <b>已显示底部 Mini App 快捷按钮</b>\n点击输入框下方的「📸 朋友圈」或「📒 通讯录」即可直接进入 Mini App（发 <code>/menu off</code> 可隐藏，发 <code>/revoke_web</code> 可随时吊销旧链接）。",
            buttons=kb,
        )

    async def _cmd_revoke_web(
        self,
        *,
        arg: str,
        chat_id: int,
        topic_id: int = 0,
        is_private: bool = True,
        **_kw: Any,
    ) -> str:
        sub = arg.strip().lower()
        rotate_all = sub in ("all", "history", "full", "*")
        self.core.store.rotate_webview_sig_salt()
        if rotate_all:
            self.core.store.rotate_history_sig_salt()
            scope_note = "• 已同步作废所有历史合并转发聊天记录（<code>/history/*</code>）旧链接。"
        else:
            scope_note = "• 群/话题内的历史合并聊天记录按钮仍保持可用（如需一并吊销请发 <code>/revoke_web all</code>）。"

        kb = self._miniapp_reply_keyboard() if (is_private and chat_id > 0) else None
        kb_note = "\n• 已为你自动刷新私聊底部的「朋友圈 / 通讯录」快捷按钮签名。" if kb is not None else ""
        msg = (
            "🔐 <b>已吊销并轮换 WebView 访问凭证</b>\n"
            "• 此前生成的常驻底部键盘链接、朋友圈/通讯录/好友资料签名链接及临时会话票据均已立即失效。\n"
            f"{scope_note}{kb_note}"
        )
        return await self._reply(chat_id, msg, topic_id=topic_id, buttons=kb)

    async def _cmd_help(self, *, chat_id: int, topic_id: int = 0, **_kw: Any) -> str:
        return await self._reply(chat_id, HELP_TEXT, topic_id=topic_id)

    async def _cmd_recall_private_hint(self, *, chat_id: int, topic_id: int = 0, **_kw: Any) -> str:
        if self.core.config.bot_only:
            return await self._reply(
                chat_id,
                "请在已绑定微信会话的群组或话题中，<b>回复</b>要撤回的消息发送 <code>/recall</code>（纯 Bot API 模式下 Telegram 不推送删消息事件）。",
                topic_id=topic_id,
            )
        return await self._reply(
            chat_id,
            "请在已绑定微信会话的群组或话题中，回复要撤回的消息发送 <code>/recall</code>（也可以直接删除该条消息自动联动撤回）。",
            topic_id=topic_id,
        )

    async def _cmd_wxlogin(self, *, chat_id: int, **_kw: Any) -> str:
        res = await self.core.wx_login.trigger_login(chat_id)
        return str(res.get("login_state") or "ok")

    async def _cmd_login(self, *, arg: str, chat_id: int, sender_id: int, **_kw: Any) -> str:
        tokens = [t.lower() for t in arg.split() if t.strip()]
        if (tokens and tokens[0] in ("tg", "telegram", "user")) or tokens == ["qr"]:
            if self.core.config.bot_only:
                return await self._reply(
                    chat_id,
                    "ℹ️ 当前运行在<b>纯 HTTP Bot API 模式</b>（未配置 <code>TG_API_ID</code> / <code>TG_API_HASH</code>），无需也无法登录 Telegram 个人号。\n"
                    "• 直接发送 <code>/login</code> 即可获取<b>微信登录二维码</b>；\n"
                    "• 如需解锁个人号增强功能（自动建独立群、手机自发消息右对齐、删消息联动撤回），请在 <code>.env</code> 补充 <code>TG_API_ID</code> 与 <code>TG_API_HASH</code> 后重启。",
                    buttons=[[Button.inline("📱 扫码登录微信", f"{WX_AUTH_CALLBACK_PREFIX}manual")]],
                )
        if tokens and tokens[0] in ("tg", "telegram", "user"):
            sub = tokens[1] if len(tokens) > 1 else ""
            if not sub and self.core.user_ready:
                return await self._reply(
                    chat_id,
                    "✅ <b>Telegram 个人号已登录</b>\n如需切换或重新登录请点击下方按钮，或直接扫码登录微信。",
                    buttons=[
                        [Button.inline("📱 扫码登录微信", f"{WX_AUTH_CALLBACK_PREFIX}manual")],
                        [Button.inline("🔄 重新登录 Telegram 个人号", f"{NUMPAD_PREFIX}relogin")],
                    ],
                )
            method = (
                "qr"
                if sub == "qr"
                else ("phone" if sub in ("phone", "code", "numpad") else "choose")
            )
            text, _buttons = await self.core.tg_login.start(sender_id, method=method)
            return text
        if tokens == ["qr"]:
            text, _buttons = await self.core.tg_login.start(sender_id, method="qr")
            return text
        res = await self.core.wx_login.trigger_login(chat_id)
        return str(res.get("login_state") or "ok")

    async def _cmd_screen(self, *, chat_id: int, topic_id: int = 0, **_kw: Any) -> str:
        try:
            png_bytes = await self.core.wechat.auth_screen()
        except Exception as exc:
            if is_wechatd_unreachable_error(exc):
                log.warning("wechatd unavailable during /screen: %s", exc)
                return await self._reply(chat_id, format_wechatd_unreachable_notice(exc), topic_id=topic_id)
            return await self._reply(chat_id, f"❌ 获取桌面截图失败：<code>{escape_html(str(exc))}</code>", topic_id=topic_id)
        buf = io.BytesIO(png_bytes)
        buf.name = "wechat_screen.png"
        kwargs: dict[str, Any] = {"caption": "🖥️ 当前 Linux 微信虚拟桌面截图", "parse_mode": "html"}
        if topic_id > 0:
            kwargs["reply_to"] = topic_id
        await self.core.bot.send_file(chat_id, buf, **kwargs)
        return "screen_sent"

    async def _cmd_vnc(
        self,
        *,
        chat_id: int,
        topic_id: int = 0,
        is_private: bool = True,
        **_kw: Any,
    ) -> str:
        if not is_private or chat_id < 0:
            return await self._reply(
                chat_id,
                "🔒 为防止泄露一次性桌面鉴权凭证，请在<b>机器人私聊</b>中发送 <code>/vnc</code> 获取 noVNC 访问链接。",
                topic_id=topic_id,
            )
        port = self.core.config.novnc_port
        vnc_listen = f"127.0.0.1:{port}"
        novnc_token = ""
        try:
            st = await self.core.wechat.status()
            if st.get("vnc_listen"):
                vnc_listen = str(st["vnc_listen"])
            if st.get("novnc_token"):
                novnc_token = str(st["novnc_token"]).strip()
        except Exception:
            pass
        browser_url = (
            f"http://127.0.0.1:{port}/?token={escape_html(novnc_token)}"
            if novnc_token
            else f"http://127.0.0.1:{port}/vnc.html"
        )
        text = (
            "🖥️ <b>noVNC 本地安全访问指引</b>\n"
            f"监听地址：<code>{escape_html(vnc_listen)}</code>（仅绑定本机回环 + 一次性鉴权 Token）\n\n"
            "1. 在本地终端建立 SSH 端口转发：\n"
            f"<code>ssh -L {port}:127.0.0.1:{port} root@&lt;vps&gt;</code>\n\n"
            "2. 浏览器打开：\n"
            f"<code>{browser_url}</code>"
        )
        return await self._reply(chat_id, text, topic_id=topic_id)

    async def _cmd_status(self, *, chat_id: int, topic_id: int = 0, **_kw: Any) -> str:
        try:
            st = await self.core.wechat.status()
            wx_state = str(st.get("login_state") or "unknown")
            wxid = str(st.get("wxid") or "-")
            nick = str(st.get("nickname") or "-")
            db_ready = "✅" if st.get("db_ready") else "⏳"
            ui_depth = int(st.get("ui_queue_depth") or 0)
            vmic_ok = "✅" if st.get("virtual_mic_ready") else "⚠️"
            proxy_mode = str(st.get("proxy_mode") or "direct")
            uptime = int(float(st.get("uptime_sec") or 0))
            wx_block = (
                f"• 微信状态：<code>{escape_html(wx_state)}</code>\n"
                f"• 账号：{escape_html(nick)} (<code>{escape_html(wxid)}</code>)\n"
                f"• SQLCipher DB：{db_ready} | UI 队列：<code>{ui_depth}</code>\n"
                f"• 虚拟麦克风：{vmic_ok}\n"
                f"• 代理模式：<code>{escape_html(proxy_mode)}</code> | 运行时长：<code>{uptime}s</code>"
            )
        except Exception as exc:
            if is_wechatd_unreachable_error(exc):
                wx_block = (
                    "• 微信守护进程：⏳ <b>未连接</b>（<code>wechat-box</code> 可能正在启动/重启或已退出，"
                    "请稍后重试或检查 <code>docker compose ps</code> / <code>docker compose restart wechat-box</code>）"
                )
            else:
                wx_block = f"• 微信守护进程连接失败：<code>{escape_html(str(exc))}</code>"

        store = self.core.store
        threads_n = len(store.list_threads())
        all_topics = store.list_all_topics()
        topic_groups_n = sum(1 for _w, _c, tid, _t, _ts in all_topics if tid == 0)
        topics_n = len(all_topics) - topic_groups_n
        outbox_n = store.outbox_count()
        drop_stats = store.get_outbox_drop_stats()
        drop_line = ""
        if drop_stats:
            drop_line = (
                f"\n• ⚠️ Outbox 历史丢弃：过期 <code>{drop_stats['expired']}</code> | "
                f"溢出 <code>{drop_stats['overflow']}</code>"
            )
        packs_n = len(store.list_sticker_packs())
        if self.core.config.bot_only:
            tg_mode_line = "• TG 接入：<code>HTTP Bot API（免 API_ID）</code>"
        else:
            tg_user_ok = "✅" if self.core.user_ready else "⚠️ 未登录"
            tg_mode_line = f"• TG 个人号：{tg_user_ok}"
        stt_provider = self.core._get_stt_provider()
        raw_stt_prov = str(getattr(self.core.config, "voice_stt_provider", "auto") or "auto").strip().lower()
        if stt_provider is not None and stt_provider.is_configured:
            stt_line = (
                f"• 语音转文字 ({escape_html(stt_provider.display_name)})："
                f"<code>{escape_html(self.core.config.voice_stt_auto)}</code>\n"
            )
        elif raw_stt_prov in ("off", "none", "false", "0", "disabled"):
            stt_line = "• 语音转文字：<code>已关闭</code>\n"
        else:
            stt_line = "• 语音转文字：<code>未配置</code>\n"
        bindings_line = (
            f"• 已绑定群组：<code>{threads_n}</code> | 已绑定话题：<code>{topics_n}</code> | 独立群（topics）：<code>{topic_groups_n}</code>\n"
            if (topic_groups_n > 0 or self.core.mode == "topics")
            else f"• 已绑定群组：<code>{threads_n}</code> | 已绑定话题：<code>{topics_n}</code>\n"
        )
        forum_counts = store.count_topics_by_chat()
        if store.main_forum_chat:
            main_cnt = forum_counts.get(store.main_forum_chat, 0)
            arc_cnt = forum_counts.get(store.forum_chat, 0) if store.forum_chat else 0
            oa_cnt = forum_counts.get(store.oa_forum_chat, 0) if store.oa_forum_chat else 0
            forums_line = (
                f"• Main 群：<code>{store.main_forum_chat}</code> ({main_cnt}) | "
                f"Archive 群：<code>{store.forum_chat or '-'}</code> ({arc_cnt}) | "
                f"OA 群：<code>{store.oa_forum_chat or '-'}</code> ({oa_cnt})\n"
            )
        else:
            forums_line = (
                f"• Forum 群：<code>{store.forum_chat or '-'}</code> | "
                f"OA Forum 群：<code>{store.oa_forum_chat or '-'}</code>\n"
            )
        text = (
            "📊 <b>wechat-linux-tg 状态</b>\n"
            f"{wx_block}\n"
            f"• 路由模式：<code>{self.core.mode}</code>\n"
            f"{tg_mode_line}\n"
            f"{forums_line}"
            f"{bindings_line}"
            f"• 贴纸包自动归集：<code>{self.core.config.sticker_pack_auto}</code>（共 <code>{packs_n}</code> 个包）\n"
            f"{stt_line}"
            f"• Outbox 待重试：<code>{outbox_n}</code> | Cursor：<code>{store.get_wechatd_cursor()}</code>"
            f"{drop_line}"
        )
        return await self._reply(chat_id, text, topic_id=topic_id)

    # --- Contact discovery & navigation (/find, /search, /open, /chats) ---
    async def _load_searchable_contacts(self) -> list[dict[str, Any]]:
        try:
            contacts = await self.core.refresh_contacts()
        except Exception:
            contacts = list(self.core._contacts.values())
        return [
            c
            for c in contacts
            if str(c.get("wxid") or "").strip()
            and str(c.get("wxid") or "").strip() not in self.core.config.skip_threads
        ]

    def _existing_destination(self, wxid: str) -> tuple[int, int] | None:
        store = self.core.store
        hit = store.topic_for_thread(wxid)
        if self.core.mode == "topics" and hit is not None:
            if hit[1] == 0:
                return hit
            oa_forum = store.oa_forum_chat if self.core.config.oa_forum_enabled else None
            if hit[1] > 0 and hit[0] not in (store.forum_chat, oa_forum):
                return hit
        is_oa = wxid.startswith("gh_")
        if is_oa and store.oa_forum_chat and self.core.config.oa_forum_enabled:
            if hit and hit[0] == store.oa_forum_chat:
                return hit
        if self.core.mode == "topics":
            return hit
        chat_id = store.chat_for_thread(wxid)
        return (chat_id, 0) if chat_id is not None else None

    def _build_open_buttons(self, candidates: list[dict[str, Any]], *, max_buttons: int = 8) -> list[list[Any]]:
        rows: list[list[Any]] = []
        for c in candidates[:max_buttons]:
            wxid = str(c.get("wxid") or "")
            name = str(c.get("remark") or c.get("nickname") or wxid)
            badge = _contact_badge(c)
            dest = self._existing_destination(wxid)
            if dest is not None:
                url = format_telegram_jump_url(dest[0], dest[1])
                if url:
                    rows.append([Button.url(f"↗️ 打开 {badge} {name[:28]}", url)])
                    continue
                cb = self._register_ui_token({"action": "open", "wxid": wxid})
                rows.append([Button.inline(f"💬 查看 {badge} {name[:28]}（已绑）", cb)])
            else:
                cb = self._register_ui_token({"action": "open", "wxid": wxid})
                rows.append([Button.inline(f"➕ 创建并打开 {badge} {name[:24]}", cb)])
        return rows

    async def _cmd_search(self, *, arg: str, chat_id: int, topic_id: int = 0, is_private: bool = True, **_kw: Any) -> str:
        kw = arg.strip()
        if not kw:
            return await self._reply(chat_id, "用法：<code>/search 关键词</code>（或发送 <code>/find</code> 浏览联系人）", topic_id=topic_id)
        return await self._run_find(kw=kw, chat_id=chat_id, topic_id=topic_id, is_private=is_private)

    async def _cmd_find(self, *, arg: str, chat_id: int, topic_id: int = 0, is_private: bool = True, **_kw: Any) -> str:
        return await self._run_find(kw=arg.strip(), chat_id=chat_id, topic_id=topic_id, is_private=is_private)

    async def _run_find(self, *, kw: str, chat_id: int, topic_id: int, is_private: bool) -> str:
        contacts = await self._load_searchable_contacts()
        if kw:
            matches = search_contacts_ranked(contacts, kw, limit=15)
        else:
            # Show already-bound contacts first when /find is called with no arguments
            matches = sorted(
                contacts,
                key=lambda c: (
                    0 if self._existing_destination(str(c.get("wxid") or "")) is not None else 1,
                    str(c.get("remark") or c.get("nickname") or c.get("wxid") or ""),
                ),
            )[:15]

        if not matches:
            hint = f"未找到匹配 <code>{escape_html(kw)}</code> 的联系人或群聊（支持汉字、拼音首字母、微信号）。" if kw else "暂无可用微信联系人。"
            return await self._reply(chat_id, hint, topic_id=topic_id)

        title_line = (
            f"🔍 <b>搜索结果</b>（显示前 {len(matches)} 条）："
            if kw
            else f"📒 <b>微信联系人与群聊</b>（显示前 {len(matches)} 条）："
        )
        lines = [title_line]
        for c in matches:
            wxid = str(c.get("wxid") or "")
            name = str(c.get("remark") or c.get("nickname") or wxid)
            nick = str(c.get("nickname") or "")
            badge = _contact_badge(c)
            dest = self._existing_destination(wxid)
            jump = format_telegram_jump_url(dest[0], dest[1]) if dest else None
            sub_nick = f"（{escape_html(nick)}）" if (nick and nick != name) else ""
            link_tag = f' · <a href="{jump}">直达</a>' if jump else (" · 已绑定" if dest else "")
            lines.append(f"{badge} <b>{escape_html(name)}</b>{sub_nick}{link_tag} — <code>/link {escape_html(wxid)}</code>")

        buttons = self._build_open_buttons(matches) if is_private else None
        return await self._reply(chat_id, "\n".join(lines), topic_id=topic_id, buttons=buttons)

    async def _open_wxid_and_format(self, wxid: str) -> tuple[str, list[list[Any]] | None]:
        contact = self.core._contacts.get(wxid)
        if contact is None:
            with_refresh = await self._load_searchable_contacts()
            contact = next((c for c in with_refresh if str(c.get("wxid") or "") == wxid), None)

        is_group = bool(contact.get("is_group")) if contact else wxid.endswith("@chatroom")
        is_oa = bool(contact.get("is_official_account")) if contact else wxid.startswith("gh_")
        name = self.core.contact_display_name(wxid, fallback=wxid)

        try:
            try:
                tg_chat, tg_topic = await self.core.resolve_target(
                    wxid,
                    is_group=is_group,
                    is_official_account=is_oa,
                    fallback_name=name,
                    allow_owner_fallback=False,
                )
            except TypeError:
                tg_chat, tg_topic = await self.core.resolve_target(
                    wxid,
                    is_group=is_group,
                    is_official_account=is_oa,
                    fallback_name=name,
                )
        except Exception as exc:
            return f"❌ 创建/打开会话失败：<code>{escape_html(str(exc))}</code>", None

        resolver = getattr(self.core, "resolve_chat_jump_url", None)
        if callable(resolver):
            jump = await resolver(tg_chat, tg_topic, wx_thread=wxid)
        else:
            jump = format_telegram_jump_url(tg_chat, tg_topic)
        loc_desc = f"话题 <code>{tg_chat}:{tg_topic}</code>" if tg_topic > 0 else f"群组 <code>{tg_chat}</code>"
        text = (
            f"✅ <b>会话已就绪</b>：{escape_html(name)} (<code>{escape_html(wxid)}</code>)\n"
            f"绑定位置：{loc_desc}"
        )
        buttons = [[Button.url("↗️ 打开 Telegram 会话", jump)]] if jump else None
        return text, buttons

    async def _cmd_open(self, *, arg: str, chat_id: int, topic_id: int = 0, **_kw: Any) -> str:
        kw = arg.strip()
        if not kw:
            return await self._reply(
                chat_id,
                "用法：<code>/open 关键词或wxid</code>（支持备注、昵称、拼音首字母）",
                topic_id=topic_id,
            )

        contacts = await self._load_searchable_contacts()
        exact = next((c for c in contacts if str(c.get("wxid") or "").lower() == kw.lower()), None)
        if exact is not None:
            text, buttons = await self._open_wxid_and_format(str(exact["wxid"]))
            return await self._reply(chat_id, text, topic_id=topic_id, buttons=buttons)

        matches = search_contacts_ranked(contacts, kw, limit=8)
        if not matches:
            if _looks_like_raw_wxid(kw):
                text, buttons = await self._open_wxid_and_format(kw)
                return await self._reply(chat_id, text, topic_id=topic_id, buttons=buttons)
            return await self._reply(chat_id, f"未找到匹配 <code>{escape_html(kw)}</code> 的联系人或群聊。", topic_id=topic_id)

        if len(matches) == 1:
            text, buttons = await self._open_wxid_and_format(str(matches[0]["wxid"]))
            return await self._reply(chat_id, text, topic_id=topic_id, buttons=buttons)

        buttons = self._build_open_buttons(matches, max_buttons=8)
        cancel_cb = self._register_ui_token({"action": "cancel"})
        buttons.append([Button.inline("✖️ 取消", cancel_cb)])
        return await self._reply(
            chat_id,
            f"🔍 找到 {len(matches)} 个匹配 <code>{escape_html(kw)}</code> 的会话，请点击要打开的项：",
            topic_id=topic_id,
            buttons=buttons,
        )

    async def _cmd_chats(self, *, arg: str, chat_id: int, topic_id: int = 0, **_kw: Any) -> str:
        kw = arg.strip()
        store = self.core.store
        entries: list[dict[str, Any]] = []
        seen: set[tuple[str, int, int]] = set()

        for wx_thread, tg_chat, title, _created in store.list_threads():
            key = (wx_thread, tg_chat, 0)
            if key not in seen:
                seen.add(key)
                c = self.core._contacts.get(wx_thread) or {"wxid": wx_thread, "nickname": title}
                entries.append({"wxid": wx_thread, "tg_chat": tg_chat, "tg_topic": 0, "title": title, "contact": c})

        for wx_thread, tg_chat, tg_topic, title, _created in store.list_all_topics():
            key = (wx_thread, tg_chat, tg_topic)
            if key not in seen:
                seen.add(key)
                c = self.core._contacts.get(wx_thread) or {"wxid": wx_thread, "nickname": title}
                entries.append({"wxid": wx_thread, "tg_chat": tg_chat, "tg_topic": tg_topic, "title": title, "contact": c})

        if kw:
            filtered = []
            for e in entries:
                cand = {**e["contact"], "wxid": e["wxid"], "display_name": e["title"]}
                if match_contact_score(cand, kw) is not None:
                    filtered.append(e)
            entries = filtered

        if not entries:
            msg = f"没有匹配 <code>{escape_html(kw)}</code> 的已绑定会话。" if kw else "当前还没有任何已绑定的微信会话。发送 <code>/find</code> 或 <code>/open</code> 主动开启聊天。"
            return await self._reply(chat_id, msg, topic_id=topic_id)

        lines = [f"🗂 <b>已绑定微信会话</b>（共 {len(entries)} 个，显示前 30 个）："]
        for e in entries[:30]:
            wxid = e["wxid"]
            c = e["contact"]
            badge = _contact_badge(c)
            title = e["title"] or self.core.contact_display_name(wxid)
            tg_chat_id, tg_top = e["tg_chat"], e["tg_topic"]
            jump = format_telegram_jump_url(tg_chat_id, tg_top)
            kind_tag = self._topic_tier_badge(tg_chat_id, tg_top)
            if jump:
                lines.append(f"• {badge} <a href=\"{jump}\"><b>{escape_html(title)}</b></a> ({kind_tag}) — <code>{escape_html(wxid)}</code>")
            else:
                lines.append(f"• {badge} <b>{escape_html(title)}</b> ({kind_tag} <code>{tg_chat_id}</code>) — <code>{escape_html(wxid)}</code>")
        return await self._reply(chat_id, "\n".join(lines), topic_id=topic_id)

    # --- Address Book & Contact Profile Mini Apps (/contacts, /txl, /info) ---
    async def _cmd_contacts(
        self,
        *,
        arg: str,
        chat_id: int,
        topic_id: int = 0,
        is_private: bool = True,
        **_kw: Any,
    ) -> str:
        kw = arg.strip()
        if kw and kw not in ("main", "requests", "chats_only", "groups", "labels", "oa", "wecom", "blocked"):
            return await self._run_find(kw=kw, chat_id=chat_id, topic_id=topic_id, is_private=is_private)
        if not self.core.reader.enabled:
            return await self._reply(
                chat_id,
                "ℹ️ 通讯录 Mini App 需要配置 <code>bridge.web_app_url</code>（公网 HTTPS 地址）后启用。\n"
                "当前可直接发送 <code>/find 关键词</code> 搜索联系人。",
                topic_id=topic_id,
            )
        tab = kw or "main"
        bot_uname = await self.core._get_bot_username()
        d_url = self.core.reader.build_directory_url(tab=tab, bot_username=bot_uname)
        if not d_url:
            return await self._reply(chat_id, "❌ 无法生成通讯录链接，请检查 WebApp 配置。", topic_id=topic_id)
        return await self._reply(
            chat_id,
            "点击下方按钮在 Mini App 中打开",
            topic_id=topic_id,
            buttons=[[Button.url("📒 通讯录", d_url)]],
        )

    async def _cmd_info(
        self,
        *,
        chat_id: int,
        topic_id: int = 0,
        is_private: bool = True,
        **kw: Any,
    ) -> str:
        if is_private or chat_id > 0:
            return await self._reply(chat_id, "请在已绑定微信会话的群组或话题内发送 <code>/info</code>。", topic_id=topic_id)
        thread_id = self.core.resolve_thread_for_tg(chat_id, topic_id)
        if not thread_id:
            return await self._reply(chat_id, "当前群组/话题尚未绑定微信会话，发送 <code>/link</code> 进行绑定。", topic_id=topic_id)

        c = self.core._contacts.get(thread_id)
        if c is None:
            await self._load_searchable_contacts()
            c = self.core._contacts.get(thread_id) or {}
        is_group = bool(c.get("is_group")) or thread_id.endswith("@chatroom")
        is_oa = bool(c.get("is_official_account")) or thread_id.startswith("gh_")

        if not is_group and not is_oa and self.core.reader.enabled:
            bot_uname = await self.core._get_bot_username()
            c_url = self.core.reader.build_contact_url(thread_id, bot_username=bot_uname)
            if c_url:
                return await self._reply(
                    chat_id,
                    "👤 点击下方按钮在 Mini App 中打开好友资料",
                    topic_id=topic_id,
                    buttons=[[Button.url("👤 好友资料", c_url)]],
                )
        return await self._cmd_wx(chat_id=chat_id, topic_id=topic_id, is_private=is_private, **kw)

    # --- In-group / in-topic inspection & appearance commands -------------
    async def _cmd_wx(self, *, chat_id: int, topic_id: int = 0, is_private: bool = True, **_kw: Any) -> str:
        if is_private or chat_id > 0:
            return await self._reply(chat_id, "请在已绑定微信会话的群组或话题内发送 <code>/wx</code>。", topic_id=topic_id)
        thread_id = self.core.resolve_thread_for_tg(chat_id, topic_id)
        if not thread_id:
            return await self._reply(chat_id, "当前群组/话题尚未绑定微信会话，发送 <code>/link</code> 进行绑定。", topic_id=topic_id)

        c = self.core._contacts.get(thread_id)
        if c is None:
            await self._load_searchable_contacts()
            c = self.core._contacts.get(thread_id) or {}

        is_group = bool(c.get("is_group")) or thread_id.endswith("@chatroom")
        is_oa = bool(c.get("is_official_account")) or thread_id.startswith("gh_")
        kind_label = "👥 微信群聊" if is_group else ("📰 公众号/服务号" if is_oa else "👤 微信联系人")
        disp = self.core.contact_display_name(thread_id)
        remark = str(c.get("remark") or "").strip()
        nick = str(c.get("nickname") or "").strip()
        alias = str(c.get("alias") or "").strip()
        gender = str(c.get("gender") or "").strip()
        region = format_contact_region_zh(c)
        signature = str(c.get("signature") or "").strip()
        description = str(c.get("description") or "").strip()
        source_lbl = format_contact_source_zh(c)
        added_at = format_contact_added_at_zh(c)
        org = str(c.get("organization") or "").strip()
        labels = [str(lb.get("name") or "") for lb in (c.get("labels") or ()) if isinstance(lb, dict) and lb.get("name")]
        bind_loc = f"话题 <code>{chat_id}:{topic_id}</code>" if topic_id > 0 else f"群组 <code>{chat_id}</code>"

        lines = [
            "💬 <b>当前绑定微信会话</b>",
            f"• 类型：{kind_label}",
            f"• 显示名：<b>{escape_html(disp)}</b>",
            f"• 原始 ID：<code>{escape_html(thread_id)}</code>",
        ]
        if remark:
            lines.append(f"• 备注：{escape_html(remark)}")
        if nick and nick != remark:
            lines.append(f"• 昵称：{escape_html(nick)}")
        if alias:
            lines.append(f"• 微信号：<code>{escape_html(alias)}</code>")
        if gender in ("male", "female"):
            lines.append(f"• 性别：{'男' if gender == 'male' else '女'}")
        if region:
            lines.append(f"• 地区：{escape_html(region)}")
        if signature:
            lines.append(f"• 签名：{escape_html(signature[:120])}")
        if description:
            lines.append(f"• 描述：{escape_html(description[:120])}")
        if org:
            lines.append(f"• 企业：{escape_html(org)}")
        if labels:
            lines.append(f"• 标签：{escape_html('、'.join(labels))}")
        if source_lbl:
            lines.append(f"• 来源：{escape_html(source_lbl)}")
        if added_at:
            lines.append(f"• 添加时间：{escape_html(added_at)}")
        if is_group:
            mcount = c.get("member_count")
            if isinstance(mcount, int) and mcount > 0:
                lines.append(f"• 群成员数：{mcount}")
            ann = str(c.get("announcement") or "").strip()
            if ann:
                lines.append(f"• 群公告：{escape_html(ann[:160])}")
        lines.append(f"• TG 绑定：{bind_loc}")

        buttons = None
        if not is_group and not is_oa and self.core.reader.enabled:
            bot_uname = await self.core._get_bot_username()
            btn_row: list[Any] = []
            c_url = self.core.reader.build_contact_url(thread_id, bot_username=bot_uname)
            if c_url:
                btn_row.append(Button.url("👤 好友资料", c_url))
            m_url = self.core.reader.build_moments_url(author=thread_id, bot_username=bot_uname)
            if m_url:
                btn_row.append(Button.url("📸 朋友圈", m_url))
            if btn_row:
                buttons = [btn_row]
        return await self._reply(chat_id, "\n".join(lines), topic_id=topic_id, buttons=buttons)

    async def _cmd_members(self, *, arg: str, chat_id: int, topic_id: int = 0, is_private: bool = True, **_kw: Any) -> str:
        if is_private or chat_id > 0:
            return await self._reply(chat_id, "请在已绑定微信群聊的 Telegram 群组或话题内发送 <code>/members</code>。", topic_id=topic_id)
        thread_id = self.core.resolve_thread_for_tg(chat_id, topic_id)
        if not thread_id:
            return await self._reply(chat_id, "当前群组/话题尚未绑定微信会话，发送 <code>/link</code> 进行绑定。", topic_id=topic_id)
        if not thread_id.endswith("@chatroom"):
            return await self._reply(chat_id, "当前会话不是微信群聊，仅微信群支持查看群成员。", topic_id=topic_id)

        members = await self.core.get_group_members(thread_id, max_age_sec=60.0)
        kw = arg.strip()
        if kw:
            members = search_contacts_ranked(members, kw, limit=500)
        if not members:
            msg = f"未找到匹配 <code>{escape_html(kw)}</code> 的群成员。" if kw else "暂未获取到该群成员列表。"
            return await self._reply(chat_id, msg, topic_id=topic_id)

        item_lines: list[str] = []
        for m in members:
            wxid = str(m.get("wxid") or "").strip()
            contact = self.core._contacts.get(wxid) or {}
            disp = str(m.get("display_name") or m.get("nickname") or contact.get("nickname") or wxid).strip()
            remark = str(contact.get("remark") or "").strip()
            nick = str(m.get("nickname") or contact.get("nickname") or "").strip()
            extras = [x for x in (remark, nick) if x and x != disp]
            extra_str = f"（{escape_html(' · '.join(dict.fromkeys(extras)))}）" if extras else ""
            item_lines.append(f"• <code>@{escape_html(disp)}</code>{extra_str}")

        header = f"👥 <b>群成员</b>（共 {len(members)} 人，点按代码块可复制）：\n"
        pages: list[str] = []
        cur = header
        for ln in item_lines:
            if len(cur) + len(ln) + 1 > _TG_PAGE_CHAR_CAP and cur != header:
                pages.append(cur.rstrip())
                cur = ""
            cur += ln + "\n"
        if cur.strip():
            pages.append(cur.rstrip())

        for page in pages:
            await self._reply(chat_id, page, topic_id=topic_id)
        return pages[0] if pages else header

    async def _cmd_rename(self, *, chat_id: int, topic_id: int = 0, is_private: bool = True, **_kw: Any) -> str:
        if is_private or chat_id > 0:
            return await self._reply(chat_id, "请在已绑定微信会话的群组或话题内发送 <code>/rename</code>。", topic_id=topic_id)
        thread_id = self.core.resolve_thread_for_tg(chat_id, topic_id)
        if not thread_id:
            return await self._reply(chat_id, "当前群组/话题尚未绑定微信会话。", topic_id=topic_id)

        await self._load_searchable_contacts()
        c = self.core._contacts.get(thread_id) or {}
        is_group = bool(c.get("is_group")) or thread_id.endswith("@chatroom")
        new_title = self.core.format_chat_title(thread_id, is_group=is_group)
        lock = self.core._acquire_route_lock(thread_id)
        try:
            async with lock:
                await self.core._edit_chat_title(chat_id, new_title, topic_id=topic_id)
                if topic_id > 0 or self.core.store.topic_for_thread(thread_id) is not None:
                    self.core.store.update_topic_title(thread_id, new_title, reset_custom=True)
                if self.core.store.chat_for_thread(thread_id) is not None:
                    self.core.store.update_title(thread_id, new_title, reset_custom=True)
                self.core.on_binding_updated(thread_id)
            return await self._reply(chat_id, f"✅ 标题已同步为：<b>{escape_html(new_title)}</b>", topic_id=topic_id)
        except Exception as exc:
            return await self._reply(chat_id, f"❌ 更新标题失败：<code>{escape_html(str(exc))}</code>", topic_id=topic_id)
        finally:
            self.core._release_route_lock(thread_id, lock)

    async def _cmd_avatar(self, *, chat_id: int, topic_id: int = 0, is_private: bool = True, **_kw: Any) -> str:
        if is_private or chat_id > 0:
            return await self._reply(chat_id, "请在已绑定微信会话的独立 Telegram 群组内发送 <code>/avatar</code>。", topic_id=topic_id)
        if topic_id > 0:
            return await self._reply(chat_id, "ℹ️ Telegram 话题（Topic）不支持独立自定义群头像，仅独立群组支持同步微信头像。", topic_id=topic_id)
        thread_id = self.core.resolve_thread_for_tg(chat_id, 0)
        if not thread_id:
            return await self._reply(chat_id, "当前群组尚未绑定微信会话。", topic_id=0)
        sync_with_reason = getattr(self.core, "_sync_chat_avatar_with_reason", None)
        if callable(sync_with_reason):
            ok, reason = await sync_with_reason(chat_id, thread_id, force=True)
        else:
            ok = await self.core._sync_chat_avatar(chat_id, thread_id, force=True)
            reason = "updated" if ok else "no_avatar"
        if ok:
            return await self._reply(chat_id, "✅ 已同步最新微信头像。")
        if reason.startswith("rpc_error:"):
            err_detail = escape_html(reason.split(":", 1)[1].strip()[:120] or "RPC error")
            return await self._reply(
                chat_id,
                f"❌ 设置 Telegram 群头像失败：<code>{err_detail}</code>（请检查账号或机器人修改群信息权限）。",
            )
        return await self._reply(chat_id, "⚠️ 暂未获取到可用的微信头像。")

    # --- Routing modes & interactive binding ------------------------------
    async def _cmd_mode(self, *, arg: str, chat_id: int, topic_id: int = 0, **_kw: Any) -> str:
        target = arg.strip().lower()
        if not target:
            return await self._reply(
                chat_id,
                f"当前路由模式：<code>{self.core.mode}</code>\n切换请用 <code>/mode groups</code> 或 <code>/mode topics</code>。",
                topic_id=topic_id,
            )
        if target not in ("groups", "topics"):
            return await self._reply(chat_id, "仅支持 <code>groups</code> 或 <code>topics</code>。", topic_id=topic_id)
        self.core.store.set_mode(target)
        return await self._reply(chat_id, f"✅ 路由模式已切换为 <code>{target}</code>。", topic_id=topic_id)

    async def _cmd_forum(self, *, chat_id: int, topic_id: int = 0, is_private: bool = True, **_kw: Any) -> str:
        if is_private or chat_id > 0:
            return await self._reply(chat_id, "请在开启话题 (Forum) 的 Telegram 超级群内执行 /forum。", topic_id=topic_id)
        if self.core.store.main_forum_chat and chat_id == self.core.store.main_forum_chat:
            return await self._reply(
                chat_id,
                "⚠️ 当前超级群已设为 Main 主话题群（<code>/mainforum</code>）。请在归档超级群内执行 <code>/forum</code>，或先执行 <code>/mainforum off</code>。",
                topic_id=topic_id,
            )
        if self.core.store.oa_forum_chat and chat_id == self.core.store.oa_forum_chat:
            return await self._reply(
                chat_id,
                "⚠️ 当前超级群已设为公众号聚合群（<code>/oaforum</code>），请在独立的话题超级群内执行 <code>/forum</code>。",
                topic_id=topic_id,
            )
        self.core.store.forum_chat = chat_id
        if self.core.mode == "topics" and self.core.store.get("mode") is None:
            self.core.store.set_mode("topics")
        return await self._reply(
            chat_id,
            f"✅ 已将当前超级群 (<code>{chat_id}</code>) 设为默认/Archive 话题群。",
            topic_id=topic_id,
        )

    async def _cmd_oaforum(self, *, arg: str, chat_id: int, topic_id: int = 0, is_private: bool = True, **_kw: Any) -> str:
        if arg.strip().lower() == "off":
            self.core.store.disable_forum_slot("oa_forum_chat")
            return await self._reply(chat_id, "✅ 已关闭公众号聚合话题群 (<code>oa_forum_chat</code>)。", topic_id=topic_id)
        if is_private or chat_id > 0:
            cur = self.core.store.oa_forum_chat
            return await self._reply(
                chat_id,
                f"当前公众号聚合话题群：<code>{cur or '未启用'}</code>\n请在话题超级群内执行 /oaforum 开启，或 /oaforum off 关闭。",
                topic_id=topic_id,
            )
        if chat_id in (self.core.store.forum_chat, self.core.store.main_forum_chat):
            return await self._reply(
                chat_id,
                "⚠️ 当前超级群已用作 Main 或默认/Archive 话题群，请在单独的话题超级群内执行 <code>/oaforum</code>。",
                topic_id=topic_id,
            )
        self.core.store.oa_forum_chat = chat_id
        return await self._reply(
            chat_id,
            f"✅ 已将当前超级群 (<code>{chat_id}</code>) 设为公众号 (<code>gh_*</code>) 聚合话题群（在 groups 模式下也会生效）。",
            topic_id=topic_id,
        )

    async def _notify_and_close_old_topic(
        self,
        old_chat: int,
        old_topic: int,
        *,
        wxid: str,
        title: str,
        new_chat: int,
        jump_url: str | None,
    ) -> None:
        notice = (
            f"📦 <b>{escape_html(title)}</b> (<code>{escape_html(wxid)}</code>) 已迁出至独立群组 "
            f"<code>{new_chat}</code>，后续收发请在新群组进行（本话题已自动关闭以保留历史记录）。"
        )
        buttons = [[Button.url("↗️ 打开独立群组", jump_url)]] if jump_url else None
        with contextlib.suppress(Exception):
            await self._reply(old_chat, notice, topic_id=old_topic, buttons=buttons)
        await self.core._close_forum_topic(old_chat, old_topic)

    async def _bind_chat_or_topic(self, *, wxid: str, chat_id: int, topic_id: int) -> str:
        c = self.core._contacts.get(wxid) or {}
        is_group = bool(c.get("is_group")) or wxid.endswith("@chatroom")
        title = self.core.format_chat_title(wxid, is_group=is_group) if is_group else self.core.contact_display_name(wxid)
        store = self.core.store
        old_topic_to_close: tuple[int, int] | None = None
        sync_standalone_avatar = False
        lock = self.core._acquire_route_lock(wxid)
        try:
            async with lock:
                oa_active = store.oa_forum_chat if self.core.config.oa_forum_enabled else None
                is_forum_topic = topic_id > 0 or chat_id in (
                    store.forum_chat,
                    store.main_forum_chat,
                    oa_active,
                )
                stored_title = title
                try:
                    await self.core._edit_chat_title(chat_id, title, topic_id=topic_id if is_forum_topic else 0)
                except Exception:
                    if not is_forum_topic:
                        for client in (self.core.bot, self.core.user):
                            getter = getattr(client, "get_entity", None)
                            if callable(getter):
                                with contextlib.suppress(Exception):
                                    ent = await getter(chat_id)
                                    live_t = getattr(ent, "title", None)
                                    if isinstance(live_t, str) and live_t.strip():
                                        stored_title = live_t.strip()[:128]
                                        break

                if is_forum_topic:
                    prev_thread = store.thread_for_topic(chat_id, topic_id)
                    if prev_thread and prev_thread != wxid:
                        self.core._discard_pending_unnamed_group(prev_thread)
                    store.link_topic(wxid, chat_id, topic_id, stored_title)
                    self.core.on_binding_updated(wxid)
                    return (
                        f"✅ 已将当前话题 (<code>{chat_id}:{topic_id}</code>) 绑定到 "
                        f"<b>{escape_html(title)}</b> (<code>{escape_html(wxid)}</code>)。"
                    )
                prev_thread = store.thread_for_topic(chat_id, 0) or store.thread_for_chat(chat_id)
                if prev_thread and prev_thread != wxid:
                    self.core._discard_pending_unnamed_group(prev_thread)
                if self.core.mode == "topics":
                    existing_topic = store.topic_for_thread(wxid)
                    if existing_topic is not None and existing_topic[1] > 0 and existing_topic[0] != chat_id:
                        old_topic_to_close = existing_topic
                    store.link_topic_group(wxid, chat_id, stored_title)
                    sync_standalone_avatar = True
                else:
                    store.link(wxid, chat_id, stored_title)
                self.core.on_binding_updated(wxid)
                reply_text = (
                    f"✅ 已将当前群组 (<code>{chat_id}</code>) 绑定到 "
                    f"<b>{escape_html(title)}</b> (<code>{escape_html(wxid)}</code>)。"
                )
        finally:
            self.core._release_route_lock(wxid, lock)

        if sync_standalone_avatar:
            with contextlib.suppress(Exception):
                await self.core._sync_chat_avatar(chat_id, wxid, force=False)
        if old_topic_to_close is not None:
            jump_url = None
            resolver = getattr(self.core, "resolve_chat_jump_url", None)
            if callable(resolver):
                with contextlib.suppress(Exception):
                    jump_url = await resolver(chat_id, 0, wx_thread=wxid)
            await self._notify_and_close_old_topic(
                old_topic_to_close[0],
                old_topic_to_close[1],
                wxid=wxid,
                title=title,
                new_chat=chat_id,
                jump_url=jump_url,
            )
        return reply_text

    async def _cmd_link(self, *, arg: str, chat_id: int, topic_id: int = 0, is_private: bool = True, **_kw: Any) -> str:
        if is_private or chat_id > 0:
            return await self._reply(chat_id, "请在目标 Telegram 群组或话题内执行 /link [关键词或wxid]。", topic_id=topic_id)

        kw = arg.strip()
        # Direct fast-path if exact known wxid or explicit raw wxid identifier
        if kw and (kw in self.core._contacts or _looks_like_raw_wxid(kw)):
            if kw not in self.core._contacts:
                await self._load_searchable_contacts()
            text = await self._bind_chat_or_topic(wxid=kw, chat_id=chat_id, topic_id=topic_id)
            return await self._reply(chat_id, text, topic_id=topic_id)

        contacts = await self._load_searchable_contacts()
        if kw:
            exact = next((c for c in contacts if str(c.get("wxid") or "").lower() == kw.lower()), None)
            if exact is not None:
                text = await self._bind_chat_or_topic(wxid=str(exact["wxid"]), chat_id=chat_id, topic_id=topic_id)
                return await self._reply(chat_id, text, topic_id=topic_id)
            candidates = search_contacts_ranked(contacts, kw, limit=8)
        else:
            candidates = contacts[:8]

        if not candidates:
            if kw and " " not in kw:
                text = await self._bind_chat_or_topic(wxid=kw, chat_id=chat_id, topic_id=topic_id)
                return await self._reply(chat_id, text, topic_id=topic_id)
            hint = (
                f"未找到匹配 <code>{escape_html(kw)}</code> 的微信会话。"
                if kw
                else "暂未加载到微信联系人列表，也可直接发送 <code>/link &lt;wxid&gt;</code>。"
            )
            return await self._reply(chat_id, hint, topic_id=topic_id)

        cur_thread = self.core.resolve_thread_for_tg(chat_id, topic_id)
        rows: list[list[Any]] = []
        for c in candidates:
            c_wxid = str(c.get("wxid") or "")
            name = str(c.get("remark") or c.get("nickname") or c_wxid)
            badge = _contact_badge(c)
            suffix = "（当前）" if c_wxid == cur_thread else ("（已绑）" if self._existing_destination(c_wxid) else "")
            cb = self._register_ui_token(
                {"action": "link", "wxid": c_wxid, "chat_id": chat_id, "topic_id": topic_id}
            )
            rows.append([Button.inline(f"{badge} {name[:26]}{suffix}", cb)])
        rows.append([Button.inline("✖️ 取消", self._register_ui_token({"action": "cancel"}))])

        prompt = (
            f"🔗 请点击选择要绑定到当前{'话题' if topic_id > 0 else '群组'}的微信会话"
            + (f"（搜索：<code>{escape_html(kw)}</code>）：" if kw else "（也可发 <code>/link 关键词</code> 筛选）：")
        )
        return await self._reply(chat_id, prompt, topic_id=topic_id, buttons=rows)

    async def _cmd_unlink(self, *, chat_id: int, topic_id: int = 0, is_private: bool = True, **_kw: Any) -> str:
        if is_private or chat_id > 0:
            return await self._reply(chat_id, "请在已绑定的 Telegram 群组或话题内执行 /unlink。", topic_id=topic_id)
        store = self.core.store
        wx_thread = store.thread_for_topic(chat_id, topic_id)
        if wx_thread:
            store.unlink_topic(wx_thread)
            self.core._discard_pending_unnamed_group(wx_thread)
            kind_label = "话题" if topic_id > 0 else "独立群"
            return await self._reply(
                chat_id,
                f"✅ 已解除{kind_label}绑定：<code>{escape_html(wx_thread)}</code>",
                topic_id=topic_id,
            )
        wx_thread = store.thread_for_chat(chat_id)
        if wx_thread:
            store.unlink(wx_thread)
            self.core._discard_pending_unnamed_group(wx_thread)
            return await self._reply(
                chat_id,
                f"✅ 已解除群组绑定：<code>{escape_html(wx_thread)}</code>",
                topic_id=topic_id,
            )
        return await self._reply(chat_id, "当前群组/话题尚未绑定任何微信会话。", topic_id=topic_id)

    async def _execute_togroup(
        self,
        wxid: str,
        *,
        invoke_chat_id: int,
        invoke_topic_id: int = 0,
    ) -> tuple[str, list[list[Any]] | None, tuple[int, int] | None]:
        contact = self.core._contacts.get(wxid)
        if contact is None:
            refreshed = await self._load_searchable_contacts()
            contact = next((c for c in refreshed if str(c.get("wxid") or "") == wxid), None)

        is_group = bool(contact.get("is_group")) if contact else wxid.endswith("@chatroom")
        name = self.core.contact_display_name(wxid, fallback=wxid)

        try:
            res = await self.core.promote_thread_to_standalone_group(
                wxid,
                is_group=is_group,
                fallback_name=name,
            )
        except Exception as exc:
            return f"❌ 拆出独立群组失败：<code>{escape_html(str(exc))}</code>", None, None

        new_chat = int(res["tg_chat"])
        title = str(res["title"] or name)
        jump = res.get("jump_url")
        buttons = [[Button.url("↗️ 打开独立群组", jump)]] if jump else None

        if res.get("status") == "already_group":
            return (
                f"ℹ️ <b>{escape_html(title)}</b> (<code>{escape_html(wxid)}</code>) 已绑定在独立群组 "
                f"<code>{new_chat}</code> 中。",
                buttons,
                None,
            )

        with contextlib.suppress(Exception):
            await self._reply(
                new_chat,
                f"📌 <b>已拆出为独立群组</b>（topics 模式按需绑定）\n"
                f"• 会话：<b>{escape_html(title)}</b> (<code>{escape_html(wxid)}</code>)\n"
                "• 如需迁回话题总群，可在本群发送 <code>/totopic</code>。",
            )

        old_topic = res.get("old_topic")
        close_after: tuple[int, int] | None = None
        if old_topic is not None:
            old_chat, old_tid = int(old_topic[0]), int(old_topic[1])
            if invoke_chat_id == old_chat and invoke_topic_id == old_tid:
                close_after = (old_chat, old_tid)
                return (
                    f"📦 <b>{escape_html(title)}</b> (<code>{escape_html(wxid)}</code>) 已拆出为独立群组 "
                    f"<code>{new_chat}</code>，后续收发请在新群组进行（本话题将自动关闭以保留历史记录）。",
                    buttons,
                    close_after,
                )
            await self._notify_and_close_old_topic(
                old_chat,
                old_tid,
                wxid=wxid,
                title=title,
                new_chat=new_chat,
                jump_url=jump,
            )

        return (
            f"✅ <b>已拆出独立群组</b>：{escape_html(title)} (<code>{escape_html(wxid)}</code>)\n"
            f"绑定位置：独立群 <code>{new_chat}</code>",
            buttons,
            close_after,
        )

    async def _cmd_togroup(
        self,
        *,
        arg: str,
        chat_id: int,
        topic_id: int = 0,
        is_private: bool = True,
        **_kw: Any,
    ) -> str:
        if self.core.mode != "topics":
            return await self._reply(
                chat_id,
                "ℹ️ 当前为 <code>groups</code> 模式，所有会话默认已是独立群组；仅在 <code>topics</code> 模式下需要按需拆出独立群。",
                topic_id=topic_id,
            )

        kw = arg.strip()
        if not kw:
            if not is_private and chat_id < 0:
                thread_id = self.core.resolve_thread_for_tg(chat_id, topic_id)
                if not thread_id:
                    return await self._reply(
                        chat_id,
                        "当前群组/话题尚未绑定微信会话，发送 <code>/togroup 关键词</code> 或先 <code>/link</code> 绑定。",
                        topic_id=topic_id,
                    )
                text, buttons, close_after = await self._execute_togroup(
                    thread_id,
                    invoke_chat_id=chat_id,
                    invoke_topic_id=topic_id,
                )
                reply = await self._reply(chat_id, text, topic_id=topic_id, buttons=buttons)
                if close_after is not None:
                    await self.core._close_forum_topic(close_after[0], close_after[1])
                return reply
            return await self._reply(
                chat_id,
                "用法：<code>/togroup 关键词或wxid</code>（或在已绑定话题内直接发送 <code>/togroup</code> 拆出为独立群）",
                topic_id=topic_id,
            )

        contacts = await self._load_searchable_contacts()
        exact = next((c for c in contacts if str(c.get("wxid") or "").lower() == kw.lower()), None)
        if exact is not None:
            text, buttons, close_after = await self._execute_togroup(
                str(exact["wxid"]),
                invoke_chat_id=chat_id,
                invoke_topic_id=topic_id,
            )
            reply = await self._reply(chat_id, text, topic_id=topic_id, buttons=buttons)
            if close_after is not None:
                await self.core._close_forum_topic(close_after[0], close_after[1])
            return reply

        matches = search_contacts_ranked(contacts, kw, limit=8)
        if not matches:
            if _looks_like_raw_wxid(kw):
                text, buttons, close_after = await self._execute_togroup(
                    kw,
                    invoke_chat_id=chat_id,
                    invoke_topic_id=topic_id,
                )
                reply = await self._reply(chat_id, text, topic_id=topic_id, buttons=buttons)
                if close_after is not None:
                    await self.core._close_forum_topic(close_after[0], close_after[1])
                return reply
            return await self._reply(
                chat_id,
                f"未找到匹配 <code>{escape_html(kw)}</code> 的联系人或群聊。",
                topic_id=topic_id,
            )

        if len(matches) == 1:
            text, buttons, close_after = await self._execute_togroup(
                str(matches[0]["wxid"]),
                invoke_chat_id=chat_id,
                invoke_topic_id=topic_id,
            )
            reply = await self._reply(chat_id, text, topic_id=topic_id, buttons=buttons)
            if close_after is not None:
                await self.core._close_forum_topic(close_after[0], close_after[1])
            return reply

        rows: list[list[Any]] = []
        for c in matches:
            c_wxid = str(c.get("wxid") or "")
            name = str(c.get("remark") or c.get("nickname") or c_wxid)
            badge = _contact_badge(c)
            dest = self._existing_destination(c_wxid)
            suffix = "（已独立群）" if (dest is not None and dest[1] == 0) else ("（话题）" if dest else "")
            cb = self._register_ui_token(
                {"action": "togroup", "wxid": c_wxid, "chat_id": chat_id, "topic_id": topic_id}
            )
            rows.append([Button.inline(f"📦 {badge} {name[:24]}{suffix}", cb)])
        rows.append([Button.inline("✖️ 取消", self._register_ui_token({"action": "cancel"}))])
        return await self._reply(
            chat_id,
            f"🔍 找到 {len(matches)} 个匹配 <code>{escape_html(kw)}</code> 的会话，请点击要拆出为独立群的项：",
            topic_id=topic_id,
            buttons=rows,
        )

    async def _execute_totopic(
        self,
        wxid: str,
        *,
        invoke_chat_id: int,
        invoke_topic_id: int = 0,
    ) -> tuple[str, list[list[Any]] | None]:
        contact = self.core._contacts.get(wxid)
        if contact is None:
            refreshed = await self._load_searchable_contacts()
            contact = next((c for c in refreshed if str(c.get("wxid") or "") == wxid), None)

        is_group = bool(contact.get("is_group")) if contact else wxid.endswith("@chatroom")
        is_oa = bool(contact.get("is_official_account")) if contact else wxid.startswith("gh_")
        name = self.core.contact_display_name(wxid, fallback=wxid)

        try:
            res = await self.core.demote_thread_to_topic(
                wxid,
                is_group=is_group,
                is_official_account=is_oa,
                fallback_name=name,
            )
        except Exception as exc:
            return f"❌ 迁回话题失败：<code>{escape_html(str(exc))}</code>", None

        t_chat = int(res["tg_chat"])
        t_tid = int(res["tg_topic"])
        title = str(res["title"] or name)
        jump = res.get("jump_url")
        buttons = [[Button.url("↗️ 打开话题", jump)]] if jump else None

        if res.get("status") == "already_topic":
            return (
                f"ℹ️ <b>{escape_html(title)}</b> (<code>{escape_html(wxid)}</code>) 已在话题 "
                f"<code>{t_chat}:{t_tid}</code> 中。",
                buttons,
            )

        with contextlib.suppress(Exception):
            await self._reply(
                t_chat,
                f"📌 <b>已迁回话题</b>\n"
                f"• 会话：<b>{escape_html(title)}</b> (<code>{escape_html(wxid)}</code>)\n"
                "• 如需再次拆出独立群，可在本话题发送 <code>/togroup</code>。",
                topic_id=t_tid,
            )

        old_binding = res.get("old_binding")
        if old_binding is not None:
            old_chat, old_tid = int(old_binding[0]), int(old_binding[1])
            if (old_chat, old_tid) != (invoke_chat_id, invoke_topic_id):
                notice = (
                    f"📦 <b>{escape_html(title)}</b> (<code>{escape_html(wxid)}</code>) 已迁回话题 "
                    f"<code>{t_chat}:{t_tid}</code>，后续收发请前往对应话题进行。"
                )
                with contextlib.suppress(Exception):
                    await self._reply(old_chat, notice, topic_id=old_tid, buttons=buttons)
                if old_tid > 0:
                    await self.core._close_forum_topic(old_chat, old_tid)

        return (
            f"✅ <b>已迁回话题</b>：{escape_html(title)} (<code>{escape_html(wxid)}</code>)\n"
            f"绑定位置：话题 <code>{t_chat}:{t_tid}</code>",
            buttons,
        )

    async def _cmd_totopic(
        self,
        *,
        arg: str,
        chat_id: int,
        topic_id: int = 0,
        is_private: bool = True,
        **_kw: Any,
    ) -> str:
        if self.core.mode != "topics":
            return await self._reply(
                chat_id,
                "ℹ️ 当前为 <code>groups</code> 模式，仅在 <code>topics</code> 模式下可将独立群迁回话题（切换请用 <code>/mode topics</code>）。",
                topic_id=topic_id,
            )

        kw = arg.strip()
        if not kw:
            if not is_private and chat_id < 0:
                if topic_id > 0:
                    return await self._reply(chat_id, "ℹ️ 当前会话已经在话题内了。", topic_id=topic_id)
                thread_id = self.core.resolve_thread_for_tg(chat_id, 0)
                if not thread_id:
                    return await self._reply(chat_id, "当前群组尚未绑定微信会话。", topic_id=0)
                text, buttons = await self._execute_totopic(
                    thread_id,
                    invoke_chat_id=chat_id,
                    invoke_topic_id=0,
                )
                return await self._reply(chat_id, text, topic_id=0, buttons=buttons)

            # In private chat with no args, list currently standalone-bound topic groups for one-tap migration
            standalone = self.core.store.list_topic_groups()
            if not standalone:
                return await self._reply(
                    chat_id,
                    "当前没有拆出为独立群的会话。可在话题内发 <code>/togroup</code> 或私聊发 <code>/togroup 关键词</code> 拆出。",
                    topic_id=topic_id,
                )
            rows: list[list[Any]] = []
            for wx_t, _tg_c, title, _ts in standalone[:8]:
                c = self.core._contacts.get(wx_t) or {"wxid": wx_t, "nickname": title}
                badge = _contact_badge(c)
                disp = title or self.core.contact_display_name(wx_t)
                cb = self._register_ui_token(
                    {"action": "totopic", "wxid": wx_t, "chat_id": chat_id, "topic_id": topic_id}
                )
                rows.append([Button.inline(f"↩️ {badge} {disp[:26]}", cb)])
            rows.append([Button.inline("✖️ 取消", self._register_ui_token({"action": "cancel"}))])
            return await self._reply(
                chat_id,
                f"📂 当前有 {len(standalone)} 个独立群绑定会话，请点击要迁回话题的项：",
                topic_id=topic_id,
                buttons=rows,
            )

        # Match against standalone topic-groups first, then full contacts list
        standalone = self.core.store.list_topic_groups()
        standalone_contacts: list[dict[str, Any]] = []
        for wx_t, _tg_c, title, _ts in standalone:
            base = dict(self.core._contacts.get(wx_t) or {"wxid": wx_t, "nickname": title})
            base.setdefault("wxid", wx_t)
            if title and not base.get("remark") and not base.get("nickname"):
                base["nickname"] = title
            standalone_contacts.append(base)

        exact = next((c for c in standalone_contacts if str(c.get("wxid") or "").lower() == kw.lower()), None)
        if exact is not None:
            text, buttons = await self._execute_totopic(
                str(exact["wxid"]),
                invoke_chat_id=chat_id,
                invoke_topic_id=topic_id,
            )
            return await self._reply(chat_id, text, topic_id=topic_id, buttons=buttons)

        matches = search_contacts_ranked(standalone_contacts, kw, limit=8)
        if not matches:
            contacts = await self._load_searchable_contacts()
            exact_all = next((c for c in contacts if str(c.get("wxid") or "").lower() == kw.lower()), None)
            if exact_all is not None:
                text, buttons = await self._execute_totopic(
                    str(exact_all["wxid"]),
                    invoke_chat_id=chat_id,
                    invoke_topic_id=topic_id,
                )
                return await self._reply(chat_id, text, topic_id=topic_id, buttons=buttons)
            matches = search_contacts_ranked(contacts, kw, limit=8)

        if not matches:
            if _looks_like_raw_wxid(kw):
                text, buttons = await self._execute_totopic(
                    kw,
                    invoke_chat_id=chat_id,
                    invoke_topic_id=topic_id,
                )
                return await self._reply(chat_id, text, topic_id=topic_id, buttons=buttons)
            return await self._reply(
                chat_id,
                f"未找到匹配 <code>{escape_html(kw)}</code> 的会话。",
                topic_id=topic_id,
            )

        if len(matches) == 1:
            text, buttons = await self._execute_totopic(
                str(matches[0]["wxid"]),
                invoke_chat_id=chat_id,
                invoke_topic_id=topic_id,
            )
            return await self._reply(chat_id, text, topic_id=topic_id, buttons=buttons)

        rows = []
        for c in matches:
            c_wxid = str(c.get("wxid") or "")
            name = str(c.get("remark") or c.get("nickname") or c_wxid)
            badge = _contact_badge(c)
            cb = self._register_ui_token(
                {"action": "totopic", "wxid": c_wxid, "chat_id": chat_id, "topic_id": topic_id}
            )
            rows.append([Button.inline(f"↩️ {badge} {name[:26]}", cb)])
        rows.append([Button.inline("✖️ 取消", self._register_ui_token({"action": "cancel"}))])
        return await self._reply(
            chat_id,
            f"🔍 找到 {len(matches)} 个匹配 <code>{escape_html(kw)}</code> 的会话，请点击要迁回话题的项：",
            topic_id=topic_id,
            buttons=rows,
        )

    async def _cmd_sync(self, *, chat_id: int, topic_id: int = 0, **_kw: Any) -> str:
        stats = await self.core.sync_bindings()
        text = (
            "🔄 <b>联系人/群名与头像同步完成</b>\n"
            f"• 同步联系人总数：<code>{stats['contacts']}</code>\n"
            f"• 更新标题数：<code>{stats['titles_updated']}</code>\n"
            f"• 更新头像数：<code>{stats['avatars_updated']}</code>\n"
            f"• 失败项：<code>{stats['errors']}</code>"
        )
        return await self._reply(chat_id, text, topic_id=topic_id)

