"""Regression tests for GitHub Issue #4: WeChat animated sticker cache validation, CDN/AES fallback,
512px VP9 WebM compliance, and native Telegram sticker delivery (with Option A group/self headers).
"""
from __future__ import annotations

import io
import sqlite3
import struct
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from PIL import Image
from telethon.tl import types

from tests.test_tg_bridge import FakeBot, FakeUser, _make_config
from tg_bridge.client import WeChatdClient
from tg_bridge.core import BridgeCore
from tg_bridge.media import MediaConversionError, animated_to_webm_sticker, wxgf_to_sticker
from tg_bridge.store import Store
from wechat_box.sqlcipher_pool import SQLCipherPool
from wechat_box.watcher.core import DBWatcher


def _make_animated_gif_bytes(
    size: tuple[int, int] = (240, 240),
    frames_count: int = 5,
    duration_ms: int = 60,
) -> bytes:
    """Build a genuine multi-frame animated GIF matching Issue #4's 240x240 5-frame 300ms sample."""
    frames: list[Image.Image] = []
    for idx in range(frames_count):
        img = Image.new("RGBA", size, color=((40 * idx) % 255, (90 + 30 * idx) % 255, 200, 255))
        frames.append(img)
    buf = io.BytesIO()
    frames[0].save(
        buf,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=duration_ms,
        loop=0,
    )
    return buf.getvalue()


def _make_minimal_valid_ebml_webm(width: int = 512, height: int = 512, duration_ms: float = 300.0) -> bytes:
    """Construct a minimal WebM/Matroska byte buffer with real EBML Header + Segment(Info + Tracks)."""

    def _vint_size(n: int) -> bytes:
        assert 0 <= n < 0x7F
        return bytes([0x80 | n])

    # EBML Header (0x1A45DFA3) with DocType = "webm" (0x4282)
    doctype = b"\x42\x82" + _vint_size(4) + b"webm"
    ebml_hdr = b"\x1a\x45\xdf\xa3" + _vint_size(len(doctype)) + doctype

    # Info (0x1549A966): TimestampScale = 1_000_000 (0x2AD7B1), Duration = float32 (0x4489)
    ts_scale = b"\x2a\xd7\xb1" + _vint_size(3) + (1_000_000).to_bytes(3, "big")
    dur_elem = b"\x44\x89" + _vint_size(4) + struct.pack(">f", float(duration_ms))
    info_body = ts_scale + dur_elem
    info_elem = b"\x15\x49\xa9\x66" + _vint_size(len(info_body)) + info_body

    # Tracks (0x1654AE6B) -> TrackEntry (0xAE) -> Video (0xE0) -> PixelWidth (0xB0) + PixelHeight (0xBA)
    pw = b"\xb0" + _vint_size(2) + int(width).to_bytes(2, "big")
    ph = b"\xba" + _vint_size(2) + int(height).to_bytes(2, "big")
    video_elem = b"\xe0" + _vint_size(len(pw + ph)) + pw + ph
    track_entry = b"\xae" + _vint_size(len(video_elem)) + video_elem
    tracks_elem = b"\x16\x54\xae\x6b" + _vint_size(len(track_entry)) + track_entry

    # Segment (0x18538067) using FFmpeg-style unknown/streaming 8-byte size VINT (0x01FFFFFFFFFFFFFF)
    cluster_stub = b"\x1f\x43\xb6\x75" + _vint_size(4) + b"\x00\x00\x00\x00"
    segment = b"\x18\x53\x80\x67\x01\xff\xff\xff\xff\xff\xff\xff" + info_elem + tracks_elem + cluster_stub
    return ebml_hdr + segment


def _aes_cbc_encrypt_emoticon(plain: bytes, aes_key_hex: str) -> bytes:
    key = bytes.fromhex(aes_key_hex)
    padder = sym_padding.PKCS7(128).padder()
    padded = padder.update(plain) + padder.finalize()
    cipher = Cipher(algorithms.AES(key), modes.CBC(key))
    enc = cipher.encryptor()
    return enc.update(padded) + enc.finalize()


