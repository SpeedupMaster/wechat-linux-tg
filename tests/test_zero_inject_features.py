"""Tests for zero-injection feature batch:
1. Channels (49/51) ISAAC-64 video playback & multi-image album
2. WeChat muted session sync & session.db mobile-read -> TG unread clear
3. Telegram -> WeChat native quote reply (49/57) with out-of-viewport fallback
4. Friend verification requests (type=37 / fmessage) notification & one-click accept
5. On-demand large file / video download & send-back ([📥 让微信下载])
6. Telegram -> WeChat active Pat (/pat & 👋 reaction) & MessageEdited atomic recall-resend
"""

from __future__ import annotations

import asyncio
import hashlib
import sqlite3
from pathlib import Path

from aiohttp import web

from wechat_box.db_watcher import DBWatcher
from wechat_box.parser import parse_wcdb_message
from wechat_box.sns import isaac64_keystream, xor_keystream
from wechat_box.sqlcipher_pool import SQLCipherPool


def _init_plain_db(path: Path, setup_sql: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.executescript(setup_sql)
    conn.commit()
    conn.close()


def _md5_table(thread_id: str) -> str:
    return f"Msg_{hashlib.md5(thread_id.encode('utf-8')).hexdigest()}"


# ---------------------------------------------------------------------------
# Stage 1: wechat_box Data Layer (parser.py, sns.py, db_watcher.py)
# ---------------------------------------------------------------------------


def test_parse_channels_49_51_video_and_multi_photo_album() -> None:
    video_xml = """<msg><appmsg appid="" sdkver="0">
        <title>深夜街头萨克斯</title>
        <type>51</type>
        <finderFeed>
            <objectId>14098877665544332211</objectId>
            <nickname>音乐人阿杰</nickname>
            <avatar>https://wx.qlogo.cn/finder_head</avatar>
            <desc>深夜街头萨克斯独奏</desc>
            <mediaCount>1</mediaCount>
            <mediaList>
                <media>
                    <mediaType>4</mediaType>
                    <url>http://finder.video.qq.com/251/20302/stodownload</url>
                    <urlToken>?encfilekey=aabbcc&amp;token=tok123</urlToken>
                    <thumbUrl>http://finder.video.qq.com/thumb1</thumbUrl>
                    <thumbUrlToken>?token=th1</thumbUrlToken>
                    <decodeKey>17492837465192837465</decodeKey>
                    <videoPlayLen>42</videoPlayLen>
                    <width>720</width>
                    <height>1280</height>
                    <fileSize>4194304</fileSize>
                </media>
            </mediaList>
        </finderFeed>
    </appmsg></msg>"""

    parsed = parse_wcdb_message(
        {
            "local_id": 10,
            "server_id": 90010,
            "local_type": 49,
            "create_time": 1735000000,
            "is_sender": 0,
            "message_content": video_xml,
        },
        "wxid_friend1",
    )
    assert parsed["event_type"] == "message.created"
    ch = parsed["data"]["channels"]
    assert ch["object_id"] == "14098877665544332211"
    assert ch["author"] == "音乐人阿杰"
    assert ch["media_kind"] == "video"
    assert ch["decode_key"] == "17492837465192837465"
    assert ch["duration_sec"] == 42.0
    assert len(ch["media_items"]) == 1
    item0 = ch["media_items"][0]
    assert item0["index"] == 0
    assert item0["kind"] == "video"
    assert item0["decode_key"] == "17492837465192837465"
    assert item0["url"] == "http://finder.video.qq.com/251/20302/stodownload"
    assert item0["url_token"] == "?encfilekey=aabbcc&token=tok123"
    assert item0["width"] == 720
    assert item0["height"] == 1280
    assert item0["size"] == 4194304

    album_xml = """<msg><appmsg>
        <type>51</type>
        <finderFeed>
            <objectId>22334455</objectId>
            <nickname>摄影师小林</nickname>
            <desc>秋日川西图集</desc>
            <mediaList>
                <media>
                    <mediaType>2</mediaType>
                    <url>http://shmmsns.qpic.cn/mmsns/pic1/0</url>
                    <urlToken>?token=img1</urlToken>
                    <decodeKey>9988776655</decodeKey>
                    <width>1080</width>
                    <height>1440</height>
                </media>
                <media>
                    <mediaType>2</mediaType>
                    <url>http://shmmsns.qpic.cn/mmsns/pic2/0</url>
                    <urlToken>?token=img2</urlToken>
                    <decodeKey>1122334455</decodeKey>
                    <width>1080</width>
                    <height>1440</height>
                </media>
            </mediaList>
        </finderFeed>
    </appmsg></msg>"""

    parsed_album = parse_wcdb_message(
        {
            "local_id": 11,
            "server_id": 90011,
            "local_type": 49,
            "create_time": 1735000010,
            "is_sender": 0,
            "message_content": album_xml,
        },
        "wxid_friend1",
    )
    ch_album = parsed_album["data"]["channels"]
    assert ch_album["media_kind"] == "album"
    assert len(ch_album["media_items"]) == 2
    assert [m["kind"] for m in ch_album["media_items"]] == ["image", "image"]
    assert [m["decode_key"] for m in ch_album["media_items"]] == ["9988776655", "1122334455"]


async def test_db_watcher_resolves_and_isaac64_decrypts_channels_video_and_image(tmp_path: Path) -> None:
    seed_video = 17492837465192837465
    # Valid MP4 header (`00 00 00 18 ftyp mp42 ...`) + > 128 KiB body so prefix-only XOR is exercised!
    plain_mp4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + (b"\x5a" * 150_000)
    enc_mp4 = xor_keystream(plain_mp4, isaac64_keystream(seed_video, 131072))
    assert enc_mp4[:12] != plain_mp4[:12]

    seed_img = 9988776655
    plain_jpg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + (b"\x33" * 200) + b"\xff\xd9"
    jpg_with_tail = plain_jpg + b"\x75\xf0\xd3\x3c\x00\x00\x00\x00" + (b"\xaa" * 16)
    enc_jpg = xor_keystream(jpg_with_tail, isaac64_keystream(seed_img, len(jpg_with_tail)))

    seen_queries: list[str] = []

    async def _handle_vid(req: web.Request) -> web.Response:
        seen_queries.append(req.rel_url.query_string)
        return web.Response(body=enc_mp4, headers={"Content-Type": "application/octet-stream", "X-Enc": "1"})

    async def _handle_img(req: web.Request) -> web.Response:
        seen_queries.append(req.rel_url.query_string)
        return web.Response(body=enc_jpg, headers={"Content-Type": "application/octet-stream", "X-Enc": "1"})

    cdn_app = web.Application()
    cdn_app.router.add_get("/finder/video", _handle_vid)
    cdn_app.router.add_get("/finder/pic", _handle_img)
    runner = web.AppRunner(cdn_app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    try:
        db_dir = tmp_path / "wxid_me_1234" / "db_storage"
        msg_db = db_dir / "message_0.db"
        tname = _md5_table("wxid_friend1")
        xml_content = f"""<msg><appmsg><type>51</type><finderFeed>
            <objectId>7788</objectId>
            <nickname>阿杰</nickname>
            <desc>测试视频号</desc>
            <mediaList>
                <media>
                    <mediaType>4</mediaType>
                    <url>http://127.0.0.1:{port}/finder/video</url>
                    <urlToken>?encfilekey=k1&amp;token=t1</urlToken>
                    <decodeKey>{seed_video}</decodeKey>
                    <videoPlayLen>15</videoPlayLen>
                </media>
                <media>
                    <mediaType>2</mediaType>
                    <url>http://127.0.0.1:{port}/finder/pic</url>
                    <urlToken>?token=t2</urlToken>
                    <decodeKey>{seed_img}</decodeKey>
                </media>
            </mediaList>
        </finderFeed></appmsg></msg>"""
        _init_plain_db(
            msg_db,
            f"""
            CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT);
            INSERT INTO Name2Id(rowid, user_name) VALUES (1, 'wxid_friend1');
            CREATE TABLE "{tname}" (
                local_id INTEGER PRIMARY KEY,
                server_id INTEGER,
                local_type INTEGER,
                create_time INTEGER,
                is_sender INTEGER,
                message_content TEXT
            );
            """,
        )
        conn = sqlite3.connect(str(msg_db))
        conn.execute(
            f'INSERT INTO "{tname}" VALUES (?, ?, ?, ?, ?, ?)',
            (5, 50005, 49, 1735000100, 0, xml_content),
        )
        conn.commit()
        conn.close()

        pool = SQLCipherPool(db_dir)
        watcher = DBWatcher(pool, tmp_path / "events.db", bootstrap_from_zero=True)
        watcher.sns.allow_test_hosts = True
        try:
            vid_info = await watcher.resolve_channels_media("wxid_friend1:5", 0, tier="full")
            assert vid_info is not None
            assert vid_info["mime"] == "video/mp4"
            assert Path(vid_info["path"]).read_bytes() == plain_mp4
            assert "encfilekey=k1&token=t1" in seen_queries[0]

            img_info = await watcher.resolve_channels_media("wxid_friend1:5", 1, tier="full")
            assert img_info is not None
            assert img_info["mime"] == "image/jpeg"
            assert Path(img_info["path"]).read_bytes() == plain_jpg
        finally:
            await watcher.stop()
            pool.close()
    finally:
        await runner.cleanup()


async def test_db_watcher_muted_sessions_and_mobile_read_sync(tmp_path: Path) -> None:
    db_dir = tmp_path / "wxid_self_abcd" / "db_storage"
    contact_db = db_dir / "contact.db"
    session_db = db_dir / "session" / "session.db"
    msg_db = db_dir / "message_0.db"

    muted_room = "10001@chatroom"
    noisy_room = "10002@chatroom"
    alice = "wxid_alice"
    bob = "wxid_bob"

    _init_plain_db(
        contact_db,
        f"""
        CREATE TABLE contact (
            username TEXT PRIMARY KEY,
            alias TEXT,
            nick_name TEXT,
            remark TEXT,
            type INTEGER DEFAULT 1,
            verify_flag INTEGER DEFAULT 0
        );
        CREATE TABLE chat_room (
            username TEXT PRIMARY KEY,
            owner TEXT,
            member_list TEXT,
            chatroom_notify INTEGER DEFAULT 1
        );
        INSERT INTO contact VALUES ('wxid_self', '', '我自己', '', 1, 0);
        INSERT INTO contact VALUES ('{muted_room}', '', '免打扰大群', '', 513, 0);
        INSERT INTO contact VALUES ('{noisy_room}', '', '工作响铃群', '', 1, 0);
        INSERT INTO contact VALUES ('{alice}', 'alice_id', 'Alice', '爱丽丝', 1, 0);
        INSERT INTO contact VALUES ('{bob}', 'bob_id', 'Bob', '鲍勃', 1, 0);
        INSERT INTO chat_room VALUES ('{muted_room}', 'wxid_alice', 'wxid_self;wxid_alice', 0);
        INSERT INTO chat_room VALUES ('{noisy_room}', 'wxid_alice', 'wxid_self;wxid_alice', 1);
        """,
    )
    _init_plain_db(
        session_db,
        f"""
        CREATE TABLE SessionTable (
            username TEXT PRIMARY KEY,
            unread_count INTEGER DEFAULT 0,
            is_mute INTEGER DEFAULT 0,
            last_timestamp INTEGER DEFAULT 0
        );
        INSERT INTO SessionTable VALUES ('{alice}', 3, 0, 1735000000);
        INSERT INTO SessionTable VALUES ('{bob}', 0, 0, 1735000000);
        INSERT INTO SessionTable VALUES ('{muted_room}', 5, 1, 1735000000);
        """,
    )
    t_muted = _md5_table(muted_room)
    t_bob = _md5_table(bob)
    _init_plain_db(
        msg_db,
        f"""
        CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT);
        INSERT INTO Name2Id VALUES (1, '{muted_room}'), (2, '{bob}');
        CREATE TABLE "{t_muted}" (
            local_id INTEGER PRIMARY KEY,
            server_id INTEGER,
            local_type INTEGER,
            create_time INTEGER,
            is_sender INTEGER,
            message_content TEXT
        );
        CREATE TABLE "{t_bob}" (
            local_id INTEGER PRIMARY KEY,
            server_id INTEGER,
            local_type INTEGER,
            create_time INTEGER,
            is_sender INTEGER,
            message_content TEXT
        );
        """,
    )

    pool = SQLCipherPool(db_dir)
    watcher = DBWatcher(pool, tmp_path / "events.db", self_wxid="wxid_self")
    try:
        # Initial poll: snapshots unread counts (alice=3, bob=0) without emitting spurious session.read
        await watcher.poll_once()
        contacts_by_id = {c["wxid"]: c for c in watcher.get_contacts()}
        assert contacts_by_id[muted_room]["is_muted"] is True
        assert contacts_by_id[noisy_room]["is_muted"] is False
        assert watcher.get_events_after(0) == []

        # 1. Muted group receives a message -> message.created carries is_muted=True
        # 2. Alice's unread_count drops 3 -> 0 in session.db -> emits session.read for alice
        conn_m = sqlite3.connect(str(msg_db))
        conn_m.execute(
            f'INSERT INTO "{t_muted}" VALUES (1, 80001, 1, 1735000200, 0, "wxid_alice:\n群里闲聊")'
        )
        conn_m.commit()
        conn_m.close()

        conn_s = sqlite3.connect(str(session_db))
        conn_s.execute("UPDATE SessionTable SET unread_count = 0, last_timestamp = 1735000205 WHERE username = ?", (alice,))
        conn_s.commit()
        conn_s.close()

        await watcher.poll_once()
        evts = watcher.get_events_after(0)
        msg_evts = [e for e in evts if e["type"] == "message.created"]
        read_evts = [e for e in evts if e["type"] == "session.read"]
        assert len(msg_evts) == 1
        assert msg_evts[0]["data"]["thread_id"] == muted_room
        assert msg_evts[0]["data"]["is_muted"] is True
        assert [e["data"]["thread_id"] for e in read_evts] == [alice]
        cursor = evts[-1]["id"]

        # Re-polling while alice is already 0 does NOT emit duplicate session.read
        await watcher.poll_once()
        assert watcher.get_events_after(cursor) == []

        # 3. Fast-read on Bob: Bob receives an incoming message (is_sender=0), and by the next poll
        #    session.db already has unread_count=0 -> emits session.read for bob!
        conn_m = sqlite3.connect(str(msg_db))
        conn_m.execute(f'INSERT INTO "{t_bob}" VALUES (1, 80002, 1, 1735000300, 0, "在吗？")')
        conn_m.commit()
        conn_m.close()
        # Suppose session.db briefly had unread_count=1 or already cleared to 0 on next poll:
        conn_s = sqlite3.connect(str(session_db))
        conn_s.execute("UPDATE SessionTable SET unread_count = 1, last_timestamp = 1735000300 WHERE username = ?", (bob,))
        conn_s.commit()
        conn_s.close()
        await watcher.poll_once()
        evts2 = watcher.get_events_after(cursor)
        cursor = evts2[-1]["id"]
        assert not [e for e in evts2 if e["type"] == "session.read"]

        conn_s = sqlite3.connect(str(session_db))
        conn_s.execute("UPDATE SessionTable SET unread_count = 0, last_timestamp = 1735000302 WHERE username = ?", (bob,))
        conn_s.commit()
        conn_s.close()
        await watcher.poll_once()
        evts3 = watcher.get_events_after(cursor)
        assert [e["data"]["thread_id"] for e in evts3 if e["type"] == "session.read"] == [bob]
    finally:
        await watcher.stop()
        pool.close()


async def test_friend_request_type37_and_fmessage_dedup_and_target_inspect(tmp_path: Path) -> None:
    db_dir = tmp_path / "wxid_self_abcd" / "db_storage"
    contact_db = db_dir / "contact.db"
    msg_db = db_dir / "message_0.db"
    media_root = tmp_path / "wxid_self_abcd" / "msg"

    t_fmsg = _md5_table("fmessage")
    t_chat = _md5_table("wxid_alice")

    verify_xml_1 = (
        '<msg fromusername="wxid_new1" encryptusername="v3_enc1" fromnickname="陈明" '
        'content="你好，技术群看到的" scene="14" country="CN" province="浙江" city="杭州" '
        'sign="专注分布式" alias="chenming_hz" bigheadimgurl="https://wx.qlogo.cn/cm1" '
        'ticket="v4_ticket_1" opcode="2" />'
    )
    verify_xml_2 = (
        '<msg fromusername="wxid_new2" encryptusername="v3_enc2" fromnickname="林悦" '
        'content="扫码加您" scene="30" province="上海" city="浦东" '
        'smallheadimgurl="https://wx.qlogo.cn/ly2" ticket="v4_ticket_2" opcode="2" />'
    )

    _init_plain_db(
        contact_db,
        """
        CREATE TABLE contact (
            username TEXT PRIMARY KEY,
            alias TEXT,
            nick_name TEXT,
            remark TEXT,
            type INTEGER DEFAULT 1,
            verify_flag INTEGER DEFAULT 0
        );
        CREATE TABLE fmessage_msginfo (
            rowid INTEGER PRIMARY KEY,
            talker TEXT,
            is_sender INTEGER DEFAULT 0,
            type INTEGER DEFAULT 1,
            create_time INTEGER DEFAULT 0,
            msg_content TEXT
        );
        INSERT INTO contact VALUES ('wxid_alice', 'alice', 'Alice', '爱丽丝', 1, 0);
        """,
    )
    _init_plain_db(
        msg_db,
        f"""
        CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT);
        INSERT INTO Name2Id VALUES (1, 'fmessage'), (2, 'wxid_alice');
        CREATE TABLE "{t_fmsg}" (
            local_id INTEGER PRIMARY KEY,
            server_id INTEGER,
            local_type INTEGER,
            create_time INTEGER,
            is_sender INTEGER,
            message_content TEXT
        );
        CREATE TABLE "{t_chat}" (
            local_id INTEGER PRIMARY KEY,
            server_id INTEGER,
            local_type INTEGER,
            create_time INTEGER,
            is_sender INTEGER,
            message_content TEXT
        );
        """,
    )

    pool = SQLCipherPool(db_dir)
    watcher = DBWatcher(pool, tmp_path / "events.db", media_root=media_root, self_wxid="wxid_self")
    try:
        await watcher.poll_once()

        # Insert verify_xml_1 into BOTH Msg_<fmessage> and contact.db.fmessage_msginfo (must deduplicate!)
        # and verify_xml_2 ONLY into contact.db.fmessage_msginfo.
        conn_m = sqlite3.connect(str(msg_db))
        conn_m.execute(
            f'INSERT INTO "{t_fmsg}" VALUES (?, ?, ?, ?, ?, ?)',
            (1, 70001, 37, 1735000500, 0, verify_xml_1),
        )
        # Populate chat rows in wxid_alice for inspect_target_message & media landing tests
        conn_m.execute(f'INSERT INTO "{t_chat}" VALUES (1, 60001, 1, 1735000100, 0, "第一条对方消息")')
        conn_m.execute(
            f'INSERT INTO "{t_chat}" VALUES (2, 60002, 49, 1735000110, 0, '
            '\'<msg><appmsg><title>report.pdf</title><type>6</type>'
            '<md5>aabbccddeeff00112233445566778899</md5>'
            '<appattach><totallen>1024</totallen><fileext>pdf</fileext></appattach></appmsg></msg>\')'
        )
        conn_m.execute(f'INSERT INTO "{t_chat}" VALUES (3, 60003, 10000, 1735000115, 0, "系统提示忽略偏移")')
        conn_m.execute(f'INSERT INTO "{t_chat}" VALUES (4, 60004, 1, 1735000120, 1, "我发的回复")')
        conn_m.commit()
        conn_m.close()

        conn_c = sqlite3.connect(str(contact_db))
        conn_c.execute(
            "INSERT INTO fmessage_msginfo VALUES (1, 'wxid_new1', 0, 1, 1735000500, ?)",
            (verify_xml_1,),
        )
        conn_c.execute(
            "INSERT INTO fmessage_msginfo VALUES (2, 'wxid_new2', 0, 1, 1735000505, ?)",
            (verify_xml_2,),
        )
        conn_c.commit()
        conn_c.close()

        await watcher.poll_once()
        fr_evts = [e["data"] for e in watcher.get_events_after(0) if e["type"] == "friend_request.created"]
        assert len(fr_evts) == 2
        by_wxid = {d["wxid"]: d for d in fr_evts}
        assert by_wxid["wxid_new1"]["nickname"] == "陈明"
        assert by_wxid["wxid_new1"]["alias"] == "chenming_hz"
        assert by_wxid["wxid_new1"]["greeting"] == "你好，技术群看到的"
        assert by_wxid["wxid_new1"]["scene_label"] == "群聊添加"
        assert by_wxid["wxid_new1"]["region"] == "浙江 杭州"
        assert by_wxid["wxid_new1"]["avatar_url"] == "https://wx.qlogo.cn/cm1"
        req_id = by_wxid["wxid_new1"]["request_id"]
        assert watcher.get_friend_request(req_id)["wxid"] == "wxid_new1"

        assert by_wxid["wxid_new2"]["nickname"] == "林悦"
        assert by_wxid["wxid_new2"]["scene_label"] == "扫一扫"

        # inspect_target_message checks (system row local_id=3 must NOT inflate offsets)
        meta1 = watcher.inspect_target_message("wxid_alice", msg_uid="wxid_alice:1")
        assert meta1 is not None
        assert meta1["is_outbound"] is False
        assert meta1["side_offset"] == 1  # local_id=2 is also incoming; local_id=4 is outbound
        assert meta1["total_offset"] == 2  # local_id=2 and local_id=4 (local_id=3 is 10000 ignored)
        assert meta1["text"] == "第一条对方消息"

        meta2 = watcher.inspect_target_message("wxid_alice", svr_id="60002")
        assert meta2 is not None
        assert meta2["msg_type"] == "file"
        assert meta2["filename"] == "report.pdf"
        assert meta2["side_offset"] == 0
        assert meta2["total_offset"] == 1

        # wait_for_media_landing: file lands on disk asynchronously -> updates media_index
        assert watcher.resolve_media("wxid_alice:2", tier="full") is None

        async def _delayed_write_file() -> None:
            await asyncio.sleep(0.08)
            fdir = media_root / "file" / "2026-12"
            fdir.mkdir(parents=True, exist_ok=True)
            (fdir / "report.pdf").write_bytes(b"%PDF-1.7 landed content")
            watcher._notify_wal_change()

        writer_task = asyncio.create_task(_delayed_write_file())
        landed = await watcher.wait_for_media_landing("wxid_alice", msg_uid="wxid_alice:2", timeout=2.0)
        await writer_task
        assert landed is not None
        assert Path(landed["path"]).read_bytes() == b"%PDF-1.7 landed content"
        resolved = watcher.resolve_media("wxid_alice:2", tier="full")
        assert resolved is not None
        assert Path(resolved["path"]).name == "report.pdf"
    finally:
        await watcher.stop()
        pool.close()


# ---------------------------------------------------------------------------
# Stage 2: AT-SPI2, UIQueue Closed-Loop Actions & wechatd REST Endpoints
# ---------------------------------------------------------------------------


class _Stage2Atspi:
    def __init__(self, root) -> None:
        self.root = root
        self.clicked: list[str] = []
        self.on_click = None

    def get_wechat_root(self):
        return self.root

    def click_node(self, node) -> bool:
        self.clicked.append(node.display_text)
        if self.on_click is not None:
            self.on_click(node)
        return True


class _Stage2X11:
    def __init__(self, on_event=None) -> None:
        self.events: list[tuple[str, object]] = []
        self.pasted_texts: list[str] = []
        self._clip = ""
        self.on_event = on_event

    async def _rec(self, op: str, val: object) -> None:
        self.events.append((op, val))
        if op == "hotkey" and val == ("ctrl", "v"):
            self.pasted_texts.append(self._clip)
        if self.on_event is not None:
            res = self.on_event(op, val)
            if asyncio.iscoroutine(res):
                await res

    async def set_clipboard_text(self, text: str) -> None:
        self._clip = text
        await self._rec("clipboard_text", text)

    async def set_clipboard_png(self, data: bytes) -> None:
        await self._rec("clipboard_png", len(data))

    async def set_clipboard_files(self, paths) -> None:
        await self._rec("clipboard_files", [str(p) for p in paths])

    async def hotkey(self, *keys: str) -> None:
        await self._rec("hotkey", tuple(keys))

    async def key_press(self, key: str) -> None:
        await self._rec("key_press", key)

    async def type_text(self, text: str) -> None:
        await self._rec("type_text", text)

    async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
        await self._rec("click", (x, y, button, clicks))

    async def mouse_down(self, x: int, y: int, *, button: int = 1) -> None:
        await self._rec("mouse_down", (x, y, button))

    async def mouse_up(self, *, button: int = 1) -> None:
        await self._rec("mouse_up", button)

    async def key_down(self, key: str) -> None:
        await self._rec("key_down", key)

    async def key_up(self, key: str) -> None:
        await self._rec("key_up", key)

    async def capture_screen_png(self) -> bytes:
        from io import BytesIO

        from PIL import Image

        buf = BytesIO()
        Image.new("RGB", (1280, 800), (245, 245, 245)).save(buf, format="PNG")
        return buf.getvalue()


def _build_stage2_chat_tree(
    title: str,
    *,
    incoming_bubbles: list[str] = (),
    outgoing_bubbles: list[str] = (),
    popup_items: list[str] = (),
    include_avatars: bool = True,
):
    from wechat_box.atspi_tree import AtspiNode

    children = [
        AtspiNode(role="push button", name="微信", bounds=(12, 80, 40, 40), actions=["click"]),
        AtspiNode(role="push button", name="通讯录", bounds=(12, 140, 40, 40), actions=["click"]),
        AtspiNode(role="entry", name="搜索", bounds=(80, 20, 220, 32), states=frozenset({"visible", "editable"})),
        AtspiNode(role="label", name=title, text=title, bounds=(380, 22, 260, 30)),
        AtspiNode(
            role="text",
            name="输入消息",
            bounds=(380, 650, 820, 90),
            states=frozenset({"visible", "editable"}),
        ),
        AtspiNode(role="push button", name="发送(S)", bounds=(1150, 748, 80, 32)),
    ]
    y = 140
    for txt in incoming_bubbles:
        if include_avatars:
            children.append(AtspiNode(role="push button", name="对方头像", bounds=(332, y, 36, 36)))
        children.append(AtspiNode(role="panel", name=txt, text=txt, bounds=(382, y, 220, 42)))
        y += 70
    for txt in outgoing_bubbles:
        children.append(AtspiNode(role="panel", name=txt, text=txt, bounds=(880, y, 220, 42)))
        if include_avatars:
            children.append(AtspiNode(role="push button", name="我的头像", bounds=(1215, y, 36, 36)))
        y += 70
    if popup_items:
        children.append(
            AtspiNode(
                role="popup menu",
                name="菜单",
                bounds=(500, 240, 140, 180),
                children=[
                    AtspiNode(
                        role="menu item",
                        name=lbl,
                        text=lbl,
                        bounds=(505, 245 + i * 30, 130, 26),
                        actions=["click"],
                    )
                    for i, lbl in enumerate(popup_items)
                ],
            )
        )
    return AtspiNode(role="application", name="wechat", bounds=(0, 0, 1280, 800), children=children)


async def test_ui_queue_native_quote_reply_and_out_of_view_fallback() -> None:
    from wechat_box.ui_queue import UIQueue
    from wechat_box.x11_input import JitterConfig

    class _QuoteWatcher:
        def __init__(self) -> None:
            self.offset = 1

        def resolve_contact_target(self, thread_id: str):
            return {"thread_id": thread_id, "search_term": "爱丽丝", "expected_titles": ["爱丽丝"], "is_group": False}

        def get_max_local_id(self, thread_id: str) -> int:
            return 10

        def inspect_target_message(self, thread_id: str, *, msg_uid: str = "", svr_id: str = ""):
            return {
                "local_id": 9,
                "svr_id": "9009",
                "msg_uid": f"{thread_id}:9",
                "msg_type": "text",
                "is_outbound": False,
                "sender_id": thread_id,
                "sender_name": "爱丽丝",
                "text": "今晚八点开会",
                "filename": "",
                "side_offset": self.offset,
                "total_offset": self.offset,
            }

        async def wait_for_outbound_message(self, thread_id: str, after_local_id: int, timeout: float = 8.0):
            return {"local_id": after_local_id + 1, "svr_id": "9011", "msg_uid": f"{thread_id}:{after_local_id + 1}"}

    watcher = _QuoteWatcher()
    base_tree = _build_stage2_chat_tree("爱丽丝", incoming_bubbles=["今晚八点开会", "收到请回复"])
    menu_tree = _build_stage2_chat_tree(
        "爱丽丝",
        incoming_bubbles=["今晚八点开会", "收到请回复"],
        popup_items=["复制", "引用", "收藏"],
    )
    atspi = _Stage2Atspi(base_tree)

    def _on_x11(op: str, val: object) -> None:
        if op == "click" and isinstance(val, tuple) and val[2] == 3:
            atspi.root = menu_tree

    atspi.on_click = lambda node: setattr(atspi, "root", base_tree) if node.display_text == "引用" else None
    x11 = _Stage2X11(on_event=_on_x11)
    ui = UIQueue(atspi=atspi, x11=x11, watcher=watcher, jitter=JitterConfig(enabled=False), switch_settle_sec=0.0)

    # Case 1: In viewport -> clicks right-click menu '引用' and omits fallback quote_prefix!
    res = await ui.send_text(
        "wxid_alice",
        "准时参加",
        quote_prefix="「爱丽丝：今晚八点开会」\n- - - - - - -\n",
        reply_msg_uid="wxid_alice:9",
    )
    assert res["ok"] is True
    assert res["native_quote"] is True
    assert "引用" in atspi.clicked
    assert x11.pasted_texts == ["准时参加"]

    # Case 2: Scrolled out of viewport (offset=25) -> zero right-click, seamlessly falls back to quote_prefix!
    watcher.offset = 25
    atspi.clicked.clear()
    x11.pasted_texts.clear()
    res_fb = await ui.send_text(
        "wxid_alice",
        "补充一点",
        quote_prefix="「爱丽丝：今晚八点开会」\n- - - - - - -\n",
        reply_msg_uid="wxid_alice:9",
    )
    assert res_fb["ok"] is True
    assert res_fb["native_quote"] is False
    assert "引用" not in atspi.clicked
    assert x11.pasted_texts == ["「爱丽丝：今晚八点开会」\n- - - - - - -\n补充一点"]


async def test_server_friend_accept_pat_replace_text_media_fetch_and_channels_range(tmp_path: Path) -> None:
    import aiohttp

    from wechat_box.atspi_tree import AtspiNode
    from wechat_box.server import WeChatdServer
    from wechat_box.ui_queue import UIQueue
    from wechat_box.x11_input import JitterConfig

    media_file = tmp_path / "big_video.mp4"
    chan_file = tmp_path / "channels_dec.mp4"
    chan_bytes = b"\x00\x00\x00\x18ftypmp42" + (b"\x77" * 2048)
    chan_file.write_bytes(chan_bytes)

    class _RuntimeWatcher:
        is_ready = True
        self_wxid = "wxid_self"
        self_nickname = "我"

        def __init__(self) -> None:
            self.friend_added = False
            self.revoked_ids: list[int] = []
            self.media_landed = False
            self.lock_held_during_wait = False

        def resolve_contact_target(self, thread_id: str):
            return {"thread_id": thread_id, "search_term": "爱丽丝", "expected_titles": ["爱丽丝"], "is_group": False}

        def get_max_local_id(self, thread_id: str) -> int:
            return 20

        def get_friend_request(self, request_id: str):
            if request_id == "fr_test_1":
                return {"request_id": "fr_test_1", "wxid": "wxid_chen", "nickname": "陈明", "greeting": "技术交流"}
            return None

        def find_friend_contact(self, wxid: str = "", *, nickname: str = ""):
            if self.friend_added:
                return {"wxid": wxid or "wxid_chen", "nickname": nickname or "陈明", "remark": "陈明-杭州"}
            return None

        async def wait_for_new_contact(self, wxid: str = "", *, nickname: str = "", timeout: float = 8.0):
            return self.find_friend_contact(wxid, nickname=nickname)

        def inspect_target_message(self, thread_id: str, *, msg_uid: str = "", svr_id: str = ""):
            return {
                "local_id": 19,
                "svr_id": "9019",
                "msg_uid": f"{thread_id}:19",
                "msg_type": "file",
                "is_outbound": False,
                "sender_id": thread_id,
                "sender_name": "爱丽丝",
                "text": "big_video.mp4",
                "filename": "big_video.mp4",
                "side_offset": 0,
                "total_offset": 1,
            }

        def inspect_latest_incoming_message(self, thread_id: str):
            return self.inspect_target_message(thread_id, msg_uid=f"{thread_id}:19")

        async def wait_for_pat_confirm(self, thread_id: str, after_local_id: int, *, timeout: float = 4.0):
            return {"confirmed": True, "local_id": 21, "svr_id": "9021", "text": "我 拍了拍 爱丽丝"}

        def inspect_revocable_message(self, thread_id: str, *, msg_uid: str = "", svr_id: str = ""):
            return {
                "eligible": True,
                "reason": "",
                "local_id": 20,
                "svr_id": "9020",
                "msg_type": "text",
                "text": "打错字的旧消息",
                "outbound_offset": 0,
                "total_offset": 0,
            }

        async def wait_for_revoke_confirm(self, thread_id: str, target_local_id: int, after_local_id: int, **kw):
            self.revoked_ids.append(target_local_id)
            return {"confirmed": True, "local_id": target_local_id, "svr_id": "9020"}

        async def wait_for_outbound_message(self, thread_id: str, after_local_id: int, timeout: float = 8.0):
            return {"local_id": after_local_id + 2, "svr_id": "9022", "msg_uid": f"{thread_id}:{after_local_id + 2}"}

        async def wait_for_media_landing(self, thread_id: str, *, msg_uid: str = "", svr_id: str = "", timeout: float = 120.0):
            if timeout <= 0.0:
                return None if not self.media_landed else {"path": media_file, "filename": "big_video.mp4", "mime": "video/mp4", "size": media_file.stat().st_size, "is_dat": False}
            # Prove UIQueue._lock is NOT held while server awaits slow disk landing!
            self.lock_held_during_wait = ui._lock.locked()
            await asyncio.sleep(0.05)
            media_file.write_bytes(b"0123456789ABCDEF" * 64)
            self.media_landed = True
            return {
                "path": media_file,
                "filename": "big_video.mp4",
                "mime": "video/mp4",
                "size": media_file.stat().st_size,
                "is_dat": False,
            }

        async def resolve_channels_media(self, msg_uid: str, index: int = 0, *, tier: str = "full"):
            if msg_uid == "wxid_alice:15" and index == 0:
                return {
                    "path": chan_file,
                    "filename": "channels_15_0.mp4",
                    "mime": "video/mp4",
                    "size": len(chan_bytes),
                    "is_dat": False,
                }
            return None

    watcher = _RuntimeWatcher()
    chat_tree = _build_stage2_chat_tree(
        "爱丽丝",
        incoming_bubbles=["big_video.mp4"],
        outgoing_bubbles=["打错字的旧消息"],
    )
    contacts_tree = AtspiNode(
        role="application",
        name="wechat",
        bounds=(0, 0, 1280, 800),
        children=[
            AtspiNode(role="push button", name="微信", bounds=(12, 80, 40, 40), actions=["click"]),
            AtspiNode(role="push button", name="通讯录", bounds=(12, 140, 40, 40), actions=["click"]),
            AtspiNode(role="list item", name="新的朋友", bounds=(90, 110, 200, 40), actions=["click"]),
            AtspiNode(
                role="panel",
                name="新的朋友列表",
                bounds=(350, 80, 860, 640),
                children=[
                    AtspiNode(role="label", name="陈明", text="陈明", bounds=(410, 130, 120, 24)),
                    AtspiNode(role="label", name="技术交流", text="技术交流", bounds=(410, 156, 200, 20)),
                    AtspiNode(role="push button", name="接受", text="接受", bounds=(1060, 136, 72, 32), actions=["click"]),
                ],
            ),
        ],
    )
    accept_modal_tree = AtspiNode(
        role="application",
        name="wechat",
        bounds=(0, 0, 1280, 800),
        children=[
            AtspiNode(role="push button", name="微信", bounds=(12, 80, 40, 40), actions=["click"]),
            AtspiNode(
                role="dialog",
                name="通过朋友验证",
                bounds=(420, 180, 440, 360),
                children=[
                    AtspiNode(
                        role="entry",
                        name="备注名",
                        bounds=(460, 260, 340, 34),
                        states=frozenset({"visible", "editable"}),
                    ),
                    AtspiNode(role="push button", name="确定", text="确定", bounds=(640, 480, 88, 34), actions=["click"]),
                ],
            ),
        ],
    )

    atspi = _Stage2Atspi(chat_tree)

    def _on_atspi_click(node) -> None:
        lbl = node.display_text
        if lbl == "通讯录":
            atspi.root = contacts_tree
        elif lbl == "接受":
            atspi.root = accept_modal_tree
        elif lbl == "确定":
            watcher.friend_added = True
            atspi.root = contacts_tree
        elif lbl == "微信":
            atspi.root = chat_tree
        elif lbl in ("拍一拍", "撤回", "下载"):
            atspi.root = chat_tree

    atspi.on_click = _on_atspi_click

    def _on_x11_event(op: str, val: object) -> None:
        if op == "click" and isinstance(val, tuple) and val[2] == 3:
            cx, _cy = val[0], val[1]
            if cx < 375:
                # Right-clicked left incoming avatar -> show '拍一拍' menu
                atspi.root = _build_stage2_chat_tree(
                    "爱丽丝",
                    incoming_bubbles=["big_video.mp4"],
                    outgoing_bubbles=["打错字的旧消息"],
                    popup_items=["拍一拍", "设置权限"],
                )
            elif cx >= 850:
                # Right-clicked right outgoing bubble -> show '撤回' menu
                atspi.root = _build_stage2_chat_tree(
                    "爱丽丝",
                    incoming_bubbles=["big_video.mp4"],
                    outgoing_bubbles=["打错字的旧消息"],
                    popup_items=["复制", "撤回", "删除"],
                )
            else:
                # Right-clicked incoming file bubble -> show '下载' menu
                atspi.root = _build_stage2_chat_tree(
                    "爱丽丝",
                    incoming_bubbles=["big_video.mp4"],
                    outgoing_bubbles=["打错字的旧消息"],
                    popup_items=["下载", "转发", "收藏"],
                )

    x11 = _Stage2X11(on_event=_on_x11_event)
    ui = UIQueue(atspi=atspi, x11=x11, watcher=watcher, jitter=JitterConfig(enabled=False), switch_settle_sec=0.0)
    server = WeChatdServer(
        token="stage2-token",
        watcher=watcher,
        ui_queue=ui,
        atspi=atspi,
        host="127.0.0.1",
        port=0,
        staging_dir=tmp_path / "staging",
    )
    await server.start()
    base = f"http://127.0.0.1:{server.bound_port}"
    headers = {"Authorization": "Bearer stage2-token"}

    try:
        async with aiohttp.ClientSession(headers=headers) as http:
            # 1. POST /v1/friends/accept (with custom remark + restores '微信' chat tab)
            r_fr = await http.post(
                f"{base}/v1/friends/accept",
                json={"request_id": "fr_test_1", "remark": "陈明-杭州"},
            )
            assert r_fr.status == 200
            fr_json = await r_fr.json()
            assert fr_json["ok"] is True
            assert fr_json["status"] == "accepted"
            assert "陈明-杭州" in x11.pasted_texts
            assert atspi.root is chat_tree

            # 2. POST /v1/pat (right-clicks incoming avatar -> clicks '拍一拍' -> WCDB pat confirm)
            r_pat = await http.post(
                f"{base}/v1/pat",
                json={"thread_id": "wxid_alice", "msg_uid": "wxid_alice:19"},
            )
            assert r_pat.status == 200
            pat_json = await r_pat.json()
            assert pat_json["ok"] is True
            assert pat_json["patted"] is True
            assert "拍一拍" in atspi.clicked

            # 3. POST /v1/replace_text (atomic single-lock revoke + resend updated text)
            x11.pasted_texts.clear()
            r_rep = await http.post(
                f"{base}/v1/replace_text",
                json={"thread_id": "wxid_alice", "msg_uid": "wxid_alice:20", "text": "修正后的新消息"},
            )
            assert r_rep.status == 200
            rep_json = await r_rep.json()
            assert rep_json["ok"] is True
            assert rep_json["replaced"] is True
            assert rep_json["svr_id"] == "9022"
            assert watcher.revoked_ids == [20]
            assert x11.pasted_texts == ["修正后的新消息"]

            # 4. POST /v1/media/{msg_uid}/fetch (triggers download click & releases UI lock while waiting!)
            r_mf = await http.post(
                f"{base}/v1/media/wxid_alice:19/fetch",
                json={"thread_id": "wxid_alice", "timeout": 5.0},
            )
            assert r_mf.status == 200
            mf_json = await r_mf.json()
            assert mf_json["ok"] is True
            assert mf_json["status"] == "ready"
            assert mf_json["filename"] == "big_video.mp4"
            assert "下载" in atspi.clicked
            assert watcher.lock_held_during_wait is False

            # 5. GET /v1/channels/{msg_uid}/media/{index} (200 full & 206 Range streaming)
            r_ch = await http.get(
                f"{base}/v1/channels/wxid_alice:15/media/0",
                headers={**headers, "Range": "bytes=0-31"},
            )
            assert r_ch.status == 206
            body_slice = await r_ch.read()
            assert body_slice == chan_bytes[:32]
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# Stage 3: tg_bridge Integration (BridgeCore, CommandRouter, WeChatdClient)
# ---------------------------------------------------------------------------


class _Stage3Bot:
    def __init__(self) -> None:
        self._seq = 200
        self._topic_seq = 700
        self.sent_messages: list[dict] = []
        self.sent_files: list[dict] = []
        self.edited_messages: list[dict] = []
        self.deleted_messages: list[tuple[int, list[int]]] = []

    async def get_me(self):
        from types import SimpleNamespace

        return SimpleNamespace(id=999000, username="wx_zero_bot")

    async def send_message(self, chat_id: int, text: str, **kwargs):
        from types import SimpleNamespace

        self._seq += 1
        rec = {"id": self._seq, "chat_id": chat_id, "text": text, **kwargs}
        self.sent_messages.append(rec)
        return SimpleNamespace(id=self._seq, message=text, date=1735001000)

    async def send_file(self, chat_id: int, file, **kwargs):
        from types import SimpleNamespace

        if isinstance(file, list):
            out = []
            for f in file:
                self._seq += 1
                data = f.read() if hasattr(f, "read") else bytes(f)
                name = getattr(f, "name", "item.bin")
                self.sent_files.append({"id": self._seq, "chat_id": chat_id, "name": name, "size": len(data), **kwargs})
                out.append(SimpleNamespace(id=self._seq, message=kwargs.get("caption") or "", date=1735001000))
            return out

        self._seq += 1
        data = file.read() if hasattr(file, "read") else (b"fast" if not isinstance(file, (bytes, bytearray)) else bytes(file))
        name = getattr(file, "name", "file.bin")
        rec = {"id": self._seq, "chat_id": chat_id, "name": name, "size": len(data), "raw": data, **kwargs}
        self.sent_files.append(rec)
        return SimpleNamespace(id=self._seq, message=kwargs.get("caption") or "", date=1735001000)

    async def edit_message(self, chat_id: int, msg_id: int, text: str, **kwargs):
        self.edited_messages.append({"chat_id": chat_id, "msg_id": msg_id, "text": text, **kwargs})

    async def delete_messages(self, chat_id: int, msg_ids: list[int]):
        self.deleted_messages.append((chat_id, list(msg_ids)))


class _Stage3User:
    def __init__(self) -> None:
        self.read_acks: list[tuple[int, int, bool]] = []
        self.tl_requests: list[object] = []
        self.deleted_messages: list[tuple[int, list[int]]] = []

    async def send_read_acknowledge(self, entity: int, max_id: int = 0, clear_mentions: bool = False):
        self.read_acks.append((int(entity), int(max_id), bool(clear_mentions)))

    async def delete_messages(self, chat_id: int, msg_ids: list[int]):
        self.deleted_messages.append((chat_id, list(msg_ids)))

    async def __call__(self, request):
        self.tl_requests.append(request)
        return True


class _Stage3FakeWeChatClient:
    def __init__(self) -> None:
        self.channels_blobs: dict[tuple[str, int], tuple[bytes, str]] = {}
        self.media_blobs: dict[tuple[str, str], tuple[bytes, str]] = {}
        self.fetched_calls: list[tuple[str, str, str]] = []
        self.sent_texts: list[dict] = []
        self.accepted_friends: list[dict] = []
        self.patted_calls: list[dict] = []
        self.replaced_calls: list[dict] = []
        self.next_replace_error = None
        self._svr_seq = 5000

    async def contacts(self):
        return []

    async def avatar(self, wx_id: str):
        return None

    async def channels_media(self, msg_uid: str, index: int = 0, *, tier: str = "full") -> tuple[bytes, str]:
        from tg_bridge.client import NotFoundError

        hit = self.channels_blobs.get((msg_uid, index))
        if hit is None:
            raise NotFoundError("not found", code="media_not_found", status_code=404)
        return hit

    async def download_media(self, msg_uid: str, *, tier: str = "full", byte_range=None) -> tuple[bytes, str]:
        from tg_bridge.client import NotFoundError

        hit = self.media_blobs.get((msg_uid, tier))
        if hit is None:
            raise NotFoundError("not found", code="media_not_found", status_code=404)
        return hit

    async def fetch_media(self, msg_uid: str, *, thread_id: str = "", svr_id: str = "", timeout: float = 120.0):
        self.fetched_calls.append((msg_uid, thread_id, svr_id))
        self.media_blobs[(msg_uid, "full")] = (b"%PDF-1.7 full downloaded document", "application/pdf")
        return {
            "ok": True,
            "status": "ready",
            "msg_uid": msg_uid,
            "filename": "contract_v2.pdf",
            "mime": "application/pdf",
            "size": 33,
        }

    async def send_text(
        self,
        thread_id: str,
        text: str,
        *,
        quote_prefix: str = "",
        mentions=None,
        reply_msg_uid: str = "",
        reply_svr_id: str = "",
    ):
        self._svr_seq += 1
        rec = {
            "thread_id": thread_id,
            "text": text,
            "quote_prefix": quote_prefix,
            "mentions": mentions or [],
            "reply_msg_uid": reply_msg_uid,
            "reply_svr_id": reply_svr_id,
        }
        self.sent_texts.append(rec)
        return {
            "ok": True,
            "thread_id": thread_id,
            "local_id": self._svr_seq,
            "svr_id": str(self._svr_seq),
            "msg_uid": f"{thread_id}:{self._svr_seq}",
            "native_quote": bool(reply_msg_uid or reply_svr_id),
        }

    async def accept_friend(self, **kwargs):
        self.accepted_friends.append(kwargs)
        return {
            "ok": True,
            "status": "accepted",
            "confirmed": True,
            "wxid": kwargs.get("wxid") or "wxid_new_friend",
            "nickname": kwargs.get("nickname") or "新朋友",
            "remark": kwargs.get("remark") or "",
        }

    async def pat_message(self, thread_id: str, *, msg_uid: str = "", svr_id: str = ""):
        self._svr_seq += 1
        self.patted_calls.append({"thread_id": thread_id, "msg_uid": msg_uid, "svr_id": svr_id})
        return {
            "ok": True,
            "patted": True,
            "confirmed": True,
            "thread_id": thread_id,
            "local_id": self._svr_seq,
            "svr_id": str(self._svr_seq),
            "text": "我 拍了拍 爱丽丝",
        }

    async def replace_text(self, thread_id: str, text: str, **kwargs):
        if self.next_replace_error is not None:
            err = self.next_replace_error
            self.next_replace_error = None
            raise err
        self._svr_seq += 1
        self.replaced_calls.append({"thread_id": thread_id, "text": text, **kwargs})
        return {
            "ok": True,
            "replaced": True,
            "thread_id": thread_id,
            "revoked_svr_id": kwargs.get("svr_id") or "",
            "local_id": self._svr_seq,
            "svr_id": str(self._svr_seq),
            "msg_uid": f"{thread_id}:{self._svr_seq}",
        }


async def test_tg_bridge_channels_video_album_mute_and_session_read(tmp_path: Path) -> None:
    from telethon.tl import functions

    from tg_bridge.core import BridgeConfig, BridgeCore
    from tg_bridge.store import Store

    store = Store(tmp_path / "bridge.db")
    store.owner = 10001
    store.link("wxid_alice", -20001, "爱丽丝")
    store.link("10088@chatroom", -20088, "👥 免打扰大群")
    store.link_topic("wxid_topic_peer", -100999999, 77, "话题好友")

    bot = _Stage3Bot()
    user = _Stage3User()
    wx = _Stage3FakeWeChatClient()
    cfg = BridgeConfig(
        tg_api_id=1,
        tg_api_hash="hash",
        tg_bot_token="123:tok",
        data_dir=tmp_path,
        album_window_sec=0.0,
    )
    core = BridgeCore(config=cfg, store=store, wechat=wx, bot=bot, user=user, user_authorized=True)
    core.moments.self_wxid = "wxid_me"

    try:
        # 1. Channels 49/51 playable video inline delivery
        mp4_data = b"\x00\x00\x00\x18ftypmp42" + (b"\x11" * 512)
        wx.channels_blobs[("wxid_alice:10", 0)] = (mp4_data, "video/mp4")
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:10",
                    "thread_id": "wxid_alice",
                    "local_id": 10,
                    "svr_id": "88010",
                    "create_time": 1735000100,
                    "is_sender": False,
                    "sender_id": "wxid_alice",
                    "sender_name": "爱丽丝",
                    "msg_type": "channels",
                    "text": "[视频号] 音乐人阿杰：深夜萨克斯",
                    "channels": {
                        "object_id": "9911",
                        "author": "音乐人阿杰",
                        "title": "深夜萨克斯",
                        "duration_sec": 30.0,
                        "media_kind": "video",
                        "media_items": [
                            {"index": 0, "kind": "video", "duration_sec": 30.0, "width": 720, "height": 1280, "size": len(mp4_data)}
                        ],
                    },
                },
            }
        )
        assert len(bot.sent_files) == 1
        assert bot.sent_files[0]["name"] == "channels.mp4"
        assert bot.sent_files[0]["supports_streaming"] is True
        assert "音乐人阿杰" in (bot.sent_files[0].get("caption") or "")

        # 2. Channels 49/51 multi-image album delivery
        bot.sent_files.clear()
        wx.channels_blobs[("wxid_alice:11", 0)] = (b"\xff\xd8\xff\xd9", "image/jpeg")
        wx.channels_blobs[("wxid_alice:11", 1)] = (b"\xff\xd8\xff\xd9", "image/jpeg")
        await core.handle_event(
            {
                "id": 2,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:11",
                    "thread_id": "wxid_alice",
                    "local_id": 11,
                    "svr_id": "88011",
                    "create_time": 1735000110,
                    "is_sender": False,
                    "sender_id": "wxid_alice",
                    "sender_name": "爱丽丝",
                    "msg_type": "channels",
                    "text": "[视频号] 摄影师：川西秋色",
                    "channels": {
                        "object_id": "9912",
                        "author": "摄影师",
                        "title": "川西秋色",
                        "media_kind": "album",
                        "media_items": [
                            {"index": 0, "kind": "image"},
                            {"index": 1, "kind": "image"},
                        ],
                    },
                },
            }
        )
        assert len(bot.sent_files) == 2

        # 3. Muted group -> silent=True on normal message, silent omitted/False when @me!
        bot.sent_messages.clear()
        await core.handle_event(
            {
                "id": 3,
                "type": "message.created",
                "data": {
                    "msg_uid": "10088@chatroom:1",
                    "thread_id": "10088@chatroom",
                    "is_group": True,
                    "is_muted": True,
                    "local_id": 1,
                    "svr_id": "77001",
                    "is_sender": False,
                    "sender_id": "wxid_alice",
                    "sender_name": "爱丽丝",
                    "msg_type": "text",
                    "text": "普通群消息静默",
                    "mentions": [],
                },
            }
        )
        assert bot.sent_messages[-1].get("silent") is True

        await core.handle_event(
            {
                "id": 4,
                "type": "message.created",
                "data": {
                    "msg_uid": "10088@chatroom:2",
                    "thread_id": "10088@chatroom",
                    "is_group": True,
                    "is_muted": True,
                    "local_id": 2,
                    "svr_id": "77002",
                    "is_sender": False,
                    "sender_id": "wxid_alice",
                    "sender_name": "爱丽丝",
                    "msg_type": "text",
                    "text": "@我 紧急呼叫响铃",
                    "mentions": ["wxid_me"],
                },
            }
        )
        assert not bot.sent_messages[-1].get("silent")

        # 4. session.read -> clears unread badge on groups mode AND forum topics mode!
        await core.handle_event({"id": 5, "type": "session.read", "data": {"thread_id": "wxid_alice", "timestamp": 1735000200}})
        assert user.read_acks == [(-20001, 0, True)]

        store.set_mode("topics")
        await core.handle_event({"id": 6, "type": "session.read", "data": {"thread_id": "wxid_topic_peer", "timestamp": 1735000205}})
        assert any(
            isinstance(req, functions.messages.ReadDiscussionRequest) and req.msg_id == 77
            for req in user.tl_requests
        )
    finally:
        await core.stop()
        store.close()


