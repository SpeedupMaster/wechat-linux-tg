"""Regression tests for outgoing Telegram stickers (.tgs Lottie, video/mp4, thumbnail fallback,
and graceful MediaConversionError handling in outbound sender & forwards).
"""
from __future__ import annotations

import gzip
import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from PIL import Image
from telethon.tl import types

from tests.test_tg_bridge import FakeBot, FakeUser, _make_config
from tg_bridge.client import WeChatdClient
from tg_bridge.core import BridgeCore
from tg_bridge.media import MediaConversionError, tg_sticker_to_png_or_gif
from tg_bridge.store import Store


def _make_minimal_tgs_bytes(*, frames: int = 30, fps: int = 30, w: int = 512, h: int = 512) -> bytes:
    """Build a valid gzip-compressed Lottie JSON (.tgs) animated square sticker."""
    lottie = {
        "v": "5.5.2",
        "fr": fps,
        "ip": 0,
        "op": frames,
        "w": w,
        "h": h,
        "nm": "test_sticker",
        "ddd": 0,
        "assets": [],
        "layers": [
            {
                "ddd": 0,
                "ind": 1,
                "ty": 1,
                "nm": "solid",
                "sr": 1,
                "ks": {
                    "o": {"a": 0, "k": 100},
                    "r": {"a": 0, "k": 0},
                    "p": {
                        "a": 1,
                        "k": [
                            {
                                "t": 0,
                                "s": [128, 256, 0],
                                "e": [384, 256, 0],
                                "i": {"x": 1, "y": 1},
                                "o": {"x": 0, "y": 0},
                            },
                            {"t": frames, "s": [384, 256, 0]},
                        ],
                    },
                    "a": {"a": 0, "k": [64, 64, 0]},
                    "s": {"a": 0, "k": [100, 100, 100]},
                },
                "ao": 0,
                "sw": 128,
                "sh": 128,
                "sc": "#ff4080",
                "ip": 0,
                "op": frames,
                "st": 0,
            }
        ],
    }
    return gzip.compress(json.dumps(lottie).encode("utf-8"))


def _make_webp_bytes(size: tuple[int, int] = (128, 128), color: tuple[int, int, int, int] = (40, 160, 240, 255)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, color).save(buf, format="WEBP")
    return buf.getvalue()


def _make_gif_bytes(size: tuple[int, int] = (64, 64)) -> bytes:
    f1 = Image.new("RGBA", size, (255, 0, 0, 255))
    f2 = Image.new("RGBA", size, (0, 255, 0, 255))
    buf = io.BytesIO()
    f1.save(buf, format="GIF", save_all=True, append_images=[f2], duration=80, loop=0)
    return buf.getvalue()


@pytest.mark.asyncio
async def test_tg_sticker_to_png_or_gif_converts_tgs_lottie_to_animated_gif() -> None:
    """Real .tgs (application/x-tgsticker, gzipped Lottie JSON) converts to a multi-frame GIF sticker."""
    tgs_bytes = _make_minimal_tgs_bytes(frames=30, fps=30, w=512, h=512)
    out_bytes, out_name, wx_kind = await tg_sticker_to_png_or_gif(tgs_bytes, "application/x-tgsticker")

    assert out_name == "sticker.gif"
    assert wx_kind == "sticker"
    assert out_bytes[:6] in (b"GIF87a", b"GIF89a")
    with Image.open(io.BytesIO(out_bytes)) as img:
        assert img.format == "GIF"
        assert getattr(img, "n_frames", 1) >= 2
        assert max(img.size) <= 384


