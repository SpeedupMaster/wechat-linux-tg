"""Unit and integration tests for native WeChat multi-select merged forward & fallback fixes."""

from __future__ import annotations

import pytest

from wechat_box.ui.locators_chat import (
    classify_ui_window_context,
    find_context_menu_item,
    find_forward_picker_dialog,
    inspect_forward_picker_dialog,
    inspect_multiselect_toolbar,
    is_node_checked,
    list_multiselect_message_checkboxes,
    match_multiselect_checkboxes,
)
from wechat_box.ui.models import AtspiNode

_VIS = frozenset({"enabled", "sensitive", "showing", "visible"})
_VIS_CHK = frozenset({"checked", "enabled", "selectable", "sensitive", "showing", "visible"})
_VIS_UNCHK = frozenset({"enabled", "selectable", "sensitive", "showing", "visible"})
_HID = frozenset({"enabled", "sensitive"})


def _make_en_multiselect_tree(*, active: bool) -> AtspiNode:
    tb_states = _VIS if active else _HID
    tb_bounds = (301, 1181, 978, 140) if active else (0, 0, 0, 0)
    one_btn = AtspiNode(
        role="push button",
        name="One-by-One",
        states=tb_states,
        bounds=(560, 1215, 72, 66) if active else (0, 0, 0, 0),
    )
    combine_btn = AtspiNode(
        role="push button",
        name="Combine and Forward",
        states=tb_states,
        bounds=(632, 1215, 72, 66) if active else (0, 0, 0, 0),
    )
    cancel_btn = AtspiNode(
        role="push button",
        name="Cancel",
        states=tb_states,
        bounds=(992, 1215, 28, 66) if active else (0, 0, 0, 0),
    )
    hidden_composer_chk = AtspiNode(
        role="check box",
        name="",
        states=_HID,
        bounds=(0, 0, 0, 0),
    )
    msg_rows = [
        AtspiNode(role="check box", name="宝子 宝仔来大姨妈了", states=_VIS_CHK, bounds=(301, 122, 978, 54)),
        AtspiNode(role="check box", name="宝子 Animated Stickers", states=_VIS_UNCHK, bounds=(301, 230, 978, 137)),
        AtspiNode(role="check box", name="淡淡定定有钱剩 蜜雪冰城", states=_VIS_UNCHK, bounds=(301, 367, 978, 54)),
        AtspiNode(role="check box", name="宝子 不行", states=_VIS_UNCHK, bounds=(301, 421, 978, 54)),
        AtspiNode(role="check box", name="宝子 Image", states=_VIS_UNCHK, bounds=(301, 475, 978, 190)),
        AtspiNode(role="check box", name="宝子 Animated Stickers", states=_VIS_UNCHK, bounds=(301, 665, 978, 152)),
    ]
    messages_list = AtspiNode(
        role="list",
        name="Messages",
        states=_VIS,
        bounds=(301, 81, 978, 1100),
        children=msg_rows if active else [],
    )
    toolbar = AtspiNode(
        role="tool bar",
        name="",
        states=tb_states,
        bounds=tb_bounds,
        children=[one_btn, combine_btn, cancel_btn],
    )
    main_frame = AtspiNode(
        role="frame",
        name="Weixin",
        states=_VIS | frozenset({"active"}),
        bounds=(0, 0, 1280, 1322),
        children=[
            AtspiNode(role="label", name="宝子", states=_VIS, bounds=(317, 47, 28, 18)),
            messages_list,
            toolbar,
            hidden_composer_chk,
        ],
    )
    return AtspiNode(role="application", name="wechat", states=_VIS, children=[main_frame])


def _make_zh_multiselect_tree() -> AtspiNode:
    toolbar = AtspiNode(
        role="tool bar",
        name="",
        states=_VIS,
        bounds=(301, 1181, 978, 140),
        children=[
            AtspiNode(role="push button", name="逐条转发", states=_VIS, bounds=(560, 1215, 72, 66)),
            AtspiNode(role="push button", name="合并转发", states=_VIS, bounds=(632, 1215, 72, 66)),
            AtspiNode(role="push button", name="取消", states=_VIS, bounds=(992, 1215, 28, 66)),
        ],
    )
    messages_list = AtspiNode(
        role="list",
        name="消息",
        states=_VIS,
        bounds=(301, 81, 978, 1100),
        children=[
            AtspiNode(role="check box", name="宝子 图片", states=_VIS_UNCHK, bounds=(301, 200, 978, 180)),
            AtspiNode(role="check box", name="宝子 动画表情", states=_VIS_UNCHK, bounds=(301, 380, 978, 140)),
        ],
    )
    main_frame = AtspiNode(
        role="frame",
        name="微信",
        states=_VIS | frozenset({"active"}),
        bounds=(0, 0, 1280, 1322),
        children=[messages_list, toolbar],
    )
    return AtspiNode(role="application", name="wechat", states=_VIS, children=[main_frame])


def _make_forward_picker_tree(*, send_enabled: bool = False, zh: bool = False) -> AtspiNode:
    dlg_name = "微信发送给" if zh else "WeixinSend To"
    search_name = "搜索" if zh else "Search"
    clear_name = "清除" if zh else "Clear"
    send_to_lbl = "发送给" if zh else "Send To"
    list_name = "选择要添加的联系人" if zh else "Select contacts to add"
    send_name = "发送" if zh else "Send"
    cancel_name = "取消" if zh else "Cancel"

    send_states = (_VIS | frozenset({"focusable"})) if send_enabled else frozenset({"focusable", "showing", "visible"})
    cand_states = _VIS_CHK if send_enabled else _VIS

    picker = AtspiNode(
        role="filler",
        name=dlg_name,
        states=_VIS | frozenset({"active"}),
        bounds=(278, 379, 722, 562),
        children=[
            AtspiNode(
                role="filler",
                states=_VIS,
                bounds=(278, 379, 322, 56),
                children=[
                    AtspiNode(role="push button", name=clear_name, states=_VIS, bounds=(552, 405, 18, 16)),
                    AtspiNode(
                        role="text",
                        name=search_name,
                        states=_VIS | frozenset({"editable", "focusable", "focused"}),
                        bounds=(328, 403, 220, 19),
                    ),
                ],
            ),
            AtspiNode(
                role="filler",
                states=_VIS,
                bounds=(600, 379, 400, 562),
                children=[
                    AtspiNode(role="label", name=send_to_lbl, states=_VIS, bounds=(624, 404, 56, 18)),
                    AtspiNode(
                        role="text",
                        name="留言" if zh else "EnterAttach a message",
                        states=_VIS | frozenset({"editable", "focusable"}),
                        bounds=(636, 838, 270, 26),
                    ),
                    AtspiNode(role="push button", name=cancel_name, states=_VIS, bounds=(812, 887, 112, 30)),
                    AtspiNode(role="push button", name=send_name, states=send_states, bounds=(676, 887, 112, 30)),
                ],
            ),
            AtspiNode(
                role="filler",
                states=_VIS,
                bounds=(278, 435, 322, 506),
                children=[
                    AtspiNode(
                        role="list",
                        name=list_name,
                        states=_VIS,
                        bounds=(278, 435, 322, 506),
                        children=[
                            AtspiNode(role="list item", name="", states=_VIS, bounds=(278, 435, 322, 35)),
                            AtspiNode(role="check box", name="文件传输助手", states=cand_states, bounds=(278, 470, 322, 60)),
                            AtspiNode(role="check box", name="测试群(12)", states=_VIS, bounds=(278, 530, 322, 60)),
                        ],
                    ),
                ],
            ),
        ],
    )
    main_frame = AtspiNode(
        role="frame",
        name="微信" if zh else "Weixin",
        states=_VIS,
        bounds=(0, 0, 1280, 1322),
    )
    return AtspiNode(role="application", name="wechat", states=_VIS, children=[main_frame, picker])


def test_inspect_multiselect_toolbar_ignores_hidden_premounted_and_finds_visible_en_and_zh() -> None:
    inactive_root = _make_en_multiselect_tree(active=False)
    res_inactive = inspect_multiselect_toolbar(inactive_root)
    assert res_inactive["active"] is False
    assert res_inactive["combine"] is None

    active_en = _make_en_multiselect_tree(active=True)
    res_en = inspect_multiselect_toolbar(active_en)
    assert res_en["active"] is True
    assert res_en["combine"] is not None and res_en["combine"].name == "Combine and Forward"
    assert res_en["one_by_one"] is not None and res_en["one_by_one"].name == "One-by-One"
    assert res_en["cancel"] is not None and res_en["cancel"].name == "Cancel"

    active_zh = _make_zh_multiselect_tree()
    res_zh = inspect_multiselect_toolbar(active_zh)
    assert res_zh["active"] is True
    assert res_zh["combine"] is not None and res_zh["combine"].name == "合并转发"
    assert res_zh["cancel"] is not None and res_zh["cancel"].name == "取消"


def test_list_multiselect_message_checkboxes_extracts_rows_and_checked_state() -> None:
    root = _make_en_multiselect_tree(active=True)
    rows = list_multiselect_message_checkboxes(root)
    assert len(rows) == 6
    assert [r.name for r in rows] == [
        "宝子 宝仔来大姨妈了",
        "宝子 Animated Stickers",
        "淡淡定定有钱剩 蜜雪冰城",
        "宝子 不行",
        "宝子 Image",
        "宝子 Animated Stickers",
    ]
    assert is_node_checked(rows[0]) is True
    assert is_node_checked(rows[1]) is False


def test_match_multiselect_checkboxes_resolves_text_stickers_images_and_duplicates_in_order() -> None:
    root = _make_en_multiselect_tree(active=True)
    rows = list_multiselect_message_checkboxes(root)
    targets = [
        {"local_id": 101, "msg_type": "sticker", "is_outbound": False, "sender_name": "宝子", "text": "", "filename": ""},
        {"local_id": 102, "msg_type": "text", "is_outbound": True, "sender_name": "我", "text": "蜜雪冰城", "filename": ""},
        {"local_id": 103, "msg_type": "image", "is_outbound": False, "sender_name": "宝子", "text": "", "filename": "a.jpg"},
        {"local_id": 104, "msg_type": "sticker", "is_outbound": False, "sender_name": "宝子", "text": "", "filename": ""},
    ]
    matched = match_multiselect_checkboxes(rows, targets, self_nickname="淡淡定定有钱剩")
    assert set(matched.keys()) == {101, 102, 103, 104}
    # Duplicate stickers must bind to distinct rows in chronological order (row 1 and row 5)
    assert matched[101] is rows[1]
    assert matched[102] is rows[2]
    assert matched[103] is rows[4]
    assert matched[104] is rows[5]

    zh_root = _make_zh_multiselect_tree()
    zh_rows = list_multiselect_message_checkboxes(zh_root)
    zh_targets = [
        {"local_id": 201, "msg_type": "image", "is_outbound": False, "sender_name": "宝子", "text": "", "filename": ""},
        {"local_id": 202, "msg_type": "sticker", "is_outbound": False, "sender_name": "宝子", "text": "", "filename": ""},
    ]
    zh_matched = match_multiselect_checkboxes(zh_rows, zh_targets)
    assert zh_matched[201] is zh_rows[0]
    assert zh_matched[202] is zh_rows[1]