async def test_tg_bridge_native_quote_friend_accept_media_fetch_pat_and_edit_replace(tmp_path: Path) -> None:
    from tg_bridge.client import WeChatdError
    from tg_bridge.core import (
        FRIEND_REQ_CALLBACK_PREFIX,
        MEDIA_FETCH_CALLBACK_PREFIX,
        BridgeConfig,
        BridgeCore,
    )
    from tg_bridge.store import Store

    store = Store(tmp_path / "bridge2.db")
    store.owner = 10001
    store.link("wxid_alice", -20001, "爱丽丝")

    bot = _Stage3Bot()
    user = _Stage3User()
    wx = _Stage3FakeWeChatClient()
    cfg = BridgeConfig(
        tg_api_id=1,
        tg_api_hash="hash",
        tg_bot_token="123:tok",
        data_dir=tmp_path,
        recall_notice_ttl_sec=0.0,
    )
    core = BridgeCore(config=cfg, store=store, wechat=wx, bot=bot, user=user, user_authorized=True)

    try:
        # Incoming message from Alice so we have a mapped tg_msg_id to reply to & pat
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:50",
                    "thread_id": "wxid_alice",
                    "local_id": 50,
                    "svr_id": "99050",
                    "is_sender": False,
                    "sender_id": "wxid_alice",
                    "sender_name": "爱丽丝",
                    "msg_type": "text",
                    "text": "周三一起吃饭吗？",
                },
            }
        )
        alice_tg_msg_id = bot.sent_messages[-1]["id"]

        # 1. Outgoing TG reply passes reply_msg_uid & reply_svr_id + fallback quote_prefix!
        out = await core.handle_tg_outgoing(
            tg_chat=-20001,
            tg_msg_id=301,
            text="好呀，晚上见",
            reply_to_msg_id=alice_tg_msg_id,
            side="user",
        )
        assert out is not None
        assert wx.sent_texts[-1]["reply_msg_uid"] == "wxid_alice:50"
        assert wx.sent_texts[-1]["reply_svr_id"] == "99050"
        assert "周三一起吃饭吗" in wx.sent_texts[-1]["quote_prefix"]

        # 2. Spurious MessageEdited with identical text (e.g. TG link preview) is ignored!
        ig = await core.handle_tg_edit(
            tg_chat=-20001,
            tg_msg_id=301,
            new_text="好呀，晚上见",
            reply_to_msg_id=alice_tg_msg_id,
            side="user",
        )
        assert ig["status"] == "unchanged"
        assert wx.replaced_calls == []

        # 3. Genuine MessageEdited -> atomic replace_text & remaps tg_msg_id=301 to new svr_id for 2nd edit!
        rep1 = await core.handle_tg_edit(
            tg_chat=-20001,
            tg_msg_id=301,
            new_text="好呀，改到周四晚上见",
            reply_to_msg_id=alice_tg_msg_id,
            side="user",
        )
        assert rep1["status"] == "replaced"
        assert len(wx.replaced_calls) == 1
        assert wx.replaced_calls[0]["text"] == "好呀，改到周四晚上见"
        assert wx.replaced_calls[0]["reply_msg_uid"] == "wxid_alice:50"
        new_svr_after_edit1 = rep1["svr_id"]
        assert store.wx_entry_for_tg(-20001, 301, side="user")[2] == new_svr_after_edit1

        # Expired recall window on edit -> sends clear warning notice
        wx.next_replace_error = WeChatdError("expired", code="recall_window_expired", status_code=400)
        rep_exp = await core.handle_tg_edit(
            tg_chat=-20001,
            tg_msg_id=301,
            new_text="超时后再改",
            side="user",
        )
        assert rep_exp["status"] == "failed"
        assert any("撤回时限" in m["text"] for m in bot.sent_messages)

        # 4. Active Pat via `/pat` command AND via `👋` Emoji Reaction
        pat_res = await core.handle_pat_command(
            tg_chat=-20001,
            cmd_msg_id=305,
            reply_to_msg_id=alice_tg_msg_id,
            side="user",
        )
        assert pat_res["status"] == "patted"
        assert wx.patted_calls[-1]["msg_uid"] == "wxid_alice:50"

        react_res = await core.handle_tg_reaction(
            tg_chat=-20001,
            tg_msg_id=alice_tg_msg_id,
            emoji="👋",
            sender_id=10001,
        )
        assert react_res["status"] == "patted"
        assert len(wx.patted_calls) == 2
        # Duplicate 👋 reaction on the same message is ignored
        react_dup = await core.handle_tg_reaction(
            tg_chat=-20001,
            tg_msg_id=alice_tg_msg_id,
            emoji="👋",
            sender_id=10001,
        )
        assert react_dup["status"] == "duplicate"

        # 5. Unlanded file fallback gets `[📥 让微信下载并回传]` button -> triggers fetch_media & delivers PDF!
        await core.handle_event(
            {
                "id": 2,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:60",
                    "thread_id": "wxid_alice",
                    "local_id": 60,
                    "svr_id": "99060",
                    "is_sender": False,
                    "sender_id": "wxid_alice",
                    "sender_name": "爱丽丝",
                    "msg_type": "file",
                    "text": "contract_v2.pdf",
                    "media": {
                        "available": False,
                        "has_thumb": False,
                        "filename": "contract_v2.pdf",
                        "mime": "application/pdf",
                        "size": 73400320,
                    },
                },
            }
        )
        fb_msg = bot.sent_messages[-1]
        assert fb_msg.get("buttons") is not None
        btn0 = fb_msg["buttons"][0][0]
        cb_data = getattr(btn0, "data", None) or btn0.type.data
        assert cb_data.decode().startswith(MEDIA_FETCH_CALLBACK_PREFIX)

        bot.sent_files.clear()
        mf_cb = await core.handle_media_fetch_callback(
            cb_data,
            sender_id=10001,
            chat_id=-20001,
            msg_id=fb_msg["id"],
        )
        assert mf_cb["status"] == "delivered"
        assert wx.fetched_calls == [("wxid_alice:60", "wxid_alice", "99060")]
        assert len(bot.sent_files) == 1
        assert bot.sent_files[0]["name"] == "contract_v2.pdf"

        # 6. Friend request SSE -> private Bot card -> `[✏️ 通过并设备注]` -> owner replies remark -> accepted!
        await core.handle_event(
            {
                "id": 3,
                "type": "friend_request.created",
                "data": {
                    "request_id": "fr_abc123",
                    "wxid": "wxid_chen88",
                    "alias": "chen88",
                    "nickname": "陈明",
                    "greeting": "你好，大会认识的",
                    "scene": 30,
                    "scene_label": "扫一扫",
                    "region": "浙江 杭州",
                    "avatar_url": "",
                },
            }
        )
        fr_card = bot.sent_messages[-1]
        assert fr_card["chat_id"] == 10001
        assert "陈明" in fr_card["text"]
        assert "扫一扫" in fr_card["text"]
        assert "/accept" not in fr_card["text"]
        rmk_btn = fr_card["buttons"][0][1]
        rmk_btn_data = getattr(rmk_btn, "data", None) or rmk_btn.type.data
        assert rmk_btn_data.decode().startswith(FRIEND_REQ_CALLBACK_PREFIX)

        prompt_res = await core.handle_friend_request_callback(
            rmk_btn_data,
            sender_id=10001,
            chat_id=10001,
            msg_id=fr_card["id"],
        )
        assert prompt_res["status"] == "awaiting_remark"

        handled_rmk = await core.handle_private_friend_remark_input(
            sender_id=10001,
            chat_id=10001,
            text="陈明-架构师",
        )
        assert handled_rmk is True
        assert len(wx.accepted_friends) == 1
        assert wx.accepted_friends[0]["request_id"] == "fr_abc123"
        assert wx.accepted_friends[0]["remark"] == "陈明-架构师"

        # 7. Removed `/accept` command is absent & `/pat` dispatch still works
        from tg_bridge.commands import GROUP_BOT_COMMANDS, HELP_TEXT, PRIVATE_BOT_COMMANDS

        assert "accept" not in {c for c, _ in PRIVATE_BOT_COMMANDS}
        assert "accept" not in {c for c, _ in GROUP_BOT_COMMANDS}
        assert "/accept" not in HELP_TEXT
        cmd_reply = await core.commands.handle_command(
            text="/accept fr_cmd999 周总-合作",
            chat_id=10001,
            sender_id=10001,
            is_private=True,
        )
        assert cmd_reply is None

        pat_cmd_reply = await core.commands.handle_command(
            text="/pat",
            chat_id=-20001,
            sender_id=10001,
            is_private=False,
            cmd_msg_id=399,
            reply_to_msg_id=alice_tg_msg_id,
        )
        assert pat_cmd_reply == "patted"
    finally:
        await core.stop()
        store.close()


