from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from tg_bridge.config import BridgeConfig, load_config
from tg_bridge.core import BridgeCore
from tg_bridge.store import Store


def test_compose_yaml_relaxes_api_id_and_api_hash_while_requiring_bot_token() -> None:
    compose_text = (Path(__file__).resolve().parents[1] / "compose.yaml").read_text(encoding="utf-8")
    assert "TG_API_ID: ${TG_API_ID:-}" in compose_text
    assert "TG_API_HASH: ${TG_API_HASH:-}" in compose_text
    assert "TG_BOT_TOKEN: ${TG_BOT_TOKEN:?TG_BOT_TOKEN is required}" in compose_text


def test_load_config_auto_detects_bot_only_and_mtproto_and_rejects_partial_credentials(tmp_path: Path) -> None:
    repo = Path(__file__).resolve().parents[1]
    example_toml = repo / "config.example.toml"

    # 1. Pure Bot-only (compose.yaml passes empty strings for unset TG_API_ID / TG_API_HASH)
    cfg_bot = load_config(
        env={"TG_API_ID": "", "TG_API_HASH": "", "TG_BOT_TOKEN": "123456:ABCDEF"},
        dotenv_path=None,
        toml_path=example_toml,
    )
    assert cfg_bot.bot_only is True
    assert cfg_bot.tg_transport == "bot_api"
    assert cfg_bot.tg_api_id == 0
    assert cfg_bot.tg_api_hash == ""
    assert cfg_bot.bridge_mode == "topics"
    assert cfg_bot.bot_api_base_url == "https://api.telegram.org"
    assert cfg_bot.bot_api_max_upload_mb == 50

    # 2. Full MTProto credentials with config.example.toml (`mode = "auto"` -> `"groups"`)
    cfg_mtp = load_config(
        env={"TG_API_ID": "12345", "TG_API_HASH": "abcdef012345", "TG_BOT_TOKEN": "123456:ABCDEF"},
        dotenv_path=None,
        toml_path=example_toml,
    )
    assert cfg_mtp.bot_only is False
    assert cfg_mtp.tg_transport == "mtproto"
    assert cfg_mtp.tg_api_id == 12345
    assert cfg_mtp.bridge_mode == "groups"

    # 3. Partial credentials under auto mode must fail closed instead of silently dropping user client
    with pytest.raises(ValueError, match="TG_API_ID.*TG_API_HASH"):
        load_config(
            env={"TG_API_ID": "12345", "TG_API_HASH": "", "TG_BOT_TOKEN": "123456:ABCDEF"},
            dotenv_path=None,
            toml_path=example_toml,
        )
    with pytest.raises(ValueError, match="TG_API_ID.*TG_API_HASH"):
        load_config(
            env={"TG_API_ID": "", "TG_API_HASH": "abcdef", "TG_BOT_TOKEN": "123456:ABCDEF"},
            dotenv_path=None,
            toml_path=example_toml,
        )
    with pytest.raises(ValueError, match="TG_BOT_TOKEN"):
        load_config(
            env={"TG_API_ID": "", "TG_API_HASH": "", "TG_BOT_TOKEN": ""},
            dotenv_path=None,
            toml_path=example_toml,
        )

    # 4. Explicit [telegram] TOML overrides: forced bot_api, custom Local Bot API URL, 2000 MB cap
    custom_toml = tmp_path / "custom.toml"
    custom_toml.write_text(
        '[telegram]\ntransport = "bot_api"\nbot_api_base_url = "http://127.0.0.1:8081/"\nbot_api_max_upload_mb = 2000\n',
        encoding="utf-8",
    )
    cfg_forced = load_config(
        env={"TG_API_ID": "12345", "TG_API_HASH": "abcdef", "TG_BOT_TOKEN": "123456:ABCDEF"},
        dotenv_path=None,
        toml_path=custom_toml,
    )
    assert cfg_forced.bot_only is True
    assert cfg_forced.bot_api_base_url == "http://127.0.0.1:8081"
    assert cfg_forced.bot_api_max_upload_mb == 2000

    # Invalid transport / URL / upload cap
    bad_url_toml = tmp_path / "bad_url.toml"
    bad_url_toml.write_text('[telegram]\nbot_api_base_url = "ftp://example.com"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="bot_api_base_url"):
        load_config(env={"TG_BOT_TOKEN": "1:A"}, dotenv_path=None, toml_path=bad_url_toml)

    bad_cap_toml = tmp_path / "bad_cap.toml"
    bad_cap_toml.write_text("[telegram]\nbot_api_max_upload_mb = 2500\n", encoding="utf-8")
    with pytest.raises(ValueError, match="bot_api_max_upload_mb"):
        load_config(env={"TG_BOT_TOKEN": "1:A"}, dotenv_path=None, toml_path=bad_cap_toml)


def test_bot_only_startup_persists_topics_mode_across_mtproto_upgrade_and_wires_sticker_api_url(
    tmp_path: Path,
) -> None:
    repo = Path(__file__).resolve().parents[1]
    example_toml = repo / "config.example.toml"
    db_path = tmp_path / "upgrade.db"

    # Phase 1: User deploys with only TG_BOT_TOKEN
    cfg1 = load_config(
        env={"TG_BOT_TOKEN": "123456:ABCDEF"},
        dotenv_path=None,
        toml_path=example_toml,
    )
    cfg1.data_dir = tmp_path
    cfg1.db_path = db_path
    cfg1.bot_api_base_url = "http://127.0.0.1:8081"

    store1 = Store(db_path)
    try:
        assert store1.get("mode") is None
        core1 = BridgeCore(cfg1, store1, wechat=SimpleNamespace(), bot=SimpleNamespace())  # type: ignore[arg-type]
        assert core1.mode == "topics"
        assert store1.get("mode") == "topics"
        assert core1.sticker_packs._base_url == "http://127.0.0.1:8081"
    finally:
        store1.close()

    # Phase 2: User later adds TG_API_ID + TG_API_HASH to .env and restarts on the same bridge.db
    cfg2 = load_config(
        env={"TG_API_ID": "99999", "TG_API_HASH": "hash999", "TG_BOT_TOKEN": "123456:ABCDEF"},
        dotenv_path=None,
        toml_path=example_toml,
    )
    assert cfg2.bot_only is False
    assert cfg2.bridge_mode == "groups"
    cfg2.data_dir = tmp_path
    cfg2.db_path = db_path

    store2 = Store(db_path)
    try:
        core2 = BridgeCore(cfg2, store2, wechat=SimpleNamespace(), bot=SimpleNamespace())  # type: ignore[arg-type]
        assert core2.mode == "topics", "Upgrading from bot_only to MTProto must preserve persisted topics mode"
    finally:
        store2.close()

    # Phase 3: An existing DB explicitly set to "groups" before bot_only is not overwritten
    legacy_db = tmp_path / "legacy_groups.db"
    store3 = Store(legacy_db)
    try:
        store3.set_mode("groups")
        cfg3 = BridgeConfig(
            tg_api_id=0,
            tg_api_hash="",
            tg_bot_token="1:A",
            tg_transport="bot_api",
            bridge_mode="topics",
            data_dir=tmp_path,
            db_path=legacy_db,
        )
        core3 = BridgeCore(cfg3, store3, wechat=SimpleNamespace(), bot=SimpleNamespace())  # type: ignore[arg-type]
        assert core3.mode == "groups"
    finally:
        store3.close()


@pytest.mark.asyncio
async def test_serialize_reply_markup_handles_inline_url_miniapp_webview_and_edit_clear() -> None:
    from telethon import Button
    from telethon.tl import types

    from tg_bridge.bot_api import serialize_reply_markup
    from tg_bridge.commands import build_miniapp_reply_keyboard

    inline_markup = serialize_reply_markup(
        [[Button.inline("🧧 领取", "wxpay:claim:1"), Button.url("↗️ 打开", "https://t.me/c/123/45")]]
    )
    assert inline_markup == {
        "inline_keyboard": [
            [
                {"text": "🧧 领取", "callback_data": "wxpay:claim:1"},
                {"text": "↗️ 打开", "url": "https://t.me/c/123/45"},
            ]
        ]
    }

    miniapp_kb = build_miniapp_reply_keyboard("https://wx.example.com/moments", "https://wx.example.com/contacts")
    assert serialize_reply_markup(miniapp_kb) == {
        "keyboard": [
            [
                {"text": "📸 朋友圈", "web_app": {"url": "https://wx.example.com/moments"}},
                {"text": "📒 通讯录", "web_app": {"url": "https://wx.example.com/contacts"}},
            ]
        ],
        "resize_keyboard": True,
        "is_persistent": True,
    }

    assert serialize_reply_markup(types.ReplyKeyboardHide()) == {"remove_keyboard": True}
    assert serialize_reply_markup(None, is_edit=False) is None
    assert serialize_reply_markup(None, is_edit=True) == {"inline_keyboard": []}


@pytest.mark.asyncio
async def test_http_bot_client_topic_reply_to_disambiguation_and_forum_management(tmp_path: Path) -> None:
    import json

    import httpx
    from telethon.tl import types

    from tg_bridge.bot_api import HttpBotClient
    from tg_bridge.commands import GROUP_BOT_COMMANDS, PRIVATE_BOT_COMMANDS

    calls: list[tuple[str, dict[str, object], bytes]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        raw_body = await request.aread()
        method = request.url.path.rsplit("/", 1)[-1]
        ctype = request.headers.get("content-type", "")
        parsed: dict[str, object] = {}
        if "application/json" in ctype and raw_body:
            parsed = json.loads(raw_body.decode("utf-8"))
        calls.append((method, parsed, raw_body))

        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"id": 9001, "is_bot": True, "username": "wx_bot", "first_name": "WX"}})
        if method == "deleteWebhook":
            return httpx.Response(200, json={"ok": True, "result": True})
        if method == "createForumTopic":
            return httpx.Response(200, json={"ok": True, "result": {"message_thread_id": 42, "name": parsed.get("name", "T"), "icon_color": 9367192}})
        if method in ("closeForumTopic", "editForumTopic", "setChatTitle", "setChatPhoto", "setMyCommands"):
            return httpx.Response(200, json={"ok": True, "result": True})
        if method == "getChat":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": {
                        "id": int(parsed["chat_id"]),
                        "type": "supergroup",
                        "title": "微信主群",
                        "is_forum": True,
                        "invite_link": "https://t.me/+AbCdEf123",
                    },
                },
            )
        if method == "sendMessage":
            mid = 500 + len(calls)
            res_msg: dict[str, object] = {
                "message_id": mid,
                "date": 1700000100,
                "chat": {"id": int(parsed["chat_id"]), "type": "supergroup"},
                "from": {"id": 9001, "is_bot": True, "first_name": "WX"},
                "text": parsed.get("text", ""),
            }
            if "message_thread_id" in parsed:
                res_msg["message_thread_id"] = parsed["message_thread_id"]
                res_msg["is_topic_message"] = True
            return httpx.Response(200, json={"ok": True, "result": res_msg})
        return httpx.Response(404, json={"ok": False, "error_code": 404, "description": f"unknown {method}"})

    store = Store(tmp_path / "bot_client.db")
    client = HttpBotClient(
        bot_token="123456:TOKEN",
        store=store,
        transport=httpx.MockTransport(_handler),
    )
    try:
        assert not callable(client)
        await client.start()
        me = await client.get_me()
        assert me.id == 9001
        assert me.username == "wx_bot"

        # 1. Create forum topic (valid color kept; non-standard color stripped cleanly)
        tid = await client.create_forum_topic(-100200, title="核心研发群", icon_color=0x8EEE98)
        assert tid == 42
        create_call = next(p for m, p, _ in calls if m == "createForumTopic")
        assert create_call["icon_color"] == 0x8EEE98

        calls.clear()
        await client.create_forum_topic(-100200, title="未知色", icon_color=0x123456)
        assert "icon_color" not in calls[0][1]

        store.link_topic("dev@chatroom", -100200, 42, "核心研发群")
        store.link_topic("gen_wxid", -100200, 1, "General")

        # 2. Sending to topic root `reply_to=42` -> message_thread_id=42, NO reply_parameters
        calls.clear()
        sent_root = await client.send_message(-100200, "<b>群消息</b>", reply_to=42, parse_mode="html")
        send_payload = calls[0][1]
        assert send_payload["message_thread_id"] == 42
        assert "reply_parameters" not in send_payload
        assert send_payload["parse_mode"] == "HTML"

        # 3. Sending to General topic `reply_to=1` -> omits both message_thread_id and reply_parameters
        calls.clear()
        await client.send_message(-100200, "General msg", reply_to=1)
        assert "message_thread_id" not in calls[0][1]
        assert "reply_parameters" not in calls[0][1]

        # 4. Quoting message M inside topic 42: works from Store msgmap even after cold cache restart!
        store.map_message(-100200, "bot", sent_root.id, "dev@chatroom", "uid_1", "svr_1")
        client._msg_threads.clear()
        calls.clear()
        await client.send_message(-100200, "引用回复", reply_to=sent_root.id)
        quote_payload = calls[0][1]
        assert quote_payload["message_thread_id"] == 42
        assert quote_payload["reply_parameters"] == {
            "message_id": sent_root.id,
            "allow_sending_without_reply": True,
        }

        # 5. Quoting message in a non-forum chat -> reply_parameters only, no message_thread_id
        calls.clear()
        await client.send_message(-100999, "普通群回复", reply_to=777)
        plain_quote = calls[0][1]
        assert "message_thread_id" not in plain_quote
        assert plain_quote["reply_parameters"] == {"message_id": 777, "allow_sending_without_reply": True}

        # 6. Chat entity, invite link, commands & photo
        ent = await client.get_entity(-100200)
        assert ent.forum is True
        assert ent.title == "微信主群"
        assert await client.export_chat_invite_link(-100200) == "https://t.me/+AbCdEf123"
        await client.set_bot_commands(
            ((types.BotCommandScopeUsers(), PRIVATE_BOT_COMMANDS[:2]), (types.BotCommandScopeChats(), GROUP_BOT_COMMANDS[:2]))
        )
        await client.set_chat_photo(-100200, b"\xff\xd8\xff\xe0jpeg")
        await client.close_forum_topic(-100200, 42)
        await client.edit_forum_topic_title(-100200, 42, "新标题")
        await client.edit_chat_title(-100200, "新群名")
    finally:
        await client.close()
        store.close()


