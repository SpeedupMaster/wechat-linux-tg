"""Tests for contact HTTP avatar_url fallback, WXGF transcode, and group mosaic avatar synthesis."""

from __future__ import annotations

import asyncio
import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image


def _make_solid_png(rgb: tuple[int, int, int], size: tuple[int, int] = (64, 64)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, rgb).save(buf, format="PNG")
    return buf.getvalue()


def _make_solid_rgba_png(rgba: tuple[int, int, int, int], size: tuple[int, int] = (64, 64)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, rgba).save(buf, format="PNG")
    return buf.getvalue()


def _make_solid_jpeg(rgb: tuple[int, int, int], size: tuple[int, int] = (128, 128)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, rgb).save(buf, format="JPEG", quality=95)
    return buf.getvalue()


def _color_close(px: tuple[int, int, int], target: tuple[int, int, int], tol: int = 30) -> bool:
    return all(abs(int(a) - int(b)) <= tol for a, b in zip(px, target, strict=True))


def test_render_group_mosaic_avatar_layouts_1_to_9_and_edge_cases() -> None:
    from tg_bridge.media import render_group_mosaic_avatar

    # Empty or all-corrupt inputs return None
    assert render_group_mosaic_avatar([]) is None
    assert render_group_mosaic_avatar([b"not-an-image", b""]) is None

    palette = [
        (220, 30, 30),   # 0: red
        (30, 190, 50),   # 1: green
        (30, 80, 220),   # 2: blue
        (235, 200, 20),  # 3: yellow
        (180, 40, 200),  # 4: purple
        (30, 200, 210),  # 5: cyan
        (240, 120, 30),  # 6: orange
        (120, 70, 40),   # 7: brown
        (40, 40, 40),    # 8: dark gray
    ]
    tiles = [_make_solid_png(c) for c in palette]

    # Verify all counts 1..9 produce valid 256x256 RGB JPEGs with WeChat light gray frame
    for n in range(1, 10):
        raw = render_group_mosaic_avatar(tiles[:n], size=256)
        assert raw is not None and raw.startswith(b"\xff\xd8\xff")
        with Image.open(io.BytesIO(raw)) as img:
            assert img.format == "JPEG"
            assert img.size == (256, 256)
            assert img.mode == "RGB"
            # Corner pixel must be light gray WeChat canvas (#DDDEE0)
            assert _color_close(img.getpixel((1, 1)), (221, 222, 224), tol=15)

    # 4 tiles -> 2x2 quadrants match red / green / blue / yellow
    raw4 = render_group_mosaic_avatar(tiles[:4], size=256)
    assert raw4 is not None
    with Image.open(io.BytesIO(raw4)) as img4:
        assert _color_close(img4.getpixel((64, 64)), palette[0])
        assert _color_close(img4.getpixel((192, 64)), palette[1])
        assert _color_close(img4.getpixel((64, 192)), palette[2])
        assert _color_close(img4.getpixel((192, 192)), palette[3])

    # 5 tiles -> 2 rows vertically centered: top row 2 centered (red, green), bottom row 3 (blue, yellow, purple)
    raw5 = render_group_mosaic_avatar(tiles[:5], size=256)
    assert raw5 is not None
    with Image.open(io.BytesIO(raw5)) as img5:
        # Top margin above the 2 centered rows should be canvas gray
        assert _color_close(img5.getpixel((128, 12)), (221, 222, 224), tol=15)
        # Top row 2 centered tiles around y=87, x=87 and x=169
        assert _color_close(img5.getpixel((87, 87)), palette[0])
        assert _color_close(img5.getpixel((169, 87)), palette[1])
        # Bottom row 3 tiles around y=169, x=46, 128, 210
        assert _color_close(img5.getpixel((46, 169)), palette[2])
        assert _color_close(img5.getpixel((128, 169)), palette[3])
        assert _color_close(img5.getpixel((210, 169)), palette[4])

    # 9 tiles + extra beyond 9 (12 inputs) -> caps at first 9 in 3x3 grid
    raw12 = render_group_mosaic_avatar(tiles + tiles[:3], size=256)
    assert raw12 is not None
    with Image.open(io.BytesIO(raw12)) as img9:
        centers = [46, 128, 210]
        for r in range(3):
            for c in range(3):
                assert _color_close(img9.getpixel((centers[c], centers[r])), palette[r * 3 + c])

    # Corrupt entries mixed with RGBA transparent image are skipped cleanly
    rgba_tile = _make_solid_rgba_png((20, 180, 60, 255))
    raw_mixed = render_group_mosaic_avatar([b"corrupt", rgba_tile, b""], size=128)
    assert raw_mixed is not None
    with Image.open(io.BytesIO(raw_mixed)) as img_m:
        assert img_m.size == (128, 128)
        assert _color_close(img_m.getpixel((64, 64)), (20, 180, 60))


