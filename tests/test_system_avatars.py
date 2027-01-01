"""Tests for builtin system session avatar fallbacks (e.g. `notifymessage` / Service Notifications)."""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
from PIL import Image


def test_render_builtin_system_avatar_core_ids_and_non_system_returns_none() -> None:
    from tg_bridge.system_avatars import has_builtin_system_avatar, render_builtin_system_avatar

    for wx_id in (
        "notifymessage",
        "notification_messages",
        "filehelper",
        "weixin",
        "brandsessionholder",
        "brandservicesessionholder",
        "fmessage",
        "newsapp",
        "mphelper",
        "qqmail",
        "medianote",
    ):
        assert has_builtin_system_avatar(wx_id) is True
        raw = render_builtin_system_avatar(wx_id)
        assert raw is not None and raw.startswith(b"\x89PNG\r\n\x1a\n")
        with Image.open(io.BytesIO(raw)) as img:
            assert img.size == (512, 512)
            assert img.mode == "RGB"

    # Case/whitespace insensitive for Service Notifications, exact WeChat orange bg + white foreground
    raw_notify = render_builtin_system_avatar(" NotifyMessage ")
    assert raw_notify is not None
    with Image.open(io.BytesIO(raw_notify)) as img:
        assert img.getpixel((10, 10)) == (245, 134, 45)
        # Center-right megaphone body should contain pure white pixels
        center_px = img.getpixel((280, 256))
        assert center_px[0] > 240 and center_px[1] > 240 and center_px[2] > 240

    # Regular contacts, groups, OAs, and empty IDs must NOT get a builtin system avatar
    for non_sys in ("", "   ", "wxid_alice", "123456@chatroom", "gh_3dfda90e39d6", "wm_1@openim"):
        assert has_builtin_system_avatar(non_sys) is False
        assert render_builtin_system_avatar(non_sys) is None


async def test_sync_chat_avatar_falls_back_to_builtin_for_notifymessage_and_preserves_db_priority(
    tmp_path: Path,
) -> None:
    from tg_bridge.client import WeChatdClient
    from tg_bridge.core import BridgeConfig, BridgeCore
    from tg_bridge.store import Store

    # Distinct custom blue PNG returned by head_image.db for `filehelper` to prove real DB wins over builtin
    real_fh_buf = io.BytesIO()
    Image.new("RGB", (132, 132), (10, 20, 220)).save(real_fh_buf, format="PNG")
    real_fh_png = real_fh_buf.getvalue()

    def _wx_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/contacts":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "contacts": [
                        {
                            "wxid": "notifymessage",
                            "alias": "",
                            "nickname": "服务通知",
                            "remark": "",
                            "is_group": False,
                            "is_official_account": False,
                            "avatar_url": "",
                        },
                        {
                            "wxid": "filehelper",
                            "alias": "",
                            "nickname": "文件传输助手",
                            "remark": "",
                            "is_group": False,
                            "is_official_account": False,
                            "avatar_url": "",
                        },
                    ],
                },
            )
        if req.url.path == "/v1/avatars/filehelper":
            return httpx.Response(200, content=real_fh_png, headers={"Content-Type": "image/png"})
        return httpx.Response(404)

    uploaded_photos: list[tuple[int, bytes]] = []
    sent_replies: list[str] = []

    class _AvatarBotStub:
        async def get_me(self) -> Any:
            return SimpleNamespace(id=999999, username="test_bot")

        async def send_message(self, _cid: int, text: str, **_kw: Any) -> Any:
            sent_replies.append(text)
            return SimpleNamespace(id=len(sent_replies))

        async def set_chat_photo(self, chat_id: int, jpeg_bytes: bytes) -> None:
            uploaded_photos.append((chat_id, jpeg_bytes))

    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:tok",
        bridge_mode="groups",
        wechatd_url="http://wechatd",
        wechatd_token="tok",
        data_dir=tmp_path,
    )
    store = Store(cfg.resolved_db_path)
    store.owner = 42
    store.link("notifymessage", -400101, "服务通知")
    store.link("filehelper", -400102, "文件传输助手")
    store.link("wxid_missing", -400103, "No Avatar User")

    wechat = WeChatdClient(base_url="http://wechatd", token="tok", transport=httpx.MockTransport(_wx_handler))
    core = BridgeCore(cfg, store, wechat, _AvatarBotStub(), None)
    try:
        # 1. `notifymessage` missing from contact.db URL and head_image.db -> builtin orange megaphone fallback
        ok_notify, reason_notify = await core._sync_chat_avatar_with_reason(-400101, "notifymessage", force=True)
        assert ok_notify is True
        assert reason_notify == "updated"
        assert uploaded_photos[-1][0] == -400101
        with Image.open(io.BytesIO(uploaded_photos[-1][1])) as img:
            assert img.format == "JPEG"
            assert img.size == (512, 512)
            r, g, b = img.getpixel((10, 10))
            assert r > 220 and 110 < g < 160 and b < 70

        # `/avatar` command succeeds on the `notifymessage` group
        reply = await core.commands.handle_command(
            text="/avatar",
            chat_id=-400101,
            sender_id=42,
            is_private=False,
        )
        assert "已同步最新微信头像" in (reply or "")

        # 2. Real head_image.db blob for `filehelper` takes priority over builtin fallback
        ok_fh, _ = await core._sync_chat_avatar_with_reason(-400102, "filehelper", force=True)
        assert ok_fh is True
        with Image.open(io.BytesIO(uploaded_photos[-1][1])) as fh_img:
            r, g, b = fh_img.getpixel((10, 10))
            assert b > 180 and r < 50

        # 3. Non-system user without avatar still returns no_avatar
        ok_missing, reason_missing = await core._sync_chat_avatar_with_reason(-400103, "wxid_missing", force=True)
        assert ok_missing is False
        assert reason_missing == "no_avatar"
    finally:
        await core.stop()
        await wechat.close()
        store.close()


async def test_contacts_ctrl_and_history_web_fallback_to_builtin_system_avatar() -> None:
    from tg_bridge.history_web import HistoryWebController
    from tg_bridge.webapp.contacts_ctrl import ContactsWebController

    class _StubWechat:
        async def avatar(self, _wx_id: str) -> bytes | None:
            return None

    core_stub = SimpleNamespace(
        wechat=_StubWechat(),
        _contacts={},
        ffmpeg_bin="ffmpeg",
        config=SimpleNamespace(tg_bot_token="123:tok"),
    )

    contacts_ctrl = ContactsWebController(core_stub)
    res_notify = await contacts_ctrl.get_avatar_bytes("notifymessage")
    assert res_notify is not None
    assert res_notify[0].startswith(b"\x89PNG\r\n\x1a\n")
    assert res_notify[1] == "image/png"
    assert await contacts_ctrl.get_avatar_bytes("wxid_no_avatar") is None

    history_ctrl = HistoryWebController(core_stub)
    h_notify = await history_ctrl._get_avatar_cached("notifymessage")
    assert h_notify is not None
    assert h_notify[0].startswith(b"\x89PNG\r\n\x1a\n")
    assert h_notify[1] == "image/png"
    assert await history_ctrl._get_avatar_cached("wxid_no_avatar") is None