@pytest.mark.asyncio
async def test_http_bot_client_media_album_oversize_edit_fallback_download_and_floodwait(tmp_path: Path) -> None:
    import io
    import json

    import httpx
    from telethon.tl import types

    from tg_bridge.bot_api import (
        BotApiError,
        BotApiFileTooBigError,
        BotApiFloodWaitError,
        HttpBotClient,
    )
    from tg_bridge.tgtransfer import upload_file_fast
    from tg_bridge.utils.tg_helpers import is_topic_deleted_error, is_transient_error

    methods_called: list[str] = []
    last_raw_bodies: dict[str, bytes] = {}
    last_json_bodies: dict[str, dict[str, object]] = {}

    local_dl_file = tmp_path / "local_bot_api_video.mp4"
    local_dl_file.write_bytes(b"LOCAL_MP4_STREAM_PAYLOAD")

    async def _handler(request: httpx.Request) -> httpx.Response:
        raw = await request.aread()
        path = request.url.path
        if "/file/bot" in path:
            if path.endswith("thumb.webp"):
                return httpx.Response(200, content=b"WEBP_THUMB_BYTES")
            return httpx.Response(200, content=b"REMOTE_FILE_BYTES")

        method = path.rsplit("/", 1)[-1]
        methods_called.append(method)
        last_raw_bodies[method] = raw
        if "application/json" in request.headers.get("content-type", "") and raw:
            last_json_bodies[method] = json.loads(raw.decode("utf-8"))

        if method == "sendPhoto":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": {
                        "message_id": 101,
                        "date": 1700000200,
                        "chat": {"id": -100200, "type": "supergroup"},
                        "photo": [
                            {"file_id": "fid_s", "file_unique_id": "uq_small", "width": 90, "height": 90},
                            {"file_id": "fid_l", "file_unique_id": "uq_large_photo", "width": 800, "height": 600},
                        ],
                    },
                },
            )
        if method == "sendVoice":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": {
                        "message_id": 102,
                        "date": 1700000201,
                        "chat": {"id": -100200, "type": "supergroup"},
                        "voice": {"file_id": "fid_v", "file_unique_id": "uq_voice", "duration": 6},
                    },
                },
            )
        if method == "sendVenue":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": {
                        "message_id": 103,
                        "date": 1700000202,
                        "chat": {"id": -100200, "type": "supergroup"},
                        "location": {"latitude": 31.2304, "longitude": 121.4737},
                        "venue": {"location": {"latitude": 31.2304, "longitude": 121.4737}, "title": "外滩", "address": "中山东一路"},
                    },
                },
            )
        if method == "sendLocation":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": {
                        "message_id": 104,
                        "date": 1700000203,
                        "chat": {"id": -100200, "type": "supergroup"},
                        "location": {"latitude": 39.9042, "longitude": 116.4074},
                    },
                },
            )
        if method == "sendMediaGroup":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {"message_id": 201, "date": 1700000210, "chat": {"id": -100200, "type": "supergroup"}, "photo": [{"file_id": "a1", "file_unique_id": "uqa1", "width": 100, "height": 100}]},
                        {"message_id": 202, "date": 1700000210, "chat": {"id": -100200, "type": "supergroup"}, "photo": [{"file_id": "a2", "file_unique_id": "uqa2", "width": 100, "height": 100}]},
                    ],
                },
            )
        if method == "sendMessage":
            body = last_json_bodies["sendMessage"]
            if body.get("text") == "TRIGGER_429":
                return httpx.Response(
                    429,
                    json={"ok": False, "error_code": 429, "description": "Too Many Requests: retry after 9", "parameters": {"retry_after": 9}},
                )
            if body.get("text") == "TRIGGER_TOPIC_DELETED":
                return httpx.Response(
                    400,
                    json={"ok": False, "error_code": 400, "description": "Bad Request: message thread not found"},
                )
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": {
                        "message_id": 301,
                        "date": 1700000220,
                        "chat": {"id": int(body["chat_id"]), "type": "supergroup"},
                        "text": body.get("text", ""),
                    },
                },
            )
        if method == "editMessageText":
            body = last_json_bodies["editMessageText"]
            if int(body["message_id"]) == 777:
                return httpx.Response(
                    400,
                    json={"ok": False, "error_code": 400, "description": "Bad Request: there is no text in the message to edit"},
                )
            if int(body["message_id"]) == 778:
                return httpx.Response(
                    400,
                    json={"ok": False, "error_code": 400, "description": "Bad Request: message is not modified"},
                )
            return httpx.Response(200, json={"ok": True, "result": {"message_id": int(body["message_id"]), "date": 1700000230, "chat": {"id": int(body["chat_id"])}, "text": body.get("text", "")}})
        if method == "editMessageCaption":
            body = last_json_bodies["editMessageCaption"]
            return httpx.Response(
                200,
                json={"ok": True, "result": {"message_id": int(body["message_id"]), "date": 1700000231, "chat": {"id": int(body["chat_id"])}, "caption": body.get("caption", "")}},
            )
        if method == "editMessageMedia":
            return httpx.Response(
                200,
                json={"ok": True, "result": {"message_id": 101, "date": 1700000232, "chat": {"id": -100200}, "photo": [{"file_id": "new_f", "file_unique_id": "uq_new", "width": 1000, "height": 1000}]}},
            )
        if method == "getFile":
            fid = last_json_bodies["getFile"]["file_id"]
            if fid == "fid_too_big":
                return httpx.Response(400, json={"ok": False, "error_code": 400, "description": "Bad Request: file is too big"})
            if fid == "fid_local_path":
                return httpx.Response(200, json={"ok": True, "result": {"file_id": fid, "file_path": str(local_dl_file)}})
            if fid == "fid_thumb":
                return httpx.Response(200, json={"ok": True, "result": {"file_id": fid, "file_path": "stickers/thumb.webp"}})
            return httpx.Response(200, json={"ok": True, "result": {"file_id": fid, "file_path": "photos/p1.jpg"}})
        if method in ("deleteMessages", "deleteMessage"):
            return httpx.Response(200, json={"ok": True, "result": True})
        return httpx.Response(404, json={"ok": False, "error_code": 404, "description": f"unknown {method}"})

    store = Store(tmp_path / "media_bot.db")
    store.link_topic("wxid_alice", -100200, 55, "Alice")
    client = HttpBotClient(
        bot_token="123456:TOKEN",
        store=store,
        max_upload_mb=1,  # 1 MiB cap to test oversize degradation cleanly
        transport=httpx.MockTransport(_handler),
    )
    try:
        # 1. Zero-copy upload_file_fast + sendPhoto
        img_path = tmp_path / "sample.jpg"
        img_path.write_bytes(b"\xff\xd8\xff\xe0" + b"x" * 1024)
        handle = await upload_file_fast(client, img_path, file_name="sample.jpg")
        sent_photo = await client.send_file(-100200, handle, caption="<b>图片</b>", reply_to=55, parse_mode="html")
        assert sent_photo.id == 101
        assert sent_photo._media_uid == "photo:uq_large_photo"
        assert "sendPhoto" in methods_called

        #Cached get_messages hit
        cached_hit = await client.get_messages(-100200, ids=[101])
        assert isinstance(cached_hit, list) and cached_hit[0] is not None and cached_hit[0].id == 101

        # 2. Voice note -> sendVoice
        v_buf = io.BytesIO(b"OggS_opus_data")
        v_buf.name = "voice.ogg"
        sent_voice = await client.send_file(
            -100200,
            v_buf,
            caption="<b>张三</b>",
            voice_note=True,
            attributes=[types.DocumentAttributeAudio(duration=6, voice=True)],
            reply_to=55,
        )
        assert sent_voice.id == 102
        assert "sendVoice" in methods_called

        # 3. InputMediaVenue & InputMediaGeoPoint (with caption follow-up)
        venue = types.InputMediaVenue(
            geo_point=types.InputGeoPoint(lat=31.2304, long=121.4737),
            title="外滩",
            address="中山东一路",
            provider="",
            venue_id="",
            venue_type="",
        )
        sent_venue = await client.send_file(-100200, venue, reply_to=55)
        assert sent_venue.id == 103

        geo = types.InputMediaGeoPoint(types.InputGeoPoint(lat=39.9042, long=116.4074))
        methods_called.clear()
        sent_geo = await client.send_file(-100200, geo, caption="📍 北京天安门", reply_to=55)
        assert sent_geo.id == 104
        assert methods_called == ["sendLocation", "sendMessage"]

        # 4. Album -> sendMediaGroup
        b1 = io.BytesIO(b"img1")
        b1.name = "1.jpg"
        b2 = io.BytesIO(b"img2")
        b2.name = "2.jpg"
        methods_called.clear()
        album_msgs = await client.send_file(-100200, [b1, b2], caption="相册说明", reply_to=55)
        assert isinstance(album_msgs, list) and [m.id for m in album_msgs] == [201, 202]
        assert methods_called == ["sendMediaGroup"]
        assert b"attach://file0" in last_raw_bodies["sendMediaGroup"]
        assert b"attach://file1" in last_raw_bodies["sendMediaGroup"]

        # 5. Oversize file (> 1 MiB cap) -> graceful HTML notice via sendMessage without HTTP upload
        big_path = tmp_path / "huge_archive.zip"
        big_path.write_bytes(b"Z" * (1500 * 1024))
        methods_called.clear()
        degraded = await client.send_file(-100200, big_path, caption="<b>发送者</b>", reply_to=55, force_document=True)
        assert degraded.id == 301
        assert methods_called == ["sendMessage"]
        assert "huge_archive.zip" in str(last_json_bodies["sendMessage"]["text"])
        assert "1 MB" in str(last_json_bodies["sendMessage"]["text"]) or "1.5 MB" in str(
            last_json_bodies["sendMessage"]["text"]
        )

        # 6. edit_message: text -> caption auto-fallback, not-modified tolerance, and in-place media edit
        methods_called.clear()
        await client.edit_message(-100200, 777, "更新后的字幕", buttons=None, parse_mode="html")
        assert methods_called == ["editMessageText", "editMessageCaption"]
        assert last_json_bodies["editMessageCaption"]["reply_markup"] == {"inline_keyboard": []}

        await client.edit_message(-100200, 778, "未变更文本")  # must not raise

        new_img = io.BytesIO(b"hd_photo_bytes")
        new_img.name = "hd.jpg"
        edited_media = await client.edit_message(-100200, 101, "", file=new_img, buttons=None)
        assert edited_media.id == 101
        assert "editMessageMedia" in methods_called

        # 7. download_media: remote HTTP, Local Bot API path -> out_path, thumb, and >20 MB error
        from tg_bridge.bot_api import BotApiMessage

        remote_msg = BotApiMessage.from_dict(
            {
                "message_id": 901,
                "date": 1700000300,
                "chat": {"id": -100200, "type": "supergroup"},
                "sticker": {
                    "file_id": "fid_remote",
                    "file_unique_id": "uq_stk",
                    "width": 512,
                    "height": 512,
                    "is_animated": False,
                    "is_video": False,
                    "thumbnail": {"file_id": "fid_thumb", "file_unique_id": "uq_th", "width": 128, "height": 128, "file_size": 1200},
                },
            }
        )
        assert await client.download_media(remote_msg, file=bytes) == b"REMOTE_FILE_BYTES"
        assert await client.download_media(remote_msg, thumb=remote_msg.document.thumbs[0], file=bytes) == b"WEBP_THUMB_BYTES"

        local_msg = BotApiMessage.from_dict(
            {
                "message_id": 902,
                "date": 1700000301,
                "chat": {"id": -100200, "type": "supergroup"},
                "document": {"file_id": "fid_local_path", "file_unique_id": "uq_loc", "file_name": "v.mp4"},
            }
        )
        dest_file = tmp_path / "copied_out.mp4"
        dl_out = await client.download_media(local_msg, file=str(dest_file))
        assert Path(dl_out).read_bytes() == b"LOCAL_MP4_STREAM_PAYLOAD"

        huge_dl_msg = BotApiMessage.from_dict(
            {
                "message_id": 903,
                "date": 1700000302,
                "chat": {"id": -100200, "type": "supergroup"},
                "document": {"file_id": "fid_too_big", "file_unique_id": "uq_big", "file_name": "huge.mov"},
            }
        )
        with pytest.raises(BotApiFileTooBigError):
            await client.download_media(huge_dl_msg, file=bytes)

        # 8. 429 FloodWait & topic-deleted classification
        with pytest.raises(BotApiFloodWaitError) as exc_429:
            await client.send_message(-100200, "TRIGGER_429")
        assert exc_429.value.seconds == 9
        assert is_transient_error(exc_429.value) is True

        with pytest.raises(BotApiError) as exc_top:
            await client.send_message(-100200, "TRIGGER_TOPIC_DELETED", reply_to=55)
        assert is_topic_deleted_error(exc_top.value) is True
        assert is_transient_error(exc_top.value) is False
    finally:
        await client.close()
        store.close()


