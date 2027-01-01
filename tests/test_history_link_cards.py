"""Tests for WeChat-official Official Account & external link cards in `49/19` merged-forward chat history."""

from __future__ import annotations

import hashlib
import html
import io
import sqlite3
from pathlib import Path

import aiohttp
import httpx
import pytest
from PIL import Image

from tests.test_history_media_and_stickers import _start_wechatd_and_history_web
from tg_bridge.formatting import enrich_link_metadata, render_chat_history_html
from tg_bridge.store import Store
from tg_bridge.webapp.auth import make_handoff_ticket
from wechat_box.parser import parse_wcdb_message
from wechat_box.sqlcipher_pool import SQLCipherPool
from wechat_box.watcher.core import DBWatcher


def _make_jpeg_bytes(size: tuple[int, int] = (64, 64), color: tuple[int, int, int] = (210, 45, 45)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _make_png_bytes(size: tuple[int, int] = (64, 64), color: tuple[int, int, int] = (35, 165, 95)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def test_parse_chat_history_extracts_oa_and_general_link_metadata() -> None:
    inner_rec = html.escape(
        "<recordinfo><title>淡淡定定有钱剩的聊天记录</title><datalist>"
        '<dataitem datatype="5" dataid="oa_item_1">'
        "<sourcename>淡淡定定有钱剩</sourcename><sourcetime>2026-12-31 10:13</sourcetime>"
        "<datatitle>2027羊年微信红包封面免费领（第二弹）！附活动入口→</datatitle>"
        "<datadesc>太棒了！</datadesc>"
        "<link>https://mp.weixin.qq.com/s/redpack_2027</link>"
        "<weburlitem>"
        "<thumburl>https://mmbiz.qpic.cn/redpack_thumb.jpg</thumburl>"
        "<appmsgshareitem>"
        "<src_username>gh_gzbdb</src_username>"
        "<src_displayname>广州本地宝</src_displayname>"
        "</appmsgshareitem>"
        "</weburlitem>"
        "</dataitem>"
        '<dataitem datatype="5" dataid="xhs_item_2">'
        "<sourcename>淡淡定定有钱剩</sourcename><sourcetime>2026-12-31 10:15</sourcetime>"
        "<datatitle>广州跨年必去打卡点</datatitle>"
        "<datadesc>附交通和预约攻略</datadesc>"
        "<link>https://www.xiaohongshu.com/explore/abc123</link>"
        "<weburlitem>"
        "<thumburl>https://sns-img.xhscdn.com/cover.jpg</thumburl>"
        "<appname>小红书</appname>"
        "</weburlitem>"
        "</dataitem>"
        '<dataitem datatype="5" dataid="web_item_3">'
        "<sourcename>淡淡定定有钱剩</sourcename><sourcetime>2026-12-31 10:16</sourcetime>"
        "<weburlitem>"
        "<pagetitle>Example Spec</pagetitle>"
        "<pagedesc>Design overview</pagedesc>"
        "<link>https://docs.example.org/guide</link>"
        "<thumburl>https://docs.example.org/og.png</thumburl>"
        "<sourcedisplayname>Example Docs</sourcedisplayname>"
        "</weburlitem>"
        "</dataitem>"
        "</datalist></recordinfo>"
    )
    msg_xml = (
        f"<msg><appmsg><title>淡淡定定有钱剩的聊天记录</title><type>19</type>"
        f"<recorditem>{inner_rec}</recorditem></appmsg></msg>"
    )

    parsed = parse_wcdb_message(
        {
            "local_id": 101,
            "server_id": "99101",
            "local_type": (19 << 32) | 49,
            "create_time": 1798683600,
            "is_sender": 0,
            "message_content": msg_xml,
        },
        "wxid_ddd",
    )["data"]
    items = parsed["chat_history"]["items"]
    assert len(items) == 3

    oa = items[0]
    assert oa["type"] == "link"
    assert oa["title"] == "2027羊年微信红包封面免费领（第二弹）！附活动入口→"
    assert oa["content"] == "太棒了！"
    assert oa["url"] == "https://mp.weixin.qq.com/s/redpack_2027"
    assert oa["source_name"] == "广州本地宝"
    assert oa["source_wxid"] == "gh_gzbdb"
    assert oa["app_name"] == "微信公众号"
    assert oa["thumb_url"] == "https://mmbiz.qpic.cn/redpack_thumb.jpg"

    xhs = items[1]
    assert xhs["source_name"] == "小红书"
    assert xhs["app_name"] == "小红书"
    assert xhs["thumb_url"] == "https://sns-img.xhscdn.com/cover.jpg"

    web_it = items[2]
    assert web_it["title"] == "Example Spec"
    assert web_it["content"] == "Design overview"
    assert web_it["source_name"] == "Example Docs"
    assert web_it["thumb_url"] == "https://docs.example.org/og.png"


@pytest.mark.asyncio
async def test_enrich_link_metadata_extracts_wechat_oa_nickname_and_cover(tmp_path: Path) -> None:
    mp_html = (
        "<!doctype html><html><head>"
        '<meta property="og:title" content="2027羊年微信红包封面免费领">'
        '<meta property="og:description" content="太棒了！">'
        '<meta property="og:image" content="https://mmbiz.qpic.cn/mp_og_cover.jpg">'
        "</head><body>"
        '<script>var nickname = htmlDecode("广州本地宝"); var msg_cdn_url = "https://mmbiz.qpic.cn/mp_og_cover.jpg";</script>'
        "</body></html>"
    )

    def handler(req: httpx.Request) -> httpx.Response:
        if str(req.url) == "https://mp.weixin.qq.com/s/redpack_meta":
            return httpx.Response(200, text=mp_html, headers={"Content-Type": "text/html; charset=utf-8"})
        return httpx.Response(404)

    store = Store(tmp_path / "meta.db")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    try:
        meta = await enrich_link_metadata("https://mp.weixin.qq.com/s/redpack_meta", store=store, http_client=client)
        assert meta is not None
        assert meta["account"] == "广州本地宝"
        assert meta["cover"] == "https://mmbiz.qpic.cn/mp_og_cover.jpg"
        assert meta["description"] == "太棒了！"
    finally:
        await client.aclose()
        store.close()


@pytest.mark.asyncio
async def test_merged_forward_oa_and_link_cards_wcdb_rec_and_og_fallback(tmp_path: Path) -> None:
    """End-to-end check for `49/19` link items across all 4 thumbnail/source origins:
    0. XML-complete OA article (`src_displayname` + `weburlitem/thumburl`) -> proxied thumb + `广州本地宝` + `isOa=True`.
    1. XML-sparse OA article -> enriched from original WCDB `49/5` message (`广州本地宝` + `cover_1_1`).
    2. Local `Rec/<dataid>_t.dat` XOR-encrypted thumbnail for a Bilibili share with no HTTP `thumburl`.
    3. External OA article absent from WCDB -> OG/HTML fallback fetches `nickname` & `og:image`, while a 404 OA falls back cleanly to `微信公众号`.
    """
    acct_root = tmp_path / "xwechat_files" / "wxid_me_links"
    db_storage = acct_root / "db_storage"
    (db_storage / "message").mkdir(parents=True)
    (db_storage / "contact").mkdir(parents=True)

    tid = "wxid_ddd"
    ddd_md5 = hashlib.md5(tid.encode()).hexdigest()
    rec_dir = acct_root / "msg" / "attach" / ddd_md5 / "2026-12" / "Rec" / "50"
    rec_dir.mkdir(parents=True)

    xor_key = 0x42
    thumb_xml_oa = _make_jpeg_bytes((80, 80), (220, 30, 30))
    thumb_wcdb_oa = _make_png_bytes((80, 80), (20, 170, 90))
    thumb_rec_bili = _make_jpeg_bytes((80, 80), (251, 114, 153))
    thumb_og_oa = _make_png_bytes((80, 80), (40, 120, 230))

    (rec_dir / "bili_rec_2_t.dat").write_bytes(bytes(b ^ xor_key for b in thumb_rec_bili))

    cconn = sqlite3.connect(db_storage / "contact" / "contact.db")
    cconn.execute(
        "CREATE TABLE contact (username TEXT PRIMARY KEY, alias TEXT, nick_name TEXT, remark TEXT, local_type INTEGER)"
    )
    cconn.execute("INSERT INTO contact VALUES (?, '', '淡淡定定有钱剩', '', 1)", (tid,))
    cconn.commit()
    cconn.close()

    # Original WCDB 49/5 message for item 1 (2026-12-31 10:14:20 CST = 1798683260)
    src_oa_xml = (
        "<msg><appmsg><type>5</type>"
        "<title>2027广州跨年烟花攻略</title>"
        "<des>超全观赏机位！</des>"
        "<url>https://mp.weixin.qq.com/s/wcdb_source_oa</url>"
        "<sourcedisplayname>广州本地宝</sourcedisplayname>"
        "<sourceusername>gh_gzbdb</sourceusername>"
        "<mmreader><publisher><nickname>广州本地宝</nickname></publisher>"
        "<category count=\"1\"><item>"
        "<title>2027广州跨年烟花攻略</title>"
        "<url>https://mp.weixin.qq.com/s/wcdb_source_oa</url>"
        "<cover_1_1>https://mmbiz.qpic.cn/wcdb_src_1_1.png</cover_1_1>"
        "</item></category></mmreader>"
        "</appmsg></msg>"
    )

    inner_rec = html.escape(
        "<recordinfo><title>淡淡定定有钱剩的聊天记录</title><datalist>"
        '<dataitem datatype="5" dataid="oa_xml_0">'
        "<sourcename>淡淡定定有钱剩</sourcename><sourcetime>2026-12-31 10:13</sourcetime>"
        "<datatitle>2027羊年微信红包封面免费领（第二弹）！附活动入口→</datatitle>"
        "<datadesc>太棒了！</datadesc>"
        "<link>https://mp.weixin.qq.com/s/xml_oa_0</link>"
        "<weburlitem>"
        "<thumburl>https://mmbiz.qpic.cn/xml_oa_0.jpg</thumburl>"
        "<appmsgshareitem><src_username>gh_gzbdb</src_username><src_displayname>广州本地宝</src_displayname></appmsgshareitem>"
        "</weburlitem>"
        "</dataitem>"
        '<dataitem datatype="5" dataid="oa_wcdb_1">'
        "<sourcename>淡淡定定有钱剩</sourcename><sourcetime>2026-12-31 10:14</sourcetime>"
        "<fromnewmsgid>880010</fromnewmsgid>"
        "<datatitle>2027广州跨年烟花攻略</datatitle>"
        "<datadesc>超全观赏机位！</datadesc>"
        "<link>https://mp.weixin.qq.com/s/wcdb_source_oa</link>"
        "</dataitem>"
        '<dataitem datatype="5" dataid="bili_rec_2">'
        "<sourcename>淡淡定定有钱剩</sourcename><sourcetime>2026-12-31 10:15</sourcetime>"
        "<datatitle>【硬核评测】2027旗舰对比</datatitle>"
        "<datadesc>全网首发实测</datadesc>"
        "<link>https://www.bilibili.com/video/BV1test999</link>"
        "</dataitem>"
        '<dataitem datatype="5" dataid="oa_og_3">'
        "<sourcename>淡淡定定有钱剩</sourcename><sourcetime>2026-12-31 10:16</sourcetime>"
        "<datatitle>跨账号转来的公众号好文</datatitle>"
        "<datadesc>干货满满</datadesc>"
        "<link>https://mp.weixin.qq.com/s/ext_og_oa_3</link>"
        "</dataitem>"
        '<dataitem datatype="5" dataid="oa_dead_4">'
        "<sourcename>淡淡定定有钱剩</sourcename><sourcetime>2026-12-31 10:17</sourcetime>"
        "<datatitle>已删除的公众号文章</datatitle>"
        "<datadesc>原文章不可访问</datadesc>"
        "<link>https://mp.weixin.qq.com/s/deleted_oa_4</link>"
        "</dataitem>"
        "</datalist></recordinfo>"
    )
    hist_xml = (
        f"<msg><appmsg><title>淡淡定定有钱剩的聊天记录</title><type>19</type>"
        f"<recorditem>{inner_rec}</recorditem></appmsg></msg>"
    )

    t_ddd = f"Msg_{ddd_md5}"
    mconn = sqlite3.connect(db_storage / "message" / "message_0.db")
    mconn.execute(
        f'CREATE TABLE "{t_ddd}" (local_id INTEGER PRIMARY KEY, server_id TEXT, local_type INTEGER, create_time INTEGER, is_sender INTEGER, message_content TEXT, packed_info_data BLOB)'
    )
    mconn.execute(
        f'INSERT INTO "{t_ddd}" VALUES (?, ?, ?, ?, 0, ?, NULL)',
        (10, "880010", (5 << 32) | 49, 1798683260, src_oa_xml),
    )
    mconn.execute(
        f'INSERT INTO "{t_ddd}" VALUES (?, ?, ?, ?, 0, ?, NULL)',
        (50, "880050", (19 << 32) | 49, 1798684000, hist_xml),
    )
    mconn.commit()
    mconn.close()

    def ext_http_handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if u == "https://mmbiz.qpic.cn/xml_oa_0.jpg":
            return httpx.Response(200, content=thumb_xml_oa, headers={"Content-Type": "image/jpeg"})
        if u == "https://mmbiz.qpic.cn/wcdb_src_1_1.png":
            return httpx.Response(200, content=thumb_wcdb_oa, headers={"Content-Type": "image/png"})
        if u == "https://mmbiz.qpic.cn/og_oa_3.png":
            return httpx.Response(200, content=thumb_og_oa, headers={"Content-Type": "image/png"})
        if u == "https://mp.weixin.qq.com/s/ext_og_oa_3":
            body = (
                "<html><head>"
                '<meta property="og:title" content="跨账号转来的公众号好文">'
                '<meta property="og:image" content="https://mmbiz.qpic.cn/og_oa_3.png">'
                '</head><body><script>var nickname = htmlDecode("深圳卫健委");</script></body></html>'
            )
            return httpx.Response(200, text=body, headers={"Content-Type": "text/html; charset=utf-8"})
        return httpx.Response(404)

    ext_http = httpx.AsyncClient(transport=httpx.MockTransport(ext_http_handler), follow_redirects=False)
    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        media_root=acct_root / "msg",
        self_wxid="wxid_me",
        dat_xor_key=xor_key,
    )
    bot_tok = "123456:HISTORY_LINK_CARD_TOKEN"
    wxd_srv, core, wxd_client, store, runner, web_base = await _start_wechatd_and_history_web(
        tmp_path, watcher, ext_http_client=ext_http, bot_token=bot_tok
    )

    try:
        hid = store.history_id("wxid_ddd:50", tid, "880050", source_json="{}")
        ticket = make_handoff_ticket(f"h:{hid}", bot_tok)
        async with aiohttp.ClientSession() as http:
            async with http.post(f"{web_base}/history/{hid}/data", json={"ticket": ticket}) as dr:
                assert dr.status == 200
                pdata = await dr.json()

            items = pdata["items"]
            assert len(items) == 5

            # Item 0: XML OA article
            assert items[0]["kind"] == "link"
            assert items[0]["isOa"] is True
            assert items[0]["sourceName"] == "广州本地宝"
            assert items[0]["sourceBrand"] == "wxmp"
            assert items[0]["thumbUrl"]
            async with http.get(f"{web_base}{items[0]['thumbUrl']}") as r0:
                assert r0.status == 200 and await r0.read() == thumb_xml_oa

            # Item 1: WCDB-enriched OA article
            assert items[1]["isOa"] is True
            assert items[1]["sourceName"] == "广州本地宝"
            assert items[1]["thumbUrl"]
            async with http.get(f"{web_base}{items[1]['thumbUrl']}") as r1:
                assert r1.status == 200 and await r1.read() == thumb_wcdb_oa

            # Item 2: Bilibili with local Rec/ XOR-encrypted thumbnail
            assert items[2]["isOa"] is False
            assert items[2]["sourceName"] == "哔哩哔哩"
            assert items[2]["sourceBrand"] == "bili"
            assert items[2]["thumbUrl"]
            async with http.get(f"{web_base}{items[2]['thumbUrl']}") as r2:
                assert r2.status == 200 and await r2.read() == thumb_rec_bili

            # Item 3: External OA enriched via OG/WeChat HTML metadata
            assert items[3]["isOa"] is True
            assert items[3]["sourceName"] == "深圳卫健委"
            assert items[3]["thumbUrl"]
            async with http.get(f"{web_base}{items[3]['thumbUrl']}") as r3:
                assert r3.status == 200 and await r3.read() == thumb_og_oa

            # Item 4: Deleted OA falls back cleanly without crashing
            assert items[4]["isOa"] is True
            assert items[4]["sourceName"] == "微信公众号"
            assert items[4]["thumbUrl"] == ""
    finally:
        await runner.cleanup()
        await core.stop()
        await wxd_client.close()
        await wxd_srv.stop()
        await watcher.stop()
        pool.close()
        store.close()
        await ext_http.aclose()


def test_offline_chat_history_html_renders_wechat_oa_and_general_link_cards() -> None:
    raw = render_chat_history_html(
        {
            "title": "淡淡定定有钱剩的聊天记录",
            "items": [
                {
                    "sender": "淡淡定定有钱剩",
                    "time": "2026-12-31 10:13",
                    "type": "link",
                    "title": "2027羊年微信红包封面免费领（第二弹）！附活动入口→",
                    "content": "太棒了！",
                    "url": "https://mp.weixin.qq.com/s/redpack_2027",
                    "source_name": "广州本地宝",
                    "source_wxid": "gh_gzbdb",
                    "thumb_url": "https://mmbiz.qpic.cn/redpack_thumb.jpg",
                },
                {
                    "sender": "淡淡定定有钱剩",
                    "time": "2026-12-31 10:15",
                    "type": "link",
                    "title": "广州跨年必去打卡点",
                    "content": "附交通攻略",
                    "url": "https://www.xiaohongshu.com/explore/abc123",
                    "thumb_url": "https://sns-img.xhscdn.com/cover.jpg",
                },
            ],
        }
    ).decode("utf-8")

    assert "msg-link-body" in raw
    assert "msg-link-thumb" in raw
    assert "msg-link-foot" in raw
    assert "广州本地宝" in raw
    assert "https://mmbiz.qpic.cn/redpack_thumb.jpg" in raw
    assert "小红书" in raw
    assert "https://sns-img.xhscdn.com/cover.jpg" in raw
    # Should render source footer instead of raw URL text `🔗 https://mp.weixin.qq.com/...`
    assert "🔗 https://mp.weixin.qq.com/s/redpack_2027" not in raw