@pytest.mark.parametrize("zh", [False, True])
def test_inspect_forward_picker_dialog_finds_controls_and_classifies_modal(zh: bool) -> None:
    root_disabled = _make_forward_picker_tree(send_enabled=False, zh=zh)
    dlg = find_forward_picker_dialog(root_disabled)
    assert dlg is not None
    info = inspect_forward_picker_dialog(root_disabled)
    assert info["dialog"] is dlg
    assert info["search_input"] is not None
    assert info["send_button"] is not None
    assert info["send_enabled"] is False
    assert info["cancel_button"] is not None
    assert [c.name for c in info["candidates"]] == ["文件传输助手", "测试群(12)"]
    assert is_node_checked(info["candidates"][0]) is False
    assert classify_ui_window_context(root_disabled) == "modal_dialog"

    root_enabled = _make_forward_picker_tree(send_enabled=True, zh=zh)
    info2 = inspect_forward_picker_dialog(root_enabled)
    assert info2["send_enabled"] is True
    assert is_node_checked(info2["candidates"][0]) is True


def test_context_menu_matches_forward_and_select_items_en_and_zh() -> None:
    menu_en = AtspiNode(
        role="application",
        name="wechat",
        states=_VIS,
        children=[
            AtspiNode(
                role="popup menu",
                states=_VIS,
                bounds=(471, 148, 166, 350),
                children=[
                    AtspiNode(role="menu item", name="Forward...", states=_VIS, bounds=(476, 291, 156, 32)),
                    AtspiNode(role="menu item", name="Select...", states=_VIS, bounds=(476, 355, 156, 32)),
                ],
            )
        ],
    )
    assert find_context_menu_item(menu_en, ("转发...", "转发", "forward...", "forward")) is not None
    assert find_context_menu_item(menu_en, ("多选...", "多选", "select...", "select")) is not None


class _FakeForwardStateMachine:
    """Stateful AT-SPI + X11 simulator for WeChat 4.1.13 multi-select & forward picker flows."""

    def __init__(
        self,
        *,
        src_title: str = "宝子",
        picker_candidates: list[str] | None = None,
        zh: bool = False,
    ) -> None:
        self.src_title = src_title
        self.picker_candidates = list(picker_candidates if picker_candidates is not None else ["文件传输助手", "无关联系人"])
        self.zh = zh
        self.stage = "chat"  # chat | context_menu | multiselect | picker | sent
        self.checked_rows: set[int] = set()
        self.picker_checked: set[str] = set()
        self.picker_search_text = ""
        self.clipboard_text = ""
        self.send_clicked = False
        self.cancel_clicks = 0
        self.clicks: list[tuple[int, int, int]] = []
        self.rows_spec = [
            (101, "宝子 宝仔那个纸箱上面有一个纸袋", (301, 230, 978, 54)),
            (102, "宝子 Animated Stickers", (301, 284, 978, 137)),
            (103, "淡淡定定有钱剩 蜜雪冰城", (301, 421, 978, 54)),
        ]

    def get_wechat_root(self) -> AtspiNode:
        main_children: list[AtspiNode] = [
            AtspiNode(role="label", name=self.src_title, text=self.src_title, states=_VIS, bounds=(317, 47, 160, 18)),
        ]
        if self.stage in ("chat", "context_menu", "sent"):
            msg_nodes = [
                AtspiNode(role="list item", name=label, text=label, states=_VIS, bounds=bounds)
                for _lid, label, bounds in self.rows_spec
            ]
            main_children.append(
                AtspiNode(role="list", name="消息" if self.zh else "Messages", states=_VIS, bounds=(301, 81, 978, 1100), children=msg_nodes)
            )
            main_children.append(
                AtspiNode(
                    role="text",
                    name="输入消息" if self.zh else self.src_title,
                    states=_VIS | frozenset({"editable", "focusable"}),
                    bounds=(321, 1190, 942, 79),
                )
            )
        else:
            chk_nodes = [
                AtspiNode(
                    role="check box",
                    name=label,
                    states=_VIS_CHK if lid in self.checked_rows else _VIS_UNCHK,
                    bounds=bounds,
                )
                for lid, label, bounds in self.rows_spec
            ]
            main_children.append(
                AtspiNode(role="list", name="消息" if self.zh else "Messages", states=_VIS, bounds=(301, 81, 978, 1100), children=chk_nodes)
            )
            main_children.append(
                AtspiNode(
                    role="tool bar",
                    states=_VIS,
                    bounds=(301, 1181, 978, 140),
                    children=[
                        AtspiNode(role="push button", name="逐条转发" if self.zh else "One-by-One", states=_VIS, bounds=(560, 1215, 72, 66)),
                        AtspiNode(role="push button", name="合并转发" if self.zh else "Combine and Forward", states=_VIS, bounds=(632, 1215, 72, 66)),
                        AtspiNode(role="push button", name="取消" if self.zh else "Cancel", states=_VIS, bounds=(992, 1215, 28, 66)),
                    ],
                )
            )

        app_children: list[AtspiNode] = [
            AtspiNode(
                role="frame",
                name="微信" if self.zh else "Weixin",
                states=_VIS | frozenset({"active"}),
                bounds=(0, 0, 1280, 1322),
                children=main_children,
            )
        ]

        if self.stage == "context_menu":
            app_children.append(
                AtspiNode(
                    role="popup menu",
                    states=_VIS,
                    bounds=(471, 148, 166, 350),
                    children=[
                        AtspiNode(role="menu item", name="转发..." if self.zh else "Forward...", states=_VIS, bounds=(476, 291, 156, 32)),
                        AtspiNode(role="menu item", name="多选..." if self.zh else "Select...", states=_VIS, bounds=(476, 355, 156, 32)),
                    ],
                )
            )

        if self.stage == "picker":
            filtered = [
                c for c in self.picker_candidates if not self.picker_search_text or self.picker_search_text.lower() in c.lower()
            ]
            send_ok = bool(self.picker_checked)
            send_states = (_VIS | frozenset({"focusable"})) if send_ok else frozenset({"focusable", "showing", "visible"})
            app_children.append(
                AtspiNode(
                    role="filler",
                    name="微信发送给" if self.zh else "WeixinSend To",
                    states=_VIS | frozenset({"active"}),
                    bounds=(278, 379, 722, 562),
                    children=[
                        AtspiNode(
                            role="text",
                            name="搜索" if self.zh else "Search",
                            text=self.picker_search_text,
                            states=_VIS | frozenset({"editable", "focusable"}),
                            bounds=(328, 403, 220, 19),
                        ),
                        AtspiNode(role="label", name="发送给" if self.zh else "Send To", states=_VIS, bounds=(624, 404, 56, 18)),
                        AtspiNode(role="push button", name="取消" if self.zh else "Cancel", states=_VIS, bounds=(812, 887, 112, 30)),
                        AtspiNode(role="push button", name="发送" if self.zh else "Send", states=send_states, bounds=(676, 887, 112, 30)),
                        AtspiNode(
                            role="list",
                            name="选择要添加的联系人" if self.zh else "Select contacts to add",
                            states=_VIS,
                            bounds=(278, 435, 322, 506),
                            children=[
                                AtspiNode(
                                    role="check box",
                                    name=cand,
                                    states=_VIS_CHK if cand in self.picker_checked else _VIS,
                                    bounds=(278, 470 + idx * 60, 322, 60),
                                )
                                for idx, cand in enumerate(filtered)
                            ],
                        ),
                    ],
                )
            )

        return AtspiNode(role="application", name="wechat", states=_VIS, children=app_children)

    def get_chat_workspace_root(self, **_kw: object) -> AtspiNode:
        return self.get_wechat_root()

    def click_node(self, node: AtspiNode) -> bool:
        cx, cy = node.center
        self._apply_click(cx, cy, button=1)
        return True

    def _apply_click(self, x: int, y: int, *, button: int = 1) -> None:
        self.clicks.append((x, y, button))
        if self.stage == "chat" and button == 3:
            self.stage = "context_menu"
            return
        if self.stage == "context_menu" and button == 1:
            if 291 <= y <= 323:
                self.stage = "picker"
                return
            if 355 <= y <= 387:
                self.stage = "multiselect"
                self.checked_rows.add(103)  # anchor pre-checked
                return
        if self.stage == "multiselect" and button == 1:
            if 1215 <= y <= 1281:
                if 632 <= x <= 704:
                    self.stage = "picker"
                    return
                if 992 <= x <= 1020:
                    self.cancel_clicks += 1
                    self.checked_rows.clear()
                    self.stage = "chat"
                    return
            for lid, _lbl, (rx, ry, rw, rh) in self.rows_spec:
                if rx <= x <= rx + rw and ry <= y <= ry + rh:
                    if lid in self.checked_rows:
                        self.checked_rows.remove(lid)
                    else:
                        self.checked_rows.add(lid)
                    return
        if self.stage == "picker" and button == 1:
            if 887 <= y <= 917 and 812 <= x <= 924:
                self.cancel_clicks += 1
                self.picker_checked.clear()
                self.stage = "multiselect" if self.checked_rows else "chat"
                return
            if 887 <= y <= 917 and 676 <= x <= 788 and self.picker_checked:
                self.send_clicked = True
                self.checked_rows.clear()
                self.stage = "sent"
                return
            filtered = [
                c for c in self.picker_candidates if not self.picker_search_text or self.picker_search_text.lower() in c.lower()
            ]
            for idx, cand in enumerate(filtered):
                cy0 = 470 + idx * 60
                if 278 <= x <= 600 and cy0 <= y <= cy0 + 60:
                    if cand in self.picker_checked:
                        self.picker_checked.remove(cand)
                    else:
                        self.picker_checked.add(cand)
                    return


class _FakeX11ForForward:
    def __init__(self, sm: _FakeForwardStateMachine) -> None:
        self.sm = sm
        self.viewport = (1280, 1322)

    async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
        for _ in range(clicks):
            self.sm._apply_click(x, y, button=button)

    async def move_mouse(self, x: int, y: int) -> None:
        _ = (x, y)

    async def set_clipboard_text(self, text: str) -> None:
        self.sm.clipboard_text = text

    async def hotkey(self, *keys: str) -> None:
        ks = tuple(k.lower() for k in keys)
        if ks == ("ctrl", "v") and self.sm.stage == "picker":
            self.sm.picker_search_text = self.sm.clipboard_text

    async def key_press(self, key: str) -> None:
        if key == "BackSpace" and self.sm.stage == "picker":
            self.sm.picker_search_text = ""
        elif key == "Escape":
            if self.sm.stage == "context_menu":
                self.sm.stage = "chat"
            elif self.sm.stage == "picker":
                self.sm.picker_checked.clear()
                self.sm.stage = "multiselect" if self.sm.checked_rows else "chat"

    async def type_text(self, text: str) -> None:
        if self.sm.stage == "picker":
            self.sm.picker_search_text = text


class _FakeWatcherForForward:
    def __init__(self, *, metas: dict[str, dict[str, object]], dest_confirmed: bool = True) -> None:
        self.self_wxid = "wxid_self"
        self.self_nickname = "淡淡定定有钱剩"
        self.is_ready = True
        self._metas = metas
        self._dest_confirmed = dest_confirmed
        self.targets: dict[str, dict[str, object]] = {
            "wxid_baozi": {
                "thread_id": "wxid_baozi",
                "is_group": False,
                "expected_titles": ["宝子"],
                "search_terms": ["宝子"],
            },
            "filehelper": {
                "thread_id": "filehelper",
                "is_group": False,
                "expected_titles": ["文件传输助手"],
                "search_terms": ["文件传输助手"],
            },
        }

    def resolve_contact_target(self, thread_id: str) -> dict[str, object] | None:
        return self.targets.get(thread_id)

    def inspect_target_message(
        self,
        thread_id: str,
        *,
        msg_uid: str = "",
        svr_id: str = "",
        max_offset: int = 25,
    ) -> dict[str, object] | None:
        _ = (thread_id, max_offset)
        return self._metas.get(msg_uid) or self._metas.get(svr_id)

    def get_max_local_id(self, thread_id: str) -> int:
        return 500 if thread_id == "filehelper" else 103

    async def wait_for_outbound_message(self, thread_id: str, after_local_id: int, *, timeout: float = 8.0) -> dict[str, object] | None:
        _ = timeout
        if not self._dest_confirmed:
            return None
        return {
            "local_id": after_local_id + 1,
            "svr_id": "990001",
            "msg_uid": f"{thread_id}:{after_local_id + 1}",
        }