@pytest.mark.asyncio
async def test_bot_api_poller_end_to_end_pairing_forums_linkmany_outgoing_forward_edit_recall_and_reaction(
    tmp_path: Path,
) -> None:
    import json

    import httpx

    from tg_bridge.bot_api import BotApiPoller, HttpBotClient

    api_calls: list[tuple[str, dict[str, object]]] = []
    sent_texts: list[tuple[int, str, int | None]] = []
    callback_acks: list[tuple[str, str]] = []
    next_mid = 1000
    next_tid = 40

    async def _tg_handler(request: httpx.Request) -> httpx.Response:
        nonlocal next_mid, next_tid
        raw = await request.aread()
        method = request.url.path.rsplit("/", 1)[-1]
        body: dict[str, object] = {}
        if "application/json" in request.headers.get("content-type", "") and raw:
            body = json.loads(raw.decode("utf-8"))
        api_calls.append((method, body))

        if method == "getMe":
            return httpx.Response(
                200,
                json={"ok": True, "result": {"id": 9001, "is_bot": True, "username": "wx_bot", "first_name": "WX"}},
            )
        if method in ("deleteWebhook", "setMyCommands", "deleteMessage", "deleteMessages", "closeForumTopic"):
            return httpx.Response(200, json={"ok": True, "result": True})
        if method == "answerCallbackQuery":
            callback_acks.append((str(body.get("callback_query_id") or ""), str(body.get("text") or "")))
            return httpx.Response(200, json={"ok": True, "result": True})
        if method == "createForumTopic":
            next_tid += 1
            return httpx.Response(
                200,
                json={"ok": True, "result": {"message_thread_id": next_tid, "name": body.get("name", "Topic")}},
            )
        if method == "getFile":
            fid = str(body.get("file_id") or "")
            if fid == "fid_over_20mb":
                return httpx.Response(400, json={"ok": False, "error_code": 400, "description": "Bad Request: file is too big"})
            return httpx.Response(200, json={"ok": True, "result": {"file_id": fid, "file_path": "docs/a.bin"}})
        if method in ("sendMessage", "editMessageText", "editMessageCaption"):
            next_mid += 1
            cid = int(body.get("chat_id") or 0)
            txt = str(body.get("text") or body.get("caption") or "")
            tid = int(body["message_thread_id"]) if "message_thread_id" in body else None
            if method == "sendMessage":
                sent_texts.append((cid, txt, tid))
            msg_id = int(body.get("message_id") or next_mid)
            res: dict[str, object] = {
                "message_id": msg_id,
                "date": 1700000500,
                "chat": {"id": cid, "type": "private" if cid > 0 else "supergroup"},
                "from": {"id": 9001, "is_bot": True, "first_name": "WX"},
                "text": txt,
            }
            if tid is not None:
                res["message_thread_id"] = tid
                res["is_topic_message"] = True
            if "reply_markup" in body:
                res["reply_markup"] = body["reply_markup"]
            return httpx.Response(200, json={"ok": True, "result": res})
        return httpx.Response(200, json={"ok": True, "result": True})

    wx_calls: list[tuple[str, tuple[object, ...], dict[str, object]]] = []

    class _FakeWeChat:
        staging_dir = None

        async def contacts(self) -> list[dict[str, object]]:
            return [
                {"wxid": "wxid_vip", "nickname": "VIP好友", "remark": "核心伙伴", "is_group": False},
                {"wxid": "wxid_peer", "nickname": "同事乙", "remark": "", "is_group": False},
            ]

        async def status(self) -> dict[str, object]:
            return {"login_state": "online", "wxid": "wxid_me", "nickname": "我", "db_ready": True}

        async def send_text(self, thread_id: str, text: str, **kw: object) -> dict[str, object]:
            wx_calls.append(("send_text", (thread_id, text), dict(kw)))
            return {"thread_id": thread_id, "msg_uid": f"out_uid_{len(wx_calls)}", "svr_id": f"out_svr_{len(wx_calls)}"}

        async def replace_text(self, thread_id: str, text: str, **kw: object) -> dict[str, object]:
            wx_calls.append(("replace_text", (thread_id, text), dict(kw)))
            return {"thread_id": thread_id, "msg_uid": "rep_uid_1", "svr_id": "rep_svr_1"}

        async def revoke_message(self, thread_id: str, **kw: object) -> dict[str, object]:
            wx_calls.append(("revoke_message", (thread_id,), dict(kw)))
            return {"status": "revoked"}

        async def pat_message(self, thread_id: str, **kw: object) -> dict[str, object]:
            wx_calls.append(("pat_message", (thread_id,), dict(kw)))
            return {"svr_id": "pat_svr_1", "text": "我拍了拍核心伙伴"}

        async def get_message_item(self, thread_id: str, **kw: object) -> dict[str, object]:
            return {
                "thread_id": thread_id,
                "msg_uid": kw.get("msg_uid") or "u_link_1",
                "svr_id": kw.get("svr_id") or "s_link_1",
                "msg_type": "link",
                "is_sender": False,
                "sender_name": "核心伙伴",
                "create_time": 1700000500,
                "link": {"title": "季度财报", "description": "内部摘要", "url": "https://example.com/report"},
            }

    store = Store(tmp_path / "poller_e2e.db")
    cfg = BridgeConfig(
        tg_api_id=0,
        tg_api_hash="",
        tg_bot_token="123456:TOKEN",
        tg_transport="bot_api",
        bridge_mode="topics",
        render_image_cards=False,
        tg_forward_window_sec=0.02,
        data_dir=tmp_path,
    )
    bot = HttpBotClient(bot_token=cfg.tg_bot_token, store=store, transport=httpx.MockTransport(_tg_handler))
    await bot.start()
    core = BridgeCore(cfg, store, wechat=_FakeWeChat(), bot=bot, user=None, user_authorized=False)  # type: ignore[arg-type]
    core.commands._linkmany_step_delay_sec = 0.0
    poller = BotApiPoller(bot, core)

    try:
        pair_code = core.start_pairing(bot_username="wx_bot")

        # 1. Pair owner + check Bot-only /status, /login tg, /recall hint
        await poller.process_updates(
            [
                {
                    "update_id": 1,
                    "message": {
                        "message_id": 11,
                        "date": 1700000400,
                        "chat": {"id": 7777, "type": "private"},
                        "from": {"id": 7777, "is_bot": False, "first_name": "Owner"},
                        "text": f"/login {pair_code}",
                    },
                },
                {
                    "update_id": 2,
                    "message": {
                        "message_id": 12,
                        "date": 1700000401,
                        "chat": {"id": 7777, "type": "private"},
                        "from": {"id": 7777, "is_bot": False, "first_name": "Owner"},
                        "text": "/status",
                    },
                },
                {
                    "update_id": 3,
                    "message": {
                        "message_id": 13,
                        "date": 1700000402,
                        "chat": {"id": 7777, "type": "private"},
                        "from": {"id": 7777, "is_bot": False, "first_name": "Owner"},
                        "text": "/login tg",
                    },
                },
            ]
        )
        await poller.drain()
        assert store.owner == 7777
        assert store.get("bot_api_update_offset") == "4"
        # Pairing welcome card must NOT contain personal-account QR/numpad login buttons in bot_only mode
        pair_send = next(b for m, b in api_calls if m == "sendMessage" and "已绑定主人账号" in str(b.get("text", "")))
        markup_str = json.dumps(pair_send.get("reply_markup") or {}, ensure_ascii=False)
        assert "扫码登录微信" in markup_str
        assert "个人号" not in markup_str
        assert any("Bot API" in txt for _, txt, _ in sent_texts)
        assert any("无需也无法登录 Telegram 个人号" in txt or "纯 HTTP Bot API" in txt for _, txt, _ in sent_texts)

        # 2. Configure /mainforum (-100200) & /forum (-100100), then run /linkmany and commit via callback_query
        sent_texts.clear()
        api_calls.clear()
        await poller.process_updates(
            [
                {
                    "update_id": 4,
                    "message": {
                        "message_id": 21,
                        "date": 1700000410,
                        "chat": {"id": -100200, "type": "supergroup", "title": "Main", "is_forum": True},
                        "from": {"id": 7777, "is_bot": False, "first_name": "Owner"},
                        "text": "/mainforum",
                    },
                },
                {
                    "update_id": 5,
                    "message": {
                        "message_id": 22,
                        "date": 1700000411,
                        "chat": {"id": -100100, "type": "supergroup", "title": "Archive", "is_forum": True},
                        "from": {"id": 7777, "is_bot": False, "first_name": "Owner"},
                        "text": "/forum",
                    },
                },
            ]
        )
        await poller.drain()
        assert store.main_forum_chat == -100200
        assert store.forum_chat == -100100

        api_calls.clear()
        lm_expected_mid = next_mid + 1
        await poller.process_updates(
            [
                {
                    "update_id": 6,
                    "message": {
                        "message_id": 23,
                        "date": 1700000412,
                        "chat": {"id": 7777, "type": "private"},
                        "from": {"id": 7777, "is_bot": False, "first_name": "Owner"},
                        "text": "/linkmany 核心",
                    },
                }
            ]
        )
        await poller.drain()
        lm_call = next(b for m, b in api_calls if m == "sendMessage" and "reply_markup" in b)
        lm_msg_id = lm_expected_mid
        lm_kb = lm_call["reply_markup"]["inline_keyboard"]  # type: ignore[index]
        toggle_cb = next(
            btn["callback_data"]
            for row in lm_kb
            for btn in row
            if str(btn.get("callback_data", "")).startswith("wxui:lm:") and ":t:" in str(btn["callback_data"])
        )
        sid = toggle_cb.split(":")[2]

        await poller.process_updates(
            [
                {
                    "update_id": 7,
                    "callback_query": {
                        "id": "cb_toggle_1",
                        "from": {"id": 7777, "is_bot": False, "first_name": "Owner"},
                        "message": {"message_id": lm_msg_id, "date": 1700000412, "chat": {"id": 7777, "type": "private"}},
                        "data": toggle_cb,
                    },
                }
            ]
        )
        await poller.drain()
        await poller.process_updates(
            [
                {
                    "update_id": 8,
                    "callback_query": {
                        "id": "cb_commit_1",
                        "from": {"id": 7777, "is_bot": False, "first_name": "Owner"},
                        "message": {"message_id": lm_msg_id, "date": 1700000412, "chat": {"id": 7777, "type": "private"}},
                        "data": f"wxui:lm:{sid}:ok",
                    },
                }
            ]
        )
        await poller.drain()
        vip_binding = store.topic_for_thread("wxid_vip")
        assert vip_binding is not None and vip_binding[0] == -100200
        vip_tid = vip_binding[1]
        assert any(cid == "cb_commit_1" for cid, _ in callback_acks)

        # Also bind wxid_peer in Archive (-100100:88) for native forward destination
        store.link_topic("wxid_peer", -100100, 88, "同事乙")

        # 3. Inbound WeChat link message -> TG topic -> Outgoing reply + edit + reaction pat + recall + native forward
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "thread_id": "wxid_vip",
                    "msg_uid": "u_link_1",
                    "svr_id": "s_link_1",
                    "msg_type": "link",
                    "is_sender": False,
                    "sender_name": "核心伙伴",
                    "text": "季度财报",
                    "link": {"title": "季度财报", "description": "内部摘要", "url": "https://example.com/report"},
                },
            }
        )
        tg_hit = store.tg_for_wx("wxid_vip", "u_link_1", "s_link_1", side="bot")
        assert tg_hit is not None and tg_hit[0] == -100200
        inbound_tg_mid = tg_hit[1]
        cached_in = await bot.get_messages(-100200, ids=inbound_tg_mid)
        assert cached_in is not None

        # Outgoing quote reply in topic `vip_tid`
        await poller.process_updates(
            [
                {
                    "update_id": 9,
                    "message": {
                        "message_id": 5001,
                        "date": 1700000510,
                        "chat": {"id": -100200, "type": "supergroup", "is_forum": True},
                        "message_thread_id": vip_tid,
                        "is_topic_message": True,
                        "from": {"id": 7777, "is_bot": False, "first_name": "Owner"},
                        "reply_to_message": {
                            "message_id": inbound_tg_mid,
                            "date": 1700000500,
                            "chat": {"id": -100200, "type": "supergroup", "is_forum": True},
                            "message_thread_id": vip_tid,
                            "is_topic_message": True,
                            "from": {"id": 9001, "is_bot": True, "first_name": "WX"},
                            "text": cached_in.raw_text,
                        },
                        "text": "收到，马上看",
                    },
                }
            ]
        )
        await poller.drain()
        assert any(
            kind == "send_text" and args == ("wxid_vip", "收到，马上看") and kw.get("reply_svr_id") == "s_link_1"
            for kind, args, kw in wx_calls
        )

        # Edit outgoing message -> replace_text
        await poller.process_updates(
            [
                {
                    "update_id": 10,
                    "edited_message": {
                        "message_id": 5001,
                        "date": 1700000510,
                        "edit_date": 1700000515,
                        "chat": {"id": -100200, "type": "supergroup", "is_forum": True},
                        "message_thread_id": vip_tid,
                        "is_topic_message": True,
                        "from": {"id": 7777, "is_bot": False, "first_name": "Owner"},
                        "text": "收到，已审阅完毕",
                    },
                }
            ]
        )
        await poller.drain()
        assert any(kind == "replace_text" and args == ("wxid_vip", "收到，已审阅完毕") for kind, args, _ in wx_calls)

        # Emoji reaction 👋 -> pat_message
        await poller.process_updates(
            [
                {
                    "update_id": 11,
                    "message_reaction": {
                        "chat": {"id": -100200, "type": "supergroup"},
                        "message_id": inbound_tg_mid,
                        "user": {"id": 7777, "is_bot": False, "first_name": "Owner"},
                        "date": 1700000520,
                        "old_reaction": [],
                        "new_reaction": [{"type": "emoji", "emoji": "👋"}],
                    },
                }
            ]
        )
        await poller.drain()
        assert any(kind == "pat_message" and args == ("wxid_vip",) for kind, args, _ in wx_calls)

        # /recall reply command -> recall_message
        await poller.process_updates(
            [
                {
                    "update_id": 12,
                    "message": {
                        "message_id": 5002,
                        "date": 1700000525,
                        "chat": {"id": -100200, "type": "supergroup", "is_forum": True},
                        "message_thread_id": vip_tid,
                        "is_topic_message": True,
                        "from": {"id": 7777, "is_bot": False, "first_name": "Owner"},
                        "reply_to_message": {
                            "message_id": 5001,
                            "date": 1700000510,
                            "chat": {"id": -100200, "type": "supergroup", "is_forum": True},
                            "from": {"id": 7777, "is_bot": False, "first_name": "Owner"},
                            "text": "收到，已审阅完毕",
                        },
                        "text": "/recall",
                    },
                }
            ]
        )
        await poller.drain()
        assert any(kind == "revoke_message" and args == ("wxid_vip",) for kind, args, _ in wx_calls)

        # Native forward of bridged link message into wxid_peer topic (-100100:88) -> restores WCDB URL!
        wx_calls.clear()
        await poller.process_updates(
            [
                {
                    "update_id": 13,
                    "message": {
                        "message_id": 6001,
                        "date": 1700000530,
                        "chat": {"id": -100100, "type": "supergroup", "is_forum": True},
                        "message_thread_id": 88,
                        "is_topic_message": True,
                        "from": {"id": 7777, "is_bot": False, "first_name": "Owner"},
                        "forward_origin": {
                            "type": "user",
                            "date": 1700000500,
                            "sender_user": {"id": 9001, "is_bot": True, "first_name": "WX"},
                        },
                        "text": cached_in.raw_text,
                    },
                }
            ]
        )
        await poller.drain()
        await core.flush_tg_forwards(-100100, 88)
        assert any(
            kind == "send_text" and args[0] == "wxid_peer" and "https://example.com/report" in str(args[1])
            for kind, args, _ in wx_calls
        )

        # 4. Outgoing >20 MB file rejected by Bot API getFile -> clear warning reply in TG
        sent_texts.clear()
        await poller.process_updates(
            [
                {
                    "update_id": 14,
                    "message": {
                        "message_id": 6002,
                        "date": 1700000540,
                        "chat": {"id": -100200, "type": "supergroup", "is_forum": True},
                        "message_thread_id": vip_tid,
                        "is_topic_message": True,
                        "from": {"id": 7777, "is_bot": False, "first_name": "Owner"},
                        "document": {
                            "file_id": "fid_over_20mb",
                            "file_unique_id": "uq_over_20mb",
                            "file_name": "4k_raw.mov",
                            "file_size": 35 * 1024 * 1024,
                        },
                    },
                }
            ]
        )
        await poller.drain()
        assert any("20 MB" in txt and "4k_raw.mov" in txt for _, txt, _ in sent_texts)
    finally:
        await core.stop()
        await bot.close()
        store.close()