@pytest.mark.asyncio
async def test_issue4_corrupt_local_emoticon_cache_triggers_cdn_fallback_and_native_webm_sticker(
    tmp_path: Path,
) -> None:
    """Reproduce Issue #4: 61,664 B undecodable local Emoticon cache labeled `image/gif` must fall back
    to `cdn_url` (even when CDN responds with `Content-Type: image/jpg`), transcode to 512px VP9 WebM,
    and send to Telegram with `DocumentAttributeSticker` + `DocumentAttributeVideo(w=512, h=512)`.
    """
    corrupt_local_cache = bytes((i * 73 + 19) & 0xFF for i in range(61664))
    assert len(corrupt_local_cache) == 61664
    cdn_gif = _make_animated_gif_bytes(size=(240, 240), frames_count=5, duration_ms=60)
    fake_webm_512 = _make_minimal_valid_ebml_webm(width=512, height=512, duration_ms=300.0)

    cdn_hits: list[str] = []
    ffmpeg_cmds: list[list[str]] = []

    def wechatd_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/media/wxid_alice:42":
            # Exact Issue #4 behavior: local cache returns 200 with 61,664 opaque bytes & preset image/gif
            return httpx.Response(200, content=corrupt_local_cache, headers={"Content-Type": "image/gif"})
        return httpx.Response(404)

    def ext_http_handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        cdn_hits.append(u)
        if u == "https://emoji.qpic.cn/wx_emoji/issue4_anim":
            # Exact Issue #4 behavior: WeChat CDN serves GIF bytes with `Content-Type: image/jpg`
            return httpx.Response(200, content=cdn_gif, headers={"Content-Type": "image/jpg"})
        return httpx.Response(404)

    async def fake_ffmpeg_sub(cmd: list[str], stdin_bytes: bytes | None = None, *, timeout: float = 30.0) -> bytes:
        _ = (stdin_bytes, timeout)
        ffmpeg_cmds.append(list(cmd))
        in_idx = cmd.index("-i") + 1
        in_bytes = Path(cmd[in_idx]).read_bytes()
        if not in_bytes.startswith((b"GIF87a", b"GIF89a")):
            raise MediaConversionError("Error opening input: End of file")
        Path(cmd[-1]).write_bytes(fake_webm_512)
        return b""

    store = Store(tmp_path / "issue4.db")
    store.owner = 42
    store.link("wxid_alice", -1008801, "Alice")

    cfg = _make_config(tmp_path)
    bot = FakeBot()
    ext_http = httpx.AsyncClient(transport=httpx.MockTransport(ext_http_handler), follow_redirects=False)
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(wechatd_handler))
    core = BridgeCore(cfg, store, wechat, bot, FakeUser(), link_http_client=ext_http)

    try:
        with patch("tg_bridge.media._run_subprocess", side_effect=fake_ffmpeg_sub):
            await core.handle_event(
                {
                    "id": 1,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "wxid_alice:42",
                        "thread_id": "wxid_alice",
                        "svr_id": "990042",
                        "is_group": False,
                        "is_sender": False,
                        "sender_name": "Alice",
                        "msg_type": "sticker",
                        "media": {
                            "available": True,
                            "quality": "preview",
                            "is_original": False,
                            "mime": "image/gif",
                            "size": 61664,
                            "declared_size": len(cdn_gif),
                            "cdn_url": "https://emoji.qpic.cn/wx_emoji/issue4_anim",
                        },
                    },
                }
            )

        assert cdn_hits == ["https://emoji.qpic.cn/wx_emoji/issue4_anim"]
        assert len(bot.sent_messages) == 0
        assert len(bot.sent_files) == 1

        sent_entry = bot.sent_files[0]
        assert sent_entry["file"].name == "sticker.webm"
        assert sent_entry["file"].getvalue() == fake_webm_512
        assert sent_entry.get("caption") is None
        assert sent_entry.get("mime_type") == "video/webm"
        assert sent_entry.get("nosound_video") is True

        attrs = sent_entry.get("attributes") or []
        sticker_attrs = [a for a in attrs if isinstance(a, types.DocumentAttributeSticker)]
        video_attrs = [a for a in attrs if isinstance(a, types.DocumentAttributeVideo)]
        assert len(sticker_attrs) == 1
        assert isinstance(sticker_attrs[0].stickerset, types.InputStickerSetEmpty)
        assert len(video_attrs) == 1
        assert video_attrs[0].w == 512 and video_attrs[0].h == 512
        assert video_attrs[0].duration == pytest.approx(0.3, abs=0.05)

        # Verify FFmpeg filter upscales 240x240 so max side == 512px (not `min(512,iw)`)
        assert ffmpeg_cmds
        vf_arg = ffmpeg_cmds[0][ffmpeg_cmds[0].index("-vf") + 1]
        assert "min(512,iw)" not in vf_arg
        assert "512" in vf_arg
    finally:
        await ext_http.aclose()
        await core.stop()
        await wechat.close()
        store.close()


