"""Regression tests for tg_bridge media, cards, calls, SSRF/streaming, history_web, & moments webapp optimizations."""
from __future__ import annotations

import asyncio
import gzip
import io
import json
import logging
import time
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import aiohttp
import httpx
import pytest
from PIL import Image

from tg_bridge import calls as calls_mod
from tg_bridge import cards as cards_mod
from tg_bridge import media as media_mod
from tg_bridge import moments as moments_mod
from tg_bridge.core import BridgeConfig, BridgeCore
from tg_bridge.formatting import enrich_link_metadata, fetch_link_cover_photo
from tg_bridge.history_web import HistoryWebController
from tg_bridge.social import SocialLinkFetcher
from tg_bridge.store import Store
from tg_bridge.webapp.auth import (
    MOMENTS_SIG_TTL,
    make_handoff_ticket,
    make_moments_sig,
    verify_moments_sig,
)
from tg_bridge.webapp.moments_ctrl import (
    get_moments_static_asset,
    load_moments_html_bytes,
    load_moments_shell_bytes,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_png_bytes(size: tuple[int, int] = (32, 32), color: tuple[int, int, int] = (20, 140, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="PNG")
    return buf.getvalue()


def _make_webp_bytes(size: tuple[int, int] = (32, 32), animated: bool = False) -> bytes:
    buf = io.BytesIO()
    if animated:
        f1 = Image.new("RGBA", size, (255, 0, 0, 255))
        f2 = Image.new("RGBA", size, (0, 255, 0, 255))
        f1.save(buf, format="WEBP", save_all=True, append_images=[f2], duration=80, loop=0)
    else:
        Image.new("RGB", size, (40, 180, 90)).save(buf, format="WEBP")
    return buf.getvalue()


class _CountingByteStream(httpx.AsyncByteStream):
    """Yields fixed-size chunks and records exactly how many chunks were consumed."""

    def __init__(self, chunk: bytes, total_chunks: int) -> None:
        self._chunk = chunk
        self._total = total_chunks
        self.yielded = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for _ in range(self._total):
            self.yielded += 1
            yield self._chunk

    async def aclose(self) -> None:
        return None


# ---------------------------------------------------------------------------
# 1. Cards font cache sizing & Calls teardown / diagnostics
# ---------------------------------------------------------------------------


def test_cards_font_cache_maxsize_and_voip_constants() -> None:
    assert cards_mod._load_font.cache_info().maxsize == 64
    assert not hasattr(calls_mod, "_reclaim_call_memory")
    assert calls_mod.VOIP_KIND_AUDIO == 1
    assert calls_mod.VOIP_KIND_VIDEO == 2
    assert calls_mod.VOIP_KIND_VIDEO_SHM == 3


@pytest.mark.asyncio
async def test_calls_sync_mutual_contacts_logs_errors_instead_of_swallowing(caplog: pytest.LogCaptureFixture) -> None:
    class _FailingRelay:
        async def get_me(self) -> Any:
            raise RuntimeError("relay rpc down")

        async def __call__(self, *_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("relay call failed")

    core = SimpleNamespace(relay=_FailingRelay(), relay_ready=True, user=None, user_ready=False)
    mgr = calls_mod.CallBridgeManager(core)  # type: ignore[arg-type]

    with caplog.at_level(logging.DEBUG, logger="tg_bridge.calls"):
        await mgr.sync_mutual_call_contacts()

    assert any("Failed to sync mutual call contacts" in rec.getMessage() for rec in caplog.records)


# ---------------------------------------------------------------------------
# 2. Media fast-reject non-image magic & thread offload
# ---------------------------------------------------------------------------


def test_is_static_image_document_fast_rejects_non_images_without_pillow() -> None:
    random_doc = b"%PDF-1.7\n" + (b"X" * 1024)
    with patch.object(media_mod.Image, "open", side_effect=AssertionError("Pillow should not be called")):
        assert media_mod.is_static_image_document("application/pdf", "doc.pdf", random_doc) is False
        # Even with spoofed image MIME, non-image magic header is rejected in O(1)
        assert media_mod.is_static_image_document("image/png", "fake.png", random_doc) is False
        assert media_mod.is_static_image_document("image/webp", "fake.webp", random_doc) is False
        # Valid static PNG / JPEG / WebP accepted without Pillow
        assert media_mod.is_static_image_document("image/png", "real.png", _make_png_bytes()) is True
        assert media_mod.is_static_image_document("image/webp", "static.webp", _make_webp_bytes(animated=False)) is True
        # Animated WebP rejected via VP8X header flag without Pillow!
        assert media_mod.is_static_image_document("image/webp", "anim.webp", _make_webp_bytes(animated=True)) is False


# ---------------------------------------------------------------------------
# 3. SSRF Protection & Streaming Byte-Cap Enforcement (`formatting.py` & `social.py`)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_formatting_ssrf_rejection_for_private_metadata_and_redirects() -> None:
    requested: list[str] = []
    valid_png = _make_png_bytes()

    def _handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        requested.append(u)
        if u == "https://public.example.com/redir-loopback":
            return httpx.Response(302, headers={"Location": "http://127.0.0.1/secret.png"})
        if u == "https://public.example.com/redir-metadata":
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data/"})
        if u == "https://public.example.com/redir-private":
            return httpx.Response(302, headers={"Location": "http://10.0.0.1/admin"})
        if u == "https://public.example.com/ok.png":
            return httpx.Response(200, content=valid_png, headers={"Content-Type": "image/png"})
        return httpx.Response(200, content=valid_png, headers={"Content-Type": "image/png"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        ssrf_targets = [
            "http://127.0.0.1/cover.png",
            "http://169.254.169.254/latest/meta-data/",
            "http://localhost/cover.png",
            "http://10.1.2.3/a.png",
            "http://172.16.0.10/a.png",
            "http://192.168.1.5/a.png",
            "http://0.0.0.0/a.png",
            "http://[::1]/a.png",
            "http://[fc00::1]/a.png",
            "http://[fe80::1]/a.png",
        ]
        for target in ssrf_targets:
            assert await fetch_link_cover_photo(target, http_client=client) is None
            assert await enrich_link_metadata(target, http_client=client) is None

        # None of the blocked SSRF URLs should ever have been sent to transport!
        assert requested == []

        # Redirects from public host to private/loopback/metadata IPs MUST be blocked before following
        for redir in (
            "https://public.example.com/redir-loopback",
            "https://public.example.com/redir-metadata",
            "https://public.example.com/redir-private",
        ):
            assert await fetch_link_cover_photo(redir, http_client=client) is None
            assert await enrich_link_metadata(redir, http_client=client) is None

        assert not any("127.0.0.1" in u or "169.254.169.254" in u or "10.0.0.1" in u for u in requested)

        # Legitimate public URL still works with MockTransport
        ok = await fetch_link_cover_photo("https://public.example.com/ok.png", http_client=client)
        assert ok is not None and ok[1] == "cover.png" and ok[0] == valid_png


@pytest.mark.asyncio
async def test_formatting_streaming_max_bytes_abort_without_full_buffering() -> None:
    cover_stream = _CountingByteStream(b"\x89PNG\r\n\x1a\n" + (b"A" * 4088), total_chunks=200)
    html_head = b'<html><head><meta property="og:title" content="Big Page"></head><body>' + (b"B" * 4020)
    html_stream = _CountingByteStream(html_head, total_chunks=200)

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/huge.png":
            return httpx.Response(200, headers={"Content-Type": "image/png"}, stream=cover_stream)
        if req.url.path == "/huge.html":
            return httpx.Response(200, headers={"Content-Type": "text/html; charset=utf-8"}, stream=html_stream)
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        # Cover photo exceeds 8 KiB -> aborts immediately without draining 200 chunks
        res_cover = await fetch_link_cover_photo(
            "https://cdn.example.com/huge.png",
            http_client=client,
            max_bytes=8192,
        )
        assert res_cover is None
        assert cover_stream.yielded <= 3

        # Metadata fetch caps at 8 KiB -> extracts OG title & aborts stream early!
        res_meta = await enrich_link_metadata(
            "https://cdn.example.com/huge.html",
            http_client=client,
            max_bytes=8192,
        )
        assert res_meta is not None
        assert res_meta["title"] == "Big Page"
        assert html_stream.yielded <= 3


@pytest.mark.asyncio
async def test_fetch_link_cover_photo_converts_webp_to_jpeg() -> None:
    webp = _make_webp_bytes()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=webp, headers={"Content-Type": "image/webp"}))
    ) as client:
        got = await fetch_link_cover_photo("https://mmbiz.qpic.cn/cover.webp", http_client=client)
        assert got is not None
        raw_jpg, fname = got
        assert fname == "cover.jpg"
        assert raw_jpg.startswith(b"\xff\xd8\xff")


@pytest.mark.asyncio
async def test_social_fetcher_streams_without_buffering_non_body_requests(tmp_path: Path) -> None:
    stream_200 = _CountingByteStream(b"X" * 4096, total_chunks=100)

    def _handler(req: httpx.Request) -> httpx.Response:
        if str(req.url) == "https://b23.tv/NoBody":
            return httpx.Response(200, stream=stream_200)
        return httpx.Response(404)

    store = Store(tmp_path / "social_stream.db")
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(_handler), follow_redirects=False) as client:
            fetcher = SocialLinkFetcher(store, http_client=client)
            assert await fetcher.enrich_link("https://b23.tv/NoBody") is None
            # fetch_body=False must NOT drain body chunks!
            assert stream_200.yielded == 0
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 4. `history_web.py` — `_ext_avatar_urls` 512 Cap & Singleflight `_build_payload`
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_history_web_ext_avatar_cap_and_singleflight_media_load(tmp_path: Path) -> None:
    bot_token = "111222333:TEST_HISTORY_WEB_TOKEN"
    store = Store(tmp_path / "hist.db")
    store.owner = 424242

    # 1) Verify `fb:{sender_id}` insertions obey the 512-entry cap
    many_items = [
        {
            "sender": f"User {i}",
            "sender_id": f"wxid_user_{i:04d}",
            "avatar_url": f"https://cdn.example.com/av/{i}.jpg",
            "type": "text",
            "content": f"hello {i}",
            "time": "2026-01-01 10:00",
        }
        for i in range(600)
    ]
    hid_cap = store.history_id(
        "msg_hist_cap",
        "",
        source_json=json.dumps({"title": "Big Group", "items": many_items}, ensure_ascii=False),
    )

    # 2) Seed a second history with 10 inline images for singleflight concurrency test
    img_items = [
        {"sender": "Alice", "sender_id": "wxid_alice", "type": "image", "title": f"p{i}.jpg", "content": ""}
        for i in range(10)
    ]
    hid_sf = store.history_id(
        "msg_hist_1",
        "12345@chatroom",
        wx_server="srv_1",
        source_json=json.dumps({"title": "Photos", "items": img_items}, ensure_ascii=False),
    )

    sample_png = _make_png_bytes()
    get_msg_calls = 0
    group_member_calls = 0

    class _FakeWechat:
        async def status(self) -> dict[str, Any]:
            return {"self_wxid": "wxid_self", "self_nickname": "Me"}

        async def get_message_item(self, thread: str, *, msg_uid: str = "", svr_id: str = "") -> dict[str, Any]:
            nonlocal get_msg_calls
            get_msg_calls += 1
            await asyncio.sleep(0.05)  # Simulate slow RPC so all 10 requests overlap
            return {"chat_history": {"title": "Photos", "items": img_items}, "create_time": 1760000000}

        async def history_item_media(self, wx_msg: str, item_id: str, *, tier: str = "full") -> tuple[bytes, str]:
            return sample_png, "image/png"

    class _FakeCore:
        def __init__(self) -> None:
            self.store = store
            self.config = SimpleNamespace(tg_bot_token=bot_token, article_proxy="")
            self.wechat = _FakeWechat()
            self.moments = SimpleNamespace(self_wxid="wxid_self", self_nickname="Me")
            self._contacts: dict[str, Any] = {}
            self.link_http_client = None
            self.ffmpeg_bin = "ffmpeg"

        async def refresh_contacts_if_empty(self) -> None:
            return None

        async def get_group_members(self, thread: str) -> list[dict[str, Any]]:
            nonlocal group_member_calls
            group_member_calls += 1
            await asyncio.sleep(0.02)
            return [{"wxid": "wxid_alice", "nickname": "Alice", "avatar_url": "https://cdn.example.com/alice.jpg"}]

    core = _FakeCore()
    ctrl = HistoryWebController(core, public_url="https://hist.example.com")  # type: ignore[arg-type]

    try:
        # Check 512-entry cap on `_ext_avatar_urls` when serializing 600 unique `fb:*` senders
        rec_cap = store.get_history_record(hid_cap)
        assert rec_cap is not None
        t_cap = make_handoff_ticket(f"h:{hid_cap}", bot_token)
        await ctrl._build_payload(rec_cap, t_cap)
        assert len(ctrl._ext_avatar_urls) <= 512

        # Mount aiohttp app and fire 10 concurrent cold-cache `/history/{hid}/item/{i}/media` requests
        app = aiohttp.web.Application()
        ctrl.register_routes(app)
        runner = aiohttp.web.AppRunner(app)
        await runner.setup()
        site = aiohttp.web.TCPSite(runner, host="127.0.0.1", port=0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        base = f"http://127.0.0.1:{port}"
        ticket = make_handoff_ticket(f"h:{hid_sf}", bot_token)

        try:
            async with aiohttp.ClientSession() as http:
                async def _fetch(idx: int) -> tuple[int, bytes]:
                    async with http.get(
                        f"{base}/history/{hid_sf}/item/{idx}/media?variant=thumb&ticket={ticket}"
                    ) as resp:
                        return resp.status, await resp.read()

                results = await asyncio.gather(*(_fetch(i) for i in range(10)))
                assert all(status == 200 and body == sample_png for status, body in results)
                # Singleflight deduplication: 10 concurrent cold-cache requests trigger ONLY ONE build!
                assert get_msg_calls == 1
                assert group_member_calls == 1
        finally:
            await runner.cleanup()
    finally:
        await ctrl.close()
        store.close()


# ---------------------------------------------------------------------------
# 5. Moments Static Split, Pre-Gzipped ETag 304, Expiring `?sig=`, & Task Cleanup
# ---------------------------------------------------------------------------


def test_moments_sig_expiring_and_backward_compat() -> None:
    tok = "987654:SECRET_BOT_TOKEN"
    # Backward-compatible 2-arg legacy signature
    legacy = make_moments_sig("feed", tok)
    assert "." not in legacy
    assert verify_moments_sig(legacy, "feed", tok) is True
    assert verify_moments_sig(legacy, "feed", tok, allow_legacy=False) is False
    assert verify_moments_sig(legacy, "other", tok) is False

    # Expiring timestamped `<exp>.<hmac>` signature
    now_t = 1_760_000_000.0
    exp_sig = make_moments_sig("feed", tok, expires_in=3600, now=now_t)
    assert "." in exp_sig
    assert verify_moments_sig(exp_sig, "feed", tok, now=now_t + 100) is True
    assert verify_moments_sig(exp_sig, "feed", tok, now=now_t + 3600) is True
    assert verify_moments_sig(exp_sig, "feed", tok, now=now_t + 3601) is False
    # Tampering timestamp fails verification
    ts_part, mac_part = exp_sig.split(".", 1)
    tampered = f"{int(ts_part) + 1000}.{mac_part}"
    assert verify_moments_sig(tampered, "feed", tok, now=now_t + 100) is False


@pytest.mark.asyncio
async def test_moments_static_split_pre_gzipped_etag_304_and_inflight_cleanup(tmp_path: Path) -> None:
    # Backward-compat invariant for Dockerfile & test_moments.py
    standalone_html = load_moments_html_bytes()
    assert len(standalone_html) > 300_000

    # Lightweight shell bytes for live HTTP responses
    shell_bytes = load_moments_shell_bytes("")
    assert len(shell_bytes) < 30_000
    assert b"/moments/static/moments.css?v=" in shell_bytes
    assert b"/moments/static/moments.js?v=" in shell_bytes

    css_asset = get_moments_static_asset("moments.css")
    js_asset = get_moments_static_asset("moments.js")
    assert css_asset is not None and js_asset is not None
    assert gzip.decompress(css_asset.gz) == css_asset.raw
    assert gzip.decompress(js_asset.gz) == js_asset.raw

    bot_token = "555666:TEST_MOMENTS_STATIC_TOKEN"
    store = Store(tmp_path / "m_static.db")
    store.owner = 10001
    cfg = BridgeConfig(
        tg_api_id=1,
        tg_api_hash="hash",
        tg_bot_token=bot_token,
        data_dir=tmp_path,
        wechatd_token="tok",
        web_app_url="https://moments.example.com",
        web_app_listen="127.0.0.1:0",
    )

    class _DummyWechat:
        async def moment_media(self, pid: str, idx: int, *, variant: str = "full") -> tuple[bytes, str]:
            await asyncio.sleep(0.05)
            raise RuntimeError("boom after client disconnect")

    class _DummyBot:
        async def get_me(self) -> Any:
            return SimpleNamespace(id=1, username="test_bot")

    class _DummyUser:
        def is_connected(self) -> bool:
            return True

    core = BridgeCore(cfg, store, _DummyWechat(), _DummyBot(), _DummyUser())  # type: ignore[arg-type]
    assert core.reader is not None and core.reader.moments is not None
    await core.reader.start()
    base = f"http://127.0.0.1:{core.reader.bound_port}"

    try:
        # Generated fallback browser URL uses expiring 24h timestamped `?sig=<ts>.<hmac>`
        signed_url = core.reader.moments.moments_link(signed=True)
        assert signed_url is not None and "?sig=" in signed_url
        sig_val = signed_url.split("?sig=", 1)[1]
        assert "." in sig_val
        exp_ts = int(sig_val.split(".", 1)[0])
        assert abs((exp_ts - int(time.time())) - MOMENTS_SIG_TTL) < 15
        assert verify_moments_sig(sig_val, "feed", bot_token) is True

        async with aiohttp.ClientSession(auto_decompress=False) as http:
            # 1) Live `/moments/feed` serves ~22 KB shell (NOT 395 KB inline bundle) with updated CSP
            async with http.get(f"{base}/moments/feed?sig={sig_val}") as resp:
                assert resp.status == 200
                body = await resp.read()
                assert len(body) < 30_000
                csp = resp.headers.get("Content-Security-Policy", "")
                assert "style-src 'self' 'unsafe-inline'" in csp
                assert b"__NONCE__" not in body
                assert b"__CFG__" not in body
                assert b"__CSS_HASH__" not in body
                assert b"__JS_HASH__" not in body

            # 2) `/moments/static/moments.css` and `moments.js`: pre-gzipped, immutable Cache-Control, ETag 304
            for name, asset, expected_ct in (
                ("moments.css", css_asset, "text/css"),
                ("moments.js", js_asset, "application/javascript"),
            ):
                async with http.get(
                    f"{base}/moments/static/{name}?v={asset.hash_hex}",
                    headers={"Accept-Encoding": "gzip"},
                ) as s_resp:
                    assert s_resp.status == 200
                    assert s_resp.headers.get("Content-Encoding") == "gzip"
                    assert s_resp.headers.get("Cache-Control") == "public, max-age=31536000, immutable"
                    assert s_resp.headers.get("ETag") == asset.etag
                    assert expected_ct in (s_resp.headers.get("Content-Type") or "")
                    gz_body = await s_resp.read()
                    assert gz_body == asset.gz
                    assert gzip.decompress(gz_body) == asset.raw

                # Conditional GET returns 304 Not Modified
                async with http.get(
                    f"{base}/moments/static/{name}?v={asset.hash_hex}",
                    headers={"If-None-Match": asset.etag, "Accept-Encoding": "gzip"},
                ) as r304:
                    assert r304.status == 304
                    assert await r304.read() == b""

            # Unknown static asset -> 404
            async with http.get(f"{base}/moments/static/nope.txt") as r404:
                assert r404.status == 404

        # 3) `_moments_media_inflight` retrieves exceptions cleanly on client disconnect (no unretrieved task warning)
        loop = asyncio.get_running_loop()
        unhandled: list[dict[str, Any]] = []
        orig_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda _lp, ctx: unhandled.append(ctx))
        try:
            caller_task = asyncio.create_task(core.reader.moments._fetch_moment_media_buffered("1234567890", 0, "full"))
            await asyncio.sleep(0.01)
            caller_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await caller_task
            await asyncio.sleep(0.08)
            assert not core.reader.moments._moments_media_inflight
            assert unhandled == []
        finally:
            loop.set_exception_handler(orig_handler)

        # 4) Verify `tg_bridge.moments` re-exports key symbols cleanly
        assert moments_mod.load_moments_html_bytes is load_moments_html_bytes
        assert moments_mod.load_moments_shell_bytes is load_moments_shell_bytes
        assert moments_mod.make_moments_sig is make_moments_sig
        assert moments_mod.verify_moments_sig is verify_moments_sig
    finally:
        await core.reader.stop()
        store.close()


@pytest.mark.asyncio
async def test_media_async_wrappers_keep_run_subprocess_patchable() -> None:
    # Verify `_run_subprocess` remains patchable and `tg_voice_to_wav_segments` offloads WAV slicing
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 8000)  # 0.5s -> padded to 1.2s
    sample_wav = buf.getvalue()

    with patch("tg_bridge.media._run_subprocess", new=AsyncMock(return_value=sample_wav)):
        segs = await media_mod.tg_voice_to_wav_segments(b"OggS_fake")
        assert len(segs) == 1
        assert segs[0][1] == pytest.approx(1.2, abs=0.02)