async def test_wechatd_client_to_server_http_wire_contracts(tmp_path: Path) -> None:
    """Verify real WeChatdClient <-> WeChatdServer HTTP contracts for all new endpoints."""
    from tg_bridge.client import WeChatdClient
    from wechat_box.server import WeChatdServer
    from wechat_box.ui_queue import UIQueue
    from wechat_box.x11_input import JitterConfig

    chan_mp4 = tmp_path / "wire_ch.mp4"
    chan_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42WIRE")
    fetched_doc = tmp_path / "wire_doc.zip"
    fetched_doc.write_bytes(b"PK\x03\x04WIREZIP")

    class _WireWatcher:
        is_ready = True
        self_wxid = "wxid_self"
        self_nickname = "我"

        def resolve_contact_target(self, thread_id: str):
            return {"thread_id": thread_id, "search_term": "爱丽丝", "expected_titles": ["爱丽丝"], "is_group": False}

        def get_max_local_id(self, thread_id: str) -> int:
            return 10

        def inspect_target_message(self, thread_id: str, *, msg_uid: str = "", svr_id: str = ""):
            return {
                "local_id": 9,
                "svr_id": "9009",
                "msg_uid": f"{thread_id}:9",
                "msg_type": "text",
                "is_outbound": False,
                "sender_id": thread_id,
                "sender_name": "爱丽丝",
                "text": "在吗",
                "filename": "",
                "side_offset": 0,
                "total_offset": 1,
            }

        def inspect_revocable_message(self, thread_id: str, *, msg_uid: str = "", svr_id: str = ""):
            return {
                "eligible": True,
                "reason": "",
                "local_id": 10,
                "svr_id": "9010",
                "msg_type": "text",
                "text": "旧文本",
                "outbound_offset": 0,
                "total_offset": 0,
            }

        async def wait_for_revoke_confirm(self, *args, **kwargs):
            return {"confirmed": True, "local_id": 10, "svr_id": "9010"}

        async def wait_for_outbound_message(self, thread_id: str, after_local_id: int, timeout: float = 8.0):
            return {"local_id": after_local_id + 1, "svr_id": "9011", "msg_uid": f"{thread_id}:{after_local_id + 1}"}

        async def wait_for_pat_confirm(self, *args, **kwargs):
            return {"confirmed": True, "local_id": 12, "svr_id": "9012", "text": "我 拍了拍 爱丽丝"}

        def find_friend_contact(self, wxid: str = "", *, nickname: str = ""):
            return {"wxid": wxid or "wxid_wire", "nickname": nickname or "测试好友", "remark": ""}

        async def wait_for_media_landing(self, *args, **kwargs):
            return {
                "path": fetched_doc,
                "filename": "wire_doc.zip",
                "mime": "application/zip",
                "size": fetched_doc.stat().st_size,
                "is_dat": False,
            }

        async def resolve_channels_media(self, msg_uid: str, index: int = 0, *, tier: str = "full"):
            return {
                "path": chan_mp4,
                "filename": "wire_ch.mp4",
                "mime": "video/mp4",
                "size": chan_mp4.stat().st_size,
                "is_dat": False,
            }

    tree = _build_stage2_chat_tree("爱丽丝", incoming_bubbles=["在吗"], outgoing_bubbles=["旧文本"])
    atspi = _Stage2Atspi(tree)
    atspi.on_click = lambda _n: setattr(atspi, "root", tree)

    def _on_x11(op: str, val: object) -> None:
        if op == "click" and isinstance(val, tuple) and val[2] == 3:
            atspi.root = _build_stage2_chat_tree(
                "爱丽丝",
                incoming_bubbles=["在吗"],
                outgoing_bubbles=["旧文本"],
                popup_items=["引用", "拍一拍", "撤回"],
            )

    ui = UIQueue(
        atspi=atspi,
        x11=_Stage2X11(on_event=_on_x11),
        watcher=_WireWatcher(),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
    )
    server = WeChatdServer(
        token="wire-secret",
        watcher=ui._watcher,
        ui_queue=ui,
        atspi=atspi,
        host="127.0.0.1",
        port=0,
        staging_dir=tmp_path / "staging",
    )
    await server.start()
    try:
        async with WeChatdClient(base_url=f"http://127.0.0.1:{server.bound_port}", token="wire-secret") as client:
            ch_raw, ch_mime = await client.channels_media("wxid_alice:5", 0)
            assert ch_mime == "video/mp4"
            assert ch_raw == b"\x00\x00\x00\x18ftypmp42WIRE"

            mf = await client.fetch_media("wxid_alice:9", thread_id="wxid_alice", timeout=5.0)
            assert mf["status"] == "ready"
            assert mf["filename"] == "wire_doc.zip"

            st = await client.send_text("wxid_alice", "收到", reply_msg_uid="wxid_alice:9")
            assert st["native_quote"] is True

            pt = await client.pat_message("wxid_alice", msg_uid="wxid_alice:9")
            assert pt["patted"] is True

            rp = await client.replace_text("wxid_alice", "改后文本", msg_uid="wxid_alice:10")
            assert rp["replaced"] is True

            af = await client.accept_friend(wxid="wxid_wire", nickname="测试好友")
            assert af["status"] == "already_accepted"
    finally:
        await server.stop()