async def test_contacts_and_directory_avatar_http_fallback_wxgf_and_group_mosaic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aiohttp import web

    from tg_bridge.webapp.auth import make_stable_handoff_ticket
    from tg_bridge.webapp.contacts_ctrl import ContactsWebController
    from tg_bridge.webapp.directory_ctrl import DirectoryWebController

    bot_token = "123456:TEST_TOKEN"
    red_jpg = _make_solid_jpeg((220, 30, 30))
    green_png = _make_solid_png((30, 190, 50))
    blue_jpg = _make_solid_jpeg((30, 80, 220))
    yellow_png = _make_solid_png((235, 200, 20))
    cached_grp_png = _make_solid_png((150, 50, 210))
    wxgf_decoded_png = _make_solid_png((15, 180, 195))

    http_calls: list[str] = []
    group_member_calls: list[str] = []

    class _StubWechat:
        def __init__(self) -> None:
            self.local_avatars: dict[str, bytes] = {
                "wxid_local": green_png,
                "wxid_wxgf": b"wxgfFAKEPAYLOAD",
                "654321@chatroom": cached_grp_png,
                "wxid_m1": green_png,
                "wxid_m2": yellow_png,
            }

        async def avatar(self, wx_id: str) -> bytes | None:
            return self.local_avatars.get(wx_id)

        async def group_members(self, room_id: str) -> dict[str, Any]:
            group_member_calls.append(room_id)
            if room_id == "123456@chatroom":
                await asyncio.sleep(0.02)
                return {
                    "room_id": room_id,
                    "title": "爸爸妈妈",
                    "members": [
                        {"wxid": "wxid_m1", "nickname": "M1", "avatar_url": ""},
                        {"wxid": "wxid_m2", "nickname": "M2", "avatar_url": ""},
                        {"wxid": "wxid_m3", "nickname": "M3", "avatar_url": "https://wx.qlogo.cn/mmhead/m3/0"},
                        {"wxid": "wxid_m4", "nickname": "M4", "avatar_url": "https://wx.qlogo.cn/mmhead/m4/0"},
                        {"wxid": "wxid_m5_none", "nickname": "M5", "avatar_url": ""},
                    ],
                }
            if room_id == "999999@chatroom":
                return {
                    "room_id": room_id,
                    "title": "Empty Group",
                    "members": [{"wxid": "wxid_m5_none", "nickname": "M5", "avatar_url": ""}],
                }
            return {"room_id": room_id, "title": room_id, "members": []}

    async def _fake_stream_public_http(url: str, **_kw: Any) -> tuple[bytes, str, str, str] | None:
        http_calls.append(url)
        if url == "https://wx.qlogo.cn/mmhead/http_only/0":
            return red_jpg, "image/jpeg", "", url
        if url == "https://wx.qlogo.cn/mmhead/html_err/0":
            return b"<html><body>404 Not Found</body></html>", "text/html", "utf-8", url
        if url == "https://wx.qlogo.cn/mmhead/m3/0":
            return red_jpg, "image/jpeg", "", url
        if url == "https://wx.qlogo.cn/mmhead/m4/0":
            return blue_jpg, "image/jpeg", "", url
        return None

    def _fake_transcode_wxgf(data: bytes, **_kw: Any) -> tuple[bytes, str] | None:
        if data.startswith(b"wxgf"):
            return wxgf_decoded_png, "image/png"
        return None

    monkeypatch.setattr("tg_bridge.webapp.contacts_ctrl.stream_public_http", _fake_stream_public_http, raising=False)
    monkeypatch.setattr("tg_bridge.webapp.contacts_ctrl.transcode_wxgf_to_png_or_gif", _fake_transcode_wxgf, raising=False)

    wechat = _StubWechat()
    contacts_map: dict[str, dict[str, Any]] = {
        "wxid_local": {"wxid": "wxid_local", "nickname": "Local", "avatar_url": "https://wx.qlogo.cn/mmhead/unused/0"},
        "wxid_http_only": {"wxid": "wxid_http_only", "nickname": "HttpOnly", "avatar_url": "https://wx.qlogo.cn/mmhead/http_only/0"},
        "wxid_html_err": {"wxid": "wxid_html_err", "nickname": "HtmlErr", "avatar_url": "https://wx.qlogo.cn/mmhead/html_err/0"},
        "wxid_wxgf": {"wxid": "wxid_wxgf", "nickname": "Wxgf", "avatar_url": ""},
        "123456@chatroom": {"wxid": "123456@chatroom", "nickname": "爸爸妈妈", "is_group": True, "avatar_url": ""},
        "654321@chatroom": {"wxid": "654321@chatroom", "nickname": "CachedGrp", "is_group": True, "avatar_url": ""},
        "999999@chatroom": {"wxid": "999999@chatroom", "nickname": "EmptyGrp", "is_group": True, "avatar_url": ""},
    }

    core_stub = SimpleNamespace(
        wechat=wechat,
        _contacts=contacts_map,
        ffmpeg_bin="ffmpeg",
        config=SimpleNamespace(tg_bot_token=bot_token, skip_threads=set()),
        store=SimpleNamespace(owner=42, get=lambda _k: "", chat_for_thread=lambda _w: None, topic_for_thread=lambda _w: None),
        _get_http_client=lambda: None,
    )

    contacts_ctrl = ContactsWebController(core_stub, public_url="https://example.test")
    dir_ctrl = DirectoryWebController(core_stub, contacts_ctrl, public_url="https://example.test")

    app = web.Application()
    contacts_ctrl.register_routes(app)
    dir_ctrl.register_routes(app)

    dir_ticket = make_stable_handoff_ticket("d:main", bot_token, "")
    for uid in contacts_map:
        dir_ctrl._allow_avatar_uid(uid)

    async with TestClient(TestServer(app)) as cli:
        # 1. Local head_image.db avatar returns directly without making external HTTP calls
        r_local = await cli.get(f"/directory/main/avatar/wxid_local?ticket={dir_ticket}")
        assert r_local.status == 200
        assert await r_local.read() == green_png
        assert http_calls == []

        # 2. Contact missing from head_image.db falls back to contact.db avatar_url via HTTP
        r_http = await cli.get(f"/directory/main/avatar/wxid_http_only?ticket={dir_ticket}")
        assert r_http.status == 200
        assert r_http.headers["Content-Type"].startswith("image/jpeg")
        assert await r_http.read() == red_jpg
        assert http_calls == ["https://wx.qlogo.cn/mmhead/http_only/0"]

        # 3. HTML error body from a dead avatar_url must be rejected as 404 (not served as image/jpeg)
        r_html = await cli.get(f"/directory/main/avatar/wxid_html_err?ticket={dir_ticket}")
        assert r_html.status == 404

        # 4. WXGF payload from head_image.db is transcoded to browser-compatible PNG
        r_wxgf = await cli.get(f"/directory/main/avatar/wxid_wxgf?ticket={dir_ticket}")
        assert r_wxgf.status == 200
        assert r_wxgf.headers["Content-Type"].startswith("image/png")
        assert await r_wxgf.read() == wxgf_decoded_png

        # 5. Cached group avatar in head_image.db wins without querying group_members
        r_cgrp = await cli.get(f"/directory/main/avatar/654321@chatroom?ticket={dir_ticket}")
        assert r_cgrp.status == 200
        assert await r_cgrp.read() == cached_grp_png
        assert "654321@chatroom" not in group_member_calls

        # 6. Uncached group synthesizes 2x2 mosaic from its 4 members with avatars (2 local + 2 HTTP),
        #    and concurrent requests deduplicate via singleflight
        r_g1, r_g2 = await asyncio.gather(
            cli.get(f"/directory/main/avatar/123456@chatroom?ticket={dir_ticket}"),
            cli.get(f"/directory/main/avatar/123456@chatroom?ticket={dir_ticket}"),
        )
        assert r_g1.status == 200
        assert r_g2.status == 200
        mosaic_bytes = await r_g1.read()
        assert await r_g2.read() == mosaic_bytes
        assert group_member_calls.count("123456@chatroom") == 1
        with Image.open(io.BytesIO(mosaic_bytes)) as m_img:
            assert m_img.format == "JPEG"
            assert m_img.size == (256, 256)
            # 4 valid members: m1(green), m2(yellow), m3(red), m4(blue)
            assert _color_close(m_img.getpixel((64, 64)), (30, 190, 50))
            assert _color_close(m_img.getpixel((192, 64)), (235, 200, 20))
            assert _color_close(m_img.getpixel((64, 192)), (220, 30, 30))
            assert _color_close(m_img.getpixel((192, 192)), (30, 80, 220))

        # 7. Group with zero resolvable member avatars returns 404
        r_empty = await cli.get(f"/directory/main/avatar/999999@chatroom?ticket={dir_ticket}")
        assert r_empty.status == 404


