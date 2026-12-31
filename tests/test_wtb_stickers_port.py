"""Tests for the ported `wechat-telegram-bridge` sticker, GIF, and WXGF v0..v5 conversion pipeline."""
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
from tg_bridge.media import MediaConversionError, tg_sticker_to_png_or_gif, wxgf_to_sticker
from tg_bridge.store import Store


def _make_rotating_tgs(*, frames: int = 30, fps: int = 30) -> bytes:
    def still(v: Any) -> dict[str, Any]:
        return {"a": 0, "k": v}

    lottie = {
        "v": "5.5.2",
        "fr": fps,
        "ip": 0,
        "op": frames,
        "w": 512,
        "h": 512,
        "layers": [
            {
                "ty": 4,
                "ip": 0,
                "op": frames,
                "st": 0,
                "ks": {
                    "o": still(100),
                    "p": still([256, 256, 0]),
                    "a": still([0, 0, 0]),
                    "s": still([100, 100, 100]),
                    "r": still(0),
                },
                "shapes": [
                    {
                        "ty": "gr",
                        "it": [
                            {"ty": "rc", "p": still([0, 0]), "s": still([200, 200]), "r": still(0)},
                            {"ty": "fl", "c": still([1, 0, 0, 0.5]), "o": still(100)},
                            {
                                "ty": "tr",
                                "p": still([0, 0]),
                                "a": still([0, 0]),
                                "s": still([100, 100]),
                                "r": {
                                    "a": 1,
                                    "k": [
                                        {
                                            "t": 0,
                                            "s": [0],
                                            "e": [90],
                                            "i": {"x": [1], "y": [1]},
                                            "o": {"x": [0], "y": [0]},
                                        },
                                        {"t": frames, "s": [90]},
                                    ],
                                },
                                "o": still(100),
                            },
                        ],
                    }
                ],
            }
        ],
    }
    return gzip.compress(json.dumps(lottie).encode("utf-8"))


def _make_static_tgs() -> bytes:
    """2-frame identical Lottie animation (common static sticker export) -> must collapse to 512px static PNG."""
    def still(v: Any) -> dict[str, Any]:
        return {"a": 0, "k": v}

    lottie = {
        "v": "5.5.2",
        "fr": 30,
        "ip": 0,
        "op": 2,
        "w": 512,
        "h": 512,
        "layers": [
            {
                "ty": 4,
                "ip": 0,
                "op": 2,
                "st": 0,
                "ks": {
                    "o": still(100),
                    "p": still([256, 256, 0]),
                    "a": still([0, 0, 0]),
                    "s": still([100, 100, 100]),
                    "r": still(0),
                },
                "shapes": [
                    {
                        "ty": "gr",
                        "it": [
                            {"ty": "rc", "p": still([0, 0]), "s": still([240, 240]), "r": still(0)},
                            {"ty": "fl", "c": still([0.2, 0.6, 1.0, 1]), "o": still(100)},
                            {
                                "ty": "tr",
                                "p": still([0, 0]),
                                "a": still([0, 0]),
                                "s": still([100, 100]),
                                "r": still(0),
                                "o": still(100),
                            },
                        ],
                    }
                ],
            }
        ],
    }
    return gzip.compress(json.dumps(lottie).encode("utf-8"))


def _make_valid_annex_b_hevc_frame(*, marker: int = 1) -> bytes:
    """Build a minimal syntactically valid Annex-B HEVC frame with VPS(32), SPS(33), PPS(34), IDR(19)."""
    def nal(nal_type: int, payload: bytes) -> bytes:
        b0 = (nal_type << 1) & 0x7E
        b1 = 0x01
        return b"\x00\x00\x00\x01" + bytes([b0, b1]) + payload

    return (
        nal(32, b"\x11\x22\x33\x44")
        + nal(33, b"\x55\x66\x77\x88")
        + nal(34, b"\x99\xaa\xbb\xcc")
        + nal(19, bytes([marker, 0xdd, 0xee, 0xff]))
    )