@pytest.mark.asyncio
async def test_bot_api_poller_per_chat_concurrency_and_at_most_once_offset(tmp_path: Path) -> None:
    import asyncio

    import httpx

    from tg_bridge.bot_api import BotApiPoller, HttpBotClient

    cb_entered = asyncio.Event()
    release_cb = asyncio.Event()
    wx_sent: list[str] = []

    async def _tg_handler(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"id": 9001, "is_bot": True, "username": "b"}})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1, "date": 1700000000, "chat": {"id": -1001}}})

    class _WeChat:
        staging_dir = None

        async def send_text(self, thread_id: str, text: str, **_kw: object) -> dict[str, object]:
            wx_sent.append(f"{thread_id}:{text}")
            return {"thread_id": thread_id, "msg_uid": "u1", "svr_id": "s1"}

    store = Store(tmp_path / "conc.db")
    store.owner = 7777
    store.link_topic("wxid_fast", -100200, 10, "Fast")
    cfg = BridgeConfig(tg_bot_token="1:T", tg_transport="bot_api", bridge_mode="topics", data_dir=tmp_path)
    bot = HttpBotClient(bot_token="1:T", store=store, transport=httpx.MockTransport(_tg_handler))
    await bot.start()
    core = BridgeCore(cfg, store, wechat=_WeChat(), bot=bot, user=None, user_authorized=False)  # type: ignore[arg-type]

    async def _slow_media_fetch(*_a: object, **_kw: object) -> dict[str, object]:
        cb_entered.set()
        await release_cb.wait()
        return {"status": "ok", "toast": "done"}

    core.handle_media_fetch_callback = _slow_media_fetch  # type: ignore[method-assign]
    poller = BotApiPoller(bot, core)

    try:
        # Update 100 triggers a slow callback; Update 101 is an outgoing message in chat -100200
        await poller.process_updates(
            [
                {
                    "update_id": 100,
                    "callback_query": {
                        "id": "cb_slow",
                        "from": {"id": 7777, "is_bot": False},
                        "message": {"message_id": 50, "date": 1700000000, "chat": {"id": -100100, "type": "supergroup"}},
                        "data": "wxmf:run",
                    },
                },
                {
                    "update_id": 101,
                    "message": {
                        "message_id": 88,
                        "date": 1700000001,
                        "chat": {"id": -100200, "type": "supergroup", "is_forum": True},
                        "message_thread_id": 10,
                        "is_topic_message": True,
                        "from": {"id": 7777, "is_bot": False},
                        "text": "不被慢回调阻塞",
                    },
                },
            ]
        )
        await asyncio.wait_for(cb_entered.wait(), timeout=2.0)
        # Offset 102 is ALREADY committed at-most-once even while Update 100 is still in flight!
        assert store.get("bot_api_update_offset") == "102"
        for _ in range(40):
            if wx_sent:
                break
            await asyncio.sleep(0.02)
        assert wx_sent == ["wxid_fast:不被慢回调阻塞"]

        release_cb.set()
        await asyncio.wait_for(poller.drain(), timeout=2.0)
    finally:
        release_cb.set()
        await core.stop()
        await bot.close()
        store.close()


