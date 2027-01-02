"""Dual-forum (`Main` + `Archive`) commands (`/mainforum`, `/tomain`, `/toarchive`) & `/linkmany` mixin."""
from __future__ import annotations

import asyncio
import contextlib
import secrets
from typing import TYPE_CHECKING, Any

from telethon import Button

from .formatting import escape_html
from .pinyin import search_contacts_ranked
from .utils.cache import BoundedLRUCache
from .webapp.auth import is_strict_owner

if TYPE_CHECKING:
    from .core import BridgeCore

LINKMANY_CALLBACK_SUBPREFIX = "lm:"
LINKMANY_PAGE_SIZE = 8
LINKMANY_MAX_SELECTED = 50
LINKMANY_FLOOD_RETRY_MAX_SEC = 30.0


def _extract_flood_wait_seconds(exc: BaseException) -> float | None:
    secs = getattr(exc, "seconds", None)
    if isinstance(secs, (int, float)) and float(secs) > 0:
        return float(secs)
    return None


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
        oa_active = store.oa_forum_chat if self.core.config.oa_forum_enabled else None
        if tg_topic <= 0:
            return "独立群"
        if store.main_forum_chat and tg_chat == store.main_forum_chat:
            return "⭐主群话题"
        if oa_active and tg_chat == oa_active:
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
        oa_active = store.oa_forum_chat if self.core.config.oa_forum_enabled else None
        if store.main_forum_chat and d_chat == store.main_forum_chat:
            return " · ⭐主群"
        if oa_active and d_chat == oa_active:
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
        if self.core.mode == "topics" and store.get("mode") is None:
            store.set_mode("topics")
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

    # --- /linkmany interactive multi-select batch topic picker ------------
    def _ensure_linkmany_state(self) -> BoundedLRUCache[str, dict[str, Any]]:
        cache = getattr(self, "_linkmany_sessions", None)
        if cache is None:
            cache = BoundedLRUCache(max_items=32, ttl_sec=1800.0)
            self._linkmany_sessions = cache  # type: ignore[attr-defined]
        if not hasattr(self, "_linkmany_step_delay_sec"):
            self._linkmany_step_delay_sec = 0.35  # type: ignore[attr-defined]
        return cache

    def _resolve_linkmany_target(
        self,
        *,
        chat_id: int,
        is_private: bool,
        is_forum: bool,
    ) -> tuple[int | None, str, str | None]:
        if self.core.mode != "topics":
            return (
                None,
                "",
                "ℹ️ 当前为 <code>groups</code> 模式，请先发送 <code>/mode topics</code> 切换为话题模式后再使用 <code>/linkmany</code>。",
            )
        store = self.core.store
        if is_private or chat_id > 0:
            if store.main_forum_chat:
                return store.main_forum_chat, "Main 主话题群", None
            if store.forum_chat:
                return store.forum_chat, "默认话题群", None
            return (
                None,
                "",
                "ℹ️ 尚未配置目标话题超级群，请先在主话题超级群发送 <code>/mainforum</code>（或在默认超级群发送 <code>/forum</code>）。",
            )

        oa_active = store.oa_forum_chat if self.core.config.oa_forum_enabled else None
        known_forums = {c for c in (store.main_forum_chat, store.forum_chat, oa_active) if c is not None}
        if not is_forum and chat_id not in known_forums:
            return (
                None,
                "",
                "⚠️ 当前群组未开启话题（Forum），请在机器人私聊或开启话题的超级群内执行 <code>/linkmany</code>。",
            )
        if store.main_forum_chat and chat_id == store.main_forum_chat:
            return chat_id, "Main 主话题群", None
        if store.forum_chat and chat_id == store.forum_chat:
            return chat_id, "Archive 话题群", None
        if oa_active and chat_id == oa_active:
            return chat_id, "公众号话题群", None
        return chat_id, f"本话题超级群 ({chat_id})", None

    async def _build_linkmany_pool(self, query: str, target_chat: int) -> list[dict[str, Any]]:
        contacts = await self._load_searchable_contacts()  # type: ignore[attr-defined]
        by_wxid: dict[str, dict[str, Any]] = {}
        for c in contacts:
            w = str(c.get("wxid") or "").strip()
            if w:
                by_wxid[w] = dict(c)

        store = self.core.store
        for wx_thread, _tg_c, _tg_t, title, _ts in store.list_all_topics():
            if wx_thread and wx_thread not in self.core.config.skip_threads and wx_thread not in by_wxid:
                by_wxid[wx_thread] = {
                    "wxid": wx_thread,
                    "nickname": title or wx_thread,
                    "is_group": wx_thread.endswith(("@chatroom", "@im.chatroom")),
                    "is_official_account": wx_thread.startswith("gh_"),
                }

        all_items = list(by_wxid.values())
        if query:
            return search_contacts_ranked(all_items, query, limit=500)

        arc_chat = store.forum_chat

        def _sort_key(item: dict[str, Any]) -> tuple[int, str]:
            w = str(item.get("wxid") or "")
            is_oa = bool(item.get("is_official_account")) or w.startswith("gh_")
            dest = self._existing_destination(w)  # type: ignore[attr-defined]
            if dest is not None and dest[0] == target_chat and dest[1] > 0:
                bucket = 3
            elif arc_chat and dest is not None and dest[0] == arc_chat and dest[1] > 0 and arc_chat != target_chat:
                bucket = 0
            elif is_oa:
                bucket = 4
            elif dest is None:
                bucket = 1
            else:
                bucket = 2
            disp = str(item.get("remark") or item.get("nickname") or w)
            return bucket, disp

        return sorted(all_items, key=_sort_key)

    def _filter_linkmany_indices(self, session: dict[str, Any]) -> list[int]:
        pool: list[dict[str, Any]] = session["pool"]
        tab = str(session.get("tab") or "all")
        has_query = bool(session.get("query"))
        target_chat = int(session["target_chat"])
        arc_chat = self.core.store.forum_chat
        indices: list[int] = []

        for idx, item in enumerate(pool):
            w = str(item.get("wxid") or "")
            is_group = bool(item.get("is_group")) or w.endswith(("@chatroom", "@im.chatroom"))
            is_oa = bool(item.get("is_official_account")) or w.startswith("gh_")
            if tab == "direct":
                if not is_group and not is_oa:
                    indices.append(idx)
            elif tab == "group":
                if is_group:
                    indices.append(idx)
            elif tab == "oa":
                if is_oa:
                    indices.append(idx)
            elif tab == "archive":
                dest = self._existing_destination(w)  # type: ignore[attr-defined]
                if (
                    dest is not None
                    and dest[1] > 0
                    and dest[0] != target_chat
                    and (arc_chat is None or dest[0] == arc_chat)
                ):
                    indices.append(idx)
            else:
                if has_query or not is_oa:
                    indices.append(idx)
        return indices

    def _render_linkmany_panel(
        self,
        sid: str,
        session: dict[str, Any],
    ) -> tuple[str, list[list[Any]]]:
        from .commands import UI_CALLBACK_PREFIX

        target_chat = int(session["target_chat"])
        target_label = str(session["target_label"])
        query = str(session.get("query") or "")
        tab = str(session.get("tab") or "all")
        selected: set[str] = session["selected"]
        pool: list[dict[str, Any]] = session["pool"]

        filtered = self._filter_linkmany_indices(session)
        total_items = len(filtered)
        total_pages = max(1, (total_items + LINKMANY_PAGE_SIZE - 1) // LINKMANY_PAGE_SIZE)
        page = max(0, min(int(session.get("page") or 0), total_pages - 1))
        session["page"] = page

        start = page * LINKMANY_PAGE_SIZE
        page_indices = filtered[start : start + LINKMANY_PAGE_SIZE]
        pfx = f"{UI_CALLBACK_PREFIX}{LINKMANY_CALLBACK_SUBPREFIX}{sid}:"

        tab_defs = (
            ("all", "全部"),
            ("direct", "👤好友"),
            ("group", "👥群聊"),
            ("archive", "📥归档"),
            ("oa", "📰公号"),
        )
        tab_row = [
            Button.inline(f"•{lbl}•" if tab == key else lbl, f"{pfx}f:{key}")
            for key, lbl in tab_defs
        ]
        rows: list[list[Any]] = [tab_row]

        for idx in page_indices:
            item = pool[idx]
            w = str(item.get("wxid") or "")
            name = str(item.get("remark") or item.get("nickname") or w)
            badge = _forum_contact_badge(item)
            dest = self._existing_destination(w)  # type: ignore[attr-defined]
            in_target = dest is not None and dest[0] == target_chat and dest[1] > 0
            check = "✅" if in_target else ("☑️" if w in selected else "⬜")
            tag = self._short_binding_tag(w, target_chat=target_chat)
            rows.append([Button.inline(f"{check} {badge} {name[:20]}{tag}", f"{pfx}t:{idx}")])

        nav_row: list[Any] = []
        if page > 0:
            nav_row.append(Button.inline("⬅️ 上页", f"{pfx}p:{page - 1}"))
        if page_indices:
            nav_row.append(Button.inline("☑️ 本页全选", f"{pfx}a:{page}"))
        if selected:
            nav_row.append(Button.inline("🧹 清空", f"{pfx}clr"))
        if page + 1 < total_pages:
            nav_row.append(Button.inline("下页 ➡️", f"{pfx}p:{page + 1}"))
        if nav_row:
            rows.append(nav_row)

        rows.append(
            [
                Button.inline(f"✅ 批量绑定 ({len(selected)})", f"{pfx}ok"),
                Button.inline("✖️ 取消", f"{pfx}x"),
            ]
        )

        q_note = f" · 搜索：<code>{escape_html(query)}</code>" if query else ""
        empty_note = "\n\n<i>当前筛选分类下暂无候选会话，可点击上方标签切换分类。</i>" if not page_indices else ""
        header = (
            f"🗂 <b>批量绑定会话至 {escape_html(target_label)}</b>\n"
            f"目标群：<code>{target_chat}</code>{q_note}\n"
            f"候选：共 <code>{total_items}</code> 项（第 <code>{page + 1}/{total_pages}</code> 页） · "
            f"已勾选：<b>{len(selected)}</b> 项"
            f"{empty_note}"
        )
        return header, rows

    async def _cmd_linkmany(
        self,
        *,
        arg: str,
        chat_id: int,
        topic_id: int = 0,
        is_private: bool = True,
        is_forum: bool = False,
        **_kw: Any,
    ) -> str:
        target_chat, target_label, err = self._resolve_linkmany_target(
            chat_id=chat_id,
            is_private=is_private,
            is_forum=is_forum,
        )
        if err or target_chat is None:
            return await self._reply(chat_id, err or "❌ 未找到目标话题超级群。", topic_id=topic_id)  # type: ignore[attr-defined]

        query = arg.strip()
        pool = await self._build_linkmany_pool(query, target_chat)
        if not pool:
            hint = (
                f"未找到匹配 <code>{escape_html(query)}</code> 的微信联系人或群聊。"
                if query
                else "暂未加载到可用的微信联系人列表，请确认微信已在线后重试。"
            )
            return await self._reply(chat_id, hint, topic_id=topic_id)  # type: ignore[attr-defined]

        cache = self._ensure_linkmany_state()
        sid = secrets.token_hex(3)
        session: dict[str, Any] = {
            "target_chat": target_chat,
            "target_label": target_label,
            "query": query,
            "tab": "all",
            "page": 0,
            "pool": pool,
            "selected": set(),
            "busy": False,
        }
        cache[sid] = session
        text, buttons = self._render_linkmany_panel(sid, session)
        return await self._reply(chat_id, text, topic_id=topic_id, buttons=buttons)  # type: ignore[attr-defined]

    async def _handle_linkmany_callback(
        self,
        sub_data: str,
        *,
        sender_id: int | None,
        chat_id: int,
        msg_id: int,
        ack_fn: Any = None,
    ) -> dict[str, Any]:
        if not is_strict_owner(self.core.store.owner, sender_id):
            return {"status": "forbidden", "toast": "⛔ 无权操作此面板", "alert": True}

        parts = sub_data.split(":")
        if len(parts) < 2:
            return {"status": "ignored", "toast": ""}
        sid, op = parts[0], parts[1]
        arg = parts[2] if len(parts) > 2 else ""

        cache = self._ensure_linkmany_state()
        session = cache.get(sid)
        if session is None:
            return {"status": "expired", "toast": "⚠️ 该批量选择面板已过期，请重新发送 /linkmany", "alert": True}

        if session.get("busy"):
            return {"status": "busy", "toast": "⏳ 正在批量创建话题，请稍候..."}

        target_chat = int(session["target_chat"])
        pool: list[dict[str, Any]] = session["pool"]
        selected: set[str] = session["selected"]

        if op == "x":
            cache.pop(sid, None)
            await self._edit_or_send(chat_id, msg_id, "已取消批量绑定。")  # type: ignore[attr-defined]
            return {"status": "cancelled", "toast": "已取消"}

        if op == "f" and arg in ("all", "direct", "group", "archive", "oa"):
            session["tab"] = arg
            session["page"] = 0
            cache[sid] = session
            text, buttons = self._render_linkmany_panel(sid, session)
            await self._edit_or_send(chat_id, msg_id, text, buttons=buttons)  # type: ignore[attr-defined]
            return {"status": "tab_switched", "toast": ""}

        if op == "p" and arg.lstrip("-").isdigit():
            session["page"] = max(0, int(arg))
            cache[sid] = session
            text, buttons = self._render_linkmany_panel(sid, session)
            await self._edit_or_send(chat_id, msg_id, text, buttons=buttons)  # type: ignore[attr-defined]
            return {"status": "page_switched", "toast": ""}

        if op == "clr":
            selected.clear()
            cache[sid] = session
            text, buttons = self._render_linkmany_panel(sid, session)
            await self._edit_or_send(chat_id, msg_id, text, buttons=buttons)  # type: ignore[attr-defined]
            return {"status": "cleared", "toast": "已清空勾选"}

        if op == "t" and arg.isdigit():
            idx = int(arg)
            if idx < 0 or idx >= len(pool):
                return {"status": "ignored", "toast": ""}
            w = str(pool[idx].get("wxid") or "")
            dest = self._existing_destination(w)  # type: ignore[attr-defined]
            if dest is not None and dest[0] == target_chat and dest[1] > 0:
                return {"status": "already_bound", "toast": "ℹ️ 该会话已绑定在目标群内，无需重复添加"}
            if w in selected:
                selected.discard(w)
                toast = "已取消勾选"
            else:
                if len(selected) >= LINKMANY_MAX_SELECTED:
                    return {
                        "status": "cap_reached",
                        "toast": f"⚠️ 单次最多勾选 {LINKMANY_MAX_SELECTED} 个会话，请先提交本批",
                        "alert": True,
                    }
                selected.add(w)
                toast = f"已勾选 ({len(selected)})"
            cache[sid] = session
            text, buttons = self._render_linkmany_panel(sid, session)
            await self._edit_or_send(chat_id, msg_id, text, buttons=buttons)  # type: ignore[attr-defined]
            return {"status": "toggled", "toast": toast, "selected_count": len(selected)}

        if op == "a" and arg.isdigit():
            page_num = max(0, int(arg))
            filtered = self._filter_linkmany_indices(session)
            slice_indices = filtered[page_num * LINKMANY_PAGE_SIZE : (page_num + 1) * LINKMANY_PAGE_SIZE]
            added = 0
            for idx in slice_indices:
                if len(selected) >= LINKMANY_MAX_SELECTED:
                    break
                w = str(pool[idx].get("wxid") or "")
                dest = self._existing_destination(w)  # type: ignore[attr-defined]
                if dest is not None and dest[0] == target_chat and dest[1] > 0:
                    continue
                if w not in selected:
                    selected.add(w)
                    added += 1
            cache[sid] = session
            text, buttons = self._render_linkmany_panel(sid, session)
            await self._edit_or_send(chat_id, msg_id, text, buttons=buttons)  # type: ignore[attr-defined]
            return {"status": "selected_page", "toast": f"本页新增勾选 {added} 项（共 {len(selected)} 项）"}

        if op == "ok":
            if not selected:
                return {"status": "empty", "toast": "ℹ️ 请先点击列表勾选至少 1 个会话", "alert": True}
            return await self._execute_linkmany_commit(
                sid,
                session,
                chat_id=chat_id,
                msg_id=msg_id,
                ack_fn=ack_fn,
            )

        return {"status": "ignored", "toast": ""}

    async def _execute_linkmany_commit(
        self,
        sid: str,
        session: dict[str, Any],
        *,
        chat_id: int,
        msg_id: int,
        ack_fn: Any = None,
    ) -> dict[str, Any]:
        from .commands import UI_CALLBACK_PREFIX

        cache = self._ensure_linkmany_state()
        session["busy"] = True
        cache[sid] = session

        target_chat = int(session["target_chat"])
        target_label = str(session["target_label"])
        pool: list[dict[str, Any]] = session["pool"]
        selected: set[str] = session["selected"]
        ordered_items = [item for item in pool if str(item.get("wxid") or "") in selected]
        step_delay = max(0.0, float(getattr(self, "_linkmany_step_delay_sec", 0.35)))
        flood_margin = 1.0 if step_delay > 0 else 0.01

        moved = 0
        skipped = 0
        completed_wxids: set[str] = set()
        moved_links: list[str] = []
        errors: list[str] = []
        aborted_flood_sec: float | None = None

        try:
            if callable(ack_fn):
                with contextlib.suppress(Exception):
                    await ack_fn(f"⏳ 开始批量创建 {len(ordered_items)} 个话题...", False)

            await self._edit_or_send(  # type: ignore[attr-defined]
                chat_id,
                msg_id,
                f"⏳ <b>正在批量创建并绑定 {len(ordered_items)} 个话题至 {escape_html(target_label)}</b>，请稍候...",
                buttons=None,
            )

            for idx, item in enumerate(ordered_items):
                wxid = str(item.get("wxid") or "")
                is_group = bool(item.get("is_group")) or wxid.endswith(("@chatroom", "@im.chatroom"))
                is_oa = bool(item.get("is_official_account")) or wxid.startswith("gh_")
                fallback_name = str(item.get("remark") or item.get("nickname") or wxid)

                res: dict[str, Any] | None = None
                for attempt in range(2):
                    try:
                        res = await self.core.move_thread_to_forum_topic(
                            wxid,
                            target_forum=target_chat,
                            is_group=is_group,
                            is_official_account=is_oa,
                            fallback_name=fallback_name,
                        )
                        break
                    except Exception as exc:
                        fw_sec = _extract_flood_wait_seconds(exc)
                        if fw_sec is not None:
                            if attempt == 0 and fw_sec <= LINKMANY_FLOOD_RETRY_MAX_SEC:
                                await asyncio.sleep(fw_sec + flood_margin)
                                continue
                            aborted_flood_sec = fw_sec
                            break
                        errors.append(f"{fallback_name}: {str(exc)[:60]}")
                        break

                if aborted_flood_sec is not None:
                    break
                if res is None:
                    continue

                completed_wxids.add(wxid)
                if res.get("status") == "already_in_forum":
                    skipped += 1
                    continue

                moved += 1
                t_tid = int(res["tg_topic"])
                title = str(res.get("title") or fallback_name)
                jump = res.get("jump_url")
                if len(moved_links) < 10:
                    if jump:
                        moved_links.append(f'• <a href="{jump}"><b>{escape_html(title)}</b></a>')
                    else:
                        moved_links.append(f"• <b>{escape_html(title)}</b> (<code>{target_chat}:{t_tid}</code>)")

                with contextlib.suppress(Exception):
                    await self._reply(  # type: ignore[attr-defined]
                        target_chat,
                        f"📌 <b>已批量迁入 {escape_html(target_label)}</b>\n"
                        f"• 会话：<b>{escape_html(title)}</b> (<code>{escape_html(wxid)}</code>)",
                        topic_id=t_tid,
                    )

                old_binding = res.get("old_binding")
                if old_binding is not None:
                    old_chat, old_tid = int(old_binding[0]), int(old_binding[1])
                    if (old_chat, old_tid) != (target_chat, t_tid):
                        btns = [[Button.url(f"↗️ 打开{target_label}话题", jump)]] if jump else None
                        close_clause = "，本话题已自动关闭以保留历史记录。" if old_tid > 0 else "，后续收发请前往新话题进行。"
                        notice = (
                            f"📦 <b>{escape_html(title)}</b> (<code>{escape_html(wxid)}</code>) 已迁入 "
                            f"{escape_html(target_label)} <code>{target_chat}:{t_tid}</code>{close_clause}"
                        )
                        with contextlib.suppress(Exception):
                            await self._reply(old_chat, notice, topic_id=old_tid, buttons=btns)  # type: ignore[attr-defined]
                        if old_tid > 0:
                            await self.core._close_forum_topic(old_chat, old_tid)

                if step_delay > 0 and idx + 1 < len(ordered_items):
                    await asyncio.sleep(step_delay)
        finally:
            session["busy"] = False

        selected.difference_update(completed_wxids)
        remaining = len(selected)
        is_partial = aborted_flood_sec is not None or bool(errors)
        retry_buttons: list[list[Any]] | None = None
        if is_partial and selected:
            cache[sid] = session
            pfx = f"{UI_CALLBACK_PREFIX}{LINKMANY_CALLBACK_SUBPREFIX}{sid}:"
            retry_buttons = [
                [
                    Button.inline(f"🔄 继续重试剩余 ({remaining})", f"{pfx}ok"),
                    Button.inline("🔙 返回面板", f"{pfx}p:{session.get('page', 0)}"),
                ],
                [Button.inline("✖️ 关闭", f"{pfx}x")],
            ]
        else:
            cache.pop(sid, None)

        header_icon = "⚠️" if is_partial else "✅"
        summary_lines = [
            f"{header_icon} <b>批量绑定至 {escape_html(target_label)} {'部分完成' if is_partial else '完成'}</b>",
            f"• 成功新建/迁移：<b>{moved}</b> 个",
        ]
        if skipped:
            summary_lines.append(f"• 原已在目标群跳过：<code>{skipped}</code> 个")
        if aborted_flood_sec is not None:
            rem_names = [
                escape_html(str(it.get("remark") or it.get("nickname") or it.get("wxid") or ""))
                for it in ordered_items
                if str(it.get("wxid") or "") in selected
            ][:5]
            rem_preview = f"（{'、'.join(rem_names)}{'…' if remaining > 5 else ''}）" if rem_names else ""
            summary_lines.append(
                f"• 触发 Telegram 建话题限流（需等待 <code>{int(round(aborted_flood_sec))}s</code>），"
                f"剩余 <code>{remaining}</code> 个已为你保留勾选{rem_preview}，稍后点击下方按钮即可继续。"
            )
        if errors:
            shown_errs = "；".join(escape_html(e) for e in errors[:3])
            more_tag = f" 等共 {len(errors)} 项" if len(errors) > 3 else ""
            summary_lines.append(f"• 失败：<code>{len(errors)}</code> 个（{shown_errs}{more_tag}）")
        if moved_links:
            summary_lines.append("\n<b>已绑定话题直达：</b>\n" + "\n".join(moved_links))

        await self._edit_or_send(chat_id, msg_id, "\n".join(summary_lines), buttons=retry_buttons)  # type: ignore[attr-defined]
        return {
            "status": "linkmany_partial" if is_partial else "linkmany_done",
            "moved": moved,
            "skipped": skipped,
            "errors": len(errors),
            "remaining": remaining,
            "toast": f"{'⚠️ 部分完成' if is_partial else '✅ 批量绑定完成'} ({moved})",
        }