@pytest.mark.asyncio
async def test_ui_queue_forward_native_combine_happy_path_and_db_confirmation() -> None:
    from wechat_box.ui_queue import UIQueue

    sm = _FakeForwardStateMachine()
    x11 = _FakeX11ForForward(sm)
    metas = {
        "wxid_baozi:101": {
            "local_id": 101,
            "svr_id": "s101",
            "msg_uid": "wxid_baozi:101",
            "msg_type": "text",
            "is_outbound": False,
            "sender_name": "宝子",
            "text": "宝仔那个纸箱上面有一个纸袋",
            "filename": "",
            "side_offset": 1,
            "total_offset": 2,
        },
        "wxid_baozi:102": {
            "local_id": 102,
            "svr_id": "s102",
            "msg_uid": "wxid_baozi:102",
            "msg_type": "sticker",
            "is_outbound": False,
            "sender_name": "宝子",
            "text": "",
            "filename": "",
            "side_offset": 0,
            "total_offset": 1,
        },
        "wxid_baozi:103": {
            "local_id": 103,
            "svr_id": "s103",
            "msg_uid": "wxid_baozi:103",
            "msg_type": "text",
            "is_outbound": True,
            "sender_name": "我",
            "text": "蜜雪冰城",
            "filename": "",
            "side_offset": 0,
            "total_offset": 0,
        },
    }
    watcher = _FakeWatcherForForward(metas=metas)
    q = UIQueue(
        atspi=sm,
        x11=x11,
        watcher=watcher,
        switch_settle_sec=0.0,
        db_confirm_timeout=2.0,
    )
    res = await q.forward_native(
        "wxid_baozi",
        "filehelper",
        [
            {"msg_uid": "wxid_baozi:101", "svr_id": "s101"},
            {"msg_uid": "wxid_baozi:102", "svr_id": "s102"},
            {"msg_uid": "wxid_baozi:103", "svr_id": "s103"},
        ],
        mode="combine",
    )
    assert res["ok"] is True
    assert res["native"] is True
    assert res["mode"] == "combine"
    assert res["thread_id"] == "filehelper"
    assert res["msg_uid"] == "filehelper:501"
    assert res["svr_id"] == "990001"
    assert res["forwarded_count"] == 3
    assert sm.send_clicked is True
    assert sm.stage == "sent"


@pytest.mark.asyncio
async def test_ui_queue_forward_native_single_happy_path() -> None:
    from wechat_box.ui_queue import UIQueue

    sm = _FakeForwardStateMachine()
    x11 = _FakeX11ForForward(sm)
    metas = {
        "wxid_baozi:103": {
            "local_id": 103,
            "svr_id": "s103",
            "msg_uid": "wxid_baozi:103",
            "msg_type": "link",
            "is_outbound": True,
            "sender_name": "我",
            "text": "蜜雪冰城",
            "filename": "",
            "side_offset": 0,
            "total_offset": 0,
        },
    }
    watcher = _FakeWatcherForForward(metas=metas)
    q = UIQueue(atspi=sm, x11=x11, watcher=watcher, switch_settle_sec=0.0, db_confirm_timeout=2.0)
    res = await q.forward_native(
        "wxid_baozi",
        "filehelper",
        [{"msg_uid": "wxid_baozi:103", "svr_id": "s103"}],
        mode="single",
    )
    assert res["ok"] is True
    assert res["native"] is True
    assert res["mode"] == "single"
    assert sm.send_clicked is True


@pytest.mark.asyncio
async def test_ui_queue_forward_native_picker_mismatch_aborts_and_exits_multiselect() -> None:
    from wechat_box.ui_queue import UIQueue, UIQueueError

    sm = _FakeForwardStateMachine(picker_candidates=["无关联系人", "其他群"])
    x11 = _FakeX11ForForward(sm)
    metas = {
        "wxid_baozi:101": {
            "local_id": 101,
            "svr_id": "s101",
            "msg_uid": "wxid_baozi:101",
            "msg_type": "text",
            "is_outbound": False,
            "sender_name": "宝子",
            "text": "宝仔那个纸箱上面有一个纸袋",
            "filename": "",
            "side_offset": 1,
            "total_offset": 2,
        },
        "wxid_baozi:103": {
            "local_id": 103,
            "svr_id": "s103",
            "msg_uid": "wxid_baozi:103",
            "msg_type": "text",
            "is_outbound": True,
            "sender_name": "我",
            "text": "蜜雪冰城",
            "filename": "",
            "side_offset": 0,
            "total_offset": 0,
        },
    }
    watcher = _FakeWatcherForForward(metas=metas)
    q = UIQueue(atspi=sm, x11=x11, watcher=watcher, switch_settle_sec=0.0, db_confirm_timeout=2.0)
    with pytest.raises(UIQueueError) as exc_info:
        await q.forward_native(
            "wxid_baozi",
            "filehelper",
            [
                {"msg_uid": "wxid_baozi:101", "svr_id": "s101"},
                {"msg_uid": "wxid_baozi:103", "svr_id": "s103"},
            ],
            mode="combine",
        )
    assert exc_info.value.code == "target_mismatch"
    assert exc_info.value.status_code == 409
    assert sm.send_clicked is False
    # Cleanup must close picker AND exit multi-select back to normal chat
    assert sm.stage == "chat"
    assert sm.cancel_clicks >= 2


@pytest.mark.asyncio
async def test_ui_queue_forward_native_rejects_unforwardable_and_out_of_view_fast() -> None:
    from wechat_box.ui_queue import UIQueue, UIQueueError

    sm = _FakeForwardStateMachine()
    x11 = _FakeX11ForForward(sm)
    metas = {
        "wxid_baozi:101": {
            "local_id": 101,
            "svr_id": "s101",
            "msg_uid": "wxid_baozi:101",
            "msg_type": "voice",
            "is_outbound": False,
            "sender_name": "宝子",
            "text": "",
            "filename": "",
            "side_offset": 1,
            "total_offset": 1,
        },
        "wxid_baozi:103": {
            "local_id": 103,
            "svr_id": "s103",
            "msg_uid": "wxid_baozi:103",
            "msg_type": "text",
            "is_outbound": True,
            "sender_name": "我",
            "text": "蜜雪冰城",
            "filename": "",
            "side_offset": 0,
            "total_offset": 0,
        },
        "wxid_baozi:50": {
            "local_id": 50,
            "svr_id": "s50",
            "msg_uid": "wxid_baozi:50",
            "msg_type": "text",
            "is_outbound": False,
            "sender_name": "宝子",
            "text": "很久以前",
            "filename": "",
            "side_offset": 40,
            "total_offset": 65,
        },
    }
    watcher = _FakeWatcherForForward(metas=metas)
    q = UIQueue(atspi=sm, x11=x11, watcher=watcher, switch_settle_sec=0.0, db_confirm_timeout=2.0)

    with pytest.raises(UIQueueError) as exc_voice:
        await q.forward_native(
            "wxid_baozi",
            "filehelper",
            [{"msg_uid": "wxid_baozi:101"}, {"msg_uid": "wxid_baozi:103"}],
            mode="combine",
        )
    assert exc_voice.value.code == "not_eligible"
    assert sm.clicks == []

    with pytest.raises(UIQueueError) as exc_old:
        await q.forward_native(
            "wxid_baozi",
            "filehelper",
            [{"msg_uid": "wxid_baozi:50"}, {"msg_uid": "wxid_baozi:103"}],
            mode="combine",
        )
    assert exc_old.value.code == "forward_out_of_view"
    assert exc_old.value.status_code == 422
    assert sm.clicks == []


@pytest.mark.asyncio
async def test_server_forward_native_http_endpoint_roundtrip(tmp_path) -> None:
    import aiohttp

    from wechat_box.server import WeChatdServer
    from wechat_box.ui_queue import UIQueue

    sm = _FakeForwardStateMachine()
    x11 = _FakeX11ForForward(sm)
    metas = {
        "wxid_baozi:101": {
            "local_id": 101,
            "svr_id": "s101",
            "msg_uid": "wxid_baozi:101",
            "msg_type": "text",
            "is_outbound": False,
            "sender_name": "宝子",
            "text": "宝仔那个纸箱上面有一个纸袋",
            "filename": "",
            "side_offset": 1,
            "total_offset": 2,
        },
        "wxid_baozi:103": {
            "local_id": 103,
            "svr_id": "s103",
            "msg_uid": "wxid_baozi:103",
            "msg_type": "text",
            "is_outbound": True,
            "sender_name": "我",
            "text": "蜜雪冰城",
            "filename": "",
            "side_offset": 0,
            "total_offset": 0,
        },
    }
    watcher = _FakeWatcherForForward(metas=metas)
    q = UIQueue(atspi=sm, x11=x11, watcher=watcher, switch_settle_sec=0.0, db_confirm_timeout=2.0)
    srv = WeChatdServer(
        token="secret-tok",
        watcher=watcher,
        ui_queue=q,
        atspi=sm,
        host="127.0.0.1",
        port=0,
        staging_dir=tmp_path / "staging",
    )
    await srv.start()
    try:
        url = f"http://127.0.0.1:{srv.bound_port}/v1/forward/native"
        headers = {"Authorization": "Bearer secret-tok"}
        async with aiohttp.ClientSession() as session:
            async with session.post(
                url,
                headers=headers,
                json={
                    "src_thread_id": "wxid_baozi",
                    "dest_thread_id": "filehelper",
                    "mode": "combine",
                    "messages": [
                        {"msg_uid": "wxid_baozi:101", "svr_id": "s101"},
                        {"msg_uid": "wxid_baozi:103", "svr_id": "s103"},
                    ],
                },
            ) as resp:
                assert resp.status == 200
                data = await resp.json()
                assert data["ok"] is True
                assert data["native"] is True
                assert data["svr_id"] == "990001"
    finally:
        await srv.stop()


