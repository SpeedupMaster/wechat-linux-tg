"""Tests for the ported `wechat-telegram-bridge` Official Account, Xiaohongshu, Bilibili, and Douyin pipeline."""
from __future__ import annotations

import asyncio
import io
import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from PIL import Image

from tests.test_tg_bridge import FakeBot, FakeUser, _make_config
from tg_bridge.client import WeChatdClient
from tg_bridge.core import BridgeCore
from tg_bridge.store import Store

NOTE_ID = "66112233445566778899aabb"
NOTE_URL = f"https://www.xiaohongshu.com/explore/{NOTE_ID}?xsec_token=TOK=&xsec_source=app_share"
SHARE_URL = "http://xhslink.com/o/AbC123xyz"
DOUYIN_VID = "7350001112223334445"
DOUYIN_SHARE = "https://v.douyin.com/DemoVid0001/"
BILI_SHARE = "https://b23.tv/AbCdEfGh"


def _make_png(w: int = 96, h: int = 96, color: tuple[int, int, int] = (220, 40, 70)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


def _xhs_html(note: dict[str, Any] | None, *, desktop: bool = False) -> str:
    if note is None:
        state: dict[str, Any] = {"noteData": {"data": {}}}
    elif desktop:
        state = {"note": {"noteDetailMap": {NOTE_ID: {"note": note}}}}
    else:
        state = {"noteData": {"data": {"noteData": note}}}
    raw = json.dumps(state, ensure_ascii=False).replace('"__UNDEF__"', "undefined")
    return f"<html><head><script>window.__INITIAL_STATE__={raw}</script></head><body></body></html>"


VIDEO_NOTE: dict[str, Any] = {
    "noteId": NOTE_ID,
    "type": "video",
    "title": "",
    "time": 1795099128000,
    "desc": "周末公园散步记录#城市漫步[话题]# #周末日常[话题]# 好看[笑哭R]\n第二行 <b>",
    "user": {"nickName": "示例博主"},
    "imageList": [
        {
            "fileId": "1040g008cover",
            "width": 1920,
            "height": 1080,
            "url": "http://sns-webpic-qc.xhscdn.com/202611212045/sig/1040g008cover!h5_1080jpg",
        }
    ],
    "video": {
        "image": {"thumbnailFileid": "frame/110/0/sprite.webp"},
        "media": {
            "stream": {
                "h264": [
                    {
                        "width": 1280,
                        "height": 720,
                        "masterUrl": "http://sns-video-v2.xhscdn.com/stream/v.mp4?sign=abc&t=1",
                        "backupUrls": [
                            "http://sns-bak-v1.xhscdn.com/stream/v.mp4",
                            "http://evil.example/stream/v.mp4",
                        ],
                    }
                ],
                "h265": [
                    {
                        "masterUrl": "http://sns-video-v2.xhscdn.com/stream/v265.mp4?sign=x",
                        "backupUrls": ["http://sns-bak-v1.xhscdn.com/stream/v.mp4"],
                    }
                ],
            }
        },
    },
    "interactInfo": {"likedCount": "99", "collectedCount": "31", "commentCount": "0"},
    "ipLocation": "__UNDEF__",
}

IMAGE_NOTE: dict[str, Any] = {
    "noteId": NOTE_ID,
    "type": "normal",
    "title": "周末探店",
    "time": "0",
    "desc": "人均50",
    "user": {"nickname": "小王"},
    "imageList": [
        {"fileId": "1040g00a", "width": 1080, "height": 1440},
        {"traceId": "spectrum/1040g00b", "width": "800", "height": "600"},
        {"fileId": "../../etc/passwd"},
    ],
}


def test_xhs_parse_note_media_v2_and_caption_formatting() -> None:
    """Ported `tg_bridge.xhs` parses mobile/desktop/overseas `mediaV2` notes and `format_xhs_caption` formats clean quotes."""
    from tg_bridge import article as articles
    from tg_bridge import xhs
    from tg_bridge.formatting import format_xhs_caption

    art_v = xhs.parse_note(_xhs_html(VIDEO_NOTE), NOTE_URL)
    assert art_v.title == "周末公园散步记录 好看"
    assert art_v.account == "示例博主"
    assert art_v.media_kind == "video"
    assert art_v.has_explicit_title is False
    assert art_v.video_size == (1280, 720)
    assert art_v.video_urls == (
        "https://sns-bak-v1.xhscdn.com/stream/v.mp4",
        "https://sns-video-v2.xhscdn.com/stream/v.mp4?sign=abc&t=1",
        "https://sns-video-v2.xhscdn.com/stream/v265.mp4?sign=x",
    )
    assert "evil" not in art_v.content

    # Overseas mediaV2 + consumer.originVideoKey fallback
    media_v2 = {
        "video": {"width": 1920},
        "stream": {
            "h264": [
                {
                    "width": 1920,
                    "height": 1080,
                    "master_url": "http://sns-video-v2.xhscdn.com/stream/b.mp4?sign=z",
                    "backup_urls": ["http://sns-bak-v6.xhscdn.com/stream/b.mp4", "http://evil.example/b.mp4"],
                }
            ]
        },
    }
    note_v2 = {
        **VIDEO_NOTE,
        "video": {
            "media": {"stream": {"h264": []}},
            "mediaV2": json.dumps(media_v2),
            "consumer": {"originVideoKey": "pre_post/1040g000demo0001"},
        },
    }
    art_v2 = xhs.parse_note(_xhs_html(note_v2), NOTE_URL)
    assert art_v2.video_urls[-1] == "https://sns-video-bd.xhscdn.com/pre_post/1040g000demo0001"

    # Nonce single-pass safety in reader_page & redirect_page
    nonce = "CSP_SECRET_NONCE_42"
    page = articles.render_page(
        articles.Article(url=NOTE_URL, title="T __NONCE__ __BODY__", account="A", content="<p>ok</p>"),
        nonce=nonce,
    )
    assert page.count(nonce) == 1
    assert "wx-lightbox" in page
    assert "lbThumbs" in page
    assert "lbZoom" in page
    assert "wx-gallery" in page

    cap_15 = format_xhs_caption(
        account="小王",
        title="周末探店",
        has_explicit_title=True,
        description="人均50",
        orig_url=NOTE_URL,
        is_album=True,
        sent_images=10,
        total_images=15,
    )
    assert "📕 <b>小红书 · 小王</b>" in cap_15
    assert "共 15 张，剩余 5 张请点" in cap_15

    mini_url = "https://t.me/wxbridge_test_bot/wxreader?startapp=r_abc123"
    cap_15_mini = format_xhs_caption(
        account="小王",
        title="周末探店",
        has_explicit_title=True,
        description="人均50",
        orig_url=NOTE_URL,
        reader_url=mini_url,
        is_album=True,
        sent_images=10,
        total_images=15,
    )
    assert "共 15 张，剩余 5 张请点" in cap_15_mini
    assert f'<a href="{mini_url}">查看全部</a>' in cap_15_mini
    assert '">原链接</a>' in cap_15_mini

    cap_8_mini = format_xhs_caption(
        account="小王",
        title="周末探店",
        has_explicit_title=True,
        description="人均50",
        orig_url=NOTE_URL,
        reader_url=mini_url,
        is_album=True,
        sent_images=8,
        total_images=8,
    )
    assert "查看全部" not in cap_8_mini
    assert mini_url not in cap_8_mini
    assert "🔗 原链接" in cap_8_mini


@pytest.mark.asyncio
async def test_xhs_direct_downloads_circuit_breaker_and_spool_cleanup() -> None:
    """`xhs.download_images` fast-fails after 2 consecutive connect timeouts and `xhs.download_video`
    spools >2 MiB streams to disk with guaranteed cleanup on close/cancellation.
    """
    from tg_bridge import xhs

    img1 = _make_png(32, 32, (10, 20, 30))
    big_mp4 = b"\x00\x00\x00\x18ftypmp42" + (b"V" * (2 * 1024 * 1024 + 256))

    seen_timeout_paths: list[str] = []

    async def timeout_handler(req: httpx.Request) -> httpx.Response:
        seen_timeout_paths.append(req.url.path)
        await asyncio.sleep(0.01)
        raise httpx.ConnectTimeout("")

    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout_handler)) as client:
        imgs = await xhs.download_images(
            [f"https://sns-na-i2.xhscdn.com/img{i}" for i in range(1, 7)],
            limit=10,
            concurrency=4,
            client=client,
        )
    assert imgs == []
    assert len(seen_timeout_paths) <= 4

    def media_handler(req: httpx.Request) -> httpx.Response:
        assert "referer" not in {k.lower() for k in req.headers}
        if req.url.path == "/spool.mp4":
            return httpx.Response(200, content=big_mp4, headers={"content-type": "video/mp4"})
        if req.url.path == "/img1":
            return httpx.Response(200, content=img1, headers={"content-type": "image/png"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(media_handler)) as client:
        spooled = await xhs.download_video(
            ["https://evil.example/a.mp4", "https://sns-bak-v1.xhscdn.com/spool.mp4"],
            max_bytes=5 * 1024 * 1024,
            client=client,
        )
        assert spooled is not None
        assert spooled.path is not None
        spool_path = Path(spooled.path)
        assert spool_path.is_file() and spooled.size == len(big_mp4)
        spooled.close()
        assert not spool_path.parent.exists()


@pytest.mark.asyncio
async def test_reader_top_level_douyin_bilibili_players_oa_https_handoff_and_back_navigation(tmp_path: Path) -> None:
    """`ReaderServer` serves top-level `window.location.replace` `player.html` (no `<iframe>`, `frame-src 'none'`)
    for Douyin & Bilibili, upgrades `http://mp.weixin.qq.com` to `https://` in `redirect.html`, preserves OA
    `#rd` fragments, skips `t.me` native links, and separates same-origin `back=1` XHS vs cross-origin Mini App sheet URLs.
    """
    from tg_bridge import article as articles
    from tg_bridge import xhs
    from tg_bridge.reader import ReaderServer
    from tg_bridge.social import SocialLinkFetcher

    store = Store(tmp_path / "reader_wtb.db")
    social = SocialLinkFetcher(store)
    reader = ReaderServer(
        store,
        social,
        listen="127.0.0.1:0",
        public_url="https://reader.example.com",
        web_app_name="wxapp",
    )

    # 1) Official Account keeps exact URL (including http + #rd) and t.me links bypass Mini App
    oa_http = "http://mp.weixin.qq.com/s?__biz=MzA1&mid=2247&idx=1&sn=abc#rd"
    oa_btn = reader.build_article_url(oa_http, bot_username="mybot")
    assert oa_btn is not None
    m_oa = re.search(r"r_([A-Za-z0-9]{16})", oa_btn)
    assert m_oa is not None
    oa_aid = m_oa.group(1)
    assert store.article_url(oa_aid) == oa_http
    assert reader.build_article_url("https://t.me/telegram/123", bot_username="mybot") is None

    # 2) `reader_page_url(..., back=True)` returns `/read/{aid}?back=1` for XHS, and `t.me/...` sheet link for OA/Douyin/Bilibili
    xhs_back = reader.reader_page_url(NOTE_URL, back=True, bot_username="mybot")
    assert xhs_back.startswith("/read/") and xhs_back.endswith("?back=1")
    oa_back = reader.reader_page_url(oa_http, back=True, bot_username="mybot")
    assert oa_back.startswith("https://t.me/mybot/wxapp?startapp=r_")
    dy_back = reader.reader_page_url(f"https://www.douyin.com/video/{DOUYIN_VID}", back=True, bot_username="mybot")
    assert dy_back.startswith("https://t.me/mybot/wxapp?startapp=r_")

    dy_aid = store.article_id(f"https://www.douyin.com/video/{DOUYIN_VID}")
    bili_aid = store.article_id("https://www.bilibili.com/video/BV1xx411c7mD?p=2")
    dy_note_aid = store.article_id(DOUYIN_SHARE)
    xhs_aid = store.article_id(articles.normalize_url(NOTE_URL))
    xhs_art = xhs.parse_note(_xhs_html(VIDEO_NOTE), NOTE_URL)
    store.save_cached_article(
        articles.normalize_url(NOTE_URL),
        {
            "url": xhs_art.url,
            "title": xhs_art.title,
            "account": xhs_art.account,
            "author": xhs_art.author,
            "published": xhs_art.published,
            "cover": xhs_art.cover,
            "description": xhs_art.description,
            "content": xhs_art.content,
        },
    )

    await reader.start()
    base = f"http://127.0.0.1:{reader.bound_port}"
    try:
        async with httpx.AsyncClient(follow_redirects=False) as cli:
            # Douyin & Bilibili: top-level black-chrome handoff (`window.location.replace`, NO `<iframe>`, `frame-src 'none'`)
            r_dy = await cli.get(f"{base}/read/{dy_aid}")
            assert r_dy.status_code == 200
            assert "<iframe" not in r_dy.text
            assert "window.location.replace(target)" in r_dy.text
            assert f"https://open.douyin.com/player/video?vid={DOUYIN_VID}" in r_dy.text
            assert "frame-src 'none';" in r_dy.headers.get("Content-Security-Policy", "")

            r_bili = await cli.get(f"{base}/read/{bili_aid}")
            assert r_bili.status_code == 200
            assert "<iframe" not in r_bili.text
            assert "https://player.bilibili.com/player.html?bvid=BV1xx411c7mD&amp;p=2" in r_bili.text
            assert "frame-src 'none';" in r_bili.headers.get("Content-Security-Policy", "")

            # Douyin 图文 note (`douyin_not_video`, `fallback_original=True`) -> opens original URL in place via redirect.html
            with patch.object(
                articles,
                "fetch_article",
                side_effect=articles.ArticleError("not video", code="douyin_not_video", fallback_original=True),
            ):
                r_dynote = await cli.get(f"{base}/read/{dy_note_aid}")
            assert r_dynote.status_code == 200
            assert "window.location.replace(target)" in r_dynote.text
            assert json.dumps(DOUYIN_SHARE) in r_dynote.text

            # Official Account `http://mp.weixin.qq.com/...#rd` -> redirect.html with JS http->https upgrade
            r_oa = await cli.get(f"{base}/read/{oa_aid}")
            assert r_oa.status_code == 200
            assert "http:\\/\\/mp\\.weixin\\.qq\\.com\\/" in r_oa.text
            assert "#rd" in r_oa.text

            # Xiaohongshu reader.html with video + CSP media-src + BackButton support
            r_xhs = await cli.get(f"{base}/read/{xhs_aid}?back=1")
            assert r_xhs.status_code == 200
            assert "<video controls playsinline" in r_xhs.text
            assert "https://sns-bak-v1.xhscdn.com/stream/v.mp4" in r_xhs.text
            assert "media-src https:;" in r_xhs.headers.get("Content-Security-Policy", "")
            assert "wxMiniAppBackStack" in r_xhs.text
    finally:
        await reader.stop()
        await social.close()
        store.close()


@pytest.mark.asyncio
async def test_bridge_direct_xhs_video_single_photo_15_photo_album_and_card_fallback(tmp_path: Path) -> None:
    """`BridgeCore` extracts Xiaohongshu video notes, single-photo text shares, and 15-photo notes (capped at
    10-photo album + remaining 5 hint) directly into Telegram chat, falling back to `link_card.png` when blocked.
    """
    from tg_bridge import article as articles
    from tg_bridge import xhs

    mp4 = b"\x00\x00\x00\x18ftypmp42XHS_VIDEO_PAYLOAD"
    cov_png = _make_png(320, 180, (255, 36, 66))
    pic_pngs = [_make_png(120, 120, ((i * 23) % 255, 80, 160)) for i in range(15)]

    store = Store(tmp_path / "xhs_direct_bridge.db")
    store.owner = 42
    store.link("wxid_alice", -1009980, "Alice")

    cfg = _make_config(tmp_path)
    cfg.render_image_cards = True
    bot = FakeBot()
    wechat = WeChatdClient(
        base_url="http://wechatd",
        token="t",
        transport=httpx.MockTransport(lambda _req: httpx.Response(404)),
    )
    core = BridgeCore(cfg, store, wechat, bot, FakeUser())

    try:
        # 1) Video note -> native streaming MP4 video + clean XHS caption + 🔗 原链接 button
        vid_art = xhs.parse_note(_xhs_html(VIDEO_NOTE), NOTE_URL)
        with (
            patch.object(articles, "fetch_article", new=AsyncMock(return_value=vid_art)),
            patch.object(
                xhs,
                "download_video",
                new=AsyncMock(return_value=xhs.XhsMedia(mp4, "video/mp4", "xhs-video.mp4")),
            ),
            patch.object(
                xhs,
                "download_image",
                new=AsyncMock(return_value=xhs.XhsMedia(cov_png, "image/png", "cov.png")),
            ),
        ):
            await core.handle_event(
                {
                    "id": 1,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "m_xhs_vid",
                        "thread_id": "wxid_alice",
                        "svr_id": "998001",
                        "msg_type": "link",
                        "link": {"title": "视频", "description": "摘要", "url": NOTE_URL},
                    },
                }
            )
        sent_vid = bot.sent_files[-1]
        assert sent_vid["file"].name == "xhs-video.mp4"
        assert sent_vid["file"].getvalue() == mp4
        assert sent_vid.get("supports_streaming") is True
        assert "📕 <b>小红书 · 示例博主</b>" in (sent_vid.get("caption") or "")
        assert "❤️" not in (sent_vid.get("caption") or "")
        assert sent_vid["buttons"][0][0].text == "🔗 原链接"

        # 2) Single-photo copy-link plain-text share -> native photo + clean caption + 🔗 原链接 button
        one_note = {**IMAGE_NOTE, "imageList": [{"fileId": "1040g00one", "width": 1080, "height": 1440}]}
        one_art = xhs.parse_note(_xhs_html(one_note), SHARE_URL)
        with (
            patch.object(articles, "fetch_article", new=AsyncMock(return_value=one_art)),
            patch.object(
                xhs,
                "download_images",
                new=AsyncMock(return_value=[xhs.XhsMedia(pic_pngs[0], "image/png", "xhs-1.png")]),
            ),
        ):
            await core.handle_event(
                {
                    "id": 2,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "m_xhs_one",
                        "thread_id": "wxid_alice",
                        "svr_id": "998002",
                        "msg_type": "text",
                        "text": f"87 小王发布了一篇小红书笔记，快来看吧！ 😆 abcd1234 😆 {SHARE_URL}，复制本条信息，打开小红书查看！",
                    },
                }
            )
        sent_one = bot.sent_files[-1]
        assert sent_one["file"].name == "xhs-1.png"
        assert "📕 <b>小红书 · 小王</b>" in (sent_one.get("caption") or "")
        assert sent_one["buttons"][0][0].text == "🔗 原链接"

        # 3) 15-photo note -> downloads first 10 photos, sends 10-photo album + remaining 5 hint
        many_url = "https://www.xiaohongshu.com/explore/66112233445566778899aacc?xsec_token=T"
        many_note = {
            **IMAGE_NOTE,
            "noteId": "66112233445566778899aacc",
            "imageList": [{"fileId": f"1040g00img{i:02d}", "width": 1080, "height": 1440} for i in range(15)],
        }
        many_art = xhs.parse_note(_xhs_html(many_note), many_url)

        async def fake_dl_imgs(urls: Any, *, limit: int = 10, **_kw: Any) -> list[Any]:
            assert len(urls) == 15 and limit == 10
            return [xhs.XhsMedia(pic_pngs[i], "image/png", f"xhs-{i + 1}.png") for i in range(limit)]

        with (
            patch.object(articles, "fetch_article", new=AsyncMock(return_value=many_art)),
            patch.object(xhs, "download_images", side_effect=fake_dl_imgs),
        ):
            await core.handle_event(
                {
                    "id": 3,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "m_xhs_15",
                        "thread_id": "wxid_alice",
                        "svr_id": "998003",
                        "msg_type": "link",
                        "link": {"title": "周末探店", "description": "人均50", "url": many_url},
                    },
                }
            )
        sent_alb = bot.sent_files[-1]
        assert isinstance(sent_alb["file"], list) and len(sent_alb["file"]) == 10
        assert "共 15 张，剩余 5 张请点" in (sent_alb.get("caption") or "")

        # 4) Blocked XHS note -> seamlessly falls back to `link_card.png`
        blocked_url = "https://www.xiaohongshu.com/explore/66112233445566778899aadd?xsec_token=T"
        with patch.object(
            articles,
            "fetch_article",
            side_effect=articles.ArticleError("blocked", code="xhs_blocked", fallback_original=True),
        ):
            await core.handle_event(
                {
                    "id": 4,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "m_xhs_blk",
                        "thread_id": "wxid_alice",
                        "svr_id": "998004",
                        "msg_type": "link",
                        "link": {"title": "被拦截笔记", "description": "摘要", "url": blocked_url},
                    },
                }
            )
        sent_blk = bot.sent_files[-1]
        assert sent_blk["file"].name == "link_card.png"
        assert sent_blk["buttons"][0][0].text == "📕 打开小红书"
    finally:
        await core.stop()
        await wechat.close()
        store.close()