def _make_wxgf_v2_container(width: int, height: int, frames: list[tuple[bytes, bytes | None, int]]) -> bytes:
    """Build a real WeChat WXGF v2 container with per-frame durations, optional alpha streams, and frame headers."""
    has_alpha = any(a is not None for _, a, _ in frames)
    bits: list[int] = []

    def push_bits(val: int, count: int) -> None:
        for i in range(count - 1, -1, -1):
            bits.append((val >> i) & 1)

    push_bits(2, 16)                  # version = 2
    push_bits(width, 16)              # width
    push_bits(height, 16)             # height
    push_bits(len(frames) - 1, 16)    # frame_count - 1
    push_bits(1, 8)                   # progressive = True
    push_bits(0, 16)                  # loop_count = 0
    push_bits(1 if has_alpha else 0, 1)
    if has_alpha:
        push_bits(1, 7)               # alpha_type
    push_bits(0, 1)                   # fixed_duration = False
    push_bits(1, 1)                   # fixed_disposal = True
    push_bits(0, 2)                   # disposal = 0
    push_bits(0, 1)                   # has_palette = False
    while len(bits) % 8 != 0:
        bits.append(0)

    hdr_body = bytes(
        sum(bits[idx + b] << (7 - b) for b in range(8))
        for idx in range(0, len(bits), 8)
    )
    header_len = 5 + len(hdr_body)
    assert header_len >= 15
    out = bytearray(b"wxgf" + bytes([header_len]) + hdr_body)

    for colour, alpha, dur_ms in frames:
        # v2 frame header: 0x00, ver=2, flags=0, size_sel=2 (no extra 4/8 bytes)
        out.extend(b"\x00\x02\x00\x00\x02")
        out.extend(int(dur_ms).to_bytes(2, "big"))
        if has_alpha:
            a_bytes = alpha or b""
            out.extend(len(a_bytes).to_bytes(4, "big"))
            out.extend(a_bytes)
        out.append(0)  # progressive byte
        out.extend(len(colour).to_bytes(4, "big"))
        out.extend(colour)
    return bytes(out)


@pytest.mark.asyncio
async def test_wtb_stickers_module_preserves_soft_alpha_and_unpremultiplies_tgs(tmp_path: Path) -> None:
    """Ported `tg_bridge.stickers` preserves 8-bit soft alpha on static WebP, collapses still TGS to 512px PNG,
    renders animated TGS at 384px GIF (with and without ffmpeg), and hits `StickerDiskCache` on repeat calls.
    """
    from tg_bridge import stickers

    cache = stickers.StickerDiskCache(tmp_path / "sticker_cache")

    # 1. Static WebP with soft semi-transparent pixels -> <=512px PNG preserving exact 1..254 alpha & zeroing alpha==0 RGB
    grad = Image.new("RGBA", (64, 64), (99, 88, 77, 0))
    samples = [
        (10, 20, 30, 1),
        (40, 50, 60, 64),
        (70, 80, 90, 127),
        (100, 110, 120, 128),
        (130, 140, 150, 200),
        (200, 210, 220, 255),
    ]
    for idx, px in enumerate(samples):
        grad.putpixel((idx + 1, 10), px)
    wbuf = io.BytesIO()
    grad.save(wbuf, "WEBP", lossless=True)

    res_static = await stickers.to_wechat_sticker(wbuf.getvalue(), "image/webp", cache=cache)
    assert not isinstance(res_static, str)
    _, png_bytes = res_static
    with Image.open(io.BytesIO(png_bytes)) as im:
        assert im.format == "PNG"
        rgba = im.convert("RGBA")
        assert rgba.getpixel((0, 0)) == (0, 0, 0, 0)
        for idx, want in enumerate(samples):
            assert rgba.getpixel((idx + 1, 10)) == want

    # 2. Visually static 2-frame TGS -> automatically collapses to 512x512 static PNG!
    static_tgs = _make_static_tgs()
    out_b, out_name, out_kind = await tg_sticker_to_png_or_gif(static_tgs, "application/x-tgsticker", cache=cache)
    assert (out_name, out_kind) == ("sticker.png", "image")
    with Image.open(io.BytesIO(out_b)) as im_st:
        assert (im_st.format, im_st.size) == ("PNG", (512, 512))

    # 3. Animated TGS -> 384x384 transparent multi-frame GIF (works even without ffmpeg via Pillow quantizer!)
    anim_tgs = _make_rotating_tgs()
    with patch("tg_bridge.stickers.find_ffmpeg", return_value=None):
        res_anim = await stickers.to_wechat_sticker(anim_tgs, "application/x-tgsticker", cache=cache)
    assert not isinstance(res_anim, str)
    _, gif_bytes = res_anim
    assert len(gif_bytes) <= stickers.WX_STICKER_MAX_BYTES
    with Image.open(io.BytesIO(gif_bytes)) as gim:
        assert gim.format == "GIF"
        assert gim.size == (384, 384)
        assert getattr(gim, "n_frames", 1) >= 4

    # 4. Second call hits StickerDiskCache without invoking tgs_to_wechat_gif again!
    with patch("tg_bridge.stickers.tgs_to_wechat_gif", side_effect=AssertionError("must hit disk cache")):
        cached_res = await stickers.to_wechat_sticker(anim_tgs, "application/x-tgsticker", cache=cache)
    assert cached_res == ("sticker", gif_bytes)