class _FakeBridgeCoreForForwards:
    """Minimal BridgeCore test double driving real `ForwardAggregator`."""

    def __init__(self, tmp_path, *, wechat: object) -> None:
        from types import SimpleNamespace

        from tg_bridge.store import Store

        self.store = Store(tmp_path / "bridge.db")
        self.store.owner = 999
        self.wechat = wechat
        self.config = SimpleNamespace(
            tg_forward_window_sec=0.01,
            tg_forward_max_wait_sec=0.05,
            render_image_cards=False,
        )
        self.reader = SimpleNamespace(enabled=False)
        self.ffmpeg_bin = "ffmpeg"
        self.sticker_cache = None
        self.user_ready = False
        self.user = None
        self._bot_id = 777
        self._bg_tasks: set = set()
        self.bot_messages: list[str] = []

        class _FakeBot:
            def __init__(self, sink: list[str]) -> None:
                self._sink = sink

            async def send_message(self, chat_id: int, text: str, **_kw: object) -> None:
                _ = chat_id
                self._sink.append(text)

        self.bot = _FakeBot(self.bot_messages)

    async def _ensure_bot_identity(self) -> None:
        return

    def _can_send_as_user(self, *, need_file: bool = False) -> bool:
        _ = need_file
        return False

    def _begin_inflight_send(self, tid: str) -> object:
        _ = tid
        return object()

    def _end_inflight_send(self, tid: str, ev: object) -> None:
        _ = (tid, ev)

    def mark_recent_tg_media_out(self, tid: str) -> None:
        _ = tid

    def _normalize_outgoing_text(self, text: str) -> str:
        return text or ""

    def contact_display_name(self, tid: str, fallback: str = "") -> str:
        return {"wxid_baozi": "宝子", "room1@chatroom": "一家人"}.get(tid, fallback or tid)

    async def refresh_contacts_if_empty(self) -> None:
        return

    def _record_outgoing_wx_mapping(self, **_kw: object) -> None:
        return


def _make_webp_bytes() -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (24, 24), (20, 120, 220)).save(buf, format="WEBP")
    return buf.getvalue()


def _make_gif_bytes() -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    f1 = Image.new("RGB", (24, 24), (255, 200, 0))
    f2 = Image.new("RGB", (24, 24), (0, 200, 255))
    f1.save(buf, format="GIF", save_all=True, append_images=[f2], duration=100, loop=0)
    return buf.getvalue()


@pytest.mark.asyncio
async def test_forwards_uses_native_combine_when_same_wechat_source_and_skips_fallback(tmp_path) -> None:
    from tg_bridge.forwards import ForwardAggregator, ForwardEntry

    class _FakeWeChat:
        def __init__(self) -> None:
            self.native_calls: list[dict[str, object]] = []
            self.text_calls: list[tuple[str, str]] = []
            self.batch_calls: list[tuple[str, list[dict[str, object]]]] = []

        async def get_message_item(self, tid: str, *, msg_uid: str = "", svr_id: str = "") -> dict[str, object]:
            items = {
                "wxid_baozi:10": {"msg_uid": "wxid_baozi:10", "svr_id": "s10", "msg_type": "text", "text": "hello", "sender_name": "宝子", "is_sender": False, "create_time": 1700000010},
                "wxid_baozi:11": {"msg_uid": "wxid_baozi:11", "svr_id": "s11", "msg_type": "text", "text": "world", "sender_name": "我", "is_sender": True, "create_time": 1700000020},
            }
            return items[msg_uid]

        async def forward_native(self, src: str, dest: str, messages: list[dict[str, str]], *, mode: str = "combine") -> dict[str, object]:
            self.native_calls.append({"src": src, "dest": dest, "messages": messages, "mode": mode})
            return {"ok": True, "native": True, "mode": mode, "thread_id": dest, "local_id": 88, "svr_id": "9988", "msg_uid": f"{dest}:88"}

        async def send_text(self, tid: str, text: str) -> dict[str, object]:
            self.text_calls.append((tid, text))
            return {"msg_uid": f"{tid}:1", "svr_id": "1"}

        async def send_media_batch(self, tid: str, items: list[dict[str, object]]) -> dict[str, object]:
            self.batch_calls.append((tid, items))
            return {"items": []}

    wx = _FakeWeChat()
    core = _FakeBridgeCoreForForwards(tmp_path, wechat=wx)
    core.store.map_message(-1001, "bot", 1, "wxid_baozi", "wxid_baozi:10", "s10")
    core.store.map_message(-1001, "user", 2, "wxid_baozi", "wxid_baozi:11", "s11")

    agg = ForwardAggregator(core)  # type: ignore[arg-type]
    await agg.enqueue(
        thread_id="filehelper",
        tg_chat=-1002,
        tg_topic=0,
        entry=ForwardEntry(
            tg_msg_id=501,
            side="user",
            msg=object(),
            fwd_info={"date": 1700000010, "origin_type": "channel", "from_chat_id": -1001, "direct_msg_id": 1},
            raw_text="hello",
        ),
    )
    await agg.enqueue(
        thread_id="filehelper",
        tg_chat=-1002,
        tg_topic=0,
        entry=ForwardEntry(
            tg_msg_id=502,
            side="user",
            msg=object(),
            fwd_info={"date": 1700000020, "origin_type": "channel", "from_chat_id": -1001, "direct_msg_id": 2},
            raw_text="world",
        ),
    )
    res = await agg.flush(-1002, 0)
    assert res is not None and res.get("native") is True
    assert len(wx.native_calls) == 1
    assert wx.native_calls[0]["mode"] == "combine"
    assert wx.native_calls[0]["src"] == "wxid_baozi"
    assert wx.native_calls[0]["dest"] == "filehelper"
    assert wx.text_calls == []
    assert wx.batch_calls == []


@pytest.mark.asyncio
async def test_forwards_fallback_on_422_fixes_wxgf_image_sticker_anchor_order_and_tofu_title(tmp_path) -> None:
    from tg_bridge.client import WeChatdError
    from tg_bridge.forwards import ForwardAggregator, ForwardEntry

    webp_img = _make_webp_bytes()
    gif_stk = _make_gif_bytes()

    class _FakeWeChat:
        def __init__(self) -> None:
            self.text_calls: list[tuple[str, str]] = []
            self.batch_calls: list[tuple[str, list[dict[str, object]]]] = []

        async def get_message_item(self, tid: str, *, msg_uid: str = "", svr_id: str = "") -> dict[str, object]:
            items = {
                "room1@chatroom:10": {
                    "msg_uid": "room1@chatroom:10",
                    "svr_id": "s10",
                    "msg_type": "sticker",
                    "sender_name": "Candy",
                    "is_sender": False,
                    "create_time": 1700000100,
                },
                "room1@chatroom:11": {
                    "msg_uid": "room1@chatroom:11",
                    "svr_id": "s11",
                    "msg_type": "text",
                    "text": "不行",
                    "sender_name": "宝子",
                    "is_sender": False,
                    "create_time": 1700000200,
                },
                "room1@chatroom:12": {
                    "msg_uid": "room1@chatroom:12",
                    "svr_id": "s12",
                    "msg_type": "sticker",
                    "sender_name": "宝子",
                    "is_sender": False,
                    "create_time": 1700000150,  # earlier than 11, arrived later on TG
                },
                "room1@chatroom:13": {
                    "msg_uid": "room1@chatroom:13",
                    "svr_id": "s13",
                    "msg_type": "image",
                    "sender_name": "宝子",
                    "is_sender": False,
                    "create_time": 1700000260,
                    "media": {"filename": "f36a523069d5f9b0d48593d9bce12b00.jpg"},
                },
            }
            return items[msg_uid]

        async def download_media(self, msg_uid: str, *, tier: str = "full") -> tuple[bytes, str]:
            _ = tier
            if msg_uid == "room1@chatroom:10":
                return gif_stk, "image/gif"
            if msg_uid == "room1@chatroom:12":
                # Corrupt/unusable WCDB payload -> must fall back to TG download_fn!
                return b"\x01wxgfBAD", "image/wxgf"
            if msg_uid == "room1@chatroom:13":
                # WebP bytes masquerading as .jpg (just like WXGF/WebP .dat) -> must be normalized to PNG!
                return webp_img, "image/webp"
            raise FileNotFoundError(msg_uid)

        async def forward_native(self, src: str, dest: str, messages: list[dict[str, str]], *, mode: str = "combine") -> dict[str, object]:
            raise WeChatdError("scrolled off screen", code="forward_out_of_view", status_code=422)

        async def send_text(self, tid: str, text: str) -> dict[str, object]:
            self.text_calls.append((tid, text))
            return {"msg_uid": f"{tid}:1", "svr_id": "1"}

        async def send_media_batch(self, tid: str, items: list[dict[str, object]]) -> dict[str, object]:
            self.batch_calls.append((tid, list(items)))
            return {"items": [{"msg_uid": f"{tid}:{i}", "svr_id": str(i)} for i in range(len(items))]}

    wx = _FakeWeChat()
    core = _FakeBridgeCoreForForwards(tmp_path, wechat=wx)
    for mid, uid, svr in [
        (1, "room1@chatroom:10", "s10"),
        (2, "room1@chatroom:11", "s11"),
        (3, "room1@chatroom:12", "s12"),
        (4, "room1@chatroom:13", "s13"),
    ]:
        core.store.map_message(-1001, "bot", mid, "room1@chatroom", uid, svr)

    async def _dl_tg_sticker() -> bytes:
        return gif_stk

    agg = ForwardAggregator(core)  # type: ignore[arg-type]
    for idx, (tg_id, src_mid, dl_fn) in enumerate(
        [(601, 1, None), (602, 2, None), (603, 3, _dl_tg_sticker), (604, 4, None)]
    ):
        _ = idx
        await agg.enqueue(
            thread_id="filehelper",
            tg_chat=-1002,
            tg_topic=0,
            entry=ForwardEntry(
                tg_msg_id=tg_id,
                side="user",
                msg=object(),
                fwd_info={"date": 1700000100 + tg_id, "origin_type": "channel", "from_chat_id": -1001, "direct_msg_id": src_mid},
                raw_text="",
                tg_media_mime="image/gif" if dl_fn else "",
                download_fn=dl_fn,
            ),
        )
    await agg.flush(-1002, 0)

    assert len(wx.text_calls) == 1
    sent_text = wx.text_calls[0][1]
    # 1. No tofu clipboard emoji in title
    assert "📋" not in sent_text
    assert sent_text.startswith("群聊的聊天记录（共 4 条）")
    # 2. Sticker anchor is [动画表情], never [文件: sticker.gif]
    assert "[文件: sticker.gif]" not in sent_text
    assert sent_text.count("[动画表情]") == 2
    # 3. Chronological sorting: 宝子's ts=1700000150 sticker appears BEFORE 宝子's ts=1700000200 "不行"
    pos_baozi_stk = sent_text.index("宝子 (", sent_text.index("Candy"))
    pos_buxing = sent_text.index("不行")
    assert pos_baozi_stk < pos_buxing
    # 4. Media batches: stickers and image must NOT be mixed in the same batch paste, and image must be normalized to PNG
    assert len(wx.batch_calls) >= 2
    all_sent_media = [it for _tid, batch in wx.batch_calls for it in batch]
    assert len(all_sent_media) == 3  # 2 stickers (including TG-fallback sticker!) + 1 normalized image
    for _tid, batch in wx.batch_calls:
        kinds = {str(it["kind"]) for it in batch}
        assert not ("sticker" in kinds and "image" in kinds)
    img_item = next(it for it in all_sent_media if it["kind"] == "image")
    assert bytes(img_item["data"]).startswith(b"\x89PNG\r\n\x1a\n")
    assert str(img_item["filename"]).endswith(".png")


