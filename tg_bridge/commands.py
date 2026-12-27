"""Owner bot commands: /start, /help, /login, /screen, /vnc, /status, /search, /mode, /forum, /oaforum, /link, /unlink, /sync."""
from __future__ import annotations

import io
import logging
from typing import TYPE_CHECKING, Any

from .formatting import escape_html

if TYPE_CHECKING:
    from .core import BridgeCore

log = logging.getLogger(__name__)

HELP_TEXT = """🤖 <b>wechat-linux-tg 桥接命令</b>

• /login [tg] — 获取微信登录二维码/一键重登（加 <code>tg</code> 启动 TG 个人号零明文数字键盘登录）
• /screen — 实时截取 Linux 微信虚拟桌面 PNG 排障
• /vnc — 获取 noVNC 本地 SSH 端口转发访问命令
• /status — 查看 wechatd 状态、桥接模式与绑定统计
• /search &lt;关键词&gt; — 搜索微信联系人与群聊
• /mode [groups|topics] — 查看或切换路由模式
• /forum — 在超级群话题中执行，设为默认话题总群
• /oaforum [off] — 在超级群中执行，将公众号 (<code>gh_*</code>) 聚合至该话题群（即使在 groups 模式）
• /link &lt;wxid&gt; — 将当前群组或话题绑定到指定微信会话
• /unlink — 解除当前群组或话题的微信绑定
• /recall — 回复自己发出的消息撤回微信端消息（直接删除单条 TG 消息也会自动联动撤回）
• /sync — 同步所有已绑定会话的最新微信备注/群名与头像
• /help — 显示此帮助"""