async def test_security_and_fallback_mutation_guards(tmp_path: Path) -> None:
    """Guard non-owner callbacks, wrong-stranger friend accept abort, thumb-fallback fetch, and TOML config."""
    import pytest

    from tg_bridge.core import (
        FRIEND_REQ_CALLBACK_PREFIX,
        MEDIA_FETCH_CALLBACK_PREFIX,
        BridgeConfig,
        BridgeCore,
        load_config,
    )
    from tg_bridge.store import Store
    from wechat_box.atspi_tree import AtspiNode
    from wechat_box.ui_queue import UIQueue, UIQueueError
    from wechat_box.x11_input import JitterConfig

    # 1. config.example.toml loads all new switches cleanly via load_config
    repo_root = Path(__file__).resolve().parent.parent
    cfg = load_config(
        env={"TG_API_ID": "12345", "TG_API_HASH": "abcdef", "TG_BOT_TOKEN": "111:tok"},
        dotenv_path=tmp_path / "nonexistent.env",
        toml_path=repo_root / "config.example.toml",
    )
    assert cfg.channels_video_inline is True
    assert cfg.channels_max_inline_mb == 50
    assert cfg.sync_wechat_mute is True
    assert cfg.sync_read_to_tg is True
    assert cfg.native_quote_reply is True
    assert cfg.auto_replace_on_edit is True
    assert cfg.pat_on_reaction is True

    # 2. UIQueue.accept_friend_request strictly refuses to click another stranger's '接受' button!
    wrong_stranger_tree = AtspiNode(
        role="application",
        name="wechat",
        bounds=(0, 0, 1280, 800),
        children=[
            AtspiNode(role="push button", name="微信", bounds=(12, 80, 40, 40), actions=["click"]),
            AtspiNode(role="push button", name="通讯录", bounds=(12, 140, 40, 40), actions=["click"]),
            AtspiNode(role="list item", name="新的朋友", bounds=(90, 110, 200, 40), actions=["click"]),
            AtspiNode(
                role="panel",
                name="新的朋友列表",
                bounds=(350, 80, 860, 640),
                children=[
                    AtspiNode(role="label", name="陌生人李四", text="陌生人李四", bounds=(410, 130, 120, 24)),
                    AtspiNode(role="push button", name="接受", text="接受", bounds=(1060, 136, 72, 32), actions=["click"]),
                ],
            ),
        ],
    )
    atspi = _Stage2Atspi(wrong_stranger_tree)
    ui = UIQueue(
        atspi=atspi,
        x11=_Stage2X11(),
        watcher=type("_W", (), {"find_friend_contact": lambda *a, **k: None})(),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
    )
    with pytest.raises(UIQueueError) as exc_info:
        await ui.accept_friend_request(wxid="wxid_chen", nickname="陈明")
    assert exc_info.value.code == "friend_accept_ui_failed"
    assert "接受" not in atspi.clicked

    # 3. Non-owner forbidden checks + Channels CDN 404 fallback + has_thumb=True media fetch button
    store = Store(tmp_path / "guard.db")
    store.owner = 10001
    store.link("wxid_alice", -20001, "爱丽丝")
    bot = _Stage3Bot()
    wx = _Stage3FakeWeChatClient()
    core = BridgeCore(
        config=BridgeConfig(tg_api_id=1, tg_api_hash="h", tg_bot_token="1:t", data_dir=tmp_path),
        store=store,
        wechat=wx,
        bot=bot,
    )
    try:
        # Channels CDN 404 gracefully falls back to HTML text card
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:70",
                    "thread_id": "wxid_alice",
                    "local_id": 70,
                    "svr_id": "77070",
                    "is_sender": False,
                    "sender_id": "wxid_alice",
                    "sender_name": "爱丽丝",
                    "msg_type": "channels",
                    "text": "[视频号] 过期作品",
                    "channels": {
                        "author": "博主",
                        "title": "过期作品",
                        "media_kind": "video",
                        "media_items": [{"index": 0, "kind": "video", "size": 1024}],
                    },
                },
            }
        )
        assert any("过期作品" in m["text"] for m in bot.sent_messages)

        # Thumbnail-only oversized video gets `[📥 让微信下载并回传]` button on the thumbnail photo message
        wx.media_blobs[("wxid_alice:71", "thumb")] = (b"\xff\xd8\xff\xd9", "image/jpeg")
        await core.handle_event(
            {
                "id": 2,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:71",
                    "thread_id": "wxid_alice",
                    "local_id": 71,
                    "svr_id": "77071",
                    "is_sender": False,
                    "sender_id": "wxid_alice",
                    "sender_name": "爱丽丝",
                    "msg_type": "video",
                    "media": {"available": False, "has_thumb": True, "filename": "hd_clip.mp4", "size": 83886080},
                },
            }
        )
        thumb_sent = bot.sent_files[-1]
        assert thumb_sent.get("buttons") is not None

        # Non-owner (99999 != 10001) rejected across wxmf:, wxfr:, and 👋 reaction
        forb_mf = await core.handle_media_fetch_callback(
            f"{MEDIA_FETCH_CALLBACK_PREFIX}run",
            sender_id=99999,
            chat_id=-20001,
            msg_id=thumb_sent["id"],
        )
        assert forb_mf["status"] == "forbidden"
        assert wx.fetched_calls == []

        forb_fr = await core.handle_friend_request_callback(
            f"{FRIEND_REQ_CALLBACK_PREFIX}ok:abcd",
            sender_id=99999,
            chat_id=10001,
            msg_id=1,
        )
        assert forb_fr["status"] == "forbidden"
        assert wx.accepted_friends == []

        forb_pat = await core.handle_tg_reaction(
            tg_chat=-20001,
            tg_msg_id=thumb_sent["id"],
            emoji="👋",
            sender_id=99999,
        )
        assert forb_pat["status"] == "forbidden"
        assert wx.patted_calls == []
    finally:
        await core.stop()
        store.close()