@pytest.mark.asyncio
async def test_forwards_aborts_without_fallback_on_native_target_mismatch_409(tmp_path) -> None:
    from tg_bridge.client import TargetMismatchError
    from tg_bridge.forwards import ForwardAggregator, ForwardEntry

    class _FakeWeChat:
        def __init__(self) -> None:
            self.text_calls: list[tuple[str, str]] = []

        async def get_message_item(self, tid: str, *, msg_uid: str = "", svr_id: str = "") -> dict[str, object]:
            return {"msg_uid": msg_uid, "svr_id": svr_id, "msg_type": "text", "text": "hi", "sender_name": "宝子", "is_sender": False, "create_time": 1700000010}

        async def forward_native(self, src: str, dest: str, messages: list[dict[str, str]], *, mode: str = "combine") -> dict[str, object]:
            raise TargetMismatchError("picker mismatch", code="target_mismatch", status_code=409)

        async def send_text(self, tid: str, text: str) -> dict[str, object]:
            self.text_calls.append((tid, text))
            return {}

    wx = _FakeWeChat()
    core = _FakeBridgeCoreForForwards(tmp_path, wechat=wx)
    core.store.map_message(-1001, "bot", 1, "wxid_baozi", "wxid_baozi:10", "s10")
    core.store.map_message(-1001, "bot", 2, "wxid_baozi", "wxid_baozi:11", "s11")
    agg = ForwardAggregator(core)  # type: ignore[arg-type]
    for tid_msg, smid in [(701, 1), (702, 2)]:
        await agg.enqueue(
            thread_id="filehelper",
            tg_chat=-1002,
            tg_topic=0,
            entry=ForwardEntry(
                tg_msg_id=tid_msg,
                side="user",
                msg=object(),
                fwd_info={"date": 1700000010, "origin_type": "channel", "from_chat_id": -1001, "direct_msg_id": smid},
                raw_text="hi",
            ),
        )
    res = await agg.flush(-1002, 0)
    assert res is None
    assert wx.text_calls == []
    assert any("防发错群" in m for m in core.bot_messages)


@pytest.mark.asyncio
async def test_forwards_single_rich_card_uses_native_single_and_falls_back_on_422(tmp_path) -> None:
    from tg_bridge.client import WeChatdError
    from tg_bridge.forwards import ForwardAggregator, ForwardEntry

    class _FakeWeChat:
        def __init__(self, *, fail_native: bool) -> None:
            self.fail_native = fail_native
            self.native_calls: list[dict[str, object]] = []
            self.text_calls: list[tuple[str, str]] = []

        async def get_message_item(self, tid: str, *, msg_uid: str = "", svr_id: str = "") -> dict[str, object]:
            return {
                "msg_uid": msg_uid,
                "svr_id": svr_id,
                "msg_type": "link",
                "sender_name": "宝子",
                "is_sender": False,
                "create_time": 1700000010,
                "link": {"title": "好文章", "url": "https://example.com/a"},
            }

        async def forward_native(self, src: str, dest: str, messages: list[dict[str, str]], *, mode: str = "combine") -> dict[str, object]:
            self.native_calls.append({"src": src, "dest": dest, "messages": messages, "mode": mode})
            if self.fail_native:
                raise WeChatdError("too old", code="forward_out_of_view", status_code=422)
            return {"ok": True, "native": True, "mode": mode, "thread_id": dest, "local_id": 99, "svr_id": "9999", "msg_uid": f"{dest}:99"}

        async def send_text(self, tid: str, text: str) -> dict[str, object]:
            self.text_calls.append((tid, text))
            return {"msg_uid": f"{tid}:2", "svr_id": "2"}

    # 1. Native succeeds -> no text fallback
    wx_ok = _FakeWeChat(fail_native=False)
    core_ok = _FakeBridgeCoreForForwards(tmp_path / "ok", wechat=wx_ok)
    core_ok.store.map_message(-1001, "bot", 1, "wxid_baozi", "wxid_baozi:10", "s10")
    agg_ok = ForwardAggregator(core_ok)  # type: ignore[arg-type]
    await agg_ok.enqueue(
        thread_id="filehelper",
        tg_chat=-1002,
        tg_topic=0,
        entry=ForwardEntry(
            tg_msg_id=801,
            side="user",
            msg=object(),
            fwd_info={"date": 1700000010, "origin_type": "channel", "from_chat_id": -1001, "direct_msg_id": 1},
            raw_text="好文章",
        ),
    )
    res_ok = await agg_ok.flush(-1002, 0)
    assert res_ok is not None and res_ok.get("native") is True
    assert wx_ok.native_calls[0]["mode"] == "single"
    assert wx_ok.text_calls == []

    # 2. Native returns 422 -> falls back to send_text with URL
    wx_fb = _FakeWeChat(fail_native=True)
    core_fb = _FakeBridgeCoreForForwards(tmp_path / "fb", wechat=wx_fb)
    core_fb.store.map_message(-1001, "bot", 1, "wxid_baozi", "wxid_baozi:10", "s10")
    agg_fb = ForwardAggregator(core_fb)  # type: ignore[arg-type]
    await agg_fb.enqueue(
        thread_id="filehelper",
        tg_chat=-1002,
        tg_topic=0,
        entry=ForwardEntry(
            tg_msg_id=802,
            side="user",
            msg=object(),
            fwd_info={"date": 1700000010, "origin_type": "channel", "from_chat_id": -1001, "direct_msg_id": 1},
            raw_text="好文章",
        ),
    )
    await agg_fb.flush(-1002, 0)
    assert len(wx_fb.text_calls) == 1
    assert "https://example.com/a" in wx_fb.text_calls[0][1]


@pytest.mark.asyncio
async def test_build_batch_title_preserves_single_source_when_one_item_unindexed(tmp_path) -> None:
    from tg_bridge.forwards import ForwardAggregator

    core = _FakeBridgeCoreForForwards(tmp_path, wechat=object())
    agg = ForwardAggregator(core)  # type: ignore[arg-type]
    title = await agg._build_batch_title(
        [
            {"src_thread": "room1@chatroom", "sender": "宝子"},
            {"src_thread": "room1@chatroom", "sender": "Candy"},
            {"src_thread": "", "sender": "我"},
        ]
    )
    assert "📋" not in title
    assert title == "群聊的聊天记录（共 3 条）"


def test_linux_atspi_click_node_ignores_setfocus_only_actions() -> None:
    from wechat_box.ui.atspi_driver import LinuxAtspiBackend

    class _FakeActionIface:
        def __init__(self, names: list[str]) -> None:
            self._names = names
            self.invoked: list[int] = []

        def get_n_actions(self) -> int:
            return len(self._names)

        def get_action_name(self, idx: int) -> str:
            return self._names[idx]

        def do_action(self, idx: int) -> bool:
            self.invoked.append(idx)
            return True

    class _FakeNative:
        def __init__(self, act: _FakeActionIface) -> None:
            self._act = act

        def get_action_iface(self) -> _FakeActionIface:
            return self._act

    backend = LinuxAtspiBackend()

    # Qt6 WeChat 4.1.13 `Send` / `Cancel` buttons only expose `SetFocus` -> must return False so X11 clicks coords!
    focus_only_act = _FakeActionIface(["SetFocus"])
    focus_only_node = AtspiNode(
        role="push button",
        name="Send",
        states=_VIS,
        bounds=(676, 887, 112, 30),
        actions=["setfocus"],
        _native=_FakeNative(focus_only_act),
    )
    assert backend.click_node(focus_only_node) is False
    assert focus_only_act.invoked == []

    # When a real click action exists alongside SetFocus, invoke click (index 1) and return True.
    real_click_act = _FakeActionIface(["SetFocus", "click"])
    real_click_node = AtspiNode(
        role="push button",
        name="Send",
        states=_VIS,
        bounds=(676, 887, 112, 30),
        actions=["setfocus", "click"],
        _native=_FakeNative(real_click_act),
    )
    assert backend.click_node(real_click_node) is True
    assert real_click_act.invoked == [1]


@pytest.mark.asyncio
async def test_ui_queue_forward_native_send_reinforces_with_x11_click_when_atspi_noop() -> None:
    from wechat_box.ui_queue import UIQueue

    class _NoopSendClickSM(_FakeForwardStateMachine):
        def click_node(self, node: AtspiNode) -> bool:
            # Simulate Qt6 `SetFocus` no-op on Send button: returns True without clicking!
            if node.display_text.strip().lower() in {"send", "发送"}:
                return True
            return super().click_node(node)

    sm = _NoopSendClickSM()
    x11 = _FakeX11ForForward(sm)
    metas = {
        "wxid_baozi:101": {
            "local_id": 101,
            "svr_id": "s101",
            "msg_uid": "wxid_baozi:101",
            "msg_type": "text",
            "is_outbound": False,
            "sender_name": "宝子",
            "text": "宝仔那个纸箱上面有一个纸袋",
            "filename": "",
            "side_offset": 1,
            "total_offset": 2,
        },
        "wxid_baozi:103": {
            "local_id": 103,
            "svr_id": "s103",
            "msg_uid": "wxid_baozi:103",
            "msg_type": "text",
            "is_outbound": True,
            "sender_name": "我",
            "text": "蜜雪冰城",
            "filename": "",
            "side_offset": 0,
            "total_offset": 0,
        },
    }
    watcher = _FakeWatcherForForward(metas=metas)
    q = UIQueue(atspi=sm, x11=x11, watcher=watcher, switch_settle_sec=0.0, db_confirm_timeout=2.0)
    res = await q.forward_native(
        "wxid_baozi",
        "filehelper",
        [
            {"msg_uid": "wxid_baozi:101", "svr_id": "s101"},
            {"msg_uid": "wxid_baozi:103", "svr_id": "s103"},
        ],
        mode="combine",
    )
    assert res["ok"] is True
    assert sm.send_clicked is True
    assert sm.stage == "sent"


def test_sticker_disk_cache_wechat_md5_and_store_wx_server_lookup(tmp_path) -> None:
    from tg_bridge.stickers import StickerDiskCache
    from tg_bridge.store import Store

    cache = StickerDiskCache(tmp_path / "stk_cache")
    gif_bytes = _make_gif_bytes()
    md5 = "295e248ddaf1912fdfe0ebacf56c8789"
    assert cache.get_by_wechat_md5(md5) is None
    cache.put_by_wechat_md5(md5, gif_bytes)
    assert cache.get_by_wechat_md5(md5.upper()) == gif_bytes

    store = Store(tmp_path / "bridge.db")
    store.map_message(-100555, "user", 777, "wxid_3hfq3noest6p22", "wxid_3hfq3noest6p22:94", "5029848379401473420")
    hits = store.find_tg_msgs_by_wx_server("5029848379401473420")
    assert (-100555, "user", 777) in hits
    store.close()