@pytest.mark.asyncio
async def test_bridge_direct_xhs_omits_mini_app_button_when_reader_enabled(tmp_path: Path) -> None:
    """With Mini App reader enabled:
    - Direct XHS media delivery shows only `🔗 原链接` (no Mini App button).
    - Fallback link card when note page succeeded & is cached (e.g. oversize video) keeps Mini App + `🔗 原链接`.
    - Fallback link card when note page itself failed/blocked shows only `🔗 原链接`.
    """
    from tg_bridge import article as articles
    from tg_bridge import xhs

    mp4 = b"\x00\x00\x00\x18ftypmp42XHS_VIDEO_PAYLOAD"
    pic_png = _make_png(120, 120, (255, 36, 66))

    store = Store(tmp_path / "xhs_direct_miniapp.db")
    store.owner = 42
    store.link("wxid_alice", -1009981, "Alice")

    cfg = _make_config(tmp_path)
    cfg.render_image_cards = True
    cfg.web_app_url = "https://reader.example.com"
    cfg.web_app_name = "wxreader"
    bot = FakeBot()
    wechat = WeChatdClient(
        base_url="http://wechatd",
        token="t",
        transport=httpx.MockTransport(lambda _req: httpx.Response(404)),
    )
    core = BridgeCore(cfg, store, wechat, bot, FakeUser())

    def _btn_text_and_url(btn: Any) -> tuple[str, str]:
        txt = str(getattr(btn, "text", "") or getattr(getattr(btn, "button", None), "text", "") or "")
        url = str(
            getattr(btn, "url", None)
            or getattr(getattr(btn, "button", None), "url", None)
            or getattr(getattr(btn, "type", None), "url", "")
            or ""
        )
        return txt, url

    try:
        # 1) Direct XHS video -> only `🔗 原链接` button pointing to original URL
        vid_art = xhs.parse_note(_xhs_html(VIDEO_NOTE), NOTE_URL)
        with (
            patch.object(articles, "fetch_article", new=AsyncMock(return_value=vid_art)),
            patch.object(
                xhs,
                "download_video",
                new=AsyncMock(return_value=xhs.XhsMedia(mp4, "video/mp4", "xhs-video.mp4")),
            ),
            patch.object(xhs, "download_image", new=AsyncMock(return_value=None)),
        ):
            await core.handle_event(
                {
                    "id": 11,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "m_xhs_ma_vid",
                        "thread_id": "wxid_alice",
                        "svr_id": "998101",
                        "msg_type": "link",
                        "link": {"title": "视频", "description": "摘要", "url": NOTE_URL},
                    },
                }
            )
        sent_vid = bot.sent_files[-1]
        assert sent_vid["file"].name == "xhs-video.mp4"
        assert len(sent_vid["buttons"]) == 1
        assert len(sent_vid["buttons"][0]) == 1
        assert _btn_text_and_url(sent_vid["buttons"][0][0]) == ("🔗 原链接", NOTE_URL)

        # 2) Direct XHS single photo -> only `🔗 原链接` button pointing to original URL
        one_note = {**IMAGE_NOTE, "imageList": [{"fileId": "1040g00one", "width": 1080, "height": 1440}]}
        one_art = xhs.parse_note(_xhs_html(one_note), SHARE_URL)
        with (
            patch.object(articles, "fetch_article", new=AsyncMock(return_value=one_art)),
            patch.object(
                xhs,
                "download_images",
                new=AsyncMock(return_value=[xhs.XhsMedia(pic_png, "image/png", "xhs-1.png")]),
            ),
        ):
            await core.handle_event(
                {
                    "id": 12,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "m_xhs_ma_one",
                        "thread_id": "wxid_alice",
                        "svr_id": "998102",
                        "msg_type": "text",
                        "text": f"87 小王发布了一篇小红书笔记，快来看吧！ 😆 abcd1234 😆 {SHARE_URL}，复制本条信息，打开小红书查看！",
                    },
                }
            )
        sent_one = bot.sent_files[-1]
        assert sent_one["file"].name == "xhs-1.png"
        assert len(sent_one["buttons"]) == 1
        assert len(sent_one["buttons"][0]) == 1
        assert _btn_text_and_url(sent_one["buttons"][0][0]) == ("🔗 原链接", SHARE_URL)

        # 3) Fallback link card when page succeeded & cached, but video download failed/oversize -> keeps Mini App + original link
        oversize_url = "https://www.xiaohongshu.com/explore/66112233445566778899aaef?xsec_token=T"
        oversize_note = {**VIDEO_NOTE, "noteId": "66112233445566778899aaef"}
        oversize_art = xhs.parse_note(_xhs_html(oversize_note), oversize_url)
        with (
            patch.object(articles, "fetch_article", new=AsyncMock(return_value=oversize_art)),
            patch.object(xhs, "download_video", new=AsyncMock(return_value=None)),
        ):
            await core.handle_event(
                {
                    "id": 13,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "m_xhs_ma_oversize",
                        "thread_id": "wxid_alice",
                        "svr_id": "998103",
                        "msg_type": "link",
                        "link": {"title": "超大视频笔记", "description": "摘要", "url": oversize_url},
                    },
                }
            )
        sent_ovr = bot.sent_files[-1]
        assert sent_ovr["file"].name == "link_card.png"
        assert len(sent_ovr["buttons"]) == 1
        assert len(sent_ovr["buttons"][0]) == 2
        b0_txt, b0_url = _btn_text_and_url(sent_ovr["buttons"][0][0])
        b1_txt, b1_url = _btn_text_and_url(sent_ovr["buttons"][0][1])
        assert (b0_txt, b1_txt) == ("📕 打开小红书", "🔗 原链接")
        assert b0_url.startswith("https://t.me/wxbridge_test_bot/wxreader?startapp=r_")
        assert b1_url == oversize_url

        # 4) Fallback link card when page fetch itself failed/blocked -> only `🔗 原链接` (no Mini App button)
        blocked_url = "https://www.xiaohongshu.com/explore/66112233445566778899aaee?xsec_token=T"
        with (
            patch.object(
                articles,
                "fetch_article",
                side_effect=articles.ArticleError("blocked", code="xhs_blocked", fallback_original=True),
            ),
            patch.object(core.social, "enrich_link", new=AsyncMock(return_value=None)),
        ):
            await core.handle_event(
                {
                    "id": 14,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "m_xhs_ma_blk",
                        "thread_id": "wxid_alice",
                        "svr_id": "998104",
                        "msg_type": "link",
                        "link": {"title": "被拦截笔记", "description": "摘要", "url": blocked_url},
                    },
                }
            )
        sent_blk = bot.sent_files[-1]
        assert sent_blk["file"].name == "link_card.png"
        assert len(sent_blk["buttons"]) == 1
        assert len(sent_blk["buttons"][0]) == 1
        assert _btn_text_and_url(sent_blk["buttons"][0][0]) == ("🔗 原链接", blocked_url)

        # 5) 3-photo XHS album with reader enabled -> caption has only `🔗 原链接`, NO Mini App link
        three_url = "https://www.xiaohongshu.com/explore/66112233445566778899aaf0?xsec_token=T"
        three_note = {
            **IMAGE_NOTE,
            "noteId": "66112233445566778899aaf0",
            "imageList": [{"fileId": f"1040g00three{i:02d}", "width": 1080, "height": 1440} for i in range(3)],
        }
        three_art = xhs.parse_note(_xhs_html(three_note), three_url)
        with (
            patch.object(articles, "fetch_article", new=AsyncMock(return_value=three_art)),
            patch.object(
                xhs,
                "download_images",
                new=AsyncMock(return_value=[xhs.XhsMedia(pic_png, "image/png", f"xhs-{i + 1}.png") for i in range(3)]),
            ),
        ):
            await core.handle_event(
                {
                    "id": 15,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "m_xhs_ma_3img",
                        "thread_id": "wxid_alice",
                        "svr_id": "998105",
                        "msg_type": "link",
                        "link": {"title": "三图笔记", "description": "摘要", "url": three_url},
                    },
                }
            )
        sent_three = bot.sent_files[-1]
        assert isinstance(sent_three["file"], list) and len(sent_three["file"]) == 3
        cap_three = sent_three.get("caption") or ""
        assert "🔗 原链接" in cap_three
        assert "t.me/wxbridge_test_bot/wxreader" not in cap_three
        assert "查看全部" not in cap_three

        # 6) 15-photo XHS album with reader enabled -> 10-photo album + caption with Mini App `查看全部` & `原链接`
        fifteen_url = "https://www.xiaohongshu.com/explore/66112233445566778899aaf1?xsec_token=T"
        fifteen_note = {
            **IMAGE_NOTE,
            "noteId": "66112233445566778899aaf1",
            "imageList": [{"fileId": f"1040g00fifteen{i:02d}", "width": 1080, "height": 1440} for i in range(15)],
        }
        fifteen_art = xhs.parse_note(_xhs_html(fifteen_note), fifteen_url)
        with (
            patch.object(articles, "fetch_article", new=AsyncMock(return_value=fifteen_art)),
            patch.object(
                xhs,
                "download_images",
                new=AsyncMock(return_value=[xhs.XhsMedia(pic_png, "image/png", f"xhs-{i + 1}.png") for i in range(10)]),
            ),
        ):
            await core.handle_event(
                {
                    "id": 16,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "m_xhs_ma_15img",
                        "thread_id": "wxid_alice",
                        "svr_id": "998106",
                        "msg_type": "link",
                        "link": {"title": "十五图笔记", "description": "摘要", "url": fifteen_url},
                    },
                }
            )
        sent_fifteen = bot.sent_files[-1]
        assert isinstance(sent_fifteen["file"], list) and len(sent_fifteen["file"]) == 10
        cap_fifteen = sent_fifteen.get("caption") or ""
        assert "共 15 张，剩余 5 张请点" in cap_fifteen
        assert "https://t.me/wxbridge_test_bot/wxreader?startapp=r_" in cap_fifteen
        assert ">查看全部</a>" in cap_fifteen
        assert ">原链接</a>" in cap_fifteen
    finally:
        await core.stop()
        await wechat.close()
        store.close()