async def test_basic_group_dual_id_quote_reply_and_no_bot_name_leak(tmp_path: Path) -> None:
    """Basic Groups have independent bot/user msg_id spaces; replies must resolve native WeChat quote & real sender."""
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from telethon.tl import types as tl_types

    from tg_bridge.core import BridgeConfig, BridgeCore
    from tg_bridge.store import Store

    store = Store(tmp_path / "basic_group_quote.db")
    store.owner = 10001
    store.link("wxid_baozi", -5001, "宝子")
    store.link("room_team@chatroom", -5002, "研发群")

    bot = _Stage3Bot()
    bot._me_id = 777777  # type: ignore[attr-defined]

    async def _bot_get_me():
        return SimpleNamespace(id=777777, first_name="WeChat", bot=True)

    bot.get_me = _bot_get_me  # type: ignore[method-assign]
    user = _Stage3User()
    wx = _Stage3FakeWeChatClient()
    cfg = BridgeConfig(
        tg_api_id=1,
        tg_api_hash="hash",
        tg_bot_token="777777:tok",
        data_dir=tmp_path,
        recall_notice_ttl_sec=0.0,
    )
    core = BridgeCore(config=cfg, store=store, wechat=wx, bot=bot, user=user, user_authorized=True)

    try:
        ts1 = 1735689780
        ts2 = 1735689840

        # Override fake bot.send_message to return Telethon-like messages with `.date` and `.message`
        orig_send = bot.send_message

        async def _send_with_meta(chat_id: int, text: str, **kwargs):
            res = await orig_send(chat_id, text, **kwargs)
            plain = text.replace("<b>", "").replace("</b>", "")
            return SimpleNamespace(
                id=res.id,
                chat_id=chat_id,
                message=plain,
                raw_text=plain,
                date=datetime.fromtimestamp(ts1 if "有时候我妈叫我" in plain else ts2, tz=UTC),
            )

        bot.send_message = _send_with_meta  # type: ignore[method-assign]

        # 1. Incoming multiline DM from 宝子 in Basic Group -5001 (bot msg_id=1)
        # Simulate user receiving the incoming bot message BEFORE _record_tg_msg writes (race condition!)
        msg_text_1 = "有时候我妈叫我\n工作的事情上多多关心我弟啥的"
        early_user_msg = SimpleNamespace(
            id=98765,
            message=msg_text_1,
            raw_text=msg_text_1,
            date=datetime.fromtimestamp(ts1, tz=UTC),
            sender_id=777777,
        )
        assert core.mirror_basic_group_message(early_user_msg, tg_chat=-5001, side="user", expected_sender_kind="bot") is False

        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_baozi:101",
                    "thread_id": "wxid_baozi",
                    "local_id": 101,
                    "svr_id": "99101",
                    "is_sender": False,
                    "sender_id": "wxid_baozi",
                    "sender_name": "宝子",
                    "msg_type": "text",
                    "text": msg_text_1,
                },
            }
        )
        # Pending Basic Group mirror was flushed into msgmap(side="user") and side-scoped snippets!
        assert store.wx_entry_for_tg(-5001, 98765, side="user") == ("wxid_baozi", "wxid_baozi:101", "99101")

        # 2. Second message WITHOUT real-time mirror AND after RAM snippet cache cleared (simulates restart!)
        msg_text_2 = "有好的工作也要记得带我弟"
        await core.handle_event(
            {
                "id": 2,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_baozi:102",
                    "thread_id": "wxid_baozi",
                    "local_id": 102,
                    "svr_id": "99102",
                    "is_sender": False,
                    "sender_id": "wxid_baozi",
                    "sender_name": "宝子",
                    "msg_type": "text",
                    "text": msg_text_2,
                },
            }
        )
        core._msg_snippets.clear()
        core._msg_snippets_by_side.clear()

        # User replies in Basic Group using user's own msg_id (98766 != bot's msg_id 2)
        bot_sender_obj = SimpleNamespace(id=777777, first_name="WeChat", bot=True)
        replied_user_view = SimpleNamespace(
            id=98766,
            message=msg_text_2,
            raw_text=msg_text_2,
            date=datetime.fromtimestamp(ts2, tz=UTC),
            sender_id=777777,
            sender=bot_sender_obj,
            out=False,
            entities=[],
        )

        class _FakeReplyEvent:
            def __init__(self, chat_id: int, msg_id: int, text: str, reply_to_id: int, replied_msg):
                self.chat_id = chat_id
                self.sender_id = 10001
                self._replied = replied_msg
                self.message = SimpleNamespace(
                    id=msg_id,
                    raw_text=text,
                    message=text,
                    sender_id=10001,
                    date=datetime.fromtimestamp(ts2 + 30, tz=UTC),
                    reply_to=SimpleNamespace(reply_to_msg_id=reply_to_id, forum_topic=False),
                    action=None,
                    fwd_from=None,
                    grouped_id=None,
                )

            async def get_reply_message(self):
                return self._replied

        ev_dm = _FakeReplyEvent(-5001, 98767, "这个咋关心", 98766, replied_user_view)
        res_dm = await core.handle_telethon_outgoing_event(ev_dm, via_bot=False)
        assert res_dm is not None
        last_dm = wx.sent_texts[-1]
        # On-demand fingerprint lookup resolved native WeChat quote target!
        assert last_dm["reply_msg_uid"] == "wxid_baozi:102"
        assert last_dm["reply_svr_id"] == "99102"
        # Fallback quote prefix uses real contact name "宝子" and NEVER bot's name "WeChat"!
        assert last_dm["quote_prefix"].startswith("「宝子：有好的工作也要记得带我弟」")
        assert "WeChat" not in last_dm["quote_prefix"]

        # 3. Unmapped group message delivered by Bot (with bold sender header) -> extracts real sender, never "WeChat"
        group_replied = SimpleNamespace(
            id=99001,
            message="张三\n明早十点评审",
            raw_text="张三\n明早十点评审",
            date=datetime.fromtimestamp(ts2 - 3600, tz=UTC),
            sender_id=777777,
            sender=bot_sender_obj,
            out=False,
            entities=[tl_types.MessageEntityBold(offset=0, length=2)],
        )
        ev_grp = _FakeReplyEvent(-5002, 99002, "收到", 99001, group_replied)
        res_grp = await core.handle_telethon_outgoing_event(ev_grp, via_bot=False)
        assert res_grp is not None
        last_grp = wx.sent_texts[-1]
        assert last_grp["reply_msg_uid"] == ""
        assert last_grp["quote_prefix"].startswith("「张三：明早十点评审」")
        assert "WeChat" not in last_grp["quote_prefix"]
    finally:
        await core.stop()
        store.close()