@pytest.mark.asyncio
async def test_history_web_recovers_encrypted_local_emoticon_via_sticker_cache_and_tg_source(tmp_path) -> None:
    import json
    from types import SimpleNamespace

    from aiohttp.test_utils import make_mocked_request

    from tg_bridge.history_web import HistoryWebController
    from tg_bridge.stickers import StickerDiskCache
    from tg_bridge.store import Store
    from tg_bridge.webapp.auth import make_stable_handoff_ticket

    md5 = "295e248ddaf1912fdfe0ebacf56c8789"
    svr_id = "5029848379401473420"
    encrypted_cache_blob = bytes.fromhex("229f272165e79680d200e35d3d6bcf102d801ec907b7da47") * 10
    real_gif = _make_gif_bytes()
    real_webp = _make_webp_bytes()

    class _FakeWeChat:
        async def get_message_item(self, thread_id: str, *, msg_uid: str = "", svr_id: str = "") -> dict[str, object]:
            return {
                "msg_uid": msg_uid or f"{thread_id}:23",
                "svr_id": svr_id or "8888",
                "create_time": 1798730600,
                "chat_history": {
                    "title": "Chat History for Bowie and 淡淡定定有钱剩",
                    "items": [
                        {
                            "sender": "淡淡定定有钱剩",
                            "time": "2026-12-31 23:23",
                            "type": "sticker",
                            "content": "[Sticker]",
                            "data_id": "ee4a58b445225500876f8e76cb27e101",
                            "timestamp": 1798730598,
                            "from_svr_id": "5029848379401473420",
                            "md5": md5,
                        }
                    ],
                },
            }

        async def history_item_media(self, wx_msg: str, item_id: str, *, tier: str = "full") -> tuple[bytes, str]:
            _ = (wx_msg, item_id, tier)
            # Simulate encrypted WeChat 4.x `cache/.../Emoticon/<md5>` returning HTTP 200 ciphertext!
            return encrypted_cache_blob, "application/octet-stream"

    class _FakeTgClient:
        def __init__(self, payload: bytes) -> None:
            self.payload = payload
            self.fetched: list[tuple[int, int]] = []

        async def get_messages(self, chat_id: int, *, ids: int) -> object:
            self.fetched.append((chat_id, ids))
            return SimpleNamespace(
                id=ids,
                media=object(),
                sticker=object(),
                document=SimpleNamespace(mime_type="image/webp"),
                file=SimpleNamespace(mime_type="image/webp"),
            )

        async def download_media(self, msg: object, *, file: object = bytes) -> bytes:
            _ = (msg, file)
            return self.payload

    async def _noop_refresh() -> None:
        return None

    # Case A: sticker_cache already has wxmd5_<md5> -> instant hit without touching Telegram
    store_a = Store(tmp_path / "a.db")
    cache_a = StickerDiskCache(tmp_path / "cache_a")
    cache_a.put_by_wechat_md5(md5, real_gif)
    hid_a = store_a.history_id("filehelper:23", "filehelper", "8888", source_json=json.dumps({"title": "t", "items": []}))
    core_a = SimpleNamespace(
        store=store_a,
        wechat=_FakeWeChat(),
        sticker_cache=cache_a,
        ffmpeg_bin="ffmpeg",
        config=SimpleNamespace(tg_bot_token="tok-a"),
        _contacts={},
        moments=SimpleNamespace(self_wxid="wxid_tc4mjbfe4jen22", self_nickname="淡淡定定有钱剩"),
        refresh_contacts_if_empty=_noop_refresh,
        user_ready=False,
        user=None,
        bot=None,
    )
    ctrl_a = HistoryWebController(core_a)  # type: ignore[arg-type]
    ticket_a = make_stable_handoff_ticket(f"h:{hid_a}", "tok-a")
    req_a = make_mocked_request(
        "GET",
        f"/history/{hid_a}/item/0/media?ticket={ticket_a}&variant=full",
        match_info={"hid": hid_a, "item_id": "0"},
    )
    resp_a = await ctrl_a.handle_item_media(req_a)
    assert resp_a.status == 200
    assert bytes(resp_a.body or b"").startswith(b"GIF8")
    store_a.close()

    # Case B: sticker_cache cold -> retroactive lookup via Store `wx_server` -> Telegram sticker download -> cached & served!
    store_b = Store(tmp_path / "b.db")
    store_b.map_message(-100555, "user", 777, "wxid_3hfq3noest6p22", "wxid_3hfq3noest6p22:94", svr_id)
    cache_b = StickerDiskCache(tmp_path / "cache_b")
    hid_b = store_b.history_id("filehelper:23", "filehelper", "8888", source_json=json.dumps({"title": "t", "items": []}))
    fake_user = _FakeTgClient(real_webp)
    core_b = SimpleNamespace(
        store=store_b,
        wechat=_FakeWeChat(),
        sticker_cache=cache_b,
        ffmpeg_bin="ffmpeg",
        config=SimpleNamespace(tg_bot_token="tok-b"),
        _contacts={},
        moments=SimpleNamespace(self_wxid="wxid_tc4mjbfe4jen22", self_nickname="淡淡定定有钱剩"),
        refresh_contacts_if_empty=_noop_refresh,
        user_ready=True,
        user=fake_user,
        bot=None,
    )
    ctrl_b = HistoryWebController(core_b)  # type: ignore[arg-type]
    ticket_b = make_stable_handoff_ticket(f"h:{hid_b}", "tok-b")
    req_b = make_mocked_request(
        "GET",
        f"/history/{hid_b}/item/0/media?ticket={ticket_b}&variant=full",
        match_info={"hid": hid_b, "item_id": "0"},
    )
    resp_b = await ctrl_b.handle_item_media(req_b)
    assert resp_b.status == 200
    assert fake_user.fetched == [(-100555, 777)]
    assert bytes(resp_b.body or b"").startswith((b"RIFF", b"GIF8", b"\x89PNG"))
    # Must also backfill sticker_cache so subsequent opens don't hit Telegram again!
    assert cache_b.get_by_wechat_md5(md5) is not None
    store_b.close()


@pytest.mark.asyncio
async def test_forwards_caches_sticker_by_wcdb_md5_during_resolution(tmp_path) -> None:
    from tg_bridge.forwards import ForwardAggregator, ForwardEntry
    from tg_bridge.stickers import StickerDiskCache

    md5 = "295e248ddaf1912fdfe0ebacf56c8789"
    gif_stk = _make_gif_bytes()

    class _FakeWeChat:
        async def get_message_item(self, tid: str, *, msg_uid: str = "", svr_id: str = "") -> dict[str, object]:
            return {
                "msg_uid": msg_uid,
                "svr_id": svr_id,
                "msg_type": "sticker",
                "sender_name": "淡淡定定有钱剩",
                "is_sender": True,
                "create_time": 1798730598,
                "media": {"md5": md5},
            }

        async def download_media(self, msg_uid: str, *, tier: str = "full") -> tuple[bytes, str]:
            # Encrypted ciphertext on WeChat side -> fails decode, falls back to TG download_fn!
            return b"\x22\x9f\x27\x21" * 16, "application/octet-stream"

    core = _FakeBridgeCoreForForwards(tmp_path, wechat=_FakeWeChat())
    core.sticker_cache = StickerDiskCache(tmp_path / "stk_cache")
    agg = ForwardAggregator(core)  # type: ignore[arg-type]

    async def _dl() -> bytes:
        return gif_stk

    entry = ForwardEntry(
        tg_msg_id=901,
        side="user",
        msg=object(),
        fwd_info={"date": 1798730598},
        raw_text="",
        tg_media_kind="sticker",
        tg_media_mime="image/gif",
        download_fn=_dl,
    )
    res = await agg._resolve_item(entry, (-1001, 1, "wxid_baozi", "wxid_baozi:94", "5029848379401473420"))
    assert res["kind"] == "media"
    assert core.sticker_cache.get_by_wechat_md5(md5) is not None


@pytest.mark.asyncio
async def test_native_combine_forward_bootstraps_from_visible_row_when_targets_scrolled_above_viewport() -> None:
    """When all targets are scrolled above the current bottom viewport (e.g. newer messages arrived),
    `forward_native(mode='combine')` must enter multi-select via a visible bottom row, UNCHECK that
    non-target bootstrap row, scroll upward, check ONLY the real targets (including duplicate stickers),
    and complete native `Combine and Forward` instead of failing with `Could not locate anchor message`.
    """
    from wechat_box.ui.queue import UIQueue

    class _ScrolledForwardSM(_FakeForwardStateMachine):
        def __init__(self) -> None:
            super().__init__()
            self.scroll_pages = 0
            # Page 0 (bottom of chat): 3 newer non-target messages (NONE of our targets are here!)
            self.bottom_rows = [
                (201, "宝子 晚安", (301, 400, 978, 54)),
                (202, "宝子 Animated Stickers", (301, 454, 978, 137)),
                (203, "淡淡定定有钱剩 好滴", (301, 591, 978, 54)),
            ]
            # Page 1 (after scrolling up): our 4 real targets (including 2 Animated Stickers!)
            self.older_rows = [
                (101, "淡淡定定有钱剩 这么晚还打啥", (301, 200, 978, 54)),
                (102, "宝子 Animated Stickers", (301, 254, 978, 137)),
                (103, "淡淡定定有钱剩 睡觉觉", (301, 391, 978, 54)),
                (104, "宝子 Animated Stickers", (301, 445, 978, 137)),
            ]
            self.rows_spec = list(self.bottom_rows)
            self._prechecked_on_right_click: int | None = None
            self.sent_checked_snapshot: set[int] = set()

        def _apply_click(self, x: int, y: int, *, button: int = 1) -> None:
            self.clicks.append((x, y, button))
            if button == 4:
                self.scroll_pages += 1
                self.rows_spec = list(self.older_rows)
                return
            if button == 3 and self.stage == "chat":
                self._prechecked_on_right_click = None
                for lid, _lbl, (rx, ry, rw, rh) in self.rows_spec:
                    if rx <= x <= rx + rw and ry <= y <= ry + rh:
                        self._prechecked_on_right_click = lid
                        break
                self.stage = "context_menu"
                return
            if button == 1 and self.stage == "context_menu":
                if 345 <= y <= 395:
                    self.stage = "multiselect"
                    if self._prechecked_on_right_click is not None:
                        self.checked_rows.add(self._prechecked_on_right_click)
                    return
            if button == 1 and self.stage == "multiselect":
                for lid, _lbl, (rx, ry, rw, rh) in self.rows_spec:
                    if rx <= x <= rx + rw and ry <= y <= ry + rh:
                        if lid in self.checked_rows:
                            self.checked_rows.remove(lid)
                        else:
                            self.checked_rows.add(lid)
                        return
                if 620 <= x <= 715 and 1205 <= y <= 1290:
                    self.sent_checked_snapshot = set(self.checked_rows)
                    self.stage = "picker"
                    return
            super()._apply_click(x, y, button=button)

        def click_node(self, node: AtspiNode) -> bool:
            lbl = node.display_text.strip()
            if lbl in ("Select...", "多选..."):
                self.stage = "multiselect"
                if self._prechecked_on_right_click is not None:
                    self.checked_rows.add(self._prechecked_on_right_click)
                return True
            if lbl in ("Combine and Forward", "合并转发"):
                self.sent_checked_snapshot = set(self.checked_rows)
                self.stage = "picker"
                return True
            return super().click_node(node)

    sm = _ScrolledForwardSM()
    x11 = _FakeX11ForForward(sm)
    watcher = _FakeWatcherForForward(
        metas={
            "wxid_baozi:101": {
                "local_id": 101,
                "svr_id": "1001",
                "msg_uid": "wxid_baozi:101",
                "msg_type": "text",
                "is_outbound": True,
                "sender_name": "淡淡定定有钱剩",
                "text": "这么晚还打啥",
                "side_offset": 6,
                "total_offset": 13,
            },
            "wxid_baozi:102": {
                "local_id": 102,
                "svr_id": "1002",
                "msg_uid": "wxid_baozi:102",
                "msg_type": "sticker",
                "is_outbound": False,
                "sender_name": "宝子",
                "text": "",
                "side_offset": 5,
                "total_offset": 12,
            },
            "wxid_baozi:103": {
                "local_id": 103,
                "svr_id": "1003",
                "msg_uid": "wxid_baozi:103",
                "msg_type": "text",
                "is_outbound": True,
                "sender_name": "淡淡定定有钱剩",
                "text": "睡觉觉",
                "side_offset": 4,
                "total_offset": 11,
            },
            "wxid_baozi:104": {
                "local_id": 104,
                "svr_id": "1004",
                "msg_uid": "wxid_baozi:104",
                "msg_type": "sticker",
                "is_outbound": False,
                "sender_name": "宝子",
                "text": "",
                "side_offset": 3,
                "total_offset": 10,
            },
        }
    )
    q = UIQueue(watcher=watcher, atspi=sm, x11=x11, switch_settle_sec=0.0, db_confirm_timeout=0.5)
    res = await q.forward_native(
        "wxid_baozi",
        "filehelper",
        [
            {"msg_uid": "wxid_baozi:101", "svr_id": "1001"},
            {"msg_uid": "wxid_baozi:102", "svr_id": "1002"},
            {"msg_uid": "wxid_baozi:103", "svr_id": "1003"},
            {"msg_uid": "wxid_baozi:104", "svr_id": "1004"},
        ],
        mode="combine",
    )
    assert res["ok"] is True
    assert res["native"] is True
    # Bootstrap bottom row (203) MUST have been unchecked, newer sticker (202) NOT falsely checked,
    # and ONLY the 4 real targets checked when Combine and Forward was clicked!
    assert sm.sent_checked_snapshot == {101, 102, 103, 104}
    assert sm.send_clicked is True