@pytest.mark.asyncio
async def test_outgoing_telegram_gif_converts_to_wechat_animated_sticker_with_video_fallback(tmp_path: Path) -> None:
    """Outgoing Telegram `msg.gif` (animated GIF or MP4 animation) converts to WeChat `sticker.gif` (`kind='sticker'`),
    and falls back to `video` when MP4->GIF conversion fails (matching `wechat-telegram-bridge`).
    """
    sent_parts: list[bytes] = []

    def wechatd_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/send/media":
            sent_parts.append(req.content)
            idx = len(sent_parts)
            return httpx.Response(200, json={"ok": True, "svr_id": f"880{idx}", "msg_uid": f"wxid_alice:{idx}"})
        return httpx.Response(404)

    f1 = Image.new("RGBA", (480, 480), (255, 40, 40, 255))
    f2 = Image.new("RGBA", (480, 480), (40, 255, 40, 255))
    f3 = Image.new("RGBA", (480, 480), (40, 40, 255, 255))
    gbuf = io.BytesIO()
    f1.save(gbuf, format="GIF", save_all=True, append_images=[f2, f3], duration=80, loop=0)
    oversized_edge_gif = gbuf.getvalue()  # 480x480 > 384px -> downscaled to <=384px sticker.gif

    payload_queue: list[bytes] = [oversized_edge_gif, b"\x00\x00\x00\x18ftypmp42_clip"]

    class _GifUser(FakeUser):
        async def download_media(self, media: Any, *, file: Any = None, thumb: Any = None) -> Any:
            _ = (media, file, thumb)
            return payload_queue.pop(0)

    store = Store(tmp_path / "out_gif.db")
    store.owner = 42
    store.link("wxid_alice", -1009950, "Alice")

    bot = FakeBot()
    user = _GifUser()
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(wechatd_handler))
    core = BridgeCore(_make_config(tmp_path), store, wechat, bot, user)

    try:
        # 1) Animated GIF (`msg.gif` set) -> resized to <=384px and sent as `kind="sticker"`, `filename="sticker.gif"`
        doc_gif = SimpleNamespace(size=len(oversized_edge_gif), thumbs=[], attributes=[types.DocumentAttributeAnimated()])
        msg_gif = SimpleNamespace(
            id=801,
            raw_text="",
            text="",
            fwd_from=None,
            grouped_id=None,
            geo=None,
            voice=None,
            photo=None,
            sticker=None,
            gif=doc_gif,
            video=None,
            document=doc_gif,
            file=SimpleNamespace(mime_type="image/gif", name="funny.gif"),
            reply_to=None,
            date=None,
        )
        with patch("tg_bridge.stickers.find_ffmpeg", return_value=None):
            await core.handle_telethon_outgoing_event(SimpleNamespace(chat_id=-1009950, message=msg_gif, sender_id=42))

        assert len(sent_parts) == 1
        assert b'name="kind"\r\n\r\nsticker\r\n' in sent_parts[0]
        assert b'filename="sticker.gif"' in sent_parts[0]

        # 2) MP4 Telegram GIF (`msg.gif` AND `msg.video` both set, as Telethon does!) when ffmpeg is missing
        #    -> falls back cleanly to `kind="video"` instead of crashing or notifying failure!
        doc_mp4 = SimpleNamespace(
            size=29,
            thumbs=[],
            attributes=[types.DocumentAttributeAnimated(), types.DocumentAttributeVideo(duration=2, w=320, h=240)],
        )
        msg_mp4 = SimpleNamespace(
            id=802,
            raw_text="",
            text="",
            fwd_from=None,
            grouped_id=None,
            geo=None,
            voice=None,
            photo=None,
            sticker=None,
            gif=doc_mp4,
            video=doc_mp4,
            document=doc_mp4,
            file=SimpleNamespace(mime_type="video/mp4", name="telegram_anim.mp4"),
            reply_to=None,
            date=None,
        )
        with patch("tg_bridge.stickers.find_ffmpeg", return_value=None):
            await core.handle_telethon_outgoing_event(SimpleNamespace(chat_id=-1009950, message=msg_mp4, sender_id=42))

        assert len(sent_parts) == 2
        assert b'name="kind"\r\n\r\nvideo\r\n' in sent_parts[1]
        assert bot.sent_messages == []
    finally:
        await core.stop()
        await wechat.close()
        store.close()


