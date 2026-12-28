"""Lightweight aiohttp built-in link reader, video embed player, and `49/19` history web viewer.

Listens strictly on localhost (`127.0.0.1:8780` by default) ONLY when `WEB_APP_URL` / `READER_URL`
is configured (e.g. behind Cloudflare Tunnel or reverse proxy), consuming zero sockets/RAM when unset.

Routes:
- `GET /` — Telegram Mini App `tgWebAppStartParam` router (`r_<aid>` -> `/read/<aid>`, `h_<hid>` -> `/history/<hid>`)
- `GET /read/{aid}` — Cached Xiaohongshu gallery/video reader, Douyin/Bilibili fullscreen official embed player,
  or instant in-place handoff for Official Account / general articles
- `GET /history/{hid}` — Responsive WeChat-styled viewer for `49/19` combined chat histories
- `GET /healthz` — Readiness probe
"""
from __future__ import annotations

import asyncio
import gzip
import html
import json
import logging
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from aiohttp import web

from .emojis import convert_wechat_emojis
from .formatting import render_chat_history_html
from .history_web import HistoryWebController
from .moments import MOMENTS_PREFIX, MomentsWebController
from .social import (
    SocialLinkFetcher,
    bili_embed_url,
    bili_video_ref,
    clean_tracking_url,
    douyin_embed_url,
    douyin_video_id,
    is_bili_video_url,
    is_douyin_video_url,
    is_xhs_note_url,
)
from .store import Store

if TYPE_CHECKING:
    from .core import BridgeCore

log = logging.getLogger(__name__)

_ID_RE = re.compile(r"^[A-Za-z0-9]{8,32}$")

_COMMON_HEADERS = {
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}

_GZIP_MIN_BYTES = 1024
_GZIP_OFFLOAD_BYTES = 64 * 1024
_GZIP_CONTENT_TYPES = frozenset({"text/html", "application/json", "application/javascript", "text/css"})


@web.middleware
async def _gzip_middleware(request: web.Request, handler: Any) -> web.StreamResponse:
    resp = await handler(request)
    if (
        not isinstance(resp, web.Response)
        or resp.prepared
        or resp.status != 200
        or request.method == "HEAD"
        or "Content-Encoding" in resp.headers
        or "gzip" not in (request.headers.get("Accept-Encoding") or "").lower()
    ):
        return resp
    ctype = (resp.content_type or "").split(";")[0].strip().lower()
    if ctype not in _GZIP_CONTENT_TYPES:
        return resp
    body = resp.body
    if not isinstance(body, (bytes, bytearray, memoryview)) or len(body) < _GZIP_MIN_BYTES:
        return resp
    raw = bytes(body)
    compressed = (
        await asyncio.to_thread(gzip.compress, raw, 5)
        if len(raw) >= _GZIP_OFFLOAD_BYTES
        else gzip.compress(raw, compresslevel=5)
    )
    if len(compressed) >= len(raw):
        return resp
    resp.headers.pop("Content-Length", None)
    resp.body = compressed
    resp.headers["Content-Encoding"] = "gzip"
    vary = resp.headers.get("Vary", "")
    if "accept-encoding" not in vary.lower():
        resp.headers["Vary"] = f"{vary}, Accept-Encoding" if vary else "Accept-Encoding"
    return resp


def _parse_listen_host_port(listen: str) -> tuple[str, int]:
    raw = (listen or "127.0.0.1:8780").strip()
    if ":" not in raw:
        return "127.0.0.1", int(raw)
    host, port_s = raw.rsplit(":", 1)
    return (host.strip() or "127.0.0.1"), int(port_s)