@pytest.mark.asyncio
async def test_issue4_animated_to_webm_sticker_rejects_corrupt_bytes_and_scales_to_512px() -> None:
    """`animated_to_webm_sticker` must raise `MediaConversionError` on corrupt/non-GIF data instead of
    returning `(data, 'image/gif')`, while still allowing valid Pillow-decodable GIF fallback when FFmpeg fails.
    """
    corrupt_61664 = bytes((i * 31 + 7) & 0xFF for i in range(61664))
    with pytest.raises(MediaConversionError):
        await animated_to_webm_sticker(corrupt_61664)

    truncated_gif = b"GIF89a\xf0\x00\xf0\x00_truncated_corrupt_stream"
    with patch("tg_bridge.media._run_subprocess", side_effect=MediaConversionError("Invalid data")):
        with pytest.raises(MediaConversionError):
            await animated_to_webm_sticker(truncated_gif)

    valid_gif = _make_animated_gif_bytes(size=(200, 150), frames_count=3)
    with patch("tg_bridge.media._run_subprocess", side_effect=MediaConversionError("ffmpeg unavailable")):
        fb_bytes, fb_mime = await animated_to_webm_sticker(valid_gif)
        assert fb_mime == "image/gif"
        assert fb_bytes == valid_gif

    captured_vf: list[str] = []

    async def capture_sub(cmd: list[str], stdin_bytes: bytes | None = None, *, timeout: float = 30.0) -> bytes:
        _ = (stdin_bytes, timeout)
        if "-vf" in cmd:
            captured_vf.append(cmd[cmd.index("-vf") + 1])
        elif "-filter_complex" in cmd:
            captured_vf.append(cmd[cmd.index("-filter_complex") + 1])
        Path(cmd[-1]).write_bytes(_make_minimal_valid_ebml_webm(512, 384, 200.0))
        return b""

    with patch("tg_bridge.media._run_subprocess", side_effect=capture_sub):
        out_webm, out_mime = await animated_to_webm_sticker(valid_gif)
        assert out_mime == "video/webm" and out_webm.startswith(b"\x1a\x45\xdf\xa3")

        hevc_part = b"\x00\x00\x00\x18ftyphevc\x00\x00\x00\x00hevc" + b"\x33" * 48
        wxgf_raw = b"wxgf\x10\x00\x00\x00\x00\x00\x00\x01" + hevc_part
        wxgf_out, wxgf_mime = await wxgf_to_sticker(wxgf_raw)
        assert wxgf_mime == "video/webm" and wxgf_out.startswith(b"\x1a\x45\xdf\xa3")

    assert len(captured_vf) == 2
    for vf in captured_vf:
        assert "min(512,iw)" not in vf
        assert "if(gte(iw,ih),512,-2)" in vf


