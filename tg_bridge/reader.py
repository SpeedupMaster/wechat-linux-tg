"""Lightweight aiohttp built-in link reader, video embed player, and `49/19` history web viewer.

Listens strictly on localhost (`127.0.0.1:8780` by default) ONLY when `WEB_APP_URL` / `READER_URL`
is configured (e.g. behind Cloudflare Tunnel or reverse proxy), consuming zero sockets/RAM when unset.

Routes:
- `GET /` — Telegram Mini App `tgWebAppStartParam` router (`r_<aid>` -> `/read/<aid>`, `h_<hid>` -> `/history/<hid>`, `m_<eid>` -> `/moments/<eid>`)
- `GET /read/{aid}` — Cached Xiaohongshu gallery/video reader (`reader.html` with lightbox & `back=1` BackButton),
  Douyin/Bilibili top-level official embed player (`player.html`, no `<iframe>`),
  or instant in-place handoff (`redirect.html` with `http://mp.weixin.qq.com -> https://` upgrade) for Official Account / general articles
- `GET /history/{hid}` — Responsive WeChat-styled viewer for `49/19` combined chat histories
- `GET /healthz` — Readiness probe
"""
from __future__ import annotations

import asyncio
import contextlib
import gzip
import html
import json
import logging
import re
import secrets
import time
from collections import OrderedDict
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlsplit

from aiohttp import web

from . import article as articles
from . import bilibili, douyin, xhs
from .emojis import convert_wechat_emojis
from .formatting import render_chat_history_html
from .history_web import HistoryWebController
from .social import SocialLinkFetcher
from .store import Store
from .webapp import (
    CONTACT_PREFIX,
    DIRECTORY_PREFIX,
    MOMENTS_PREFIX,
    ContactsWebController,
    DirectoryWebController,
    MomentsWebController,
)
from .webapp.auth import _MINIAPP_FRAME_ANCESTORS, make_directory_sig, make_moments_sig

if TYPE_CHECKING:
    from .core import BridgeCore

log = logging.getLogger(__name__)

_ID_RE = re.compile(r"^[A-Za-z0-9]{8,32}$")
_NATIVE_HOSTS = ("t.me", "telegram.me", "telegram.dog", "telegram.org")
MAX_LINK_LEN = 4096
_ARTICLE_RETRY_COOLDOWN = 15.0
_ARTICLE_RETRY_TRACK_MAX = 512

_COMMON_HEADERS = {
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}

_GZIP_MIN_BYTES = 1024
_GZIP_OFFLOAD_BYTES = 64 * 1024
_GZIP_CONTENT_TYPES = frozenset({"text/html", "application/json", "application/javascript", "text/css"})


def _is_plain_link(url: str | None) -> bool:
    u = (url or "").strip()
    try:
        parts = urlsplit(u)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    if parts.scheme.lower() not in ("http", "https") or not host or len(u) > MAX_LINK_LEN or any(c.isspace() for c in u):
        return False
    return not any(host == d or host.endswith("." + d) for d in _NATIVE_HOSTS)