@pytest.mark.asyncio
async def test_forwards_option_b_preserves_sender_id_and_sticker_metadata_for_history_web(tmp_path) -> None:
    """When native forward falls back to Option B, synthetic `source_json` must still carry
    `sender_id`, `type`, `md5`, `from_svr_id`, `timestamp` so `/history/<hid>` resolves BOTH
    avatars (even when two contacts share the name '宝子'!) AND renders stickers.
    """
    from types import SimpleNamespace

    from aiohttp.test_utils import make_mocked_request

    from tg_bridge.client import WeChatdError
    from tg_bridge.forwards import ForwardAggregator, ForwardEntry
    from tg_bridge.history_web import HistoryWebController
    from tg_bridge.stickers import StickerDiskCache
    from tg_bridge.webapp.auth import make_stable_handoff_ticket

    md5 = "295e248ddaf1912fdfe0ebacf56c8789"
    gif_stk = _make_gif_bytes()
    avatar_png = _make_webp_bytes()

    class _FakeWeChat:
        def __init__(self) -> None:
            self.sent_texts: list[str] = []

        async def status(self) -> dict[str, object]:
            return {"self_wxid": "wxid_self_me", "self_nickname": "淡淡定定有钱剩"}

        async def avatar(self, wxid: str) -> bytes:
            assert wxid in ("wxid_self_me", "wxid_baozi_1")
            return avatar_png

        async def get_message_item(self, tid: str, *, msg_uid: str = "", svr_id: str = "") -> dict[str, object]:
            if tid == "filehelper":
                return {"msg_uid": msg_uid, "svr_id": svr_id, "msg_type": "text", "text": "merged"}
            if msg_uid == "wxid_baozi_1:10":
                return {
                    "msg_uid": "wxid_baozi_1:10",
                    "svr_id": "9001",
                    "msg_type": "text",
                    "sender_id": "wxid_baozi_1",
                    "sender_name": "宝子",
                    "is_sender": False,
                    "create_time": 1798730500,
                    "text": "心情不好就打啊",
                }
            return {
                "msg_uid": "wxid_baozi_1:11",
                "svr_id": "9002",
                "msg_type": "sticker",
                "sender_id": "wxid_self_me",
                "sender_name": "淡淡定定有钱剩",
                "is_sender": True,
                "create_time": 1798730520,
                "media": {"md5": md5},
            }

        async def download_media(self, msg_uid: str, *, tier: str = "full") -> tuple[bytes, str]:
            return b"\x22\x9f\x27\x21" * 16, "application/octet-stream"

        async def forward_native(self, *args, **kwargs) -> dict[str, object]:
            raise WeChatdError("simulated fallback", status_code=422, code="forward_out_of_view")

        async def send_text(self, tid: str, text: str) -> dict[str, object]:
            self.sent_texts.append(text)
            return {"ok": True, "msg_uid": f"{tid}:80", "svr_id": "8800"}

        async def send_media_batch(self, tid: str, items: list[dict[str, object]]) -> dict[str, object]:
            return {"ok": True, "items": [{"msg_uid": f"{tid}:81", "svr_id": "8801"} for _ in items]}

    wx = _FakeWeChat()
    core = _FakeBridgeCoreForForwards(tmp_path, wechat=wx)
    # Two contacts share the name '宝子' (mirrors real ECS state!)
    core._contacts = {
        "wxid_baozi_1": {"wxid": "wxid_baozi_1", "remark": "宝子", "nickname": "Bowie"},
        "wxid_baozi_2": {"wxid": "wxid_baozi_2", "remark": "宝子", "nickname": "Bowie2"},
    }
    core.moments = SimpleNamespace(self_wxid="wxid_self_me", self_nickname="淡淡定定有钱剩")
    core.sticker_cache = StickerDiskCache(tmp_path / "stk_opt_b")
    core.config.render_image_cards = True
    core.config.tg_bot_token = "tok-opt-b"
    core._can_send_as_user = lambda need_file=False: True
    core.reader = SimpleNamespace(enabled=False)

    async def _noop_send_file(*args, **kwargs):
        return SimpleNamespace(id=5555, date=None, media=None, message="")

    core.user = SimpleNamespace(send_file=_noop_send_file)
    core._send_as_user_guarded = lambda chat_id, fn, **kw: fn()
    core._record_user_card_msg = lambda *a, **kw: None

    agg = ForwardAggregator(core)  # type: ignore[arg-type]

    async def _dl() -> bytes:
        return gif_stk

    e1 = ForwardEntry(
        tg_msg_id=10,
        side="bot",
        msg=object(),
        fwd_info={"date": 1798730500, "from_chat_id": -1001, "direct_msg_id": 10},
        raw_text="心情不好就打啊",
    )
    e2 = ForwardEntry(
        tg_msg_id=11,
        side="user",
        msg=object(),
        fwd_info={"date": 1798730520, "from_chat_id": -1001, "direct_msg_id": 11},
        raw_text="",
        tg_media_kind="sticker",
        tg_media_mime="image/gif",
        download_fn=_dl,
    )
    core.store.map_message(-1001, "bot", 10, "wxid_baozi_1", "wxid_baozi_1:10", "9001")
    core.store.map_message(-1001, "user", 11, "wxid_baozi_1", "wxid_baozi_1:11", "9002")

    from tg_bridge.forwards import _ForwardBuffer

    buf = _ForwardBuffer(tg_chat=-1009, tg_topic=0, thread_id="filehelper", started_at=0.0, items=[e1, e2])
    await agg._flush_buffer(buf)

    # Verify history record saved by `_repost_merged_forward_card_as_user` has rich sender_id & sticker metadata
    hid = core.store.history_id("filehelper:80", "filehelper", "8800")
    rec = core.store.get_history_record(hid)
    assert rec is not None

    ctrl = HistoryWebController(core)  # type: ignore[arg-type]
    ticket = make_stable_handoff_ticket(f"h:{hid}", "tok-opt-b")
    payload = await ctrl._build_payload(rec, ticket)
    items = payload["items"]
    assert len(items) == 2
    # Both avatars MUST resolve (even with duplicate '宝子' in contacts!)
    assert items[0]["avatarUrl"] != ""
    assert items[1]["avatarUrl"] != ""
    # Sticker item MUST have mediaUrl and serve the cached GIF!
    assert items[1]["kind"] == "sticker"
    assert items[1]["mediaUrl"] != ""
    req = make_mocked_request(
        "GET",
        f"/history/{hid}/item/1/media?ticket={ticket}&variant=full",
        match_info={"hid": hid, "item_id": "1"},
    )
    resp = await ctrl.handle_item_media(req)
    assert resp.status == 200
    assert bytes(resp.body or b"").startswith(b"GIF8")


@pytest.mark.asyncio
async def test_send_user_inline_card_survives_duplicate_query_and_retries_empty_result(tmp_path) -> None:
    """`on_bot_inline_query` must not prematurely `.pop(tok)` (so duplicate/retried Telegram inline
    queries still receive the card), and `_send_user_inline_card` must retry once on empty results.
    """
    from types import SimpleNamespace

    from telethon import Button

    from tg_bridge.store import Store
    from tg_bridge.user_cards import UserCardsMixin

    class _FakeInlineResult:
        def __init__(self, tok: str) -> None:
            self.tok = tok
            self.clicked = False

        async def click(self, chat_id: int, *, reply_to=None, silent=True):
            self.clicked = True
            return SimpleNamespace(id=7777)

    class _FakeEvent:
        def __init__(self, sender_id: int, text: str) -> None:
            self.sender_id = sender_id
            self.text = text
            self.answered: list[list[object]] = []
            self.builder = SimpleNamespace(photo=self._build_photo, article=self._build_article)

        async def _build_photo(self, photo, **kw):
            return ("photo_res", kw.get("id"))

        async def _build_article(self, **kw):
            return ("article_res", kw.get("id"))

        async def answer(self, results, **kw):
            self.answered.append(list(results))

    class _Harness(UserCardsMixin):
        def __init__(self) -> None:
            self.store = Store(tmp_path / "ic.db")
            self.store.owner = 12345
            self._inline_cards: dict[str, dict[str, object]] = {}
            self._inline_disabled_logged = False
            self.user_ready = True
            self.query_calls = 0
            self.events: list[_FakeEvent] = []
            self.user = SimpleNamespace(inline_query=self._inline_query)

        async def _get_bot_username(self) -> str:
            return "ZWeChat_bot"

        async def _upload_bot_inline_photo(self, card_png: bytes, chat_id: int, *, file_name: str = "card.png"):
            return "FAKE_INPUT_PHOTO"

        async def _send_as_user_guarded(self, chat_id, fn, **kw):
            return await fn()

        async def _inline_query(self, bot_peer: str, tok: str, *, entity=None):
            self.query_calls += 1
            ev = _FakeEvent(12345, tok)
            self.events.append(ev)
            await self.on_bot_inline_query(ev)
            # First query simulates Telegram dropping/returning empty even after bot answered!
            if self.query_calls == 1:
                return []
            # Second query must STILL get the non-empty bot answer (token was NOT popped on query #1)!
            return [_FakeInlineResult(tok)] if ev.answered and ev.answered[-1] else []

    h = _Harness()
    ok, msg = await h._send_user_inline_card(
        -100999,
        card_png=_make_webp_bytes(),
        caption_html="",
        buttons=[[Button.url("📜 查看聊天记录", "https://t.me/ZWeChat_bot/app?startapp=h_abc")]],
        title="宝子的聊天记录",
        reply_to=None,
        silent=True,
    )
    assert ok is True
    assert msg is not None and msg.id == 7777
    assert h.query_calls == 2
    assert len(h.events[1].answered[-1]) == 1
    assert h._inline_cards == {}
    h.store.close()


