"""Regression tests for `49/19` merged-forward (合并转发) sticker & image display in Mini App / web viewer."""

from __future__ import annotations

import asyncio
import hashlib
import html
import io
import sqlite3
import struct
from pathlib import Path
from typing import Any
from unittest.mock import patch

import aiohttp
import aiohttp.web
import httpx
import pytest
from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from PIL import Image

from tg_bridge.client import WeChatdClient
from tg_bridge.config import BridgeConfig
from tg_bridge.core import BridgeCore
from tg_bridge.history_web import HistoryWebController
from tg_bridge.store import Store
from tg_bridge.webapp.auth import make_handoff_ticket
from wechat_box.atspi_tree import AtspiNode
from wechat_box.server import WeChatdServer
from wechat_box.sqlcipher_pool import SQLCipherPool
from wechat_box.ui_queue import UIQueue
from wechat_box.watcher.core import DBWatcher
from wechat_box.x11_input import JitterConfig


def _make_png_bytes(size: tuple[int, int] = (48, 36), color: tuple[int, int, int] = (40, 150, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _make_jpeg_bytes(size: tuple[int, int] = (48, 36), color: tuple[int, int, int] = (220, 110, 50)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _make_anim_gif_bytes(frames: int = 3) -> bytes:
    imgs = [Image.new("RGBA", (64, 64), ((i * 70) % 255, 140, 210, 255)) for i in range(frames)]
    buf = io.BytesIO()
    imgs[0].save(buf, format="GIF", save_all=True, append_images=imgs[1:], duration=60, loop=0)
    return buf.getvalue()


def _aes_cbc_encrypt_iv_key(plain: bytes, hex_key: str) -> bytes:
    key = bytes.fromhex(hex_key)
    padder = sym_padding.PKCS7(128).padder()
    padded = padder.update(plain) + padder.finalize()
    enc = Cipher(algorithms.AES(key), modes.CBC(key)).encryptor()
    return enc.update(padded) + enc.finalize()


def _aes_ecb_encrypt(plain: bytes, key_bytes: bytes) -> bytes:
    padder = sym_padding.PKCS7(128).padder()
    padded = padder.update(plain) + padder.finalize()
    enc = Cipher(algorithms.AES(key_bytes), modes.ECB()).encryptor()
    return enc.update(padded) + enc.finalize()


def _encode_pb_string(field_num: int, text: str) -> bytes:
    raw = text.encode("utf-8")
    tag = (field_num << 3) | 2
    assert len(raw) < 128
    return struct.pack("BB", tag, len(raw)) + raw


class _NoopBot:
    pass


class _StubAtspi:
    def get_wechat_root(self) -> AtspiNode:
        return AtspiNode(role="application", name="wechat")


class _StubUI:
    queue_depth = 0
    last_root = None

    def is_wedged(self, max_age_sec: float | None = None) -> bool:
        _ = max_age_sec
        return False


async def _start_wechatd_and_history_web(
    tmp_path: Path,
    watcher: DBWatcher,
    *,
    ui_queue: Any = None,
    atspi: Any = None,
    ext_http_client: httpx.AsyncClient | None = None,
    bot_token: str = "123456:MERGED_FWD_TEST_TOKEN",
) -> tuple[WeChatdServer, BridgeCore, WeChatdClient, Store, aiohttp.web.AppRunner, str]:
    eff_atspi = atspi if atspi is not None else _StubAtspi()
    eff_ui = ui_queue if ui_queue is not None else _StubUI()
    staging_dir = tmp_path / "wxd_staging"
    staging_dir.mkdir(parents=True, exist_ok=True)

    wxd_srv = WeChatdServer(
        host="127.0.0.1",
        port=0,
        token="wxd-secret",
        watcher=watcher,
        ui_queue=eff_ui,
        atspi=eff_atspi,
        staging_dir=staging_dir,
    )
    await wxd_srv.start()
    assert wxd_srv.bound_port is not None

    wxd_client = WeChatdClient(
        base_url=f"http://127.0.0.1:{wxd_srv.bound_port}",
        token="wxd-secret",
    )
    store = Store(tmp_path / "bridge_store.db")
    store.owner = 9001
    cfg = BridgeConfig(
        tg_api_id=1,
        tg_api_hash="hash",
        tg_bot_token=bot_token,
        wechatd_url=f"http://127.0.0.1:{wxd_srv.bound_port}",
        wechatd_token="wxd-secret",
        data_dir=tmp_path / "bridge_data",
        web_app_url="https://hist.test.example.com",
        web_app_listen="127.0.0.1:0",
    )
    core = BridgeCore(cfg, store, wxd_client, _NoopBot(), link_http_client=ext_http_client)
    ctrl = HistoryWebController(core, public_url="https://hist.test.example.com")
    app = aiohttp.web.Application()
    ctrl.register_routes(app)
    runner = aiohttp.web.AppRunner(app)
    await runner.setup()
    site = aiohttp.web.TCPSite(runner, host="127.0.0.1", port=0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    return wxd_srv, core, wxd_client, store, runner, f"http://127.0.0.1:{port}"


@pytest.mark.asyncio
async def test_merged_forward_stickers_emoticon_db_opaque_local_cache_aes_cdn_and_offset_wxgf(
    tmp_path: Path,
) -> None:
    """Merged-forward (`49/19`) stickers must display even when:
    1. XML `<dataitem datatype="37">` lacks URLs (`emoticon.db` holds `extern_url` + `aes_key`) AND local
       `CustomEmoticon/` holds WeChat 4.x's 61,664-byte opaque undecodable cache blob.
    2. XML `<dataitem datatype="37">` provides `<encrypturl>` + `<aeskey>` (AES-128-CBC encrypted PNG).
    3. XML `<dataitem>` embeds `<msg><emoji .../></msg>` inside `<datadesc>` serving a 1-byte-prefixed `\\x00wxgf`.
    """
    acct_root = tmp_path / "xwechat_files" / "wxid_me_01"
    db_storage = acct_root / "db_storage"
    (db_storage / "message").mkdir(parents=True)
    (db_storage / "emoticon").mkdir(parents=True)
    emo_dir = acct_root / "CustomEmoticon"
    emo_dir.mkdir(parents=True)

    md5_opaque = "11112222333344445555666677778888"
    md5_enc_xml = "aaaabbbbccccddddeeeeffff00001111"
    md5_wxgf = "99998888777766665555444433332222"
    aes_hex_0 = "0123456789abcdeffedcba9876543210"
    aes_hex_1 = "fedcba98765432100123456789abcdef"

    # Write 61,664-byte opaque WeChat 4.x CustomEmoticon cache blob on local disk for item 0
    corrupt_61k = bytes((i * 73 + 19) & 0xFF for i in range(61664))
    (emo_dir / md5_opaque).write_bytes(corrupt_61k)

    plain_gif = _make_anim_gif_bytes(frames=4)
    enc_gif = _aes_cbc_encrypt_iv_key(plain_gif, aes_hex_0)
    plain_png = _make_png_bytes((96, 96), (30, 180, 90))
    enc_png = _aes_cbc_encrypt_iv_key(plain_png, aes_hex_1)
    offset_wxgf = b"\x00wxgf\x10\x00\x00\x00\x00\x00\x00\x01" + b"\x00\x00\x00\x18ftyphevc" + b"\x55" * 32
    transcoded_wxgf_gif = _make_anim_gif_bytes(frames=2)

    # Populate emoticon.db for item 0 (no URL in XML -> must enrich from emoticon.db)
    econn = sqlite3.connect(db_storage / "emoticon" / "emoticon.db")
    econn.execute(
        "CREATE TABLE kCustomEmoticonTable (md5 TEXT PRIMARY KEY, cdn_url TEXT, extern_url TEXT, encrypt_url TEXT, thumb_url TEXT, aes_key TEXT)"
    )
    econn.execute(
        "INSERT INTO kCustomEmoticonTable VALUES (?, '', ?, '', '', ?)",
        (md5_opaque, "https://emoji.qpic.cn/wx_emoji/item0_extern_enc", aes_hex_0),
    )
    econn.commit()
    econn.close()

    tid = "wxid_ddd"
    t_ddd = f"Msg_{hashlib.md5(tid.encode()).hexdigest()}"
    embedded_emoji_xml = html.escape(
        f'<msg><emoji md5="{md5_wxgf}" cdnurl="https://emoji.qpic.cn/wx_emoji/item2_wxgf&amp;tp=wxpic" /></msg>'
    )
    inner_rec = html.escape(
        "<recordinfo><title>Chat History for 淡淡定定有钱剩</title><datalist>"
        f'<dataitem datatype="37" dataid="stk_opaque">'
        f"<sourcename>淡淡定定有钱剩</sourcename><sourcetime>2026-12-31 14:16</sourcetime>"
        f"<emoticonmd5>{md5_opaque}</emoticonmd5>"
        "</dataitem>"
        f'<dataitem datatype="37" dataid="stk_encrypturl">'
        f"<sourcename>淡淡定定有钱剩</sourcename><sourcetime>2026-12-31 14:17</sourcetime>"
        f"<emojiitem><md5>{md5_enc_xml}</md5>"
        f"<encrypturl>https://emoji.qpic.cn/wx_emoji/item1_encrypturl</encrypturl>"
        f"<aeskey>{aes_hex_1}</aeskey></emojiitem>"
        "</dataitem>"
        f'<dataitem datatype="37" dataid="stk_embedded_emoji">'
        f"<sourcename>淡淡定定有钱剩</sourcename><sourcetime>2026-12-31 14:18</sourcetime>"
        f"<datadesc>{embedded_emoji_xml}</datadesc>"
        "</dataitem>"
        "</datalist></recordinfo>"
    )
    msg_xml = f"<msg><appmsg><title>Chat History for 淡淡定定有钱剩</title><type>19</type><recorditem>{inner_rec}</recorditem></appmsg></msg>"

    mconn = sqlite3.connect(db_storage / "message" / "message_0.db")
    mconn.execute(
        f'CREATE TABLE "{t_ddd}" (local_id INTEGER PRIMARY KEY, server_id TEXT, local_type INTEGER, create_time INTEGER, is_sender INTEGER, message_content TEXT, packed_info_data BLOB)'
    )
    mconn.execute(f'INSERT INTO "{t_ddd}" VALUES (?, ?, ?, ?, 0, ?, NULL)', (30, "990030", (19 << 32) | 49, 1798707960, msg_xml))
    mconn.commit()
    mconn.close()

    def ext_cdn_handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if u == "https://emoji.qpic.cn/wx_emoji/item0_extern_enc":
            return httpx.Response(200, content=enc_gif, headers={"Content-Type": "application/octet-stream"})
        if u == "https://emoji.qpic.cn/wx_emoji/item1_encrypturl":
            return httpx.Response(200, content=enc_png, headers={"Content-Type": "application/octet-stream"})
        if u == "https://emoji.qpic.cn/wx_emoji/item2_wxgf&tp=wxpic":
            return httpx.Response(200, content=offset_wxgf, headers={"Content-Type": "application/octet-stream"})
        return httpx.Response(404)

    ext_http = httpx.AsyncClient(transport=httpx.MockTransport(ext_cdn_handler), follow_redirects=False)
    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(pool, tmp_path / "events.db", media_root=acct_root / "msg", self_wxid="wxid_me")
    bot_tok = "123456:MERGED_FWD_TEST_TOKEN"
    wxd_srv, core, wxd_client, store, runner, web_base = await _start_wechatd_and_history_web(
        tmp_path, watcher, ext_http_client=ext_http, bot_token=bot_tok
    )

    try:
        hid = store.history_id("wxid_ddd:30", tid, "990030", source_json="{}")
        ticket = make_handoff_ticket(f"h:{hid}", bot_tok)

        def _fake_wxgf_transcode(raw_wxgf: bytes, *, ffmpeg_bin: str = "ffmpeg") -> tuple[bytes, str] | None:
            _ = ffmpeg_bin
            assert raw_wxgf.startswith(b"wxgf")
            return transcoded_wxgf_gif, "image/gif"

        with patch("tg_bridge.history_web.transcode_wxgf_to_png_or_gif", side_effect=_fake_wxgf_transcode):
            async with aiohttp.ClientSession() as http:
                async with http.post(f"{web_base}/history/{hid}/data", json={"ticket": ticket}) as dr:
                    assert dr.status == 200
                    pdata = await dr.json()

                assert [it["kind"] for it in pdata["items"]] == ["sticker", "sticker", "sticker"]
                assert all(it["mediaUrl"] for it in pdata["items"])

                # Item 0: 61,664 B corrupt local cache rejected -> enriched extern_url + AES-128-CBC decrypted GIF
                async with http.get(f"{web_base}{pdata['items'][0]['mediaUrl']}") as r0:
                    body0 = await r0.read()
                    assert r0.status == 200
                    assert r0.headers["Content-Type"].startswith("image/gif")
                    assert body0 == plain_gif

                # Item 1: XML <emojiitem><encrypturl> + <aeskey> -> decrypted PNG
                async with http.get(f"{web_base}{pdata['items'][1]['mediaUrl']}") as r1:
                    body1 = await r1.read()
                    assert r1.status == 200
                    assert r1.headers["Content-Type"].startswith("image/png")
                    assert body1 == plain_png

                # Item 2: Embedded <datadesc><msg><emoji .../></msg> serving 1-byte-prefixed \x00wxgf -> transcoded GIF
                async with http.get(f"{web_base}{pdata['items'][2]['mediaUrl']}") as r2:
                    body2 = await r2.read()
                    assert r2.status == 200
                    assert r2.headers["Content-Type"].startswith("image/gif")
                    assert body2 == transcoded_wxgf_gif
    finally:
        await runner.cleanup()
        await core.stop()
        await wxd_client.close()
        await wxd_srv.stop()
        await watcher.stop()
        pool.close()
        store.close()
        await ext_http.aclose()


@pytest.mark.asyncio
async def test_merged_forward_images_resolve_wcdb_source_packed_info_and_1byte_wxgf(
    tmp_path: Path,
) -> None:
    """Merged-forward (`49/19`) images from an existing chat must resolve local `Img/<id>.dat` via WCDB
    source message `packed_info_data` (both by `fromnewmsgid` AND by `(sourcename, sourcetime)` when
    `fromnewmsgid` is omitted and `<fullmd5>` differs from `<img md5>`), and transcode 1-byte-prefixed
    `\\x00wxgf` `.dat` images (`Content-Type: image/wxgf`) in `HistoryWebController`.
    """
    acct_root = tmp_path / "xwechat_files" / "wxid_me_02"
    db_storage = acct_root / "db_storage"
    (db_storage / "message").mkdir(parents=True)
    (db_storage / "contact").mkdir(parents=True)

    tid = "wxid_ddd"
    ddd_md5 = hashlib.md5(tid.encode()).hexdigest()
    img_dir = acct_root / "msg" / "attach" / ddd_md5 / "2026-12" / "Img"
    img_dir.mkdir(parents=True)

    xor_key = 0x3C
    thumb_jpg_0 = _make_jpeg_bytes((32, 24), (210, 90, 40))
    full_png_0 = _make_png_bytes((120, 90), (45, 130, 230))
    # WeChat 4.x names Img/*.dat via packed_info_data stem (`158_1798698155`), NOT `<fullmd5>.dat`!
    (img_dir / "158_1798698155_t.dat").write_bytes(bytes(b ^ xor_key for b in thumb_jpg_0))
    (img_dir / "158_1798698155.dat").write_bytes(bytes(b ^ xor_key for b in full_png_0))

    # Second image: XOR-encrypted 1-byte-prefixed `\x00wxgf` payload named `159_1798698205.dat`
    offset_wxgf = b"\x00wxgf\x10\x00\x00\x00\x00\x00\x00\x00" + b"\x00\x00\x00\x18ftyphevc" + b"\x77" * 40
    transcoded_png_1 = _make_png_bytes((100, 100), (80, 200, 120))
    (img_dir / "159_1798698205.dat").write_bytes(bytes(b ^ xor_key for b in offset_wxgf))

    cconn = sqlite3.connect(db_storage / "contact" / "contact.db")
    cconn.execute(
        "CREATE TABLE contact (username TEXT PRIMARY KEY, alias TEXT, nick_name TEXT, remark TEXT, local_type INTEGER)"
    )
    cconn.execute("INSERT INTO contact VALUES (?, '', '淡淡定定有钱剩', '', 1)", (tid,))
    cconn.commit()
    cconn.close()

    t_ddd = f"Msg_{ddd_md5}"
    # 2026-12-31 14:22:35 CST = 1798698155; 2026-12-31 14:23:25 CST = 1798698205
    pb_158 = _encode_pb_string(1, f"attach/{ddd_md5}/2026-12/Img/158_1798698155.dat") + _encode_pb_string(
        2, f"attach/{ddd_md5}/2026-12/Img/158_1798698155_t.dat"
    )
    pb_159 = _encode_pb_string(1, f"attach/{ddd_md5}/2026-12/Img/159_1798698205.dat")

    inner_rec = html.escape(
        "<recordinfo><title>Chat History for 淡淡定定有钱剩</title><datalist>"
        '<dataitem datatype="2" dataid="rec_no_local_0">'
        "<sourcename>淡淡定定有钱剩</sourcename><sourcetime>2026-12-31 14:22</sourcetime>"
        "<fromnewmsgid>8899158</fromnewmsgid>"
        "<fullmd5>aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa</fullmd5>"
        "<thumbfullmd5>bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb</thumbfullmd5>"
        "</dataitem>"
        '<dataitem datatype="2" dataid="rec_no_local_1">'
        "<sourcename>淡淡定定有钱剩</sourcename><sourcetime>2026-12-31 14:23</sourcetime>"
        "<fullmd5>cccccccccccccccccccccccccccccccc</fullmd5>"
        "</dataitem>"
        "</datalist></recordinfo>"
    )
    hist_xml = f"<msg><appmsg><title>Chat History for 淡淡定定有钱剩</title><type>19</type><recorditem>{inner_rec}</recorditem></appmsg></msg>"

    mconn = sqlite3.connect(db_storage / "message" / "message_0.db")
    mconn.execute(
        f'CREATE TABLE "{t_ddd}" (local_id INTEGER PRIMARY KEY, server_id TEXT, local_type INTEGER, create_time INTEGER, is_sender INTEGER, message_content TEXT, packed_info_data BLOB)'
    )
    mconn.execute(
        f'INSERT INTO "{t_ddd}" VALUES (?, ?, 3, ?, 0, ?, ?)',
        (158, "8899158", 1798698155, '<msg><img md5="00001111222233334444555566667777" length="4096" /></msg>', pb_158),
    )
    mconn.execute(
        f'INSERT INTO "{t_ddd}" VALUES (?, ?, 3, ?, 0, ?, ?)',
        (159, "8899159", 1798698205, '<msg><img md5="" length="2048" /></msg>', pb_159),
    )
    mconn.execute(
        f'INSERT INTO "{t_ddd}" VALUES (?, ?, ?, ?, 0, ?, NULL)',
        (165, "8899165", (19 << 32) | 49, 1798707980, hist_xml),
    )
    mconn.commit()
    mconn.close()

    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        media_root=acct_root / "msg",
        self_wxid="wxid_me",
        dat_xor_key=xor_key,
    )
    bot_tok = "123456:MERGED_FWD_IMG_TOKEN"
    wxd_srv, core, wxd_client, store, runner, web_base = await _start_wechatd_and_history_web(
        tmp_path, watcher, bot_token=bot_tok
    )

    try:
        hid = store.history_id("wxid_ddd:165", tid, "8899165", source_json="{}")
        ticket = make_handoff_ticket(f"h:{hid}", bot_tok)

        def _fake_wxgf_transcode(raw_wxgf: bytes, *, ffmpeg_bin: str = "ffmpeg") -> tuple[bytes, str] | None:
            _ = ffmpeg_bin
            assert raw_wxgf.startswith(b"wxgf")
            return transcoded_png_1, "image/png"

        with patch("tg_bridge.history_web.transcode_wxgf_to_png_or_gif", side_effect=_fake_wxgf_transcode):
            async with aiohttp.ClientSession() as http:
                async with http.post(f"{web_base}/history/{hid}/data", json={"ticket": ticket}) as dr:
                    assert dr.status == 200
                    pdata = await dr.json()

                # Item 0: resolved via `fromnewmsgid` -> `packed_info_data` -> `158_1798698155_t.dat` & `.dat`
                async with http.get(f"{web_base}{pdata['items'][0]['thumbUrl']}") as rt0:
                    assert rt0.status == 200
                    assert await rt0.read() == thumb_jpg_0

                async with http.get(f"{web_base}{pdata['items'][0]['mediaUrl']}") as rf0:
                    assert rf0.status == 200
                    assert await rf0.read() == full_png_0

                # Item 1: resolved via `(sourcename -> wxid_ddd, sourcetime 14:23)` -> `159_1798698205.dat` (\x00wxgf -> PNG)
                async with http.get(f"{web_base}{pdata['items'][1]['thumbUrl']}") as rt1:
                    body1 = await rt1.read()
                    assert rt1.status == 200
                    assert rt1.headers["Content-Type"].startswith("image/png")
                    assert body1 == transcoded_png_1
    finally:
        await runner.cleanup()
        await core.stop()
        await wxd_client.close()
        await wxd_srv.stop()
        await watcher.stop()
        pool.close()
        store.close()


@pytest.mark.asyncio
async def test_merged_forward_rec_variants_and_http_cdn_aes_ecb_image_fallback(
    tmp_path: Path,
) -> None:
    """Verify prefixed/suffixed WeChat 4.x `Rec/` filenames (`20_<dataid>_t.dat`, `<dataid>_h.dat`)
    AND HTTP `<cdnthumburl>` / `<cdndataurl>` AES-128-ECB decryption when local disk has no files.
    """
    acct_root = tmp_path / "xwechat_files" / "wxid_me_03"
    db_storage = acct_root / "db_storage"
    (db_storage / "message").mkdir(parents=True)

    tid = "wxid_alice"
    alice_md5 = hashlib.md5(tid.encode()).hexdigest()
    rec_sub = acct_root / "msg" / "attach" / alice_md5 / "2026-12" / "Rec" / "40_1798700000"
    rec_sub.mkdir(parents=True)

    xor_key = 0x51
    rec_thumb = _make_jpeg_bytes((28, 28), (180, 70, 90))
    rec_hd = _make_png_bytes((160, 120), (20, 120, 210))
    (rec_sub / "40_dataid_alpha99_t.dat").write_bytes(bytes(b ^ xor_key for b in rec_thumb))
    (rec_sub / "dataid_alpha99_h.dat").write_bytes(bytes(b ^ xor_key for b in rec_hd))

    cdn_aes_hex = "00112233445566778899aabbccddeeff"
    cdn_thumb_plain = _make_jpeg_bytes((40, 40), (240, 180, 30))
    cdn_full_plain = _make_png_bytes((140, 100), (90, 50, 200))
    cdn_thumb_enc = _aes_ecb_encrypt(cdn_thumb_plain, bytes.fromhex(cdn_aes_hex))
    cdn_full_enc = _aes_ecb_encrypt(cdn_full_plain, bytes.fromhex(cdn_aes_hex))

    inner_rec = html.escape(
        "<recordinfo><title>聊天记录</title><datalist>"
        '<dataitem datatype="2" dataid="dataid_alpha99">'
        "<sourcename>Alice</sourcename><sourcetime>2026-12-31 15:00</sourcetime>"
        "</dataitem>"
        '<dataitem datatype="2" dataid="dataid_cdn_only">'
        "<sourcename>Bob</sourcename><sourcetime>2026-12-31 15:01</sourcetime>"
        "<cdnthumburl>https://vweixinf.tc.qq.com/102/thumb_enc_blob</cdnthumburl>"
        f"<cdnthumbkey>{cdn_aes_hex}</cdnthumbkey>"
        "<cdndataurl>https://vweixinf.tc.qq.com/102/full_enc_blob</cdndataurl>"
        f"<cdndatakey>{cdn_aes_hex}</cdndatakey>"
        "</dataitem>"
        "</datalist></recordinfo>"
    )
    hist_xml = f"<msg><appmsg><title>聊天记录</title><type>19</type><recorditem>{inner_rec}</recorditem></appmsg></msg>"

    t_alice = f"Msg_{alice_md5}"
    mconn = sqlite3.connect(db_storage / "message" / "message_0.db")
    mconn.execute(
        f'CREATE TABLE "{t_alice}" (local_id INTEGER PRIMARY KEY, server_id TEXT, local_type INTEGER, create_time INTEGER, is_sender INTEGER, message_content TEXT, packed_info_data BLOB)'
    )
    mconn.execute(
        f'INSERT INTO "{t_alice}" VALUES (?, ?, ?, ?, 0, ?, NULL)',
        (40, "990040", (19 << 32) | 49, 1798700000, hist_xml),
    )
    mconn.commit()
    mconn.close()

    def ext_cdn_handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if u == "https://vweixinf.tc.qq.com/102/thumb_enc_blob":
            return httpx.Response(200, content=cdn_thumb_enc, headers={"Content-Type": "application/octet-stream"})
        if u == "https://vweixinf.tc.qq.com/102/full_enc_blob":
            return httpx.Response(200, content=cdn_full_enc, headers={"Content-Type": "application/octet-stream"})
        return httpx.Response(404)

    ext_http = httpx.AsyncClient(transport=httpx.MockTransport(ext_cdn_handler), follow_redirects=False)
    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        media_root=acct_root / "msg",
        self_wxid="wxid_me",
        dat_xor_key=xor_key,
    )
    bot_tok = "123456:REC_AND_CDN_TOKEN"
    wxd_srv, core, wxd_client, store, runner, web_base = await _start_wechatd_and_history_web(
        tmp_path, watcher, ext_http_client=ext_http, bot_token=bot_tok
    )

    try:
        hid = store.history_id("wxid_alice:40", tid, "990040", source_json="{}")
        ticket = make_handoff_ticket(f"h:{hid}", bot_tok)
        async with aiohttp.ClientSession() as http:
            async with http.post(f"{web_base}/history/{hid}/data", json={"ticket": ticket}) as dr:
                pdata = await dr.json()

            async with http.get(f"{web_base}{pdata['items'][0]['thumbUrl']}") as r0t:
                assert r0t.status == 200 and await r0t.read() == rec_thumb
            async with http.get(f"{web_base}{pdata['items'][0]['mediaUrl']}") as r0f:
                assert r0f.status == 200 and await r0f.read() == rec_hd

            async with http.get(f"{web_base}{pdata['items'][1]['thumbUrl']}") as r1t:
                assert r1t.status == 200 and await r1t.read() == cdn_thumb_plain
            async with http.get(f"{web_base}{pdata['items'][1]['mediaUrl']}") as r1f:
                assert r1f.status == 200 and await r1f.read() == cdn_full_plain
    finally:
        await runner.cleanup()
        await core.stop()
        await wxd_client.close()
        await wxd_srv.stop()
        await watcher.stop()
        pool.close()
        store.close()
        await ext_http.aclose()


@pytest.mark.asyncio
async def test_merged_forward_external_c2c_coalesced_ui_rec_hydration_and_window_cleanup(
    tmp_path: Path,
) -> None:
    """External C2C `49/19` merged forward (never seen in WCDB, `Rec/` empty until bubble clicked,
    non-HTTP Mars `3057...` `cdndataurl`): concurrent item media requests must coalesce into ONE
    bubble click, materialize `Rec/` thumbnails, close the popup window cleanly, and return 200 images.
    """
    acct_root = tmp_path / "xwechat_files" / "wxid_me_04"
    db_storage = acct_root / "db_storage"
    (db_storage / "message").mkdir(parents=True)
    (db_storage / "contact").mkdir(parents=True)

    tid = "wxid_ext_peer"
    peer_name = "ExternalPeer"
    peer_md5 = hashlib.md5(tid.encode()).hexdigest()
    rec_dir = acct_root / "msg" / "attach" / peer_md5 / "2026-12" / "Rec" / "77"

    cconn = sqlite3.connect(db_storage / "contact" / "contact.db")
    cconn.execute(
        "CREATE TABLE contact (username TEXT PRIMARY KEY, alias TEXT, nick_name TEXT, remark TEXT, local_type INTEGER)"
    )
    cconn.execute("INSERT INTO contact VALUES (?, '', ?, '', 1)", (tid, peer_name))
    cconn.commit()
    cconn.close()

    inner_rec = html.escape(
        "<recordinfo><title>Chat History for ProjectTeam</title><datalist>"
        '<dataitem datatype="2" dataid="ext_c2c_img_0">'
        "<sourcename>StrangerA</sourcename><sourcetime>2026-12-31 16:00</sourcetime>"
        "<cdndataurl>3057020100044b3049020100020411223344</cdndataurl>"
        "<cdndatakey>00112233445566778899aabbccddeeff</cdndatakey>"
        "</dataitem>"
        '<dataitem datatype="2" dataid="ext_c2c_img_1">'
        "<sourcename>StrangerB</sourcename><sourcetime>2026-12-31 16:01</sourcetime>"
        "<cdndataurl>3057020100044b3049020100020455667788</cdndataurl>"
        "<cdndatakey>ffeeddccbbaa99887766554433221100</cdndatakey>"
        "</dataitem>"
        "</datalist></recordinfo>"
    )
    hist_xml = (
        f"<msg><appmsg><title>Chat History for ProjectTeam</title><type>19</type>"
        f"<recorditem>{inner_rec}</recorditem></appmsg></msg>"
    )

    t_peer = f"Msg_{peer_md5}"
    mconn = sqlite3.connect(db_storage / "message" / "message_0.db")
    mconn.execute(
        f'CREATE TABLE "{t_peer}" (local_id INTEGER PRIMARY KEY, server_id TEXT, local_type INTEGER, create_time INTEGER, is_sender INTEGER, message_content TEXT, packed_info_data BLOB)'
    )
    mconn.execute(
        f'INSERT INTO "{t_peer}" VALUES (?, ?, ?, ?, 0, ?, NULL)',
        (77, "990077", (19 << 32) | 49, 1798705000, hist_xml),
    )
    mconn.commit()
    mconn.close()

    xor_key = 0x29
    img0_bytes = _make_jpeg_bytes((44, 32), (30, 170, 210))
    img1_bytes = _make_jpeg_bytes((44, 32), (210, 80, 150))

    visible_windows: dict[str, tuple[str, tuple[int, int, int, int]]] = {
        "0x100": ("微信", (0, 0, 1280, 900)),
    }
    closed_windows: list[str] = []
    bubble_clicks: list[tuple[int, int, int]] = []

    class _HydrateAtspi:
        def get_wechat_root(self) -> AtspiNode:
            main_win = AtspiNode(
                role="frame",
                name="微信",
                bounds=(0, 0, 1280, 900),
                states=frozenset({"enabled", "active", "showing", "visible"}),
                children=[
                    AtspiNode(
                        role="entry",
                        name="Search",
                        bounds=(60, 36, 210, 32),
                        states=frozenset({"enabled", "editable", "showing", "visible"}),
                    ),
                    AtspiNode(
                        role="list",
                        name="Chats",
                        bounds=(60, 80, 240, 800),
                        states=frozenset({"showing", "visible"}),
                        children=[
                            AtspiNode(
                                role="list item",
                                name=peer_name,
                                text=peer_name,
                                bounds=(60, 120, 240, 64),
                                states=frozenset({"showing", "visible", "selected"}),
                            )
                        ],
                    ),
                    AtspiNode(
                        role="label",
                        name=peer_name,
                        text=peer_name,
                        bounds=(320, 36, 200, 26),
                        states=frozenset({"showing", "visible"}),
                    ),
                    AtspiNode(
                        role="list",
                        name="Messages",
                        bounds=(300, 80, 960, 680),
                        states=frozenset({"showing", "visible"}),
                        children=[
                            AtspiNode(
                                role="list item",
                                name="Chat History for ProjectTeam",
                                text="Chat History for ProjectTeam",
                                bounds=(360, 520, 280, 110),
                                states=frozenset({"showing", "visible"}),
                            )
                        ],
                    ),
                    AtspiNode(
                        role="text",
                        name="Input",
                        bounds=(320, 780, 900, 90),
                        states=frozenset({"enabled", "editable", "showing", "visible"}),
                    ),
                ],
            )
            return AtspiNode(role="application", name="wechat", bounds=(0, 0, 1280, 900), children=[main_win])

    class _HydrateX11:
        async def click(self, x: int, y: int, button: int = 1) -> None:
            bubble_clicks.append((x, y, button))
            if 350 <= x <= 660 and 500 <= y <= 650 and button == 1:
                visible_windows["0x299"] = ("Chat History for ProjectTeam", (240, 90, 620, 720))
                rec_dir.mkdir(parents=True, exist_ok=True)
                (rec_dir / "ext_c2c_img_0_t.dat").write_bytes(bytes(b ^ xor_key for b in img0_bytes))
                (rec_dir / "ext_c2c_img_1_t.dat").write_bytes(bytes(b ^ xor_key for b in img1_bytes))

        async def list_visible_windows(self) -> dict[str, tuple[str, tuple[int, int, int, int]]]:
            return dict(visible_windows)

        async def close_window(self, wid: str) -> bool:
            closed_windows.append(wid)
            visible_windows.pop(wid, None)
            return True

        async def hotkey(self, *keys: str) -> None:
            _ = keys

        async def move_mouse(self, x: int, y: int) -> None:
            _ = (x, y)

    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        media_root=acct_root / "msg",
        self_wxid="wxid_me",
        dat_xor_key=xor_key,
    )
    atspi = _HydrateAtspi()
    ui_queue = UIQueue(
        atspi=atspi,  # type: ignore[arg-type]
        x11=_HydrateX11(),  # type: ignore[arg-type]
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.01,
    )
    bot_tok = "123456:UI_HYDRATE_TOKEN"
    wxd_srv, core, wxd_client, store, runner, web_base = await _start_wechatd_and_history_web(
        tmp_path, watcher, ui_queue=ui_queue, atspi=atspi, bot_token=bot_tok
    )

    try:
        hid = store.history_id(f"{tid}:77", tid, "990077", source_json="{}")
        ticket = make_handoff_ticket(f"h:{hid}", bot_tok)
        async with aiohttp.ClientSession() as http:
            async with http.post(f"{web_base}/history/{hid}/data", json={"ticket": ticket}) as dr:
                pdata = await dr.json()

            async def _get_thumb(idx: int) -> tuple[int, bytes]:
                async with http.get(f"{web_base}{pdata['items'][idx]['thumbUrl']}") as resp:
                    return resp.status, await resp.read()

            (s0, b0), (s1, b1) = await asyncio.gather(_get_thumb(0), _get_thumb(1))
            assert s0 == 200 and b0 == img0_bytes
            assert s1 == 200 and b1 == img1_bytes
            # Coalesced single-flight hydration clicked the chat-history bubble ONLY ONCE
            assert len(bubble_clicks) == 1
            # Popup Chat History window was closed while main WeChat window (`0x100`) stayed open!
            assert closed_windows == ["0x299"]
            assert "0x100" in visible_windows
    finally:
        await runner.cleanup()
        await core.stop()
        await wxd_client.close()
        await wxd_srv.stop()
        await watcher.stop()
        pool.close()
        store.close()


@pytest.mark.asyncio
async def test_merged_forward_peer_sticker_restored_from_wcdb_source_when_absent_from_emoticon_db(
    tmp_path: Path,
) -> None:
    """Other party's stickers in a `49/19` merged forward (not in `emoticon.db`) must restore from WCDB
    source `local_type=47` rows across all real-world shapes:
    1. `datatype="37"` with MD5 only + opaque 61,664 B local cache, forwarded to another thread (`filehelper`),
       where `Msg_<md5(wxid_bowie)>` uses WeChat 4.x `real_sender_id` + `Name2Id` (no `is_sender` column).
    2. `datatype="1"` `<datadesc>[动画表情]</datadesc>` placeholder matching Bowie's `local_type=47` row at 12:47.
    3. Control `datatype="1"` `<datadesc>[动画表情]</datadesc>` with NO matching `local_type=47` row -> stays `text`.
    4. `datatype="37"` with MD5 only and missing/unrelated chat & time -> resolved via WCDB `local_type=47` MD5 scan.
    """
    acct_root = tmp_path / "xwechat_files" / "wxid_me_05"
    db_storage = acct_root / "db_storage"
    (db_storage / "message").mkdir(parents=True)
    (db_storage / "contact").mkdir(parents=True)
    (db_storage / "emoticon").mkdir(parents=True)
    emo_dir = acct_root / "CustomEmoticon"
    emo_dir.mkdir(parents=True)

    self_wxid = "wxid_me"
    bowie_wxid = "wxid_bowie"
    other_wxid = "wxid_other_group@chatroom"
    fwd_tid = "filehelper"

    md5_self = "10002000300040005000600070008001"
    md5_peer_37 = "20003000400050006000700080009002"
    md5_peer_txt = "3000400050006000700080009000a003"
    md5_cross_chat = "400050006000700080009000a000b004"

    aes_self = "11223344556677889900aabbccddeeff"
    aes_peer_37 = "ffeeddccbbaa00998877665544332211"

    # Opaque 61,664 B local cache for peer's datatype="37" sticker (must not block WCDB CDN fallback)
    (emo_dir / md5_peer_37).write_bytes(bytes((i * 41 + 7) & 0xFF for i in range(61664)))

    self_gif = _make_anim_gif_bytes(frames=2)
    peer_37_gif = _make_anim_gif_bytes(frames=3)
    peer_37_enc = _aes_cbc_encrypt_iv_key(peer_37_gif, aes_peer_37)
    peer_txt_png = _make_png_bytes((80, 80), (220, 70, 120))
    cross_png = _make_png_bytes((72, 72), (60, 190, 140))

    # Contact DB: Bowie has remark 宝子
    cconn = sqlite3.connect(db_storage / "contact" / "contact.db")
    cconn.execute(
        "CREATE TABLE contact (username TEXT PRIMARY KEY, alias TEXT, nick_name TEXT, remark TEXT, local_type INTEGER)"
    )
    cconn.execute("INSERT INTO contact VALUES (?, '', 'Bowie', '宝子', 1)", (bowie_wxid,))
    cconn.execute("INSERT INTO contact VALUES (?, '', '淡淡定定有钱剩', '', 1)", (self_wxid,))
    cconn.commit()
    cconn.close()

    # emoticon.db ONLY contains self's sticker (NOT Bowie's stickers!)
    econn = sqlite3.connect(db_storage / "emoticon" / "emoticon.db")
    econn.execute(
        "CREATE TABLE kCustomEmoticonTable (md5 TEXT PRIMARY KEY, cdn_url TEXT, extern_url TEXT, encrypt_url TEXT, thumb_url TEXT, aes_key TEXT)"
    )
    econn.execute(
        "INSERT INTO kCustomEmoticonTable VALUES (?, ?, '', '', '', ?)",
        (md5_self, "https://emoji.qpic.cn/wx_emoji/self_1244", aes_self),
    )
    econn.commit()
    econn.close()

    bowie_md5 = hashlib.md5(bowie_wxid.encode()).hexdigest()
    other_md5 = hashlib.md5(other_wxid.encode()).hexdigest()
    fwd_md5 = hashlib.md5(fwd_tid.encode()).hexdigest()
    t_bowie = f"Msg_{bowie_md5}"
    t_other = f"Msg_{other_md5}"
    t_fwd = f"Msg_{fwd_md5}"

    # 2026-12-31 12:44:20 CST = 1798692260; 12:46:18 = 1798692378; 12:47:10 = 1798692430
    inner_rec = html.escape(
        "<recordinfo><title>淡淡定定有钱剩和Bowie的聊天记录</title><datalist>"
        f'<dataitem datatype="37" dataid="item_self_0">'
        f"<sourcename>淡淡定定有钱剩</sourcename><sourcetime>2026-12-31 12:44</sourcetime>"
        f"<emoticonmd5>{md5_self}</emoticonmd5>"
        "</dataitem>"
        f'<dataitem datatype="37" dataid="item_bowie_1">'
        f"<sourcename>Bowie</sourcename><sourcetime>2026-12-31 12:46</sourcetime>"
        f"<emoticonmd5>{md5_peer_37}</emoticonmd5>"
        "</dataitem>"
        '<dataitem datatype="1" dataid="item_bowie_2">'
        "<sourcename>Bowie</sourcename><sourcetime>2026-12-31 12:47</sourcetime>"
        "<datadesc>[动画表情]</datadesc>"
        "</dataitem>"
        '<dataitem datatype="1" dataid="item_bowie_3">'
        "<sourcename>Bowie</sourcename><sourcetime>2026-12-31 12:48</sourcetime>"
        "<datadesc>[动画表情]</datadesc>"
        "</dataitem>"
        f'<dataitem datatype="37" dataid="item_cross_4">'
        f"<sourcename>Stranger</sourcename><sourcetime>2026-12-20 09:00</sourcetime>"
        f"<emoticonmd5>{md5_cross_chat}</emoticonmd5>"
        "</dataitem>"
        "</datalist></recordinfo>"
    )
    hist_xml = (
        f"<msg><appmsg><title>淡淡定定有钱剩和Bowie的聊天记录</title><type>19</type>"
        f"<recorditem>{inner_rec}</recorditem></appmsg></msg>"
    )

    mconn = sqlite3.connect(db_storage / "message" / "message_0.db")
    mconn.execute("CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT)")
    mconn.execute("INSERT INTO Name2Id VALUES (1, ?)", (self_wxid,))
    mconn.execute("INSERT INTO Name2Id VALUES (2, ?)", (bowie_wxid,))
    mconn.execute("INSERT INTO Name2Id VALUES (3, ?)", (other_wxid,))
    mconn.execute("INSERT INTO Name2Id VALUES (4, ?)", (fwd_tid,))

    # WeChat 4.x schema with real_sender_id (no is_sender column)
    mconn.execute(
        f'CREATE TABLE "{t_bowie}" (local_id INTEGER PRIMARY KEY, server_id TEXT, local_type INTEGER, create_time INTEGER, real_sender_id INTEGER, message_content TEXT, packed_info_data BLOB)'
    )
    mconn.execute(
        f'INSERT INTO "{t_bowie}" VALUES (?, ?, 47, ?, 2, ?, NULL)',
        (
            201,
            "770201",
            1798692378,
            f'<msg><emoji md5="{md5_peer_37}" encrypturl="https://emoji.qpic.cn/wx_emoji/bowie_1246_enc" aeskey="{aes_peer_37}" /></msg>',
        ),
    )
    mconn.execute(
        f'INSERT INTO "{t_bowie}" VALUES (?, ?, 47, ?, 2, ?, NULL)',
        (
            202,
            "770202",
            1798692430,
            f'<msg><emoji md5="{md5_peer_txt}" cdnurl="https://emoji.qpic.cn/wx_emoji/bowie_1247_plain" /></msg>',
        ),
    )

    # Another chat holding the cross-chat sticker MD5
    mconn.execute(
        f'CREATE TABLE "{t_other}" (local_id INTEGER PRIMARY KEY, server_id TEXT, local_type INTEGER, create_time INTEGER, real_sender_id INTEGER, message_content TEXT, packed_info_data BLOB)'
    )
    mconn.execute(
        f'INSERT INTO "{t_other}" VALUES (?, ?, 47, ?, 2, ?, NULL)',
        (
            15,
            "770015",
            1798600000,
            f'wxid_bowie:\n<msg><emoji md5="{md5_cross_chat}" cdnurl="https://emoji.qpic.cn/wx_emoji/cross_chat_png" /></msg>',
        ),
    )

    # Merged forward itself lives in `filehelper` (different from `wxid_bowie`!)
    mconn.execute(
        f'CREATE TABLE "{t_fwd}" (local_id INTEGER PRIMARY KEY, server_id TEXT, local_type INTEGER, create_time INTEGER, real_sender_id INTEGER, message_content TEXT, packed_info_data BLOB)'
    )
    mconn.execute(
        f'INSERT INTO "{t_fwd}" VALUES (?, ?, ?, ?, 1, ?, NULL)',
        (88, "880088", (19 << 32) | 49, 1798693000, hist_xml),
    )
    mconn.commit()
    mconn.close()

    def ext_cdn_handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if u == "https://emoji.qpic.cn/wx_emoji/self_1244":
            return httpx.Response(200, content=self_gif, headers={"Content-Type": "image/gif"})
        if u == "https://emoji.qpic.cn/wx_emoji/bowie_1246_enc":
            return httpx.Response(200, content=peer_37_enc, headers={"Content-Type": "application/octet-stream"})
        if u == "https://emoji.qpic.cn/wx_emoji/bowie_1247_plain":
            return httpx.Response(200, content=peer_txt_png, headers={"Content-Type": "image/png"})
        if u == "https://emoji.qpic.cn/wx_emoji/cross_chat_png":
            return httpx.Response(200, content=cross_png, headers={"Content-Type": "image/png"})
        return httpx.Response(404)

    ext_http = httpx.AsyncClient(transport=httpx.MockTransport(ext_cdn_handler), follow_redirects=False)
    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        media_root=acct_root / "msg",
        self_wxid=self_wxid,
        self_nickname="淡淡定定有钱剩",
    )
    bot_tok = "123456:PEER_STICKER_WCDB_TOKEN"
    wxd_srv, core, wxd_client, store, runner, web_base = await _start_wechatd_and_history_web(
        tmp_path, watcher, ext_http_client=ext_http, bot_token=bot_tok
    )

    try:
        hid = store.history_id(f"{fwd_tid}:88", fwd_tid, "880088", source_json="{}")
        ticket = make_handoff_ticket(f"h:{hid}", bot_tok)
        async with aiohttp.ClientSession() as http:
            async with http.post(f"{web_base}/history/{hid}/data", json={"ticket": ticket}) as dr:
                assert dr.status == 200
                pdata = await dr.json()

            items = pdata["items"]
            assert [it["kind"] for it in items] == ["sticker", "sticker", "sticker", "text", "sticker"]
            assert items[3]["body"] == "[动画表情]"
            assert items[3]["mediaUrl"] == ""

            # Item 0: self sticker from emoticon.db
            async with http.get(f"{web_base}{items[0]['mediaUrl']}") as r0:
                assert r0.status == 200 and await r0.read() == self_gif

            # Item 1: peer datatype=37 sticker (absent from emoticon.db, opaque 61k disk cache) -> WCDB source + AES decrypt
            async with http.get(f"{web_base}{items[1]['mediaUrl']}") as r1:
                assert r1.status == 200 and await r1.read() == peer_37_gif

            # Item 2: peer datatype=1 `[动画表情]` placeholder -> upgraded to sticker via WCDB source at 12:47
            async with http.get(f"{web_base}{items[2]['mediaUrl']}") as r2:
                assert r2.status == 200 and await r2.read() == peer_txt_png

            # Item 4: cross-chat datatype=37 sticker -> resolved via WCDB local_type=47 MD5 fallback
            async with http.get(f"{web_base}{items[4]['mediaUrl']}") as r4:
                assert r4.status == 200 and await r4.read() == cross_png
    finally:
        await runner.cleanup()
        await core.stop()
        await wxd_client.close()
        await wxd_srv.stop()
        await watcher.stop()
        pool.close()
        store.close()
        await ext_http.aclose()