@pytest.mark.asyncio
async def test_article_fetcher_curl_cffi_session_reuse_and_concurrency_cap() -> None:
    """`ArticleFetcher` reuses one `curl_cffi` `safari_ios` session across concurrent fetches and enforces `max_concurrency`."""
    from tg_bridge import article as articles

    active = 0
    peak = 0
    created_kwargs: dict[str, Any] = {}
    seen_sessions: list[tuple[Any, bool]] = []

    class FakeCurlSession:
        def __init__(self, **kw: Any) -> None:
            created_kwargs.update(kw)
            self.closed = False

        async def close(self) -> None:
            self.closed = True

    async def fake_fetch(url: str, session: Any, *, uses_curl: bool) -> Any:
        nonlocal active, peak
        seen_sessions.append((session, uses_curl))
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.02)
        active -= 1
        return articles.Article(url=url, title="笔记")

    with (
        patch.object(articles, "_CurlAsyncSession", FakeCurlSession),
        patch.object(articles, "_fetch_with_session", side_effect=fake_fetch),
    ):
        fetcher = articles.ArticleFetcher(max_concurrency=1)
        try:
            with articles.use_fetcher(fetcher):
                a1, a2 = await asyncio.gather(
                    articles.fetch_article(NOTE_URL),
                    articles.fetch_article(NOTE_URL + "2"),
                )
            assert (a1.title, a2.title) == ("笔记", "笔记")
            assert peak == 1
            assert seen_sessions[0][0] is seen_sessions[1][0]
            assert seen_sessions[0][1] is True
            assert created_kwargs.get("impersonate") == articles.IMPERSONATE_BROWSER
            assert created_kwargs.get("allow_redirects") is False
        finally:
            await fetcher.close()


