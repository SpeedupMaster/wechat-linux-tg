"""Regression & E2E tests for WeChat 4.x Channels (`49/51` `<finderFeed>`) video extraction & key recovery.

Reproduces the real-world WeChat 4.x failure where:
1. `49/51` `<finderFeed>` chat XML omits `<decodeKey>`, uses float `<width>720.0</width>` / `<height>1280.0</height>`,
   puts cover under `<fullCoverUrl>`, and has `<title>当前微信版本不支持展示该内容，请升级至最新版本。</title>`.
2. Tencent CDN (`wxapp.tc.qq.com/251/20302/stodownload`) returns HTTP 200 with `X-encflag: 1`, `X-enclen: 131072`
   (first 128 KiB XORed with `Isaac64(decode_key)`).
3. Zero-injection recovery reads `decode_key` from `/proc/<pid>/mem` of `WeChatAppEx` / `wechat` (passively first,
   then by clicking the Channels card bubble in `UIQueue` to trigger `GetFinderObject` / `finderH5ExtTransfer` and
   immediately closing the standalone `视频号` viewer window once cryptographically verified against the MP4 header).
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest
from aiohttp import web

from tg_bridge.client import WeChatdClient
from tg_bridge.core import BridgeConfig, BridgeCore
from tg_bridge.store import Store
from wechat_box.atspi_tree import AtspiNode
from wechat_box.db_watcher import DBWatcher
from wechat_box.parser import parse_wcdb_message
from wechat_box.server import WeChatdServer
from wechat_box.sns import decrypt_sns_media_bytes, isaac64_keystream, xor_keystream
from wechat_box.sqlcipher_pool import SQLCipherPool
from wechat_box.ui_queue import UIQueue
from wechat_box.x11_input import JitterConfig


def _init_plain_db(path: Path, setup_sql: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.executescript(setup_sql)
    conn.commit()
    conn.close()


def _md5_table(thread_id: str) -> str:
    return f"Msg_{hashlib.md5(thread_id.encode('utf-8')).hexdigest()}"


def _write_fake_proc_pid(
    proc_root: Path,
    pid: int,
    *,
    cmdline: list[str],
    comm: str,
    mem_payload: bytes,
    base_addr: int = 0x7F0000000000,
) -> None:
    pdir = proc_root / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "comm").write_text(f"{comm}\n", encoding="utf-8")
    (pdir / "cmdline").write_bytes(b"\x00".join(s.encode("utf-8") for s in cmdline) + b"\x00")
    end_addr = base_addr + max(4096, ((len(mem_payload) + 4095) // 4096) * 4096)
    maps_line = f"{base_addr:x}-{end_addr:x} rw-p 00000000 00:00 0 [anon:v8-heap]\n"
    (pdir / "maps").write_text(maps_line, encoding="utf-8")

    # Sparse/offset-less test simulation or real seekable file at base_addr?
    # Note: `/proc/<pid>/mem` seeks to `base_addr`; on Windows/Linux temp files, choosing a small
    # valid candidate address like `0x20000` avoids multi-terabyte sparse files on filesystems!
    assert base_addr <= 16 * 1024 * 1024
    with (pdir / "mem").open("wb") as fh:
        fh.seek(base_addr)
        fh.write(mem_payload)
        if fh.tell() < end_addr:
            fh.seek(end_addr - 1)
            fh.write(b"\x00")


def test_parse_real_wechat4_channels_xml_float_dims_fullcover_and_upgrade_title() -> None:
    real_xml = """<msg>
    <appmsg appid="" sdkver="0">
        <title>当前微信版本不支持展示该内容，请升级至最新版本。</title>
        <type>51</type>
        <url>https://support.weixin.qq.com/security/readtemplate?t=w_security_center_website/upgrade</url>
        <finderFeed>
            <objectId>14264358459626428566</objectId>
            <objectNonceId>8046877030770906689_0_0_0_0_0</objectNonceId>
            <feedType>4</feedType>
            <nickname>小一二爱布布</nickname>
            <username>v2_060000231003b20faec8@finder</username>
            <desc></desc>
            <mediaCount>1</mediaCount>
            <mediaList>
                <media>
                    <mediaType>4</mediaType>
                    <url><![CDATA[http://wxapp.tc.qq.com/251/20302/stodownload?encfilekey=2fG3V4WwQPkDtaMzAUmKo2hNQkfuiaJMk&hy=SZ&idx=1&m=2a63ca79a820b0b573eb9b134f900cdd&uzid=7b5d4&token=tok1&svrbypass=AAuL%2FQsFAAAB%3D&svrnonce=1798651531]]></url>
                    <thumbUrl />
                    <fullCoverUrl><![CDATA[http://wxapp.tc.qq.com/251/20304/stodownload?encfilekey=cov1&m=7522250b4d15e5df866bf23da9f117d6&token=ctok1]]></fullCoverUrl>
                    <width>720.0</width>
                    <height>1280.0</height>
                    <videoPlayDuration>8</videoPlayDuration>
                </media>
            </mediaList>
        </finderFeed>
    </appmsg>
    </msg>"""

    parsed = parse_wcdb_message(
        {
            "local_id": 42,
            "server_id": 90042,
            "local_type": 49,
            "create_time": 1798688060,
            "is_sender": 1,
            "message_content": real_xml,
        },
        "wxid_peer1",
    )
    assert parsed["event_type"] == "message.created"
    ch = parsed["data"]["channels"]
    assert ch["object_id"] == "14264358459626428566"
    assert ch["object_nonce_id"] == "8046877030770906689_0_0_0_0_0"
    assert ch["author"] == "小一二爱布布"
    assert ch["title"] == ""
    assert ch["decode_key"] == ""
    assert ch["thumb_url"].startswith("http://wxapp.tc.qq.com/251/20304/stodownload")
    item0 = ch["media_items"][0]
    assert item0["kind"] == "video"
    assert item0["width"] == 720
    assert item0["height"] == 1280
    assert item0["duration_sec"] == 8.0
    assert item0["md5"] == "2a63ca79a820b0b573eb9b134f900cdd"
    assert item0["thumb_url"].startswith("http://wxapp.tc.qq.com/251/20304/stodownload")


def test_isaac64_decrypts_negative_signed64_seed() -> None:
    signed_seed = "-954836542197845123"
    u64_seed = int(signed_seed, 10) & 0xFFFFFFFFFFFFFFFF
    plain_mp4 = b"\x00\x00\x00 ftypisom\x00\x00\x02\x00isomiso2avc1mp41" + (b"\x42" * 4096)
    enc_mp4 = xor_keystream(plain_mp4, isaac64_keystream(u64_seed, len(plain_mp4)))

    dec, mime = decrypt_sns_media_bytes(enc_mp4, key=signed_seed, is_video=True, encrypted_hint=True)
    assert mime == "video/mp4"
    assert dec == plain_mp4


@pytest.mark.asyncio
async def test_passive_proc_mem_recovers_missing_channels_decode_key_utf16le_and_protobuf(tmp_path: Path) -> None:
    # Video 1: key in WeChatAppEx V8 UTF-16LE SeqTwoByteString (Chinese description forces UTF-16LE)
    seed_v1 = 2136343393
    plain_v1 = b"\x00\x00\x00 ftypisom\x00\x00\x02\x00isomiso2avc1mp41" + (b"\x61" * 150_000)
    enc_v1 = xor_keystream(plain_v1, isaac64_keystream(seed_v1, 131072))
    md5_v1 = "2a63ca79a820b0b573eb9b134f900cdd"

    # Video 2: key in wechat C++ FinderMedia binary Protobuf buffer (no JSON "decode_key" field name at all!)
    seed_v2 = 643903603
    plain_v2 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + (b"\x72" * 140_000)
    enc_v2 = xor_keystream(plain_v2, isaac64_keystream(seed_v2, 131072))
    md5_v2 = "4c4c7f3ed03a14a6b99d0d19176c12ac"

    async def _serve_v1(_req: web.Request) -> web.Response:
        return web.Response(
            body=enc_v1,
            headers={"Content-Type": "video/mp4", "X-encflag": "1", "X-enclen": "131072"},
        )

    async def _serve_v2(_req: web.Request) -> web.Response:
        return web.Response(
            body=enc_v2,
            headers={"Content-Type": "video/mp4", "X-encflag": "1", "X-enclen": "131072"},
        )

    cdn_app = web.Application()
    cdn_app.router.add_get("/251/20302/v1", _serve_v1)
    cdn_app.router.add_get("/251/20302/v2", _serve_v2)
    runner = web.AppRunner(cdn_app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    proc_root = tmp_path / "fake_proc"
    # Populate fake WeChatAppEx renderer memory with distracting wrong keys + real UTF-16LE JSON response
    js_resp = (
        '{"err_msg":"H5ExtTransfer:ok","resp_json":{"desc":"#一二布布日常","media":['
        '{"md5sum":"deadbeefdeadbeefdeadbeefdeadbeef","decode_key":"999999999"},'
        f'{{"md5sum":"{md5_v1}","decode_key":"{seed_v1}"}}'
        "]}}"
    ).encode("utf-16le")
    _write_fake_proc_pid(
        proc_root,
        4102,
        cmdline=["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx", "--type=renderer"],
        comm="WeChatAppEx",
        mem_payload=(b"\x00" * 512) + js_resp + (b"\x00" * 512),
        base_addr=0x20000,
    )

    # Populate fake wechat main process memory with raw binary FinderMedia protobuf (url + md5sum + decodeKey string)
    url_b = f"http://127.0.0.1:{port}/251/20302/v2?m={md5_v2}".encode()
    dk_b = str(seed_v2).encode("ascii")
    pb_blob = (
        b"\x0a" + bytes([len(url_b)]) + url_b
        + b"\x2a\x20" + md5_v2.encode("ascii")
        + b"\x7a" + bytes([len(dk_b)]) + dk_b
    )
    _write_fake_proc_pid(
        proc_root,
        4001,
        cmdline=["/opt/wechat/wechat"],
        comm="wechat",
        mem_payload=(b"\xaa" * 1024) + pb_blob + (b"\xbb" * 1024),
        base_addr=0x40000,
    )

    try:
        db_dir = tmp_path / "wxid_me_1234" / "db_storage"
        msg_db = db_dir / "message_0.db"
        tname = _md5_table("wxid_friend1")
        xml1 = f"""<msg><appmsg><type>51</type><finderFeed>
            <objectId>14264358459626428566</objectId>
            <nickname>小一二爱布布</nickname>
            <desc>#一二布布日常</desc>
            <mediaList><media>
                <mediaType>4</mediaType>
                <url>http://127.0.0.1:{port}/251/20302/v1?encfilekey=2fG3V4WwQPkDtaMzAUmKo2hNQkfuiaJMk&amp;m={md5_v1}&amp;token=t1</url>
                <thumbUrl>http://127.0.0.1:{port}/thumb1.jpg</thumbUrl>
                <width>720.0</width>
                <height>1280.0</height>
                <videoPlayDuration>8</videoPlayDuration>
            </media></mediaList>
        </finderFeed></appmsg></msg>"""
        xml2 = f"""<msg><appmsg><type>51</type><finderFeed>
            <objectId>9876543210987654321</objectId>
            <nickname>测试号</nickname>
            <desc>原生Protobuf结构</desc>
            <mediaList><media>
                <mediaType>4</mediaType>
                <url>http://127.0.0.1:{port}/251/20302/v2?encfilekey=Cvvj5Ix3eez3Y79SxtvVL0L7CkPM6dFib&amp;m={md5_v2}&amp;token=t2</url>
                <videoPlayDuration>12</videoPlayDuration>
            </media></mediaList>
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
        conn.execute(f'INSERT INTO "{tname}" VALUES (?, ?, ?, ?, ?, ?)', (1, 60001, 49, 1798688000, 1, xml1))
        conn.execute(f'INSERT INTO "{tname}" VALUES (?, ?, ?, ?, ?, ?)', (2, 60002, 49, 1798688010, 0, xml2))
        conn.commit()
        conn.close()

        pool = SQLCipherPool(db_dir)
        watcher = DBWatcher(pool, tmp_path / "events.db", bootstrap_from_zero=True, proc_root=proc_root)
        watcher.sns.allow_test_hosts = True
        try:
            info1 = await watcher.resolve_channels_media("wxid_friend1:1", 0, tier="full")
            assert info1 is not None
            assert info1["mime"] == "video/mp4"
            assert Path(info1["path"]).read_bytes() == plain_v1

            info2 = await watcher.resolve_channels_media("wxid_friend1:2", 0, tier="full")
            assert info2 is not None
            assert info2["mime"] == "video/mp4"
            assert Path(info2["path"]).read_bytes() == plain_v2
        finally:
            await watcher.stop()
            pool.close()
    finally:
        await runner.cleanup()


class _FakeAtspi:
    def __init__(self, root: AtspiNode) -> None:
        self.root = root

    def get_wechat_root(self) -> AtspiNode | None:
        return self.root

    def get_chat_workspace_root(self, **_kwargs) -> AtspiNode | None:
        return self.root

    def click_node(self, _node: AtspiNode) -> bool:
        return True


class _FakeX11:
    def __init__(self, on_click=None) -> None:
        self.clicks: list[tuple[int, int, int]] = []
        self.keys: list[str] = []
        self.closed_wids: list[str] = []
        self.visible_windows: dict[str, str] = {"1001": "微信"}
        self._on_click = on_click

    async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
        _ = clicks
        self.clicks.append((x, y, button))
        if self._on_click is not None:
            self._on_click(x, y, button)

    async def move_mouse(self, x: int, y: int) -> None:
        pass

    async def key_press(self, key: str) -> None:
        self.keys.append(key)

    async def hotkey(self, *keys: str) -> None:
        self.keys.append("+".join(keys))

    async def set_clipboard_text(self, text: str) -> None:
        pass

    async def capture_screen_png(self) -> bytes:
        return b""

    async def list_visible_windows(self) -> dict[str, tuple[str, tuple[int, int, int, int]]]:
        out: dict[str, tuple[str, tuple[int, int, int, int]]] = {}
        for wid, title in self.visible_windows.items():
            geom = (0, 0, 1280, 800) if title == "微信" else (380, 80, 520, 640)
            out[wid] = (title, geom)
        return out

    async def close_window(self, wid: str) -> bool:
        self.closed_wids.append(wid)
        self.visible_windows.pop(wid, None)
        return True


class _FakeBot:
    def __init__(self) -> None:
        self._seq = 100
        self.sent_files: list[dict] = []
        self.sent_messages: list[dict] = []

    async def get_me(self):
        from types import SimpleNamespace

        return SimpleNamespace(id=999000, username="wx_ch_bot")

    async def send_message(self, chat_id: int, text: str, **kwargs):
        from types import SimpleNamespace

        self._seq += 1
        self.sent_messages.append({"id": self._seq, "chat_id": chat_id, "text": text, **kwargs})
        return SimpleNamespace(id=self._seq, message=text, date=1798688100)

    async def send_file(self, chat_id: int, file, **kwargs):
        from types import SimpleNamespace

        self._seq += 1
        raw = file.read() if hasattr(file, "read") else bytes(file)
        name = getattr(file, "name", "file.bin")
        self.sent_files.append({"id": self._seq, "chat_id": chat_id, "name": name, "raw": raw, **kwargs})
        return SimpleNamespace(id=self._seq, message=kwargs.get("caption") or "", date=1798688100)


class _FakeUser:
    async def send_read_acknowledge(self, *_args, **_kwargs):
        pass


@pytest.mark.asyncio
async def test_e2e_outgoing_channels_video_clicks_card_recovers_key_closes_viewer_and_sends_mp4(
    tmp_path: Path,
) -> None:
    seed = 1847362915
    plain_mp4 = b"\x00\x00\x00 ftypisom\x00\x00\x02\x00isomiso2avc1mp41" + (b"\x5c" * 210_136)
    assert len(plain_mp4) == 210_168
    enc_mp4 = xor_keystream(plain_mp4, isaac64_keystream(seed, 131072))
    cover_jpg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + (b"\x33" * 512) + b"\xff\xd9"
    video_md5 = "2a63ca79a820b0b573eb9b134f900cdd"

    async def _serve_enc_mp4(_req: web.Request) -> web.Response:
        return web.Response(
            body=enc_mp4,
            headers={"Content-Type": "video/mp4", "X-encflag": "1", "X-enclen": "131072"},
        )

    async def _serve_cover_jpg(_req: web.Request) -> web.Response:
        return web.Response(body=cover_jpg, headers={"Content-Type": "image/jpeg"})

    cdn_app = web.Application()
    cdn_app.router.add_get("/251/20302/stodownload", _serve_enc_mp4)
    cdn_app.router.add_get("/251/20304/stodownload", _serve_cover_jpg)
    runner = web.AppRunner(cdn_app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    cdn_port = site._server.sockets[0].getsockname()[1]

    proc_root = tmp_path / "proc_e2e"
    proc_root.mkdir(parents=True, exist_ok=True)

    db_dir = tmp_path / "wxid_self_abcd" / "db_storage"
    contact_db = db_dir / "contact.db"
    msg_db = db_dir / "message_0.db"
    tname = _md5_table("wxid_bob")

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
        INSERT INTO contact VALUES ('wxid_self', '', '我', '', 1, 0);
        INSERT INTO contact VALUES ('wxid_bob', '', '鲍勃', '', 1, 0);
        """,
    )

    real_xml = f"""<msg><appmsg appid="" sdkver="0">
        <title>当前微信版本不支持展示该内容，请升级至最新版本。</title>
        <type>51</type>
        <finderFeed>
            <objectId>14264358459626428566</objectId>
            <objectNonceId>8046877030770906689_0_0_0_0_0</objectNonceId>
            <feedType>4</feedType>
            <nickname>小一二爱布布</nickname>
            <desc>#一二布布日常 #一二布布 #内容过于真实</desc>
            <mediaCount>1</mediaCount>
            <mediaList>
                <media>
                    <mediaType>4</mediaType>
                    <url><![CDATA[http://127.0.0.1:{cdn_port}/251/20302/stodownload?encfilekey=2fG3V4WwQPkDtaMzAUmKo2hNQkfuiaJMk&hy=SZ&idx=1&m={video_md5}&token=tok1&svrbypass=AAuL%2FQsFAAAB%3D&svrnonce=1798651531]]></url>
                    <thumbUrl><![CDATA[http://127.0.0.1:{cdn_port}/251/20304/stodownload?m=cov1&token=ctok1]]></thumbUrl>
                    <width>720.0</width>
                    <height>1280.0</height>
                    <videoPlayDuration>8</videoPlayDuration>
                </media>
            </mediaList>
        </finderFeed>
    </appmsg></msg>"""

    _init_plain_db(
        msg_db,
        f"""
        CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT);
        INSERT INTO Name2Id(rowid, user_name) VALUES (1, 'wxid_bob');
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
    conn.execute(f'INSERT INTO "{tname}" VALUES (?, ?, ?, ?, ?, ?)', (7, 70007, 49, 1798688060, 1, real_xml))
    conn.commit()
    conn.close()

    main_chat_frame = AtspiNode(
        role="frame",
        name="微信",
        bounds=(0, 0, 1280, 800),
        states=frozenset({"visible", "showing", "active"}),
        children=[
            AtspiNode(role="push button", name="微信", bounds=(12, 80, 40, 40), actions=["click"]),
            AtspiNode(role="entry", name="搜索", bounds=(80, 24, 200, 28), states=frozenset({"visible", "editable"})),
            AtspiNode(
                role="list",
                name="会话",
                bounds=(64, 64, 250, 720),
                children=[
                    AtspiNode(role="list item", name="鲍勃", text="鲍勃", bounds=(68, 90, 240, 56), actions=["click"]),
                ],
            ),
            AtspiNode(role="label", name="鲍勃", text="鲍勃", bounds=(360, 24, 200, 28)),
            AtspiNode(
                role="list",
                name="消息",
                bounds=(320, 64, 960, 580),
                children=[
                    AtspiNode(
                        role="panel",
                        name="小一二爱布布 #一二布布日常",
                        text="#一二布布日常 #一二布布 #内容过于真实",
                        bounds=(940, 340, 240, 220),
                        actions=["click"],
                    ),
                ],
            ),
            AtspiNode(
                role="text",
                name="输入",
                bounds=(340, 660, 900, 110),
                states=frozenset({"visible", "editable"}),
            ),
        ],
    )
    atspi = _FakeAtspi(
        AtspiNode(role="application", name="wechat", bounds=(0, 0, 1280, 800), children=[main_chat_frame])
    )

    def _simulate_channels_card_click(x: int, _y: int, button: int) -> None:
        if button == 1 and x >= 850:
            # Clicking the right-aligned Channels bubble launches WeChatAppEx viewer ("视频号")
            # and writes the CUT / finderH5ExtTransfer decode_key into WeChatAppEx renderer memory!
            x11.visible_windows["2002"] = "视频号"
            worker_cut = f'{{"cmd":"CUT","url":"https://wxapp.tc.qq.com/251/20302/stodownload?m={video_md5}&token=tok1","seed":"{seed}"}}'.encode()
            _write_fake_proc_pid(
                proc_root,
                5501,
                cmdline=["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx", "--type=renderer"],
                comm="WeChatAppEx",
                mem_payload=(b"\x00" * 256) + worker_cut + (b"\x00" * 256),
                base_addr=0x20000,
            )

    x11 = _FakeX11(on_click=_simulate_channels_card_click)

    pool = SQLCipherPool(db_dir)
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        bootstrap_from_zero=True,
        self_wxid="wxid_self",
        proc_root=proc_root,
    )
    watcher.sns.allow_test_hosts = True
    await watcher.poll_once(force=True)
    events = watcher.get_events_after(0)
    ch_ev = next(e for e in events if e["type"] == "message.created" and e["data"]["msg_type"] == "channels")

    ui = UIQueue(
        atspi=atspi,
        x11=x11,
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
    )
    server = WeChatdServer(
        token="ch-e2e-token",
        watcher=watcher,
        ui_queue=ui,
        atspi=atspi,
        host="127.0.0.1",
        port=0,
        staging_dir=tmp_path / "staging",
    )
    await server.start()

    store = Store(tmp_path / "bridge.db")
    store.owner = 10001
    store.link("wxid_bob", -20088, "鲍勃")
    bot = _FakeBot()
    user = _FakeUser()
    cfg = BridgeConfig(
        tg_api_id=1,
        tg_api_hash="hash",
        tg_bot_token="123:tok",
        data_dir=tmp_path,
        channels_video_inline=True,
    )

    try:
        async with WeChatdClient(
            base_url=f"http://127.0.0.1:{server.bound_port}",
            token="ch-e2e-token",
        ) as wx_client:
            core = BridgeCore(
                config=cfg,
                store=store,
                wechat=wx_client,
                bot=bot,
                user=user,
                user_authorized=True,
            )
            try:
                await core.handle_event(ch_ev)
                assert len(bot.sent_files) == 1
                sent_video = bot.sent_files[0]
                assert sent_video["name"] == "channels.mp4"
                assert sent_video["raw"] == plain_mp4
                assert sent_video["supports_streaming"] is True
                vid_attr = sent_video["attributes"][0]
                assert vid_attr.w == 720
                assert vid_attr.h == 1280
                assert vid_attr.duration == 8
                assert "小一二爱布布" in (sent_video.get("caption") or "")

                # Standalone '视频号' viewer window was closed cleanly; main '微信' window remained untouched!
                assert "2002" in x11.closed_wids
                assert "1001" not in x11.closed_wids
                assert "1001" in x11.visible_windows

                # Second fetch hits decrypted disk cache without re-clicking UI!
                clicks_before = len(x11.clicks)
                cached_raw, cached_mime = await wx_client.channels_media("wxid_bob:7", 0, tier="full")
                assert cached_mime == "video/mp4"
                assert cached_raw == plain_mp4
                assert len(x11.clicks) == clicks_before
            finally:
                await core.stop()
    finally:
        store.close()
        await server.stop()
        await watcher.stop()
        pool.close()
        await runner.cleanup()


@pytest.mark.asyncio
async def test_channels_ui_recovery_skips_during_voip_logs_warning_and_protects_main_windows(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    seed = 918273645
    plain_mp4 = b"\x00\x00\x00 ftypisom\x00\x00\x02\x00isomiso2avc1mp41" + (b"\x21" * 16_384)
    enc_mp4 = xor_keystream(plain_mp4, isaac64_keystream(seed, len(plain_mp4)))

    async def _serve_enc(_req: web.Request) -> web.Response:
        return web.Response(
            body=enc_mp4,
            headers={"Content-Type": "video/mp4", "X-encflag": "1", "X-enclen": "131072"},
        )

    cdn_app = web.Application()
    cdn_app.router.add_get("/251/20302/stodownload", _serve_enc)
    runner = web.AppRunner(cdn_app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    cdn_port = site._server.sockets[0].getsockname()[1]

    db_dir = tmp_path / "wxid_self_voip" / "db_storage"
    msg_db = db_dir / "message_0.db"
    tname = _md5_table("wxid_alice")
    xml = f"""<msg><appmsg><type>51</type><finderFeed>
        <objectId>14264358459626428566</objectId>
        <nickname>测试作者</nickname>
        <desc>VoIP通话中不抢焦点</desc>
        <mediaList><media>
            <mediaType>4</mediaType>
            <url>http://127.0.0.1:{cdn_port}/251/20302/stodownload?m=2a63ca79a820b0b573eb9b134f900cdd&amp;token=t1</url>
            <videoPlayDuration>6</videoPlayDuration>
        </media></mediaList>
    </finderFeed></appmsg></msg>"""
    _init_plain_db(
        msg_db,
        f"""
        CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT);
        INSERT INTO Name2Id(rowid, user_name) VALUES (1, 'wxid_alice');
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
    conn.execute(f'INSERT INTO "{tname}" VALUES (?, ?, ?, ?, ?, ?)', (1, 80001, 49, 1798688200, 0, xml))
    conn.commit()
    conn.close()

    atspi = _FakeAtspi(AtspiNode(role="application", name="wechat", bounds=(0, 0, 1280, 800)))
    x11 = _FakeX11()
    x11.visible_windows = {"1001": "微信", "2002": "视频号", "3003": "朋友圈", "4004": "语音通话"}

    pool = SQLCipherPool(db_dir)
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        bootstrap_from_zero=True,
        proc_root=tmp_path / "empty_proc",
    )
    watcher.sns.allow_test_hosts = True
    ui = UIQueue(
        atspi=atspi,
        x11=x11,
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
        wechat_running_fn=lambda: False,
    )

    try:
        with caplog.at_level("WARNING"):
            res = await watcher.resolve_channels_media("wxid_alice:1", 0, tier="full")
        assert res is None
        assert x11.clicks == []
        assert any("Channels media resolve failed" in rec.message for rec in caplog.records)

        # Even if before_wins snapshot was empty, window cleanup closes only explicit '视频号' and never main/Moments/VoIP
        await ui._close_channels_viewer_windows({})
        assert x11.closed_wids == ["2002"]
        assert "1001" in x11.visible_windows
        assert "3003" in x11.visible_windows
        assert "4004" in x11.visible_windows
    finally:
        await watcher.stop()
        pool.close()
        await runner.cleanup()


def test_escaped_json_resp_and_varint_noise_do_not_starve_decode_key_and_huge_zero_vma_is_fast(
    tmp_path: Path,
) -> None:
    import os
    import time

    from wechat_box.channels_key_scanner import scan_proc_for_channels_key

    seed = 2136343393
    plain_mp4 = b"\x00\x00\x00 ftypisom\x00\x00\x02\x00isomiso2avc1mp41" + (b"\x41" * 4096)
    enc_mp4 = xor_keystream(plain_mp4, isaac64_keystream(seed, len(plain_mp4)))
    md5_xml = "2a63ca79a820b0b573eb9b134f900cdd"

    proc_root = tmp_path / "proc_prod_repro"

    # 1. Higher-PID `WeChatAppEx --type=renderer` (3205, scanned FIRST!) holds 4 copies of `<finderFeed>` XML
    #    surrounded by binary heap noise that previously burned all 800 `max_candidates` varints and starved PID 3102.
    rng_noise = bytes((i * 73 + 19) & 0xFF for i in range(4096))
    xml_copy = (
        f"<finderFeed><objectId>14264358459626428566</objectId>"
        f"<url>https://wxapp.tc.qq.com/251/20302/stodownload?m={md5_xml}</url></finderFeed>"
    ).encode()
    noisy_mem = (rng_noise + xml_copy + rng_noise) * 4
    _write_fake_proc_pid(
        proc_root,
        3205,
        cmdline=["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx", "--type=renderer"],
        comm="WeChatAppEx",
        mem_payload=noisy_mem,
        base_addr=0x20000,
    )

    # 2. Second `WeChatAppEx --type=renderer` (3102) has:
    #    - a 32 MiB zero-filled V8 cage VMA (`Rss: 0 kB` in smaps) backed by zeros in `mem`
    #    - a live heap VMA containing `finderH5ExtTransfer` JSON-escaped `\"decode_key\":\"...\"` >12 KiB past
    #      `objectId` (e.g. after long description/comment list) with a rotated CDN `encfilekey` & `xWT111` md5!
    rdir = proc_root / "3102"
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "comm").write_text("WeChatAppEx\n", encoding="utf-8")
    (rdir / "cmdline").write_bytes(b"/opt/wechat/RadiumWMPF/runtime/WeChatAppEx\x00--type=renderer\x00")

    escaped_h5_resp = (
        b'{"err_msg":"finderH5ExtTransfer:ok","resp_json":"{\\"object\\":{\\"id\\":\\"14264358459626428566\\",'
        + (b'\\"comment_filler\\":\\"x\\",' * 600)
        + b'\\"object_desc\\":{\\"media\\":[{\\"url\\":\\"https://finder.video.qq.com/251/20302/stodownload?'
        b'encfilekey=ROTATED_NEW_KEY_999999&m=ffffffffffffffffffffffffffffffff\\",'
        + f'\\"decode_key\\":\\"{seed}\\"'.encode("ascii")
        + b'}]}}}","ext":""}'
    )
    huge_start = 0x10000
    huge_end = huge_start + 32 * 1024 * 1024  # 32 MiB zero-filled V8 reservation (`Rss: 0 kB`)
    heap_base = huge_end
    heap_payload = (b"\x00" * 1024) + escaped_h5_resp + (b"\x00" * 1024)
    heap_end = heap_base + ((len(heap_payload) + 4095) // 4096) * 4096

    maps_txt = (
        f"{huge_start:x}-{huge_end:x} rw-p 00000000 00:00 0 [anon:v8-cage]\n"
        f"{heap_base:x}-{heap_end:x} rw-p 00000000 00:00 0 [heap]\n"
    )
    smaps_txt = (
        f"{huge_start:x}-{huge_end:x} rw-p 00000000 00:00 0 [anon:v8-cage]\n"
        f"Size:             524288 kB\n"
        f"Rss:                   0 kB\n"
        f"{heap_base:x}-{heap_end:x} rw-p 00000000 00:00 0 [heap]\n"
        f"Size:                 16 kB\n"
        f"Rss:                  16 kB\n"
    )
    (rdir / "maps").write_text(maps_txt, encoding="utf-8")
    (rdir / "smaps").write_text(smaps_txt, encoding="utf-8")
    with (rdir / "mem").open("wb") as fh:
        fh.seek(heap_base)
        fh.write(heap_payload)
        fh.seek(heap_end - 1)
        fh.write(b"\x00")
        os.fsync(fh.fileno())

    t0 = time.monotonic()
    recovered = scan_proc_for_channels_key(
        enc_mp4[:32],
        proc_root=proc_root,
        primary_wechat_pid=3001,
        raw_url=f"https://wxapp.tc.qq.com/251/20302/stodownload?encfilekey=OLD_XML_KEY_12345678&m={md5_xml}",
        md5=md5_xml,
        object_id="14264358459626428566",
        is_video=True,
    )
    elapsed = time.monotonic() - t0
    assert recovered == str(seed)
    assert elapsed < 0.5, f"Expected fast smaps-filtered scan (<0.5s), took {elapsed:.2f}s"


@pytest.mark.asyncio
async def test_direct_wasm_128k_keystream_recovery_when_seed_string_was_gc_collected(tmp_path: Path) -> None:
    seed = 1592634871
    plain_mp4 = (
        b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"
        + b"\x00\x02\x20\x00mdat"
        + (b"\x3a" * 140_000)
    )
    ks_128k = isaac64_keystream(seed, 131072)
    enc_mp4 = xor_keystream(plain_mp4, ks_128k)

    async def _serve_v(_req: web.Request) -> web.Response:
        return web.Response(
            body=enc_mp4,
            headers={"Content-Type": "video/mp4", "X-encflag": "1", "X-enclen": "131072"},
        )

    cdn_app = web.Application()
    cdn_app.router.add_get("/251/20302/stodownload", _serve_v)
    runner = web.AppRunner(cdn_app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    # Put ONLY the pre-reversed WASM WxIsaac64 131,072-byte buffer in WeChatAppEx memory (zero seed string!)
    wasm_prereversed_buf = ks_128k[::-1]
    proc_root = tmp_path / "proc_wasm_only"
    _write_fake_proc_pid(
        proc_root,
        6102,
        cmdline=["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx", "--type=renderer"],
        comm="WeChatAppEx",
        mem_payload=(b"\x00" * 4096) + wasm_prereversed_buf + (b"\x00" * 4096),
        base_addr=0x20000,
    )

    try:
        db_dir = tmp_path / "wxid_wasm" / "db_storage"
        msg_db = db_dir / "message_0.db"
        tname = _md5_table("filehelper")
        xml = f"""<msg><appmsg><type>51</type><finderFeed>
            <objectId>14264358459626428566</objectId>
            <nickname>小一二爱布布</nickname>
            <mediaList><media>
                <mediaType>4</mediaType>
                <url>http://127.0.0.1:{port}/251/20302/stodownload?m=2a63ca79a820b0b573eb9b134f900cdd&amp;token=t1</url>
                <videoPlayDuration>8</videoPlayDuration>
            </media></mediaList>
        </finderFeed></appmsg></msg>"""
        _init_plain_db(
            msg_db,
            f"""
            CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT);
            INSERT INTO Name2Id(rowid, user_name) VALUES (1, 'filehelper');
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
        conn.execute(f'INSERT INTO "{tname}" VALUES (?, ?, ?, ?, ?, ?)', (4, 90004, 49, 1798688300, 1, xml))
        conn.commit()
        conn.close()

        pool = SQLCipherPool(db_dir)
        watcher = DBWatcher(pool, tmp_path / "events.db", bootstrap_from_zero=True, proc_root=proc_root)
        watcher.sns.allow_test_hosts = True
        try:
            info = await watcher.resolve_channels_media("filehelper:4", 0, tier="full")
            assert info is not None
            assert info["mime"] == "video/mp4"
            assert Path(info["path"]).read_bytes() == plain_mp4
        finally:
            await watcher.stop()
            pool.close()
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_ui_recovery_eliminates_redundant_preclick_scans_and_handles_async_load(
    tmp_path: Path,
) -> None:
    import time

    seed = 1928374655
    plain_mp4 = b"\x00\x00\x00 ftypisom\x00\x00\x02\x00isomiso2avc1mp41" + (b"\x55" * 16_384)
    enc_mp4 = xor_keystream(plain_mp4, isaac64_keystream(seed, len(plain_mp4)))

    async def _serve_v(_req: web.Request) -> web.Response:
        return web.Response(
            body=enc_mp4,
            headers={"Content-Type": "video/mp4", "X-encflag": "1", "X-enclen": "131072"},
        )

    cdn_app = web.Application()
    cdn_app.router.add_get("/251/20302/stodownload", _serve_v)
    runner = web.AppRunner(cdn_app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    proc_root = tmp_path / "proc_async"
    proc_root.mkdir(parents=True, exist_ok=True)
    db_dir = tmp_path / "wxid_async" / "db_storage"
    contact_db = db_dir / "contact.db"
    msg_db = db_dir / "message_0.db"
    tname = _md5_table("filehelper")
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
        INSERT INTO contact VALUES ('filehelper', '', '文件传输助手', '', 1, 0);
        """,
    )
    xml = f"""<msg><appmsg><type>51</type><finderFeed>
        <objectId>14264358459626428566</objectId>
        <nickname>小一二爱布布</nickname>
        <desc>#一二布布日常</desc>
        <mediaList><media>
            <mediaType>4</mediaType>
            <url>http://127.0.0.1:{port}/251/20302/stodownload?m=2a63ca79a820b0b573eb9b134f900cdd&amp;token=t1</url>
            <videoPlayDuration>8</videoPlayDuration>
        </media></mediaList>
    </finderFeed></appmsg></msg>"""
    _init_plain_db(
        msg_db,
        f"""
        CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT);
        INSERT INTO Name2Id(rowid, user_name) VALUES (1, 'filehelper');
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
    conn.execute(f'INSERT INTO "{tname}" VALUES (?, ?, ?, ?, ?, ?)', (4, 90044, 49, 1798688400, 1, xml))
    conn.commit()
    conn.close()

    main_frame = AtspiNode(
        role="frame",
        name="微信",
        bounds=(0, 0, 1280, 800),
        states=frozenset({"visible", "showing", "active"}),
        children=[
            AtspiNode(role="entry", name="搜索", bounds=(80, 24, 200, 28), states=frozenset({"visible", "editable"})),
            AtspiNode(
                role="list",
                name="会话",
                bounds=(64, 64, 250, 720),
                children=[
                    AtspiNode(
                        role="list item",
                        name="文件传输助手",
                        text="文件传输助手",
                        bounds=(68, 90, 240, 56),
                        actions=["click"],
                    ),
                ],
            ),
            AtspiNode(role="label", name="文件传输助手", text="文件传输助手", bounds=(360, 24, 200, 28)),
            AtspiNode(
                role="list",
                name="消息",
                bounds=(320, 64, 960, 580),
                children=[
                    # Note: bubble only exposes author name "小一二爱布布", NOT `#一二布布日常`!
                    AtspiNode(
                        role="panel",
                        name="视频号 · 小一二爱布布",
                        text="视频号 · 小一二爱布布",
                        bounds=(940, 340, 240, 220),
                        actions=["click"],
                    ),
                ],
            ),
            AtspiNode(
                role="text",
                name="输入",
                bounds=(340, 660, 900, 110),
                states=frozenset({"visible", "editable"}),
            ),
        ],
    )
    atspi = _FakeAtspi(
        AtspiNode(role="application", name="wechat", bounds=(0, 0, 1280, 800), children=[main_frame])
    )

    clicked_at: list[float] = []

    def _on_click(x: int, _y: int, button: int) -> None:
        if button == 1 and x >= 850:
            clicked_at.append(time.monotonic())
            x11.visible_windows["2088"] = ""  # Frameless WeChatAppEx window with empty WM_NAME

    x11 = _FakeX11(on_click=_on_click)
    pool = SQLCipherPool(db_dir)
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        bootstrap_from_zero=True,
        self_wxid="wxid_self",
        proc_root=proc_root,
    )
    watcher.sns.allow_test_hosts = True
    ui = UIQueue(
        atspi=atspi,
        x11=x11,
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.05,
    )
    assert ui.queue_depth == 0

    scan_calls_before_click = 0
    orig_scan = watcher._scan_channels_proc_once if hasattr(watcher, "_scan_channels_proc_once") else None
    _ = orig_scan

    import wechat_box.watcher.core as watcher_core_mod

    real_scan_fn = watcher_core_mod.scan_proc_for_channels_key

    def _instrumented_scan(*args, **kwargs):
        nonlocal scan_calls_before_click
        if not clicked_at:
            scan_calls_before_click += 1
        elif (time.monotonic() - clicked_at[0]) >= 0.25 and not (proc_root / "7701").exists():
            # Simulate GetFinderObject network response arriving 250ms AFTER card click
            _write_fake_proc_pid(
                proc_root,
                7701,
                cmdline=["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx", "--type=renderer"],
                comm="WeChatAppEx",
                mem_payload=f'{{"resp_json":"{{\\"decode_key\\":\\"{seed}\\"}}"}}'.encode(),
                base_addr=0x20000,
            )
        return real_scan_fn(*args, **kwargs)

    watcher_core_mod.scan_proc_for_channels_key = _instrumented_scan
    try:
        info = await watcher.resolve_channels_media("filehelper:4", 0, tier="full")
        assert info is not None
        assert Path(info["path"]).read_bytes() == plain_mp4
        assert scan_calls_before_click == 1, f"Expected exactly 1 pre-click passive scan, got {scan_calls_before_click}"
        assert "2088" in x11.closed_wids
    finally:
        watcher_core_mod.scan_proc_for_channels_key = real_scan_fn
        await watcher.stop()
        pool.close()
        await runner.cleanup()


def test_ensure_wechat_appex_no_sandbox_wrapper_idempotent_and_preserves_ldd_and_pid_discovery(
    tmp_path: Path,
) -> None:
    from wechat_box.channels_key_scanner import discover_channels_pids
    from wechat_box.process import (
        ensure_wechat_appex_no_sandbox_wrapper,
        verify_wechat_runtime_deps,
    )

    opt_wechat = tmp_path / "opt_wechat"
    runtime_dir = opt_wechat / "RadiumWMPF" / "runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    wechat_elf = b"\x7fELF\x02\x01\x01\x00" + b"WECHAT_MAIN_BINARY"
    appex_elf = b"\x7fELF\x02\x01\x01\x00" + b"WECHAT_APPEX_CHROMIUM_BINARY"
    (opt_wechat / "wechat").write_bytes(wechat_elf)
    (runtime_dir / "WeChatAppEx").write_bytes(appex_elf)

    wechat_home = tmp_path / "wechat_home"
    hot_dir = wechat_home / ".xwechat" / "radium" / "v1"
    hot_dir.mkdir(parents=True, exist_ok=True)
    (hot_dir / "WeChatAppEx").write_bytes(appex_elf)

    wrapped = ensure_wechat_appex_no_sandbox_wrapper(
        wechat_bin=opt_wechat / "wechat",
        wechat_home=wechat_home,
        force=True,
    )
    assert len(wrapped) == 2
    assert (runtime_dir / "WeChatAppEx.bin").read_bytes() == appex_elf
    wrapper_txt = (runtime_dir / "WeChatAppEx").read_text(encoding="utf-8")
    assert wrapper_txt.startswith("#!/bin/sh\n")
    assert 'WeChatAppEx.bin" --no-sandbox --disable-gpu --renderer-process-limit=3 "$@"' in wrapper_txt

    # Idempotent on repeated container restarts: must NOT overwrite WeChatAppEx.bin with the shell script!
    wrapped_again = ensure_wechat_appex_no_sandbox_wrapper(
        wechat_bin=opt_wechat / "wechat",
        wechat_home=wechat_home,
        force=True,
    )
    assert wrapped_again == []
    assert (runtime_dir / "WeChatAppEx.bin").read_bytes() == appex_elf
    assert (hot_dir / "WeChatAppEx.bin").read_bytes() == appex_elf

    # verify_wechat_runtime_deps must run ldd against WeChatAppEx.bin (the real ELF), never the shell wrapper
    ldd_targets: list[Path] = []

    def _fake_ldd(p: Path) -> tuple[int, str]:
        ldd_targets.append(p)
        assert p.read_bytes()[:4] == b"\x7fELF", f"ldd called on non-ELF file {p}"
        return 0, "\tlibc.so.6 => /lib/x86_64-linux-gnu/libc.so.6\n"

    verify_wechat_runtime_deps(opt_wechat, dlopen_fn=lambda _s: object(), ldd_runner=_fake_ldd)
    assert (runtime_dir / "WeChatAppEx.bin") in ldd_targets

    # discover_channels_pids must prioritize WeChatAppEx.bin --no-sandbox --type=renderer
    proc_root = tmp_path / "proc_wrapped"
    _write_fake_proc_pid(
        proc_root,
        8001,
        cmdline=[str(opt_wechat / "wechat")],
        comm="wechat",
        mem_payload=b"\x00" * 64,
        base_addr=0x10000,
    )
    _write_fake_proc_pid(
        proc_root,
        8055,
        cmdline=[str(runtime_dir / "WeChatAppEx.bin"), "--no-sandbox", "--type=renderer"],
        comm="WeChatAppEx.bin",
        mem_payload=b"\x00" * 64,
        base_addr=0x10000,
    )
    assert discover_channels_pids(proc_root, primary_wechat_pid=8001) == [8055, 8001]


def test_channels_scanner_pagemap_sub64m_so_skip_memfd_zygote_and_long_findermedia_window(
    tmp_path: Path,
) -> None:
    import struct

    from wechat_box.channels_key_scanner import scan_proc_for_channels_key

    seed = 1738291049283746519
    plain_mp4 = b"\x00\x00\x00 ftypisom\x00\x00\x02\x00isomiso2avc1mp41" + (b"\x4e" * 4096)
    enc_mp4 = xor_keystream(plain_mp4, isaac64_keystream(seed, len(plain_mp4)))
    orig_md5 = "2a63ca79a820b0b573eb9b134f900cdd"

    proc_root = tmp_path / "proc_sub64m"

    # 1. PID 42 (`wechat`):
    #    - 8 MiB file-backed `.so` `rw-p` region (must NEVER be read)
    #    - 16 MiB sparse stack/arena (`< 64 MiB`, `Rss: 4 kB`, pagemap has ONLY page 0 present)
    #    - 30 noisy 900-byte URLs + UTF-16LE `<mediaList><media>` XML copies (must NOT exhaust anchor_evals)
    p42 = proc_root / "42"
    p42.mkdir(parents=True, exist_ok=True)
    (p42 / "comm").write_text("wechat\n", encoding="utf-8")
    (p42 / "cmdline").write_bytes(b"/opt/wechat/wechat\x00")

    so_start, so_end = 0x10000, 0x10000 + 8 * 1024 * 1024
    stack_start, stack_end = so_end, so_end + 16 * 1024 * 1024
    noisy_url = (
        f"https://wxapp.tc.qq.com/251/20302/stodownload?encfilekey={'A' * 120}&m={orig_md5}"
        f"&token={'B' * 240}&basedata={'C' * 240}&sign={'D' * 120}&svrnonce=1798651531"
    ).encode("ascii")
    utf16_xml = (
        f"<mediaList><media><url>{noisy_url.decode('ascii')}</url>"
        f"<videoPlayDuration>8</videoPlayDuration></media></mediaList>"
    ).encode("utf-16le")
    stack_page0 = ((noisy_url + b"\n") * 2 + utf16_xml)[:4096].ljust(4096, b"\x00")

    (p42 / "maps").write_text(
        f"{so_start:x}-{so_end:x} rw-p 00000000 08:01 99 /usr/lib/x86_64-linux-gnu/libQt6Gui.so.6\n"
        f"{stack_start:x}-{stack_end:x} rw-p 00000000 00:00 0 [stack]\n",
        encoding="utf-8",
    )
    (p42 / "smaps").write_text(
        f"{so_start:x}-{so_end:x} rw-p 00000000 08:01 99 /usr/lib/x86_64-linux-gnu/libQt6Gui.so.6\n"
        f"Rss:                4096 kB\n"
        f"{stack_start:x}-{stack_end:x} rw-p 00000000 00:00 0 [stack]\n"
        f"Rss:                   4 kB\n",
        encoding="utf-8",
    )
    with (p42 / "mem").open("wb") as fh:
        fh.seek(so_start)
        fh.write(b"\x55" * (8 * 1024 * 1024))
        fh.seek(stack_start)
        fh.write(stack_page0)
        # Fill unmapped tail of 16 MiB VMA with non-zero sentinel bytes so reading past pagemap inflates read_mb
        fh.write(b"\x77" * (16 * 1024 * 1024 - 4096))

    total_pages_42 = stack_end // 4096
    pm_entries_42 = bytearray(total_pages_42 * 8)
    # Mark ONLY the single first page of `stack_start` present (bit 63 = 0x80 in byte +7)
    pm_entries_42[(stack_start // 4096) * 8 + 7] = 0x80
    (p42 / "pagemap").write_bytes(bytes(pm_entries_42))

    # 2. PID 128 (`WeChatAppEx.bin` renderer forked from Linux zygote with leftover `--type=zygote` in cmdline,
    #    holding a 3,300-byte `FinderMedia` Protobuf inside `/memfd:mojo_data_pipe` `rw-s` shared memory where
    #    `decodeKey` string field sits +3,280 bytes past `251/20302/stodownload` with rotated transcode md5!)
    p128 = proc_root / "128"
    p128.mkdir(parents=True, exist_ok=True)
    (p128 / "comm").write_text("WeChatAppEx.bin\n", encoding="utf-8")
    (p128 / "cmdline").write_bytes(
        b"/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin\x00--type=renderer\x00--no-sandbox\x00\x00--type=zygote\x00"
    )

    rot_url = (
        b"https://finder.video.qq.com/251/20302/stodownload?encfilekey="
        + (b"X" * 140)
        + b"&m=ffffffffffffffffffffffffffffffff&token="
        + (b"T" * 620)
    )
    cover_filler = (
        b"\x12\x82\x06https://wxapp.tc.qq.com/251/20304/stodownload?token=" + (b"K" * 780)
    ) * 3
    seed_ascii = str(seed).encode("ascii")
    # V8 / Protobuf length-prefixed bare seed sitting > 3,200 bytes after `251/20302/stodownload`
    pb_finder_media = (
        b"\x0a\x90\x06"
        + rot_url
        + cover_filler
        + b"\x7a"
        + struct.pack("B", len(seed_ascii))
        + seed_ascii
    )
    assert pb_finder_media.index(seed_ascii) - pb_finder_media.index(b"251/20302/stodownload") > 3100

    shm_start = 0x20000
    shm_payload = (b"\x00" * 512) + pb_finder_media + (b"\x00" * 512)
    shm_end = shm_start + ((len(shm_payload) + 4095) // 4096) * 4096
    (p128 / "maps").write_text(
        f"{shm_start:x}-{shm_end:x} rw-s 00000000 00:01 555 /memfd:mojo_data_pipe (deleted)\n",
        encoding="utf-8",
    )
    (p128 / "smaps").write_text(
        f"{shm_start:x}-{shm_end:x} rw-s 00000000 00:01 555 /memfd:mojo_data_pipe (deleted)\n"
        f"Rss:                  12 kB\n",
        encoding="utf-8",
    )
    with (p128 / "mem").open("wb") as fh:
        fh.seek(shm_start)
        fh.write(shm_payload)
        fh.seek(shm_end - 1)
        fh.write(b"\x00")

    stats: dict = {}
    recovered = scan_proc_for_channels_key(
        enc_mp4[:64],
        proc_root=proc_root,
        primary_wechat_pid=42,
        raw_url=f"https://wxapp.tc.qq.com/251/20302/stodownload?encfilekey=2fG3V4WwQPkDtaMzAUmKo&m={orig_md5}",
        md5=orig_md5,
        object_id="14264358459626428566",
        is_video=True,
        stats_out=stats,
    )
    assert recovered == str(seed), f"Failed to recover seed; stats={stats}"
    # Even if PID 42 is scanned, `.so` (8 MiB) + unmapped 16 MiB stack tail must be skipped (< 1.0 MiB read total)
    stats_all: dict = {}
    _ = scan_proc_for_channels_key(
        b"\xff" * 64,  # Deliberate non-matching header to force full scan across both PIDs 128 and 42
        proc_root=proc_root,
        primary_wechat_pid=42,
        raw_url=f"https://wxapp.tc.qq.com/251/20302/stodownload?encfilekey=2fG3V4WwQPkDtaMzAUmKo&m={orig_md5}",
        md5=orig_md5,
        object_id="14264358459626428566",
        is_video=True,
        stats_out=stats_all,
    )
    assert stats_all["read_mb"] < 1.0, f"Expected pagemap + .so skip to read < 1.0 MiB, got {stats_all}"
    assert stats_all["anchor_evals"] < 50, f"URL ASCII text should not trigger bogus binary/varint evals: {stats_all}"


@pytest.mark.asyncio
async def test_channels_ui_recovery_survives_cold_start_viewer_and_skips_slow_main_pid_preclick(
    tmp_path: Path,
) -> None:
    import time

    seed = 2049581726
    plain_mp4 = b"\x00\x00\x00 ftypisom\x00\x00\x02\x00isomiso2avc1mp41" + (b"\x5a" * 16_384)
    enc_mp4 = xor_keystream(plain_mp4, isaac64_keystream(seed, len(plain_mp4)))

    async def _serve_v(_req: web.Request) -> web.Response:
        return web.Response(
            body=enc_mp4,
            headers={"Content-Type": "video/mp4", "X-encflag": "1", "X-enclen": "131072"},
        )

    cdn_app = web.Application()
    cdn_app.router.add_get("/251/20302/stodownload", _serve_v)
    runner = web.AppRunner(cdn_app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    proc_root = tmp_path / "proc_coldstart"
    _write_fake_proc_pid(
        proc_root,
        42,
        cmdline=["/opt/wechat/wechat"],
        comm="wechat",
        mem_payload=b"\x00" * 4096,
        base_addr=0x10000,
    )
    _write_fake_proc_pid(
        proc_root,
        119,
        cmdline=["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--no-sandbox"],
        comm="WeChatAppEx.bin",
        mem_payload=b"\x00" * 4096,
        base_addr=0x10000,
    )

    db_dir = tmp_path / "wxid_cold" / "db_storage"
    contact_db = db_dir / "contact.db"
    msg_db = db_dir / "message_0.db"
    tname = _md5_table("filehelper")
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
        INSERT INTO contact VALUES ('filehelper', '', 'File Transfer', '', 1, 0);
        """,
    )
    xml = f"""<msg><appmsg><type>51</type><finderFeed>
        <objectId>14264358459626428566</objectId>
        <nickname>小一二爱布布</nickname>
        <desc>#一二布布日常</desc>
        <mediaList><media>
            <mediaType>4</mediaType>
            <url>http://127.0.0.1:{port}/251/20302/stodownload?m=2a63ca79a820b0b573eb9b134f900cdd&amp;token=t1</url>
            <videoPlayDuration>8</videoPlayDuration>
        </media></mediaList>
    </finderFeed></appmsg></msg>"""
    _init_plain_db(
        msg_db,
        f"""
        CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT);
        INSERT INTO Name2Id(rowid, user_name) VALUES (1, 'filehelper');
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
    conn.execute(f'INSERT INTO "{tname}" VALUES (?, ?, ?, ?, ?, ?)', (7, 90077, 49, 1798688500, 1, xml))
    conn.commit()
    conn.close()

    main_frame = AtspiNode(
        role="frame",
        name="Weixin",
        bounds=(0, 0, 1280, 1322),
        states=frozenset({"visible", "showing", "active"}),
        children=[
            AtspiNode(role="entry", name="Search", bounds=(80, 24, 200, 28), states=frozenset({"visible", "editable"})),
            AtspiNode(
                role="list",
                name="Chats",
                bounds=(64, 64, 250, 720),
                children=[
                    AtspiNode(
                        role="list item",
                        name="File Transfer",
                        text="File Transfer",
                        bounds=(68, 90, 240, 56),
                        actions=["click"],
                    ),
                ],
            ),
            AtspiNode(role="label", name="File Transfer", text="File Transfer", bounds=(360, 24, 200, 28)),
            AtspiNode(
                role="list",
                name="Messages",
                bounds=(301, 81, 978, 1100),
                children=[
                    AtspiNode(
                        role="panel",
                        name="视频号 · 小一二爱布布",
                        text="视频号 · 小一二爱布布",
                        bounds=(940, 740, 240, 210),
                        actions=["click"],
                    ),
                ],
            ),
            AtspiNode(
                role="text",
                name="Input",
                bounds=(340, 1190, 900, 110),
                states=frozenset({"visible", "editable"}),
            ),
        ],
    )
    atspi = _FakeAtspi(
        AtspiNode(role="application", name="wechat", bounds=(0, 0, 1280, 1322), children=[main_frame])
    )

    clicked_at: list[float] = []

    def _on_click(x: int, _y: int, button: int) -> None:
        if button == 1 and x >= 850:
            clicked_at.append(time.monotonic())

    x11 = _FakeX11(on_click=_on_click)
    x11.visible_windows = {"2097166": "Weixin"}

    pool = SQLCipherPool(db_dir)
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        bootstrap_from_zero=True,
        self_wxid="wxid_self",
        proc_root=proc_root,
        wechat_pid_fn=lambda: 42,
    )
    watcher.sns.allow_test_hosts = True
    ui = UIQueue(
        atspi=atspi,
        x11=x11,
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.05,
    )
    _ = ui

    import wechat_box.watcher.core as watcher_core_mod

    real_scan_fn = watcher_core_mod.scan_proc_for_channels_key
    preclick_scanned_pids: list[list[int]] = []

    def _coldstart_scan(*args, **kwargs):
        stats: dict = {}
        kwargs["stats_out"] = stats
        if clicked_at:
            dt = time.monotonic() - clicked_at[0]
            if dt >= 0.15 and "8388611" not in x11.visible_windows:
                x11.visible_windows["8388611"] = "WeChat"
            # Cold-start Chromium GetFinderObject finishes 4.7s after click (> old 4.5s timeout!)
            if dt >= 4.70 and not (proc_root / "134").exists():
                _write_fake_proc_pid(
                    proc_root,
                    134,
                    cmdline=["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=renderer"],
                    comm="WeChatAppEx.bin",
                    mem_payload=f'{{"resp_json":"{{\\"decode_key\\":\\"{seed}\\"}}"}}'.encode(),
                    base_addr=0x20000,
                )
        res = real_scan_fn(*args, **kwargs)
        if not clicked_at:
            preclick_scanned_pids.append(list(stats.get("pids") or []))
        return res

    watcher_core_mod.scan_proc_for_channels_key = _coldstart_scan
    try:
        info = await watcher.resolve_channels_media("filehelper:7", 0, tier="full")
        assert info is not None, "Cold-start WeChatAppEx viewer timed out before 4.7s GetFinderObject landed"
        assert Path(info["path"]).read_bytes() == plain_mp4
        assert all(42 not in pids for pids in preclick_scanned_pids), (
            f"Pre-click passive scan must skip main wechat PID 42 when UI recovery is active: {preclick_scanned_pids}"
        )
        assert "8388611" in x11.closed_wids
        assert "2097166" not in x11.closed_wids
    finally:
        watcher_core_mod.scan_proc_for_channels_key = real_scan_fn
        await watcher.stop()
        pool.close()
        await runner.cleanup()


def test_xtest_driver_refreshes_viewport_after_dynamic_vnc_resize(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clicking coordinates > 800px tall after a TigerVNC/noVNC RandR resize must NOT clamp to stale 1280x800."""
    import ctypes

    from wechat_box import x11_input

    live_size = [1280, 800]
    motion_events: list[tuple[int, int]] = []

    class _FakeLibX11:
        def XOpenDisplay(self, _name: bytes) -> int:
            return 0x1234

        def XDefaultScreen(self, _dpy: int) -> int:
            return 0

        def XDefaultRootWindow(self, _dpy: int) -> int:
            return 1

        def XGetWindowAttributes(self, _dpy: int, _win: int, attrs_ptr: object) -> int:
            attrs = ctypes.cast(attrs_ptr, ctypes.POINTER(x11_input._XWindowAttributes)).contents
            attrs.width = live_size[0]
            attrs.height = live_size[1]
            return 1

        def XFlush(self, _dpy: int) -> int:
            return 1

        def XSync(self, _dpy: int, _discard: int) -> int:
            return 1

        def XCloseDisplay(self, _dpy: int) -> int:
            return 1

    class _FakeLibXtst:
        def XTestFakeMotionEvent(self, _dpy: int, _scr: int, x: int, y: int, _delay: int) -> int:
            motion_events.append((int(x), int(y)))
            return 1

        def XTestFakeButtonEvent(self, _dpy: int, _btn: int, _is_press: int, _delay: int) -> int:
            return 1

    monkeypatch.setattr(x11_input, "_get_libx11", lambda: _FakeLibX11())
    monkeypatch.setattr(x11_input, "_get_libxtst", lambda: _FakeLibXtst())

    driver = x11_input._XTestDriver(":1", fallback_viewport=(1280, 800))
    backend = x11_input.LinuxX11Backend(
        display=":1",
        jitter=JitterConfig(enabled=False),
        viewport=(1280, 800),
        xtest_driver=driver,
    )

    # First click opens the persistent X11 display at initial 1280x800
    assert driver.click(200, 150) is True
    assert backend.viewport == (1280, 800)

    # Simulate TigerVNC/noVNC RandR resize to 1280x1322 while display connection remains open
    live_size[0], live_size[1] = 1280, 1322

    assert backend.viewport == (1280, 1322)
    assert backend._clamp_coords(494, 1087) == (494, 1087)
    assert driver.click(494, 1087) is True
    assert driver.click(520, 1240) is True
    assert motion_events[-2:] == [(494, 1087), (520, 1240)]


def test_channels_scanner_respects_max_duration_sec_and_reports_pid_comms(tmp_path: Path) -> None:
    """`scan_proc_for_channels_key` must honor `max_duration_sec` and include `pid_comms` in `stats_out`."""
    from wechat_box.channels_key_scanner import scan_proc_for_channels_key

    proc_root = tmp_path / "proc_budget"
    # Create multiple synthetic PIDs with 8 MiB each so an unconstrained scan would read > 24 MiB
    for pid, comm in ((42, "wechat"), (123, "WeChatAppEx.bin"), (124, "WeChatAppEx.bin")):
        _write_fake_proc_pid(
            proc_root,
            pid,
            cmdline=["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin" if pid != 42 else "/opt/wechat/wechat"],
            comm=comm,
            mem_payload=(b"A" * (8 * 1024 * 1024)),
            base_addr=0x20000,
        )

    stats: dict = {}
    res = scan_proc_for_channels_key(
        b"\xff" * 64,
        proc_root=proc_root,
        primary_wechat_pid=42,
        include_primary_wechat=True,
        max_duration_sec=0.0,
        stats_out=stats,
    )
    assert res is None
    assert stats.get("pid_comms") == {124: "WeChatAppEx.bin", 123: "WeChatAppEx.bin", 42: "wechat"}
    assert stats.get("truncated_by_budget") is True
    assert float(stats.get("read_mb") or 0.0) < 8.0


@pytest.mark.asyncio
async def test_channels_ui_recovery_yields_to_concurrent_send_media_and_scans_primary_outside_lock(
    tmp_path: Path,
) -> None:
    """Background Channels key recovery must never starve a concurrent user `send_media` to timeout."""
    import asyncio
    import time

    from PIL import Image

    db_dir = tmp_path / "wxid_starve" / "db_storage"
    contact_db = db_dir / "contact.db"
    msg_db = db_dir / "message_0.db"
    tname = _md5_table("wxid_peer_starve")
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
        INSERT INTO contact VALUES ('wxid_peer_starve', '', 'Alice', '', 1, 0);
        """,
    )
    xml = """<msg><appmsg><type>51</type><finderFeed>
        <objectId>14264358459626428566</objectId>
        <nickname>熊熊村的布布</nickname>
        <desc>提前跨年</desc>
        <mediaList><media><mediaType>4</mediaType><url>https://wxapp.tc.qq.com/251/20302/stodownload?m=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa</url></media></mediaList>
    </finderFeed></appmsg></msg>"""
    _init_plain_db(
        msg_db,
        f"""
        CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT);
        INSERT INTO Name2Id(rowid, user_name) VALUES (1, 'wxid_peer_starve');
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
    conn.execute(f'INSERT INTO "{tname}" VALUES (?, ?, ?, ?, ?, ?)', (47, 90047, 49, 1798688600, 0, xml))
    conn.commit()
    conn.close()

    main_frame = AtspiNode(
        role="frame",
        name="Weixin",
        bounds=(0, 0, 1280, 1322),
        states=frozenset({"visible", "showing", "active"}),
        children=[
            AtspiNode(role="entry", name="Search", bounds=(80, 24, 200, 28), states=frozenset({"visible", "editable"})),
            AtspiNode(role="label", name="Alice", text="Alice", bounds=(360, 24, 200, 28)),
            AtspiNode(
                role="list",
                name="Messages",
                bounds=(301, 81, 978, 1100),
                children=[
                    AtspiNode(
                        role="panel",
                        name="视频号 · 熊熊村的布布",
                        text="视频号 · 熊熊村的布布",
                        bounds=(380, 990, 240, 180),
                        actions=["click"],
                    ),
                ],
            ),
            AtspiNode(
                role="text",
                name="Input",
                bounds=(340, 1190, 900, 110),
                states=frozenset({"visible", "editable"}),
            ),
        ],
    )
    atspi = _FakeAtspi(
        AtspiNode(role="application", name="wechat", bounds=(0, 0, 1280, 1322), children=[main_frame])
    )

    sticker_path = tmp_path / "sticker.png"
    Image.new("RGB", (64, 64), (255, 200, 200)).save(sticker_path, format="PNG")

    class _SendCapableFakeX11(_FakeX11):
        def __init__(self) -> None:
            super().__init__()
            self.visible_windows = {"6291470": "Weixin"}
            self.pasted_png = False

        async def set_clipboard_png(self, data: bytes) -> None:
            self.pasted_png = bool(data)

        async def set_clipboard_files(self, paths) -> None:
            _ = paths

        async def key_press(self, key: str) -> None:
            await super().key_press(key)
            if key == "Return" and self.pasted_png:
                c = sqlite3.connect(str(msg_db))
                c.execute(
                    f'INSERT OR IGNORE INTO "{tname}" VALUES (?, ?, ?, ?, ?, ?)',
                    (48, 90048, 3, 1798688605, 1, ""),
                )
                c.commit()
                c.close()

    x11 = _SendCapableFakeX11()
    pool = SQLCipherPool(db_dir)
    watcher = DBWatcher(pool, tmp_path / "events.db", bootstrap_from_zero=True, self_wxid="wxid_self")
    ui = UIQueue(
        atspi=atspi,
        x11=x11,
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.05,
        send_timeout_s=2.5,
        db_confirm_timeout=2.0,
    )

    clicked_ev = asyncio.Event()
    primary_scan_done_at: list[float] = []

    def _slow_scan(*, include_primary_wechat: bool = True, max_duration_sec: float | None = None):
        _ = max_duration_sec
        if not clicked_ev.is_set() and x11.clicks:
            clicked_ev.set()
        if include_primary_wechat:
            # Sleep 0.8s: if Channels still held UIQueue._lock here, send_media could NOT finish beforehand
            time.sleep(0.8)
            primary_scan_done_at.append(time.monotonic())
            return "recovered_from_primary_after_unlock"
        time.sleep(0.15)
        return None

    try:
        t0 = time.monotonic()
        ch_task = asyncio.create_task(
            ui.recover_channels_decode_key(
                "wxid_peer_starve",
                msg_uid="wxid_peer_starve:47",
                svr_id="90047",
                scan_fn=_slow_scan,
                timeout_sec=8.5,
                poll_interval_sec=0.10,
                skip_initial_scan=True,
            )
        )
        await asyncio.wait_for(clicked_ev.wait(), timeout=2.0)

        send_t0 = time.monotonic()
        send_res = await ui.send_media("wxid_peer_starve", "sticker", sticker_path)
        send_done_at = time.monotonic()
        send_elapsed = send_done_at - send_t0

        ch_res = await ch_task
        total_elapsed = time.monotonic() - t0

        assert send_res["ok"] is True
        assert send_res["local_id"] == 48
        assert send_elapsed < 1.8, f"Concurrent send_media waited too long behind Channels recovery: {send_elapsed:.2f}s"
        assert ch_res == "recovered_from_primary_after_unlock"
        assert len(primary_scan_done_at) == 1
        assert send_done_at < primary_scan_done_at[0], (
            "send_media must acquire UIQueue._lock and finish while slow primary-wechat scan runs outside the lock"
        )
        assert total_elapsed < 3.5
    finally:
        await watcher.stop()
        pool.close()


@pytest.mark.asyncio
async def test_channels_ui_recovery_early_exits_when_no_viewer_window_opens(tmp_path: Path) -> None:
    """When clicking the Channels card opens NO new window after retry, release UIQueue._lock early (~3s, not 8.5s+)."""
    import time

    db_dir = tmp_path / "wxid_nowin" / "db_storage"
    contact_db = db_dir / "contact.db"
    msg_db = db_dir / "message_0.db"
    tname = _md5_table("wxid_peer_nowin")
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
        INSERT INTO contact VALUES ('wxid_peer_nowin', '', 'Bob', '', 1, 0);
        """,
    )
    xml = """<msg><appmsg><type>51</type><finderFeed>
        <objectId>14264358459626428566</objectId>
        <nickname>熊熊村的布布</nickname>
        <mediaList><media><mediaType>4</mediaType><url>https://wxapp.tc.qq.com/251/20302/stodownload?m=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb</url></media></mediaList>
    </finderFeed></appmsg></msg>"""
    _init_plain_db(
        msg_db,
        f"""
        CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT);
        INSERT INTO Name2Id(rowid, user_name) VALUES (1, 'wxid_peer_nowin');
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
    conn.execute(f'INSERT INTO "{tname}" VALUES (?, ?, ?, ?, ?, ?)', (12, 90012, 49, 1798688700, 0, xml))
    conn.commit()
    conn.close()

    main_frame = AtspiNode(
        role="frame",
        name="Weixin",
        bounds=(0, 0, 1280, 1322),
        states=frozenset({"visible", "showing", "active"}),
        children=[
            AtspiNode(role="entry", name="Search", bounds=(80, 24, 200, 28), states=frozenset({"visible", "editable"})),
            AtspiNode(role="label", name="Bob", text="Bob", bounds=(360, 24, 200, 28)),
            AtspiNode(
                role="list",
                name="Messages",
                bounds=(301, 81, 978, 1100),
                children=[
                    AtspiNode(
                        role="panel",
                        name="视频号 · 熊熊村的布布",
                        text="视频号 · 熊熊村的布布",
                        bounds=(380, 990, 240, 180),
                        actions=["click"],
                    ),
                ],
            ),
            AtspiNode(
                role="text",
                name="Input",
                bounds=(340, 1190, 900, 110),
                states=frozenset({"visible", "editable"}),
            ),
        ],
    )
    atspi = _FakeAtspi(
        AtspiNode(role="application", name="wechat", bounds=(0, 0, 1280, 1322), children=[main_frame])
    )
    x11 = _FakeX11()
    x11.visible_windows = {"6291470": "Weixin"}

    pool = SQLCipherPool(db_dir)
    watcher = DBWatcher(pool, tmp_path / "events.db", bootstrap_from_zero=True, self_wxid="wxid_self")
    ui = UIQueue(
        atspi=atspi,
        x11=x11,
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.05,
    )

    def _never_finds(*, include_primary_wechat: bool = True, max_duration_sec: float | None = None):
        _ = (include_primary_wechat, max_duration_sec)
        return None

    try:
        t0 = time.monotonic()
        res = await ui.recover_channels_decode_key(
            "wxid_peer_nowin",
            msg_uid="wxid_peer_nowin:12",
            svr_id="90012",
            scan_fn=_never_finds,
            timeout_sec=8.5,
            poll_interval_sec=0.10,
            skip_initial_scan=True,
        )
        elapsed = time.monotonic() - t0
        assert res is None
        # Both initial click and upper retry click should have been attempted, then early-exited well before 8.5s
        assert len(x11.clicks) >= 2
        assert elapsed < 4.5, f"No-viewer Channels click held lock for {elapsed:.2f}s (expected early exit < 4.5s)"
    finally:
        await watcher.stop()
        pool.close()


@pytest.mark.asyncio
async def test_close_channels_viewer_skips_escape_when_x11_already_closed_popup_despite_stale_atspi(
    tmp_path: Path,
) -> None:
    """After `close_window` closes the only popup X11 window, NEVER fire Escape at main Weixin even if AT-SPI is stale."""
    db_dir = tmp_path / "wxid_noesc" / "db_storage"
    _init_plain_db(
        db_dir / "contact.db",
        "CREATE TABLE contact (username TEXT PRIMARY KEY, alias TEXT, nick_name TEXT, remark TEXT, type INTEGER DEFAULT 1, verify_flag INTEGER DEFAULT 0);",
    )
    # Stale AT-SPI snapshot still shows the closing popup as an active secondary frame!
    main_frame = AtspiNode(
        role="frame",
        name="Weixin",
        bounds=(0, 0, 1280, 1322),
        states=frozenset({"visible", "showing"}),
        children=[
            AtspiNode(role="list", name="Messages", bounds=(301, 81, 978, 1100)),
            AtspiNode(role="text", name="Input", bounds=(340, 1190, 900, 110), states=frozenset({"visible", "editable"})),
        ],
    )
    stale_popup = AtspiNode(
        role="frame",
        name="淡淡定定有钱剩和Bowie的聊天记录",
        bounds=(300, 200, 560, 680),
        states=frozenset({"visible", "showing", "active"}),
    )
    atspi = _FakeAtspi(
        AtspiNode(role="application", name="wechat", bounds=(0, 0, 1280, 1322), children=[main_frame, stale_popup])
    )
    x11 = _FakeX11()
    x11.visible_windows = {
        "6291470": "Weixin",
        "6291556": "淡淡定定有钱剩和Bowie的聊天记录",
    }

    pool = SQLCipherPool(db_dir)
    watcher = DBWatcher(pool, tmp_path / "events.db", bootstrap_from_zero=True, self_wxid="wxid_self")
    ui = UIQueue(
        atspi=atspi,
        x11=x11,
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
    )
    try:
        before_wins = {"6291470": ("Weixin", (0, 0, 1280, 1322))}
        await ui._close_channels_viewer_windows(before_wins)
        assert x11.closed_wids == ["6291556"]
        assert "Escape" not in x11.keys, "Stray Escape after X11 windowclose triggers WeChat's 'Log out?' modal!"

        # Same guarantee for Chat History viewer cleanup
        x11.visible_windows["6291557"] = "Chat History for Alice"
        await ui._close_chat_history_viewer_windows(before_wins)
        assert "6291557" in x11.closed_wids
        assert "Escape" not in x11.keys

        # Slow-unmapping WeChatAppEx viewer (still visible on first list_visible_windows check after windowclose):
        # must poll/wait rather than leaking Escape into main Weixin and popping up "Log out?".
        x11.keys.clear()
        x11.closed_wids.clear()
        slow_checks = {"remaining": 2}
        orig_list = x11.list_visible_windows
        orig_close = x11.close_window

        async def _slow_close(wid: str) -> bool:
            x11.closed_wids.append(wid)
            # Simulate WeChatAppEx taking >180ms to unmap after WM_DELETE_WINDOW
            return True

        async def _slow_list() -> dict[str, tuple[str, tuple[int, int, int, int]]]:
            if "8388627" in x11.visible_windows and "8388627" in x11.closed_wids:
                if slow_checks["remaining"] > 0:
                    slow_checks["remaining"] -= 1
                else:
                    x11.visible_windows.pop("8388627", None)
            return await orig_list()

        x11.visible_windows = {"6291470": "Weixin", "8388627": "WeChat"}
        x11.close_window = _slow_close  # type: ignore[method-assign]
        x11.list_visible_windows = _slow_list  # type: ignore[method-assign]
        await ui._close_channels_viewer_windows(before_wins)
        assert "8388627" in x11.closed_wids
        assert "Escape" not in x11.keys, "Slow-closing WeChatAppEx window must NEVER leak Escape to main Weixin!"

        # Direct _dismiss_overlay_escape with media_preview_window when X11 has only the sole main window: must skip Escape!
        x11.list_visible_windows = orig_list  # type: ignore[method-assign]
        x11.close_window = orig_close  # type: ignore[method-assign]
        x11.visible_windows = {"6291470": "Weixin"}
        dismissed = await ui._dismiss_overlay_escape(
            reason="close_media_preview_window",
            allowed_contexts=frozenset({"media_preview_window"}),
            refresh_root=True,
        )
        assert dismissed is False
        assert "Escape" not in x11.keys
    finally:
        await watcher.stop()
        pool.close()


@pytest.mark.asyncio
async def test_channels_tall_clipped_row_full_width_text_and_wrong_window_retry(tmp_path: Path) -> None:
    """Tall clipped Channels rows must not be dropped; wrong Chat History popup triggers close + scroll + retry."""
    from wechat_box.ui.locators_chat import find_matching_message_row, list_chat_message_rows

    # A. Tall 280px Channels row extending 120px past pane_bottom (1181) must still be returned by list_chat_message_rows
    row_hist = AtspiNode(
        role="list item",
        name="淡淡定定有钱剩和Bowie的聊天记录",
        bounds=(301, 910, 978, 100),
    )
    row_ch_clipped = AtspiNode(
        role="list item",
        name="视频号 · 小一二爱布布",
        bounds=(301, 1020, 978, 280),  # bottom=1300 > pane_bottom(1181)+48, visible=161px
    )
    tree_a = AtspiNode(
        role="application",
        name="wechat",
        bounds=(0, 0, 1280, 1322),
        children=[
            AtspiNode(
                role="frame",
                name="Weixin",
                bounds=(0, 0, 1280, 1322),
                children=[
                    AtspiNode(
                        role="list",
                        name="Messages",
                        bounds=(301, 81, 978, 1100),
                        children=[row_hist, row_ch_clipped],
                    ),
                ],
            )
        ],
    )
    rows_a = list_chat_message_rows(tree_a)
    assert len(rows_a) == 2
    assert rows_a[-1] is row_ch_clipped
    matched = find_matching_message_row(
        rows_a,
        hint_texts=("小一二爱布布", "视频号", "Channels"),
        exclude_hints=("聊天记录", "chat history"),
    )
    assert matched is row_ch_clipped

    # B. E2E wrong-window recovery: first click opens '淡淡定定有钱剩和Bowie的聊天记录' -> closes it (0 Escape),
    #    scrolls down, clicks the newly visible Channels card, and recovers decode_key!
    db_dir = tmp_path / "wxid_wrongwin" / "db_storage"
    contact_db = db_dir / "contact.db"
    msg_db = db_dir / "message_0.db"
    tname = _md5_table("filehelper")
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
        INSERT INTO contact VALUES ('filehelper', '', 'File Transfer', '', 1, 0);
        """,
    )
    xml = """<msg><appmsg><type>51</type><finderFeed>
        <objectId>14264358459626428566</objectId>
        <nickname>小一二爱布布</nickname>
        <desc>测试视频</desc>
        <mediaList><media><mediaType>4</mediaType><url>https://wxapp.tc.qq.com/251/20302/stodownload?m=cccccccccccccccccccccccccccccccc</url></media></mediaList>
    </finderFeed></appmsg></msg>"""
    _init_plain_db(
        msg_db,
        f"""
        CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT);
        INSERT INTO Name2Id(rowid, user_name) VALUES (1, 'filehelper');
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
    conn.execute(f'INSERT INTO "{tname}" VALUES (?, ?, ?, ?, ?, ?)', (19, 90019, 49, 1798713250, 1, xml))
    conn.commit()
    conn.close()

    scrolled = {"count": 0}
    opened_channels = {"ok": False}

    def _build_tree() -> AtspiNode:
        # Before scroll, an older chat-history row sits at the bottom (y=1085..1180);
        # after scrolling (or on retry), the tall Channels card sits at y=860..1150!
        if scrolled["count"] == 0:
            msg_children = [
                AtspiNode(role="list item", name="", bounds=(301, 1085, 978, 95)),
            ]
        else:
            msg_children = [
                AtspiNode(role="list item", name="", bounds=(301, 740, 978, 95)),
                AtspiNode(role="list item", name="", bounds=(301, 860, 978, 290)),
            ]
        return AtspiNode(
            role="application",
            name="wechat",
            bounds=(0, 0, 1280, 1322),
            children=[
                AtspiNode(
                    role="frame",
                    name="Weixin",
                    bounds=(0, 0, 1280, 1322),
                    states=frozenset({"visible", "showing", "active"}),
                    children=[
                        AtspiNode(role="entry", name="Search", bounds=(80, 24, 200, 28), states=frozenset({"visible", "editable"})),
                        AtspiNode(role="label", name="File Transfer", text="File Transfer", bounds=(360, 24, 200, 28)),
                        AtspiNode(role="list", name="Messages", bounds=(301, 81, 978, 1100), children=msg_children),
                        AtspiNode(role="text", name="Input", bounds=(340, 1190, 900, 110), states=frozenset({"visible", "editable"})),
                    ],
                )
            ],
        )

    class _DynamicAtspi:
        def get_wechat_root(self) -> AtspiNode:
            return _build_tree()

        def get_chat_workspace_root(self, **_kw) -> AtspiNode:
            return _build_tree()

        def click_node(self, _node: AtspiNode) -> bool:
            return False

    x11: _FakeX11

    def _on_click(x: int, y: int, button: int) -> None:
        if button == 5:
            scrolled["count"] += 1
            return
        if button == 1 and y >= 1080 and scrolled["count"] == 0:
            # First click landed on the chat history card -> wrong popup window opens!
            x11.visible_windows["6291556"] = "淡淡定定有钱剩和Bowie的聊天记录"
        elif button == 1 and 860 <= y <= 1150 and scrolled["count"] >= 1:
            # Retry click landed on the real Channels card!
            x11.visible_windows["6291999"] = "Channels"
            opened_channels["ok"] = True

    x11 = _FakeX11(on_click=_on_click)
    x11.visible_windows = {"6291470": "Weixin"}

    pool = SQLCipherPool(db_dir)
    watcher = DBWatcher(pool, tmp_path / "events.db", bootstrap_from_zero=True, self_wxid="wxid_self")
    # switch_settle_sec=0.0 disables pre-click scroll so we specifically test the wrong-window retry path too!
    ui = UIQueue(
        atspi=_DynamicAtspi(),  # type: ignore[arg-type]
        x11=x11,
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
    )

    def _scan(*, include_primary_wechat: bool = True, max_duration_sec: float | None = None, should_abort=None):
        _ = (include_primary_wechat, max_duration_sec, should_abort)
        return "2136343393" if opened_channels["ok"] else None

    try:
        key = await ui.recover_channels_decode_key(
            "filehelper",
            msg_uid="filehelper:19",
            svr_id="90019",
            scan_fn=_scan,
            timeout_sec=4.0,
            poll_interval_sec=0.05,
            skip_initial_scan=True,
        )
        assert key == "2136343393"
        assert "6291556" in x11.closed_wids, "Wrong Chat History window must be closed immediately"
        assert "6291999" in x11.closed_wids, "Channels viewer window must be closed after key recovery"
        assert "6291470" not in x11.closed_wids
        assert "Escape" not in x11.keys
        assert scrolled["count"] >= 1
    finally:
        await watcher.stop()
        pool.close()


def test_channels_scanner_prefilter_and_cooperative_should_abort(tmp_path: Path) -> None:
    """Fast literal prefilter must match all tagged key forms and honor `should_abort` immediately."""
    from wechat_box.channels_key_scanner import (
        _iter_ascii_tagged_seeds,
        _iter_utf16le_tagged_seeds,
        scan_proc_for_channels_key,
    )

    sample = (
        b'{"decode_key":"1111111","decodeKey":2222222,"videoDecodeKey":"3333333",'
        b'\\"seed\\":\\"4444444\\",\'seed\':5555555,"encKey":"6666666"}'
    )
    ascii_hits = set(_iter_ascii_tagged_seeds(sample))
    assert {1111111, 2222222, 3333333, 4444444, 5555555, 6666666}.issubset(ascii_hits)

    u16_sample = '{"decode_key":"7777777","videoDecodeKey":"8888888"}'.encode("utf-16le")
    u16_hits = set(_iter_utf16le_tagged_seeds(u16_sample))
    assert {7777777, 8888888}.issubset(u16_hits)

    proc_root = tmp_path / "proc_abort"
    _write_fake_proc_pid(
        proc_root,
        200,
        cmdline=["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=renderer"],
        comm="WeChatAppEx.bin",
        mem_payload=(b"B" * (4 * 1024 * 1024)),
        base_addr=0x20000,
    )
    stats: dict = {}
    res = scan_proc_for_channels_key(
        b"\xff" * 64,
        proc_root=proc_root,
        include_primary_wechat=False,
        max_duration_sec=10.0,
        should_abort=lambda: True,
        stats_out=stats,
    )
    assert res is None
    assert stats.get("truncated_by_budget") is True
    assert float(stats.get("read_mb") or 0.0) == 0.0


def test_discover_and_scan_channels_renderer_with_real_chromium_crashpad_handler_pid_flags(
    tmp_path: Path,
) -> None:
    """Real Linux WeChatAppEx child processes carry `--crashpad-handler-pid=<N>` and must NEVER be skipped."""
    from wechat_box.channels_key_scanner import discover_channels_pids, scan_proc_for_channels_key

    seed = 2948571639
    plain_mp4 = b"\x00\x00\x00 ftypisom\x00\x00\x02\x00isomiso2avc1mp41" + (b"\x5a" * 4096)
    enc_head = xor_keystream(plain_mp4[:256], isaac64_keystream(seed, 256))

    proc_root = tmp_path / "proc_real_chromium"
    # Primary WeChat process
    _write_fake_proc_pid(
        proc_root,
        101,
        cmdline=["/opt/wechat/wechat"],
        comm="weixin",
        mem_payload=b"\x00" * 4096,
        base_addr=0x20000,
    )
    # WeChatAppEx Browser main process (PID 123: NO --crashpad-handler-pid flag, no decode_key)
    _write_fake_proc_pid(
        proc_root,
        123,
        cmdline=["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--no-sandbox", "--lang=zh-CN"],
        comm="WeChatAppEx.bin",
        mem_payload=b"browser-ui-shell-without-key" * 64,
        base_addr=0x20000,
    )
    # Actual crashpad handler daemon (PID 125: MUST be skipped)
    _write_fake_proc_pid(
        proc_root,
        125,
        cmdline=[
            "/opt/wechat/RadiumWMPF/runtime/chrome_crashpad_handler",
            "--monitor-self",
            "--database=/var/lib/wechat/.xwechat/crashinfo",
        ],
        comm="chrome_crashpad",
        mem_payload=f'{{"decode_key":"{seed}"}}'.encode(),
        base_addr=0x20000,
    )
    # NetworkService utility child (PID 140: carries --crashpad-handler-pid=125)
    _write_fake_proc_pid(
        proc_root,
        140,
        cmdline=[
            "/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin",
            "--type=utility",
            "--utility-sub-type=network.mojom.NetworkService",
            "--no-sandbox",
            "--crashpad-handler-pid=125",
        ],
        comm="WeChatAppEx.bin",
        mem_payload=b"network-cache-only" * 64,
        base_addr=0x20000,
    )
    # Renderer child forked from zygote (PID 156: carries --crashpad-handler-pid=125 and --enable-crash-reporter)
    renderer_json = (
        '{"err_msg":"H5ExtTransfer:ok","resp_json":"{\\"data\\":{\\"object\\":{\\"id\\":\\"14264358459626428566\\",'
        f'\\"object_desc\\":{{\\"media\\":[{{\\"decode_key\\":\\"{seed}\\"}}]}}}}}}"}}'
    ).encode()
    _write_fake_proc_pid(
        proc_root,
        156,
        cmdline=[
            "/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin",
            "--type=renderer",
            "--no-sandbox",
            "--enable-crash-reporter=,",
            "--crashpad-handler-pid=125",
        ],
        comm="WeChatAppEx.bin",
        mem_payload=(b"\x00" * 1024) + renderer_json + (b"\x00" * 1024),
        base_addr=0x20000,
    )

    pids = discover_channels_pids(proc_root, primary_wechat_pid=101, include_primary_wechat=False)
    assert 125 not in pids, "chrome_crashpad_handler daemon must be excluded"
    assert 156 in pids, "WeChatAppEx renderer with --crashpad-handler-pid=125 must NOT be excluded!"
    assert 140 in pids, "WeChatAppEx NetworkService utility with --crashpad-handler-pid=125 must NOT be excluded!"
    assert pids[0] == 156, f"Renderer PID 156 must be scanned before browser PID 123, got {pids}"

    stats: dict = {}
    recovered = scan_proc_for_channels_key(
        enc_head,
        proc_root=proc_root,
        primary_wechat_pid=101,
        include_primary_wechat=False,
        object_id="14264358459626428566",
        stats_out=stats,
    )
    assert recovered == str(seed)


@pytest.mark.asyncio
async def test_e2e_channels_recovers_fresh_finder_web_stream_when_chat_xml_url_uses_different_key_or_expired(
    tmp_path: Path,
) -> None:
    """When WeChatAppEx returns a fresh `web=1` `(url, url_token, decode_key)` distinct from the chat XML stream (or chat XML expired), recover and decrypt the fresh stream without cross-feed mixup."""
    seed_chat_stale = 1111111111
    seed_web_fresh = 2222222222
    seed_other_feed = 3333333333

    plain_target_mp4 = b"\x00\x00\x00 ftypisom\x00\x00\x02\x00isomiso2avc1mp41" + (b"\x6d" * 160_000)
    plain_other_mp4 = b"\x00\x00\x00 ftypisom\x00\x00\x02\x00isomiso2avc1mp41" + (b"\x3e" * 160_000)

    enc_chat_mp4 = xor_keystream(plain_target_mp4, isaac64_keystream(seed_chat_stale, 131072))
    enc_web_fresh_mp4 = xor_keystream(plain_target_mp4, isaac64_keystream(seed_web_fresh, 131072))
    enc_other_feed_mp4 = xor_keystream(plain_other_mp4, isaac64_keystream(seed_other_feed, 131072))

    async def _serve_stodownload(req: web.Request) -> web.Response:
        efk = req.query.get("encfilekey", "")
        tok = req.query.get("token", "")
        if efk == "EXPIRED_CHAT_EFK":
            return web.Response(status=403, text="expired token")
        if efk == "CHAT_SHARE_EFK" and tok == "chat_tok":
            payload = enc_chat_mp4
        elif efk == "FRESH_WEB_EFK" and tok == "fresh_web_tok":
            payload = enc_web_fresh_mp4
        elif efk == "OTHER_FEED_EFK" and tok == "other_tok":
            payload = enc_other_feed_mp4
        else:
            return web.Response(status=403, text="bad token")

        rng = req.headers.get("Range", "")
        if rng.startswith("bytes=0-"):
            end_s = rng.removeprefix("bytes=0-").strip()
            end_i = int(end_s) if end_s.isdigit() else 511
            sl = payload[: end_i + 1]
            return web.Response(
                status=206,
                body=sl,
                headers={
                    "Content-Type": "video/mp4",
                    "Content-Range": f"bytes 0-{len(sl) - 1}/{len(payload)}",
                    "X-encflag": "1",
                    "X-enclen": "131072",
                },
            )
        return web.Response(
            body=payload,
            headers={"Content-Type": "video/mp4", "X-encflag": "1", "X-enclen": "131072"},
        )

    cdn_app = web.Application()
    cdn_app.router.add_get("/251/20302/stodownload", _serve_stodownload)
    runner = web.AppRunner(cdn_app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    proc_root = tmp_path / "proc_fresh_stream"
    # Pre-existing WeChatAppEx renderer already holds a DIFFERENT previously watched feed (`9999999999999999999`)
    other_feed_json = (
        '{"resp_json":"{\\"data\\":{\\"object\\":{\\"id\\":\\"9999999999999999999\\",'
        '\\"object_desc\\":{\\"media\\":[{\\"url\\":\\"http:\\\\/\\\\/127.0.0.1:'
        f'{port}\\\\/251\\\\/20302\\\\/stodownload?encfilekey=OTHER_FEED_EFK\\\\u0026web=1\\",'
        '\\"url_token\\":\\"\\\\u0026token=other_tok\\",'
        f'\\"decode_key\\":\\"{seed_other_feed}\\"}}]}}}}"}}'
    ).encode()
    _write_fake_proc_pid(
        proc_root,
        156,
        cmdline=[
            "/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin",
            "--type=renderer",
            "--no-sandbox",
            "--crashpad-handler-pid=125",
        ],
        comm="WeChatAppEx.bin",
        mem_payload=(b"\x00" * 1024) + other_feed_json + (b"\x00" * 1024),
        base_addr=0x20000,
    )

    # Target objectId 14264358459626428566 serialized as signed int64 (-4182385614083123050) in UTF-16LE V8 string,
    # with thumb_url + thumb_url_token placed BEFORE url + url_token to verify thumb tokens never hijack video url_token!
    signed_target_oid = str(14264358459626428566 - (1 << 64))
    target_feed_u16 = (
        '{"err_msg":"H5ExtTransfer:ok","resp_json":"{\\"data\\":{\\"object\\":{'
        f'\\"id\\":\\"{signed_target_oid}\\",\\"description\\":\\"跨年烟花视频\\",'
        '\\"object_desc\\":{\\"media\\":[{'
        f'\\"thumb_url\\":\\"http:\\\\/\\\\/127.0.0.1:{port}\\\\/251\\\\/20304\\\\/stodownload?encfilekey=THUMB_EFK\\",'
        '\\"thumb_url_token\\":\\"\\\\u0026token=wrong_thumb_tok\\",'
        '\\"url\\":\\"http:\\\\/\\\\/127.0.0.1:'
        f'{port}\\\\/251\\\\/20302\\\\/stodownload?encfilekey=FRESH_WEB_EFK\\\\u0026a=1\\\\u0026bizid=1023\\\\u0026dotrans=0\\\\u0026m=19a08096a73f2a274bc857de3c2fbed5\\\\u0026web=1\\",'
        '\\"url_token\\":\\"\\\\u0026token=fresh_web_tok\\",'
        f'\\"decode_key\\":\\"{seed_web_fresh}\\"}}]}}}}"}}'
    ).encode("utf-16le")

    db_dir = tmp_path / "wxid_fresh" / "db_storage"
    contact_db = db_dir / "contact.db"
    msg_db = db_dir / "message_0.db"
    tname = _md5_table("wxid_3hfq3noest6p22")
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
        INSERT INTO contact VALUES ('wxid_3hfq3noest6p22', '', '宝子', '', 1, 0);
        """,
    )
    # Row 87: m= is empty and chat URL uses CHAT_SHARE_EFK (encrypted with seed_chat_stale, NOT seed_web_fresh!)
    xml_87 = f"""<msg><appmsg><type>51</type><finderFeed>
        <objectId>14264358459626428566</objectId>
        <objectNonceId>8046877030770906689_0_0_0_0_0</objectNonceId>
        <nickname>宝子视频号</nickname>
        <desc>跨年烟花视频</desc>
        <mediaList><media>
            <mediaType>4</mediaType>
            <url><![CDATA[http://127.0.0.1:{port}/251/20302/stodownload?encfilekey=CHAT_SHARE_EFK&bizid=1023&dotrans=0&hy=SH&idx=1&m=&uzid=7a1ac&token=chat_tok&ftype=201]]></url>
            <width>1080.0</width>
            <height>1920.0</height>
            <videoPlayDuration>15</videoPlayDuration>
        </media></mediaList>
    </finderFeed></appmsg></msg>"""
    # Row 88: chat XML URL token has already expired (HTTP 403), must still recover via WeChatAppEx fresh stream!
    xml_88 = f"""<msg><appmsg><type>51</type><finderFeed>
        <objectId>14264358459626428566</objectId>
        <nickname>宝子视频号</nickname>
        <desc>跨年烟花视频</desc>
        <mediaList><media>
            <mediaType>4</mediaType>
            <url><![CDATA[http://127.0.0.1:{port}/251/20302/stodownload?encfilekey=EXPIRED_CHAT_EFK&m=&token=expired]]></url>
            <videoPlayDuration>15</videoPlayDuration>
        </media></mediaList>
    </finderFeed></appmsg></msg>"""

    _init_plain_db(
        msg_db,
        f"""
        CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT);
        INSERT INTO Name2Id(rowid, user_name) VALUES (1, 'wxid_3hfq3noest6p22');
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
    conn.execute(f'INSERT INTO "{tname}" VALUES (?, ?, ?, ?, ?, ?)', (87, 90087, 49, 1798729800, 0, xml_87))
    conn.execute(f'INSERT INTO "{tname}" VALUES (?, ?, ?, ?, ?, ?)', (88, 90088, 49, 1798729810, 0, xml_88))
    conn.commit()
    conn.close()

    main_frame = AtspiNode(
        role="frame",
        name="Weixin",
        bounds=(0, 0, 1280, 1322),
        states=frozenset({"visible", "showing", "active"}),
        children=[
            AtspiNode(role="entry", name="Search", bounds=(80, 24, 200, 28), states=frozenset({"visible", "editable"})),
            AtspiNode(role="label", name="宝子", text="宝子", bounds=(360, 24, 200, 28)),
            AtspiNode(
                role="list",
                name="Messages",
                bounds=(301, 81, 978, 1100),
                children=[
                    AtspiNode(
                        role="list item",
                        name="视频号 · 宝子视频号 跨年烟花视频",
                        bounds=(301, 890, 978, 280),
                    ),
                ],
            ),
            AtspiNode(role="text", name="Input", bounds=(340, 1190, 900, 110), states=frozenset({"visible", "editable"})),
        ],
    )
    atspi = _FakeAtspi(
        AtspiNode(role="application", name="wechat", bounds=(0, 0, 1280, 1322), children=[main_frame])
    )

    x11: _FakeX11

    def _on_click(x: int, y: int, button: int) -> None:
        if button == 1 and 340 <= x <= 680 and 890 <= y <= 1160:
            x11.visible_windows["8388611"] = "WeChat"
            _write_fake_proc_pid(
                proc_root,
                156,
                cmdline=[
                    "/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin",
                    "--type=renderer",
                    "--no-sandbox",
                    "--crashpad-handler-pid=125",
                ],
                comm="WeChatAppEx.bin",
                mem_payload=(b"\x00" * 1024) + other_feed_json + (b"\x00" * 1024) + target_feed_u16 + (b"\x00" * 1024),
                base_addr=0x20000,
            )

    x11 = _FakeX11(on_click=_on_click)
    x11.visible_windows = {"6291470": "Weixin"}

    try:
        pool = SQLCipherPool(db_dir)
        watcher = DBWatcher(pool, tmp_path / "events.db", bootstrap_from_zero=True, proc_root=proc_root, self_wxid="wxid_self")
        watcher.sns.allow_test_hosts = True
        _ui = UIQueue(
            atspi=atspi,
            x11=x11,
            watcher=watcher,
            jitter=JitterConfig(enabled=False),
            switch_settle_sec=0.02,
        )
        try:
            info87 = await watcher.resolve_channels_media("wxid_3hfq3noest6p22:87", 0, tier="full")
            assert info87 is not None
            assert info87["mime"] == "video/mp4"
            assert Path(info87["path"]).read_bytes() == plain_target_mp4, (
                "Must decrypt target feed's fresh web=1 MP4 stream and NEVER return OTHER_FEED_EFK!"
            )
            assert "8388611" in x11.closed_wids

            info88 = await watcher.resolve_channels_media("wxid_3hfq3noest6p22:88", 0, tier="full")
            assert info88 is not None
            assert info88["mime"] == "video/mp4"
            assert Path(info88["path"]).read_bytes() == plain_target_mp4
        finally:
            await watcher.stop()
            pool.close()
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_channels_ui_card_click_skips_short_text_row_and_waits_after_upper_retry_click(
    tmp_path: Path,
) -> None:
    """Short plain-text rows mentioning '视频号' must be ignored, and upper retry click must get post-click scan time."""
    import time

    db_dir = tmp_path / "wxid_retry_wait" / "db_storage"
    contact_db = db_dir / "contact.db"
    msg_db = db_dir / "message_0.db"
    tname = _md5_table("wxid_3hfq3noest6p22")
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
        INSERT INTO contact VALUES ('wxid_3hfq3noest6p22', '', '宝子', '', 1, 0);
        """,
    )
    xml = """<msg><appmsg><type>51</type><finderFeed>
        <objectId>14264358459626428566</objectId>
        <nickname>测试作者</nickname>
        <mediaList><media><mediaType>4</mediaType><url>https://wxapp.tc.qq.com/251/20302/stodownload?m=dddddddddddddddddddddddddddddddd</url></media></mediaList>
    </finderFeed></appmsg></msg>"""
    _init_plain_db(
        msg_db,
        f"""
        CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT);
        INSERT INTO Name2Id(rowid, user_name) VALUES (1, 'wxid_3hfq3noest6p22');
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
    conn.execute(f'INSERT INTO "{tname}" VALUES (?, ?, ?, ?, ?, ?)', (86, 90086, 1, 1798729700, 0, "视频号的视频还是拉取不到"))
    conn.execute(f'INSERT INTO "{tname}" VALUES (?, ?, ?, ?, ?, ?)', (87, 90087, 49, 1798729800, 0, xml))
    conn.commit()
    conn.close()

    # Older short 52px text row contains "视频号", while bottom 260px Channels card row has unlabeled QML text
    # OR generic label; only clicks in the upper video cover area (y <= 1025) open the WeChat viewer window!
    main_frame = AtspiNode(
        role="frame",
        name="Weixin",
        bounds=(0, 0, 1280, 1322),
        states=frozenset({"visible", "showing", "active"}),
        children=[
            AtspiNode(role="entry", name="Search", bounds=(80, 24, 200, 28), states=frozenset({"visible", "editable"})),
            AtspiNode(role="label", name="宝子", text="宝子", bounds=(360, 24, 200, 28)),
            AtspiNode(
                role="list",
                name="Messages",
                bounds=(301, 81, 978, 1100),
                children=[
                    AtspiNode(
                        role="list item",
                        name="视频号的视频还是拉取不到",
                        bounds=(301, 840, 978, 52),
                    ),
                    AtspiNode(
                        role="list item",
                        name="",
                        bounds=(301, 921, 978, 260),
                    ),
                ],
            ),
            AtspiNode(role="text", name="Input", bounds=(340, 1190, 900, 110), states=frozenset({"visible", "editable"})),
        ],
    )

    class _NoActionAtspi(_FakeAtspi):
        def click_node(self, _node: AtspiNode) -> bool:
            return False

    viewer_ready = {"ok": False}
    x11: _FakeX11

    def _on_click(x: int, y: int, button: int) -> None:
        _ = x
        # Clicking the 52px text row (840..892) or the lower footer of the card (> 1025) does NOT open the viewer;
        # only clicking the video cover region (921..1025) opens the WeChat viewer window!
        if button == 1 and 921 <= y <= 1025:
            x11.visible_windows["8388611"] = "WeChat"
            viewer_ready["ok"] = True

    x11 = _FakeX11(on_click=_on_click)
    x11.visible_windows = {"6291470": "Weixin"}

    pool = SQLCipherPool(db_dir)
    watcher = DBWatcher(pool, tmp_path / "events.db", bootstrap_from_zero=True, self_wxid="wxid_self")
    ui = UIQueue(
        atspi=_NoActionAtspi(
            AtspiNode(role="application", name="wechat", bounds=(0, 0, 1280, 1322), children=[main_frame])
        ),
        x11=x11,
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.05,
    )

    def _slow_pre_viewer_scan(
        *,
        include_primary_wechat: bool = True,
        max_duration_sec: float | None = None,
        should_abort=None,
    ):
        _ = (include_primary_wechat, should_abort)
        if viewer_ready["ok"]:
            return "recovered_after_cover_click"
        # Simulate scan taking up to its allowed budget (2.79s in production before viewer opened!)
        budget = 3.1 if max_duration_sec is None else min(3.1, float(max_duration_sec))
        time.sleep(min(budget, 2.95))
        return None

    try:
        res = await ui.recover_channels_decode_key(
            "wxid_3hfq3noest6p22",
            msg_uid="wxid_3hfq3noest6p22:87",
            svr_id="90087",
            scan_fn=_slow_pre_viewer_scan,
            timeout_sec=6.0,
            poll_interval_sec=0.05,
            skip_initial_scan=True,
        )
        assert res == "recovered_after_cover_click"
        assert all(not (840 <= cy <= 892) for _cx, cy, btn in x11.clicks if btn == 1), (
            "Must never click the 52px plain-text row mentioning '视频号'"
        )
        assert "8388611" in x11.closed_wids
    finally:
        await watcher.stop()
        pool.close()


def test_appex_wrapper_adds_cpu_ram_caps_and_upgrades_legacy_wrapper(tmp_path: Path) -> None:
    from wechat_box.process import ensure_wechat_appex_no_sandbox_wrapper

    opt_wechat = tmp_path / "opt_wechat"
    runtime_dir = opt_wechat / "RadiumWMPF" / "runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    wechat_elf = b"\x7fELF\x02\x01\x01\x00WECHAT"
    appex_elf = b"\x7fELF\x02\x01\x01\x00APPEX"
    (opt_wechat / "wechat").write_bytes(wechat_elf)
    (runtime_dir / "WeChatAppEx").write_bytes(appex_elf)

    # Pre-existing legacy wrapper in persistent .xwechat volume (only `--no-sandbox`, missing caps)
    wechat_home = tmp_path / "wechat_home"
    hot_dir = wechat_home / ".xwechat" / "radium" / "v1"
    hot_dir.mkdir(parents=True, exist_ok=True)
    (hot_dir / "WeChatAppEx.bin").write_bytes(appex_elf)
    (hot_dir / "WeChatAppEx").write_text(
        '#!/bin/sh\nexec "$(dirname "$0")/WeChatAppEx.bin" --no-sandbox "$@"\n',
        encoding="utf-8",
    )

    wrapped = ensure_wechat_appex_no_sandbox_wrapper(
        wechat_bin=opt_wechat / "wechat",
        wechat_home=wechat_home,
        force=True,
    )
    assert len(wrapped) == 2
    for target_dir in (runtime_dir, hot_dir):
        assert (target_dir / "WeChatAppEx.bin").read_bytes() == appex_elf
        txt = (target_dir / "WeChatAppEx").read_text(encoding="utf-8")
        assert "--no-sandbox" in txt
        assert "--disable-gpu" in txt
        assert "--renderer-process-limit=3" in txt

    # Already upgraded -> idempotent no-op
    assert (
        ensure_wechat_appex_no_sandbox_wrapper(
            wechat_bin=opt_wechat / "wechat",
            wechat_home=wechat_home,
            force=True,
        )
        == []
    )


def test_reap_idle_wechat_appex_renderers_safety_and_reclaim(tmp_path: Path) -> None:
    import signal

    from wechat_box.process import reap_idle_wechat_appex_renderers

    proc_root = tmp_path / "proc_reap"
    proc_root.mkdir(parents=True, exist_ok=True)

    def _mk_proc(pid: int, ppid: int, comm: str, cmd: list[str], rss_mb: int, start_ticks: int) -> None:
        pdir = proc_root / str(pid)
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "comm").write_text(f"{comm}\n", encoding="utf-8")
        (pdir / "cmdline").write_bytes(b"\x00".join(s.encode("utf-8") for s in cmd) + b"\x00")
        (pdir / "status").write_text(f"Name:\t{comm}\nVmRSS:\t{rss_mb * 1024} kB\n", encoding="utf-8")
        # /proc/<pid>/stat after ')': state(0) ppid(1) ... starttime(19) (field 22 overall)
        fields = ["S", str(ppid)] + ["0"] * 17 + [str(start_ticks)] + ["0"] * 5
        (pdir / "stat").write_text(f"{pid} ({comm}) " + " ".join(fields) + "\n", encoding="utf-8")

    # Uptime = 1000.0s, CLK_TCK = 100 -> start_ticks=50000 is 500s old; start_ticks=99500 is 5s old
    (proc_root / "uptime").write_text("1000.00 2000.00\n", encoding="utf-8")

    _mk_proc(42, 7, "wechat", ["/opt/wechat/wechat"], 300, 1000)
    _mk_proc(123, 42, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--no-sandbox"], 220, 2000)
    _mk_proc(141, 123, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=zygote"], 35, 2100)
    _mk_proc(
        155,
        123,
        "WeChatAppEx.bin",
        ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=utility", "--utility-sub-type=network.mojom.NetworkService"],
        70,
        2200,
    )
    _mk_proc(254, 42, "wxocr", ["/opt/wechat/wxocr"], 25, 2300)
    # 4 idle old renderers (total 400 MB) + 1 brand-new renderer (5s old, 60 MB)
    _mk_proc(501, 141, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=renderer"], 110, 50000)
    _mk_proc(502, 141, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=renderer"], 100, 52000)
    _mk_proc(503, 141, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=renderer"], 95, 54000)
    _mk_proc(504, 141, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=renderer"], 95, 56000)
    _mk_proc(505, 141, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=renderer"], 60, 99500)

    killed: list[tuple[int, int]] = []

    def _fake_kill(pid: int, sig: int) -> None:
        killed.append((pid, sig))

    # 1. Fail safe when visible_window_pids is None (xdotool error/unavailable)
    assert (
        reap_idle_wechat_appex_renderers(
            proc_root=proc_root,
            visible_window_pids=None,
            visible_window_titles=(),
            kill_fn=_fake_kill,
            clk_tck=100,
        )
        == []
    )
    assert killed == []

    # 2. Fail safe when a WeChatAppEx window is visibly open (pid=123 owns an open window)
    assert (
        reap_idle_wechat_appex_renderers(
            proc_root=proc_root,
            visible_window_pids={42, 123},
            visible_window_titles=("Weixin", "WeChat"),
            kill_fn=_fake_kill,
            clk_tck=100,
        )
        == []
    )
    assert killed == []

    # 3. Fail safe when a Channels/Mini-Program title is visible even if window PID is missing
    assert (
        reap_idle_wechat_appex_renderers(
            proc_root=proc_root,
            visible_window_pids={42},
            visible_window_titles=("Weixin", "视频号"),
            kill_fn=_fake_kill,
            clk_tck=100,
        )
        == []
    )
    assert killed == []

    # 4. Periodic hygiene: only main Weixin (pid=42) visible -> reaps old renderers (501..504),
    # spares brand-new 505 (< min_age_sec=20) and NEVER touches main/browser/zygote/utility/wxocr!
    reaped = reap_idle_wechat_appex_renderers(
        proc_root=proc_root,
        visible_window_pids={42},
        visible_window_titles=("Weixin",),
        max_idle_renderers=2,
        max_idle_rss_mb=256.0,
        min_age_sec=20.0,
        kill_fn=_fake_kill,
        clk_tck=100,
    )
    assert reaped == [501, 502, 503, 504]
    assert killed == [(501, signal.SIGTERM), (502, signal.SIGTERM), (503, signal.SIGTERM), (504, signal.SIGTERM)]
    assert not any(pid in {42, 123, 141, 155, 254, 505} for pid, _ in killed)

    # 5. Post-Channels-close explicit reap (`force_reap_all=True, min_age_sec=0.0`): also reaps 505
    killed.clear()
    reaped_all = reap_idle_wechat_appex_renderers(
        proc_root=proc_root,
        visible_window_pids={42},
        visible_window_titles=("Weixin",),
        force_reap_all=True,
        min_age_sec=0.0,
        kill_fn=_fake_kill,
        clk_tck=100,
    )
    assert reaped_all == [501, 502, 503, 504, 505]


def test_channels_scanner_records_open_failed_pids_on_eacces(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import errno
    import os

    from wechat_box.channels_key_scanner import scan_proc_for_channels_key

    seed = 2136343393
    plain_mp4 = b"\x00\x00\x00 ftypisom\x00\x00\x02\x00isomiso2avc1mp41" + (b"\x55" * 4096)
    enc_mp4 = xor_keystream(plain_mp4, isaac64_keystream(seed, len(plain_mp4)))

    proc_root = tmp_path / "proc_eacces"
    _write_fake_proc_pid(
        proc_root,
        4200,
        cmdline=["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=renderer", "--crashpad-handler-pid=132"],
        comm="WeChatAppEx.bin",
        mem_payload=b"\x00" * 4096,
        base_addr=0x20000,
    )
    _write_fake_proc_pid(
        proc_root,
        4100,
        cmdline=["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--no-sandbox"],
        comm="WeChatAppEx.bin",
        mem_payload=f'{{"decode_key":"{seed}"}}'.encode(),
        base_addr=0x30000,
    )

    real_open = os.open

    def _deny_renderer_open(path: str, flags: int, *args, **kwargs):
        if str(path).endswith(os.path.join("4200", "mem")):
            raise PermissionError(errno.EACCES, "Permission denied", path)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", _deny_renderer_open)

    stats: dict[str, object] = {}
    found = scan_proc_for_channels_key(
        enc_mp4[:256],
        proc_root=proc_root,
        include_primary_wechat=False,
        is_video=True,
        stats_out=stats,
    )
    assert found == str(seed)
    assert stats.get("open_failed_pids") == {4200: errno.EACCES}


def test_discover_channels_pids_skips_truncated_crashpad_and_ranks_appex_ahead_of_wx_helpers(
    tmp_path: Path,
) -> None:
    from wechat_box.channels_key_scanner import discover_channels_pids

    proc_root = tmp_path / "proc_order"
    _write_fake_proc_pid(proc_root, 42, cmdline=["/opt/wechat/wechat"], comm="wechat", mem_payload=b"\x00" * 64, base_addr=0x10000)
    # Linux truncates /proc/<pid>/comm to 15 chars: "crashpad_handler" -> "crashpad_handle"
    _write_fake_proc_pid(
        proc_root,
        136,
        cmdline=["/opt/wechat/RadiumWMPF/runtime/crashpad_handler", "--no-rate-limit"],
        comm="crashpad_handle",
        mem_payload=b"\x00" * 64,
        base_addr=0x10000,
    )
    _write_fake_proc_pid(proc_root, 124, cmdline=["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--no-sandbox"], comm="WeChatAppEx.bin", mem_payload=b"\x00" * 64, base_addr=0x10000)
    _write_fake_proc_pid(
        proc_root,
        156,
        cmdline=["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=utility", "--utility-sub-type=network.mojom.NetworkService"],
        comm="WeChatAppEx.bin",
        mem_payload=b"\x00" * 64,
        base_addr=0x10000,
    )
    _write_fake_proc_pid(proc_root, 242, cmdline=["/opt/wechat/wxocr", "--crashpad-handler-pid=46"], comm="wxocr", mem_payload=b"\x00" * 64, base_addr=0x10000)
    _write_fake_proc_pid(proc_root, 283, cmdline=["/opt/wechat/wxplayer", "--crashpad-handler-pid=46"], comm="wxplayer", mem_payload=b"\x00" * 64, base_addr=0x10000)
    _write_fake_proc_pid(proc_root, 302, cmdline=["/opt/wechat/wxutility", "--crashpad-handler-pid=46"], comm="wxutility", mem_payload=b"\x00" * 64, base_addr=0x10000)
    _write_fake_proc_pid(proc_root, 361, cmdline=["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=renderer"], comm="WeChatAppEx.bin", mem_payload=b"\x00" * 64, base_addr=0x10000)
    _write_fake_proc_pid(proc_root, 416, cmdline=["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=renderer"], comm="WeChatAppEx.bin", mem_payload=b"\x00" * 64, base_addr=0x10000)

    pids = discover_channels_pids(proc_root, primary_wechat_pid=42, include_primary_wechat=False)
    assert 136 not in pids, "15-char truncated crashpad_handle must never be scanned"
    assert pids[:4] == [416, 361, 156, 124], f"AppEx renderers + NetworkService + browser must precede wxocr/wxplayer/wxutility, got {pids}"


def test_channels_scanner_two_phase_reaches_second_renderer_and_records_scanned_pids(
    tmp_path: Path,
) -> None:
    from wechat_box.channels_key_scanner import scan_proc_for_channels_key

    seed = 77889911223344
    plain_mp4 = b"\x00\x00\x00 ftypisom\x00\x00\x02\x00isomiso2avc1mp41" + (b"\x44" * 4096)
    enc_mp4 = xor_keystream(plain_mp4, isaac64_keystream(seed, len(plain_mp4)))

    proc_root = tmp_path / "proc_two_phase"
    # Higher PID (416): full of noisy fake anchor hits (no tagged decode_key)
    noisy_block = (
        b"https://wxapp.tc.qq.com/251/20302/stodownload?encfilekey=NOISEKEY1234567890&m=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa "
        + b" 11111111 22222222 33333333 44444444 55555555 "
    ) * 400
    _write_fake_proc_pid(
        proc_root,
        416,
        cmdline=["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=renderer"],
        comm="WeChatAppEx.bin",
        mem_payload=noisy_block,
        base_addr=0x20000,
    )
    # Lower PID (361): holds the real tagged decode_key
    _write_fake_proc_pid(
        proc_root,
        361,
        cmdline=["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=renderer"],
        comm="WeChatAppEx.bin",
        mem_payload=f'{{"decode_key":"{seed}"}}'.encode(),
        base_addr=0x30000,
    )

    stats: dict[str, object] = {}
    found = scan_proc_for_channels_key(
        enc_mp4[:256],
        proc_root=proc_root,
        include_primary_wechat=False,
        is_video=True,
        raw_url="https://wxapp.tc.qq.com/251/20302/stodownload?encfilekey=NOISEKEY1234567890&m=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        stats_out=stats,
    )
    assert found == str(seed)
    # Phase 1 fast sweep MUST find decode_key in PID 361 WITHOUT running expensive anchor_evals on PID 416!
    assert stats.get("anchor_evals") == 0
    scanned_pids = stats.get("scanned_pids")
    assert isinstance(scanned_pids, dict)
    assert 416 in scanned_pids and 361 in scanned_pids


def test_pagemap_coalesces_nearby_resident_blocks_while_skipping_large_holes(tmp_path: Path) -> None:
    from wechat_box.channels_key_scanner import _resolve_region_scan_spans
    from wechat_box.key_extractor import MemoryRegion

    pid_dir = tmp_path / "proc_pm"
    pid_dir.mkdir(parents=True, exist_ok=True)
    # 16 MiB VMA = 4096 pages = 32768 pagemap bytes
    vma_size = 16 * 1024 * 1024
    pm = bytearray((vma_size // 4096) * 8)
    # Mark page 0 (0 KiB) and page 48 (192 KiB -> gap of 128 KiB <= 256 KiB coalesce) resident
    pm[0 * 8 + 7] = 0x80
    pm[48 * 8 + 7] = 0x80
    # Mark page 2048 (8 MiB -> huge > 7 MiB hole) resident
    pm[2048 * 8 + 7] = 0x80
    (pid_dir / "pagemap").write_bytes(pm)

    reg = MemoryRegion(start=0, end=vma_size, perms="rw-p", offset=0, pathname="")
    spans = _resolve_region_scan_spans(pid_dir, reg, rss_kb=192)
    # Nearby blocks at 0 KiB and 192 KiB coalesce into 1 span; 8 MiB block stays a separate 2nd span
    assert len(spans) == 2
    assert spans[0] == (0, 256 * 1024)
    assert spans[1] == (8 * 1024 * 1024, 8 * 1024 * 1024 + 64 * 1024)


def test_channels_scanner_recovers_real_wechat_partition_alloc_4307b_url_to_decode_key_gap(
    tmp_path: Path,
) -> None:
    """Reproduces real WeChat 4.1.13 `wechat` `[anon:partition_alloc]` JSON where `spec[]` + `thumb_url`
    place `decode_key` 4,307 bytes and `url_token` 4,333 bytes after `url`."""
    from wechat_box.channels_key_scanner import ChannelsStreamCandidate, scan_proc_for_channels_key
    from wechat_box.sns.isaac64 import verify_isaac64_seed

    oid = "14264358459626428566"
    seed = 1987654321
    plain_mp4 = b"\x00\x00\x00 ftypisom\x00\x00\x02\x00isomiso2avc1mp41" + (b"\x5a" * 4096)
    # Chat XML downloaded a DIFFERENT transcode (or mismatched enc_head) so only paired stream_verifier succeeds
    xml_enc_head = b"\xde\xad\xbe\xef" * 64
    real_enc_head = xor_keystream(plain_mp4[:256], isaac64_keystream(seed, 256))

    # Build real WeChat 4.1.13 pc_findergetcommentdetail layout with 4,307 bytes between url and decode_key
    spec_padding = ",".join(f'{{"file_format":"xWT12{i}","bit_rate":1200000,"coding_format":"h264"}}' for i in range(62))
    media_json = (
        f'{{"id":"{oid}","nickname":"GDbaby0818","object_desc":{{"media":[{{'
        f'"url":"https://finder.video.qq.com/251/20302/stodownload?encfilekey=REAL_NEW_EFK_1234567890",'
        f'"spec":[{spec_padding}],'
        f'"thumb_url":"https://finder.video.qq.com/251/20304/stodownload?encfilekey=THUMB_EFK&picformat=200&wxampicformat=503",'
        f'"decode_key":"{seed}","url_token":"&token=REAL_FRESH_TOKEN_ABCDEF1234567890"'
        f'}}]}}}}'
    ).encode()
    u_idx = media_json.index(b'"url":"https://finder.video.qq.com/251/20302/')
    dk_idx = media_json.index(b'"decode_key":"')
    assert dk_idx - u_idx > 4100, f"Expected >4100B gap reproducing real 4307B gap, got {dk_idx - u_idx}"

    proc_root = tmp_path / "proc_pa"
    pdir = proc_root / "42"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "comm").write_text("wechat\n", encoding="utf-8")
    (pdir / "cmdline").write_bytes(b"/opt/wechat/wechat\x00")
    base_addr = 0x20000
    payload = (b"\x00" * 256) + media_json + (b"\x00" * 256)
    end_addr = base_addr + ((len(payload) + 4095) // 4096) * 4096
    (pdir / "smaps").write_text(
        f"{base_addr:x}-{end_addr:x} rw-p 00000000 00:00 0 [anon:partition_alloc]\n"
        f"Size:                 {(end_addr - base_addr) // 1024} kB\n"
        f"Rss:                  {(end_addr - base_addr) // 1024} kB\n",
        encoding="utf-8",
    )
    with (pdir / "mem").open("wb") as fh:
        fh.seek(base_addr)
        fh.write(payload)
        if fh.tell() < end_addr:
            fh.seek(end_addr - 1)
            fh.write(b"\x00")

    verified: list[ChannelsStreamCandidate] = []

    def _verifier(cand: ChannelsStreamCandidate, shared_seeds: tuple[int, ...]):
        verified.append(cand)
        for s in (*cand.seeds, *shared_seeds):
            if s == seed and verify_isaac64_seed(real_enc_head, s, is_video=True):
                return ("OK_STREAM", cand.raw_url, cand.token, str(s))
        return None

    stats: dict[str, object] = {}
    found = scan_proc_for_channels_key(
        xml_enc_head,
        proc_root=proc_root,
        primary_wechat_pid=42,
        include_primary_wechat=False,
        include_primary_partition_alloc=True,
        raw_url="https://wxapp.tc.qq.com/251/20302/stodownload?encfilekey=OLD_XML_EFK_1234567890&token=OLD_TOK",
        object_id=oid,
        is_video=True,
        stream_verifier=_verifier,
        stats_out=stats,
    )
    assert found == (
        "OK_STREAM",
        "https://finder.video.qq.com/251/20302/stodownload?encfilekey=REAL_NEW_EFK_1234567890",
        "&token=REAL_FRESH_TOKEN_ABCDEF1234567890",
        str(seed),
    )
    assert verified and verified[0].matched_feed_anchor is True
    assert seed in verified[0].seeds


def test_reap_idle_wechat_appex_renderers_include_browser_resets_idle_appex_safely(
    tmp_path: Path,
) -> None:
    import signal

    from wechat_box.process import reap_idle_wechat_appex_renderers

    proc_root = tmp_path / "proc_reset_appex"
    proc_root.mkdir(parents=True, exist_ok=True)
    (proc_root / "uptime").write_text("500.00 1000.00\n", encoding="utf-8")

    def _mk(pid: int, ppid: int, comm: str, cmd: list[str]) -> None:
        pdir = proc_root / str(pid)
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "comm").write_text(f"{comm}\n", encoding="utf-8")
        (pdir / "cmdline").write_bytes(b"\x00".join(s.encode() for s in cmd) + b"\x00")
        (pdir / "status").write_text(f"Name:\t{comm}\nVmRSS:\t65536 kB\n", encoding="utf-8")
        fields = ["S", str(ppid)] + ["0"] * 17 + ["10000"] + ["0"] * 5
        (pdir / "stat").write_text(f"{pid} ({comm}) " + " ".join(fields) + "\n", encoding="utf-8")

    _mk(42, 7, "wechat", ["/opt/wechat/wechat"])
    _mk(123, 42, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--no-sandbox"])
    _mk(141, 123, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=zygote"])
    _mk(501, 141, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=renderer"])
    _mk(254, 42, "wxocr", ["/opt/wechat/wxocr"])

    killed: list[tuple[int, int]] = []
    # When a WeChatAppEx window is visibly open -> must NOT kill browser or renderer
    assert (
        reap_idle_wechat_appex_renderers(
            proc_root=proc_root,
            visible_window_pids={42, 123},
            visible_window_titles=("Weixin", "WeChat"),
            force_reap_all=True,
            include_browser=True,
            min_age_sec=0.0,
            kill_fn=lambda p, s: killed.append((p, s)),
            clk_tck=100,
        )
        == []
    )
    assert killed == []

    # When ONLY main Weixin (pid=42) is visible -> resets idle WeChatAppEx browser + renderer, never touches 42 or 254
    reaped = reap_idle_wechat_appex_renderers(
        proc_root=proc_root,
        visible_window_pids={42},
        visible_window_titles=("Weixin",),
        force_reap_all=True,
        include_browser=True,
        min_age_sec=0.0,
        kill_fn=lambda p, s: killed.append((p, s)),
        clk_tck=100,
    )
    assert 123 in reaped and 501 in reaped
    assert 42 not in reaped and 254 not in reaped
    assert all(sig == signal.SIGTERM for _, sig in killed)


def test_discover_channels_pids_skips_zombie_appex_processes(tmp_path: Path) -> None:
    """Zombie WeChatAppEx.bin processes (`state='Z'`, empty cmdline) MUST NOT appear in scan PIDs or shrink budgets."""
    from wechat_box.channels_key_scanner import discover_channels_pids

    proc_root = tmp_path / "proc_zombies_scan"
    proc_root.mkdir(parents=True, exist_ok=True)

    # Live wechat primary (pid=41)
    p41 = proc_root / "41"
    p41.mkdir()
    (p41 / "comm").write_text("wechat\n", encoding="utf-8")
    (p41 / "cmdline").write_bytes(b"/opt/wechat/wechat\x00")
    (p41 / "stat").write_text("41 (wechat) S 1 0 0 0 0\n", encoding="utf-8")

    # Live renderer (pid=3100)
    p3100 = proc_root / "3100"
    p3100.mkdir()
    (p3100 / "comm").write_text("WeChatAppEx.bin\n", encoding="utf-8")
    (p3100 / "cmdline").write_bytes(b"/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin\x00--type=renderer\x00")
    (p3100 / "stat").write_text("3100 (WeChatAppEx.bin) S 41 0 0 0 0\n", encoding="utf-8")

    # 11 zombie WeChatAppEx.bin processes matching real container failure log
    zombie_pids = [122, 599, 849, 1103, 1350, 1591, 1834, 2087, 2337, 2582, 2837]
    for zpid in zombie_pids:
        zdir = proc_root / str(zpid)
        zdir.mkdir()
        (zdir / "comm").write_text("WeChatAppEx.bin\n", encoding="utf-8")
        (zdir / "cmdline").write_bytes(b"")
        (zdir / "status").write_text("Name:\tWeChatAppEx.bin\nState:\tZ (zombie)\n", encoding="utf-8")
        (zdir / "stat").write_text(f"{zpid} (WeChatAppEx.bin) Z 41 0 0 0 0\n", encoding="utf-8")

    pids = discover_channels_pids(proc_root, primary_wechat_pid=41, include_primary_wechat=True)
    assert pids == [3100, 41]


@pytest.mark.asyncio
async def test_close_channels_viewer_windows_reaps_renderers_only_preserving_browser(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Closing a Channels viewer window MUST reap idle renderers only (`include_browser=False`) so RadiumWMPF
    never leaks zombie WeChatAppEx.bin children or trips its ~10-restart crash-loop lockout."""
    from types import SimpleNamespace

    from wechat_box import process as proc_mod
    from wechat_box.ui.queue import UIQueue

    proc_root = tmp_path / "proc_close_channels"
    proc_root.mkdir(parents=True, exist_ok=True)
    (proc_root / "uptime").write_text("500.00 1000.00\n", encoding="utf-8")

    def _mk(pid: int, ppid: int, comm: str, cmd: list[str]) -> None:
        pdir = proc_root / str(pid)
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "comm").write_text(f"{comm}\n", encoding="utf-8")
        (pdir / "cmdline").write_bytes(b"\x00".join(s.encode() for s in cmd) + b"\x00")
        (pdir / "status").write_text(f"Name:\t{comm}\nVmRSS:\t65536 kB\n", encoding="utf-8")
        fields = ["S", str(ppid)] + ["0"] * 17 + ["49900"] + ["0"] * 5
        (pdir / "stat").write_text(f"{pid} ({comm}) " + " ".join(fields) + "\n", encoding="utf-8")

    _mk(41, 1, "wechat", ["/opt/wechat/wechat"])
    _mk(123, 41, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--no-sandbox"])
    _mk(141, 123, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=zygote"])
    _mk(150, 123, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=utility"])
    _mk(501, 141, "WeChatAppEx.bin", ["/opt/wechat/RadiumWMPF/runtime/WeChatAppEx.bin", "--type=renderer"])

    killed: list[tuple[int, int]] = []
    real_reap = proc_mod.reap_idle_wechat_appex_renderers

    def _wrapped_reap(*args, **kwargs):
        kwargs["proc_root"] = proc_root
        kwargs["kill_fn"] = lambda p, s: killed.append((p, s))
        kwargs["clk_tck"] = 100
        return real_reap(*args, **kwargs)

    monkeypatch.setattr(proc_mod, "query_visible_x11_windows_with_pids", lambda _display: ({41}, ("Weixin",)))
    monkeypatch.setattr(proc_mod, "reap_idle_wechat_appex_renderers", _wrapped_reap)

    closed_wids: list[str] = []

    class _FakeX11:
        display = ":1"

        async def list_visible_windows(self) -> dict[str, tuple[str, tuple[int, int, int, int]]]:
            if closed_wids:
                return {"6291470": ("Weixin", (0, 0, 1280, 800))}
            return {
                "6291470": ("Weixin", (0, 0, 1280, 800)),
                "9990001": ("视频号", (100, 100, 800, 600)),
            }

        async def close_window(self, wid: str) -> bool:
            closed_wids.append(wid)
            return True

    q = UIQueue(
        watcher=SimpleNamespace(),
        x11=_FakeX11(),
        atspi=SimpleNamespace(),
        switch_settle_sec=0.0,
    )
    await q._close_channels_viewer_windows({"6291470": ("Weixin", (0, 0, 1280, 800))})

    assert closed_wids == ["9990001"]
    assert [p for p, _ in killed] == [501]


def test_channels_scanner_rejects_20350_and_picformat_thumbnail_urls() -> None:
    """Channels CDN `20350/stodownload` and `picformat=`/`wxampicformat=` URLs are thumbnails, never videos."""
    from wechat_box.channels_key_scanner import _collect_slice_stream_candidates

    oid = "14264358459626428566"
    payload = (
        f'{{"id":"{oid}","object_desc":{{"media":[{{'
        f'"url":"https://finder.video.qq.com/251/20350/stodownload?encfilekey=THUMB_20350_EFK&token=TOK_20350&picformat=200&wxampicformat=503",'
        f'"cover_url":"https://finder.video.qq.com/251/20302/stodownload?encfilekey=THUMB_PICFMT_EFK&token=TOK_PIC&picformat=200",'
        f'"decode_key":"1987654321"'
        f'}}]}}}}'
    ).encode()

    out: dict[tuple[str, str], object] = {}
    _collect_slice_stream_candidates(
        payload,
        target_oid_u64=int(oid),
        feed_identity_tokens=(oid.encode(),),
        ignored_u64s=set(),
        input_encfilekey="",
        out_by_key=out,
    )
    assert out == {}, f"Expected thumbnail URLs to be rejected, got: {list(out.keys())}"


def test_channels_scanner_reaches_later_arena_past_32_earlier_candidates_and_nested_ids(
    tmp_path: Path,
) -> None:
    """Reproduces live VPS `wechat` layout: `[heap]` has >32 unrelated/XML URLs before `''` arena `0x7c9524000000`
    holding the target feed's `20302` video + nested `event.id` + `decode_key`."""
    from wechat_box.channels_key_scanner import ChannelsStreamCandidate, scan_proc_for_channels_key
    from wechat_box.sns.isaac64 import verify_isaac64_seed

    target_oid = "14264358459626428566"
    nested_event_id = "9999888877776666"
    seed = 2345678901
    plain_mp4 = b"\x00\x00\x00 ftypisom\x00\x00\x02\x00isomiso2avc1mp41" + (b"\x33" * 4096)
    xml_enc_head = b"\xaa\xbb\xcc\xdd" * 64
    real_enc_head = xor_keystream(plain_mp4[:256], isaac64_keystream(seed, 256))

    # Region 1 (`[heap]`): 40 unanchored wxapp.tc.qq.com URLs that would fill a 32-entry global cap
    heap_urls = b"\x00".join(
        f"https://wxapp.tc.qq.com/251/20302/stodownload?encfilekey=OLD_XML_EFK_{i:03d}&token=OLD_TOK_{i:03d}".encode()
        for i in range(40)
    )
    # Region 2 (`''` anonymous arena, higher address): target feed with a nested `"event":{"id":"..."}` before `"media"`
    spec_pad = ",".join(f'{{"file_format":"xWT12{i}","bit_rate":1000000}}' for i in range(60))
    arena_json = (
        f'{{"id":"{target_oid}","nickname":"Author","object_desc":{{"event":{{"id":"{nested_event_id}"}},'
        f'"media":[{{'
        f'"url":"https://finder.video.qq.com/251/20302/stodownload?encfilekey=TARGET_VIDEO_EFK_999",'
        f'"spec":[{spec_pad}],'
        f'"thumb_url":"https://finder.video.qq.com/251/20350/stodownload?encfilekey=TARGET_THUMB_EFK&token=THUMB_TOK&picformat=200&wxampicformat=503",'
        f'"decode_key":"{seed}","url_token":"&token=TARGET_FRESH_TOKEN_999"'
        f'}}]}}}}'
    ).encode()

    proc_root = tmp_path / "proc_two_arenas"
    pdir = proc_root / "42"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "comm").write_text("wechat\n", encoding="utf-8")
    (pdir / "cmdline").write_bytes(b"/opt/wechat/wechat\x00")

    heap_start = 0x20000
    heap_end = heap_start + ((len(heap_urls) + 4095) // 4096) * 4096
    arena_start = 0x80000
    arena_end = arena_start + ((len(arena_json) + 4095) // 4096) * 4096
    (pdir / "smaps").write_text(
        f"{heap_start:x}-{heap_end:x} rw-p 00000000 00:00 0 [heap]\n"
        f"Size:                 {(heap_end - heap_start) // 1024} kB\n"
        f"Rss:                  {(heap_end - heap_start) // 1024} kB\n"
        f"{arena_start:x}-{arena_end:x} rw-p 00000000 00:00 0 \n"
        f"Size:                 {(arena_end - arena_start) // 1024} kB\n"
        f"Rss:                  {(arena_end - arena_start) // 1024} kB\n",
        encoding="utf-8",
    )
    with (pdir / "mem").open("wb") as fh:
        fh.seek(heap_start)
        fh.write(heap_urls)
        fh.seek(arena_start)
        fh.write(arena_json)
        if fh.tell() < arena_end:
            fh.seek(arena_end - 1)
            fh.write(b"\x00")

    probed_urls: list[str] = []

    def _verifier(cand: ChannelsStreamCandidate, shared_seeds: tuple[int, ...]):
        probed_urls.append(cand.raw_url)
        for s in (*cand.seeds, *shared_seeds):
            if s == seed and "TARGET_VIDEO_EFK_999" in cand.raw_url and verify_isaac64_seed(real_enc_head, s, is_video=True):
                return ("OK_STREAM", cand.raw_url, cand.token, str(s))
        return None

    found = scan_proc_for_channels_key(
        xml_enc_head,
        proc_root=proc_root,
        primary_wechat_pid=42,
        include_primary_wechat=True,
        include_primary_partition_alloc=False,
        raw_url="https://wxapp.tc.qq.com/251/20302/stodownload?encfilekey=OLD_XML_EFK_000&token=OLD_TOK_000",
        object_id=target_oid,
        is_video=True,
        stream_verifier=_verifier,
    )
    assert found == (
        "OK_STREAM",
        "https://finder.video.qq.com/251/20302/stodownload?encfilekey=TARGET_VIDEO_EFK_999",
        "&token=TARGET_FRESH_TOKEN_999",
        str(seed),
    )
    # Anchored `finder.video.qq.com/251/20302` + tagged `decode_key` MUST be probed FIRST before old XML copies!
    assert probed_urls[0] == "https://finder.video.qq.com/251/20302/stodownload?encfilekey=TARGET_VIDEO_EFK_999"


def test_channels_scanner_collect_stream_is_fast_on_dense_stodownload_chunk() -> None:
    """Dense ASCII + UTF-16LE `stodownload` clusters must not incur 12x overlapping re-parses or slow Python byte loops."""
    import time

    from wechat_box.channels_key_scanner import _collect_slice_stream_candidates

    url_a = b'"url":"https://finder.video.qq.com/251/20350/stodownload?encfilekey=ABC123&token=TOK123&picformat=200&wxampicformat=503"'
    url_u = "https://wxapp.tc.qq.com/251/20302/stodownload?encfilekey=XYZ999&token=TOK999".encode("utf-16le")
    chunk = ((url_a + b" " * 4000) * 100 + (url_u + b"\x00\x20" * 2000) * 50).ljust(4 * 1024 * 1024, b"A")

    t0 = time.monotonic()
    out: dict[tuple[str, str], object] = {}
    _collect_slice_stream_candidates(
        chunk,
        target_oid_u64=123456789012345678,
        feed_identity_tokens=(),
        ignored_u64s=set(),
        input_encfilekey="",
        out_by_key=out,
    )
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    assert elapsed_ms < 250.0, f"Dense 4MiB stream collection took {elapsed_ms:.1f}ms (expected < 250ms)"


@pytest.mark.asyncio
async def test_db_watcher_resets_cursor_when_chat_cleared_and_local_id_restarts(tmp_path: Path) -> None:
    """When a user clears a chat in WeChat and `local_id` restarts at 1 < saved cursor, DBWatcher must reset cursor
    and emit new messages without re-emitting ancient pre-startup history."""
    import time

    db_dir = tmp_path / "wxid_rollover" / "db_storage"
    msg_db = db_dir / "message_0.db"
    tname = _md5_table("filehelper")
    now_ts = int(time.time())
    _init_plain_db(
        msg_db,
        f"""
        CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT);
        INSERT INTO Name2Id(rowid, user_name) VALUES (1, 'filehelper');
        CREATE TABLE "{tname}" (
            local_id INTEGER PRIMARY KEY,
            server_id INTEGER,
            local_type INTEGER,
            create_time INTEGER,
            is_sender INTEGER,
            message_content TEXT
        );
        INSERT INTO "{tname}" VALUES (10, 90010, 1, {now_ts - 7200}, 1, 'ancient history msg');
        INSERT INTO "{tname}" VALUES (33, 90033, 1, {now_ts - 600}, 1, 'old msg before clear');
        """,
    )

    pool = SQLCipherPool(db_dir)
    watcher = DBWatcher(pool, tmp_path / "events.db", bootstrap_from_zero=False, self_wxid="wxid_self")
    try:
        # Initial poll sets high-watermark cursor = 33
        await watcher.poll_once(force=True)
        assert watcher._get_cursor("message_0.db", tname) == 33

        # Case 1: User deletes only the latest message (33) -> max_id drops to 10 (ancient pre-startup msg)
        # Cursor must roll back to 10 without re-emitting ancient pre-startup history.
        conn = sqlite3.connect(str(msg_db))
        conn.execute(f'DELETE FROM "{tname}" WHERE local_id = 33')
        conn.commit()
        conn.close()

        emitted_after_del = await watcher.poll_once(force=True)
        assert emitted_after_del == 0
        assert watcher._get_cursor("message_0.db", tname) == 10

        # Case 2: User clears chat history in WeChat -> table restarts at local_id = 1, 2
        conn = sqlite3.connect(str(msg_db))
        conn.execute(f'DELETE FROM "{tname}"')
        conn.execute(
            f'INSERT INTO "{tname}" VALUES (?, ?, ?, ?, ?, ?)',
            (1, 91001, 1, now_ts + 1, 1, "fresh after clear #1"),
        )
        conn.execute(
            f'INSERT INTO "{tname}" VALUES (?, ?, ?, ?, ?, ?)',
            (2, 91002, 1, now_ts + 2, 1, "fresh after clear #2"),
        )
        conn.commit()
        conn.close()

        emitted = await watcher.poll_once(force=True)
        assert emitted == 2
        assert watcher._get_cursor("message_0.db", tname) == 2

        events = watcher.get_events_after(0, limit=20)
        msg_texts = [ev["data"].get("text") for ev in events if ev["type"] == "message.created"]
        assert msg_texts == ["fresh after clear #1", "fresh after clear #2"]
    finally:
        await watcher.stop()
        pool.close()


def test_channels_scanner_fast_primary_prepass_scans_wechat_heap_and_findera_host(tmp_path: Path) -> None:
    """Reproduces live VPS `filehelper:8`: `pc_findergetcommentdetail` JSON with `decode_key` at +4154B
    lives in `wechat`'s `[heap]` (not `[anon:partition_alloc]`) and may use `findera4.video.qq.com`."""
    import inspect

    from wechat_box.channels_key_scanner import ChannelsStreamCandidate, scan_proc_for_channels_key
    from wechat_box.sns.isaac64 import verify_isaac64_seed
    from wechat_box.ui.queue import UIQueue

    # Cold-started WeChatAppEx takes ~12-16s to boot + fetch pc_findergetcommentdetail; default timeout must allow it.
    sig = inspect.signature(UIQueue.recover_channels_decode_key)
    assert float(sig.parameters["timeout_sec"].default) >= 20.0

    oid = "15088460349477428160"
    seed = 1716575827
    plain_mp4 = b"\x00\x00\x00 ftypisom\x00\x00\x02\x00isomiso2avc1mp41" + (b"\x77" * 4096)
    xml_enc_head = b"\xde\xad\xbe\xef" * 64
    real_enc_head = xor_keystream(plain_mp4[:256], isaac64_keystream(seed, 256))

    spec_pad = ",".join(f'{{"file_format":"xWT15{i}","bit_rate":1200000}}' for i in range(60))
    heap_json = (
        f'{{"id":"{oid}","nickname":"第一财经","object_desc":{{"media":[{{'
        f'"url":"https://findera4.video.qq.com/251/20302/stodownload?encfilekey=rgjNqbibdAo0jic4ehEX",'
        f'"spec":[{spec_pad}],'
        f'"thumb_url":"https://findera4.video.qq.com/251/20350/stodownload?encfilekey=THM&picformat=200&wxampicformat=503",'
        f'"decode_key":"{seed}","url_token":"&token=FRESH_HEAP_TOK_1716575827"'
        f'}}]}}}}'
    ).encode()

    proc_root = tmp_path / "proc_heap_prepass"
    pdir = proc_root / "42"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "comm").write_text("wechat\n", encoding="utf-8")
    (pdir / "cmdline").write_bytes(b"/opt/wechat/wechat\x00")
    base_addr = 0x20000
    payload = (b"\x00" * 128) + heap_json + (b"\x00" * 128)
    end_addr = base_addr + ((len(payload) + 4095) // 4096) * 4096
    (pdir / "smaps").write_text(
        f"{base_addr:x}-{end_addr:x} rw-p 00000000 00:00 0 [heap]\n"
        f"Size:                 {(end_addr - base_addr) // 1024} kB\n"
        f"Rss:                  {(end_addr - base_addr) // 1024} kB\n",
        encoding="utf-8",
    )
    with (pdir / "mem").open("wb") as fh:
        fh.seek(base_addr)
        fh.write(payload)
        if fh.tell() < end_addr:
            fh.seek(end_addr - 1)
            fh.write(b"\x00")

    def _verifier(cand: ChannelsStreamCandidate, shared_seeds: tuple[int, ...]):
        for s in (*cand.seeds, *shared_seeds):
            if s == seed and verify_isaac64_seed(real_enc_head, s, is_video=True):
                return ("OK_HEAP_PREPASS", cand.raw_url, cand.token, str(s))
        return None

    found = scan_proc_for_channels_key(
        xml_enc_head,
        proc_root=proc_root,
        primary_wechat_pid=42,
        include_primary_wechat=False,
        include_primary_partition_alloc=True,
        raw_url="https://wxapp.tc.qq.com/251/20302/stodownload?encfilekey=rgjNqbibdAo0jic4ehEX&token=OLD",
        object_id=oid,
        is_video=True,
        stream_verifier=_verifier,
    )
    assert found == (
        "OK_HEAP_PREPASS",
        "https://findera4.video.qq.com/251/20302/stodownload?encfilekey=rgjNqbibdAo0jic4ehEX",
        "&token=FRESH_HEAP_TOK_1716575827",
        str(seed),
    )