async def test_sync_chat_avatar_synthesizes_group_mosaic_when_head_image_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tg_bridge.client import WeChatdClient
    from tg_bridge.core import BridgeConfig, BridgeCore
    from tg_bridge.store import Store

    m1_png = _make_solid_png((220, 40, 40), (132, 132))
    m2_jpg = _make_solid_jpeg((40, 180, 70), (132, 132))

    def _wx_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/contacts":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "contacts": [
                        {
                            "wxid": "555555@chatroom",
                            "alias": "",
                            "nickname": "D212-德仓换标",
                            "remark": "",
                            "is_group": True,
                            "is_official_account": False,
                            "avatar_url": "",
                        },
                        {
                            "wxid": "wxid_m1",
                            "alias": "",
                            "nickname": "M1",
                            "remark": "",
                            "is_group": False,
                            "is_official_account": False,
                            "avatar_url": "",
                        },
                        {
                            "wxid": "wxid_m2",
                            "alias": "",
                            "nickname": "M2",
                            "remark": "",
                            "is_group": False,
                            "is_official_account": False,
                            "avatar_url": "https://wx.qlogo.cn/mmhead/m2/0",
                        },
                    ],
                },
            )
        if req.url.path == "/v1/groups/555555@chatroom/members":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "room_id": "555555@chatroom",
                    "title": "D212-德仓换标",
                    "members": [
                        {"wxid": "wxid_m1", "nickname": "M1", "avatar_url": ""},
                        {"wxid": "wxid_m2", "nickname": "M2", "avatar_url": "https://wx.qlogo.cn/mmhead/m2/0"},
                    ],
                },
            )
        if req.url.path == "/v1/avatars/wxid_m1":
            return httpx.Response(200, content=m1_png, headers={"Content-Type": "image/png"})
        return httpx.Response(404)

    async def _fake_stream_public_http(url: str, **_kw: Any) -> tuple[bytes, str, str, str] | None:
        if url == "https://wx.qlogo.cn/mmhead/m2/0":
            return m2_jpg, "image/jpeg", "", url
        return None

    monkeypatch.setattr("tg_bridge.routing.stream_public_http", _fake_stream_public_http, raising=False)

    uploaded_photos: list[tuple[int, bytes]] = []

    class _AvatarBotStub:
        async def get_me(self) -> Any:
            return SimpleNamespace(id=999999, username="test_bot")

        async def send_message(self, _cid: int, _text: str, **_kw: Any) -> Any:
            return SimpleNamespace(id=1)

        async def set_chat_photo(self, chat_id: int, jpeg_bytes: bytes) -> None:
            uploaded_photos.append((chat_id, jpeg_bytes))

    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:tok",
        bridge_mode="groups",
        wechatd_url="http://wechatd",
        wechatd_token="tok",
        data_dir=tmp_path,
    )
    store = Store(cfg.resolved_db_path)
    store.owner = 42
    store.link("555555@chatroom", -400555, "D212-德仓换标")

    wechat = WeChatdClient(base_url="http://wechatd", token="tok", transport=httpx.MockTransport(_wx_handler))
    core = BridgeCore(cfg, store, wechat, _AvatarBotStub(), None)
    try:
        ok, reason = await core._sync_chat_avatar_with_reason(-400555, "555555@chatroom", force=True)
        assert ok is True
        assert reason == "updated"
        assert len(uploaded_photos) == 1
        assert uploaded_photos[0][0] == -400555
        with Image.open(io.BytesIO(uploaded_photos[0][1])) as img:
            assert img.format == "JPEG"
            assert img.size == (512, 512)
            # 2 tiles centered vertically: left=red, right=green
            assert _color_close(img.getpixel((135, 256)), (220, 40, 40))
            assert _color_close(img.getpixel((377, 256)), (40, 180, 70))
    finally:
        await core.stop()
        await wechat.close()
        store.close()