def _make_webp(w: int = 48, h: int = 48, color: tuple[int, int, int] = (30, 140, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="WEBP")
    return buf.getvalue()


def test_xhs_parse_note_extracts_safe_fallback_urls_and_ipc_roundtrip() -> None:
    """`xhs.parse_note` preserves `xhscdn.com` `urlDefault`/`url`/`infoList`/`urlPre` fallbacks (dropping foreign hosts)
    and `article_to_dict`/`article_from_dict` preserves them across worker IPC.
    """
    from tg_bridge import article as articles
    from tg_bridge import xhs

    note = {
        "noteId": NOTE_ID,
        "type": "normal",
        "title": "实况测试",
        "time": 1795099128000,
        "desc": "正文",
        "user": {"nickName": "测试号"},
        "imageList": [
            {
                "fileId": "1040g00831live01",
                "width": 1080,
                "height": 1440,
                "urlDefault": "http://sns-webpic-qc.xhscdn.com/20270101/sig1/1040g00831live01!nd_dft_wlteh_jpg_3",
                "urlPre": "http://sns-webpic-qc.xhscdn.com/20270101/sig1/1040g00831live01!nd_prv_wlteh_jpg_3",
                "infoList": [
                    {"imageScene": "WB_PRV", "url": "http://sns-webpic-qc.xhscdn.com/20270101/sig1/prv.jpg"},
                    {"imageScene": "WB_DFT", "url": "http://sns-webpic-qc.xhscdn.com/20270101/sig1/dft.jpg"},
                    {"imageScene": "WB_DFT", "url": "https://evil.example/steal.jpg"},
                ],
            },
            {
                "url": "http://sns-webpic-qc.xhscdn.com/20270101/sig2/only_raw_url!h5_1080jpg",
                "width": 1080,
                "height": 1440,
            },
        ],
    }
    art = xhs.parse_note(_xhs_html(note), NOTE_URL)
    assert art.media_kind == "images"
    assert art.image_urls == (
        "https://sns-na-i2.xhscdn.com/1040g00831live01?imageView2/2/w/1080/format/jpg",
        "https://sns-webpic-qc.xhscdn.com/20270101/sig2/only_raw_url!h5_1080jpg",
    )
    assert len(art.image_fallbacks) == 2
    assert "https://sns-webpic-qc.xhscdn.com/20270101/sig1/1040g00831live01!nd_dft_wlteh_jpg_3" in art.image_fallbacks[0]
    assert "https://sns-webpic-qc.xhscdn.com/20270101/sig1/dft.jpg" in art.image_fallbacks[0]
    assert all("evil.example" not in u for group in art.image_fallbacks for u in group)

    rt = articles.article_from_dict(articles.article_to_dict(art))
    assert rt.image_fallbacks == art.image_fallbacks

    # Video cover also preserves safe fallback URLs from imageList[0]
    vid_art = xhs.parse_note(_xhs_html(VIDEO_NOTE), NOTE_URL)
    assert "https://sns-webpic-qc.xhscdn.com/202611212045/sig/1040g008cover!h5_1080jpg" in vid_art.cover_fallbacks
    assert articles.article_from_dict(articles.article_to_dict(vid_art)).cover_fallbacks == vid_art.cover_fallbacks


@pytest.mark.asyncio
async def test_xhs_download_images_multi_host_failover_probe_first_and_webp_normalization() -> None:
    """When `sns-na-i2.xhscdn.com` hits `ConnectTimeout`, `download_images` probes once, marks the dead host,
    and switches all images to a working mirror or `urlDefault` fallback, normalizing WebP to JPEG for Telegram.
    """
    from tg_bridge import xhs

    png_bytes = _make_png(48, 48, (220, 40, 70))
    webp_bytes = _make_webp(48, 48, (30, 140, 220))

    # 1) sns-na-i2 times out -> probe-first marks sns-na-i2 dead after 1 timeout and switches all 4 images to sns-img-qc
    na_hits = 0
    qc_paths: list[str] = []

    async def mirror_handler(req: httpx.Request) -> httpx.Response:
        nonlocal na_hits
        host = (req.url.host or "").lower()
        if host == "sns-na-i2.xhscdn.com":
            na_hits += 1
            raise httpx.ConnectTimeout("connect timed out")
        if host == "sns-img-qc.xhscdn.com":
            qc_paths.append(req.url.path)
            return httpx.Response(200, content=png_bytes, headers={"content-type": "image/png"})
        return httpx.Response(404)

    urls = [
        f"https://sns-na-i2.xhscdn.com/1040g00img{i}?imageView2/2/w/1080/format/jpg"
        for i in range(1, 5)
    ]
    async with httpx.AsyncClient(transport=httpx.MockTransport(mirror_handler)) as client:
        imgs = await xhs.download_images(urls, limit=10, concurrency=4, client=client)

    assert len(imgs) == 4
    assert [m.filename for m in imgs] == ["xhs-1.png", "xhs-2.png", "xhs-3.png", "xhs-4.png"]
    assert na_hits == 1
    assert set(qc_paths) == {"/1040g00img1", "/1040g00img2", "/1040g00img3", "/1040g00img4"}

    # 2) All mirror hosts fail (ConnectTimeout or 404), explicit urlDefault fallback on sns-webpic-qc returns WebP -> normalized to JPEG
    async def webpic_handler(req: httpx.Request) -> httpx.Response:
        host = (req.url.host or "").lower()
        if host == "sns-na-i2.xhscdn.com":
            raise httpx.ConnectTimeout("connect timed out")
        if host == "sns-webpic-qc.xhscdn.com":
            return httpx.Response(200, content=webp_bytes, headers={"content-type": "image/webp"})
        return httpx.Response(404)

    fallbacks = [("https://sns-webpic-qc.xhscdn.com/20270101/sig/1040g00img1!nd_dft_wlteh_webp_3",)]
    async with httpx.AsyncClient(transport=httpx.MockTransport(webpic_handler)) as client:
        imgs2 = await xhs.download_images(
            [urls[0]],
            fallbacks=fallbacks,
            limit=10,
            concurrency=4,
            client=client,
        )
    assert len(imgs2) == 1
    assert imgs2[0].mime == "image/jpeg"
    assert imgs2[0].filename == "xhs-1.jpg"
    assert imgs2[0].data.startswith(b"\xff\xd8\xff")

    # 3) Single-image `download_image` (video cover) also fails over to working mirror / fallback
    async with httpx.AsyncClient(transport=httpx.MockTransport(mirror_handler)) as client:
        cov = await xhs.download_image(urls[0], client=client)
    assert cov is not None
    assert cov.mime == "image/png"


@pytest.mark.asyncio
async def test_xhs_non_http_cdnthumburl_falls_back_to_cached_cover_and_reuses_xhs_client(tmp_path: Path) -> None:
    """1) `parse_appmsg_message` does not put non-HTTP WeChat `<cdnthumburl>` hex IDs into `link['thumb_url']`.
    2) `_deliver_link` ignores non-HTTP `thumb_url` and fetches cached XHS cover for fallback cards.
    3) `BridgeCore._get_xhs_http_client()` reuses one persistent client across notes and closes on `stop()`.
    """
    from tg_bridge import article as articles
    from tg_bridge import xhs
    from wechat_box.parser.appmsg import parse_appmsg_message

    xml_non_http = (
        "<msg><appmsg><title>live实况疯狂心动</title>"
        "<des>@薇拉旅拍摄影 的笔记 124人分享</des><type>5</type>"
        f"<url>{NOTE_URL}</url>"
        "<thumburl></thumburl>"
        "<appattach><cdnthumburl>3057020100044b30490201000204deadbeef</cdnthumburl></appattach>"
        "<appinfo><appname>小红书</appname></appinfo>"
        "</appmsg></msg>"
    )
    ev = parse_appmsg_message(
        body=xml_non_http,
        encoded_sub_type=5,
        thread_id="wxid_alice",
        is_group=False,
        local_id=1,
        svr_id="1001",
        create_time=1798815284,
        is_sender=False,
        sender_id="wxid_alice",
        sender_name="Alice",
        mentions=[],
        media_hints={},
    )
    assert ev["data"]["link"]["thumb_url"] == ""

    xml_http = xml_non_http.replace(
        "3057020100044b30490201000204deadbeef",
        "https://mmbiz.qpic.cn/valid_http_thumb.jpg",
    )
    ev_http = parse_appmsg_message(
        body=xml_http,
        encoded_sub_type=5,
        thread_id="wxid_alice",
        is_group=False,
        local_id=2,
        svr_id="1002",
        create_time=1798815285,
        is_sender=False,
        sender_id="wxid_alice",
        sender_name="Alice",
        mentions=[],
        media_hints={},
    )
    assert ev_http["data"]["link"]["thumb_url"] == "https://mmbiz.qpic.cn/valid_http_thumb.jpg"

    # Bridge fallback card ignores non-HTTP thumb_url and uses cached XHS cover (failing over from dead sns-na-i2)
    cov_png = _make_png(140, 140, (255, 60, 90))
    cover_reqs: list[str] = []

    async def xhs_http_handler(req: httpx.Request) -> httpx.Response:
        cover_reqs.append(str(req.url))
        if (req.url.host or "").lower() == "sns-na-i2.xhscdn.com":
            raise httpx.ConnectTimeout("connect timed out")
        if (req.url.host or "").lower() in ("sns-img-qc.xhscdn.com", "sns-webpic-qc.xhscdn.com"):
            return httpx.Response(200, content=cov_png, headers={"content-type": "image/png"})
        return httpx.Response(404)

    store = Store(tmp_path / "xhs_fallback_thumb.db")
    store.owner = 42
    store.link("wxid_alice", -1009982, "Alice")
    cfg = _make_config(tmp_path)
    cfg.render_image_cards = True
    bot = FakeBot()
    wechat = WeChatdClient(
        base_url="http://wechatd",
        token="t",
        transport=httpx.MockTransport(lambda _req: httpx.Response(404)),
    )
    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(xhs_http_handler))
    core = BridgeCore(cfg, store, wechat, bot, FakeUser(), link_http_client=mock_http)

    # Also verify persistent default XHS client reuse & cleanup on a core without injected link_http_client
    core_default = BridgeCore(cfg, store, wechat, FakeBot(), FakeUser())
    c1 = core_default._get_xhs_http_client()
    c2 = core_default._get_xhs_http_client()
    assert c1 is c2
    await core_default.stop()
    assert c1.is_closed

    try:
        oversize_url = "https://www.xiaohongshu.com/explore/66112233445566778899aaf9?xsec_token=T"
        oversize_note = {**VIDEO_NOTE, "noteId": "66112233445566778899aaf9"}
        oversize_art = xhs.parse_note(_xhs_html(oversize_note), oversize_url)
        captured_thumb: list[bytes | None] = []
        orig_render = __import__("tg_bridge.cards", fromlist=["render_link_card"]).render_link_card

        def spy_render_link_card(*args: Any, **kwargs: Any) -> bytes | None:
            captured_thumb.append(kwargs.get("thumbnail_bytes"))
            return orig_render(*args, **kwargs)

        with (
            patch.object(articles, "fetch_article", new=AsyncMock(return_value=oversize_art)),
            patch.object(xhs, "download_video", new=AsyncMock(return_value=None)),
            patch("tg_bridge.inbound.handlers.render_link_card", side_effect=spy_render_link_card),
        ):
            await core.handle_event(
                {
                    "id": 21,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "m_xhs_non_http_thumb",
                        "thread_id": "wxid_alice",
                        "svr_id": "998201",
                        "msg_type": "link",
                        "link": {
                            "title": "live实况疯狂心动",
                            "description": "@薇拉旅拍摄影 的笔记 124人分享",
                            "url": oversize_url,
                            "thumb_url": "3057020100044b30490201000204deadbeef",
                        },
                    },
                }
            )
        assert captured_thumb and captured_thumb[-1] is not None
        assert len(captured_thumb[-1]) > 0
        assert any("xhscdn.com" in u for u in cover_reqs)
    finally:
        await mock_http.aclose()
        await core.stop()
        await wechat.close()
        store.close()