def _legacy_json_to_article(url: str, stored: dict[str, Any]) -> articles.Article | None:
    """Convert legacy JSON-encoded `article_cache.content` rows into a rich `articles.Article`."""
    raw_content = str(stored.get("content") or "")
    if not raw_content.lstrip().startswith("{"):
        return None
    try:
        meta = json.loads(raw_content)
    except ValueError:
        return None
    if not isinstance(meta, dict):
        return None

    kind = str(meta.get("kind") or "")
    final_url = str(stored.get("url") or url)
    if kind == "douyin":
        vid = str(meta.get("vid") or douyin.video_id(final_url))
        if vid:
            return douyin.article_for(vid, final_url)
    if kind == "bilibili":
        bref, bpage = bilibili.video_ref(final_url)
        vid = str(meta.get("vid") or bref)
        page = int(meta.get("page") or bpage or 1)
        if vid:
            return bilibili.article_for(vid, page)
    if kind == "xhs":
        images = [str(u) for u in (meta.get("images") or ()) if str(u).startswith(("http://", "https://"))]
        videos = [str(v) for v in (meta.get("videos") or ()) if str(v).startswith(("http://", "https://"))]
        body_txt = convert_wechat_emojis(str(meta.get("body") or stored.get("description") or ""))
        parts: list[str] = []
        cover = str(stored.get("cover") or (images[0] if images else ""))
        if videos:
            poster = f' poster="{html.escape(cover, quote=True)}"' if cover else ""
            srcs = "".join(f'<source src="{html.escape(v, quote=True)}" type="video/mp4">' for v in videos[:4])
            parts.append(f'<div class="xhs-video"><video controls playsinline preload="metadata"{poster}>{srcs}</video></div>')
        elif images:
            if len(images) > 1:
                parts.append(f'<p class="wx-media">共 {len(images)} 张原图</p>')
            for u in images:
                parts.append(
                    f'<figure class="wx-pic"><img src="{html.escape(u, quote=True)}" loading="lazy" referrerpolicy="no-referrer"></figure>'
                )
        if body_txt:
            parts.append("<p>" + html.escape(body_txt).replace("\n", "<br>") + "</p>")
        return articles.Article(
            url=final_url,
            title=convert_wechat_emojis(str(stored.get("title") or "小红书笔记")),
            account=str(meta.get("author") or stored.get("author") or stored.get("account") or ""),
            author=str(meta.get("author") or stored.get("author") or ""),
            published=int(stored.get("published") or 0),
            cover=cover,
            description=body_txt,
            content="".join(parts),
            media_kind="video" if videos else ("images" if images else ""),
            image_urls=tuple(images),
            video_urls=tuple(videos),
        )
    return None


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
    """Backward-compatible helper rendering a cached Xiaohongshu dict via `articles.render_page`."""
    art = _legacy_json_to_article(str(article.get("url") or ""), {**article, "content": json.dumps({**meta, "kind": "xhs"})})
    return articles.render_page(art, nonce=secrets.token_urlsafe(12))


def render_embed_player_html(embed_url: str, *, title: str, orig_url: str = "", platform: str = "") -> str:
    """Backward-compatible helper rendering top-level official video player handoff (`player.html`)."""
    _ = (orig_url, platform)
    from . import embed

    return embed.render_player(embed_url, title=title or platform or "视频", nonce=secrets.token_urlsafe(12))


