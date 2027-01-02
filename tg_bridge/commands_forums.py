"""Dual-forum (`Main` + `Archive`) commands (`/mainforum`, `/tomain`, `/toarchive`) & `/linkmany` mixin."""
from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any

from telethon import Button

from .formatting import escape_html
from .pinyin import search_contacts_ranked

if TYPE_CHECKING:
    from .core import BridgeCore


def _forum_contact_badge(contact: dict[str, Any]) -> str:
    wxid = str(contact.get("wxid") or "")
    if contact.get("is_group") or wxid.endswith(("@chatroom", "@im.chatroom")):
        return "👥"
    if contact.get("is_official_account") or wxid.startswith("gh_"):
        return "📰"
    return "👤"


def _looks_like_wxid_token(token: str) -> bool:
    s = (token or "").strip()
    if not s or " " in s:
        return False
    return s.startswith(("wxid_", "gh_")) or s.endswith(("@chatroom", "@openim", "@im.chatroom")) or s == "filehelper"


class ForumCommandsMixin:
    """Mixin for `CommandRouter` providing `Main + Archive` forum management and batch topic curation."""

    core: BridgeCore

    def _topic_tier_badge(self, tg_chat: int, tg_topic: int) -> str:
        store = self.core.store
        if tg_topic <= 0:
            return "独立群"
        if store.main_forum_chat and tg_chat == store.main_forum_chat:
            return "⭐主群话题"
        if store.oa_forum_chat and tg_chat == store.oa_forum_chat:
            return "📰公众号话题"
        if store.main_forum_chat and store.forum_chat and tg_chat == store.forum_chat:
            return "📥归档话题"
        return "话题"

    def _short_binding_tag(self, wxid: str, *, target_chat: int | None = None) -> str:
        dest = self._existing_destination(wxid)  # type: ignore[attr-defined]
        if dest is None:
            return ""
        d_chat, d_top = dest
        if target_chat is not None and d_chat == target_chat and d_top > 0:
            return " · 已在本群"
        if d_top <= 0:
            return " · 📦独立群"
        store = self.core.store
        if store.main_forum_chat and d_chat == store.main_forum_chat:
            return " · ⭐主群"
        if store.oa_forum_chat and d_chat == store.oa_forum_chat:
            return " · 📰公众号"
        if store.forum_chat and d_chat == store.forum_chat:
            return " · 📥归档" if store.main_forum_chat else " · 话题"
        return " · 话题"

    async def _cmd_mainforum(
        self,
        *,
        arg: str,
        chat_id: int,
        topic_id: int = 0,
        is_private: bool = True,
        **_kw: Any,
    ) -> str:
        store = self.core.store
        sub = arg.strip().lower()
        if sub == "off":
            store.disable_forum_slot("main_forum_chat")
            return await self._reply(  # type: ignore[attr-defined]
                chat_id,
                "✅ 已关闭 Main 主话题群分流（<code>main_forum_chat</code>）；原主群内已建话题仍保持可用，后续新会话将落入默认话题群。",
                topic_id=topic_id,
            )

        if is_private or chat_id > 0:
            counts = store.count_topics_by_chat()
            main_id = store.main_forum_chat
            arc_id = store.forum_chat
            oa_id = store.oa_forum_chat
            msg = (
                "🏛 <b>双论坛话题群分流配置</b>\n"
                f"• Main 主话题群：<code>{main_id or '未配置'}</code>"
                + (f"（{counts.get(main_id, 0)} 个话题）\n" if main_id else "\n")
                + f"• Archive 默认群：<code>{arc_id or '未配置'}</code>"
                + (f"（{counts.get(arc_id, 0)} 个话题）\n" if arc_id else "\n")
                + f"• OA 公众号群：<code>{oa_id or '未启用'}</code>"
                + (f"（{counts.get(oa_id, 0)} 个话题）\n\n" if oa_id else "\n\n")
                + "用法：在开启话题的主超级群内发送 <code>/mainforum</code>，在静音归档超级群内发送 <code>/forum</code>，随后发 <code>/linkmany</code> 批量勾选核心会话迁入主群（关闭主群发 <code>/mainforum off</code>）。"
            )
            return await self._reply(chat_id, msg, topic_id=topic_id)  # type: ignore[attr-defined]

        if store.forum_chat and chat_id == store.forum_chat:
            return await self._reply(  # type: ignore[attr-defined]
                chat_id,
                "⚠️ 当前超级群已设为默认/Archive 话题群（<code>/forum</code>）。请在<b>另一个</b>开启话题的超级群内执行 <code>/mainforum</code>，以实现主群与归档群分流。",
                topic_id=topic_id,
            )
        if store.oa_forum_chat and chat_id == store.oa_forum_chat:
            return await self._reply(  # type: ignore[attr-defined]
                chat_id,
                "⚠️ 当前超级群已设为公众号聚合群（<code>/oaforum</code>），请在独立的超级群内执行 <code>/mainforum</code>。",
                topic_id=topic_id,
            )

        store.main_forum_chat = chat_id
        mode_hint = (
            "\n💡 当前路由模式为 <code>groups</code>，请发送 <code>/mode topics</code> 启用话题分流。"
            if self.core.mode != "topics"
            else "\n💡 现在可在私聊或本群发送 <code>/linkmany</code> 批量勾选重要联系人与群聊迁入本群。"
        )
        return await self._reply(  # type: ignore[attr-defined]
            chat_id,
            f"✅ 已将当前超级群 (<code>{chat_id}</code>) 设为 <b>Main 主话题群</b>。{mode_hint}",
            topic_id=topic_id,
        )

    async def _execute_forum_tier_move(
        self,
        wxid: str,
        *,
        tier: str,
        invoke_chat_id: int,
        invoke_topic_id: int = 0,
    ) -> tuple[str, list[list[Any]] | None, tuple[int, int] | None]:
        store = self.core.store
        contact = self.core._contacts.get(wxid)
        if contact is None:
            refreshed = await self._load_searchable_contacts()  # type: ignore[attr-defined]
            contact = next((c for c in refreshed if str(c.get("wxid") or "") == wxid), None)

        is_group = bool(contact.get("is_group")) if contact else wxid.endswith(("@chatroom", "@im.chatroom"))
        is_oa = bool(contact.get("is_official_account")) if contact else wxid.startswith("gh_")
        name = self.core.contact_display_name(wxid, fallback=wxid)

        if tier == "main":
            target_forum = store.main_forum_chat
            if not target_forum:
                return "ℹ️ 尚未配置 Main 主话题群，请先在主话题超级群内发送 <code>/mainforum</code>。", None, None
            tier_label = "Main 主话题群"
            reverse_cmd = "/toarchive"
        else:
            oa_forum = store.oa_forum_chat if self.core.config.oa_forum_enabled else None
            if is_oa and oa_forum:
                target_forum = oa_forum
                tier_label = "公众号聚合群"
            else:
                target_forum = store.forum_chat
                tier_label = "Archive 归档话题群"
            if not target_forum:
                return "ℹ️ 尚未配置默认/Archive 话题群，请先在归档超级群内发送 <code>/forum</code>。", None, None
            reverse_cmd = "/tomain"

        try:
            res = await self.core.move_thread_to_forum_topic(
                wxid,
                target_forum=target_forum,
                is_group=is_group,
                is_official_account=is_oa,
                fallback_name=name,
            )
        except Exception as exc:
            return f"❌ 迁移至{tier_label}失败：<code>{escape_html(str(exc))}</code>", None, None

        t_chat = int(res["tg_chat"])
        t_tid = int(res["tg_topic"])
        title = str(res["title"] or name)
        jump = res.get("jump_url")
        buttons = [[Button.url(f"↗️ 打开{tier_label}话题", jump)]] if jump else None

        if res.get("status") == "already_in_forum":
            return (
                f"ℹ️ <b>{escape_html(title)}</b> (<code>{escape_html(wxid)}</code>) 已在{tier_label} "
                f"<code>{t_chat}:{t_tid}</code> 中。",
                buttons,
                None,
            )

        with contextlib.suppress(Exception):
            await self._reply(  # type: ignore[attr-defined]
                t_chat,
                f"📌 <b>已迁入{tier_label}</b>\n"
                f"• 会话：<b>{escape_html(title)}</b> (<code>{escape_html(wxid)}</code>)\n"
                f"• 如需移回，可在本话题发送 <code>{reverse_cmd}</code>（或拆出独立群发 <code>/togroup</code>）。",
                topic_id=t_tid,
            )

        old_binding = res.get("old_binding")
        close_after: tuple[int, int] | None = None
        if old_binding is not None:
            old_chat, old_tid = int(old_binding[0]), int(old_binding[1])
            if old_tid > 0 and (old_chat, old_tid) == (invoke_chat_id, invoke_topic_id):
                close_after = (old_chat, old_tid)
                return (
                    f"📦 <b>{escape_html(title)}</b> (<code>{escape_html(wxid)}</code>) 已迁入{tier_label} "
                    f"<code>{t_chat}:{t_tid}</code>，后续收发请前往新话题进行（本话题将自动关闭以保留历史记录）。",
                    buttons,
                    close_after,
                )
            if (old_chat, old_tid) != (invoke_chat_id, invoke_topic_id):
                notice = (
                    f"📦 <b>{escape_html(title)}</b> (<code>{escape_html(wxid)}</code>) 已迁入{tier_label} "
                    f"<code>{t_chat}:{t_tid}</code>，后续收发请前往新话题进行（本话题已自动关闭以保留历史记录）。"
                )
                with contextlib.suppress(Exception):
                    await self._reply(old_chat, notice, topic_id=old_tid, buttons=buttons)  # type: ignore[attr-defined]
                if old_tid > 0:
                    await self.core._close_forum_topic(old_chat, old_tid)

        return (
            f"✅ <b>已迁入{tier_label}</b>：{escape_html(title)} (<code>{escape_html(wxid)}</code>)\n"
            f"绑定位置：话题 <code>{t_chat}:{t_tid}</code>",
            buttons,
            close_after,
        )

    async def _run_tier_move_command(
        self,
        *,
        tier: str,
        arg: str,
        chat_id: int,
        topic_id: int = 0,
        is_private: bool = True,
    ) -> str:
        cmd_name = "/tomain" if tier == "main" else "/toarchive"
        action_label = "迁入 Main 主话题群" if tier == "main" else "归档至 Archive 话题群"
        if self.core.mode != "topics":
            return await self._reply(  # type: ignore[attr-defined]
                chat_id,
                f"ℹ️ 当前为 <code>groups</code> 模式，请先发送 <code>/mode topics</code> 切换为话题模式后再使用 <code>{cmd_name}</code>。",
                topic_id=topic_id,
            )

        store = self.core.store
        if tier == "main" and not store.main_forum_chat:
            return await self._reply(  # type: ignore[attr-defined]
                chat_id,
                "ℹ️ 尚未配置 Main 主话题群，请先在主话题超级群内发送 <code>/mainforum</code>。",
                topic_id=topic_id,
            )
        if tier == "archive" and not (store.forum_chat or (self.core.config.oa_forum_enabled and store.oa_forum_chat)):
            return await self._reply(  # type: ignore[attr-defined]
                chat_id,
                "ℹ️ 尚未配置默认/Archive 话题群，请先在归档超级群内发送 <code>/forum</code>。",
                topic_id=topic_id,
            )

        kw = arg.strip()
        if not kw:
            if not is_private and chat_id < 0:
                thread_id = self.core.resolve_thread_for_tg(chat_id, topic_id)
                if not thread_id:
                    return await self._reply(  # type: ignore[attr-defined]
                        chat_id,
                        f"当前群组/话题尚未绑定微信会话，请发送 <code>{cmd_name} 关键词</code> 或先 <code>/link</code> 绑定。",
                        topic_id=topic_id,
                    )
                text, buttons, close_after = await self._execute_forum_tier_move(
                    thread_id,
                    tier=tier,
                    invoke_chat_id=chat_id,
                    invoke_topic_id=topic_id,
                )
                reply = await self._reply(chat_id, text, topic_id=topic_id, buttons=buttons)  # type: ignore[attr-defined]
                if close_after is not None:
                    await self.core._close_forum_topic(close_after[0], close_after[1])
                return reply
            return await self._reply(  # type: ignore[attr-defined]
                chat_id,
                f"用法：<code>{cmd_name} 关键词或wxid</code>（或在已绑定话题内直接发送 <code>{cmd_name}</code> 一键{action_label}；批量操作请用 <code>/linkmany</code>）",
                topic_id=topic_id,
            )

        contacts = await self._load_searchable_contacts()  # type: ignore[attr-defined]
        exact = next((c for c in contacts if str(c.get("wxid") or "").lower() == kw.lower()), None)
        if exact is not None:
            text, buttons, close_after = await self._execute_forum_tier_move(
                str(exact["wxid"]),
                tier=tier,
                invoke_chat_id=chat_id,
                invoke_topic_id=topic_id,
            )
            reply = await self._reply(chat_id, text, topic_id=topic_id, buttons=buttons)  # type: ignore[attr-defined]
            if close_after is not None:
                await self.core._close_forum_topic(close_after[0], close_after[1])
            return reply

        matches = search_contacts_ranked(contacts, kw, limit=8)
        if not matches:
            if _looks_like_wxid_token(kw):
                text, buttons, close_after = await self._execute_forum_tier_move(
                    kw,
                    tier=tier,
                    invoke_chat_id=chat_id,
                    invoke_topic_id=topic_id,
                )
                reply = await self._reply(chat_id, text, topic_id=topic_id, buttons=buttons)  # type: ignore[attr-defined]
                if close_after is not None:
                    await self.core._close_forum_topic(close_after[0], close_after[1])
                return reply
            return await self._reply(  # type: ignore[attr-defined]
                chat_id,
                f"未找到匹配 <code>{escape_html(kw)}</code> 的联系人或群聊。",
                topic_id=topic_id,
            )

        if len(matches) == 1:
            text, buttons, close_after = await self._execute_forum_tier_move(
                str(matches[0]["wxid"]),
                tier=tier,
                invoke_chat_id=chat_id,
                invoke_topic_id=topic_id,
            )
            reply = await self._reply(chat_id, text, topic_id=topic_id, buttons=buttons)  # type: ignore[attr-defined]
            if close_after is not None:
                await self.core._close_forum_topic(close_after[0], close_after[1])
            return reply

        action_key = "tomain" if tier == "main" else "toarchive"
        icon_prefix = "⭐" if tier == "main" else "📥"
        rows: list[list[Any]] = []
        for c in matches:
            c_wxid = str(c.get("wxid") or "")
            name = str(c.get("remark") or c.get("nickname") or c_wxid)
            badge = _forum_contact_badge(c)
            tag = self._short_binding_tag(c_wxid)
            cb = self._register_ui_token(  # type: ignore[attr-defined]
                {"action": action_key, "wxid": c_wxid, "chat_id": chat_id, "topic_id": topic_id}
            )
            rows.append([Button.inline(f"{icon_prefix} {badge} {name[:22]}{tag}", cb)])
        rows.append([Button.inline("✖️ 取消", self._register_ui_token({"action": "cancel"}))])  # type: ignore[attr-defined]
        return await self._reply(  # type: ignore[attr-defined]
            chat_id,
            f"🔍 找到 {len(matches)} 个匹配 <code>{escape_html(kw)}</code> 的会话，请点击要{action_label}的项：",
            topic_id=topic_id,
            buttons=rows,
        )

    async def _cmd_tomain(
        self,
        *,
        arg: str,
        chat_id: int,
        topic_id: int = 0,
        is_private: bool = True,
        **_kw: Any,
    ) -> str:
        return await self._run_tier_move_command(
            tier="main",
            arg=arg,
            chat_id=chat_id,
            topic_id=topic_id,
            is_private=is_private,
        )

    async def _cmd_toarchive(
        self,
        *,
        arg: str,
        chat_id: int,
        topic_id: int = 0,
        is_private: bool = True,
        **_kw: Any,
    ) -> str:
        return await self._run_tier_move_command(
            tier="archive",
            arg=arg,
            chat_id=chat_id,
            topic_id=topic_id,
            is_private=is_private,
        )
