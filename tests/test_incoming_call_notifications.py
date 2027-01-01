"""Unit & integration tests for read-only incoming 1-on-1 call notifications and call card updates."""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiohttp
import httpx
import pytest

from tg_bridge.client import WeChatdClient
from tg_bridge.commands import GROUP_BOT_COMMANDS, PRIVATE_BOT_COMMANDS
from tg_bridge.config import BridgeConfig
from tg_bridge.core import BridgeCore
from tg_bridge.store import Store
from wechat_box.atspi_tree import AtspiNode, inspect_voip_window
from wechat_box.server import WeChatdServer
from wechat_box.voip import VoipManager


class _FakeAtspi:
    def __init__(self, root: AtspiNode | None = None) -> None:
        self.root = root

    def get_wechat_root(self) -> AtspiNode | None:
        return self.root

    def get_voip_window_root(self, **_kw: Any) -> AtspiNode | None:
        return self.root

    def click_node(self, _node: AtspiNode) -> bool:
        return False


class _FakeWatcher:
    def __init__(self, contacts: list[dict[str, Any]] | None = None) -> None:
        self._contacts = contacts or []
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.self_wxid = "wxid_me"
        self.self_nickname = "Me"
        self.is_ready = True

    def get_contacts(self) -> list[dict[str, Any]]:
        return list(self._contacts)

    def emit_event(self, ev_type: str, payload: dict[str, Any]) -> None:
        self.events.append((ev_type, dict(payload)))


class _FakeBot:
    def __init__(self) -> None:
        self._next_id = 100
        self.sent: list[dict[str, Any]] = []
        self.edited: list[dict[str, Any]] = []

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> Any:
        self._next_id += 1
        rec = {"id": self._next_id, "chat_id": chat_id, "text": text, **kwargs}
        self.sent.append(rec)
        return SimpleNamespace(id=self._next_id, message=text)

    async def edit_message(self, chat_id: int, msg_id: int, text: str, **kwargs: Any) -> Any:
        rec = {"chat_id": chat_id, "msg_id": msg_id, "text": text, **kwargs}
        self.edited.append(rec)
        return SimpleNamespace(id=msg_id, message=text)


# ---------------------------------------------------------------------------
# 1. Read-only AT-SPI2 incoming call detection (`locators_voip.py`)
# ---------------------------------------------------------------------------


def test_inspect_voip_window_detects_incoming_voice_video_and_ignores_chat_and_groups() -> None:
    # Incoming 1v1 Chinese video call banner
    vid_banner = AtspiNode(
        role="application",
        name="wechat",
        children=[
            AtspiNode(
                role="frame",
                name="视频通话",
                bounds=(920, 8, 340, 120),
                children=[
                    AtspiNode(role="label", name="张三", bounds=(980, 24, 120, 24)),
                    AtspiNode(role="label", name="邀请你视频通话", bounds=(980, 52, 160, 24)),
                    AtspiNode(role="push button", name="拒绝", bounds=(1140, 40, 40, 40)),
                    AtspiNode(role="push button", name="接受", bounds=(1200, 40, 40, 40)),
                ],
            )
        ],
    )
    snap_v = inspect_voip_window(vid_banner)
    assert snap_v.state == "ringing_in"
    assert snap_v.media == "video"
    assert snap_v.is_group_call is False
    assert snap_v.peer_name == "张三"

    # Unnamed icon-only Qt6 QML notification banner
    icon_banner = AtspiNode(
        role="application",
        name="wechat",
        children=[
            AtspiNode(
                role="notification",
                name="",
                bounds=(920, 10, 340, 96),
                children=[
                    AtspiNode(role="label", name="李四 邀请你语音通话", bounds=(940, 22, 190, 24)),
                    AtspiNode(role="panel", name="", bounds=(1140, 32, 42, 42)),
                    AtspiNode(role="panel", name="", bounds=(1200, 32, 42, 42)),
                ],
            )
        ],
    )
    snap_icon = inspect_voip_window(icon_banner)
    assert snap_icon.state == "ringing_in"
    assert snap_icon.media == "voice"
    assert snap_icon.peer_name == "李四"

    # Main chat workspace containing past call history text must NEVER false-trigger
    main_chat = AtspiNode(
        role="application",
        name="wechat",
        children=[
            AtspiNode(
                role="frame",
                name="微信",
                bounds=(0, 0, 1280, 800),
                children=[
                    AtspiNode(
                        role="text",
                        name="搜索",
                        states=frozenset({"visible", "showing", "editable"}),
                        bounds=(60, 20, 200, 30),
                    ),
                    AtspiNode(role="label", name="邀请你语音通话", bounds=(400, 300, 200, 24)),
                    AtspiNode(
                        role="text",
                        name="输入",
                        states=frozenset({"visible", "showing", "editable"}),
                        bounds=(320, 660, 900, 120),
                    ),
                ],
            )
        ],
    )
    assert inspect_voip_window(main_chat).state == "idle"

    # Group call flagged as is_group_call=True
    grp_banner = AtspiNode(
        role="frame",
        name="群语音通话",
        bounds=(920, 8, 340, 120),
        children=[
            AtspiNode(role="label", name="研发群", bounds=(980, 24, 120, 24)),
            AtspiNode(role="label", name="邀请你加入群聊 群语音", bounds=(980, 52, 200, 24)),
            AtspiNode(role="push button", name="接受", bounds=(1200, 40, 40, 40)),
        ],
    )
    snap_grp = inspect_voip_window(grp_banner)
    assert snap_grp.is_group_call is True