@pytest.mark.asyncio
async def test_issue4_aes_encrypted_local_cache_and_encrypted_extern_url_fallback(tmp_path: Path) -> None:
    """Verify AES-128-CBC (`key`, `iv=key`) decryption works for both encrypted local Emoticon cache
    and encrypted `extern_url` / `encrypt_url` stickers when plaintext `cdn_url` is absent.
    """
    aes_hex = "0123456789abcdeffedcba9876543210"
    plain_gif = _make_animated_gif_bytes(size=(240, 240), frames_count=4)
    enc_gif = _aes_cbc_encrypt_emoticon(plain_gif, aes_hex)
    assert len(enc_gif) % 16 == 0
    assert not enc_gif.startswith(b"GIF8")

    fake_webm = _make_minimal_valid_ebml_webm(512, 512, 240.0)
    cdn_calls: list[str] = []

    def wechatd_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/media/wxid_alice:101":
            return httpx.Response(200, content=enc_gif, headers={"Content-Type": "application/octet-stream"})
        if req.url.path == "/v1/media/wxid_alice:102":
            return httpx.Response(200, content=b"\x99" * 61664, headers={"Content-Type": "image/gif"})
        return httpx.Response(404)

    def ext_http_handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        cdn_calls.append(u)
        if u == "https://emoji.qpic.cn/wx_emoji/extern_enc_102":
            return httpx.Response(200, content=enc_gif, headers={"Content-Type": "application/octet-stream"})
        return httpx.Response(404)

    async def fake_ffmpeg_sub(cmd: list[str], stdin_bytes: bytes | None = None, *, timeout: float = 30.0) -> bytes:
        _ = (stdin_bytes, timeout)
        in_bytes = Path(cmd[cmd.index("-i") + 1]).read_bytes()
        assert in_bytes == plain_gif
        Path(cmd[-1]).write_bytes(fake_webm)
        return b""

    store = Store(tmp_path / "aes_sticker.db")
    store.owner = 42
    store.link("wxid_alice", -1008802, "Alice")
    bot = FakeBot()
    ext_http = httpx.AsyncClient(transport=httpx.MockTransport(ext_http_handler), follow_redirects=False)
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(wechatd_handler))
    core = BridgeCore(_make_config(tmp_path), store, wechat, bot, FakeUser(), link_http_client=ext_http)

    try:
        with patch("tg_bridge.media._run_subprocess", side_effect=fake_ffmpeg_sub):
            # Case A: Local cache is AES-128-CBC encrypted -> decrypted locally without hitting CDN!
            await core.handle_event(
                {
                    "id": 1,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "wxid_alice:101",
                        "thread_id": "wxid_alice",
                        "svr_id": "990101",
                        "msg_type": "sticker",
                        "media": {
                            "aes_key": aes_hex,
                            "cdn_url": "https://emoji.qpic.cn/wx_emoji/should_not_be_needed",
                        },
                    },
                }
            )
            assert cdn_calls == []
            assert bot.sent_files[-1]["file"].name == "sticker.webm"

            # Case B: Local cache is undecodable even with aes_key, no cdn_url, falls back to extern_url + AES!
            await core.handle_event(
                {
                    "id": 2,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "wxid_alice:102",
                        "thread_id": "wxid_alice",
                        "svr_id": "990102",
                        "msg_type": "sticker",
                        "media": {
                            "aes_key": aes_hex,
                            "extern_url": "https://emoji.qpic.cn/wx_emoji/extern_enc_102",
                        },
                    },
                }
            )
            assert cdn_calls == ["https://emoji.qpic.cn/wx_emoji/extern_enc_102"]
            assert len(bot.sent_files) == 2
            assert bot.sent_files[-1]["file"].name == "sticker.webm"
    finally:
        await ext_http.aclose()
        await core.stop()
        await wechat.close()
        store.close()


