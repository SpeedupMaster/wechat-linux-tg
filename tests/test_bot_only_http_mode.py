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

