"""Comprehensive unit and end-to-end tests for WeChat Moments (Phase 1 + Phase 2)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import json
import sqlite3
import struct
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from urllib.parse import urlencode

import aiohttp
import httpx
import pytest
import zstandard
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from PIL import Image

from tg_bridge.client import WeChatdClient
from tg_bridge.core import BridgeConfig, BridgeCore
from tg_bridge.moments import (
    load_moments_html_bytes,
    make_moments_sig,
)
from tg_bridge.store import Store
from wechat_box.atspi_tree import AtspiNode
from wechat_box.db_watcher import DBWatcher
from wechat_box.key_extractor import (
    SQLCIPHER4_PAGE_SIZE,
    SQLCIPHER4_RESERVE_SIZE,
    SQLCIPHER4_SALT_SIZE,
    derive_sqlcipher4_hmac_key,
)
from wechat_box.server import WeChatdServer
from wechat_box.sns import (
    ISAAC64_TEST_VECTOR,
    Isaac64,
    SnsManager,
    build_sns_media_url,
    decrypt_sns_media_bytes,
    is_allowed_sns_cdn_url,
    isaac64_self_test,
    parse_timeline_xml,
    sns_id_to_seconds,
    tid_to_u64,
    u64_to_signed64,
)
from wechat_box.sqlcipher_pool import SQLCipherPool
from wechat_box.ui_queue import UIQueue, UIQueueError

# ---------------------------------------------------------------------------
# Helpers: SQLCipher 4 fixture builder, media generators, & UI doubles
# ---------------------------------------------------------------------------


def _build_encrypted_sqlcipher4_db(tmp_path: Path, rel_path: str, raw_key: bytes, populate_fn: Any) -> Path:
    plain_tmp = tmp_path / f"_plain_{Path(rel_path).name}"
    conn = sqlite3.connect(plain_tmp)
    conn.execute("PRAGMA page_size = 4096")
    conn.execute("CREATE TABLE _init(x)")
    conn.execute("DROP TABLE _init")
    conn.execute("VACUUM")
    conn.close()

    raw = bytearray(plain_tmp.read_bytes())
    raw[20] = SQLCIPHER4_RESERVE_SIZE
    raw[105:107] = struct.pack(">H", SQLCIPHER4_PAGE_SIZE - SQLCIPHER4_RESERVE_SIZE)
    plain_tmp.write_bytes(bytes(raw))

    conn = sqlite3.connect(plain_tmp)
    populate_fn(conn)
    conn.commit()
    conn.close()

    plain_bytes = plain_tmp.read_bytes()
    plain_tmp.unlink(missing_ok=True)
    salt = hashlib.sha256(rel_path.encode("utf-8")).digest()[:16]
    mac_key = derive_sqlcipher4_hmac_key(raw_key, salt)
    reserve_offset = SQLCIPHER4_PAGE_SIZE - SQLCIPHER4_RESERVE_SIZE

    out = bytearray()
    total_pages = len(plain_bytes) // SQLCIPHER4_PAGE_SIZE
    for idx in range(total_pages):
        pgno = idx + 1
        page = plain_bytes[idx * SQLCIPHER4_PAGE_SIZE : (idx + 1) * SQLCIPHER4_PAGE_SIZE]
        iv = hashlib.md5(f"{rel_path}:{pgno}".encode()).digest()
        start = SQLCIPHER4_SALT_SIZE if pgno == 1 else 0
        cipher = Cipher(algorithms.AES(raw_key), modes.CBC(iv)).encryptor()
        ct = cipher.update(page[start:reserve_offset]) + cipher.finalize()
        mac = hmac.new(mac_key, ct + iv + struct.pack("<I", pgno), hashlib.sha512).digest()
        out.extend((salt if pgno == 1 else b"") + ct + iv + mac)

    dest = tmp_path / "db_storage" / rel_path
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(bytes(out))
    return dest


def _make_jpeg_bytes(color: tuple[int, int, int] = (40, 150, 220), size: tuple[int, int] = (96, 72)) -> bytes:
    img = Image.new("RGB", size, color=color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=88)
    return buf.getvalue()


def _make_fake_mp4_bytes(length: int = 180_000) -> bytes:
    header = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"
    body = bytes((i * 37 + 11) & 0xFF for i in range(length - len(header)))
    return header + body


def _make_tg_init_data(bot_token: str, user_id: int, *, auth_date: int | None = None) -> str:
    ad = int(auth_date if auth_date is not None else time.time())
    user_json = json.dumps({"id": user_id, "first_name": "Owner"}, separators=(",", ":"))
    fields = {"auth_date": str(ad), "query_id": "AAHdF6IQAAAAAN0XohDhrOrc", "user": user_json}
    data_check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret_key, data_check.encode("utf-8"), hashlib.sha256).hexdigest()
    return urlencode(fields)


class _FakeBot:
    def __init__(self) -> None:
        self._seq = 200
        self.sent_messages: list[dict[str, Any]] = []
        self.deleted_messages: list[tuple[int, list[int]]] = []

    async def get_me(self) -> Any:
        return SimpleNamespace(id=999001, username="moments_test_bot")

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> Any:
        self._seq += 1
        rec = {"id": self._seq, "chat_id": chat_id, "text": text, **kwargs}
        self.sent_messages.append(rec)
        return SimpleNamespace(id=self._seq)

    async def delete_messages(self, chat_id: int, msg_ids: list[int]) -> None:
        self.deleted_messages.append((chat_id, list(msg_ids)))


class _FakeUser:
    def is_connected(self) -> bool:
        return True

    async def is_user_authorized(self) -> bool:
        return True


class _MomentsAtspiBackend:
    """State-machine AT-SPI2 fake modelling main chat -> Moments window -> composer -> privacy sheet."""

    def __init__(self, *, include_privacy_controls: bool = True) -> None:
        self.state = "main"
        self.include_privacy_controls = include_privacy_controls
        self.clicked: list[str] = []
        self.on_submit: Any = None

    def get_wechat_root(self) -> AtspiNode:
        nav = [
            AtspiNode(role="push button", name="聊天", bounds=(12, 80, 36, 36), actions=["click"]),
            AtspiNode(role="push button", name="通讯录", bounds=(12, 130, 36, 36), actions=["click"]),
            AtspiNode(role="push button", name="朋友圈", bounds=(12, 230, 36, 36), actions=["click"]),
            AtspiNode(role="entry", name="搜索", bounds=(80, 20, 200, 30)),
        ]
        if self.state == "main":
            return AtspiNode(role="application", name="wechat", bounds=(0, 0, 1280, 800), children=nav)

        win_children: list[AtspiNode] = [
            AtspiNode(role="push button", name="刷新", bounds=(430, 24, 28, 28), actions=["click"]),
            AtspiNode(role="push button", name="发表", bounds=(920, 24, 32, 28), actions=["click"]),
            AtspiNode(role="push button", name="最小化", bounds=(980, 24, 24, 24)),
            AtspiNode(role="push button", name="关闭", bounds=(1020, 24, 24, 24)),
        ]
        if self.state == "composer":
            win_children.extend(
                [
                    AtspiNode(
                        role="text",
                        name="这一刻的想法...",
                        bounds=(460, 120, 480, 140),
                        states=frozenset({"visible", "editable", "focusable"}),
                    ),
                    AtspiNode(role="push button", name="发表", bounds=(860, 480, 80, 34), actions=["click"]),
                ]
            )
            if self.include_privacy_controls:
                win_children.append(
                    AtspiNode(role="push button", name="谁可以看", bounds=(460, 340, 480, 36), actions=["click"])
                )
        elif self.state == "privacy":
            win_children.extend(
                [
                    AtspiNode(role="radio button", name="公开", bounds=(480, 180, 300, 36), actions=["click"]),
                    AtspiNode(role="radio button", name="私密", bounds=(480, 230, 300, 36), actions=["click"]),
                    AtspiNode(role="push button", name="完成", bounds=(860, 420, 76, 32), actions=["click"]),
                ]
            )

        moments_win = AtspiNode(
            role="frame",
            name="朋友圈",
            bounds=(400, 10, 660, 760),
            children=win_children,
        )
        return AtspiNode(role="application", name="wechat", bounds=(0, 0, 1280, 800), children=[*nav, moments_win])

    def click_node(self, node: AtspiNode) -> bool:
        label = node.name
        self.clicked.append(f"{label}@{node.bounds}")
        if label == "朋友圈":
            self.state = "moments"
        elif label == "聊天":
            self.state = "main"
        elif label == "发表" and node.y < 100:
            self.state = "composer"
        elif label == "谁可以看":
            self.state = "privacy"
        elif label == "完成":
            self.state = "composer"
        elif label == "发表" and node.y >= 100:
            self.state = "moments"
            if self.on_submit is not None:
                self.on_submit()
        return True


class _MomentsX11Backend:
    def __init__(self, atspi: _MomentsAtspiBackend) -> None:
        self.atspi = atspi
        self.events: list[tuple[str, Any]] = []
        self.clipboard_texts: list[str] = []

    async def set_clipboard_text(self, text: str) -> None:
        self.clipboard_texts.append(text)
        self.events.append(("clipboard_text", text))

    async def hotkey(self, *keys: str) -> None:
        self.events.append(("hotkey", tuple(keys)))

    async def key_press(self, key: str) -> None:
        self.events.append(("key_press", key))
        if key == "Escape" and self.atspi.state in ("composer", "privacy"):
            self.atspi.state = "moments"

    async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
        self.events.append(("click", (x, y, button, clicks)))

    async def mouse_down(self, x: int, y: int, *, button: int = 1) -> None:
        self.events.append(("mouse_down", (x, y, button)))

    async def mouse_up(self, *, button: int = 1) -> None:
        self.events.append(("mouse_up", button))
        if self.atspi.state == "moments":
            self.atspi.state = "composer"

    async def capture_screen_png(self) -> bytes:
        return _make_jpeg_bytes()


# ---------------------------------------------------------------------------
# 1. ISAAC-64 CSPRNG, Media Decryption, Signed int64 tid, & CDN URL Guard
# ---------------------------------------------------------------------------


def test_isaac64_official_vector_and_multi_block_keystream() -> None:
    assert isaac64_self_test() is True
    ctx = Isaac64(0)
    first8 = [ctx.next_u64() for _ in range(8)]
    assert tuple(first8) == ISAAC64_TEST_VECTOR

    ks1 = Isaac64(1234567890123456789).keystream(5000)
    ks2 = Isaac64(1234567890123456789).keystream(5000)
    assert len(ks1) == 5000
    assert ks1 == ks2
    first_word = Isaac64(1234567890123456789).next_u64()
    assert ks1[:8] == struct.pack(">Q", first_word)


def test_decrypt_sns_media_image_trailer_video_128k_and_plaintext_passthrough() -> None:
    key = 9876543210987654321
    jpeg = _make_jpeg_bytes()
    assert jpeg.startswith(b"\xff\xd8\xff") and jpeg.endswith(b"\xff\xd9")

    # Append WeChat 24-byte `75f0d33c + 00000000 + md5` trailer before full-payload ISAAC-64 XOR
    trailer = b"\x75\xf0\xd3\x3c\x00\x00\x00\x00" + hashlib.md5(jpeg).digest()
    plain_with_trailer = jpeg + trailer
    ks_img = Isaac64(key).keystream(len(plain_with_trailer))
    enc_img = bytes(a ^ b for a, b in zip(plain_with_trailer, ks_img, strict=True))

    dec_img, dec_img_mime = decrypt_sns_media_bytes(enc_img, key=key, is_video=False, encrypted_hint=True)
    assert dec_img == jpeg
    assert dec_img_mime == "image/jpeg"

    # Video: only first 131072 bytes (128 KiB) are XORed; tail [131072:] stays raw
    mp4 = _make_fake_mp4_bytes(180_000)
    ks_vid = Isaac64(key).keystream(131072)
    enc_vid = bytes(a ^ b for a, b in zip(mp4[:131072], ks_vid, strict=True)) + mp4[131072:]
    dec_vid, dec_vid_mime = decrypt_sns_media_bytes(enc_vid, key=key, is_video=True, encrypted_hint=True)
    assert dec_vid == mp4
    assert dec_vid_mime == "video/mp4"

    # Already-plaintext JPEG/MP4/WXGF passes through uncorrupted even when encrypted_hint=True
    assert decrypt_sns_media_bytes(jpeg, key=key, is_video=False, encrypted_hint=True) == (jpeg, "image/jpeg")
    assert decrypt_sns_media_bytes(mp4, key=key, is_video=True, encrypted_hint=True) == (mp4, "video/mp4")
    fake_wxgf = b"wxgf\x10\x00\x00\x00payloadbytes1234"
    assert decrypt_sns_media_bytes(fake_wxgf, key=key, is_video=False, encrypted_hint=True) == (
        fake_wxgf,
        "image/x-wxgf",
    )


def test_tid_signed64_roundtrip_and_cdn_url_normalization() -> None:
    ts_sec = 1798400000
    modern_tid_u64 = ((ts_sec * 1000) << 23) | 0x543210
    assert modern_tid_u64 >= (1 << 63)

    sqlite_signed = u64_to_signed64(modern_tid_u64)
    assert sqlite_signed < 0
    assert tid_to_u64(sqlite_signed) == modern_tid_u64
    assert tid_to_u64(str(modern_tid_u64)) == modern_tid_u64
    assert tid_to_u64(str(sqlite_signed)) == modern_tid_u64
    assert sns_id_to_seconds(modern_tid_u64) == ts_sec

    full_img_url = build_sns_media_url(
        "http://shmmsns.qpic.cn/mmsns/abc123/150",
        token="tok_xyz",
        variant="full",
        is_video=False,
    )
    assert full_img_url == "https://shmmsns.qpic.cn/mmsns/abc123/0?token=tok_xyz&idx=1"

    thumb_img_url = build_sns_media_url(
        "http://shmmsns.qpic.cn/mmsns/abc123/150",
        token="tok_xyz",
        variant="thumb",
        is_video=False,
    )
    assert thumb_img_url == "https://shmmsns.qpic.cn/mmsns/abc123/150?token=tok_xyz&idx=1"

    vid_url = build_sns_media_url(
        "http://snsvideo.myqcloud.com/1234/v.mp4?encfilekey=efk1",
        token="vtok",
        variant="full",
        is_video=True,
    )
    assert vid_url == "https://snsvideo.myqcloud.com/1234/v.mp4?token=vtok&idx=1&encfilekey=efk1"

    assert is_allowed_sns_cdn_url("https://shmmsns.qpic.cn/mmsns/abc/0") is True
    assert is_allowed_sns_cdn_url("https://127.0.0.1/mmsns/abc/0") is False
    assert is_allowed_sns_cdn_url("https://evil.example.com/qpic.cn") is False


# ---------------------------------------------------------------------------
# 2. `<TimelineObject>` + `<LocalExtraInfo>` XML Parser & Zstd Compression
# ---------------------------------------------------------------------------


def test_parse_timeline_xml_photos_video_article_channels_and_zstd() -> None:
    # 1) Multi-photo post + Location + Likes & Reply Comments in `<LocalExtraInfo>`
    photo_xml = """<SnsDataItem>
      <TimelineObject>
        <id>14528971234567890123</id>
        <username>wxid_alice</username>
        <createTime>1760000100</createTime>
        <contentDesc>周末外滩散步 [微笑]</contentDesc>
        <location city="上海市" poiName="外滩观景平台" />
        <ContentObject>
          <contentStyle>1</contentStyle>
          <mediaList>
            <media>
              <id>101</id><type>2</type>
              <url type="1" key="111222333" token="tok_full" enc="1">http://shmmsns.qpic.cn/mmsns/p1/150</url>
              <thumb type="1" key="444555666" token="tok_th" enc="1">http://shmmsns.qpic.cn/mmsns/p1/150</thumb>
              <size width="1080" height="1440" />
            </media>
            <media>
              <id>102</id><type>2</type>
              <url type="1">https://shmmsns.qpic.cn/mmsns/p2/0</url>
              <thumb type="1">https://shmmsns.qpic.cn/mmsns/p2/150</thumb>
              <size width="1200" height="900" />
            </media>
          </mediaList>
        </ContentObject>
      </TimelineObject>
      <LocalExtraInfo>
        <like_count>2</like_count>
        <like_user_list>
          <item><username>wxid_bob</username><nickname>Bob</nickname></item>
          <item><username>wxid_self</username><nickname>Me</nickname></item>
        </like_user_list>
        <comment_user_list>
          <item>
            <comment_id>501</comment_id>
            <username>wxid_bob</username>
            <nickname>Bob</nickname>
            <content>拍得真好！</content>
            <create_time>1760000200</create_time>
          </item>
          <item>
            <comment_id>502</comment_id>
            <ref_comment_id>501</ref_comment_id>
            <username>wxid_alice</username>
            <nickname>Alice</nickname>
            <reply_username>wxid_bob</reply_username>
            <reply_nickname>Bob</reply_nickname>
            <content>谢谢啦</content>
            <create_time>1760000260</create_time>
          </item>
        </comment_user_list>
      </LocalExtraInfo>
    </SnsDataItem>"""
    p1 = parse_timeline_xml(photo_xml, self_wxid="wxid_self")
    assert p1 is not None
    assert p1["id"] == "14528971234567890123"
    assert p1["kind"] == "images"
    assert p1["location"] == {"city": "上海市", "name": "外滩观景平台", "address": ""}
    assert p1["likedByMe"] is True
    assert len(p1["likes"]) == 2
    assert len(p1["comments"]) == 2
    assert p1["comments"][1]["replyTo"] == {"id": "501", "user": "wxid_bob"}
    assert len(p1["media"]) == 2
    assert p1["media"][0]["_cdn"]["full_key"] == "111222333"
    assert p1["media"][0]["_cdn"]["full_token"] == "tok_full"

    # 2) Video post (`contentStyle=15`) with `<url key="0">` placeholder + `<enc key="...">` fallback + dummy Sight URL
    video_xml = """<TimelineObject>
      <id>14528971234567890200</id>
      <username>wxid_bob</username>
      <createTime>1760000500</createTime>
      <contentDesc>海边日落</contentDesc>
      <ContentObject>
        <contentStyle>15</contentStyle>
        <contentUrl>https://support.weixin.qq.com/security/readtemplate?t=page/sight/upgrade&amp;type=weixin</contentUrl>
        <mediaList>
          <media>
            <id>201</id><type>6</type>
            <url type="1" key="0" token="vtok" enc="1">http://snsvideo.myqcloud.com/v/sunset.mp4</url>
            <thumb type="1" key="777888" token="ttok" enc="1">http://shmmsns.qpic.cn/mmsns/vth/150</thumb>
            <enc key="999888777666555" type="1">1</enc>
            <videoDuration>12.5</videoDuration>
            <size width="720" height="1280" />
          </media>
        </mediaList>
      </ContentObject>
    </TimelineObject>"""
    p_vid = parse_timeline_xml(video_xml)
    assert p_vid is not None
    assert p_vid["kind"] == "video"
    assert p_vid["share"] is None  # Dummy Sight upgrade card filtered out
    assert p_vid["media"][0]["kind"] == "video"
    assert p_vid["media"][0]["_cdn"]["full_key"] == "999888777666555"
    assert p_vid["media"][0]["durationSeconds"] == 12.5

    # 3) Zstd-compressed Official Account article (`mmreadershare`) -> `share.kind == "article"` & `media[0]["full"] == False`
    oa_xml = """<TimelineObject>
      <id>14528971234567890300</id>
      <username>wxid_alice</username>
      <createTime>1760000800</createTime>
      <contentDesc>值得一读</contentDesc>
      <sourceNickName>科技日报</sourceNickName>
      <ContentObject>
        <contentStyle>3</contentStyle>
        <title>Linux 桌面微信零注入架构解析</title>
        <contentUrl>https://mp.weixin.qq.com/s/abcdef123456</contentUrl>
        <mmreadershare><itemshowtype>0</itemshowtype></mmreadershare>
        <mediaList>
          <media>
            <id>301</id><type>2</type>
            <thumb type="1">https://mmbiz.qpic.cn/mmbiz_jpg/cover/150</thumb>
          </media>
        </mediaList>
      </ContentObject>
    </TimelineObject>"""
    compressed_oa = zstandard.ZstdCompressor().compress(oa_xml.encode("utf-8"))
    p_oa = parse_timeline_xml(compressed_oa)
    assert p_oa is not None
    assert p_oa["kind"] == "article"
    assert p_oa["share"]["kind"] == "article"
    assert p_oa["share"]["source"] == "科技日报"
    assert p_oa["media"][0]["full"] is False

    # 4) Channels (`finderFeed`) video card
    channels_xml = """<TimelineObject>
      <id>14528971234567890400</id>
      <username>wxid_carol</username>
      <createTime>1760000900</createTime>
      <ContentObject>
        <contentStyle>28</contentStyle>
        <finderFeed>
          <nickname>航拍中国</nickname>
          <desc>雪山延时摄影</desc>
          <mediaList>
            <media>
              <mediaType>4</mediaType>
              <url>https://finder.video.qq.com/251/snow.mp4</url>
              <thumbUrl>https://shmmsns.qpic.cn/finder/snow_thumb/0</thumbUrl>
              <width>1920</width><height>1080</height>
              <videoPlayDuration>45</videoPlayDuration>
            </media>
          </mediaList>
        </finderFeed>
      </ContentObject>
    </TimelineObject>"""
    p_ch = parse_timeline_xml(channels_xml)
    assert p_ch is not None
    assert p_ch["kind"] == "channels"
    assert p_ch["share"]["kind"] == "channels"
    assert p_ch["share"]["source"] == "航拍中国"
    assert p_ch["media"][0]["kind"] == "video"


# ---------------------------------------------------------------------------
# 3. `SnsManager` + `DBWatcher._poll_sns_updates()` + SQLCipher 4 `sns.db`
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sns_manager_and_db_watcher_flood_guard_live_events_and_cdn_decrypt(tmp_path: Path) -> None:
    raw_key = bytes.fromhex("33" * 32)
    tid_old = ((1760000000 * 1000) << 23) | 11
    tid_friend_new = ((1760001000 * 1000) << 23) | 22
    tid_self_new = ((1760002000 * 1000) << 23) | 33
    media_key = 555666777888999111

    sample_jpeg = _make_jpeg_bytes((220, 90, 40))
    trailer = b"\x75\xf0\xd3\x3c\x00\x00\x00\x00" + hashlib.md5(sample_jpeg).digest()
    enc_cdn_jpeg = bytes(
        a ^ b
        for a, b in zip(sample_jpeg + trailer, Isaac64(media_key).keystream(len(sample_jpeg) + 24), strict=True)
    )
    cover_jpeg = _make_jpeg_bytes((20, 90, 140), size=(320, 180))

    def _make_post_xml(tid_u64: int, user: str, text: str) -> str:
        return f"""<TimelineObject>
          <id>{tid_u64}</id>
          <username>{user}</username>
          <createTime>{sns_id_to_seconds(tid_u64)}</createTime>
          <contentDesc>{text}</contentDesc>
          <ContentObject>
            <contentStyle>1</contentStyle>
            <mediaList>
              <media>
                <id>1</id><type>2</type>
                <url type="1" key="{media_key}" token="ftok" enc="1">http://shmmsns.qpic.cn/mmsns/img_{tid_u64}/150</url>
                <thumb type="1" key="{media_key}" token="ttok" enc="1">http://shmmsns.qpic.cn/mmsns/img_{tid_u64}/150</thumb>
                <size width="96" height="72" />
              </media>
            </mediaList>
          </ContentObject>
        </TimelineObject>"""

    def _populate_initial_sns(conn: sqlite3.Connection) -> None:
        conn.execute("CREATE TABLE SnsTimeLine (tid INTEGER PRIMARY KEY, user_name TEXT, content TEXT)")
        conn.execute(
            "INSERT INTO SnsTimeLine VALUES (?, ?, ?)",
            (u64_to_signed64(tid_old), "wxid_alice", _make_post_xml(tid_old, "wxid_alice", "历史朋友圈")),
        )
        conn.execute(
            """CREATE TABLE SnsMessage_tmp3 (
                local_id INTEGER PRIMARY KEY, feed_id INTEGER, create_time INTEGER,
                type INTEGER, is_read INTEGER, from_username TEXT, from_nickname TEXT,
                to_username TEXT, content TEXT, comment_id INTEGER, reply_comment_id TEXT
            )"""
        )
        conn.execute(
            "INSERT INTO SnsMessage_tmp3 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (1, u64_to_signed64(tid_old), 1760000010, 1, 1, "wxid_alice", "Alice", "wxid_self", "", 0, ""),
        )
        conn.execute("CREATE TABLE SnsConfigV20 (key TEXT, user_name TEXT, str_value TEXT)")
        conn.execute(
            "INSERT INTO SnsConfigV20 VALUES ('sns_bg_url', 'wxid_self', 'https://shmmsns.qpic.cn/mmsns/cover_self/0')"
        )

    _build_encrypted_sqlcipher4_db(tmp_path, "sns/sns.db", raw_key, _populate_initial_sns)

    def _populate_contact(conn: sqlite3.Connection) -> None:
        conn.execute(
            """CREATE TABLE contact (
                username TEXT PRIMARY KEY, local_type INTEGER, alias TEXT,
                remark TEXT, nick_name TEXT, big_head_url TEXT, small_head_url TEXT
            )"""
        )
        conn.execute("INSERT INTO contact VALUES ('wxid_self', 1, 'me_alias', '', '测试本人', '', '')")
        conn.execute("INSERT INTO contact VALUES ('wxid_alice', 1, 'alice_a', '阿丽丝', 'Alice', '', '')")

    _build_encrypted_sqlcipher4_db(tmp_path, "contact/contact.db", raw_key, _populate_contact)

    pool = SQLCipherPool(
        tmp_path / "db_storage",
        {"sns/sns.db": raw_key.hex(), "contact/contact.db": raw_key.hex()},
    )
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        self_wxid="wxid_self",
    )

    def _cdn_handler(req: httpx.Request) -> httpx.Response:
        if "cover_self" in str(req.url):
            return httpx.Response(200, content=cover_jpeg, headers={"Content-Type": "image/jpeg"})
        return httpx.Response(200, content=enc_cdn_jpeg, headers={"Content-Type": "application/octet-stream"})

    watcher.sns._http_client = httpx.AsyncClient(transport=httpx.MockTransport(_cdn_handler))

    try:
        # 1) First poll activates First-Login Flood Guard -> zero Moments events emitted
        await watcher.poll_once()
        first_events = watcher.get_events_after(0)
        assert [e for e in first_events if "moment" in e["type"]] == []
        last_eid = first_events[-1]["id"] if first_events else 0

        # 2) Write live friend post, self post, friend like, and friend comment
        def _populate_live_sns(conn: sqlite3.Connection) -> None:
            _populate_initial_sns(conn)
            conn.execute(
                "INSERT INTO SnsTimeLine VALUES (?, ?, ?)",
                (
                    u64_to_signed64(tid_friend_new),
                    "wxid_alice",
                    _make_post_xml(tid_friend_new, "wxid_alice", "新发的朋友圈动态"),
                ),
            )
            conn.execute(
                "INSERT INTO SnsTimeLine VALUES (?, ?, ?)",
                (
                    u64_to_signed64(tid_self_new),
                    "wxid_self",
                    _make_post_xml(tid_self_new, "wxid_self", "我自己刚发的朋友圈"),
                ),
            )
            conn.execute(
                "INSERT INTO SnsMessage_tmp3 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (2, u64_to_signed64(tid_self_new), 1760002010, 1, 0, "wxid_alice", "Alice", "wxid_self", "", 10, ""),
            )
            conn.execute(
                "INSERT INTO SnsMessage_tmp3 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    3,
                    u64_to_signed64(tid_self_new),
                    1760002020,
                    2,
                    0,
                    "wxid_alice",
                    "Alice",
                    "wxid_self",
                    "赞同！",
                    11,
                    "",
                ),
            )

        sns_path = _build_encrypted_sqlcipher4_db(tmp_path, "sns/sns.db", raw_key, _populate_live_sns)
        st_sns = sns_path.stat()
        import os

        os.utime(sns_path, ns=(st_sns.st_atime_ns, st_sns.st_mtime_ns + 5_000_000))

        await watcher.poll_once()
        emitted_second = watcher.get_events_after(last_eid)
        event_types = [e["type"] for e in emitted_second]
        assert event_types.count("moment_notice.committed") == 2
        assert "moment.published" in event_types
        assert "moment_feed.updated" in event_types

        # Verify negative int64 ordering in list_moments (newest -> oldest)
        listing = watcher.sns.list_moments(limit=10)
        assert [p["id"] for p in listing["items"]] == [
            str(tid_self_new),
            str(tid_friend_new),
            str(tid_old),
        ]

        # Pagination with `before` across negative int64 tids
        older = watcher.sns.list_moments(limit=10, before=str(tid_friend_new))
        assert [p["id"] for p in older["items"]] == [str(tid_old)]

        # ISAAC-64 CDN fetch + decryption + disk cache
        media_path, media_mime = await watcher.sns.resolve_moment_media_file(str(tid_self_new), 0, variant="full")
        assert media_mime == "image/jpeg"
        assert media_path.read_bytes() == sample_jpeg

        # Cover fetch
        cov = await watcher.sns.fetch_cover("wxid_self")
        assert cov is not None
        assert cov[0] == cover_jpeg

        # Notice read tracking
        status_before = watcher.sns.get_status()
        assert status_before["unreadNoticeCount"] == 2
        watcher.sns.mark_notices_read()
        assert watcher.sns.get_status()["unreadNoticeCount"] == 0
    finally:
        await watcher.stop()
        pool.close()


# ---------------------------------------------------------------------------
# 4. `UIQueue.refresh_moments` & `UIQueue.publish_moment` (AT-SPI2 + X11)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ui_queue_refresh_and_publish_text_multi_image_and_privacy_guard(tmp_path: Path) -> None:
    pool = SQLCipherPool(tmp_path / "empty_db", {})
    sns = SnsManager(
        pool,
        self_wxid_fn=lambda: "wxid_self",
        staging_dir=tmp_path / "staging",
    )

    class _WatcherStub:
        def __init__(self) -> None:
            self.sns = sns
            self.polls = 0
            self.published_tid = ((1760099999 * 1000) << 23) | 777

        async def poll_once(self) -> list[dict[str, Any]]:
            self.polls += 1
            return []

        async def wait_for_outbound_moment(self, after_tid_u64: int, timeout: float = 10.0) -> dict[str, Any] | None:
            return {"id": str(self.published_tid), "tid_u64": self.published_tid}

    watcher = _WatcherStub()
    atspi = _MomentsAtspiBackend(include_privacy_controls=True)
    x11 = _MomentsX11Backend(atspi)
    ui = UIQueue(
        atspi,  # type: ignore[arg-type]
        x11,  # type: ignore[arg-type]
        watcher,
        switch_settle_sec=0.0,
        moments_long_press_sec=0.01,
        moments_refresh_settle_sec=0.0,
        db_confirm_timeout=0.5,
    )

    try:
        # 1) refresh_moments + cooldown cache
        r1 = await ui.refresh_moments()
        assert r1 == {"ok": True, "refreshed": True, "cached": False}
        assert watcher.polls == 1
        assert atspi.state == "main"

        r2 = await ui.refresh_moments(min_interval_sec=30.0)
        assert r2 == {"ok": True, "refreshed": False, "cached": True}

        # 2) Pure-text Moment -> long-press Camera (`mouse_down` + `mouse_up`), paste, submit
        pub_txt = await ui.publish_moment({"kind": "text", "text": "纯文字朋友圈测试"})
        assert pub_txt["state"] == "succeeded"
        assert pub_txt["result"]["momentId"] == str(watcher.published_tid)
        assert any(op == "mouse_down" for op, _ in x11.events)
        assert any(op == "mouse_up" for op, _ in x11.events)
        assert "纯文字朋友圈测试" in x11.clipboard_texts
        assert atspi.state == "main"

        # 3) Multi-image Moment (2 images) + `only_me` visibility when privacy controls ARE present
        up1 = sns.stage_upload(_make_jpeg_bytes((200, 50, 50)), filename="a.jpg", kind="image")
        up2 = sns.stage_upload(_make_jpeg_bytes((50, 200, 50)), filename="b.jpg", kind="image")
        p1 = Path(sns.get_upload(up1["id"])["path"])  # type: ignore[index]
        p2 = Path(sns.get_upload(up2["id"])["path"])  # type: ignore[index]
        assert p1.is_file() and p2.is_file()

        pub_imgs = await ui.publish_moment(
            {"kind": "images", "sources": [up1["id"], up2["id"]], "text": "双图仅自己可见"},
            visibility={"kind": "only_me"},
        )
        assert pub_imgs["state"] == "succeeded"
        assert any(("ctrl", "a") == payload for op, payload in x11.events if op == "hotkey")
        assert not p1.exists() and not p2.exists()

        # 4) Privacy safety guard: unsupported audience / mentions abort BEFORE touching UI
        with pytest.raises(UIQueueError) as exc_inc:
            await ui.publish_moment(
                {"kind": "text", "text": "部分可见"},
                visibility={"kind": "include", "UserList": ["wxid_alice"]},
            )
        assert exc_inc.value.code == "moments_privacy_unsupported"

        with pytest.raises(UIQueueError) as exc_men:
            await ui.publish_moment({"kind": "text", "text": "提醒看"}, mentions=["wxid_alice"])
        assert exc_men.value.code == "moments_privacy_unsupported"

        # 5) Privacy safety guard: if `only_me` selector is missing in UI, MUST abort without clicking submit!
        atspi_no_priv = _MomentsAtspiBackend(include_privacy_controls=False)
        submitted_flag = False

        def _mark_submitted() -> None:
            nonlocal submitted_flag
            submitted_flag = True

        atspi_no_priv.on_submit = _mark_submitted
        x11_no_priv = _MomentsX11Backend(atspi_no_priv)
        ui_no_priv = UIQueue(
            atspi_no_priv,  # type: ignore[arg-type]
            x11_no_priv,  # type: ignore[arg-type]
            watcher,
            switch_settle_sec=0.0,
            moments_long_press_sec=0.01,
        )
        with pytest.raises(UIQueueError) as exc_priv:
            await ui_no_priv.publish_moment(
                {"kind": "text", "text": "绝不能公开漏出"},
                visibility={"kind": "only_me"},
            )
        assert exc_priv.value.code == "moments_privacy_unsupported"
        assert submitted_flag is False
    finally:
        await sns.close()
        pool.close()


# ---------------------------------------------------------------------------
# 5. End-to-End: WeChatdServer <-> BridgeCore + MomentsService + ReaderServer
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_e2e_moments_miniapp_routes_notices_ttl_commands_and_publish(tmp_path: Path) -> None:
    assert len(load_moments_html_bytes()) > 300_000

    raw_key = bytes.fromhex("44" * 32)
    tid_post = ((1760500000 * 1000) << 23) | 101
    tid_created = ((1760500900 * 1000) << 23) | 202
    media_key = 333444555666777888

    photo_jpeg = _make_jpeg_bytes((80, 170, 240), size=(120, 90))
    enc_photo = bytes(
        a ^ b for a, b in zip(photo_jpeg, Isaac64(media_key).keystream(len(photo_jpeg)), strict=True)
    )
    avatar_jpeg = _make_jpeg_bytes((120, 80, 200), size=(64, 64))

    post_xml = f"""<SnsDataItem>
      <TimelineObject>
        <id>{tid_post}</id>
        <username>wxid_alice</username>
        <createTime>1760500000</createTime>
        <contentDesc>你好世界 [玫瑰]</contentDesc>
        <ContentObject>
          <contentStyle>1</contentStyle>
          <mediaList>
            <media>
              <id>1</id><type>2</type>
              <url type="1" key="{media_key}" token="ft" enc="1">http://shmmsns.qpic.cn/mmsns/e2e1/150</url>
              <thumb type="1" key="{media_key}" token="tt" enc="1">http://shmmsns.qpic.cn/mmsns/e2e1/150</thumb>
              <size width="120" height="90" />
            </media>
          </mediaList>
        </ContentObject>
      </TimelineObject>
      <LocalExtraInfo>
        <like_user_list>
          <item><username>wxid_self</username><nickname>本人</nickname></item>
        </like_user_list>
      </LocalExtraInfo>
    </SnsDataItem>"""

    def _populate_sns(conn: sqlite3.Connection) -> None:
        conn.execute("CREATE TABLE SnsTimeLine (tid INTEGER PRIMARY KEY, user_name TEXT, content TEXT)")
        conn.execute("INSERT INTO SnsTimeLine VALUES (?, 'wxid_alice', ?)", (u64_to_signed64(tid_post), post_xml))
        conn.execute(
            """CREATE TABLE SnsMessage_tmp3 (
                local_id INTEGER PRIMARY KEY, feed_id INTEGER, create_time INTEGER,
                type INTEGER, is_read INTEGER, from_username TEXT, from_nickname TEXT,
                to_username TEXT, content TEXT, comment_id INTEGER, reply_comment_id TEXT
            )"""
        )
        conn.execute(
            "INSERT INTO SnsMessage_tmp3 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (5, u64_to_signed64(tid_post), 1760500100, 2, 0, "wxid_alice", "Alice", "wxid_self", "欢迎体验！", 88, ""),
        )
        conn.execute("CREATE TABLE SnsConfigV20 (key TEXT, user_name TEXT, str_value TEXT)")
        conn.execute(
            "INSERT INTO SnsConfigV20 VALUES ('sns_bg_url', 'wxid_self', 'https://shmmsns.qpic.cn/mmsns/bg_e2e/0')"
        )

    def _populate_contact(conn: sqlite3.Connection) -> None:
        conn.execute(
            """CREATE TABLE contact (
                username TEXT PRIMARY KEY, local_type INTEGER, alias TEXT,
                remark TEXT, nick_name TEXT, big_head_url TEXT, small_head_url TEXT
            )"""
        )
        conn.execute("INSERT INTO contact VALUES ('wxid_self', 1, 'self_id', '', '机主小王', '', '')")
        conn.execute("INSERT INTO contact VALUES ('wxid_alice', 1, 'alice_wx', '张三', 'Alice', '', '')")

    _build_encrypted_sqlcipher4_db(tmp_path, "sns/sns.db", raw_key, _populate_sns)
    _build_encrypted_sqlcipher4_db(tmp_path, "contact/contact.db", raw_key, _populate_contact)

    staging_dir = tmp_path / "staging"
    pool = SQLCipherPool(
        tmp_path / "db_storage",
        {"sns/sns.db": raw_key.hex(), "contact/contact.db": raw_key.hex()},
    )
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        self_wxid="wxid_self",
    )
    watcher.sns._http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, content=photo_jpeg if "bg_e2e" in str(req.url) else enc_photo)
        )
    )
    watcher.get_avatar = lambda wx_id: (avatar_jpeg, "image/jpeg")  # type: ignore[method-assign]

    atspi = _MomentsAtspiBackend(include_privacy_controls=True)
    x11 = _MomentsX11Backend(atspi)

    async def _fake_wait_outbound(after_tid: int, timeout: float = 10.0) -> dict[str, Any]:
        return {"id": str(tid_created), "tid_u64": tid_created}

    watcher.wait_for_outbound_moment = _fake_wait_outbound  # type: ignore[method-assign]

    ui = UIQueue(
        atspi,  # type: ignore[arg-type]
        x11,  # type: ignore[arg-type]
        watcher,
        switch_settle_sec=0.0,
        moments_long_press_sec=0.01,
        moments_refresh_settle_sec=0.0,
    )

    await watcher.poll_once()
    wxd_server = WeChatdServer(
        token="e2e-secret-token",
        watcher=watcher,
        ui_queue=ui,
        atspi=atspi,  # type: ignore[arg-type]
        staging_dir=staging_dir,
        host="127.0.0.1",
        port=0,
    )
    await wxd_server.start()
    assert wxd_server.bound_port is not None
    wxd_base = f"http://127.0.0.1:{wxd_server.bound_port}"

    bot_token = "123456789:ABCDEF_test_bot_token_for_moments_hmac"
    owner_id = 777888999
    store = Store(tmp_path / "bridge.db")
    store.owner = owner_id
    cfg = BridgeConfig(
        tg_api_id=1,
        tg_api_hash="hash",
        tg_bot_token=bot_token,
        data_dir=tmp_path,
        wechatd_token="e2e-secret-token",
        wechatd_staging_dir=str(staging_dir),
        web_app_url="https://moments.example.com",
        web_app_listen="127.0.0.1:0",
        moment_notice_ttl_sec=0,
    )

    def _ext_link_handler(req: httpx.Request) -> httpx.Response:
        if str(req.url).endswith("/og.jpg"):
            return httpx.Response(200, content=photo_jpeg, headers={"Content-Type": "image/jpeg"})
        html_doc = """<!doctype html><html><head>
          <meta property="og:title" content="Linux 微信朋友圈直连指南" />
          <meta property="og:site_name" content="技术周刊" />
          <meta property="og:image" content="https://articles.example.org/og.jpg" />
        </head><body></body></html>"""
        return httpx.Response(200, content=html_doc.encode("utf-8"), headers={"Content-Type": "text/html"})

    ext_http = httpx.AsyncClient(transport=httpx.MockTransport(_ext_link_handler))
    wxd_client = WeChatdClient(base_url=wxd_base, token="e2e-secret-token", staging_dir=staging_dir)
    bot = _FakeBot()
    core = BridgeCore(cfg, store, wxd_client, bot, _FakeUser(), link_http_client=ext_http)
    assert core.reader is not None
    await core.reader.start()
    reader_base = f"http://127.0.0.1:{core.reader.bound_port}"

    try:
        async with aiohttp.ClientSession() as http:
            # 1) Root Mini App direct-link router (`/?tgWebAppStartParam=m_feed`) + gzip compression
            async with http.get(
                f"{reader_base}/?tgWebAppStartParam=m_feed",
                headers={"Accept-Encoding": "gzip"},
            ) as resp:
                assert resp.status == 200
                assert "Content-Security-Policy" in resp.headers
                shell_html = await resp.text()
                assert "朋友圈" in shell_html
                assert '"eid": "feed"' in shell_html or '"eid":"feed"' in shell_html
                assert "__NONCE__" not in shell_html
                assert "__CFG__" not in shell_html

            # 2) Initial timeline fetch via genuine Telegram `initData` HMAC-SHA256
            init_data = _make_tg_init_data(bot_token, owner_id)
            async with http.post(
                f"{reader_base}/moments/feed/data",
                json={"initData": init_data},
            ) as resp:
                assert resp.status == 200
                feed_data = await resp.json()
                assert feed_data["mode"] == "feed"
                assert feed_data["unreadNotices"] == 1
                ticket = feed_data["ticket"]
                assert ticket
                assert len(feed_data["items"]) == 1
                p0 = feed_data["items"][0]
                assert p0["id"] == str(tid_post)
                assert p0["authorName"] == "张三"  # Enriched from contact remark!
                assert "🌹" in p0["text"]  # `[玫瑰]` converted to emoji!

            # 3) Media proxy: HEAD, GET full decrypted JPEG, Range 206, and ETag 304
            media_url = f"{reader_base}/moments/feed/media/{tid_post}/0?variant=full&ticket={ticket}"
            async with http.head(media_url) as h_resp:
                assert h_resp.status == 200
                assert int(h_resp.headers["Content-Length"]) == len(photo_jpeg)
                etag = h_resp.headers["ETag"]

            async with http.get(media_url, headers={"Range": "bytes=0-31"}) as r_resp:
                assert r_resp.status == 206
                part = await r_resp.read()
                assert part == photo_jpeg[:32]

            async with http.get(media_url, headers={"If-None-Match": etag}) as n_resp:
                assert n_resp.status == 304

            # 4) Notices, mark_notices_read, composer_audience, avatar & cover endpoints
            async with http.post(
                f"{reader_base}/moments/feed/data",
                json={"ticket": ticket, "action": "notices"},
            ) as resp:
                ndata = await resp.json()
                assert len(ndata["items"]) == 1
                assert ndata["items"][0]["text"] == "欢迎体验！"
                assert ndata["items"][0]["fromName"] == "张三"

            async with http.post(
                f"{reader_base}/moments/feed/data",
                json={"ticket": ticket, "action": "mark_notices_read"},
            ) as resp:
                mr = await resp.json()
                assert mr["ok"] is True
                assert mr["updated"] == 1

            async with http.post(
                f"{reader_base}/moments/feed/data",
                json={"ticket": ticket, "action": "composer_audience"},
            ) as resp:
                aud = await resp.json()
                assert any(f["id"] == "wxid_alice" and f["name"] == "张三" for f in aud["friends"])

            async with http.get(f"{reader_base}/moments/feed/avatar/wxid_alice?ticket={ticket}") as av_resp:
                assert av_resp.status == 200
                assert await av_resp.read() == avatar_jpeg

            async with http.get(f"{reader_base}/moments/feed/cover?ticket={ticket}&wxid=wxid_self") as cv_resp:
                assert cv_resp.status == 200
                assert await cv_resp.read() == photo_jpeg

            # 5) Explicitly excluded item ④ (`like`, `comment`, `POST /cover`) returns HTTP 501 with friendly JSON
            for unsupported_act in ("like", "comment"):
                async with http.post(
                    f"{reader_base}/moments/feed/data",
                    json={"ticket": ticket, "action": unsupported_act, "id": str(tid_post), "text": "hi"},
                ) as resp:
                    assert resp.status == 501
                    err_payload = await resp.json()
                    assert "暂未启用" in err_payload["error"]

            async with http.post(f"{reader_base}/moments/feed/cover?ticket={ticket}") as resp:
                assert resp.status == 501

            # 6) Phase 2 End-to-End Upload + Publish Moment via Mini App composer
            async with http.post(
                f"{reader_base}/moments/feed/upload?kind=image&filename=moment.jpg",
                data=photo_jpeg,
                headers={"X-Moments-Ticket": ticket, "Content-Type": "image/jpeg"},
            ) as up_resp:
                assert up_resp.status == 200
                up_json = await up_resp.json()
                source_id = up_json["sourceId"]
                assert source_id

            async with http.post(
                f"{reader_base}/moments/feed/data",
                json={
                    "ticket": ticket,
                    "action": "create_post",
                    "content": {"kind": "images", "sources": [source_id], "text": "端到端发表朋友圈"},
                    "visibility": {"kind": "everyone"},
                },
            ) as pub_resp:
                assert pub_resp.status == 200
                pub_json = await pub_resp.json()
                assert pub_json["ok"] is True
                assert pub_json["momentId"] == str(tid_created)

            # 7) Real-time `moment_notice.committed` push to owner Bot chat + TTL auto-delete cleanup
            await core.handle_event(
                {
                    "id": 99,
                    "type": "moment_notice.committed",
                    "data": {
                        "id": "snsn_9001",
                        "momentId": str(tid_post),
                        "kind": "comment",
                        "unread": True,
                        "from": "wxid_alice",
                        "fromName": "Alice",
                        "text": "实时评论推送测试 [强]",
                        "commentId": "701",
                        "at": int(time.time()),
                    },
                }
            )
            assert len(bot.sent_messages) == 1
            pushed = bot.sent_messages[-1]
            assert pushed["chat_id"] == owner_id
            assert "朋友圈评论" in pushed["text"]
            assert "张三" in pushed["text"]
            assert "👍" in pushed["text"]

            # Wait for 0-second TTL deletion task to fire
            if core._notice_tasks:
                await asyncio.gather(*list(core._notice_tasks), return_exceptions=True)
            assert (owner_id, [pushed["id"]]) in bot.deleted_messages
            assert store.pending_moment_notices() == []

            # 8) `/moments` & `/pyq` Telegram commands: feed, friend search, 1v1 group shortcut, & URL share draft
            await core.commands.handle_command(
                text="/moments", chat_id=owner_id, sender_id=owner_id, is_private=True
            )
            assert "Mini App" in bot.sent_messages[-1]["text"]
            assert "朋友圈" in bot.sent_messages[-1]["buttons"][0][0].text

            await core.commands.handle_command(
                text="/pyq 张三", chat_id=owner_id, sender_id=owner_id, is_private=True
            )
            btn_label = bot.sent_messages[-1]["buttons"][0][0].text
            assert "张三的朋友圈" in btn_label

            # `/pyq` inside a bridged 1v1 friend group opens that friend's album directly
            store.link("wxid_alice", -100555666, "张三")
            await core.commands.handle_command(
                text="/pyq", chat_id=-100555666, sender_id=owner_id, is_private=False
            )
            assert "张三的朋友圈" in bot.sent_messages[-1]["buttons"][0][0].text

            # `/pyq https://mp.weixin.qq.com/s/linux-moments` creates share draft & `resolve_link` fetches OA OG card
            await core.commands.handle_command(
                text="/pyq https://mp.weixin.qq.com/s/linux-moments 推荐阅读",
                chat_id=owner_id,
                sender_id=owner_id,
                is_private=True,
            )
            assert "分享链接到朋友圈" in bot.sent_messages[-1]["buttons"][0][0].text

            web_ctrl = core.reader.moments
            draft_did = next(iter(web_ctrl._moments_share_drafts))
            draft_eid = f"s_{draft_did}"
            sig = make_moments_sig(draft_eid, bot_token)

            async with http.get(f"{reader_base}/moments/{draft_eid}?sig={sig}") as d_resp:
                assert d_resp.status == 200

            async with http.post(f"{reader_base}/moments/{draft_eid}/data", json={"sig": sig}) as dd_resp:
                dd_json = await dd_resp.json()
                assert dd_json["shareDraft"]["url"] == "https://mp.weixin.qq.com/s/linux-moments"
                assert dd_json["shareDraft"]["text"] == "推荐阅读"
                draft_ticket = dd_json["ticket"]

            # Test `action="resolve_link"` fetching OG title, OA accountName & cover preview via SSRF-safe resolver
            async def _fake_resolve_public(url: str, *, via_proxy: bool = False) -> tuple[str, str, str]:
                return url, "", "93.184.216.34"

            async def _fake_fetch_public_bytes(
                url: str,
                *,
                proxy: str = "",
                max_bytes: int = 1048576,
                referer: str = "",
                accept: str = "",
            ) -> tuple[bytes, str, str]:
                if url.endswith("/og.jpg"):
                    return photo_jpeg, "image/jpeg", url
                html_doc = (
                    "<!doctype html><html><head>"
                    '<meta property="og:title" content="Linux 微信朋友圈直连指南" />'
                    '<meta property="og:site_name" content="技术周刊" />'
                    '<meta property="og:image" content="https://mmbiz.qpic.cn/og.jpg" />'
                    "</head><body></body></html>"
                )
                return html_doc.encode("utf-8"), "text/html; charset=utf-8", url

            with (
                patch("tg_bridge.moments._resolve_public_url", _fake_resolve_public),
                patch("tg_bridge.moments._fetch_public_bytes", _fake_fetch_public_bytes),
            ):
                async with http.post(
                    f"{reader_base}/moments/{draft_eid}/data",
                    json={
                        "ticket": draft_ticket,
                        "action": "resolve_link",
                        "url": "https://mp.weixin.qq.com/s/linux-moments",
                    },
                ) as rl_resp:
                    assert rl_resp.status == 200
                    rl_json = await rl_resp.json()
                    assert rl_json["link"]["kind"] == "article"
                    assert rl_json["link"]["title"] == "Linux 微信朋友圈直连指南"
                    assert rl_json["link"]["accountName"] == "技术周刊"
                    cover_preview = rl_json["link"]["coverPreviewUrl"]
                    assert cover_preview

            async with http.get(f"{reader_base}{cover_preview}") as dc_resp:
                assert dc_resp.status == 200
                assert dc_resp.headers["Content-Type"].startswith("image/jpeg")
    finally:
        await core.reader.stop()
        await wxd_client.close()
        await ext_http.aclose()
        await wxd_server.stop()
        await watcher.stop()
        pool.close()
        store.close()