@pytest.mark.asyncio
async def test_issue4_all_sources_fail_sends_clean_failure_notice_without_corrupt_attachment(
    tmp_path: Path,
) -> None:
    """When both local Emoticon cache and CDN download fail/decode-fail, never upload corrupt bytes
    (`sticker.gif` / `sticker.png`) or pollute auto-collected sticker packs; emit a clean failure notice.
    """
    corrupt_bytes = bytes((i * 17 + 3) & 0xFF for i in range(61664))

    def wechatd_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/media/wxid_alice:404":
            return httpx.Response(200, content=corrupt_bytes, headers={"Content-Type": "image/gif"})
        return httpx.Response(404)

    def ext_http_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    store = Store(tmp_path / "fail_sticker.db")
    store.owner = 42
    store.link("wxid_alice", -1008803, "Alice")
    cfg = _make_config(tmp_path)
    cfg.sticker_pack_auto = "all"

    bot = FakeBot()
    ext_http = httpx.AsyncClient(transport=httpx.MockTransport(ext_http_handler), follow_redirects=False)
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(wechatd_handler))
    core = BridgeCore(cfg, store, wechat, bot, FakeUser(), link_http_client=ext_http)

    try:
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:404",
                    "thread_id": "wxid_alice",
                    "svr_id": "990404",
                    "msg_type": "sticker",
                    "media": {
                        "mime": "image/gif",
                        "cdn_url": "https://emoji.qpic.cn/wx_emoji/expired_404",
                    },
                },
            }
        )
        await core.wait_background_tasks()
        assert bot.sent_files == []
        assert len(bot.sent_messages) == 1
        assert "[动态表情，下载失败]" in bot.sent_messages[0]["text"]
        assert store.list_sticker_packs() == []
    finally:
        await ext_http.aclose()
        await core.stop()
        await wechat.close()
        store.close()


@pytest.mark.asyncio
async def test_issue4_group_and_self_sent_option_a_silent_header_before_native_sticker(
    tmp_path: Path,
) -> None:
    """Option A:
    - Direct incoming sticker (`hdr` empty): send borderless native sticker only (`caption=None`).
    - Group incoming or phone self-sent sticker (`hdr` non-empty): send silent `<b>张三</b>` header first,
      then immediately send borderless native sticker linked to that header.
    """
    gif_bytes = _make_animated_gif_bytes(size=(240, 240), frames_count=3)
    fake_webm = _make_minimal_valid_ebml_webm(512, 512, 180.0)

    def wechatd_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.startswith("/v1/media/"):
            return httpx.Response(200, content=gif_bytes, headers={"Content-Type": "image/gif"})
        return httpx.Response(404)

    async def fake_ffmpeg_sub(cmd: list[str], stdin_bytes: bytes | None = None, *, timeout: float = 30.0) -> bytes:
        _ = (stdin_bytes, timeout)
        Path(cmd[-1]).write_bytes(fake_webm)
        return b""

    store = Store(tmp_path / "opt_a.db")
    store.owner = 42
    store.link("room_dev@chatroom", -1008804, "👥 研发群")
    store.link("wxid_alice", -1008805, "Alice")

    bot = FakeBot()
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(wechatd_handler))
    core = BridgeCore(_make_config(tmp_path), store, wechat, bot, FakeUser())

    try:
        with patch("tg_bridge.media._run_subprocess", side_effect=fake_ffmpeg_sub):
            # 1. Group member sticker -> silent `<b>张三</b>` followed by borderless native sticker
            await core.handle_event(
                {
                    "id": 1,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "room_dev@chatroom:10",
                        "thread_id": "room_dev@chatroom",
                        "svr_id": "991010",
                        "is_group": True,
                        "is_sender": False,
                        "sender_name": "张三",
                        "msg_type": "sticker",
                    },
                }
            )
            assert len(bot.sent_messages) == 1
            hdr_msg = bot.sent_messages[0]
            assert hdr_msg["text"] == "<b>张三</b>"
            assert hdr_msg.get("silent") is True

            assert len(bot.sent_files) == 1
            stk_msg = bot.sent_files[0]
            assert stk_msg.get("caption") is None
            assert stk_msg.get("reply_to") == hdr_msg["id"]
            assert any(isinstance(a, types.DocumentAttributeSticker) for a in (stk_msg.get("attributes") or []))

            # 2. Phone self-sent sticker in direct chat -> silent `<b>我 (手机端)</b>` + borderless sticker
            await core.handle_event(
                {
                    "id": 2,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "wxid_alice:11",
                        "thread_id": "wxid_alice",
                        "svr_id": "991011",
                        "is_group": False,
                        "is_sender": True,
                        "sender_name": "我",
                        "msg_type": "sticker",
                    },
                }
            )
            assert len(bot.sent_messages) == 2
            self_hdr = bot.sent_messages[1]
            assert self_hdr["text"] == "<b>我 (手机端)</b>"
            assert self_hdr.get("silent") is True
            assert len(bot.sent_files) == 2
            assert bot.sent_files[1].get("caption") is None
            assert bot.sent_files[1].get("reply_to") == self_hdr["id"]
    finally:
        await core.stop()
        await wechat.close()
        store.close()


