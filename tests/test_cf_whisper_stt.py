"""Tests for Cloudflare Workers AI (@cf/openai/whisper-large-v3-turbo) voice-to-text."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import httpx
import pytest


async def test_cloudflare_whisper_client_request_response_retries_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    from tg_bridge.whisper import (
        CF_WHISPER_MODEL,
        CloudflareWhisperClient,
        WhisperError,
        prepare_audio_for_whisper,
    )

    assert CF_WHISPER_MODEL == "@cf/openai/whisper-large-v3-turbo"

    # 1. prepare_audio_for_whisper passes through OGG/WAV/MP3 directly, converts SILK via silk_to_opus
    ogg_payload = b"OggS" + b"\x00" * 64
    assert await prepare_audio_for_whisper(ogg_payload) == ogg_payload
    wav_payload = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 32
    assert await prepare_audio_for_whisper(wav_payload) == wav_payload
    mp3_payload = b"ID3\x03\x00" + b"\x00" * 32
    assert await prepare_audio_for_whisper(mp3_payload) == mp3_payload

    with pytest.raises(WhisperError) as empty_exc:
        await prepare_audio_for_whisper(b"")
    assert empty_exc.value.code == "empty_audio"

    silk_calls: list[bytes] = []

    async def _fake_silk_to_opus(raw: bytes, **_kw: Any) -> tuple[bytes, float]:
        silk_calls.append(raw)
        return (b"OggS-converted-from-silk", 3.5)

    monkeypatch.setattr("tg_bridge.whisper.silk_to_opus", _fake_silk_to_opus)
    silk_bytes = b"\x02#!SILK_V3\x01\x02\x03\x04"
    converted = await prepare_audio_for_whisper(silk_bytes)
    assert converted == b"OggS-converted-from-silk"
    assert silk_calls == [silk_bytes]

    # 2. Unconfigured client fails fast with `not_configured`
    unconf = CloudflareWhisperClient(account_id="", api_token="")
    assert unconf.is_configured is False
    with pytest.raises(WhisperError) as unconf_exc:
        await unconf.transcribe_audio(ogg_payload)
    assert unconf_exc.value.code == "not_configured"

    # 3. Successful call verifies exact URL, Bearer auth, Base64 JSON body, optional fields
    captured: list[dict[str, Any]] = []
    responses: list[httpx.Response] = [
        httpx.Response(
            200,
            json={
                "success": True,
                "errors": [],
                "messages": [],
                "result": {
                    "text": "  你好，明天上午十点开会。 ",
                    "word_count": 2,
                    "segments": [{"id": 0, "start": 0.0, "end": 2.1, "text": " 你好，明天上午十点开会。"}],
                    "vtt": "WEBVTT\n\n00:00.000 --> 00:02.100\n你好，明天上午十点开会。",
                },
            },
        )
    ]

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            {
                "method": request.method,
                "url": str(request.url),
                "auth": request.headers.get("authorization"),
                "content_type": request.headers.get("content-type"),
                "body": json.loads(request.content.decode("utf-8")),
            }
        )
        return responses.pop(0)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http:
        client = CloudflareWhisperClient(
            account_id="acc_12345",
            api_token="tok_secret_99",
            language="zh",
            initial_prompt="普通话对话",
            http_client=http,
            retry_backoff_sec=0.0,
        )
        assert client.is_configured is True
        text = await client.transcribe_audio(ogg_payload)
        assert text == "你好，明天上午十点开会。"
        assert len(captured) == 1
        assert captured[0]["method"] == "POST"
        assert (
            captured[0]["url"]
            == "https://api.cloudflare.com/client/v4/accounts/acc_12345/ai/run/@cf/openai/whisper-large-v3-turbo"
        )
        assert captured[0]["auth"] == "Bearer tok_secret_99"
        assert captured[0]["body"] == {
            "audio": base64.b64encode(ogg_payload).decode("ascii"),
            "task": "transcribe",
            "language": "zh",
            "initial_prompt": "普通话对话",
        }

        # 4. Transient CF 3030 error retries once and succeeds
        responses.extend(
            [
                httpx.Response(
                    500,
                    json={"success": False, "errors": [{"code": 3030, "message": "Internal GPU timeout"}], "result": None},
                ),
                httpx.Response(
                    200,
                    json={"success": True, "errors": [], "messages": [], "result": {"text": "重试后转写成功"}},
                ),
            ]
        )
        text_retry = await client.transcribe_audio(ogg_payload)
        assert text_retry == "重试后转写成功"
        assert len(captured) == 3

        # 5. HTTP 401 auth failure raises `auth_failed` immediately WITHOUT retrying
        responses.append(
            httpx.Response(
                401,
                json={"success": False, "errors": [{"code": 10000, "message": "Authentication error"}]},
            )
        )
        with pytest.raises(WhisperError) as auth_exc:
            await client.transcribe_audio(ogg_payload)
        assert auth_exc.value.code == "auth_failed"
        assert len(captured) == 4

        # 6. HTTP 429 rate limit exhausts retries -> `rate_limited`
        responses.extend(
            [
                httpx.Response(429, json={"success": False, "errors": [{"code": 429, "message": "Too many requests"}]}),
                httpx.Response(429, json={"success": False, "errors": [{"code": 429, "message": "Too many requests"}]}),
            ]
        )
        with pytest.raises(WhisperError) as rl_exc:
            await client.transcribe_audio(ogg_payload)
        assert rl_exc.value.code == "rate_limited"
        assert len(captured) == 6

        # 7. Empty speech result returns empty string cleanly
        responses.append(httpx.Response(200, json={"success": True, "errors": [], "result": {"text": "   "}}))
        assert await client.transcribe_audio(ogg_payload) == ""


def test_config_loads_cloudflare_whisper_env_and_toml(tmp_path: Path) -> None:
    from tg_bridge.config import load_config

    toml_file = tmp_path / "config.toml"
    toml_file.write_text(
        """