@pytest.mark.asyncio
async def test_merged_forward_sticker_xml_prefix_double_escape_and_nonstore_emoticon_db(
    tmp_path: Path,
) -> None:
    """Verify embedded group-prefixed `<emoji>` XML with double-escaped `&amp;amp;` AND
    `emoticon.db` `kNonStoreEmoticonTable` lowercase/protobuf CDN columns.
    """
    acct_root = tmp_path / "xwechat_files" / "wxid_me_06"
    db_storage = acct_root / "db_storage"
    (db_storage / "message").mkdir(parents=True)
    (db_storage / "emoticon").mkdir(parents=True)

    md5_nonstore = "50006000700080009000a000b000c005"
    md5_embedded = "6000700080009000a000b000c000d006"
    png_nonstore = _make_png_bytes((64, 64), (10, 140, 230))
    png_embedded = _make_png_bytes((64, 64), (230, 120, 20))

    # kNonStoreEmoticonTable with protobuf packed_info holding CDN URL (and no snake_case cdn_url)
    pb_nonstore = _encode_pb_string(2, "https://emoji.qpic.cn/wx_emoji/nonstore_pb?a=1&b=2")
    econn = sqlite3.connect(db_storage / "emoticon" / "emoticon.db")
    econn.execute(
        "CREATE TABLE kNonStoreEmoticonTable (md5 TEXT PRIMARY KEY, packed_info BLOB)"
    )
    econn.execute("INSERT INTO kNonStoreEmoticonTable VALUES (?, ?)", (md5_nonstore, pb_nonstore))
    econn.commit()
    econn.close()

    tid = "wxid_bowie2"
    t_b2 = f"Msg_{hashlib.md5(tid.encode()).hexdigest()}"
    # Group-prefixed embedded emoji XML with double-escaped &amp;amp;
    prefixed_blob = html.escape(
        f'wxid_bowie2:\n<msg><emoji md5="{md5_embedded}" cdnurl="https://emoji.qpic.cn/wx_emoji/prefixed?k=1&amp;amp;tp=wxpic" /></msg>'
    )
    inner_rec = html.escape(
        "<recordinfo><title>聊天记录</title><datalist>"
        f'<dataitem datatype="37" dataid="ns_0">'
        f"<sourcename>Bowie</sourcename><sourcetime>2026-12-31 12:50</sourcetime>"
        f"<emoticonmd5>{md5_nonstore}</emoticonmd5>"
        "</dataitem>"
        f'<dataitem datatype="1" dataid="pref_1">'
        f"<sourcename>Bowie</sourcename><sourcetime>2026-12-31 12:51</sourcetime>"
        f"<datadesc>{prefixed_blob}</datadesc>"
        "</dataitem>"
        "</datalist></recordinfo>"
    )
    hist_xml = f"<msg><appmsg><title>聊天记录</title><type>19</type><recorditem>{inner_rec}</recorditem></appmsg></msg>"

    mconn = sqlite3.connect(db_storage / "message" / "message_0.db")
    mconn.execute(
        f'CREATE TABLE "{t_b2}" (local_id INTEGER PRIMARY KEY, server_id TEXT, local_type INTEGER, create_time INTEGER, is_sender INTEGER, message_content TEXT, packed_info_data BLOB)'
    )
    mconn.execute(
        f'INSERT INTO "{t_b2}" VALUES (?, ?, ?, ?, 0, ?, NULL)',
        (12, "990012", (19 << 32) | 49, 1798693200, hist_xml),
    )
    mconn.commit()
    mconn.close()

    def ext_cdn_handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if u == "https://emoji.qpic.cn/wx_emoji/nonstore_pb?a=1&b=2":
            return httpx.Response(200, content=png_nonstore, headers={"Content-Type": "image/png"})
        if u == "https://emoji.qpic.cn/wx_emoji/prefixed?k=1&tp=wxpic":
            return httpx.Response(200, content=png_embedded, headers={"Content-Type": "image/png"})
        return httpx.Response(404)

    ext_http = httpx.AsyncClient(transport=httpx.MockTransport(ext_cdn_handler), follow_redirects=False)
    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(pool, tmp_path / "events.db", media_root=acct_root / "msg", self_wxid="wxid_me")
    bot_tok = "123456:NONSTORE_AND_PREFIX_TOKEN"
    wxd_srv, core, wxd_client, store, runner, web_base = await _start_wechatd_and_history_web(
        tmp_path, watcher, ext_http_client=ext_http, bot_token=bot_tok
    )

    try:
        hid = store.history_id(f"{tid}:12", tid, "990012", source_json="{}")
        ticket = make_handoff_ticket(f"h:{hid}", bot_tok)
        async with aiohttp.ClientSession() as http:
            async with http.post(f"{web_base}/history/{hid}/data", json={"ticket": ticket}) as dr:
                assert dr.status == 200
                pdata = await dr.json()

            items = pdata["items"]
            assert [it["kind"] for it in items] == ["sticker", "sticker"]

            async with http.get(f"{web_base}{items[0]['mediaUrl']}") as r0:
                assert r0.status == 200 and await r0.read() == png_nonstore

            async with http.get(f"{web_base}{items[1]['mediaUrl']}") as r1:
                assert r1.status == 200 and await r1.read() == png_embedded
    finally:
        await runner.cleanup()
        await core.stop()
        await wxd_client.close()
        await wxd_srv.stop()
        await watcher.stop()
        pool.close()
        store.close()
        await ext_http.aclose()
