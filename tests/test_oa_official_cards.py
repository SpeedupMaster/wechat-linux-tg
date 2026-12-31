"""Tests for Official Account WeChat-style multi-article card & wtb-consistent single-article card delivery."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
from PIL import Image

from tests.test_tg_bridge import FakeBot, FakeUser, _make_config
from tg_bridge.cards import CARD_WIDTH, clear_caches, render_oa_multi_card
from tg_bridge.client import WeChatdClient
from tg_bridge.core import BridgeCore
from tg_bridge.formatting import format_oa_single_push_caption
from tg_bridge.store import Store
from wechat_box.parser import parse_wcdb_message


def _solid_png(size: tuple[int, int], color: tuple[int, int, int]) -> bytes:
    im = Image.new("RGB", size, color=color)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _btn_text_and_url(btn: Any) -> tuple[str, str]:
    txt = str(getattr(btn, "text", "") or getattr(getattr(btn, "button", None), "text", "") or "")
    url = str(
        getattr(btn, "url", None)
        or getattr(getattr(btn, "button", None), "url", None)
        or getattr(getattr(btn, "type", None), "url", "")
        or ""
    )
    return txt, url


def test_parse_oa_articles_preserves_235_and_1_1_cover_crops() -> None:
    multi = parse_wcdb_message(
        {
            "local_id": 501,
            "server_id": "9501",
            "local_type": (5 << 32) | 49,
            "create_time": 1735620000,
            "is_sender": 0,
            "message_content": (
                "<msg><appmsg><type>5</type>"
                "<title>2027广州跨年元旦烟花秀时间表→</title>"
                "<url>http://mp.weixin.qq.com/s?__biz=MzA1&amp;mid=1&amp;idx=1#rd</url>"
                "<thumburl>http://mmbiz.qpic.cn/appmsg_thumb.jpg</thumburl>"
                "<mmreader><publisher><nickname>广州本地宝</nickname></publisher>"
                "<category count=\"2\">"
                "<item>"
                "<title>2027广州跨年元旦烟花秀时间表→</title>"
                "<url>http://mp.weixin.qq.com/s?__biz=MzA1&amp;mid=1&amp;idx=1#rd</url>"
                "<cover>http://mmbiz.qpic.cn/item1_default.jpg</cover>"
                "<cover_235_1>http://mmbiz.qpic.cn/item1_235.jpg</cover_235_1>"
                "<cover_1_1>http://mmbiz.qpic.cn/item1_1_1.jpg</cover_1_1>"
                "<digest>太酷炫了！</digest>"
                "</item>"
                "<item>"
                "<title>广州1月过生日可以薅羊毛的10个地方！</title>"
                "<url>http://mp.weixin.qq.com/s?__biz=MzA1&amp;mid=1&amp;idx=2#rd</url>"
                "<cover>http://mmbiz.qpic.cn/item2_default.jpg</cover>"
                "<cover_1_1>http://mmbiz.qpic.cn/item2_1_1.jpg</cover_1_1>"
                "<digest>生日福利汇总</digest>"
                "</item>"
                "</category></mmreader></appmsg></msg>"
            ),
        },
        "gh_gzbdb",
    )["data"]
    arts = multi["link"]["articles"]
    assert len(arts) == 2
    assert arts[0]["cover_235_1"] == "http://mmbiz.qpic.cn/item1_235.jpg"
    assert arts[0]["cover_1_1"] == "http://mmbiz.qpic.cn/item1_1_1.jpg"
    assert arts[1]["cover_1_1"] == "http://mmbiz.qpic.cn/item2_1_1.jpg"

    single = parse_wcdb_message(
        {
            "local_id": 502,
            "server_id": "9502",
            "local_type": (5 << 32) | 49,
            "create_time": 1735620010,
            "is_sender": 0,
            "message_content": (
                "<msg><appmsg><type>5</type>"
                "<title>单篇深度长文</title>"
                "<url>https://mp.weixin.qq.com/s/single_post</url>"
                "<thumburl>https://mmbiz.qpic.cn/single_235.jpg</thumburl>"
                "<mmreader><publisher><nickname>内核观察</nickname></publisher>"
                "<category count=\"1\">"
                "<item>"
                "<title>单篇深度长文</title>"
                "<url>https://mp.weixin.qq.com/s/single_post</url>"
                "<cover_235_1>https://mmbiz.qpic.cn/single_235.jpg</cover_235_1>"
                "<cover_1_1>https://mmbiz.qpic.cn/single_1_1.jpg</cover_1_1>"
                "<digest>单篇摘要</digest>"
                "</item>"
                "</category></mmreader></appmsg></msg>"
            ),
        },
        "gh_kernel",
    )["data"]
    assert "articles" not in single["link"]
    assert single["link"]["thumb_url"] == "https://mmbiz.qpic.cn/single_235.jpg"
    assert single["link"]["cover_235_url"] == "https://mmbiz.qpic.cn/single_235.jpg"
    assert single["link"]["thumb_1_1_url"] == "https://mmbiz.qpic.cn/single_1_1.jpg"


def test_format_oa_single_push_caption_bold_title_and_plain_description() -> None:
    cap = format_oa_single_push_caption(
        "2027广州跨年元旦烟花秀时间表→",
        "太酷炫了！附各区烟花预约入口、最佳观赏机位与地铁延时运营汇总。",
    )
    assert cap == (
        "<b>2027广州跨年元旦烟花秀时间表→</b>\n"
        "太酷炫了！附各区烟花预约入口、最佳观赏机位与地铁延时运营汇总。"
    )
    assert "<blockquote>" not in cap
    assert "📰" not in cap
    assert "<a " not in cap

    only_title = format_oa_single_push_caption("仅标题单图文推送", "")
    assert only_title == "<b>仅标题单图文推送</b>"

    dup_desc = format_oa_single_push_caption("相同标题", "相同标题")
    assert dup_desc == "<b>相同标题</b>"


def test_render_oa_multi_card_layout_scrim_thumbnails_and_font_fallback() -> None:
    hero_bright = _solid_png((900, 383), (240, 220, 120))
    sub2_red = _solid_png((200, 200), (220, 40, 50))
    sub3_blue = _solid_png((200, 200), (30, 110, 230))

    assert render_oa_multi_card(articles=[{"title": "只有一篇"}]) is None

    png = render_oa_multi_card(
        articles=[
            {"title": "2027广州跨年元旦烟花秀时间表→", "cover_bytes": hero_bright},
            {"title": "广州1月过生日可以薅羊毛的10个地方！", "cover_bytes": sub2_red},
            {
                "title": "2027元旦假期广州出行指南（地铁延时+高速不免费+自驾易堵路段）",
                "cover_bytes": sub3_blue,
            },
            {"title": "非广州户籍职工离职后，住房公积金账户还有余额怎么办？", "cover_bytes": None},
        ],
        source_name="广州本地宝",
    )
    assert png is not None and png.startswith(b"\x89PNG\r\n\x1a\n")

    with Image.open(io.BytesIO(png)) as im:
        assert im.width == CARD_WIDTH
        # Hero (340px) + 3 secondary rows (~152px each)
        assert 760 <= im.height <= 860
        # Top of hero keeps bright cover color; bottom of hero is darkened by gradient scrim
        top_px = im.getpixel((400, 20))
        bot_px = im.getpixel((760, 332))
        assert top_px[0] > 200 and top_px[1] > 190
        assert sum(bot_px) < sum(top_px) - 180

        # White card body on the left margin of secondary rows
        assert im.getpixel((10, 380)) == (255, 255, 255)
        # Right-hand square thumbnails for row 1 (red) and row 2 (blue)
        thumb_cx = CARD_WIDTH - 32 - 52
        r1_px = im.getpixel((thumb_cx, 340 + 76))
        r2_px = im.getpixel((thumb_cx, 340 + 152 + 76))
        assert r1_px[0] > 180 and r1_px[1] < 80
        assert r2_px[2] > 180 and r2_px[0] < 80

    clear_caches()
    try:
        with patch("tg_bridge.cards._font_paths", return_value=(None, None, None, False)):
            assert (
                render_oa_multi_card(
                    articles=[{"title": "中文头条"}, {"title": "中文次条"}],
                )
                is None
            )
            ascii_multi = render_oa_multi_card(
                articles=[{"title": "Lead Release Notes"}, {"title": "Secondary Deep Dive"}],
            )
            assert ascii_multi is not None
    finally:
        clear_caches()


async def test_deliver_oa_single_and_multi_cards_with_buttons_and_fallback(tmp_path: Path) -> None:
    requested_urls: list[str] = []
    img_by_url = {
        "https://mmbiz.qpic.cn/single_235.png": _solid_png((470, 200), (60, 140, 90)),
        "https://mmbiz.qpic.cn/single_1_1.png": _solid_png((200, 200), (15, 190, 95)),
        "http://mmbiz.qpic.cn/lead_235.png": _solid_png((900, 383), (40, 60, 120)),
        "http://mmbiz.qpic.cn/lead_default.png": _solid_png((400, 400), (90, 90, 90)),
        "http://mmbiz.qpic.cn/sub2_1_1.png": _solid_png((200, 200), (210, 60, 60)),
        "http://mmbiz.qpic.cn/sub3_1_1.png": _solid_png((200, 200), (50, 130, 220)),
        "http://mmbiz.qpic.cn/sub4_1_1.png": _solid_png((200, 200), (220, 150, 40)),
    }

    def ext_http_handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        requested_urls.append(u)
        body = img_by_url.get(u)
        if body is not None:
            return httpx.Response(200, content=body, headers={"Content-Type": "image/png"})
        return httpx.Response(404)

    def wechatd_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"contacts": [{"wxid": "gh_gzbdb", "nickname": "广州本地宝"}]})

    store = Store(tmp_path / "oa_cards.db")
    store.owner = 42
    store.link("gh_gzbdb", -1007701, "广州本地宝")
    store.link("grp1@chatroom", -1007702, "👥 广州生活群")
    store.link("wxid_alice", -1007703, "Alice")

    cfg = _make_config(tmp_path)
    cfg.render_image_cards = True
    cfg.oa_cover_photo = True
    cfg.web_app_url = "https://reader.example.com"
    cfg.web_app_name = "wxapp"

    bot = FakeBot()
    ext_http = httpx.AsyncClient(transport=httpx.MockTransport(ext_http_handler), follow_redirects=False)
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(wechatd_handler))
    core = BridgeCore(cfg, store, wechat, bot, FakeUser(), link_http_client=ext_http)

    try:
        # 1a. Direct Official Account single-article push (`gh_*`) -> raw 2.35:1 official large cover photo
        #     + Telegram message caption (bold title + plain description text) + buttons below
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "msg_uid": "m_oa_single_push",
                    "thread_id": "gh_gzbdb",
                    "svr_id": "sv_oa_1",
                    "is_official_account": True,
                    "sender_name": "广州本地宝",
                    "msg_type": "link",
                    "link": {
                        "url": "https://mp.weixin.qq.com/s/single1",
                        "title": "2027广州跨年元旦烟花秀时间表→",
                        "description": "太酷炫了！附各区烟花预约入口与最佳观赏机位。",
                        "source_name": "微信公众号",
                        "thumb_url": "https://mmbiz.qpic.cn/single_1_1.png",
                        "cover_235_url": "https://mmbiz.qpic.cn/single_235.png",
                        "thumb_1_1_url": "https://mmbiz.qpic.cn/single_1_1.png",
                    },
                },
            }
        )
        assert len(bot.sent_files) == 1
        push_sent = bot.sent_files[-1]
        assert push_sent["file"].name == "cover.png"
        assert push_sent["caption"] == (
            "<b>2027广州跨年元旦烟花秀时间表→</b>\n"
            "太酷炫了！附各区烟花预约入口与最佳观赏机位。"
        )
        assert "https://mmbiz.qpic.cn/single_235.png" in requested_urls
        assert "https://mmbiz.qpic.cn/single_1_1.png" not in requested_urls
        s_btns = push_sent["buttons"]
        assert len(s_btns) == 1 and len(s_btns[0]) == 2
        b0_txt, b0_url = _btn_text_and_url(s_btns[0][0])
        b1_txt, b1_url = _btn_text_and_url(s_btns[0][1])
        assert b0_txt == "📄 阅读全文"
        assert b0_url.startswith("https://t.me/wxbridge_test_bot/wxapp?startapp=r_")
        assert b1_txt == "🔗 原链接"
        assert b1_url == "https://mp.weixin.qq.com/s/single1"

        # 1a-nocover: Direct OA single-article push without cover image -> clean text message + buttons (no preview)
        await core.handle_event(
            {
                "id": 11,
                "type": "message.created",
                "data": {
                    "msg_uid": "m_oa_single_nocover",
                    "thread_id": "gh_gzbdb",
                    "svr_id": "sv_oa_11",
                    "is_official_account": True,
                    "sender_name": "广州本地宝",
                    "msg_type": "link",
                    "link": {
                        "url": "https://mp.weixin.qq.com/s/single_nocover",
                        "title": "无封面通知推文",
                        "description": "纯文本摘要说明",
                        "source_name": "广州本地宝",
                    },
                },
            }
        )
        assert len(bot.sent_messages) == 1
        assert bot.sent_messages[-1]["text"] == "<b>无封面通知推文</b>\n纯文本摘要说明"
        assert bot.sent_messages[-1].get("link_preview") is False
        assert len(bot.sent_messages[-1]["buttons"][0]) == 2

        # 1b. Forwarded/shared single-article OA link in DM/group (`wxid_alice`) -> horizontal `link_card.png`
        #     (prefers 1:1 square thumb, green OA badge + account name, no redundant text caption)
        requested_urls.clear()
        await core.handle_event(
            {
                "id": 10,
                "type": "message.created",
                "data": {
                    "msg_uid": "m_oa_single_fwd",
                    "thread_id": "wxid_alice",
                    "svr_id": "sv_oa_10",
                    "is_official_account": False,
                    "sender_name": "Alice",
                    "msg_type": "link",
                    "link": {
                        "url": "https://mp.weixin.qq.com/s/single1",
                        "title": "2027广州跨年元旦烟花秀时间表→",
                        "description": "太酷炫了！附各区烟花预约入口与最佳观赏机位。",
                        "source_name": "广州本地宝",
                        "thumb_url": "https://mmbiz.qpic.cn/single_235.png",
                        "cover_235_url": "https://mmbiz.qpic.cn/single_235.png",
                        "thumb_1_1_url": "https://mmbiz.qpic.cn/single_1_1.png",
                    },
                },
            }
        )
        assert len(bot.sent_files) == 2
        fwd_sent = bot.sent_files[-1]
        assert fwd_sent["file"].name == "link_card.png"
        assert fwd_sent["caption"] is None
        assert "https://mmbiz.qpic.cn/single_1_1.png" in requested_urls
        assert "https://mmbiz.qpic.cn/single_235.png" not in requested_urls

        # 2. Multi-article OA push (4 items) -> `oa_card.png` + per-article buttons + no duplicate text list caption
        requested_urls.clear()
        url1 = "http://mp.weixin.qq.com/s?__biz=MzA1&mid=10&idx=1#rd"
        url2 = "http://mp.weixin.qq.com/s?__biz=MzA1&mid=10&idx=2#rd"
        url3 = "http://mp.weixin.qq.com/s?__biz=MzA1&mid=10&idx=3#rd"
        url4 = "http://mp.weixin.qq.com/s?__biz=MzA1&mid=10&idx=4#rd"
        articles_payload = [
            {
                "title": "2027广州跨年元旦烟花秀时间表→",
                "digest": "太酷炫了！",
                "url": url1,
                "cover": "http://mmbiz.qpic.cn/lead_default.png",
                "cover_235_1": "http://mmbiz.qpic.cn/lead_235.png",
            },
            {
                "title": "广州1月过生日可以薅羊毛的10个地方！",
                "url": url2,
                "cover": "http://mmbiz.qpic.cn/sub2_default.png",
                "cover_1_1": "http://mmbiz.qpic.cn/sub2_1_1.png",
            },
            {
                "title": "2027元旦假期广州出行指南（地铁延时+高速不免费+自驾易堵路段）",
                "url": url3,
                "cover_1_1": "http://mmbiz.qpic.cn/sub3_1_1.png",
            },
            {
                "title": "非广州户籍职工离职后，住房公积金账户还有余额怎么办？",
                "url": url4,
                "cover_1_1": "http://mmbiz.qpic.cn/sub4_1_1.png",
            },
        ]
        await core.handle_event(
            {
                "id": 2,
                "type": "message.created",
                "data": {
                    "msg_uid": "m_oa_multi_4",
                    "thread_id": "gh_gzbdb",
                    "svr_id": "sv_oa_2",
                    "is_official_account": True,
                    "sender_name": "广州本地宝",
                    "msg_type": "link",
                    "link": {
                        "url": url1,
                        "title": "2027广州跨年元旦烟花秀时间表→",
                        "description": "太酷炫了！",
                        "source_name": "广州本地宝",
                        "thumb_url": "http://mmbiz.qpic.cn/lead_default.png",
                        "articles": articles_payload,
                    },
                },
            }
        )
        assert len(bot.sent_files) == 3
        multi_sent = bot.sent_files[-1]
        assert multi_sent["file"].name == "oa_card.png"
        assert multi_sent["caption"] is None
        # Must prefer 2.35:1 for lead and 1:1 for secondary items
        assert "http://mmbiz.qpic.cn/lead_235.png" in requested_urls
        assert "http://mmbiz.qpic.cn/sub2_1_1.png" in requested_urls
        assert "http://mmbiz.qpic.cn/lead_default.png" not in requested_urls

        m_btns = multi_sent["buttons"]
        assert len(m_btns) == 4
        r0_left, r0_left_url = _btn_text_and_url(m_btns[0][0])
        r0_right, r0_right_url = _btn_text_and_url(m_btns[0][1])
        assert r0_left == "📄 阅读全文"
        assert r0_left_url.startswith("https://t.me/wxbridge_test_bot/wxapp?startapp=r_")
        assert r0_right == "🔗 原链接"
        assert r0_right_url == url1

        r1_txt, r1_url = _btn_text_and_url(m_btns[1][0])
        r2_txt, r2_url = _btn_text_and_url(m_btns[2][0])
        r3_txt, r3_url = _btn_text_and_url(m_btns[3][0])
        assert r1_txt == "2. 广州1月过生日可以薅羊毛的10个地方！"
        assert r2_txt.startswith("3. 2027元旦假期广州出行指南")
        assert r2_txt.endswith("…")
        assert r3_txt.startswith("4. 非广州户籍职工离职后")
        assert all(u.startswith("https://t.me/wxbridge_test_bot/wxapp?startapp=r_") for u in (r1_url, r2_url, r3_url))
        assert len({r0_left_url, r1_url, r2_url, r3_url}) == 4

        # 3. Group-forwarded multi-article OA card keeps ONLY sender header in caption (no duplicate text list)
        await core.handle_event(
            {
                "id": 3,
                "type": "message.created",
                "data": {
                    "msg_uid": "m_oa_grp",
                    "thread_id": "grp1@chatroom",
                    "is_group": True,
                    "svr_id": "sv_oa_3",
                    "sender_name": "阿珍",
                    "msg_type": "link",
                    "link": {
                        "url": url1,
                        "title": "2027广州跨年元旦烟花秀时间表→",
                        "source_name": "广州本地宝",
                        "articles": articles_payload[:2],
                    },
                },
            }
        )
        grp_sent = bot.sent_files[-1]
        assert grp_sent["file"].name == "oa_card.png"
        assert grp_sent["caption"] == "<b>阿珍</b>"

        # 4. Fontless fallback: without CJK fonts, multi-article OA push falls back to cover photo + HTML list
        clear_caches()
        try:
            with patch("tg_bridge.cards._font_paths", return_value=(None, None, None, False)):
                await core.handle_event(
                    {
                        "id": 4,
                        "type": "message.created",
                        "data": {
                            "msg_uid": "m_oa_fb",
                            "thread_id": "gh_gzbdb",
                            "svr_id": "sv_oa_4",
                            "is_official_account": True,
                            "sender_name": "广州本地宝",
                            "msg_type": "link",
                            "link": {
                                "url": url1,
                                "title": "2027广州跨年元旦烟花秀时间表→",
                                "source_name": "广州本地宝",
                                "thumb_url": "http://mmbiz.qpic.cn/lead_235.png",
                                "articles": articles_payload[:2],
                            },
                        },
                    }
                )
        finally:
            clear_caches()
        fb_sent = bot.sent_files[-1]
        assert fb_sent["file"].name == "cover.png"
        assert "本期同推（共 2 篇）" in (fb_sent["caption"] or "")
    finally:
        await ext_http.aclose()
        await core.stop()
        await wechat.close()
        store.close()