@pytest.mark.asyncio
async def test_native_combine_forward_never_matches_substring_text_or_newer_stickers_with_full_window() -> None:
    """Exact regression test for real ECS failure:
    User requests 9 older messages (`打游戏`, `这么晚还打啥`, `心情不好就打啊`, sticker, `都没赢过`,
    sticker, sticker, `睡觉觉`, sticker), while newer non-target messages at the bottom contain
    substring-overlapping text (`想打游戏`, `猪仔快去睡觉觉`) and 4 newer stickers.
    `forward_native(mode='combine')` must check ONLY the exact 9 requested targets — never `想打游戏`,
    never `猪仔快去睡觉觉`, and never any of the newer stickers!
    """
    from wechat_box.ui.queue import UIQueue

    all_msgs = [
        # --- 9 requested targets (local_id 101..109) ---
        {"local_id": 101, "svr_id": "201", "msg_uid": "wxid_baozi:101", "msg_type": "text", "is_outbound": False, "sender_name": "宝子", "text": "打游戏", "side_offset": 8, "total_offset": 16},
        {"local_id": 102, "svr_id": "202", "msg_uid": "wxid_baozi:102", "msg_type": "text", "is_outbound": True, "sender_name": "淡淡定定有钱剩", "text": "这么晚还打啥", "side_offset": 7, "total_offset": 15},
        {"local_id": 103, "svr_id": "203", "msg_uid": "wxid_baozi:103", "msg_type": "text", "is_outbound": False, "sender_name": "宝子", "text": "心情不好就打啊", "side_offset": 7, "total_offset": 14},
        {"local_id": 104, "svr_id": "204", "msg_uid": "wxid_baozi:104", "msg_type": "sticker", "is_outbound": True, "sender_name": "淡淡定定有钱剩", "text": "", "side_offset": 6, "total_offset": 13},
        {"local_id": 105, "svr_id": "205", "msg_uid": "wxid_baozi:105", "msg_type": "text", "is_outbound": True, "sender_name": "淡淡定定有钱剩", "text": "都没赢过", "side_offset": 5, "total_offset": 12},
        {"local_id": 106, "svr_id": "206", "msg_uid": "wxid_baozi:106", "msg_type": "sticker", "is_outbound": False, "sender_name": "宝子", "text": "", "side_offset": 6, "total_offset": 11},
        {"local_id": 107, "svr_id": "207", "msg_uid": "wxid_baozi:107", "msg_type": "sticker", "is_outbound": True, "sender_name": "淡淡定定有钱剩", "text": "", "side_offset": 4, "total_offset": 10},
        {"local_id": 108, "svr_id": "208", "msg_uid": "wxid_baozi:108", "msg_type": "text", "is_outbound": True, "sender_name": "淡淡定定有钱剩", "text": "睡觉觉", "side_offset": 3, "total_offset": 9},
        {"local_id": 109, "svr_id": "209", "msg_uid": "wxid_baozi:109", "msg_type": "sticker", "is_outbound": False, "sender_name": "宝子", "text": "", "side_offset": 5, "total_offset": 8},
        # --- 8 newer NON-target messages (local_id 110..117) ---
        {"local_id": 110, "svr_id": "210", "msg_uid": "wxid_baozi:110", "msg_type": "text", "is_outbound": True, "sender_name": "淡淡定定有钱剩", "text": "还不睡觉觉", "side_offset": 2, "total_offset": 7},
        {"local_id": 111, "svr_id": "211", "msg_uid": "wxid_baozi:111", "msg_type": "sticker", "is_outbound": True, "sender_name": "淡淡定定有钱剩", "text": "", "side_offset": 2, "total_offset": 6},
        {"local_id": 112, "svr_id": "212", "msg_uid": "wxid_baozi:112", "msg_type": "text", "is_outbound": False, "sender_name": "宝子", "text": "想打游戏", "side_offset": 2, "total_offset": 5},
        {"local_id": 113, "svr_id": "213", "msg_uid": "wxid_baozi:113", "msg_type": "sticker", "is_outbound": True, "sender_name": "淡淡定定有钱剩", "text": "", "side_offset": 1, "total_offset": 4},
        {"local_id": 114, "svr_id": "214", "msg_uid": "wxid_baozi:114", "msg_type": "sticker", "is_outbound": False, "sender_name": "宝子", "text": "", "side_offset": 1, "total_offset": 3},
        {"local_id": 115, "svr_id": "215", "msg_uid": "wxid_baozi:115", "msg_type": "sticker", "is_outbound": False, "sender_name": "宝子", "text": "", "side_offset": 0, "total_offset": 2},
        {"local_id": 116, "svr_id": "216", "msg_uid": "wxid_baozi:116", "msg_type": "sticker", "is_outbound": True, "sender_name": "淡淡定定有钱剩", "text": "", "side_offset": 1, "total_offset": 1},
        {"local_id": 117, "svr_id": "217", "msg_uid": "wxid_baozi:117", "msg_type": "text", "is_outbound": True, "sender_name": "淡淡定定有钱剩", "text": "猪仔快去睡觉觉", "side_offset": 0, "total_offset": 0},
    ]

    def _row_label(m: dict[str, object]) -> str:
        sender = str(m["sender_name"])
        if m["msg_type"] == "sticker":
            return f"{sender} Animated Stickers"
        return f"{sender} {m['text']}"

    class _RealisticViewportSM(_FakeForwardStateMachine):
        def __init__(self) -> None:
            super().__init__()
            # Simulate a sliding viewport of 8 rows over the 17 messages, starting at the bottom!
            self.view_start = len(all_msgs) - 8
            self._prechecked: int | None = None
            self.sent_checked_snapshot: set[int] = set()
            self._rebuild_rows()

        def _rebuild_rows(self) -> None:
            y = 120
            specs = []
            for m in all_msgs[self.view_start : self.view_start + 8]:
                h = 110 if m["msg_type"] == "sticker" else 54
                specs.append((int(m["local_id"]), _row_label(m), (301, y, 978, h)))
                y += h
            self.rows_spec = specs

        def _apply_click(self, x: int, y: int, *, button: int = 1) -> None:
            self.clicks.append((x, y, button))
            if button == 4:
                self.view_start = max(0, self.view_start - 1)
                self._rebuild_rows()
                return
            if button == 3 and self.stage == "chat":
                self._prechecked = None
                for lid, _lbl, (rx, ry, rw, rh) in self.rows_spec:
                    if rx <= x <= rx + rw and ry <= y <= ry + rh:
                        self._prechecked = lid
                        break
                self.stage = "context_menu"
                return
            if button == 1 and self.stage == "context_menu":
                if 345 <= y <= 395:
                    self.stage = "multiselect"
                    if self._prechecked is not None:
                        self.checked_rows.add(self._prechecked)
                    return
            if button == 1 and self.stage == "multiselect":
                for lid, _lbl, (rx, ry, rw, rh) in self.rows_spec:
                    if rx <= x <= rx + rw and ry <= y <= ry + rh:
                        if lid in self.checked_rows:
                            self.checked_rows.remove(lid)
                        else:
                            self.checked_rows.add(lid)
                        return
                if 620 <= x <= 715 and 1205 <= y <= 1290:
                    self.sent_checked_snapshot = set(self.checked_rows)
                    self.stage = "picker"
                    return
            super()._apply_click(x, y, button=button)

        def click_node(self, node: AtspiNode) -> bool:
            lbl = node.display_text.strip()
            if lbl in ("Select...", "多选..."):
                self.stage = "multiselect"
                if self._prechecked is not None:
                    self.checked_rows.add(self._prechecked)
                return True
            if lbl in ("Combine and Forward", "合并转发"):
                self.sent_checked_snapshot = set(self.checked_rows)
                self.stage = "picker"
                return True
            return super().click_node(node)

    class _WindowWatcher(_FakeWatcherForForward):
        def list_recent_messages_window(
            self,
            thread_id: str,
            *,
            min_local_id: int,
            context_before: int = 4,
            limit: int = 80,
        ) -> list[dict[str, object]]:
            _ = (thread_id, context_before, limit)
            return [m for m in all_msgs if int(m["local_id"]) >= int(min_local_id) - context_before]

    sm = _RealisticViewportSM()
    x11 = _FakeX11ForForward(sm)
    watcher = _WindowWatcher(metas={str(m["msg_uid"]): m for m in all_msgs})
    q = UIQueue(watcher=watcher, atspi=sm, x11=x11, switch_settle_sec=0.0, db_confirm_timeout=0.5)
    res = await q.forward_native(
        "wxid_baozi",
        "filehelper",
        [{"msg_uid": f"wxid_baozi:{lid}", "svr_id": str(100 + lid)} for lid in range(101, 110)],
        mode="combine",
    )
    assert res["ok"] is True
    assert res["native"] is True
    # MUST select ONLY the exact 9 requested targets (101..109) — NEVER 110..117!
    assert sm.sent_checked_snapshot == set(range(101, 110))
    assert sm.send_clicked is True


@pytest.mark.asyncio
async def test_forwards_encrypted_wcdb_sticker_uses_animated_tg_source_not_static_thumb(tmp_path) -> None:
    """When WeChat's local sticker cache returns encrypted ciphertext, `_resolve_item` must NOT
    short-circuit into `entry.sticker_thumb_fn` (which degrades animated stickers into 2-frame
    static GIFs and poisons `sticker_cache`). It must fall through to `entry.download_fn()` and
    preserve the full multi-frame animation.
    """
    import io

    from PIL import Image

    from tg_bridge.forwards import ForwardAggregator, ForwardEntry
    from tg_bridge.media import probe_sticker_image
    from tg_bridge.stickers import StickerDiskCache

    md5 = "b4888b97395982024b9eb4d9f90f7c3d"

    # Build a real 4-frame animated GIF (distinct frame colors so encoder keeps 4 frames)
    frames = [
        Image.new("RGBA", (64, 64), (255, 0, 0, 255)),
        Image.new("RGBA", (64, 64), (0, 255, 0, 255)),
        Image.new("RGBA", (64, 64), (0, 0, 255, 255)),
        Image.new("RGBA", (64, 64), (255, 255, 0, 255)),
    ]
    anim_buf = io.BytesIO()
    frames[0].save(anim_buf, format="GIF", save_all=True, append_images=frames[1:], duration=80, loop=0)
    anim_gif = anim_buf.getvalue()

    static_thumb_webp = _make_webp_bytes()
    thumb_called = False

    class _FakeWeChat:
        async def get_message_item(self, tid: str, *, msg_uid: str = "", svr_id: str = "") -> dict[str, object]:
            return {
                "msg_uid": msg_uid,
                "svr_id": svr_id,
                "msg_type": "sticker",
                "sender_name": "淡淡定定有钱剩",
                "is_sender": True,
                "create_time": 1798733940,
                "media": {"md5": md5},
            }

        async def download_media(self, msg_uid: str, *, tier: str = "full") -> tuple[bytes, str]:
            return b"\x22\x9f\x27\x21" * 16, "application/octet-stream"

    core = _FakeBridgeCoreForForwards(tmp_path, wechat=_FakeWeChat())
    core.sticker_cache = StickerDiskCache(tmp_path / "stk_anim_cache")
    agg = ForwardAggregator(core)  # type: ignore[arg-type]

    async def _dl_anim() -> bytes:
        return anim_gif

    async def _dl_thumb() -> bytes:
        nonlocal thumb_called
        thumb_called = True
        return static_thumb_webp

    entry = ForwardEntry(
        tg_msg_id=950,
        side="user",
        msg=object(),
        fwd_info={"date": 1798733940},
        raw_text="",
        tg_media_kind="sticker",
        tg_media_mime="image/gif",
        download_fn=_dl_anim,
        sticker_thumb_fn=_dl_thumb,
    )
    res = await agg._resolve_item(entry, (-1001, 1, "wxid_baozi", "wxid_baozi:113", "2280590691042875659"))
    assert res["kind"] == "media"
    assert thumb_called is False
    out_bytes = res["media"]["data"]
    info = probe_sticker_image(out_bytes)
    assert info is not None and info[3] >= 3, f"Expected animated >=3 frames, got {info}"
    cached = core.sticker_cache.get_by_wechat_md5(md5)
    assert cached is not None
    cached_info = probe_sticker_image(cached)
    assert cached_info is not None and cached_info[3] >= 3