@pytest.mark.asyncio
async def test_bot_only_groups_mode_inbound_falls_back_to_owner_dm_while_open_and_togroup_show_guidance(
    tmp_path: Path,
) -> None:
    import json

    import httpx

    from tg_bridge.bot_api import HttpBotClient

    sent: list[tuple[int, str]] = []

    async def _tg_handler(request: httpx.Request) -> httpx.Response:
        raw = await request.aread()
        method = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(raw.decode("utf-8")) if raw else {}
        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"id": 9001, "is_bot": True, "username": "b"}})
        if method == "sendMessage":
            cid = int(body["chat_id"])
            txt = str(body.get("text") or "")
            sent.append((cid, txt))
            return httpx.Response(
                200,
                json={"ok": True, "result": {"message_id": 700 + len(sent), "date": 1700000600, "chat": {"id": cid}, "text": txt}},
            )
        return httpx.Response(200, json={"ok": True, "result": True})

    class _WeChat:
        async def contacts(self) -> list[dict[str, object]]:
            return [{"wxid": "wxid_unlinked", "nickname": "新联系人", "is_group": False}]

    store = Store(tmp_path / "groups_fb.db")
    store.owner = 7777
    store.set_mode("groups")
    cfg = BridgeConfig(tg_bot_token="1:T", tg_transport="bot_api", bridge_mode="groups", data_dir=tmp_path)
    bot = HttpBotClient(bot_token="1:T", store=store, transport=httpx.MockTransport(_tg_handler))
    await bot.start()
    core = BridgeCore(cfg, store, wechat=_WeChat(), bot=bot, user=None, user_authorized=False)  # type: ignore[arg-type]

    try:
        # 1. Interactive /open must NOT link owner DM; must return clear Chinese Bot-only guidance
        open_reply = await core.commands.handle_command(
            text="/open wxid_unlinked",
            chat_id=7777,
            sender_id=7777,
            is_private=True,
        )
        assert open_reply is not None
        assert "/mode topics" in open_reply or "/link" in open_reply
        assert store.chat_for_thread("wxid_unlinked") is None

        # 2. Interactive /togroup in topics mode also explains Bot-only limitation clearly
        store.set_mode("topics")
        togroup_reply = await core.commands.handle_command(
            text="/togroup wxid_unlinked",
            chat_id=7777,
            sender_id=7777,
            is_private=True,
        )
        assert togroup_reply is not None
        assert "纯 Bot API" in togroup_reply or "/link" in togroup_reply

        # 3. Inbound WeChat SSE in bot_only + groups mode falls back safely to owner DM (zero message loss!)
        store.set_mode("groups")
        sent.clear()
        await core.handle_event(
            {
                "id": 99,
                "type": "message.created",
                "data": {
                    "thread_id": "wxid_unlinked",
                    "msg_uid": "u_99",
                    "svr_id": "s_99",
                    "msg_type": "text",
                    "is_sender": False,
                    "sender_name": "新联系人",
                    "text": "重要验证码 8848",
                },
            }
        )
        assert any(cid == 7777 and "8848" in txt for cid, txt in sent)
        assert store.chat_for_thread("wxid_unlinked") is None
    finally:
        await core.stop()
        await bot.close()
        store.close()