async def test_ui_queue_native_quote_full_width_multiline_row() -> None:
    """WeChat 4.x full-width QListView rows with multiline text activate native '引用' without falling back."""
    from wechat_box.atspi_tree import AtspiNode
    from wechat_box.ui_queue import UIQueue
    from wechat_box.x11_input import JitterConfig

    target_text = "有时候我妈叫我\n工作的事情上多多关心我弟啥的"

    class _FullWidthQuoteWatcher:
        self_nickname = "我"

        def resolve_contact_target(self, thread_id: str):
            return {"thread_id": thread_id, "search_term": "宝子", "expected_titles": ["宝子"], "is_group": False}

        def get_max_local_id(self, thread_id: str) -> int:
            return 20

        def inspect_target_message(self, thread_id: str, *, msg_uid: str = "", svr_id: str = ""):
            return {
                "local_id": 19,
                "svr_id": "9019",
                "msg_uid": f"{thread_id}:19",
                "msg_type": "text",
                "is_outbound": False,
                "sender_id": thread_id,
                "sender_name": "宝子",
                "sender_aliases": ["宝子"],
                "text": target_text,
                "filename": "",
                "side_offset": 1,
                "total_offset": 1,
            }

        def list_recent_messages_window(self, thread_id: str, *, min_local_id: int, context_before: int = 4, limit: int = 80):
            return [
                {
                    "local_id": 19,
                    "msg_type": "text",
                    "is_outbound": False,
                    "sender_name": "宝子",
                    "sender_aliases": ["宝子"],
                    "text": target_text,
                },
                {
                    "local_id": 20,
                    "msg_type": "text",
                    "is_outbound": False,
                    "sender_name": "宝子",
                    "sender_aliases": ["宝子"],
                    "text": "有好的工作也要记得带我弟",
                },
            ]

        async def wait_for_outbound_message(self, thread_id: str, after_local_id: int, timeout: float = 8.0):
            return {"local_id": after_local_id + 1, "svr_id": "9021", "msg_uid": f"{thread_id}:{after_local_id + 1}"}

    def _build_full_width_tree(popup_items: list[str] | None = None) -> AtspiNode:
        msg_list = AtspiNode(
            role="list",
            name="消息",
            bounds=(320, 70, 960, 510),
            children=[
                AtspiNode(
                    role="list item",
                    name="宝子 有时候我妈叫我 工作的事情上多多关心我弟啥的",
                    bounds=(320, 320, 960, 72),
                ),
                AtspiNode(
                    role="list item",
                    name="宝子 有好的工作也要记得带我弟",
                    bounds=(320, 400, 960, 56),
                ),
            ],
        )
        frame = AtspiNode(
            role="frame",
            name="WeChat",
            bounds=(0, 0, 1280, 800),
            children=[
                AtspiNode(role="label", name="宝子", bounds=(360, 20, 180, 30)),
                msg_list,
                AtspiNode(role="text", name="输入", bounds=(360, 620, 840, 120), states=frozenset({"visible", "showing", "editable"})),
                AtspiNode(role="push button", name="发送(S)", bounds=(1160, 750, 90, 32)),
            ],
        )
        children = [frame]
        if popup_items:
            children.append(
                AtspiNode(
                    role="popup menu",
                    name="Menu",
                    bounds=(430, 350, 130, 32 * len(popup_items)),
                    children=[
                        AtspiNode(role="menu item", name=lbl, bounds=(435, 354 + idx * 28, 120, 24))
                        for idx, lbl in enumerate(popup_items)
                    ],
                )
            )
        return AtspiNode(role="application", name="wechat", bounds=(0, 0, 1280, 800), children=children)

    base_tree = _build_full_width_tree()
    menu_tree = _build_full_width_tree(popup_items=["复制", "引用", "转发"])
    atspi = _Stage2Atspi(base_tree)
    right_clicks: list[tuple[int, int]] = []

    def _on_x11(op: str, val: object) -> None:
        if op == "click" and isinstance(val, tuple) and val[2] == 3:
            right_clicks.append((val[0], val[1]))
            # Only open menu when clicking inside row 19's y-range [320, 392]
            if 320 <= val[1] <= 392:
                atspi.root = menu_tree

    atspi.on_click = lambda node: setattr(atspi, "root", base_tree) if node.display_text == "引用" else None
    x11 = _Stage2X11(on_event=_on_x11)
    ui = UIQueue(
        atspi=atspi,
        x11=x11,
        watcher=_FullWidthQuoteWatcher(),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
    )

    res = await ui.send_text(
        "wxid_baozi",
        "这个咋关心",
        quote_prefix="「宝子：有时候我妈叫我 工作的事情上多多关心我弟啥的」\n- - - - - - - - - - - - - - -\n",
        reply_msg_uid="wxid_baozi:19",
    )
    assert res["ok"] is True
    assert res["native_quote"] is True
    assert len(right_clicks) == 1
    assert 320 <= right_clicks[0][1] <= 392
    assert "引用" in atspi.clicked
    assert x11.pasted_texts == ["这个咋关心"]