class CommandRouter:
    """Routes slash commands from Telegram owner to BridgeCore / wechatd."""

    def __init__(self, core: BridgeCore) -> None:
        self.core = core

    def _is_owner(self, sender_id: int) -> bool:
        owner = self.core.store.owner
        if owner is None:
            return True
        return int(sender_id) == int(owner)

    async def handle_command(
        self,
        *,
        text: str,
        chat_id: int,
        sender_id: int,
        topic_id: int = 0,
        is_private: bool = True,
        is_forum: bool = False,
    ) -> str | None:
        """Dispatch a slash command. Returns text reply (also sent via bot if bot is present)."""
        raw = (text or "").strip()
        if not raw.startswith("/"):
            return None

        parts = raw.split(maxsplit=1)
        cmd_token = parts[0].split("@", 1)[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd_token == "/start":
            return await self._cmd_start(chat_id=chat_id, sender_id=sender_id, is_private=is_private)

        if not self._is_owner(sender_id):
            return None

        handlers = {
            "/help": self._cmd_help,
            "/login": self._cmd_login,
            "/screen": self._cmd_screen,
            "/vnc": self._cmd_vnc,
            "/status": self._cmd_status,
            "/search": self._cmd_search,
            "/mode": self._cmd_mode,
            "/forum": self._cmd_forum,
            "/oaforum": self._cmd_oaforum,
            "/link": self._cmd_link,
            "/unlink": self._cmd_unlink,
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
        )

    async def _reply(self, chat_id: int, text: str, *, topic_id: int = 0) -> str:
        kwargs: dict[str, Any] = {"parse_mode": "html"}
        if topic_id > 0:
            kwargs["reply_to"] = topic_id
        await self.core.bot.send_message(chat_id, text, **kwargs)
        return text

    async def _cmd_start(self, *, chat_id: int, sender_id: int, is_private: bool) -> str:
        if self.core.store.owner is None and is_private:
            self.core.store.owner = sender_id
        if not self._is_owner(sender_id):
            return ""
        self.core.store.set("greeted", "1")
        mode = self.core.mode
        msg = (
            "👋 <b>wechat-linux-tg 已就绪</b>\n"
            f"当前路由模式：<code>{mode}</code>\n"
            "发送 /login 扫码登录微信，/status 查看状态，/help 查看全部命令。"
        )
        return await self._reply(chat_id, msg)

    async def _cmd_help(self, *, chat_id: int, topic_id: int = 0, **_kw: Any) -> str:
        return await self._reply(chat_id, HELP_TEXT, topic_id=topic_id)

    async def _cmd_recall_private_hint(self, *, chat_id: int, topic_id: int = 0, **_kw: Any) -> str:
        return await self._reply(
            chat_id,
            "请在已绑定微信会话的群组或话题中，回复要撤回的消息发送 <code>/recall</code>（也可以直接删除该条消息自动联动撤回）。",
            topic_id=topic_id,
        )

    async def _cmd_login(self, *, arg: str, chat_id: int, sender_id: int, **_kw: Any) -> str:
        if arg.lower() in ("tg", "telegram", "user"):
            text, _buttons = await self.core.tg_login.start(sender_id)
            return text
        res = await self.core.wx_login.trigger_login(chat_id)
        return str(res.get("login_state") or "ok")

    async def _cmd_screen(self, *, chat_id: int, topic_id: int = 0, **_kw: Any) -> str:
        try:
            png_bytes = await self.core.wechat.auth_screen()
        except Exception as exc:
            return await self._reply(chat_id, f"❌ 获取桌面截图失败：<code>{escape_html(str(exc))}</code>", topic_id=topic_id)
        buf = io.BytesIO(png_bytes)
        buf.name = "wechat_screen.png"
        kwargs: dict[str, Any] = {"caption": "🖥️ 当前 Linux 微信虚拟桌面截图", "parse_mode": "html"}
        if topic_id > 0:
            kwargs["reply_to"] = topic_id
        await self.core.bot.send_file(chat_id, buf, **kwargs)
        return "screen_sent"

    async def _cmd_vnc(self, *, chat_id: int, topic_id: int = 0, **_kw: Any) -> str:
        port = self.core.config.novnc_port
        vnc_listen = f"127.0.0.1:{port}"
        try:
            st = await self.core.wechat.status()
            if st.get("vnc_listen"):
                vnc_listen = str(st["vnc_listen"])
        except Exception:
            pass
        text = (
            "🖥️ <b>noVNC 本地安全访问指引</b>\n"
            f"监听地址：<code>{escape_html(vnc_listen)}</code>（仅绑定本机回环，不对外暴露）\n\n"
            "1. 在本地终端建立 SSH 端口转发：\n"
            f"<code>ssh -L {port}:127.0.0.1:{port} root@&lt;vps&gt;</code>\n\n"
            "2. 浏览器打开：\n"
            f"<code>http://127.0.0.1:{port}/vnc.html</code>"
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
            proxy_mode = str(st.get("proxy_mode") or "direct")
            uptime = int(float(st.get("uptime_sec") or 0))
            wx_block = (
                f"• 微信状态：<code>{escape_html(wx_state)}</code>\n"
                f"• 账号：{escape_html(nick)} (<code>{escape_html(wxid)}</code>)\n"
                f"• SQLCipher DB：{db_ready} | UI 队列：<code>{ui_depth}</code>\n"
                f"• 代理模式：<code>{escape_html(proxy_mode)}</code> | 运行时长：<code>{uptime}s</code>"
            )
        except Exception as exc:
            wx_block = f"• 微信守护进程连接失败：<code>{escape_html(str(exc))}</code>"

        store = self.core.store
        threads_n = len(store.list_threads())
        topics_n = len(store.list_all_topics())
        outbox_n = store.outbox_count()
        tg_user_ok = "✅" if self.core.user_ready else "⚠️ 未登录"
        text = (
            "📊 <b>wechat-linux-tg 状态</b>\n"
            f"{wx_block}\n"
            f"• 路由模式：<code>{self.core.mode}</code>\n"
            f"• TG 个人号：{tg_user_ok}\n"
            f"• Forum 群：<code>{store.forum_chat or '-'}</code> | OA Forum 群：<code>{store.oa_forum_chat or '-'}</code>\n"
            f"• 已绑定群组：<code>{threads_n}</code> | 已绑定话题：<code>{topics_n}</code>\n"
            f"• Outbox 待重试：<code>{outbox_n}</code> | Cursor：<code>{store.get_wechatd_cursor()}</code>"
        )
        return await self._reply(chat_id, text, topic_id=topic_id)

    async def _cmd_search(self, *, arg: str, chat_id: int, topic_id: int = 0, **_kw: Any) -> str:
        kw = arg.strip()
        if not kw:
            return await self._reply(chat_id, "用法：<code>/search 关键词</code>", topic_id=topic_id)
        contacts = await self.core.refresh_contacts()
        kw_l = kw.lower()
        matches: list[dict[str, Any]] = []
        for c in contacts:
            haystack = " ".join(
                str(c.get(k) or "") for k in ("wxid", "alias", "nickname", "remark")
            ).lower()
            if kw_l in haystack:
                matches.append(c)
        if not matches:
            return await self._reply(chat_id, f"未找到匹配 <code>{escape_html(kw)}</code> 的联系人或群聊。", topic_id=topic_id)
        lines = [f"🔍 <b>搜索结果</b>（共 {len(matches)} 条，显示前 15 条）："]
        for c in matches[:15]:
            wxid = str(c.get("wxid") or "")
            name = str(c.get("remark") or c.get("nickname") or wxid)
            badge = "👥" if c.get("is_group") else ("📰" if c.get("is_official_account") or wxid.startswith("gh_") else "👤")
            lines.append(f"{badge} {escape_html(name)} — <code>/link {escape_html(wxid)}</code>")
        return await self._reply(chat_id, "\n".join(lines), topic_id=topic_id)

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
        self.core.store.forum_chat = chat_id
        return await self._reply(
            chat_id,
            f"✅ 已将当前超级群 (<code>{chat_id}</code>) 设为默认 Topics 总群。",
            topic_id=topic_id,
        )

    async def _cmd_oaforum(self, *, arg: str, chat_id: int, topic_id: int = 0, is_private: bool = True, **_kw: Any) -> str:
        if arg.strip().lower() == "off":
            self.core.store.oa_forum_chat = None
            return await self._reply(chat_id, "✅ 已关闭公众号聚合话题群 (<code>oa_forum_chat</code>)。", topic_id=topic_id)
        if is_private or chat_id > 0:
            cur = self.core.store.oa_forum_chat
            return await self._reply(
                chat_id,
                f"当前公众号聚合话题群：<code>{cur or '未启用'}</code>\n请在话题超级群内执行 /oaforum 开启，或 /oaforum off 关闭。",
                topic_id=topic_id,
            )
        self.core.store.oa_forum_chat = chat_id
        return await self._reply(
            chat_id,
            f"✅ 已将当前超级群 (<code>{chat_id}</code>) 设为公众号 (<code>gh_*</code>) 聚合话题群（在 groups 模式下也会生效）。",
            topic_id=topic_id,
        )

    async def _cmd_link(self, *, arg: str, chat_id: int, topic_id: int = 0, is_private: bool = True, **_kw: Any) -> str:
        wxid = arg.strip()
        if not wxid:
            return await self._reply(chat_id, "用法：在目标群组或话题中发送 <code>/link &lt;wxid&gt;</code>", topic_id=topic_id)
        if is_private or chat_id > 0:
            return await self._reply(chat_id, "请在目标 Telegram 群组或话题内执行 /link。", topic_id=topic_id)

        title = self.core.contact_display_name(wxid)
        store = self.core.store
        if topic_id > 0 or chat_id in (store.forum_chat, store.oa_forum_chat):
            store.link_topic(wxid, chat_id, topic_id, title)
            return await self._reply(
                chat_id,
                f"✅ 已将当前话题 (<code>{chat_id}:{topic_id}</code>) 绑定到 <b>{escape_html(title)}</b> (<code>{escape_html(wxid)}</code>)。",
                topic_id=topic_id,
            )
        if self.core.mode == "topics":
            store.link_topic_group(wxid, chat_id, title)
        else:
            store.link(wxid, chat_id, title)
        return await self._reply(
            chat_id,
            f"✅ 已将当前群组 (<code>{chat_id}</code>) 绑定到 <b>{escape_html(title)}</b> (<code>{escape_html(wxid)}</code>)。",
            topic_id=topic_id,
        )

    async def _cmd_unlink(self, *, chat_id: int, topic_id: int = 0, is_private: bool = True, **_kw: Any) -> str:
        if is_private or chat_id > 0:
            return await self._reply(chat_id, "请在已绑定的 Telegram 群组或话题内执行 /unlink。", topic_id=topic_id)
        store = self.core.store
        wx_thread = store.thread_for_topic(chat_id, topic_id)
        if wx_thread:
            store.unlink_topic(wx_thread)
            return await self._reply(
                chat_id,
                f"✅ 已解除话题绑定：<code>{escape_html(wx_thread)}</code>",
                topic_id=topic_id,
            )
        wx_thread = store.thread_for_chat(chat_id)
        if wx_thread:
            store.unlink(wx_thread)
            return await self._reply(
                chat_id,
                f"✅ 已解除群组绑定：<code>{escape_html(wx_thread)}</code>",
                topic_id=topic_id,
            )
        return await self._reply(chat_id, "当前群组/话题尚未绑定任何微信会话。", topic_id=topic_id)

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