@pytest.mark.asyncio
async def test_run_bridge_in_bot_only_mode_never_instantiates_telethon_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    import tg_bridge.__main__ as main_mod
    import tg_bridge.bot_api as bot_api_mod

    def _forbid_telethon_client(*_a: object, **_kw: object) -> object:
        raise AssertionError("TelegramClient must never be instantiated when config.bot_only is True")

    monkeypatch.setattr(main_mod, "TelegramClient", _forbid_telethon_client)

    poller_started = asyncio.Event()

    async def _fake_start(self: bot_api_mod.HttpBotClient) -> bot_api_mod.BotApiUser:
        self._me = bot_api_mod.BotApiUser(id=9001, bot=True, username="wx_bot", first_name="WX")
        return self._me

    async def _fake_set_cmds(self: bot_api_mod.HttpBotClient, _scopes: object) -> bool:
        return True

    async def _fake_run_forever(self: bot_api_mod.BotApiPoller, stop_event: asyncio.Event) -> None:
        poller_started.set()
        stop_event.set()

    monkeypatch.setattr(bot_api_mod.HttpBotClient, "start", _fake_start)
    monkeypatch.setattr(bot_api_mod.HttpBotClient, "set_bot_commands", _fake_set_cmds)
    monkeypatch.setattr(bot_api_mod.BotApiPoller, "run_forever", _fake_run_forever, raising=False)

    cfg = BridgeConfig(
        tg_api_id=0,
        tg_api_hash="",
        tg_bot_token="123456:TOKEN",
        tg_transport="bot_api",
        bridge_mode="topics",
        wechatd_url="http://127.0.0.1:59999",
        data_dir=tmp_path,
    )
    await asyncio.wait_for(main_mod.run_bridge(cfg), timeout=5.0)
    assert poller_started.is_set()
    assert not list(tmp_path.glob("*.session"))