# ---------------------------------------------------------------------------
# 2. Read-only `VoipManager` lifecycle & removed `/v1/calls/*` endpoints
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_voip_manager_emits_offered_updated_ended_and_ignores_groups() -> None:
    watcher = _FakeWatcher(
        contacts=[
            {"wxid": "wxid_alice", "remark": "Alice备注", "nickname": "Alice", "is_group": False},
            {"wxid": "12345@chatroom", "nickname": "研发群", "is_group": True},
        ]
    )
    sup = SimpleNamespace(is_wechat_running=True)
    atspi = _FakeAtspi(None)
    mgr = VoipManager(atspi=atspi, watcher=watcher, supervisor=sup, poll_interval=0.05, idle_miss_threshold=2)

    # 1. Idle poll emits nothing
    await mgr.poll_once()
    assert watcher.events == []

    # 2. Group incoming call is completely ignored
    atspi.root = AtspiNode(
        role="frame",
        name="群语音通话",
        bounds=(900, 8, 340, 120),
        children=[
            AtspiNode(role="label", name="研发群", bounds=(940, 24, 120, 24)),
            AtspiNode(role="label", name="邀请你语音通话", bounds=(940, 52, 160, 24)),
            AtspiNode(role="push button", name="接受", bounds=(1180, 40, 40, 40)),
        ],
    )
    await mgr.poll_once()
    assert watcher.events == []
    assert mgr.has_active_call is False

    # 3. 1v1 incoming voice call initially without peer name -> offered, then refined -> updated
    atspi.root = AtspiNode(
        role="frame",
        name="语音通话",
        bounds=(900, 8, 340, 120),
        children=[
            AtspiNode(role="label", name="邀请你语音通话", bounds=(940, 52, 160, 24)),
            AtspiNode(role="push button", name="接受", bounds=(1180, 40, 40, 40)),
        ],
    )
    await mgr.poll_once()
    assert len(watcher.events) == 1
    assert watcher.events[0][0] == "call.offered"
    assert watcher.events[0][1]["peer_name"] == "微信好友"
    assert watcher.events[0][1]["thread_id"] == ""
    call_id = watcher.events[0][1]["call_id"]

    # Peer name renders on next poll -> resolves thread_id and emits call.updated
    atspi.root = AtspiNode(
        role="frame",
        name="语音通话",
        bounds=(900, 8, 340, 120),
        children=[
            AtspiNode(role="label", name="Alice备注", bounds=(940, 24, 120, 24)),
            AtspiNode(role="label", name="邀请你语音通话", bounds=(940, 52, 160, 24)),
            AtspiNode(role="push button", name="接受", bounds=(1180, 40, 40, 40)),
        ],
    )
    await mgr.poll_once()
    assert len(watcher.events) == 2
    assert watcher.events[1][0] == "call.updated"
    assert watcher.events[1][1]["call_id"] == call_id
    assert watcher.events[1][1]["thread_id"] == "wxid_alice"
    assert watcher.events[1][1]["peer_name"] == "Alice备注"

    # 4. Banner disappears -> 1st miss holds, 2nd miss emits call.ended(reason="ringing_ended")
    atspi.root = None
    await mgr.poll_once()
    assert len(watcher.events) == 2
    await mgr.poll_once()
    assert len(watcher.events) == 3
    assert watcher.events[2][0] == "call.ended"
    assert watcher.events[2][1]["call_id"] == call_id
    assert watcher.events[2][1]["reason"] == "ringing_ended"
    assert mgr.has_active_call is False