def render_redirect_handoff_html(target_url: str) -> str:
    """Backward-compatible helper rendering `redirect.html` for HTTP(S) articles."""
    if not (target_url or "").startswith(("http://", "https://")):
        raise ValueError("Refusing non-HTTP(S) redirect URL")
    return articles.render_redirect_page(target_url, reason="正在打开链接…", nonce=secrets.token_urlsafe(12), open_label="立即打开")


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
        try:
            parsed_pub = urlsplit(self.public_url)
            self.prefix = parsed_pub.path.rstrip("/") if parsed_pub.scheme else ""
        except ValueError:
            self.prefix = ""

        ext_http = getattr(core, "link_http_client", None) if core is not None else getattr(social, "_http", None)
        use_ext = bool(getattr(social, "_external_http", False) or (core is not None and getattr(core, "link_http_client", None) is not None))
        self.article_cache = articles.ArticleCache()
        self.article_fetcher = articles.ArticleFetcher(http_client=ext_http if use_ext else None)
        self._article_fetches: dict[str, asyncio.Task[articles.Article | articles.ArticleError]] = {}
        self._article_retry_at: OrderedDict[str, float] = OrderedDict()
        self._prefetch_tasks: set[asyncio.Task[Any]] = set()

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
        self.contacts: ContactsWebController | None = (
            ContactsWebController(core, public_url=self.public_url, web_app_name=self.web_app_name)
            if core is not None
            else None
        )
        self.directory: DirectoryWebController | None = (
            DirectoryWebController(
                core,
                self.contacts,
                public_url=self.public_url,
                web_app_name=self.web_app_name,
            )
            if (core is not None and self.contacts is not None)
            else None
        )
        self.app = self._build_app()
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self.bound_port: int | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.public_url)

    def prune_caches(self, *, now: float | None = None) -> int:
        """Evict expired in-memory entries across moments, history, and retry tracking caches."""
        ts = time.monotonic() if now is None else float(now)
        removed = 0
        if self.moments is not None:
            removed += self.moments.prune_expired_caches(now=ts)
        if self.history is not None:
            removed += self.history.prune_expired_caches(now=ts)
        if self.contacts is not None:
            removed += self.contacts.prune_expired_caches(now=ts)
        if self.directory is not None:
            removed += self.directory.prune_expired_caches(now=ts)
        removed += self.article_cache.prune_expired(now=ts)
        for url_key, retry_at in list(self._article_retry_at.items()):
            if ts >= retry_at:
                self._article_retry_at.pop(url_key, None)
                removed += 1
        return removed

    def _build_app(self) -> web.Application:
        app = web.Application(middlewares=[_gzip_middleware])
        app.router.add_get("/", self._handle_root_dispatch)
        app.router.add_get("/healthz", self._handle_healthz)
        app.router.add_get("/read/{aid}", self._handle_read)
        if self.prefix:
            app.router.add_get(f"{self.prefix}/read/{{aid}}", self._handle_read)
        if self.history is not None:
            self.history.register_routes(app)
        else:
            app.router.add_get("/history/{hid}", self._handle_history)
        if self.moments is not None:
            self.moments.register_routes(app)
        if self.contacts is not None:
            self.contacts.register_routes(app)
        if self.directory is not None:
            self.directory.register_routes(app)
        return app

    @staticmethod
    def reader_kind(url: str | None) -> str | None:
        """How the Mini App shows a link: `'fetch'` (XHS/Douyin/Bilibili), `'link'` (OA / general web), or `None` (`t.me`)."""
        if xhs.is_note_url(url) or douyin.is_video_url(url) or bilibili.is_video_url(url):
            return "fetch"
        if _is_plain_link(url):
            return "link"
        return None

    @staticmethod
    def supports_same_origin_reader(url: str | None) -> bool:
        """Whether `/read/{aid}` stays on our own origin (keeping Telegram's `BackButton` active)."""
        return bool(xhs.is_note_url(url))

    def _cached_bot_username(self) -> str:
        if self.core is not None:
            return str(getattr(self.core, "_bot_username_cache", "") or "").strip().lstrip("@")
        return ""

    def build_article_url(self, url: str, *, bot_username: str = "", prefetch: bool = True) -> str | None:
        """Return Mini App `t.me/...` or `{public_url}/read/{aid}` link when `public_url` is configured."""
        if not self.public_url or not url:
            return None
        kind = self.reader_kind(url)
        if kind is None:
            return None
        if kind == "fetch":
            try:
                key = articles.normalize_url(url)
            except ValueError:
                return None
        else:
            # Official Account & general web pages keep exact URL (preserving scheme & `#rd` fragment)
            key = url.strip()
        aid = self.store.article_id(key)
        if prefetch and kind == "fetch":
            self._prefetch(key)
        bot_clean = (bot_username or self._cached_bot_username()).strip().lstrip("@")
        if self.web_app_name and bot_clean:
            return f"https://t.me/{bot_clean}/{quote(self.web_app_name)}?startapp=r_{aid}"
        return f"{self.public_url}/read/{aid}"

    def reader_page_url(self, url: str | None, *, back: bool = False, bot_username: str = "") -> str:
        """Mini App reader URL for opening a link from an already-open Mini App (Moments, History)."""
        if not url:
            return ""
        kind = self.reader_kind(url)
        if kind is None:
            return ""
        if back:
            if self.supports_same_origin_reader(url):
                try:
                    key = articles.normalize_url(url)
                except ValueError:
                    return ""
                aid = self.store.article_id(key)
                return f"{self.prefix}/read/{aid}?back=1"
            bot_clean = (bot_username or self._cached_bot_username()).strip().lstrip("@")
            if self.web_app_name and bot_clean:
                return self.build_article_url(url, bot_username=bot_clean, prefetch=False) or ""
            aid = self.store.article_id(url.strip())
            return f"{self.prefix}/read/{aid}?back=1"
        if kind == "fetch":
            try:
                key = articles.normalize_url(url)
            except ValueError:
                return ""
        else:
            key = url.strip()
        aid = self.store.article_id(key)
        return f"{self.prefix}/read/{aid}"

    def reader_links_for_urls(self, urls: Iterable[str], *, back: bool = False, bot_username: str = "") -> dict[str, str]:
        out: dict[str, str] = {}
        for raw in urls:
            u = (raw or "").strip()
            if not u or u in out:
                continue
            if rurl := self.reader_page_url(u, back=back, bot_username=bot_username):
                out[u] = rurl
        return out

    def _prefetch(self, url: str) -> None:
        """Pre-fetch a social note/video in background while share tokens (`xsec_token`) are fresh."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        if self.article_cache.get(url) is None and url not in self._article_fetches:
            t = asyncio.create_task(self._load_article(url))
            self._prefetch_tasks.add(t)
            t.add_done_callback(self._prefetch_tasks.discard)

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

    def build_contact_url(
        self,
        wx_id: str,
        *,
        tab: str = "",
        bot_username: str = "",
        signed: bool = False,
    ) -> str | None:
        if self.contacts is None or not self.public_url or not wx_id:
            return None
        return self.contacts.contact_link(
            wx_id,
            tab=tab,
            bot_username=bot_username,
            signed=signed,
        )

    def build_directory_url(
        self,
        *,
        tab: str = "main",
        bot_username: str = "",
        signed: bool = False,
    ) -> str | None:
        if self.directory is None or not self.public_url:
            return None
        return self.directory.directory_link(
            tab=tab,
            bot_username=bot_username,
            signed=signed,
        )

    def miniapp_keyboard_urls(self) -> tuple[str, str] | None:
        """Return permanent signed HTTPS `(moments_url, directory_url)` for Bot Reply Keyboard WebView buttons.

        Telegram's `KeyboardButtonSimpleWebView` (`messages.RequestSimpleWebView`) never passes `initData`
        (`tgWebAppData`), so the persistent reply-keyboard URLs carry non-expiring HMAC signatures keyed by
        `bot_token` (only ever sent in the paired owner's private chat).
        """
        if not self.public_url or not self.public_url.lower().startswith("https://"):
            return None
        if self.moments is None or self.directory is None:
            return None
        bot_token = self.moments.bot_token
        if not bot_token:
            return None
        store = getattr(self.core, "store", None)
        salt_fn = getattr(store, "get_webview_sig_salt", None)
        salt = str(salt_fn() or "") if callable(salt_fn) else ""
        m_sig = make_moments_sig("feed", bot_token, expires_in=None, salt=salt)
        d_sig = make_directory_sig("main", bot_token, expires_in=None, salt=salt)
        return (
            f"{self.public_url}/moments/feed?sig={m_sig}",
            f"{self.public_url}/directory/main?sig={d_sig}",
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
        for t in list(self._prefetch_tasks):
            if not t.done():
                t.cancel()
        if self._prefetch_tasks:
            with contextlib.suppress(Exception):
                await asyncio.gather(*list(self._prefetch_tasks), return_exceptions=True)
            self._prefetch_tasks.clear()
        await self.article_fetcher.close()
        if self.history is not None:
            await self.history.close()
        if self.moments is not None:
            await self.moments.close()
        if self.contacts is not None:
            await self.contacts.close()
        if self._runner is not None:
            runner, self._runner = self._runner, None
            self._site = None
            await runner.cleanup()

    async def _handle_healthz(self, _request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def _handle_root_dispatch(self, request: web.Request) -> web.Response:
        start_param = (request.query.get("tgWebAppStartParam") or request.query.get("startapp") or "").strip()
        if start_param.startswith("r_") and _ID_RE.fullmatch(start_param[2:]):
            raise web.HTTPFound(f"{self.prefix}/read/{start_param[2:]}")
        if start_param.startswith("h_") and _ID_RE.fullmatch(start_param[2:]):
            raise web.HTTPFound(f"{self.prefix}/history/{start_param[2:]}")
        if start_param.startswith(MOMENTS_PREFIX) and self.moments is not None:
            return self.moments.render_shell(start_param[len(MOMENTS_PREFIX) :])
        if start_param.startswith(CONTACT_PREFIX) and self.contacts is not None:
            return self.contacts.render_shell(start_param[len(CONTACT_PREFIX) :])
        if start_param.startswith(DIRECTORY_PREFIX) and self.directory is not None:
            return self.directory.render_shell(start_param[len(DIRECTORY_PREFIX) :])
        doc = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Reader</title><script src="https://telegram.org/js/telegram-web-app.js"></script></head><body><script>
const sp = (window.Telegram && Telegram.WebApp && Telegram.WebApp.initDataUnsafe && Telegram.WebApp.initDataUnsafe.start_param) || "";
if (sp.startsWith("r_")) location.replace("/read/" + encodeURIComponent(sp.slice(2)));
else if (sp.startsWith("h_")) location.replace("/history/" + encodeURIComponent(sp.slice(2)));
else if (sp.startsWith("m_")) location.replace("/moments/" + encodeURIComponent(sp.slice(2)) + location.hash);
else if (sp.startsWith("c_")) location.replace("/contact/" + encodeURIComponent(sp.slice(2)) + location.hash);
else if (sp.startsWith("d_")) location.replace("/directory/" + encodeURIComponent(sp.slice(2)) + location.hash);
</script><p style="font-family:sans-serif;text-align:center;color:#888;padding:32px">wechat-linux-tg Reader</p></body></html>"""
        return web.Response(text=doc, content_type="text/html", charset="utf-8", headers=_COMMON_HEADERS)

    def _allow_article_retry(self, aid: str, url: str) -> bool:
        if url in self._article_fetches:
            return False
        now = time.monotonic()
        last = self._article_retry_at.get(aid, 0.0)
        if last and (now - last) < _ARTICLE_RETRY_COOLDOWN:
            return False
        self._article_retry_at[aid] = now
        self._article_retry_at.move_to_end(aid)
        while len(self._article_retry_at) > _ARTICLE_RETRY_TRACK_MAX:
            self._article_retry_at.popitem(last=False)
        return True

    async def _load_article(self, url: str, *, force_refresh: bool = False) -> articles.Article | articles.ArticleError:
        if force_refresh and url not in self._article_fetches:
            self.article_cache.delete(url)
            with contextlib.suppress(Exception):
                self.store.delete_cached_article(url)
        else:
            cached = self.article_cache.get(url)
            if cached is not None:
                return cached
            stored = self.store.get_cached_article(url)
            if stored is not None:
                legacy = _legacy_json_to_article(url, stored)
                art = legacy or articles.Article(
                    url=str(stored.get("url") or url),
                    title=str(stored.get("title") or ""),
                    account=str(stored.get("account") or ""),
                    author=str(stored.get("author") or ""),
                    published=int(stored.get("published") or 0),
                    cover=str(stored.get("cover") or ""),
                    description=str(stored.get("description") or ""),
                    content=str(stored.get("content") or ""),
                )
                self.article_cache.put(url, art)
                return art
            # Check direct video URLs that require zero HTTP roundtrips (e.g. canonical Douyin/Bilibili URLs)
            if dy_vid := douyin.video_id(url):
                art_dy = douyin.article_for(dy_vid, url)
                self.article_cache.put(url, art_dy)
                return art_dy
            b_vid, b_page = bilibili.video_ref(url)
            if b_vid:
                art_bi = bilibili.article_for(b_vid, b_page)
                self.article_cache.put(url, art_bi)
                return art_bi

        task = self._article_fetches.get(url)
        if task is None:
            task = asyncio.create_task(self._fetch_article(url))
            self._article_fetches[url] = task
            task.add_done_callback(lambda _t: self._article_fetches.pop(url, None))
        return await asyncio.shield(task)

    async def _fetch_article(self, url: str) -> articles.Article | articles.ArticleError:
        try:
            with articles.use_fetcher(self.article_fetcher):
                result: articles.Article | articles.ArticleError = await articles.fetch_article(url)
        except articles.ArticleError as exc:
            log.info("Reader could not load %s: [%s] %s", url, exc.code, exc)
            result = exc
        except Exception as exc:
            log.exception("Reader fetch of %s failed", url)
            result = articles.ArticleError(f"加载失败（{type(exc).__name__}）")
        self.article_cache.put(url, result)
        if isinstance(result, articles.Article):
            payload = {
                "url": result.url,
                "title": result.title,
                "account": result.account,
                "author": result.author,
                "published": result.published,
                "cover": result.cover,
                "description": result.description,
                "content": result.content,
            }
            with contextlib.suppress(Exception):
                self.store.save_cached_article(url, payload)
                if result.url and result.url != url:
                    self.store.save_cached_article(result.url, payload)
        return result

    async def _handle_read(self, request: web.Request) -> web.Response:
        aid = request.match_info.get("aid", "")
        retry = request.query.get("retry", "") in ("1", "true", "yes")
        back = request.query.get("back", "") in ("1", "true", "yes")
        url = self.store.article_url(aid) if _ID_RE.fullmatch(aid) else None
        nonce = secrets.token_urlsafe(12)
        status = 200

        if not url or not url.startswith(("http://", "https://")):
            page = articles.render_page(None, error="文章链接已失效", nonce=nonce)
            status = 404
        elif self.reader_kind(url) in ("link", None):
            page = articles.render_redirect_page(url, reason="正在打开链接…", nonce=nonce, open_label="立即打开")
        else:
            retry_url = f"{self.prefix}/read/{aid}?retry=1" + ("&back=1" if back else "")
            effective_retry = retry and self._allow_article_retry(aid, url)
            result = await self._load_article(url, force_refresh=effective_retry)
            if isinstance(result, articles.Article):
                page = douyin.render_player(result, nonce=nonce) or bilibili.render_player(result, nonce=nonce)
                if page is None:
                    page = articles.render_page(result, nonce=nonce, retry_url=retry_url)
            elif result.fallback_original and not back:
                page = articles.render_redirect_page(url, reason=str(result), retry_url=retry_url, nonce=nonce)
                status = 200
            else:
                page = articles.render_page(
                    None,
                    error=str(result),
                    source_url=url,
                    nonce=nonce,
                    retry_url=retry_url,
                )
                status = 200 if result.fallback_original else 502

        headers = {
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": (
                "default-src 'none'; img-src https: data:; media-src https:; font-src https: data:; "
                f"frame-src 'none'; style-src 'unsafe-inline'; script-src 'nonce-{nonce}'; "
                f"base-uri 'none'; form-action 'none'; {_MINIAPP_FRAME_ANCESTORS}"
            ),
        }
        return web.Response(text=page, status=status, content_type="text/html", charset="utf-8", headers=headers)

    async def _handle_history(self, request: web.Request) -> web.Response:
        hid = request.match_info.get("hid", "")
        if not _ID_RE.fullmatch(hid):
            return web.Response(status=404, text="Not Found")
        ch = self.store.get_chat_history(hid)
        if ch is None:
            return web.Response(status=404, text="History Not Found")
        raw_html = render_chat_history_html(ch)
        return web.Response(body=raw_html, content_type="text/html", charset="utf-8", headers=_COMMON_HEADERS)