@pytest.mark.asyncio
async def test_review_fix_1_unbound_topic_root_and_unbound_general_reply_to_disambiguation(tmp_path: Path) -> None:
    """Important #1: Commands in unbound forum topics T > 1 and unbound General topic (1) must not emit reply_parameters."""
    import json

    import httpx

    from tg_bridge.bot_api import BotApiPoller, HttpBotClient

    send_payloads: list[dict[str, object]] = []

    async def _tg_handler(request: httpx.Request) -> httpx.Response:
        raw = await request.aread()
        method = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(raw.decode("utf-8")) if ("application/json" in request.headers.get("content-type", "") and raw) else {}
        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"id": 9001, "is_bot": True, "username": "b"}})
        if method == "sendMessage":
            send_payloads.append(body)
            return httpx.Response(
                200,
                json={"ok": True, "result": {"message_id": 800 + len(send_payloads), "date": 1700000700, "chat": {"id": int(body["chat_id"])}, "text": body.get("text", "")}},
            )
        return httpx.Response(200, json={"ok": True, "result": True})

    store = Store(tmp_path / "rev1.db")
    store.owner = 7777
    cfg = BridgeConfig(tg_bot_token="1:T", tg_transport="bot_api", bridge_mode="topics", data_dir=tmp_path)
    bot = HttpBotClient(bot_token="1:T", store=store, transport=httpx.MockTransport(_tg_handler))
    await bot.start()
    core = BridgeCore(cfg, store, wechat=SimpleNamespace(contacts=lambda: []), bot=bot, user=None, user_authorized=False)  # type: ignore[arg-type]
    poller = BotApiPoller(bot, core)

    try:
        # 1. Command inside manually created unbound topic 77 (not in Store.topics)
        await poller.process_updates(
            [
                {
                    "update_id": 1,
                    "message": {
                        "message_id": 301,
                        "date": 1700000701,
                        "chat": {"id": -100555, "type": "supergroup", "is_forum": True},
                        "message_thread_id": 77,
                        "is_topic_message": True,
                        "from": {"id": 7777, "is_bot": False},
                        "reply_to_message": {
                            "message_id": 77,
                            "date": 1700000700,
                            "chat": {"id": -100555, "type": "supergroup", "is_forum": True},
                            "forum_topic_created": {"name": "手动话题", "icon_color": 7322096},
                        },
                        "text": "/mode",
                    },
                },
                # 2. Command inside unbound General topic (message_thread_id=1) without Store.topics row
                {
                    "update_id": 2,
                    "message": {
                        "message_id": 302,
                        "date": 1700000702,
                        "chat": {"id": -100555, "type": "supergroup", "is_forum": True},
                        "message_thread_id": 1,
                        "is_topic_message": True,
                        "from": {"id": 7777, "is_bot": False},
                        "text": "/mode",
                    },
                },
            ]
        )
        await poller.drain()
        assert len(send_payloads) == 2
        assert send_payloads[0].get("message_thread_id") == 77
        assert "reply_parameters" not in send_payloads[0]
        assert "message_thread_id" not in send_payloads[1]
        assert "reply_parameters" not in send_payloads[1]
    finally:
        await core.stop()
        await bot.close()
        store.close()


@pytest.mark.asyncio
async def test_review_fix_2_3_4_album_combined_size_413_partial_oversize_preservation_and_webp_type(
    tmp_path: Path,
) -> None:
    """Important #2, #3, #4: Album combined size / 413 handling, sibling preservation + 1:1 msgmap length, and .webp typing."""
    import io
    import json

    import httpx

    from tg_bridge.bot_api import HttpBotClient

    calls: list[tuple[str, dict[str, object], bytes]] = []
    force_413_on_group = False

    async def _tg_handler(request: httpx.Request) -> httpx.Response:
        raw = await request.aread()
        method = request.url.path.rsplit("/", 1)[-1]
        body: dict[str, object] = {}
        if "application/json" in request.headers.get("content-type", "") and raw:
            body = json.loads(raw.decode("utf-8"))
        calls.append((method, body, raw))

        if method == "sendMediaGroup":
            if force_413_on_group:
                return httpx.Response(413, text="Request Entity Too Large")
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {"message_id": 910, "date": 1700000800, "chat": {"id": -100200}, "document": {"file_id": "d1", "file_unique_id": "u1"}},
                        {"message_id": 911, "date": 1700000800, "chat": {"id": -100200}, "document": {"file_id": "d2", "file_unique_id": "u2"}},
                    ],
                },
            )
        mid = 920 + len(calls)
        return httpx.Response(
            200,
            json={"ok": True, "result": {"message_id": mid, "date": 1700000801, "chat": {"id": -100200}, "text": body.get("text", "")}},
        )

    store = Store(tmp_path / "rev234.db")
    bot = HttpBotClient(bot_token="1:T", store=store, max_upload_mb=1, transport=httpx.MockTransport(_tg_handler))
    try:
        # #4: Album containing a .webp image must NOT send .webp as type=="photo"
        p_jpg = io.BytesIO(b"jpg_bytes")
        p_jpg.name = "a.jpg"
        p_webp = io.BytesIO(b"RIFFxxxxWEBPVP8 ")
        p_webp.name = "b.webp"
        res_webp = await bot.send_file(-100200, [p_jpg, p_webp], caption="混合贴图")
        assert len(res_webp) == 2
        raw_group = next(r for m, _, r in calls if m == "sendMediaGroup")
        assert b'"type":"photo"' not in raw_group

        # #3: Album [small_valid.jpg, huge_2mb.zip, small_valid2.jpg] preserves valid siblings AND returns 3 messages
        calls.clear()
        s1 = io.BytesIO(b"small_1")
        s1.name = "ok1.jpg"
        huge = io.BytesIO(b"X" * (1400 * 1024))
        huge.name = "too_big.bin"
        s2 = io.BytesIO(b"small_2")
        s2.name = "ok2.jpg"
        partial_res = await bot.send_file(-100200, [s1, huge, s2], caption="首条说明")
        assert len(partial_res) == 3
        methods = [m for m, _, _ in calls]
        assert methods.count("sendPhoto") == 2
        assert methods.count("sendMessage") == 1
        assert partial_res[1].oversize_degraded is True

        # #2: Combined size > 1 MiB (2 x 700 KiB) or HTTP 413 on sendMediaGroup splits/degrades cleanly without raising
        calls.clear()
        m1 = io.BytesIO(b"A" * (700 * 1024))
        m1.name = "part1.mp4"
        m2 = io.BytesIO(b"B" * (700 * 1024))
        m2.name = "part2.mp4"
        split_res = await bot.send_file(-100200, [m1, m2], caption="合集超单次上限")
        assert len(split_res) == 2
        assert "sendMediaGroup" not in [m for m, _, _ in calls]
        assert [m for m, _, _ in calls] == ["sendVideo", "sendVideo"]

        calls.clear()
        force_413_on_group = True
        a1 = io.BytesIO(b"small_a")
        a1.name = "a1.jpg"
        a2 = io.BytesIO(b"small_b")
        a2.name = "a2.jpg"
        res_413 = await bot.send_file(-100200, [a1, a2])
        assert len(res_413) == 2
    finally:
        await bot.close()
        store.close()