@pytest.mark.asyncio
async def test_wechatd_server_removed_call_control_endpoints(tmp_path: Path) -> None:
    watcher = _FakeWatcher()
    fake_ui = SimpleNamespace(queue_depth=0, is_wedged=lambda: False)
    fake_sup = SimpleNamespace(
        wechat_pid=1234,
        is_wechat_running=True,
        virtual_mic_ready=True,
        vnc_listen="127.0.0.1:6080",
        proxy_mode="direct",
        uptime_sec=5.0,
        is_healthy=lambda: (True, []),
    )
    server = WeChatdServer(
        token="tok",
        watcher=watcher,
        ui_queue=fake_ui,  # type: ignore[arg-type]
        atspi=_FakeAtspi(),  # type: ignore[arg-type]
        supervisor=fake_sup,
        host="127.0.0.1",
        port=0,
        staging_dir=tmp_path / "staging",
        token_file=tmp_path / "token",
    )
    await server.start()
    try:
        base = f"http://127.0.0.1:{server.bound_port}"
        headers = {"Authorization": "Bearer tok"}
        async with aiohttp.ClientSession(headers=headers) as http:
            async with http.get(f"{base}/v1/status") as r:
                assert r.status == 200
                body = await r.json()
                assert body["virtual_mic_ready"] is True
                assert "virtual_cam_ready" not in body
                assert "voip_video_quality" not in body
                assert "active_call" not in body
            for method, path in (
                ("GET", "/v1/calls/current"),
                ("POST", "/v1/calls/dial"),
                ("POST", "/v1/calls/answer"),
                ("POST", "/v1/calls/reject"),
                ("POST", "/v1/calls/hangup"),
                ("GET", "/v1/calls/wxcall_1/media"),
            ):
                async with http.request(method, f"{base}{path}") as r:
                    assert r.status == 404, f"{method} {path} should be removed (got {r.status})"
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# 3. `tg_bridge` call card lifecycle, long phone call merge & removed commands
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tg_bridge_long_phone_call_two_stage_merge_and_removed_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    store = Store(tmp_path / "bridge.db")
    store.owner = 42
    tg_chat = -1009911
    store.link("wxid_bob", tg_chat, "Bob")

    bot = _FakeBot()
    wechat = WeChatdClient(
        base_url="http://wechatd",
        token="t",
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"ok": True})),
    )
    cfg = BridgeConfig(
        tg_api_id=123,
        tg_api_hash="hash",
        tg_bot_token="1:tok",
        data_dir=tmp_path,
        wechatd_url="http://wechatd",
        wechatd_token="t",
    )
    core = BridgeCore(cfg, store, wechat, bot)
    try:
        # Removed commands are absent from bot menus & router
        priv_cmds = {c for c, _ in PRIVATE_BOT_COMMANDS}
        grp_cmds = {c for c, _ in GROUP_BOT_COMMANDS}
        for removed in ("call", "vcall", "voip", "hangup", "endcall"):
            assert removed not in priv_cmds
            assert removed not in grp_cmds
        assert await core.commands.handle_command(text="/call Bob", chat_id=42, sender_id=42, is_private=True) is None
        assert await core.commands.handle_command(text="/vcall Bob", chat_id=42, sender_id=42, is_private=True) is None
        assert await core.commands.handle_command(text="/hangup", chat_id=42, sender_id=42, is_private=True) is None

        # Stale replayed call.offered (>65s old) is ignored
        await core.calls.on_call_offered(
            {"call_id": "wxcall_stale", "thread_id": "wxid_bob", "peer_name": "Bob", "media": "voice"},
            event_timestamp=int(time.time()) - 120,
        )
        assert len(bot.sent) == 0

        # Live incoming video call -> ringing card with phone hint, zero buttons
        await core.calls.on_call_offered(
            {"call_id": "wxcall_long", "thread_id": "wxid_bob", "peer_name": "Bob", "media": "video"}
        )
        assert len(bot.sent) == 1
        card_id = bot.sent[0]["id"]
        assert bot.sent[0].get("buttons") is None
        assert bot.sent[0]["text"] == (
            "📹 <b>微信视频来电</b>\n"
            "<blockquote>来电人：<b>Bob</b>\n"
            "状态：🟡 正在响铃</blockquote>\n"
            "📱 请在手机上接听。"
        )

        # User picks up on phone -> Linux banner closes -> neutral ringing ended
        await core.calls.on_call_ended({"call_id": "wxcall_long", "reason": "ringing_ended"})
        assert bot.edited[-1]["msg_id"] == card_id
        assert bot.edited[-1]["text"] == (
            "📹 <b>微信视频来电</b>\n"
            "<blockquote>来电人：<b>Bob</b>\n"
            "状态：⚪ 响铃已结束</blockquote>"
        )

        # Stage 1 DB record: "已在其他设备接听"
        await core.handle_event(
            {
                "id": 10,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_bob:100",
                    "thread_id": "wxid_bob",
                    "svr_id": "sv_100",
                    "is_sender": False,
                    "sender_name": "Bob",
                    "msg_type": "call",
                    "text": "[视频通话] 已在其他设备接听",
                    "call": {"media": "video", "status": "answered_elsewhere", "text": "已在其他设备接听"},
                },
            }
        )
        assert len(bot.sent) == 1
        assert bot.edited[-1]["msg_id"] == card_id
        assert bot.edited[-1]["text"] == (
            "📹 <b>微信视频来电</b>\n"
            "<blockquote>来电人：<b>Bob</b>\n"
            "状态：⚪ 已在其他设备接听</blockquote>"
        )

        # Simulate a 15-minute phone call finishing: shift ended_at_mono back by 900s
        recent = core.calls._recent_calls["wxcall_long"]
        recent.ended_at_mono = time.monotonic() - 900.0

        # Stage 2 DB record: "通话时长 15:00" upgrades the SAME card in place!
        # 2026-12-31 16:35:00 CST (1798706100) minus 900s => 16:20 CST
        await core.handle_event(
            {
                "id": 11,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_bob:101",
                    "thread_id": "wxid_bob",
                    "svr_id": "sv_101",
                    "create_time": 1798706100,
                    "is_sender": False,
                    "sender_name": "Bob",
                    "msg_type": "call",
                    "text": "[视频通话] 通话时长 15:00",
                    "call": {"media": "video", "status": "completed", "duration_text": "15:00", "text": "通话时长 15:00"},
                },
            }
        )
        assert len(bot.sent) == 1
        assert bot.edited[-1]["msg_id"] == card_id
        assert bot.edited[-1]["text"] == (
            "📹 <b>微信视频来电</b>\n"
            "<blockquote>来电人：<b>Bob</b>\n"
            "状态：⚪ 已在其他设备接听\n"
            "时长：<b>15:00</b>（<code>16:20</code> 接通）</blockquote>"
        )

        # Unmatched thread_id in call.offered (sent to owner DM) still merges by peer_name!
        await core.calls.on_call_offered(
            {"call_id": "wxcall_unmatched", "thread_id": "", "peer_name": "Bob", "media": "voice"}
        )
        assert len(bot.sent) == 2
        dm_card_id = bot.sent[-1]["id"]
        assert bot.sent[-1]["chat_id"] == 42
        await core.calls.on_call_ended({"call_id": "wxcall_unmatched", "reason": "ringing_ended"})
        await core.handle_event(
            {
                "id": 12,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_bob:102",
                    "thread_id": "wxid_bob",
                    "svr_id": "sv_102",
                    "is_sender": False,
                    "sender_name": "Bob",
                    "msg_type": "call",
                    "text": "[语音通话] 未接听",
                    "call": {"media": "voice", "status": "missed", "text": "未接听"},
                },
            }
        )
        assert len(bot.sent) == 2
        assert bot.edited[-1]["msg_id"] == dm_card_id
        assert bot.edited[-1]["text"] == (
            "📞 <b>微信语音来电</b>\n"
            "<blockquote>来电人：<b>Bob</b>\n"
            "状态：⚪ 未接听</blockquote>"
        )
    finally:
        await core.stop()
        await wechat.close()
        store.close()