[bridge]
voice_stt_auto = "direct"
voice_stt_language = "zh"
voice_stt_prompt = "微信语音"

[cloudflare]
account_id = "toml_acc"
api_token = "toml_tok"
""",
        encoding="utf-8",
    )

    cfg_toml = load_config(
        env={"TG_API_ID": "123", "TG_API_HASH": "hash", "TG_BOT_TOKEN": "1:tok"},
        dotenv_path=None,
        toml_path=toml_file,
    )
    assert cfg_toml.cf_account_id == "toml_acc"
    assert cfg_toml.cf_api_token == "toml_tok"
    assert cfg_toml.voice_stt_auto == "direct"
    assert cfg_toml.voice_stt_language == "zh"
    assert cfg_toml.voice_stt_prompt == "微信语音"

    # Environment variables override TOML
    cfg_env = load_config(
        env={
            "TG_API_ID": "123",
            "TG_API_HASH": "hash",
            "TG_BOT_TOKEN": "1:tok",
            "CF_ACCOUNT_ID": "env_acc",
            "CF_API_TOKEN": "env_tok",
            "VOICE_STT_LANGUAGE": "en",
            "VOICE_STT_PROMPT": "custom",
        },
        dotenv_path=None,
        toml_path=toml_file,
    )
    assert cfg_env.cf_account_id == "env_acc"
    assert cfg_env.cf_api_token == "env_tok"
    assert cfg_env.voice_stt_language == "en"
    assert cfg_env.voice_stt_prompt == "custom"


async def test_bridge_core_cf_whisper_manual_auto_overflow_cache_and_unconfigured(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tg_bridge.client import WeChatdClient
    from tg_bridge.config import BridgeConfig
    from tg_bridge.core import VOICE_STT_CALLBACK_PREFIX, BridgeCore
    from tg_bridge.store import Store

    # Stub FakeBot & silk_to_opus locally so this test is self-contained
    class _FakeMsg:
        def __init__(self, msg_id: int, text: str = "") -> None:
            self.id = msg_id
            self.message = text

    class _FakeBot:
        def __init__(self) -> None:
            self._next = 100
            self.sent_messages: list[dict[str, Any]] = []
            self.sent_files: list[dict[str, Any]] = []
            self.edited_messages: list[dict[str, Any]] = []

        async def send_message(self, chat_id: int, text: str, **kw: Any) -> _FakeMsg:
            self._next += 1
            self.sent_messages.append({"id": self._next, "chat_id": chat_id, "text": text, **kw})
            return _FakeMsg(self._next, text)

        async def send_file(self, chat_id: int, file: Any, **kw: Any) -> _FakeMsg:
            self._next += 1
            self.sent_files.append({"id": self._next, "chat_id": chat_id, "caption": kw.get("caption"), **kw})
            return _FakeMsg(self._next, str(kw.get("caption") or ""))

        async def edit_message(self, chat_id: int, msg_id: int, text: str, **kw: Any) -> _FakeMsg:
            self.edited_messages.append({"chat_id": chat_id, "msg_id": msg_id, "text": text, **kw})
            return _FakeMsg(msg_id, text)

    media_downloads: list[str] = []

    def _wechat_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/contacts":
            return httpx.Response(
                200,
                json={
                    "contacts": [
                        {"wxid": "wxid_alice", "nickname": "Alice", "is_group": False, "is_muted": False},
                        {"wxid": "1001@chatroom", "nickname": "项目群", "is_group": True, "is_muted": False},
                        {"wxid": "2002@chatroom", "nickname": "免打扰群", "is_group": True, "is_muted": True},
                    ]
                },
            )
        if req.url.path.startswith("/v1/media/"):
            media_downloads.append(req.url.path)
            return httpx.Response(
                200,
                content=b"\x02#!SILK_V3fake-silk-audio",
                headers={"content-type": "audio/silk"},
            )
        return httpx.Response(404, json={"ok": False, "error": "not_found"})

    cf_requests: list[dict[str, Any]] = []
    cf_queue: list[httpx.Response] = []

    def _cf_handler(req: httpx.Request) -> httpx.Response:
        cf_requests.append({"url": str(req.url), "body": json.loads(req.content.decode("utf-8"))})
        if cf_queue:
            return cf_queue.pop(0)
        return httpx.Response(200, json={"success": True, "errors": [], "result": {"text": "默认转写文本"}})

    async def _fake_silk_to_opus(raw: bytes, **_kw: Any) -> tuple[bytes, float]:
        return (b"OggS-fake-opus-voice-bytes", 4.0)

    monkeypatch.setattr("tg_bridge.core.silk_to_opus", _fake_silk_to_opus)
    monkeypatch.setattr("tg_bridge.whisper.silk_to_opus", _fake_silk_to_opus)

    store = Store(tmp_path / "bridge.db")
    store.owner = 999
    store.link("wxid_alice", -1001, "Alice")
    store.link("1001@chatroom", -1002, "👥 项目群")
    store.link("2002@chatroom", -1003, "👥 免打扰群")

    cf_http = httpx.AsyncClient(transport=httpx.MockTransport(_cf_handler))
    wx_client = WeChatdClient(
        base_url="http://wechatd.local",
        token="tok",
        transport=httpx.MockTransport(_wechat_handler),
    )
    assert not hasattr(wx_client, "transcribe_voice")

    bot = _FakeBot()
    cfg = BridgeConfig(
        tg_api_id=1,
        tg_api_hash="h",
        tg_bot_token="1:t",
        data_dir=tmp_path,
        voice_stt_button=True,
        voice_stt_auto="off",
        cf_account_id="",
        cf_api_token="",
    )
    core = BridgeCore(cfg, store, wx_client, bot=bot, link_http_client=cf_http)

    # 1. Unconfigured CF -> NO button attached on incoming voice, and stale button click gives helpful toast
    await core.handle_event(
        {
            "id": 1,
            "type": "message.created",
            "data": {
                "thread_id": "wxid_alice",
                "msg_uid": "wxid_alice:1",
                "svr_id": "s1",
                "is_group": False,
                "is_sender": False,
                "sender_name": "Alice",
                "msg_type": "voice",
                "media": {"duration_sec": 4.0},
            },
        }
    )
    assert bot.sent_files[-1].get("buttons") is None
    stale = await core.handle_voice_stt_callback(
        f"{VOICE_STT_CALLBACK_PREFIX}run",
        sender_id=999,
        chat_id=-1001,
        msg_id=bot.sent_files[-1]["id"],
    )
    assert stale["status"] == "not_configured"
    assert "CF_ACCOUNT_ID" in stale["toast"]

    # 2. Configure CF + manual button mode (`voice_stt_auto="off"`)
    cfg.cf_account_id = "acc_live"
    cfg.cf_api_token = "tok_live"
    cf_queue.append(httpx.Response(200, json={"success": True, "errors": [], "result": {"text": "群里语音转写完成"}}))

    await core.handle_event(
        {
            "id": 2,
            "type": "message.created",
            "data": {
                "thread_id": "1001@chatroom",
                "msg_uid": "1001@chatroom:2",
                "svr_id": "s2",
                "is_group": True,
                "is_sender": False,
                "sender_name": "Bob",
                "msg_type": "voice",
                "media": {"duration_sec": 4.0},
            },
        }
    )
    def _btn_cb(btn: Any) -> str:
        raw = getattr(btn, "data", None) or getattr(getattr(btn, "button", None), "data", None) or btn.type.data
        return raw.decode("utf-8")

    f_grp = bot.sent_files[-1]
    assert _btn_cb(f_grp["buttons"][0][0]) == f"{VOICE_STT_CALLBACK_PREFIX}run"

    # Non-owner forbidden
    forb = await core.handle_voice_stt_callback(
        f"{VOICE_STT_CALLBACK_PREFIX}run",
        sender_id=12345,
        chat_id=-1002,
        msg_id=f_grp["id"],
    )
    assert forb["status"] == "forbidden"

    # Owner click downloads audio, calls CF Whisper, edits caption preserving bold sender header
    ok = await core.handle_voice_stt_callback(
        f"{VOICE_STT_CALLBACK_PREFIX}run",
        sender_id=999,
        chat_id=-1002,
        msg_id=f_grp["id"],
    )
    assert ok["status"] == "done"
    assert ok["text"] == "群里语音转写完成"
    assert bot.edited_messages[-1]["text"] == "<b>Bob</b>\n<blockquote>📝 群里语音转写完成</blockquote>"
    assert bot.edited_messages[-1]["buttons"] is None
    assert len(cf_requests) == 1
    assert cf_requests[0]["url"].endswith("/accounts/acc_live/ai/run/@cf/openai/whisper-large-v3-turbo")
    assert base64.b64decode(cf_requests[0]["body"]["audio"]) == b"OggS-fake-opus-voice-bytes"

    # 3. Auto-STT mode (`non_muted`): direct chat auto-transcribes WITHOUT extra media download!
    cfg.voice_stt_auto = "non_muted"
    downloads_before = len(media_downloads)
    cf_before = len(cf_requests)
    cf_queue.append(httpx.Response(200, json={"success": True, "errors": [], "result": {"text": "自动转写直连成功"}}))

    await core.handle_event(
        {
            "id": 3,
            "type": "message.created",
            "data": {
                "thread_id": "wxid_alice",
                "msg_uid": "wxid_alice:3",
                "svr_id": "s3",
                "is_group": False,
                "is_sender": False,
                "sender_name": "Alice",
                "msg_type": "voice",
                "media": {"duration_sec": 4.0},
            },
        }
    )
    assert _btn_cb(bot.sent_files[-1]["buttons"][0][0]) == f"{VOICE_STT_CALLBACK_PREFIX}busy"
    await core.wait_background_tasks(timeout=5.0)
    # Only ONE media download (for delivery), reused directly for Whisper!
    assert len(media_downloads) == downloads_before + 1
    assert len(cf_requests) == cf_before + 1
    assert bot.edited_messages[-1]["text"] == "<blockquote>📝 自动转写直连成功</blockquote>"
    assert bot.edited_messages[-1]["buttons"] is None

    # 4. Muted group under `non_muted` keeps manual `[📝 转文字]` button
    await core.refresh_contacts()
    cf_before_muted = len(cf_requests)
    await core.handle_event(
        {
            "id": 4,
            "type": "message.created",
            "data": {
                "thread_id": "2002@chatroom",
                "msg_uid": "2002@chatroom:4",
                "svr_id": "s4",
                "is_group": True,
                "is_sender": False,
                "sender_name": "Carol",
                "msg_type": "voice",
                "media": {"duration_sec": 4.0},
            },
        }
    )
    await core.wait_background_tasks(timeout=5.0)
    assert len(cf_requests) == cf_before_muted
    assert _btn_cb(bot.sent_files[-1]["buttons"][0][0]) == f"{VOICE_STT_CALLBACK_PREFIX}run"

    # 5. Overflow (>1024 UTF-16 units) clears button and sends silent reply
    long_text = "这是一段很长的云端语音转文字测试内容。" * 80
    cf_queue.append(httpx.Response(200, json={"success": True, "errors": [], "result": {"text": long_text}}))
    ov = await core.handle_voice_stt_callback(
        f"{VOICE_STT_CALLBACK_PREFIX}run",
        sender_id=999,
        chat_id=-1003,
        msg_id=bot.sent_files[-1]["id"],
    )
    assert ov["status"] == "done"
    assert bot.edited_messages[-1]["buttons"] is None
    assert bot.sent_messages[-1]["silent"] is True
    assert bot.sent_messages[-1]["reply_to"] == bot.sent_files[-1]["id"]
    assert "这是一段很长的云端语音转文字测试内容。" in bot.sent_messages[-1]["text"]

    # 6. Cache hit on repeat call for same message makes zero additional CF requests
    cf_before_cache = len(cf_requests)
    cached = await core.handle_voice_stt_callback(
        f"{VOICE_STT_CALLBACK_PREFIX}run",
        sender_id=999,
        chat_id=-1003,
        msg_id=bot.sent_files[-1]["id"],
    )
    assert cached["status"] == "done"
    assert len(cf_requests) == cf_before_cache

    await core.stop()
    await wx_client.close()
    await cf_http.aclose()
    store.close()
