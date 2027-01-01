"""Tests for persistent Mini App Reply Keyboard buttons (`📸 朋友圈` & `📒 通讯录`) below Bot input box."""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from telethon.tl import types

from tg_bridge.client import WeChatdClient
from tg_bridge.config import BridgeConfig
from tg_bridge.core import BridgeCore
from tg_bridge.store import Store


def _make_config(tmp_path: Path, *, web_app_url: str = "https://app.example.com") -> BridgeConfig:
    return BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:TESTTOKEN",
        bridge_mode="groups",
        data_dir=tmp_path / "data",
        db_path=tmp_path / "bridge.db",
        web_app_url=web_app_url,
        web_app_listen="127.0.0.1:0",
        group_create_min_interval_sec=0.0,
        album_window_sec=0.0,
    )


def _make_signed_init_data(bot_token: str, user_id: int, *, auth_date: int | None = None) -> str:
    pairs = {
        "auth_date": str(int(time.time()) if auth_date is None else auth_date),
        "query_id": "AAHdF6IQAAAAAN0XohDhrOrc",
        "user": json.dumps({"id": int(user_id), "first_name": "Owner"}, separators=(",", ":")),
    }
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(pairs)


class _FakeBot:
    def __init__(self) -> None:
        self._msg_seq = 100
        self.sent_messages: list[dict[str, Any]] = []

    async def get_me(self) -> Any:
        return SimpleNamespace(id=999999, username="wxbridge_test_bot")

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> Any:
        self._msg_seq += 1
        rec = {"id": self._msg_seq, "chat_id": int(chat_id), "text": text, **kwargs}
        self.sent_messages.append(rec)
        return SimpleNamespace(id=self._msg_seq)


def _make_wechat() -> WeChatdClient:
    return WeChatdClient(
        base_url="http://wechatd",
        token="tok",
        transport=httpx.MockTransport(lambda _: httpx.Response(404)),
    )


def _extract_webview_buttons(markup: Any) -> list[tuple[str, str]]:
    assert isinstance(markup, types.ReplyKeyboardMarkup)
    out: list[tuple[str, str]] = []
    for row in markup.rows:
        for btn in row.buttons:
            url = getattr(getattr(btn, "type", None), "url", None) or getattr(btn, "url", "")
            out.append((str(btn.text), str(url)))
    return out


async def test_menu_command_shows_and_hides_persistent_miniapp_reply_keyboard(tmp_path: Path) -> None:
    store = Store(tmp_path / "bridge.db")
    store.owner = 42
    bot = _FakeBot()
    wechat = _make_wechat()
    core = BridgeCore(_make_config(tmp_path, web_app_url="https://app.example.com/wx/"), store, wechat, bot, user=None)

    try:
        # /menu in private chat sends persistent single-row ReplyKeyboardMarkup with direct HTTPS URLs (no expiring sig)
        reply = await core.commands.handle_command(text="/menu", chat_id=42, sender_id=42, is_private=True)
        assert reply is not None
        assert len(bot.sent_messages) == 1
        markup = bot.sent_messages[0].get("buttons")
        assert isinstance(markup, types.ReplyKeyboardMarkup)
        assert markup.resize is True
        assert markup.persistent is True
        assert len(markup.rows) == 1
        btns = _extract_webview_buttons(markup)
        assert [label for label, _ in btns] == ["📸 朋友圈", "📒 通讯录"]
        m_parts = urlsplit(btns[0][1])
        d_parts = urlsplit(btns[1][1])
        assert f"{m_parts.scheme}://{m_parts.netloc}{m_parts.path}" == "https://app.example.com/wx/moments/feed"
        assert f"{d_parts.scheme}://{d_parts.netloc}{d_parts.path}" == "https://app.example.com/wx/directory/main"
        # Permanent HMAC signatures (no expiring `<exp>.` prefix) so SimpleWebView works without initData forever
        m_sig = parse_qs(m_parts.query).get("sig", [""])[0]
        d_sig = parse_qs(d_parts.query).get("sig", [""])[0]
        assert m_sig and "." not in m_sig
        assert d_sig and "." not in d_sig
        # Must be serializable TL markup accepted by Telethon
        assert len(bytes(markup)) > 0

        # /menu off sends ReplyKeyboardHide
        reply_off = await core.commands.handle_command(text="/menu off", chat_id=42, sender_id=42, is_private=True)
        assert reply_off is not None
        hide_markup = bot.sent_messages[-1].get("buttons")
        assert isinstance(hide_markup, types.ReplyKeyboardHide)
        assert len(bytes(hide_markup)) > 0

        # /menu in group chat is rejected (Telegram forbids WebView reply keyboards in groups)
        before = len(bot.sent_messages)
        reply_grp = await core.commands.handle_command(text="/menu", chat_id=-10012345, sender_id=42, is_private=False)
        assert reply_grp is not None and "私聊" in reply_grp
        assert len(bot.sent_messages) == before + 1
        assert bot.sent_messages[-1].get("buttons") is None
    finally:
        await core.stop()
        await wechat.close()
        store.close()


async def test_menu_requires_https_web_app_url(tmp_path: Path) -> None:
    for url, expect_hint in (
        ("", "web_app_url"),
        ("http://127.0.0.1:8780", "HTTPS"),
    ):
        store = Store(tmp_path / f"db_{abs(hash(url))}.db")
        store.owner = 42
        bot = _FakeBot()
        wechat = _make_wechat()
        core = BridgeCore(_make_config(tmp_path, web_app_url=url), store, wechat, bot, user=None)
        try:
            assert core.reader.miniapp_keyboard_urls() is None
            reply = await core.commands.handle_command(text="/menu", chat_id=42, sender_id=42, is_private=True)
            assert reply is not None and expect_hint in reply
            assert bot.sent_messages[-1].get("buttons") is None
        finally:
            await core.stop()
            await wechat.close()
            store.close()


