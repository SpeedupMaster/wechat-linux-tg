"""Tests for localizing English WeChat `49/19` chat history titles & placeholders into official Chinese."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from aiohttp.test_utils import make_mocked_request

from tests.test_tg_bridge import FakeBot, FakeUser, _make_config
from tg_bridge.client import WeChatdClient
from tg_bridge.core import BridgeCore
from tg_bridge.formatting import (
    chat_history_filename,
    format_chat_history_summary,
    localize_chat_history_text,
    localize_chat_history_title,
    render_chat_history_html,
)
from tg_bridge.history_web import HistoryWebController
from tg_bridge.store import Store
from tg_bridge.webapp.auth import make_stable_handoff_ticket


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("Chat History for 淡淡定定有钱剩 and Bowie", "淡淡定定有钱剩和 Bowie 的聊天记录"),
        ("Chat History for Bowie and 淡淡定定有钱剩", "Bowie 和淡淡定定有钱剩的聊天记录"),
        ("Chat History for 张三 and 李四", "张三和李四的聊天记录"),
        ("Chat History for Alice and Bob", "Alice 和 Bob 的聊天记录"),
        ("Chat History for 淡淡定定有钱剩", "淡淡定定有钱剩的聊天记录"),
        ("Chat History for ProjectTeam", "ProjectTeam 的聊天记录"),
        ("Group Chat History", "群聊的聊天记录"),
        ("Chat History for Group Chat", "群聊的聊天记录"),
        ("Chat History", "聊天记录"),
        ("淡淡定定有钱剩和 Bowie 的聊天记录", "淡淡定定有钱剩和 Bowie 的聊天记录"),
        ("自定义标题", "自定义标题"),
        ("", "聊天记录"),
    ],
)
def test_localize_chat_history_title_matches_official_wechat_zh(raw: str, want: str) -> None:
    assert localize_chat_history_title(raw) == want


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("[Sticker]", "[动画表情]"),
        ("[Animated Sticker]", "[动画表情]"),
        ("[Photo]", "[图片]"),
        ("[Image]", "[图片]"),
        ("[Video]", "[视频]"),
        ("[Voice]", "[语音]"),
        ("[File] report.pdf", "[文件] report.pdf"),
        ("[Link] 2027红包封面", "[链接] 2027红包封面"),
        ("[Location] 广州塔", "[位置] 广州塔"),
        ("[Contact Card] Bowie", "[名片] Bowie"),
        ("[Mini Program] 美团外卖", "[小程序] 美团外卖"),
        ("[Channels] 第一财经", "[视频号] 第一财经"),
        ("[Chat History] Chat History for Alice and Bob", "[聊天记录] Alice 和 Bob 的聊天记录"),
        ("[聊天记录] Chat History for 淡淡定定有钱剩 and Bowie", "[聊天记录] 淡淡定定有钱剩和 Bowie 的聊天记录"),
        ("[Note] 购物清单", "[收藏笔记] 购物清单"),
        ("[Red Packet] 恭喜发财", "[红包] 恭喜发财"),
        ("[Transfer] ¥100.00", "[转账] ¥100.00"),
        ("[Music] 稻香", "[音乐] 稻香"),
        ("淡淡定定有钱剩: [Sticker]", "淡淡定定有钱剩: [动画表情]"),
        ("Bowie: [Photo]", "Bowie: [图片]"),
        ("普通文本 [keep me] 不误伤", "普通文本 [keep me] 不误伤"),
    ],
)
def test_localize_chat_history_text_placeholders(raw: str, want: str) -> None:
    assert localize_chat_history_text(raw) == want


def test_summary_filename_and_offline_html_use_localized_zh() -> None:
    ch = {
        "title": "Chat History for 淡淡定定有钱剩 and Bowie",
        "desc": "淡淡定定有钱剩: 起身\n淡淡定定有钱剩: [Sticker]",
        "items": [
            {"sender": "淡淡定定有钱剩", "time": "2027-01-01 12:08", "type": "text", "content": "起身"},
            {"sender": "淡淡定定有钱剩", "time": "2027-01-01 12:35", "type": "sticker", "content": "[Sticker]"},
            {
                "sender": "Bowie",
                "time": "2027-01-01 12:36",
                "type": "chat_history",
                "nested_title": "Chat History for Alice and Bob",
                "nested_items": [
                    {"sender": "Alice", "time": "2027-01-01 10:00", "type": "image", "content": "[Photo]"}
                ],
            },
        ],
    }

    summary = format_chat_history_summary(ch)
    assert "淡淡定定有钱剩和 Bowie 的聊天记录" in summary
    assert "[动画表情]" in summary
    assert "Chat History for" not in summary
    assert "[Sticker]" not in summary

    assert chat_history_filename(ch) == "淡淡定定有钱剩和_Bowie_的聊天记录.html"

    offline = render_chat_history_html(ch).decode("utf-8")
    assert "淡淡定定有钱剩和 Bowie 的聊天记录" in offline
    assert "Alice 和 Bob 的聊天记录" in offline
    assert "[动画表情]" in offline
    assert "[图片]" in offline
    assert "Chat History for" not in offline
    assert "[Sticker]" not in offline


@pytest.mark.asyncio
async def test_history_web_and_telegram_card_localize_english_chat_history(tmp_path: Path) -> None:
    ch = {
        "title": "Chat History for 淡淡定定有钱剩 and Bowie",
        "desc": "淡淡定定有钱剩: 起身\n淡淡定定有钱剩: [Sticker]",
        "items": [
            {"sender": "淡淡定定有钱剩", "time": "2027-01-01 12:08", "type": "text", "content": "起身"},
            {"sender": "淡淡定定有钱剩", "time": "2027-01-01 12:35", "type": "sticker", "content": "[Sticker]"},
            {
                "sender": "Bowie",
                "time": "2027-01-01 12:36",
                "type": "chat_history",
                "nested_title": "Chat History for Alice and Bob",
                "nested_items": [
                    {"sender": "Alice", "time": "2027-01-01 10:00", "type": "image", "content": "[Photo]"}
                ],
            },
        ],
    }

    def wechatd_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"contacts": []})

    store = Store(tmp_path / "zh_hist.db")
    store.owner = 42
    store.link("filehelper", -1008811, "文件传输助手")
    cfg = _make_config(tmp_path)
    cfg.render_image_cards = True
    cfg.web_app_url = "https://reader.example.com"
    cfg.web_app_name = "wxapp"
    bot = FakeBot()
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(wechatd_handler))
    core = BridgeCore(cfg, store, wechat, bot, FakeUser())

    captured_card: dict[str, Any] = {}

    def _spy_render_card(*, title: str | None, preview_lines: list[str] | None, item_count: int = 0) -> bytes | None:
        captured_card["title"] = title
        captured_card["preview_lines"] = list(preview_lines or [])
        captured_card["item_count"] = item_count
        return b"\x89PNG\r\n\x1a\nfake"

    try:
        with patch("tg_bridge.inbound.handlers.render_chat_history_card", side_effect=_spy_render_card):
            await core.handle_event(
                {
                    "id": 1,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "filehelper:88",
                        "thread_id": "filehelper",
                        "svr_id": "sv_88",
                        "is_sender": True,
                        "sender_name": "淡淡定定有钱剩",
                        "msg_type": "chat_history",
                        "text": ch["title"],
                        "chat_history": ch,
                    },
                }
            )

        assert captured_card["title"] == "淡淡定定有钱剩和 Bowie 的聊天记录"
        assert "淡淡定定有钱剩: [动画表情]" in captured_card["preview_lines"]
        assert not any("[Sticker]" in ln for ln in captured_card["preview_lines"])

        # Mini App JSON endpoint also localizes English titles & nested titles & placeholders
        hid = store.history_id("filehelper:88", "filehelper", "sv_88", source_json=json.dumps(ch, ensure_ascii=False))
        ctrl = HistoryWebController(core, public_url="https://reader.example.com")
        ticket = make_stable_handoff_ticket(f"h:{hid}", cfg.tg_bot_token)
        req = make_mocked_request(
            "POST",
            f"/history/{hid}/data",
            match_info={"hid": hid},
            payload=None,
        )
        # Invoke _build_payload directly via handle_data with JSON body
        record = store.get_history_record(hid)
        assert record is not None
        payload = await ctrl._build_payload(record, ticket)
        assert payload["title"] == "淡淡定定有钱剩和 Bowie 的聊天记录"
        assert payload["items"][1]["body"] == "[动画表情]"
        assert payload["items"][2]["nestedTitle"] == "Alice 和 Bob 的聊天记录"
        assert payload["items"][2]["nestedItems"][0]["body"] == "[图片]"
        assert "[Sticker]" not in payload["description"]
        _ = req
    finally:
        await core.stop()
        await wechat.close()
        store.close()
