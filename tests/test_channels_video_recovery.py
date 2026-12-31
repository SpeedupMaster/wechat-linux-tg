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
        voip_active_fn=lambda: True,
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
    assert 'WeChatAppEx.bin" --no-sandbox "$@"' in wrapper_txt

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