async def test_wechatd_unreachable_friendly_notices(tmp_path: Path) -> None:
    """Missing UDS / wechatd ConnectError produces friendly notices instead of unhandled exceptions."""
    import httpx

    from tg_bridge.client import is_wechatd_unreachable_error
    from tg_bridge.core import BridgeConfig, BridgeCore
    from tg_bridge.login import WX_AUTH_CALLBACK_PREFIX
    from tg_bridge.store import Store

    conn_err = httpx.ConnectError("[Errno 2] No such file or directory")
    assert is_wechatd_unreachable_error(conn_err) is True

    store = Store(tmp_path / "unreach.db")
    store.owner = 10001
    store.link("wxid_alice", -20001, "爱丽丝")

    bot = _Stage3Bot()
    user = _Stage3User()

    class _DownWeChat(_Stage3FakeWeChatClient):
        async def auth_login(self, *, allow_qr: bool = True, force_qr: bool = False):
            raise conn_err

        async def auth_screen(self) -> bytes:
            raise conn_err

        async def status(self):
            raise conn_err

        async def send_text(self, *args, **kwargs):
            raise conn_err

    cfg = BridgeConfig(
        tg_api_id=1,
        tg_api_hash="hash",
        tg_bot_token="123:tok",
        data_dir=tmp_path,
        recall_notice_ttl_sec=0.0,
    )
    core = BridgeCore(config=cfg, store=store, wechat=_DownWeChat(), bot=bot, user=user, user_authorized=True)
    try:
        cb_manual = await core.wx_login.handle_callback(
            f"{WX_AUTH_CALLBACK_PREFIX}manual",
            sender_id=10001,
            chat_id=10001,
            msg_id=10,
        )
        assert cb_manual["status"] == "wechatd_unavailable"
        assert cb_manual["alert"] is True
        assert "wechat-box" in cb_manual["toast"]
        assert "无法连接到 wechat-box" in bot.sent_messages[-1]["text"]

        cb_screen = await core.wx_login.handle_callback(
            f"{WX_AUTH_CALLBACK_PREFIX}screen",
            sender_id=10001,
            chat_id=10001,
            msg_id=11,
        )
        assert cb_screen["status"] == "wechatd_unavailable"
        assert cb_screen["alert"] is True
        assert "wechat-box" in cb_screen["toast"]

        await core.commands.handle_command(
            text="/screen",
            chat_id=10001,
            sender_id=10001,
            topic_id=0,
            is_private=True,
            is_forum=False,
        )
        assert "无法连接到 wechat-box" in bot.sent_messages[-1]["text"]

        await core.commands.handle_command(
            text="/status",
            chat_id=10001,
            sender_id=10001,
            topic_id=0,
            is_private=True,
            is_forum=False,
        )
        assert "未连接" in bot.sent_messages[-1]["text"]
        assert "Errno 2" not in bot.sent_messages[-1]["text"]

        out = await core.handle_tg_outgoing(tg_chat=-20001, tg_msg_id=501, text="hello", side="user")
        assert out is None
        assert "无法连接到 wechat-box" in bot.sent_messages[-1]["text"]
    finally:
        await core.stop()
        store.close()