@pytest.mark.asyncio
async def test_tg_sticker_to_png_or_gif_routes_mp4_video_sticker_to_ffmpeg() -> None:
    """Non-WebM video stickers (video/mp4 or ftyp magic) route to ffmpeg -> GIF instead of Pillow."""
    mp4_stub = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"
    fake_gif = _make_gif_bytes()
    called_cmds: list[list[str]] = []

    async def fake_sub(cmd: list[str], stdin_bytes: bytes | None = None, *, timeout: float = 30.0) -> bytes:
        _ = (stdin_bytes, timeout)
        called_cmds.append(list(cmd))
        Path(cmd[-1]).write_bytes(fake_gif)
        return b""

    with patch("tg_bridge.media._run_subprocess", side_effect=fake_sub):
        out_bytes, out_name, wx_kind = await tg_sticker_to_png_or_gif(mp4_stub, "video/mp4")

    assert called_cmds and called_cmds[0][0] == "ffmpeg"
    assert (out_bytes, out_name, wx_kind) == (fake_gif, "sticker.gif", "sticker")


@pytest.mark.asyncio
async def test_outgoing_tgs_sticker_falls_back_to_raster_thumbnail_when_renderer_unavailable(tmp_path: Path) -> None:
    """If .tgs rendering fails (e.g. rlottie unavailable), outgoing Telegram sticker downloads the
    largest raster PhotoSize thumb (skipping PhotoPathSize) and sends sticker.gif (`kind='sticker'`) to WeChat.
    """
    tgs_bytes = _make_minimal_tgs_bytes()
    thumb_webp = _make_webp_bytes((128, 128))
    sent_media_calls: list[dict[str, Any]] = []

    def wechatd_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/send/media":
            sent_media_calls.append({"path": req.url.path, "len": len(req.content), "body": req.content})
            return httpx.Response(200, json={"ok": True, "svr_id": "77001", "msg_uid": "wxid_alice:77001"})
        return httpx.Response(404)

    class _StickerDownloaderUser(FakeUser):
        def __init__(self) -> None:
            super().__init__()
            self.thumb_args: list[Any] = []

        async def download_media(self, media: Any, *, file: Any = None, thumb: Any = None) -> Any:
            _ = (media, file)
            self.thumb_args.append(thumb)
            if thumb is None:
                return tgs_bytes
            assert not isinstance(thumb, types.PhotoPathSize)
            return thumb_webp

    store = Store(tmp_path / "tgs_thumb_fb.db")
    store.owner = 42
    store.link("wxid_alice", -1009901, "Alice")

    bot = FakeBot()
    user = _StickerDownloaderUser()
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(wechatd_handler))
    core = BridgeCore(_make_config(tmp_path), store, wechat, bot, user)

    raster_thumb = types.PhotoSize(type="m", w=128, h=128, size=len(thumb_webp))
    path_thumb = types.PhotoPathSize(type="j", bytes=b"\x01\x02\x03")
    doc = SimpleNamespace(size=len(tgs_bytes), thumbs=[path_thumb, raster_thumb], attributes=[])
    msg = SimpleNamespace(
        id=501,
        raw_text="",
        text="",
        fwd_from=None,
        grouped_id=None,
        geo=None,
        voice=None,
        photo=None,
        video=None,
        sticker=doc,
        document=doc,
        file=SimpleNamespace(mime_type="application/x-tgsticker", name="AnimatedSticker.tgs"),
        reply_to=None,
        date=None,
    )
    event = SimpleNamespace(chat_id=-1009901, message=msg, sender_id=42)

    try:
        with patch("tg_bridge.media._render_tgs_to_gif_or_png", side_effect=MediaConversionError("rlottie missing")):
            res = await core.handle_telethon_outgoing_event(event)

        assert res is not None
        assert res.get("svr_id") == "77001"
        assert len(sent_media_calls) == 1
        assert b'name="kind"\r\n\r\nsticker\r\n' in sent_media_calls[0]["body"]
        assert b"sticker.gif" in sent_media_calls[0]["body"]
        assert b"GIF89a" in sent_media_calls[0]["body"]
        assert user.thumb_args == [None, raster_thumb]
        assert bot.sent_messages == []
    finally:
        await core.stop()
        await wechat.close()
        store.close()