@pytest.mark.asyncio
async def test_issue4_wechat_box_opaque_emoticon_cache_clears_preset_gif_mime_and_separates_extern_url(
    tmp_path: Path,
) -> None:
    """`DBWatcher` must not keep preset `mime='image/gif'` when local Emoticon cache has opaque magic
    bytes, and `emoticon.db` enrichment must keep encrypted `extern_url` separate from plaintext `cdn_url`.
    """
    import hashlib

    account_root = tmp_path / "wxid_tester_0001"
    db_storage = account_root / "db_storage"
    (db_storage / "message").mkdir(parents=True)
    (db_storage / "contact").mkdir(parents=True)
    (db_storage / "emoticon").mkdir(parents=True)
    cache_emo_dir = account_root / "cache" / "2026-12" / "Emoticon"
    cache_emo_dir.mkdir(parents=True)

    sticker_md5 = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    # Write 61,664 B opaque encrypted cache file under `cache/2026-12/Emoticon/<md5>`
    (cache_emo_dir / sticker_md5).write_bytes(bytes((i * 53 + 11) & 0xFF for i in range(61664)))

    c_conn = sqlite3.connect(db_storage / "contact" / "contact.db")
    c_conn.execute("CREATE TABLE contact (username TEXT PRIMARY KEY, nick_name TEXT, remark TEXT, alias TEXT)")
    c_conn.execute("INSERT INTO contact VALUES ('wxid_alice', 'Alice', '', '')")
    c_conn.commit()
    c_conn.close()

    # emoticon.db has NO cdn_url, only encrypted extern_url + aes_key
    e_conn = sqlite3.connect(db_storage / "emoticon" / "emoticon.db")
    e_conn.execute(
        "CREATE TABLE kCustomEmoticonTable (md5 TEXT PRIMARY KEY, cdn_url TEXT, extern_url TEXT, aes_key TEXT)"
    )
    e_conn.execute(
        "INSERT INTO kCustomEmoticonTable VALUES (?, '', 'https://emoji.qpic.cn/wx_emoji/extern_only', '00112233445566778899aabbccddeeff')",
        (sticker_md5,),
    )
    e_conn.commit()
    e_conn.close()

    t_alice = f"Msg_{hashlib.md5(b'wxid_alice').hexdigest()}"
    msg_db = db_storage / "message" / "message_0.db"
    m_conn = sqlite3.connect(msg_db)
    m_conn.execute("CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT)")
    m_conn.execute("INSERT INTO Name2Id VALUES (1, 'wxid_alice')")
    m_conn.execute(
        f'CREATE TABLE "{t_alice}" (local_id INTEGER PRIMARY KEY, server_id TEXT, local_type INTEGER, '
        "create_time INTEGER, is_sender INTEGER, message_content TEXT)"
    )
    m_conn.execute(
        f'INSERT INTO "{t_alice}" VALUES (1, "88001", 47, 1735000100, 0, ?)',
        (f'<msg><emoji md5="{sticker_md5}" len="208369" width="240" height="240" /></msg>',),
    )
    m_conn.commit()
    m_conn.close()

    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        media_root=account_root / "msg",
        bootstrap_from_zero=True,
        media_wait_timeout=0.0,
    )
    try:
        await watcher.poll_once()
        events = watcher.get_events_after(0)
        sticker_events = [e["data"] for e in events if e["data"].get("msg_type") == "sticker"]
        assert len(sticker_events) == 1
        media = sticker_events[0]["media"]
        assert media["mime"] == "application/octet-stream"
        assert media["is_original"] is False
        assert not media.get("cdn_url")
        assert media.get("extern_url") == "https://emoji.qpic.cn/wx_emoji/extern_only"
        assert media.get("aes_key") == "00112233445566778899aabbccddeeff"

        resolved = watcher.resolve_media("wxid_alice:1", tier="full")
        assert resolved is not None
        assert resolved["mime"] == "application/octet-stream"
    finally:
        await watcher.stop()
        pool.close()


