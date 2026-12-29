"""Social link cleaner, short-link resolver, and pre-fetcher (Xiaohongshu, Douyin, Bilibili).

Features:
- Strips tracking query parameters (`utm_*`, `spm_id_from`, `vd_source`, `share_source`, etc.)
  while preserving functional tokens (`xsec_token`, WeChat MP `sn`/`mid`/`__biz`, Bilibili `p`).
- Resolves `b23.tv` / `bili2233.cn` and `v.douyin.com` short share links via redirect headers only
  (allowlist-checked, zero full-page download) into canonical video URLs + official login-free embed URLs.
- Pre-fetches Xiaohongshu (`xhslink.com`, `xiaohongshu.com`, `rednote.com`) mobile note pages while
  `xsec_token` is fresh, extracting `window.__INITIAL_STATE__` text, author, non-expiring `xhscdn.com`
  HD image URLs, and H.264 MP4 stream URLs into `Store.save_cached_article`.
- Supports an independent `article_proxy` (`http://`, `https://`, `socks5://`, `socks5h://`).
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import re
from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import httpx

from .store import Store
from .webapp.net import _resolve_public_url, validate_public_url

log = logging.getLogger(__name__)

MOBILE_IOS_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
)
MAX_REDIRECT_HOPS = 5
MAX_NOTE_HTML_BYTES = 6 * 1024 * 1024

BILI_SHARE_HOSTS = ("bilibili.com", "b23.tv", "bili2233.cn")
BILI_SHORT_HOSTS = ("b23.tv", "bili2233.cn")
DOUYIN_SHARE_HOSTS = ("douyin.com", "iesdouyin.com")
XHS_SITE_HOSTS = ("xiaohongshu.com", "rednote.com")
XHS_NOTE_HOSTS = (*XHS_SITE_HOSTS, "xhslink.com", "xhslink.cn")

_TRACKING_PARAMS = frozenset({
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "spm_id_from", "vd_source", "from_spmid", "UniqueID", "unique_k",
    "share_source", "share_medium", "share_plat", "share_from", "share_tag",
    "share_session_id", "bbid", "ts", "timestamp", "apptime", "xhsshare",
    "appuid", "khid", "u_code", "iid", "did", "c_id", "isappinstalled",
    "from_source", "msource", "bsource", "seid",
})

_BILI_VIDEO_PATH_RE = re.compile(r"^/(?:s/)?video/(BV[0-9A-Za-z]{10}|av\d{1,20})/?$", re.IGNORECASE)
_BILI_SHORT_PATH_RE = re.compile(r"^/[0-9A-Za-z]{4,24}/?$")
_DOUYIN_VIDEO_PATH_RE = re.compile(r"^/(?:share/)?video/(\d{8,25})/?$")
_DOUYIN_ID_RE = re.compile(r"^\d{8,25}$")
_DOUYIN_SHORT_PATH_RE = re.compile(r"^/[0-9A-Za-z_-]{4,40}/?$")
_XHS_NOTE_PATH_RE = re.compile(r"^/(?:explore|discovery/item|user/profile/[0-9a-zA-Z]+)/([0-9a-f]{24})/?$")
_XHS_FILE_ID_RE = re.compile(r"^[0-9A-Za-z_./-]{8,200}$")
_XHS_STATE_RE = re.compile(r"window\.__INITIAL_STATE__\s*=\s*")
_XHS_UNDEFINED_RE = re.compile(r"([:\[,]\s*)undefined(?=\s*[,\]}])")
_XHS_TOPIC_RE = re.compile(r"#([^#\[\]\n]{1,40})\[话题\]#")
_XHS_EMOJI_CODE_RE = re.compile(r"\[[^\[\]\n]{1,10}R\]")
_SPACES_RE = re.compile(r"[ \t\u3000]{2,}")
_HTML_TITLE_RE = re.compile(r"<title[^>]*>([^<]{1,120})", re.IGNORECASE)
_OG_TITLE_RE = re.compile(
    r'<meta[^>]+(?:property|name)=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_OG_IMAGE_RE = re.compile(
    r'<meta[^>]+(?:property|name)=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)


def _safe_host(parts: Any) -> str:
    """Return lowercase hostname if URL has no credentials and standard HTTP(S) port, else `''`."""
    if parts.username is not None or parts.password is not None:
        return ""
    try:
        port = parts.port
    except ValueError:
        return ""
    if port not in (None, 80, 443):
        return ""
    host = (parts.hostname or "").strip().lower()
    if not host or any(ch.isspace() for ch in host):
        return ""
    return host


def on_host(host: str, *domains: str) -> bool:
    h = (host or "").lower().removeprefix("www.")
    return any(h == d or h.endswith("." + d) for d in domains)


def clean_tracking_url(url: str | None) -> str:
    """Normalize URL and strip noisy analytics/share tracking query parameters."""
    raw = html.unescape((url or "").strip())
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw
    if parts.scheme.lower() not in ("http", "https"):
        return raw
    host = _safe_host(parts)
    if not host:
        return raw

    # Canonicalize full Bilibili / Douyin video URLs immediately
    bvid, bpage = bili_video_ref(raw)
    if bvid:
        return bili_canonical_url(bvid, bpage)
    dy_id = douyin_video_id(raw)
    if dy_id:
        return douyin_canonical_url(dy_id)

    kept_pairs = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k not in _TRACKING_PARAMS and not k.lower().startswith("utm_")
    ]
    clean_query = urlencode(kept_pairs, doseq=True)
    scheme = "https" if parts.scheme.lower() == "https" or on_host(host, *BILI_SHARE_HOSTS, *DOUYIN_SHARE_HOSTS, *XHS_NOTE_HOSTS) else "http"
    return urlunsplit((scheme, host, parts.path, clean_query, ""))


# --- Bilibili -------------------------------------------------------------
def bili_video_ref(url: str | None) -> tuple[str, int]:
    """Return `('BV...' | 'av...', page)` for a Bilibili video URL, else `('', 0)`."""
    try:
        parts = urlsplit((url or "").strip())
    except ValueError:
        return "", 0
    host = _safe_host(parts)
    if parts.scheme.lower() not in ("http", "https") or not host or not on_host(host, "bilibili.com"):
        return "", 0
    m = _BILI_VIDEO_PATH_RE.match(parts.path)
    if not m:
        return "", 0
    vid = m.group(1)
    vid = ("BV" + vid[2:]) if vid[:2].upper() == "BV" else ("av" + vid[2:])
    try:
        page = int((parse_qs(parts.query).get("p") or ["1"])[0])
    except ValueError:
        page = 1
    return vid, (page if 1 <= page <= 999 else 1)


def is_bili_short_url(url: str | None) -> bool:
    try:
        parts = urlsplit((url or "").strip())
    except ValueError:
        return False
    return (
        parts.scheme.lower() in ("http", "https")
        and _safe_host(parts) in BILI_SHORT_HOSTS
        and bool(_BILI_SHORT_PATH_RE.match(parts.path))
    )


def is_bili_video_url(url: str | None) -> bool:
    return is_bili_short_url(url) or bool(bili_video_ref(url)[0])


def bili_canonical_url(vid: str, page: int = 1) -> str:
    return f"https://www.bilibili.com/video/{vid}" + (f"?p={page}" if page > 1 else "")


def bili_embed_url(vid: str, page: int = 1) -> str:
    if re.fullmatch(r"BV[0-9A-Za-z]{10}", vid or ""):
        ident = f"bvid={vid}"
    elif re.fullmatch(r"av\d{1,20}", vid or ""):
        ident = f"aid={vid[2:]}"
    else:
        return ""
    return f"https://player.bilibili.com/player.html?{ident}&p={int(page)}&autoplay=0&danmaku=0&high_quality=1"


# --- Douyin ---------------------------------------------------------------
def douyin_video_id(url: str | None) -> str:
    """Return numeric video id from a Douyin video URL (`/video/<id>` or `?modal_id=<id>`), else `''`."""
    try:
        parts = urlsplit((url or "").strip())
    except ValueError:
        return ""
    host = _safe_host(parts)
    if parts.scheme.lower() not in ("http", "https") or not host or not on_host(host, *DOUYIN_SHARE_HOSTS):
        return ""
    if m := _DOUYIN_VIDEO_PATH_RE.match(parts.path):
        return m.group(1)
    modal = (parse_qs(parts.query).get("modal_id") or [""])[0]
    return modal if _DOUYIN_ID_RE.match(modal) else ""


def is_douyin_short_url(url: str | None) -> bool:
    try:
        parts = urlsplit((url or "").strip())
    except ValueError:
        return False
    return (
        parts.scheme.lower() in ("http", "https")
        and _safe_host(parts) == "v.douyin.com"
        and bool(_DOUYIN_SHORT_PATH_RE.match(parts.path))
    )


def is_douyin_video_url(url: str | None) -> bool:
    return is_douyin_short_url(url) or bool(douyin_video_id(url))


def douyin_canonical_url(vid: str) -> str:
    return f"https://www.douyin.com/video/{vid}"


def douyin_embed_url(vid: str) -> str:
    if not _DOUYIN_ID_RE.match(vid or ""):
        return ""
    return f"https://open.douyin.com/player/video?vid={vid}&autoplay=0&width=100vw&height=100vh"


# --- Xiaohongshu (RedNote) ------------------------------------------------
def is_xhs_note_url(url: str | None) -> bool:
    raw = (url or "").strip()
    try:
        parts = urlsplit(raw)
    except ValueError:
        return False
    if parts.scheme.lower() not in ("http", "https"):
        return False
    host = _safe_host(parts)
    if not host:
        return False
    if on_host(host, "xhslink.com", "xhslink.cn"):
        return len(parts.path.strip("/")) >= 3
    return on_host(host, *XHS_SITE_HOSTS) and bool(_XHS_NOTE_PATH_RE.match(parts.path))


def clean_xhs_text(text: str | None) -> str:
    cleaned = _XHS_TOPIC_RE.sub(lambda m: f"#{m.group(1)} ", text or "")
    cleaned = _XHS_EMOJI_CODE_RE.sub("", cleaned)
    lines = (_SPACES_RE.sub(" ", ln).strip() for ln in cleaned.replace("\r\n", "\n").split("\n"))
    return "\n".join(lines).strip()


def _xhs_non_expiring_image(img_obj: dict[str, Any]) -> str:
    file_id = str(img_obj.get("traceId") or img_obj.get("fileId") or "").strip().lstrip("/")
    if file_id and _XHS_FILE_ID_RE.match(file_id) and ".." not in file_id:
        return f"https://sns-na-i2.xhscdn.com/{file_id}?imageView2/2/w/1080/format/jpg"
    for key in ("urlDefault", "urlPre", "url"):
        raw = str(img_obj.get(key) or "").strip()
        if raw.startswith("//"):
            raw = "https:" + raw
        if raw.startswith(("http://", "https://")):
            try:
                p = urlsplit(raw)
                h = _safe_host(p)
                if h and on_host(h, "xhscdn.com"):
                    return urlunsplit(("https", h, p.path, p.query, ""))
            except ValueError:
                continue
    return ""


def _xhs_video_urls(video_obj: dict[str, Any]) -> list[str]:
    urls: list[str] = []
    media_v2 = video_obj.get("mediaV2")
    if isinstance(media_v2, str):
        try:
            media_v2 = json.loads(media_v2)
        except ValueError:
            media_v2 = None

    for media in (video_obj.get("media"), media_v2):
        streams = (media or {}).get("stream") if isinstance(media, dict) else None
        if not isinstance(streams, dict):
            continue
        for codec in ("h264", "h265", "av1"):
            for s in streams.get(codec) or ():
                if not isinstance(s, dict):
                    continue
                backups = s.get("backupUrls") or s.get("backup_urls") or []
                master = s.get("masterUrl") or s.get("master_url") or ""
                for candidate in (*backups, master):
                    u = str(candidate or "").strip()
                    if u.startswith("//"):
                        u = "https:" + u
                    if u.startswith(("http://", "https://")) and u not in urls:
                        urls.append(u)
    return urls


def extract_xhs_initial_state(page_html: str) -> dict[str, Any] | None:
    m = _XHS_STATE_RE.search(page_html or "")
    if not m:
        return None
    end = page_html.find("</script>", m.end())
    raw = page_html[m.end() : end if end > 0 else None].strip().rstrip(";")
    if "undefined" in raw:
        raw = _XHS_UNDEFINED_RE.sub(r"\1null", raw)
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def parse_xhs_note_html(page_html: str, final_url: str) -> dict[str, Any] | None:
    """Parse an XHS note HTML document into a cached article payload."""
    state = extract_xhs_initial_state(page_html)
    note: dict[str, Any] | None = None
    if state is not None:
        nd = ((state.get("noteData") or {}).get("data") or {}).get("noteData")
        if isinstance(nd, dict) and (nd.get("noteId") or nd.get("title") or nd.get("desc")):
            note = nd
        else:
            detail_map = ((state.get("note") or {}).get("noteDetailMap") or {})
            if isinstance(detail_map, dict):
                for entry in detail_map.values():
                    cand = (entry or {}).get("note") if isinstance(entry, dict) else None
                    if isinstance(cand, dict) and (cand.get("noteId") or cand.get("title") or cand.get("desc")):
                        note = cand
                        break

    if note is None:
        # Fallback to basic OpenGraph tags if JS state was stripped
        og_t = _OG_TITLE_RE.search(page_html[:65536])
        og_i = _OG_IMAGE_RE.search(page_html[:65536])
        if not og_t:
            return None
        title = html.unescape(og_t.group(1)).removesuffix(" - 小红书").strip()
        cover = html.unescape(og_i.group(1)).strip() if og_i else ""
        return {
            "url": final_url,
            "title": title or "小红书笔记",
            "account": "小红书",
            "author": "",
            "published": 0,
            "cover": cover,
            "description": "",
            "content": json.dumps({"kind": "xhs", "images": [cover] if cover else [], "videos": [], "body": ""}, ensure_ascii=False),
        }

    user = note.get("user") if isinstance(note.get("user"), dict) else {}
    author = str(user.get("nickname") or user.get("nickName") or "").strip()
    raw_title = clean_xhs_text(str(note.get("title") or ""))
    body_text = clean_xhs_text(str(note.get("desc") or ""))
    title = raw_title or (body_text.splitlines()[0][:60] if body_text else "") or (f"{author}的小红书笔记" if author else "小红书笔记")

    images: list[str] = []
    for img_item in note.get("imageList") or ():
        if isinstance(img_item, dict):
            u = _xhs_non_expiring_image(img_item)
            if u and u not in images:
                images.append(u)

    video_obj = note.get("video") if isinstance(note.get("video"), dict) else {}
    videos = _xhs_video_urls(video_obj) if video_obj else []
    cover = images[0] if images else ""

    structured = {
        "kind": "xhs",
        "media_kind": "video" if videos else ("images" if images else "text"),
        "images": images[:18],
        "videos": videos[:4],
        "body": body_text,
        "author": author,
    }
    return {
        "url": clean_tracking_url(final_url) or final_url,
        "title": title,
        "account": "小红书",
        "author": author,
        "published": int(int(note.get("time") or 0) // 1000) if str(note.get("time") or "").isdigit() else 0,
        "cover": cover,
        "description": body_text[:400],
        "content": json.dumps(structured, ensure_ascii=False),
    }


class SocialLinkFetcher:
    """Resolves short share URLs and pre-fetches Xiaohongshu/Douyin/Bilibili metadata."""

    def __init__(
        self,
        store: Store,
        *,
        article_proxy: str = "",
        http_client: httpx.AsyncClient | None = None,
        timeout: float = 10.0,
    ) -> None:
        self.store = store
        self.article_proxy = (article_proxy or "").strip()
        self._external_http = http_client is not None
        self._http = http_client
        self._timeout = timeout
        self._sem = asyncio.Semaphore(2)

    def _ensure_http(self) -> httpx.AsyncClient:
        if self._http is None:
            kw: dict[str, Any] = {
                "follow_redirects": False,
                "timeout": httpx.Timeout(self._timeout, connect=6.0),
                "headers": {"User-Agent": MOBILE_IOS_UA},
            }
            if self.article_proxy:
                kw["proxy"] = self.article_proxy
            self._http = httpx.AsyncClient(**kw)
        return self._http

    async def close(self) -> None:
        if self._http is not None and not self._external_http:
            client, self._http = self._http, None
            await client.aclose()

    async def _resolve_allowed_redirects(
        self,
        start_url: str,
        *,
        allowed_hosts: tuple[str, ...],
        stop_when: Any = None,
        fetch_body: bool = False,
    ) -> tuple[str, str]:
        """Follow up to `MAX_REDIRECT_HOPS` redirects strictly within `allowed_hosts` with SSRF & byte-cap guards."""
        http = self._ensure_http()
        cur = start_url
        for _ in range(MAX_REDIRECT_HOPS + 1):
            parts = urlsplit(cur)
            host = _safe_host(parts)
            if parts.scheme.lower() not in ("http", "https") or not host or not on_host(host, *allowed_hosts):
                raise ValueError(f"Disallowed redirect host: {host!r}")
            if self._external_http:
                _, ssrf_err, _ = validate_public_url(cur)
            else:
                _, ssrf_err, _ = await _resolve_public_url(cur, via_proxy=bool(self.article_proxy))
            if ssrf_err:
                raise ValueError(f"SSRF-blocked URL: {ssrf_err}")
            if callable(stop_when) and stop_when(cur) and not fetch_body:
                return cur, ""

            async with http.stream(
                "GET",
                cur,
                headers={"User-Agent": MOBILE_IOS_UA},
                follow_redirects=False,
            ) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = (resp.headers.get("Location") or "").strip()
                    if not loc:
                        break
                    cur = urljoin(cur, loc)
                    if callable(stop_when) and stop_when(cur) and not fetch_body:
                        next_parts = urlsplit(cur)
                        next_host = _safe_host(next_parts)
                        if (
                            next_parts.scheme.lower() not in ("http", "https")
                            or not next_host
                            or not on_host(next_host, *allowed_hosts)
                        ):
                            raise ValueError(f"Disallowed redirect host: {next_host!r}")
                        return cur, ""
                    continue

                if resp.status_code >= 400:
                    return cur, ""
                final_url = str(resp.url or cur)
                if not fetch_body:
                    return final_url, ""
                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    if not chunk:
                        continue
                    remain = MAX_NOTE_HTML_BYTES - len(buf)
                    if remain <= 0:
                        break
                    buf.extend(chunk[:remain])
                    if len(buf) >= MAX_NOTE_HTML_BYTES:
                        break
                charset = resp.charset_encoding or "utf-8"
                try:
                    body = buf.decode(charset, errors="replace")
                except LookupError:
                    body = buf.decode("utf-8", errors="replace")
                return final_url, body

        return cur, ""

    async def enrich_link(self, raw_url: str) -> dict[str, Any] | None:
        """Resolve short links & pre-fetch XHS/Douyin/Bilibili metadata into `article_cache`."""
        cleaned = clean_tracking_url(raw_url)
        if not cleaned or not cleaned.startswith(("http://", "https://")):
            return None

        cached = self.store.get_cached_article(cleaned)
        if cached is not None:
            return cached

        async with self._sem:
            try:
                if is_xhs_note_url(cleaned):
                    final_url, html_body = await self._resolve_allowed_redirects(
                        cleaned,
                        allowed_hosts=XHS_NOTE_HOSTS,
                        fetch_body=True,
                    )
                    if not html_body:
                        return None
                    parsed = parse_xhs_note_html(html_body, final_url)
                    if parsed is not None:
                        self.store.save_cached_article(cleaned, parsed)
                        if parsed["url"] != cleaned:
                            self.store.save_cached_article(parsed["url"], parsed)
                    return parsed

                if is_douyin_video_url(cleaned):
                    vid = douyin_video_id(cleaned)
                    if not vid and is_douyin_short_url(cleaned):
                        final_url, _ = await self._resolve_allowed_redirects(
                            cleaned,
                            allowed_hosts=DOUYIN_SHARE_HOSTS,
                            stop_when=lambda u: bool(douyin_video_id(u)),
                            fetch_body=False,
                        )
                        vid = douyin_video_id(final_url)
                    if not vid:
                        return None
                    canon = douyin_canonical_url(vid)
                    data = {
                        "url": canon,
                        "title": "抖音视频",
                        "account": "抖音",
                        "author": "",
                        "published": 0,
                        "cover": "",
                        "description": "",
                        "content": json.dumps({"kind": "douyin", "vid": vid, "embed": douyin_embed_url(vid)}),
                    }
                    self.store.save_cached_article(cleaned, data)
                    if canon != cleaned:
                        self.store.save_cached_article(canon, data)
                    return data

                if is_bili_video_url(cleaned):
                    vid, page = bili_video_ref(cleaned)
                    if not vid and is_bili_short_url(cleaned):
                        final_url, _ = await self._resolve_allowed_redirects(
                            cleaned,
                            allowed_hosts=BILI_SHARE_HOSTS,
                            stop_when=lambda u: bool(bili_video_ref(u)[0]),
                            fetch_body=False,
                        )
                        vid, page = bili_video_ref(final_url)
                    if not vid:
                        return None
                    canon = bili_canonical_url(vid, page)
                    data = {
                        "url": canon,
                        "title": "哔哩哔哩视频",
                        "account": "哔哩哔哩",
                        "author": "",
                        "published": 0,
                        "cover": "",
                        "description": "",
                        "content": json.dumps({"kind": "bilibili", "vid": vid, "page": page, "embed": bili_embed_url(vid, page)}),
                    }
                    self.store.save_cached_article(cleaned, data)
                    if canon != cleaned:
                        self.store.save_cached_article(canon, data)
                    return data
            except Exception as exc:
                log.debug("Social link enrichment skipped for %s: %s", cleaned, exc)
                return None

        return None