async def test_start_attaches_miniapp_reply_keyboard_with_and_without_onboarding(tmp_path: Path) -> None:
    # Case 1: Already logged in -> /start attaches ReplyKeyboardMarkup directly on the /start reply (1 message)
    store1 = Store(tmp_path / "start_ready.db")
    store1.owner = 42
    store1.set("self_wxid", "wxid_self")
    bot1 = _FakeBot()
    wechat1 = _make_wechat()
    core1 = BridgeCore(
        _make_config(tmp_path, web_app_url="https://app.example.com"),
        store1,
        wechat1,
        bot1,
        user=SimpleNamespace(is_connected=lambda: True),
        user_authorized=True,
    )
    try:
        await core1.commands.handle_command(text="/start", chat_id=42, sender_id=42, is_private=True)
        assert len(bot1.sent_messages) == 1
        btns = _extract_webview_buttons(bot1.sent_messages[0].get("buttons"))
        assert [label for label, _ in btns] == ["📸 朋友圈", "📒 通讯录"]
        assert btns[0][1].startswith("https://app.example.com/moments/feed?sig=")
        assert btns[1][1].startswith("https://app.example.com/directory/main?sig=")
    finally:
        await core1.stop()
        await wechat1.close()
        store1.close()

    # Case 2: Not yet logged in -> /start keeps inline onboarding buttons AND sends companion ReplyKeyboardMarkup
    store2 = Store(tmp_path / "start_onboard.db")
    store2.owner = 42
    bot2 = _FakeBot()
    wechat2 = _make_wechat()
    core2 = BridgeCore(
        _make_config(tmp_path, web_app_url="https://app.example.com"),
        store2,
        wechat2,
        bot2,
        user=None,
        user_authorized=False,
    )
    try:
        await core2.commands.handle_command(text="/start", chat_id=42, sender_id=42, is_private=True)
        assert len(bot2.sent_messages) == 2
        assert isinstance(bot2.sent_messages[0].get("buttons"), list)
        btns = _extract_webview_buttons(bot2.sent_messages[1].get("buttons"))
        assert [label for label, _ in btns] == ["📸 朋友圈", "📒 通讯录"]
        assert btns[0][1].startswith("https://app.example.com/moments/feed?sig=")
        assert btns[1][1].startswith("https://app.example.com/directory/main?sig=")
    finally:
        await core2.stop()
        await wechat2.close()
        store2.close()


async def test_keyboard_urls_authorize_in_simple_webview_without_init_data(tmp_path: Path) -> None:
    """ReplyKeyboard SimpleWebView NEVER sends Telegram initData; keyboard URLs must authorize via permanent sig."""
    store = Store(tmp_path / "auth.db")
    store.owner = 42
    bot = _FakeBot()
    wechat = _make_wechat()
    cfg = _make_config(tmp_path, web_app_url="https://app.example.com")
    core = BridgeCore(cfg, store, wechat, bot, user=None)
    try:
        urls = core.reader.miniapp_keyboard_urls()
        assert urls is not None
        m_sig = parse_qs(urlsplit(urls[0]).query).get("sig", [""])[0]
        d_sig = parse_qs(urlsplit(urls[1]).query).get("sig", [""])[0]

        assert core.reader.moments is not None
        assert core.reader.directory is not None
        # Empty initData (actual Telegram SimpleWebView runtime behavior) must authorize cleanly
        assert core.reader.moments.authorize("feed", init_data="", sig=m_sig) == ""
        assert core.reader.directory._authorize("main", init_data="", sig=d_sig) == ""
        # Tampered sig with empty initData must still be rejected
        assert core.reader.moments.authorize("feed", init_data="", sig="0" * 24) != ""
        assert core.reader.directory._authorize("main", init_data="", sig="0" * 24) != ""
        # When initData IS present, stranger is still rejected while owner is accepted
        owner_init = _make_signed_init_data(cfg.tg_bot_token, 42)
        stranger_init = _make_signed_init_data(cfg.tg_bot_token, 999)
        assert core.reader.moments.authorize("feed", init_data=owner_init, sig=m_sig) == ""
        assert core.reader.moments.authorize("feed", init_data=stranger_init, sig=m_sig) != ""
        assert core.reader.directory._authorize("main", init_data=owner_init, sig=d_sig) == ""
        assert core.reader.directory._authorize("main", init_data=stranger_init, sig=d_sig) != ""
    finally:
        await core.stop()
        await wechat.close()
        store.close()


def test_webview_keyboard_button_falls_back_to_legacy_telethon_schema() -> None:
    from tg_bridge.commands import _build_simple_webview_button

    class _LegacySimpleWebView:
        def __init__(self, *, text: str, url: str) -> None:
            self.text = text
            self.url = url

    legacy_types = SimpleNamespace(KeyboardButtonSimpleWebView=_LegacySimpleWebView)
    with patch("tg_bridge.commands.types", legacy_types):
        btn = _build_simple_webview_button("📸 朋友圈", "https://app.example.com/moments/feed")
    assert isinstance(btn, _LegacySimpleWebView)
    assert btn.text == "📸 朋友圈"
    assert btn.url == "https://app.example.com/moments/feed"