def render_xhs_reader_html(article: dict[str, Any], meta: dict[str, Any]) -> str:
    """Render a self-contained mobile-friendly reader page for a cached Xiaohongshu note."""
    orig_url = str(article.get("url") or "")
    safe_orig = html.escape(orig_url, quote=True) if orig_url.startswith(("http://", "https://")) else "#"
    title = html.escape(convert_wechat_emojis(str(article.get("title") or "小红书笔记")))
    author = html.escape(str(meta.get("author") or article.get("author") or "小红书创作者"))
    raw_body = convert_wechat_emojis(str(meta.get("body") or article.get("description") or ""))
    body_html = "<br>".join(html.escape(ln) for ln in raw_body.splitlines())

    videos = [str(v) for v in (meta.get("videos") or ()) if str(v).startswith(("http://", "https://"))]
    images = [str(u) for u in (meta.get("images") or ()) if str(u).startswith(("http://", "https://"))]

    media_parts: list[str] = []
    if videos:
        poster = f' poster="{html.escape(images[0], quote=True)}"' if images else ""
        sources = "".join(
            f'<source src="{html.escape(v, quote=True)}" type="video/mp4">' for v in videos[:3]
        )
        media_parts.append(
            f'<div class="video-wrap"><video controls playsinline preload="metadata"{poster}>{sources}</video></div>'
        )
    elif images:
        imgs_html = "".join(
            f'<figure class="slide"><img src="{html.escape(u, quote=True)}" alt="笔记图片 {idx}" '
            f'referrerpolicy="no-referrer" loading="lazy"></figure>'
            for idx, u in enumerate(images, start=1)
        )
        count_tag = f'<div class="img-count">共 {len(images)} 张原图</div>' if len(images) > 1 else ""
        media_parts.append(f'<section class="gallery">{count_tag}{imgs_html}</section>')

    media_block = "\n".join(media_parts)
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>{title}</title>
<style>
:root {{ --bg:#f6f7f9; --card:#ffffff; --fg:#1a1c1e; --muted:#6e737b; --accent:#ff2442; --border:#e6e8ec; }}
@media (prefers-color-scheme: dark) {{
  :root {{ --bg:#111216; --card:#1a1d24; --fg:#f0f2f5; --muted:#9aa0aa; --accent:#ff4d67; --border:#2b303c; }}
}}
* {{ box-sizing:border-box; }}
body {{ margin:0; background:var(--bg); color:var(--fg); font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif; line-height:1.65; }}
main {{ max-width:680px; margin:0 auto; padding:14px 12px 44px; }}
.card {{ background:var(--card); border:1px solid var(--border); border-radius:14px; overflow:hidden; }}
.topbar {{ display:flex; align-items:center; justify-content:space-between; padding:12px 16px; border-bottom:1px solid var(--border); gap:10px; }}
.badge {{ display:inline-flex; align-items:center; gap:6px; font-weight:600; font-size:14px; }}
.dot {{ background:var(--accent); color:#fff; font-size:11px; padding:2px 7px; border-radius:6px; font-weight:700; }}
.orig {{ color:var(--accent); text-decoration:none; font-size:13px; font-weight:500; white-space:nowrap; }}
.gallery {{ background:#000; position:relative; }}
.img-count {{ position:sticky; top:8px; float:right; margin:8px 10px -28px 0; padding:2px 9px; border-radius:999px; background:rgba(0,0,0,.62); color:#fff; font-size:12px; z-index:2; }}
.slide {{ margin:0; border-bottom:1px solid rgba(255,255,255,.08); }}
.slide img {{ display:block; width:100%; height:auto; }}
.video-wrap {{ background:#000; }}
.video-wrap video {{ display:block; width:100%; max-height:78vh; }}
.content {{ padding:16px 18px 22px; }}
.content h1 {{ margin:0 0 10px; font-size:19px; line-height:1.4; }}
.body {{ font-size:15px; word-break:break-word; }}
</style>
</head>
<body>
<main>
  <article class="card">
    <header class="topbar">
      <span class="badge"><span class="dot">小红书</span>{author}</span>
      <a class="orig" href="{safe_orig}" rel="noopener noreferrer">打开原笔记 ↗</a>
    </header>
    {media_block}
    <section class="content">
      <h1>{title}</h1>
      <div class="body">{body_html}</div>
    </section>
  </article>
</main>
</body>
</html>"""


def render_embed_player_html(embed_url: str, *, title: str, orig_url: str, platform: str) -> str:
    """Render a responsive dark-chrome fullscreen iframe player for Douyin / Bilibili."""
    safe_embed = html.escape(embed_url, quote=True)
    safe_orig = html.escape(orig_url, quote=True) if orig_url.startswith(("http://", "https://")) else "#"
    safe_title = html.escape(title or platform)
    safe_plat = html.escape(platform)
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>{safe_title}</title>
<style>
html, body {{ margin:0; padding:0; width:100%; height:100%; background:#0b0c10; color:#f3f4f6; font-family:-apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif; display:flex; flex-direction:column; overflow:hidden; }}
header {{ display:flex; align-items:center; justify-content:space-between; padding:10px 14px; background:#14161d; border-bottom:1px solid #262a36; gap:12px; flex-shrink:0; }}
.title {{ font-size:14px; font-weight:600; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }}
.orig {{ color:#60a5fa; text-decoration:none; font-size:13px; white-space:nowrap; }}
iframe {{ flex:1; width:100%; border:0; background:#000; }}
</style>
</head>
<body>
<header>
  <span class="title">{safe_plat} · {safe_title}</span>
  <a class="orig" href="{safe_orig}" rel="noopener noreferrer">原视频 ↗</a>
</header>
<iframe src="{safe_embed}" allow="autoplay; fullscreen; picture-in-picture" allowfullscreen referrerpolicy="no-referrer"></iframe>
</body>
</html>"""


def render_redirect_handoff_html(target_url: str) -> str:
    """Render a safe client-side redirect page for HTTP(S) articles."""
    if not target_url.startswith(("http://", "https://")):
        raise ValueError("Refusing non-HTTP(S) redirect URL")
    safe_attr = html.escape(target_url, quote=True)
    js_url = json.dumps(target_url)
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<meta http-equiv="refresh" content="0;url={safe_attr}">
<title>正在打开…</title>
</head>
<body style="font-family:-apple-system,sans-serif;padding:28px;text-align:center;color:#666">
<p>正在打开页面… <a href="{safe_attr}" rel="noopener noreferrer">点击直达</a></p>
<script>location.replace({js_url});</script>
</body>
</html>"""


class ReaderServer:
    """Optional localhost aiohttp server for `/read/{aid}`, `/history/{hid}`, and `/moments/{eid}*`."""

    def __init__(
        self,
        store: Store,
        social: SocialLinkFetcher,
        *,
        core: BridgeCore | None = None,
        listen: str = "127.0.0.1:8780",
        public_url: str = "",
        web_app_name: str = "",
    ) -> None:
        self.store = store
        self.social = social
        self.core = core
        self.host, self.port = _parse_listen_host_port(listen)
        self.public_url = (public_url or "").strip().rstrip("/")
        self.web_app_name = (web_app_name or "").strip().strip("/")
        self.moments: MomentsWebController | None = (
            MomentsWebController(core, public_url=self.public_url, web_app_name=self.web_app_name)
            if core is not None
            else None
        )
        self.history: HistoryWebController | None = (
            HistoryWebController(core, public_url=self.public_url, web_app_name=self.web_app_name)
            if core is not None
            else None
        )
        self.app = self._build_app()
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self.bound_port: int | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.public_url)

    def _build_app(self) -> web.Application:
        app = web.Application(middlewares=[_gzip_middleware])
        app.router.add_get("/", self._handle_root_dispatch)
        app.router.add_get("/healthz", self._handle_healthz)
        app.router.add_get("/read/{aid}", self._handle_read)
        if self.history is not None:
            self.history.register_routes(app)
        else:
            app.router.add_get("/history/{hid}", self._handle_history)
        if self.moments is not None:
            self.moments.register_routes(app)
        return app

    def build_article_url(self, url: str, *, bot_username: str = "") -> str | None:
        """Return Mini App `t.me/...` or `{public_url}/read/{aid}` link when `public_url` is configured."""
        if not self.public_url or not url or not url.startswith(("http://", "https://")):
            return None
        key = clean_tracking_url(url) or url.strip()
        aid = self.store.article_id(key)
        bot_clean = (bot_username or "").strip().lstrip("@")
        if self.web_app_name and bot_clean:
            return f"https://t.me/{bot_clean}/{quote(self.web_app_name)}?startapp=r_{aid}"
        return f"{self.public_url}/read/{aid}"

    def build_history_url(self, hid: str, *, bot_username: str = "") -> str | None:
        if not self.public_url or not hid:
            return None
        if self.history is not None:
            return self.history.history_link(hid, bot_username=bot_username)
        bot_clean = (bot_username or "").strip().lstrip("@")
        if self.web_app_name and bot_clean:
            return f"https://t.me/{bot_clean}/{quote(self.web_app_name)}?startapp=h_{hid}"
        return f"{self.public_url}/history/{hid}"

    def build_moments_url(
        self,
        *,
        author: str = "",
        moment_id: str = "",
        bot_username: str = "",
        signed: bool = False,
    ) -> str | None:
        if self.moments is None or not self.public_url:
            return None
        return self.moments.moments_link(
            author=author,
            moment_id=moment_id,
            bot_username=bot_username,
            signed=signed,
        )

    async def start(self) -> None:
        if self._runner is not None:
            return
        self._runner = web.AppRunner(self.app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, host=self.host, port=self.port)
        await self._site.start()
        sockets = getattr(self._site, "_server", None)
        sock_list = getattr(sockets, "sockets", None) or []
        if sock_list:
            self.bound_port = int(sock_list[0].getsockname()[1])
        else:
            self.bound_port = self.port
        log.info("ReaderServer listening on http://%s:%s", self.host, self.bound_port)

    async def stop(self) -> None:
        if self.history is not None:
            await self.history.close()
        if self.moments is not None:
            await self.moments.close()
        if self._runner is not None:
            runner, self._runner = self._runner, None
            self._site = None
            await runner.cleanup()

    async def _handle_healthz(self, _request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def _handle_root_dispatch(self, request: web.Request) -> web.Response:
        start_param = (request.query.get("tgWebAppStartParam") or request.query.get("startapp") or "").strip()
        if start_param.startswith("r_") and _ID_RE.fullmatch(start_param[2:]):
            raise web.HTTPFound(f"/read/{start_param[2:]}")
        if start_param.startswith("h_") and _ID_RE.fullmatch(start_param[2:]):
            raise web.HTTPFound(f"/history/{start_param[2:]}")
        if start_param.startswith(MOMENTS_PREFIX) and self.moments is not None:
            return self.moments.render_shell(start_param[len(MOMENTS_PREFIX) :])
        doc = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Reader</title><script src="https://telegram.org/js/telegram-web-app.js"></script></head><body><script>
const sp = (window.Telegram && Telegram.WebApp && Telegram.WebApp.initDataUnsafe && Telegram.WebApp.initDataUnsafe.start_param) || "";
if (sp.startsWith("r_")) location.replace("/read/" + encodeURIComponent(sp.slice(2)));
else if (sp.startsWith("h_")) location.replace("/history/" + encodeURIComponent(sp.slice(2)));
else if (sp.startsWith("m_")) location.replace("/moments/" + encodeURIComponent(sp.slice(2)) + location.hash);
</script><p style="font-family:sans-serif;text-align:center;color:#888;padding:32px">wechat-linux-tg Reader</p></body></html>"""
        return web.Response(text=doc, content_type="text/html", charset="utf-8", headers=_COMMON_HEADERS)

    async def _handle_read(self, request: web.Request) -> web.Response:
        aid = request.match_info.get("aid", "")
        if not _ID_RE.fullmatch(aid):
            return web.Response(status=404, text="Not Found")
        url = self.store.article_url(aid)
        if not url or not url.startswith(("http://", "https://")):
            return web.Response(status=404, text="Article Not Found")

        cached = self.store.get_cached_article(url)
        if cached is None and (is_xhs_note_url(url) or is_douyin_video_url(url) or is_bili_video_url(url)):
            cached = await self.social.enrich_link(url)

        meta: dict[str, Any] = {}
        if cached and cached.get("content"):
            try:
                parsed = json.loads(str(cached["content"]))
                if isinstance(parsed, dict):
                    meta = parsed
            except ValueError:
                meta = {}

        kind = str(meta.get("kind") or "")
        final_url = str((cached or {}).get("url") or url)

        if kind == "xhs" and cached is not None:
            page = render_xhs_reader_html(cached, meta)
            return web.Response(text=page, content_type="text/html", charset="utf-8", headers=_COMMON_HEADERS)

        if kind == "douyin" or douyin_video_id(final_url):
            vid = str(meta.get("vid") or douyin_video_id(final_url))
            embed = str(meta.get("embed") or douyin_embed_url(vid))
            if embed:
                title = str((cached or {}).get("title") or "抖音视频")
                page = render_embed_player_html(embed, title=title, orig_url=final_url, platform="抖音")
                return web.Response(text=page, content_type="text/html", charset="utf-8", headers=_COMMON_HEADERS)

        bvid, bpage = bili_video_ref(final_url)
        if kind == "bilibili" or bvid:
            vid = str(meta.get("vid") or bvid)
            pnum = int(meta.get("page") or bpage or 1)
            embed = str(meta.get("embed") or bili_embed_url(vid, pnum))
            if embed:
                title = str((cached or {}).get("title") or "哔哩哔哩视频")
                page = render_embed_player_html(embed, title=title, orig_url=final_url, platform="哔哩哔哩")
                return web.Response(text=page, content_type="text/html", charset="utf-8", headers=_COMMON_HEADERS)

        page = render_redirect_handoff_html(final_url)
        return web.Response(text=page, content_type="text/html", charset="utf-8", headers=_COMMON_HEADERS)

    async def _handle_history(self, request: web.Request) -> web.Response:
        hid = request.match_info.get("hid", "")
        if not _ID_RE.fullmatch(hid):
            return web.Response(status=404, text="Not Found")
        ch = self.store.get_chat_history(hid)
        if ch is None:
            return web.Response(status=404, text="History Not Found")
        raw_html = render_chat_history_html(ch)
        return web.Response(body=raw_html, content_type="text/html", charset="utf-8", headers=_COMMON_HEADERS)