@pytest.mark.asyncio
async def test_wxgf_v2_container_parses_multiframe_alpha_and_rejects_vvc() -> None:
    """Real multi-frame WXGF v2 container strips per-frame headers before feeding concatenated HEVC streams
    to FFmpeg (preserving frame durations & odd-canvas crop), and VVC/grid WXGF raises `MediaConversionError`.
    """
    c1 = _make_valid_annex_b_hevc_frame(marker=1)
    c2 = _make_valid_annex_b_hevc_frame(marker=2)
    a1 = _make_valid_annex_b_hevc_frame(marker=0xA1)
    a2 = _make_valid_annex_b_hevc_frame(marker=0xA2)
    wxgf_v2 = _make_wxgf_v2_container(241, 241, [(c1, a1, 100), (c2, a2, 100)])

    written_inputs: list[bytes] = []
    captured_cmds: list[list[str]] = []

    async def fake_sub(cmd: list[str], stdin_bytes: bytes | None = None, *, timeout: float = 30.0) -> bytes:
        _ = (stdin_bytes, timeout)
        captured_cmds.append(list(cmd))
        for idx, tok in enumerate(cmd):
            if tok == "-i" and idx + 1 < len(cmd):
                written_inputs.append(Path(cmd[idx + 1]).read_bytes())
        Path(cmd[-1]).write_bytes(b"\x1a\x45\xdf\xa3_WEBM_OUT")
        return b""

    with patch("tg_bridge.media._run_subprocess", side_effect=fake_sub):
        out_webm, out_mime = await wxgf_to_sticker(wxgf_v2)

    assert out_mime == "video/webm"
    assert out_webm == b"\x1a\x45\xdf\xa3_WEBM_OUT"
    # Verify per-frame WXGF headers were stripped so FFmpeg received pure concatenated Annex-B colour & mask streams!
    assert written_inputs[:2] == [c1 + c2, a1 + a2]
    assert any("crop='min(iw,241)':'min(ih,241)':0:0" in arg for arg in captured_cmds[0])
    assert "-framerate" in captured_cmds[0] and "10" in captured_cmds[0]

    # Grid-tiled / VVC WXGF container (atom id=9, mode=1) -> rejected cleanly with MediaConversionError
    vvc_wxgf = (
        b"wxgf"
        + bytes([19, 0, 2])
        + (64).to_bytes(2, "big")
        + (64).to_bytes(2, "big")
        + bytes(8)
        + bytes([9, 0, 1, 0, 0, 0, 1, 1, 0])
    )
    with pytest.raises(MediaConversionError, match="Unsupported WXGF"):
        await wxgf_to_sticker(vvc_wxgf)


@pytest.mark.asyncio
async def test_inbound_sticker_falls_back_cleanly_when_telegram_refuses_native_sticker(tmp_path: Path) -> None:
    """When Telegram rejects `DocumentAttributeSticker` with an RPCError (e.g. `STICKER_INVALID`),
    `_deliver_sticker` falls back to media upload without crashing.
    """
    from telethon import errors

    png_buf = io.BytesIO()
    Image.new("RGBA", (128, 128), (40, 180, 100, 255)).save(png_buf, format="PNG")
    png_bytes = png_buf.getvalue()

    def wechatd_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/media/wxid_alice:91":
            return httpx.Response(200, content=png_bytes, headers={"Content-Type": "image/png"})
        return httpx.Response(404)

    class _RefusingStickerBot(FakeBot):
        def __init__(self) -> None:
            super().__init__()
            self.attempts = 0

        async def send_file(self, chat_id: int, file: Any, **kw: Any) -> Any:
            self.attempts += 1
            attrs = kw.get("attributes") or []
            if any(isinstance(a, types.DocumentAttributeSticker) for a in attrs):
                raise errors.RPCError(None, "STICKER_INVALID", 400)
            return await super().send_file(chat_id, file, **kw)

    store = Store(tmp_path / "rpc_fb.db")
    store.owner = 42
    store.link("wxid_alice", -1009960, "Alice")

    bot = _RefusingStickerBot()
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(wechatd_handler))
    core = BridgeCore(_make_config(tmp_path), store, wechat, bot, FakeUser())

    try:
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:91",
                    "thread_id": "wxid_alice",
                    "svr_id": "990091",
                    "msg_type": "sticker",
                },
            }
        )
        assert bot.attempts == 2
        assert len(bot.sent_files) == 1
        assert bot.sent_files[0]["file"].name == "sticker.webp"
    finally:
        await core.stop()
        await wechat.close()
        store.close()
