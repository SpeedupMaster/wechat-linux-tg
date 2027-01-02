"""P1 Group @mention regression tests: zero duplicate paste, CJK popup trigger, mid-sentence order, & @all."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tg_bridge.config import BridgeConfig
from tg_bridge.core import BridgeCore
from tg_bridge.store import Store
from wechat_box.atspi_tree import AtspiNode
from wechat_box.ui.locators_chat import find_mention_popup_candidates
from wechat_box.ui.queue import UIQueue
from wechat_box.x11_input import JitterConfig


def _make_group_chat_tree(title: str, popup_candidates: list[str] | None = None) -> AtspiNode:
    children: list[AtspiNode] = [
        AtspiNode(
            role="panel",
            name="会话列表",
            bounds=(60, 0, 250, 800),
            children=[AtspiNode(role="list item", name=title, bounds=(70, 80, 220, 56))],
        ),
        AtspiNode(
            role="panel",
            name="聊天面板",
            bounds=(310, 0, 970, 800),
            children=[
                AtspiNode(role="label", name=title, bounds=(340, 16, 300, 32)),
                AtspiNode(
                    role="text",
                    name="输入",
                    states=frozenset({"editable", "visible", "showing"}),
                    bounds=(330, 660, 900, 100),
                ),
                AtspiNode(role="push button", name="发送(S)", bounds=(1140, 760, 90, 30)),
            ],
        ),
    ]
    if popup_candidates is not None:
        children.append(
            AtspiNode(
                role="popup menu",
                name="@提醒",
                bounds=(350, 420, 220, 220),
                children=[
                    AtspiNode(role="menu item", name=cand, bounds=(355, 425 + idx * 32, 200, 28))
                    for idx, cand in enumerate(popup_candidates)
                ],
            )
        )
    return AtspiNode(
        role="application",
        name="wechat",
        children=[AtspiNode(role="frame", name="微信", bounds=(0, 0, 1280, 800), children=children)],
    )


class _SimComposerX11:
    """Simulates a real WeChat composer input buffer + X11 event recorder."""

    def __init__(self, on_trigger_at: Any = None) -> None:
        self.events: list[tuple[str, Any]] = []
        self.clipboard: str = ""
        self.composer: str = ""
        self.on_trigger_at = on_trigger_at

    async def set_clipboard_text(self, text: str) -> None:
        self.clipboard = text
        self.events.append(("clipboard_text", text))

    async def set_clipboard_png(self, png_bytes: bytes) -> None:
        self.events.append(("clipboard_png", len(png_bytes)))

    async def set_clipboard_files(self, paths: Any) -> None:
        self.events.append(("clipboard_files", [str(p) for p in paths]))

    async def clear_clipboard(self) -> None:
        self.clipboard = ""
        self.events.append(("clear_clipboard", None))

    async def hotkey(self, *keys: str) -> None:
        self.events.append(("hotkey", tuple(keys)))
        if keys == ("ctrl", "v"):
            self.composer += self.clipboard

    async def key_press(self, key: str) -> None:
        self.events.append(("key_press", key))
        if key == "BackSpace" and self.composer:
            self.composer = self.composer[:-1]

    async def type_text(self, text: str) -> None:
        self.events.append(("type_text", text))
        self.composer += text
        if "@" in text and callable(self.on_trigger_at):
            self.on_trigger_at(text)

    async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
        self.events.append(("click", (x, y, button, clicks)))

    async def mouse_down(self, x: int, y: int, *, button: int = 1) -> None:
        pass

    async def mouse_up(self, *, button: int = 1) -> None:
        pass

    async def key_down(self, key: str) -> None:
        pass

    async def key_up(self, key: str) -> None:
        pass

    async def capture_screen_png(self) -> bytes:
        return b""


@pytest.mark.asyncio
async def test_extract_group_mentions_all_synonyms_email_guard_and_substring_collision(tmp_path: Path) -> None:
    store = Store(tmp_path / "mentions.db")

    class _FakeWechat:
        async def group_members(self, room_id: str) -> dict[str, Any]:
            return {
                "room_id": room_id,
                "members": [
                    {"wxid": "wxid_alice_dev", "display_name": "Alice Dev", "nickname": "Alice Dev"},
                    {"wxid": "wxid_alice", "display_name": "Alice", "nickname": "Alice"},
                    {"wxid": "wxid_zs", "display_name": "张总", "nickname": "张三"},
                ],
            }

    cfg = BridgeConfig(tg_api_id=1, tg_api_hash="h", tg_bot_token="123:ABC", data_dir=tmp_path)
    core = BridgeCore(cfg, store, wechat=_FakeWechat(), bot=None)  # type: ignore[arg-type]

    try:
        # 1. Substring member `Alice` must NOT spuriously match inside `@Alice Dev`
        m_sub = await core._extract_group_mentions("room@chatroom", "Hi @Alice Dev please review")
        assert m_sub == [{"wxid": "wxid_alice_dev", "display_name": "Alice Dev"}]

        # 2. `@all` / `@所有人` / `@全体成员` recognized, while emails & `@allen` are ignored
        for all_msg in ("@all 今晚发版", "请@所有人 看公告", "通知 @全体成员 开会"):
            m_all = await core._extract_group_mentions("room@chatroom", all_msg)
            assert len(m_all) == 1
            assert m_all[0]["wxid"] == "notify@all"
            assert m_all[0]["display_name"] == "所有人"

        assert await core._extract_group_mentions("room@chatroom", "发邮件给 support@all.com 或找 @allen") == []

        # 3. Nickname match records `matched_token` so UIQueue strips `@张三` cleanly
        m_nick = await core._extract_group_mentions("room@chatroom", "@张三 麻烦看下")
        assert m_nick == [{"wxid": "wxid_zs", "display_name": "张总", "matched_token": "张三"}]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_uiqueue_group_mentions_no_duplicate_paste_leading_and_mid_sentence() -> None:
    popup_members = ["鲍勃", "Alice"]
    state = {"root": _make_group_chat_tree("项目群 (12)", popup_candidates=None)}
    clicked_names: list[str] = []

    def _on_at(_typed: str) -> None:
        state["root"] = _make_group_chat_tree("项目群 (12)", popup_candidates=popup_members)

    x11 = _SimComposerX11(on_trigger_at=_on_at)

    def _click_node(node: AtspiNode) -> bool:
        if node.role == "menu item":
            clicked_names.append(node.display_text)
            # Simulate WeChat replacing `@` / `@filter` in composer with `@<name>\u2005`
            if "@" in x11.composer:
                x11.composer = x11.composer.rsplit("@", 1)[0] + f"@{node.display_text}\u2005"
            state["root"] = _make_group_chat_tree("项目群 (12)", popup_candidates=None)
        return True

    atspi = SimpleNamespace(get_wechat_root=lambda: state["root"], click_node=_click_node)
    watcher = SimpleNamespace(
        resolve_contact_target=lambda tid: {
            "thread_id": tid,
            "expected_titles": ["项目群"],
            "search_term": "项目群",
            "is_group": True,
        },
        get_max_local_id=lambda _tid: 1,
        wait_for_outbound_message=lambda tid, bid, timeout=5.0: asyncio.sleep(
            0, result={"local_id": bid + 1, "svr_id": "99", "msg_uid": f"{tid}:{bid + 1}"}
        ),
    )

    ui = UIQueue(
        atspi=atspi,  # type: ignore[arg-type]
        x11=x11,  # type: ignore[arg-type]
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
        mention_settle_sec=0.0,
    )

    # 1. Leading CJK mention: must NOT call type_text("@鲍勃") and must NOT double-paste `@鲍勃`!
    await ui.send_text(
        "room@chatroom",
        "@鲍勃 看这组图",
        mentions=[{"wxid": "wxid_bob", "display_name": "鲍勃"}],
    )
    assert ("type_text", "@鲍勃") not in x11.events
    assert "鲍勃" in clicked_names
    assert x11.composer.count("@鲍勃") == 1
    assert x11.composer == "@鲍勃\u2005看这组图"

    # 2. Mid-sentence multi-mention: preserves exact sentence order with zero duplication!
    x11.composer = ""
    x11.events.clear()
    clicked_names.clear()
    await ui.send_text(
        "room@chatroom",
        "请 @鲍勃 和 @Alice 审批",
        mentions=[
            {"wxid": "wxid_bob", "display_name": "鲍勃"},
            {"wxid": "wxid_alice", "display_name": "Alice"},
        ],
    )
    assert clicked_names == ["鲍勃", "Alice"]
    assert x11.composer == "请 @鲍勃\u2005和 @Alice\u2005审批"


@pytest.mark.asyncio
async def test_uiqueue_group_mention_all_and_non_admin_lossless_fallback() -> None:
    # Verify locator matches English "All" as well as "所有人" for @all
    en_popup = _make_group_chat_tree("Dev Group (8)", popup_candidates=["All", "Alice"])
    hit_all = find_mention_popup_candidates(en_popup, "所有人")
    assert hit_all is not None and hit_all.display_text == "All"

    # Non-admin group: popup opens WITHOUT "所有人" / "All" -> falls back cleanly to literal `@all 今晚发版`
    state = {"root": _make_group_chat_tree("普通群 (20)", popup_candidates=None)}
    x11 = _SimComposerX11(
        on_trigger_at=lambda _t: state.__setitem__(
            "root", _make_group_chat_tree("普通群 (20)", popup_candidates=["张三", "李四"])
        )
    )
    atspi = SimpleNamespace(get_wechat_root=lambda: state["root"], click_node=lambda _n: True)
    watcher = SimpleNamespace(
        resolve_contact_target=lambda tid: {
            "thread_id": tid,
            "expected_titles": ["普通群"],
            "search_term": "普通群",
            "is_group": True,
        },
        get_max_local_id=lambda _tid: 5,
        wait_for_outbound_message=lambda tid, bid, timeout=5.0: asyncio.sleep(
            0, result={"local_id": bid + 1, "svr_id": "105", "msg_uid": f"{tid}:{bid + 1}"}
        ),
    )
    ui = UIQueue(
        atspi=atspi,  # type: ignore[arg-type]
        x11=x11,  # type: ignore[arg-type]
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
        mention_settle_sec=0.0,
    )

    await ui.send_text(
        "room@chatroom",
        "@all 今晚发版",
        mentions=[{"wxid": "notify@all", "display_name": "所有人", "matched_token": "all"}],
    )
    assert x11.composer == "@all 今晚发版"