@pytest.mark.asyncio
async def test_handle_tg_outgoing_catches_media_conversion_error_and_notifies_user(tmp_path: Path) -> None:
    """When sticker conversion fails and no thumbnail fallback exists, handle_tg_outgoing must NOT
    propagate an unhandled MediaConversionError; it replies with an error notice in Telegram and returns None.
    """
    store = Store(tmp_path / "tgs_err.db")
    store.owner = 42
    store.link("wxid_alice", -1009902, "Alice")

    bot = FakeBot()
    wechat = WeChatdClient(
        base_url="http://wechatd",
        token="t",
        transport=httpx.MockTransport(lambda _req: httpx.Response(404)),
    )
    core = BridgeCore(_make_config(tmp_path), store, wechat, bot, FakeUser())

    try:
        res = await core.handle_tg_outgoing(
            tg_chat=-1009902,
            tg_msg_id=601,
            media_kind="sticker",
            media_bytes=b"definitely-not-a-valid-sticker-format",
            media_mime="application/octet-stream",
        )
        assert res is None
        assert len(bot.sent_messages) == 1
        assert bot.sent_messages[0]["reply_to"] == 601
        assert "转换失败" in bot.sent_messages[0]["text"]
    finally:
        await core.stop()
        await wechat.close()
        store.close()


@pytest.mark.asyncio
async def test_tg_sticker_to_png_or_gif_rejects_corrupt_tgs_cleanly() -> None:
    """Corrupt gzip or non-Lottie JSON with TGS MIME raises MediaConversionError cleanly."""
    with pytest.raises(MediaConversionError):
        await tg_sticker_to_png_or_gif(b"\x1f\x8bnot-actually-gzip", "application/x-tgsticker")

    with pytest.raises(MediaConversionError):
        await tg_sticker_to_png_or_gif(gzip.compress(b'{"not": "lottie"}'), "application/x-tgsticker")


@pytest.mark.asyncio
async def test_forwarded_tgs_sticker_uses_raster_thumbnail_fallback(tmp_path: Path) -> None:
    """Forwarded .tgs sticker falls back to raster thumbnail when TGS renderer fails."""
    tgs_bytes = _make_minimal_tgs_bytes()
    thumb_webp = _make_webp_bytes((128, 128))
    sent_media: list[bytes] = []

    def wechatd_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/send/media":
            sent_media.append(req.content)
            return httpx.Response(200, json={"ok": True, "svr_id": "77099", "msg_uid": "wxid_alice:77099"})
        return httpx.Response(404)

    class _FwdStickerUser(FakeUser):
        async def download_media(self, media: Any, *, file: Any = None, thumb: Any = None) -> Any:
            _ = (media, file)
            if thumb is None:
                return tgs_bytes
            return thumb_webp

    store = Store(tmp_path / "tgs_fwd.db")
    store.owner = 42
    store.link("wxid_alice", -1009903, "Alice")

    bot = FakeBot()
    user = _FwdStickerUser()
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(wechatd_handler))
    core = BridgeCore(_make_config(tmp_path), store, wechat, bot, user)

    raster_thumb = types.PhotoSize(type="m", w=128, h=128, size=len(thumb_webp))
    doc = SimpleNamespace(size=len(tgs_bytes), thumbs=[raster_thumb], attributes=[])
    fwd_from = types.MessageFwdHeader(
        date=1735000000,
        from_name="External Friend",
    )
    msg = SimpleNamespace(
        id=701,
        raw_text="",
        text="",
        fwd_from=fwd_from,
        grouped_id=None,
        geo=None,
        voice=None,
        photo=None,
        video=None,
        sticker=doc,
        document=doc,
        file=SimpleNamespace(mime_type="application/x-tgsticker", name="AnimatedSticker.tgs"),
        reply_to=None,
        date=None,
    )
    event = SimpleNamespace(chat_id=-1009903, message=msg, sender_id=42)

    try:
        with patch("tg_bridge.media._render_tgs_to_gif_or_png", side_effect=MediaConversionError("rlottie missing")):
            await core.handle_telethon_outgoing_event(event)
            await core.flush_tg_forwards(-1009903, 0)

        assert len(sent_media) == 1
        assert b'name="kind"\r\n\r\nsticker\r\n' in sent_media[0]
        assert b"sticker.gif" in sent_media[0]
        assert b"GIF89a" in sent_media[0]
    finally:
        await core.stop()
        await wechat.close()
        store.close()