@pytest.mark.asyncio
async def test_review_fix_5_6_sticker_rejection_fallback_and_media_fetch_oversize_preserves_placeholder(
    tmp_path: Path,
) -> None:
    """Important #5 & #6: Rejected .webp sendSticker falls back to sendDocument; oversize wxmf:run keeps placeholder."""
    import json

    import httpx

    from tg_bridge.bot_api import HttpBotClient

    called_methods: list[str] = []

    async def _tg_handler(request: httpx.Request) -> httpx.Response:
        raw = await request.aread()
        method = request.url.path.rsplit("/", 1)[-1]
        called_methods.append(method)
        body = json.loads(raw.decode("utf-8")) if ("application/json" in request.headers.get("content-type", "") and raw) else {}
        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"id": 9001, "is_bot": True, "username": "b"}})
        if method == "sendSticker":
            return httpx.Response(400, json={"ok": False, "error_code": 400, "description": "Bad Request: STICKER_PNG_DIMENSIONS"})
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": {"message_id": 950 + len(called_methods), "date": 1700000900, "chat": {"id": int(body.get("chat_id") or -100200)}, "text": body.get("text", "")},
            },
        )

    class _WeChat:
        async def download_media(self, msg_uid: str, **_kw: object) -> tuple[bytes, str]:
            if msg_uid == "uid_stk":
                # Valid 1x1 PNG so normalize_static_sticker_webp produces a 512px WebP
                import io as _io

                from PIL import Image

                buf = _io.BytesIO()
                Image.new("RGBA", (64, 64), (255, 0, 0, 255)).save(buf, format="PNG")
                return buf.getvalue(), "image/png"
            return b"Z" * (1500 * 1024), "application/zip"

        async def fetch_media(self, msg_uid: str, **_kw: object) -> dict[str, object]:
            return {"msg_uid": msg_uid, "is_original": True, "actual_size": 1500 * 1024, "filename": "big_raw.zip"}

    store = Store(tmp_path / "rev56.db")
    store.owner = 7777
    store.link_topic("wxid_u", -100200, 33, "User")
    cfg = BridgeConfig(tg_bot_token="1:T", tg_transport="bot_api", bridge_mode="topics", bot_api_max_upload_mb=1, data_dir=tmp_path)
    bot = HttpBotClient(bot_token="1:T", store=store, max_upload_mb=1, transport=httpx.MockTransport(_tg_handler))
    await bot.start()
    core = BridgeCore(cfg, store, wechat=_WeChat(), bot=bot, user=None, user_authorized=False)  # type: ignore[arg-type]

    try:
        # #5: Sticker rejected by sendSticker must fall back to sendDocument (NOT call sendSticker twice!)
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "thread_id": "wxid_u",
                    "msg_uid": "uid_stk",
                    "svr_id": "svr_stk",
                    "msg_type": "sticker",
                    "is_sender": False,
                    "sender_name": "User",
                    "media": {"filename": "emo.webp"},
                },
            }
        )
        assert called_methods.count("sendSticker") == 1
        assert "sendDocument" in called_methods

        # #6: Oversize wxmf:run callback must NOT delete placeholder or falsely toast "✅ 原文件已回传"
        called_methods.clear()
        store.map_message(-100200, "bot", 404, "wxid_u", "uid_big", "svr_big")
        core._remember_unlanded_media(
            -100200,
            404,
            msg_type="file",
            filename="big_raw.zip",
            base_text="📎 big_raw.zip",
            has_media=False,
            delivered_size=0,
        )
        res_cb = await core.handle_media_fetch_callback(
            "wxmf:run",
            sender_id=7777,
            chat_id=-100200,
            msg_id=404,
        )
        assert res_cb.get("status") == "oversize"
        assert "原文件已回传" not in str(res_cb.get("toast") or "")
        assert "deleteMessage" not in called_methods
        assert "deleteMessages" not in called_methods
    finally:
        await core.stop()
        await bot.close()
        store.close()


@pytest.mark.asyncio
async def test_review_fix_7_8_9_poller_close_no_respawn_addsticker_owner_gate_and_album_forward_20mb_notice(
    tmp_path: Path,
) -> None:
    """Important #7, #8, #9: Closing drain timeout kills lane without respawn; non-owner /addsticker skips download; >20MB album/forward warns."""
    import asyncio
    import json

    import httpx

    from tg_bridge.bot_api import BotApiPoller, HttpBotClient

    get_file_calls: list[str] = []
    sent_notices: list[str] = []

    async def _tg_handler(request: httpx.Request) -> httpx.Response:
        raw = await request.aread()
        method = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(raw.decode("utf-8")) if ("application/json" in request.headers.get("content-type", "") and raw) else {}
        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"id": 9001, "is_bot": True, "username": "b"}})
        if method == "getFile":
            fid = str(body.get("file_id") or "")
            get_file_calls.append(fid)
            return httpx.Response(400, json={"ok": False, "error_code": 400, "description": "Bad Request: file is too big"})
        if method == "sendMessage":
            txt = str(body.get("text") or "")
            sent_notices.append(txt)
            return httpx.Response(
                200,
                json={"ok": True, "result": {"message_id": 990 + len(sent_notices), "date": 1700000950, "chat": {"id": int(body["chat_id"])}, "text": txt}},
            )
        return httpx.Response(200, json={"ok": True, "result": True})

    store = Store(tmp_path / "rev789.db")
    store.owner = 7777
    store.link_topic("wxid_room@chatroom", -100200, 12, "群聊")
    cfg = BridgeConfig(
        tg_bot_token="1:T",
        tg_transport="bot_api",
        bridge_mode="topics",
        tg_album_window_sec=0.02,
        tg_forward_window_sec=0.02,
        data_dir=tmp_path,
    )
    bot = HttpBotClient(bot_token="1:T", store=store, transport=httpx.MockTransport(_tg_handler))
    await bot.start()
    core = BridgeCore(cfg, store, wechat=SimpleNamespace(staging_dir=None), bot=bot, user=None, user_authorized=False)  # type: ignore[arg-type]
    poller = BotApiPoller(bot, core)

    try:
        # #8: Non-owner (uid=8888 != owner 7777) sending /addsticker on a replied file must NOT trigger getFile download!
        await poller.process_updates(
            [
                {
                    "update_id": 1,
                    "message": {
                        "message_id": 701,
                        "date": 1700000951,
                        "chat": {"id": -100200, "type": "supergroup", "is_forum": True},
                        "message_thread_id": 12,
                        "is_topic_message": True,
                        "from": {"id": 8888, "is_bot": False, "first_name": "Attacker"},
                        "reply_to_message": {
                            "message_id": 700,
                            "date": 1700000950,
                            "chat": {"id": -100200, "type": "supergroup", "is_forum": True},
                            "document": {"file_id": "fid_attacker_payload", "file_unique_id": "uq_att", "file_name": "bomb.png"},
                        },
                        "text": "/addsticker",
                    },
                }
            ]
        )
        await poller.drain()
        assert "fid_attacker_payload" not in get_file_calls

        # #9a: Outgoing album with >20 MB item emits 20 MB warning notice instead of silent drop
        sent_notices.clear()
        await poller.process_updates(
            [
                {
                    "update_id": 2,
                    "message": {
                        "message_id": 710,
                        "date": 1700000952,
                        "chat": {"id": -100200, "type": "supergroup", "is_forum": True},
                        "message_thread_id": 12,
                        "is_topic_message": True,
                        "media_group_id": "alb_big_1",
                        "from": {"id": 7777, "is_bot": False},
                        "video": {"file_id": "fid_alb_big1", "file_unique_id": "uqb1", "file_name": "clip1.mp4"},
                    },
                },
                {
                    "update_id": 3,
                    "message": {
                        "message_id": 711,
                        "date": 1700000952,
                        "chat": {"id": -100200, "type": "supergroup", "is_forum": True},
                        "message_thread_id": 12,
                        "is_topic_message": True,
                        "media_group_id": "alb_big_1",
                        "from": {"id": 7777, "is_bot": False},
                        "video": {"file_id": "fid_alb_big2", "file_unique_id": "uqb2", "file_name": "clip2.mp4"},
                    },
                },
            ]
        )
        await poller.drain()
        await core.flush_tg_outgoing_album(-100200, 12)
        assert any("20 MB" in t for t in sent_notices)

        # #9b: Forwarded external >20 MB attachment emits 20 MB warning notice instead of silent drop
        sent_notices.clear()
        await poller.process_updates(
            [
                {
                    "update_id": 4,
                    "message": {
                        "message_id": 720,
                        "date": 1700000955,
                        "chat": {"id": -100200, "type": "supergroup", "is_forum": True},
                        "message_thread_id": 12,
                        "is_topic_message": True,
                        "from": {"id": 7777, "is_bot": False},
                        "forward_origin": {"type": "hidden_user", "date": 1700000900, "sender_user_name": "External"},
                        "document": {"file_id": "fid_fwd_big", "file_unique_id": "uqfb", "file_name": "fwd_movie.mkv"},
                    },
                }
            ]
        )
        await poller.drain()
        await core.flush_tg_forwards(-100200, 12)
        assert any("20 MB" in t and "fwd_movie.mkv" in t for t in sent_notices)

        # #7: Closing poller and timing out drain() + cancel_all() must NOT respawn orphan lane workers!
        lane_entered = asyncio.Event()
        never_finish = asyncio.Event()
        ran_second_msg = False

        async def _blocking_msg_handler(raw_m: dict[str, object]) -> None:
            nonlocal ran_second_msg
            if int(raw_m.get("message_id") or 0) == 801:
                lane_entered.set()
                await never_finish.wait()
            else:
                ran_second_msg = True

        poller._handle_message_dict = _blocking_msg_handler  # type: ignore[method-assign]
        await poller.process_updates(
            [
                {"update_id": 10, "message": {"message_id": 801, "date": 1, "chat": {"id": -100200}}},
                {"update_id": 11, "message": {"message_id": 802, "date": 2, "chat": {"id": -100200}}},
            ]
        )
        await asyncio.wait_for(lane_entered.wait(), timeout=2.0)
        poller.stop_polling()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(poller.drain(), timeout=0.05)
        await poller.cancel_all()
        await asyncio.sleep(0.05)
        assert not poller._chat_workers
        assert ran_second_msg is False
    finally:
        await core.stop()
        await bot.close()
        store.close()