@pytest.mark.asyncio
async def test_issue4_neighbors_animated_webp_valid_gif_degrade_static_png_and_redacted_logs(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Walk neighbor flows:
    1. Multi-frame animated WebP -> converted via Pillow frames + FFmpeg to 512px `video/webm` (both inbound & pack).
    2. Valid multi-frame GIF when FFmpeg fails -> degrades to playable `sticker.gif` (whereas truncated GIF89a triggers CDN fallback).
    3. Static PNG / 1-frame GIF -> normalized to 512px `sticker.webp` with `DocumentAttributeSticker` + `DocumentAttributeImageSize(512, ...)`.
    4. On-demand `/v1/messages/item` enrichment when initial SSE lacked `cdn_url`, and logs never leak URL tokens or `aes_key`.
    """
    import logging

    from tg_bridge.sticker_packs import prepare_sticker_upload

    # Build multi-frame animated WebP (120x90, 3 frames)
    webp_frames = [
        Image.new("RGBA", (120, 90), (255, 60, 60, 255)),
        Image.new("RGBA", (120, 90), (60, 255, 60, 255)),
        Image.new("RGBA", (120, 90), (60, 60, 255, 255)),
    ]
    webp_buf = io.BytesIO()
    webp_frames[0].save(webp_buf, format="WEBP", save_all=True, append_images=webp_frames[1:], duration=70, loop=0)
    anim_webp_bytes = webp_buf.getvalue()

    # Build static 200x100 PNG
    png_buf = io.BytesIO()
    Image.new("RGBA", (200, 100), (30, 140, 240, 255)).save(png_buf, format="PNG")
    static_png_bytes = png_buf.getvalue()

    valid_gif_bytes = _make_animated_gif_bytes(size=(180, 180), frames_count=4)
    truncated_gif_header = b"GIF89a\xb4\x00\xb4\x00_corrupt_body_not_decodable"
    fake_webm_rect = _make_minimal_valid_ebml_webm(width=512, height=384, duration_ms=210.0)

    secret_token = "SECRET_CDN_AUTH_TOKEN_998877"
    secret_aes = "deadbeefcafebabe0123456789abcdef"

    # 1. StickerPackManager `prepare_sticker_upload` handles animated WebP -> video/webm & rejects corrupt bytes
    async def fake_webm_sub(cmd: list[str], stdin_bytes: bytes | None = None, *, timeout: float = 30.0) -> bytes:
        _ = (stdin_bytes, timeout)
        Path(cmd[-1]).write_bytes(fake_webm_rect)
        return b""

    with patch("tg_bridge.media._run_subprocess", side_effect=fake_webm_sub):
        pack_payload, pack_name, pack_mime, pack_fmt = await prepare_sticker_upload(anim_webp_bytes, "image/webp")
        assert (pack_name, pack_mime, pack_fmt) == ("sticker.webm", "video/webm", "video")
        assert pack_payload == fake_webm_rect

    with pytest.raises(MediaConversionError):
        await prepare_sticker_upload(b"\x88\x77\x66" * 500, "image/gif")

    def wechatd_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/media/wxid_alice:201":
            # Truncated GIF89a local cache -> must fail Pillow verification and fall back to message_item + CDN
            return httpx.Response(200, content=truncated_gif_header, headers={"Content-Type": "image/gif"})
        if req.url.path == "/v1/messages/item":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "item": {
                        "msg_uid": "wxid_alice:201",
                        "media": {
                            "cdn_url": f"https://emoji.qpic.cn/wx_emoji/anim_webp?authkey={secret_token}",
                            "aes_key": secret_aes,
                        },
                    },
                },
            )
        if req.url.path == "/v1/media/wxid_alice:202":
            return httpx.Response(200, content=static_png_bytes, headers={"Content-Type": "image/png"})
        if req.url.path == "/v1/media/wxid_alice:203":
            return httpx.Response(200, content=valid_gif_bytes, headers={"Content-Type": "image/gif"})
        return httpx.Response(404)

    def ext_http_handler(req: httpx.Request) -> httpx.Response:
        if "anim_webp" in str(req.url):
            return httpx.Response(200, content=anim_webp_bytes, headers={"Content-Type": "application/octet-stream"})
        return httpx.Response(404)

    store = Store(tmp_path / "neighbors.db")
    store.owner = 42
    store.link("wxid_alice", -1008809, "Alice")
    bot = FakeBot()
    ext_http = httpx.AsyncClient(transport=httpx.MockTransport(ext_http_handler), follow_redirects=False)
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(wechatd_handler))
    core = BridgeCore(_make_config(tmp_path), store, wechat, bot, FakeUser(), link_http_client=ext_http)

    try:
        from tg_bridge.__main__ import _configure_logging

        _configure_logging("INFO")
        caplog.set_level(logging.INFO, logger="tg_bridge")

        # Case A: Truncated GIF89a local cache -> on-demand `/v1/messages/item` -> animated WebP CDN -> 512x384 WebM
        with patch("tg_bridge.media._run_subprocess", side_effect=fake_webm_sub):
            await core.handle_event(
                {
                    "id": 1,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "wxid_alice:201",
                        "thread_id": "wxid_alice",
                        "svr_id": "99201",
                        "msg_type": "sticker",
                        "media": {"md5": "1234567890abcdef1234567890abcdef", "aes_key": secret_aes},
                    },
                }
            )
        sent_webm = bot.sent_files[-1]
        assert sent_webm["file"].name == "sticker.webm"
        v_attr = next(a for a in sent_webm["attributes"] if isinstance(a, types.DocumentAttributeVideo))
        assert (v_attr.w, v_attr.h) == (512, 384)

        # Verify neither tg_bridge nor INFO-configured httpx leaks secret CDN query tokens or AES keys
        joined_logs = "\n".join(r.getMessage() for r in caplog.records)
        assert "emoji.qpic.cn" in joined_logs
        assert secret_token not in joined_logs
        assert secret_aes not in joined_logs

        # Case B: Static 200x100 PNG -> normalized to 512x256 static WebP native sticker
        await core.handle_event(
            {
                "id": 2,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:202",
                    "thread_id": "wxid_alice",
                    "svr_id": "99202",
                    "msg_type": "sticker",
                },
            }
        )
        sent_webp = bot.sent_files[-1]
        assert sent_webp["file"].name == "sticker.webp"
        assert sent_webp["mime_type"] == "image/webp"
        sz_attr = next(a for a in sent_webp["attributes"] if isinstance(a, types.DocumentAttributeImageSize))
        assert (sz_attr.w, sz_attr.h) == (512, 256)
        assert any(isinstance(a, types.DocumentAttributeSticker) for a in sent_webp["attributes"])

        # Case C: Valid decodable multi-frame GIF when FFmpeg fails -> degrades gracefully to playable `sticker.gif`
        with patch("tg_bridge.media._run_subprocess", side_effect=MediaConversionError("no vp9 encoder")):
            await core.handle_event(
                {
                    "id": 3,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "wxid_alice:203",
                        "thread_id": "wxid_alice",
                        "svr_id": "99203",
                        "msg_type": "sticker",
                    },
                }
            )
        sent_gif = bot.sent_files[-1]
        assert sent_gif["file"].name == "sticker.gif"
        assert sent_gif["file"].getvalue() == valid_gif_bytes
    finally:
        await ext_http.aclose()
        await core.stop()
        await wechat.close()
        store.close()

