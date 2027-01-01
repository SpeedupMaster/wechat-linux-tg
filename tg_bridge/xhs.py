"""Xiaohongshu (RedNote) notes for the built-in reader.

The mobile note page (what an iPhone gets for a share link with its xsec_token) embeds the whole note in
`window.__INITIAL_STATE__`: text, image file ids and MP4 streams. We turn that into the same `Article` the
WeChat reader renders, using URL forms that do not expire, so a cached note keeps working after the share
link's token has:

* images / video cover: https://sns-na-i2.xhscdn.com/<fileId> (refuses foreign Referers, fine without one;
  the reader page sends none),
* video: the unsigned `sns-bak-v*` backup streams (no Referer check), then the signed master URL.
"""
from __future__ import annotations

import asyncio
import html
import io
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from .article import (
    MAX_PAGE_BYTES,
    MAX_REDIRECTS,
    USER_AGENT,
    Article,
    ArticleError,
    _clean_https_host,
    normalize_url,
)
from .mem import maybe_trim_memory


@dataclass
class XhsMedia:
    """In-memory or temp-file-spooled media payload downloaded from Xiaohongshu CDN."""

    data: bytes
    mime: str
    filename: str
    path: str | None = None

    @property
    def size(self) -> int:
        if self.path is not None:
            try:
                return os.path.getsize(self.path)
            except OSError:
                return 0
        return len(self.data)

    def read(self) -> bytes:
        if self.path is not None:
            return Path(self.path).read_bytes()
        return self.data

    def tg_file(self) -> io.BytesIO | Path:
        if self.path is not None:
            return Path(self.path)
        bio = io.BytesIO(self.data)
        bio.name = self.filename
        return bio

    def close(self) -> None:
        if self.path is not None:
            p = self.path
            self.path = None
            shutil.rmtree(os.path.dirname(p), ignore_errors=True)
        self.data = b""


Media = XhsMedia

# rednote.com is the international domain; overseas visitors may be sent there with the same note paths
SITE_HOSTS = ("xiaohongshu.com", "rednote.com")
NOTE_HOSTS = (*SITE_HOSTS, "xhslink.com", "xhslink.cn")
IMAGE_BASE = "https://sns-na-i2.xhscdn.com/"
IMAGE_BASE_HOST = "sns-na-i2.xhscdn.com"
IMAGE_MIRROR_HOSTS: tuple[str, ...] = (
    "sns-img-qc.xhscdn.com",
    "sns-img-hw.xhscdn.com",
    "sns-img-bd.xhscdn.com",
)
_HOST_COOLDOWN_SEC = 180.0
_HOST_COOLDOWN: dict[str, float] = {}
_CONNECT_TIMEOUT_SEC = 6.0
_NOTE_PATH_RE = re.compile(r"^/(?:explore|discovery/item|user/profile/[0-9a-zA-Z]+)/([0-9a-f]{24})/?$")
_FILE_ID_RE = re.compile(r"^[0-9A-Za-z_./-]{8,200}$")
_STATE_RE = re.compile(r"window\.__INITIAL_STATE__\s*=\s*")
_UNDEFINED_RE = re.compile(r"([:\[,]\s*)undefined(?=\s*[,\]}])")
_TOPIC_RE = re.compile(r"#([^#\[\]\n]{1,40})\[话题\]#")
_EMOJI_CODE_RE = re.compile(r"\[[^\[\]\n]{1,10}R\]")
_SPACES_RE = re.compile(r"[ \t　]{2,}")
_HASHTAG_RE = re.compile(r"#[^\s#]+")
_VIDEO_KEY_RE = re.compile(r"^[0-9A-Za-z_-]+(?:/[0-9A-Za-z_-]+)*$")
VIDEO_ORIGIN_BASE = "https://sns-video-bd.xhscdn.com/"
_FALLBACK = "小红书限制了服务器访问，正在打开原笔记…"
_TITLE_RE = re.compile(r"<title[^>]*>([^<]{0,80})", re.I)
MAX_DIRECT_IMAGES = 10
MAX_IMAGE_BYTES = 10 * 1024 * 1024
_SPOOL_MEDIA_BYTES = 2 * 1024 * 1024
log = logging.getLogger(__name__)


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _on_host(host: str, *domains: str) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def is_note_url(url: str | None) -> bool:
    """xhslink.com / xhslink.cn share links and xiaohongshu.com note pages."""
    url = (url or "").strip()
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme.lower() not in ("http", "https"):
        return False
    host = _clean_https_host(parts)
    if not host:
        return False
    if _on_host(host, "xhslink.com", "xhslink.cn"):
        return len(parts.path.strip("/")) >= 3
    return _on_host(host, *SITE_HOSTS) and bool(_NOTE_PATH_RE.match(parts.path))


def clean_text(text: str) -> str:
    """`#话题[话题]#` -> `#话题`, and drop `[笑哭R]`-style sticker codes the web cannot show."""
    text = _TOPIC_RE.sub(lambda m: f"#{m.group(1)} ", text or "")
    text = _EMOJI_CODE_RE.sub("", text)
    lines = (_SPACES_RE.sub(" ", line).strip() for line in text.replace("\r\n", "\n").split("\n"))
    return "\n".join(lines).strip()


def _image_url(file_id: str, width: int = 1080) -> str:
    file_id = (file_id or "").strip().lstrip("/")
    if not _FILE_ID_RE.match(file_id) or ".." in file_id:
        return ""
    return f"{IMAGE_BASE}{file_id}?imageView2/2/w/{width}/format/jpg"


def _https_media(url: str) -> str:
    raw = (url or "").strip()
    if raw.startswith("//"):
        raw = "https:" + raw
    try:
        parts = urlsplit(raw)
    except ValueError:
        return ""
    if parts.scheme.lower() not in ("http", "https"):
        return ""
    host = _clean_https_host(parts)
    if not host or not _on_host(host, "xhscdn.com"):
        return ""
    return urlunsplit(("https", host, parts.path, parts.query, ""))


def _extract_image_raw_urls(img: dict[str, Any]) -> list[str]:
    """Extract safe `xhscdn.com` fallback URLs from a Xiaohongshu `imageList` entry (highest quality first)."""
    urls: list[str] = []

    def _add(raw: Any) -> None:
        if not isinstance(raw, str):
            return
        safe = _https_media(raw)
        if safe and safe not in urls:
            urls.append(safe)

    _add(img.get("urlDefault"))
    _add(img.get("url"))
    info_list = img.get("infoList")
    if isinstance(info_list, list):
        preferred: list[str] = []
        secondary: list[str] = []
        for entry in info_list:
            if not isinstance(entry, dict):
                continue
            u = entry.get("url")
            if not isinstance(u, str):
                continue
            scene = str(entry.get("imageScene") or "").upper()
            if "PRV" in scene:
                secondary.append(u)
            else:
                preferred.append(u)
        for u in (*preferred, *secondary):
            _add(u)
    _add(img.get("urlPre"))
    return urls


def _mark_host_cooled(host: str) -> None:
    if host:
        _HOST_COOLDOWN[host] = time.monotonic() + _HOST_COOLDOWN_SEC


def _is_host_cooled(host: str, *, now: float | None = None) -> bool:
    exp = _HOST_COOLDOWN.get(host)
    if exp is None:
        return False
    ts = time.monotonic() if now is None else now
    if ts >= exp:
        _HOST_COOLDOWN.pop(host, None)
        return False
    return True


def _clear_host_cooled(host: str) -> None:
    _HOST_COOLDOWN.pop(host, None)


def image_candidate_urls(
    primary_url: str,
    extras: Sequence[str] = (),
    *,
    deprioritize_cooled: bool = False,
) -> list[str]:
    """Expand a Xiaohongshu image URL into deduplicated multi-host CDN candidates (`xhscdn.com` only)."""
    cands: list[str] = []

    def _add(raw: str) -> None:
        safe = _https_media(raw)
        if safe and safe not in cands:
            cands.append(safe)

    primary = _https_media(primary_url)
    if primary:
        _add(primary)
        parts = urlsplit(primary)
        if (parts.hostname or "").lower() == IMAGE_BASE_HOST and parts.path and parts.path != "/":
            # Try Tencent mirror first, then explicit page URLs (urlDefault/url), then remaining mirrors.
            _add(urlunsplit(("https", IMAGE_MIRROR_HOSTS[0], parts.path, parts.query, "")))
            for ex in extras:
                _add(ex)
            for mirror in IMAGE_MIRROR_HOSTS[1:]:
                _add(urlunsplit(("https", mirror, parts.path, parts.query, "")))
        else:
            for ex in extras:
                _add(ex)
    else:
        for ex in extras:
            _add(ex)

    if deprioritize_cooled and len(cands) > 1:
        now = time.monotonic()
        healthy = [u for u in cands if not _is_host_cooled(_host(u), now=now)]
        cooled = [u for u in cands if _is_host_cooled(_host(u), now=now)]
        if healthy and cooled:
            return healthy + cooled
    return cands


def _int(value: Any) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def extract_state(page: str) -> dict | None:
    m = _STATE_RE.search(page)
    if not m:
        return None
    end = page.find("</script>", m.end())
    raw = page[m.end():end if end > 0 else None].strip().rstrip(";")
    if "undefined" in raw:
        raw = _UNDEFINED_RE.sub(r"\1null", raw)
    try:
        state = json.loads(raw)
    except ValueError:
        return None
    finally:
        raw = ""
    return state if isinstance(state, dict) else None


def _find_note(state: dict) -> dict | None:
    # Mobile page: noteData.data.noteData; desktop page: note.noteDetailMap[<id>].note
    data = ((state.get("noteData") or {}).get("data") or {}).get("noteData")
    if isinstance(data, dict) and data.get("noteId"):
        return data
    for entry in ((state.get("note") or {}).get("noteDetailMap") or {}).values():
        note = (entry or {}).get("note") if isinstance(entry, dict) else None
        if isinstance(note, dict) and (note.get("noteId") or note.get("desc") or note.get("imageList")):
            return note
    return None


def _streams(video: dict) -> list[tuple[str, dict]]:
    """(codec, stream) pairs from media.stream (camelCase) and from mediaV2, a JSON string (snake_case).

    Which of the two carries the streams varies with the page variant a server is shown."""
    out: list[tuple[str, dict]] = []
    media_v2 = video.get("mediaV2")
    if isinstance(media_v2, str):
        try:
            media_v2 = json.loads(media_v2)
        except ValueError:
            media_v2 = None
    for media in (video.get("media"), media_v2):
        streams = (media or {}).get("stream") if isinstance(media, dict) else None
        if not isinstance(streams, dict):
            continue
        for codec in ("h264", "h265", "av1"):  # h264 plays everywhere; others only as later fallbacks
            out += [(codec, s) for s in streams.get(codec) or [] if isinstance(s, dict)]
    return out


def _video_sources(video: dict) -> list[str]:
    urls: list[str] = []
    for _, s in sorted(_streams(video), key=lambda cs: ("h264", "h265", "av1").index(cs[0])):
        for u in [*(s.get("backupUrls") or s.get("backup_urls") or []), s.get("masterUrl") or s.get("master_url") or ""]:
            if isinstance(u, str) and (u := _https_media(u)) and u not in urls:
                urls.append(u)
    # The untranscoded upload, served unsigned by the video CDN; last because it can be large or HEVC.
    key = str(((video.get("consumer") or {}) if isinstance(video.get("consumer"), dict) else {})
              .get("originVideoKey") or "").strip().lstrip("/")
    if _VIDEO_KEY_RE.match(key) and ".." not in key:
        urls.append(VIDEO_ORIGIN_BASE + key)
    return urls


def _video_size(video: dict) -> tuple[int, int]:
    for codec, s in _streams(video):
        if codec == "h264" and _int(s.get("width")) and _int(s.get("height")):
            return _int(s["width"]), _int(s["height"])
    return 0, 0


def _describe_video(video: dict | None) -> str:
    """What a video note's data held, for the log when no stream could be found."""
    if not isinstance(video, dict):
        return f"video={type(video).__name__}"
    media = video.get("media") if isinstance(video.get("media"), dict) else {}
    streams = media.get("stream") if isinstance(media.get("stream"), dict) else {}
    counts = ",".join(f"{k}:{len(x) if isinstance(x, list) else '?'}" for k, x in streams.items())
    return (f"keys={sorted(video)} media={sorted(media)} stream={{{counts}}} "
            f"mediaV2={type(video.get('mediaV2')).__name__}")


def parse_note(page: str, url: str) -> Article:
    state = extract_state(page)
    note = _find_note(state) if state else None
    if not note:
        raise ArticleError(_FALLBACK, code="xhs_no_note", fallback_original=True)
    desc = clean_text(str(note.get("desc") or ""))
    raw_title = clean_text(str(note.get("title") or ""))
    has_explicit_title = bool(raw_title)
    title = raw_title
    if not title:  # untitled (typical for videos): first line of the text, without its hashtags
        first = next((ln for ln in desc.split("\n") if ln.strip()), "")
        title = _SPACES_RE.sub(" ", _HASHTAG_RE.sub("", first)).strip() or first
    title = title.strip()[:80] or "小红书笔记"
    images = [img for img in note.get("imageList") or [] if isinstance(img, dict)]
    parts: list[str] = []
    cover = ""
    cover_fallbacks: list[str] = []
    media_kind = ""
    image_urls: list[str] = []
    image_fallbacks: list[tuple[str, ...]] = []
    video_urls: list[str] = []
    video_size = (0, 0)
    video = note.get("video") if isinstance(note.get("video"), dict) else None
    if str(note.get("type") or "") == "video" and video:
        sources = _video_sources(video)
        # imageList[0] is the cover; video.image.thumbnailFileid is often a sprite sheet of frames
        thumb = ((video.get("image") or {}).get("thumbnailFileid") or "")
        first_raws = _extract_image_raw_urls(images[0]) if images else []
        cover = (
            (_image_url(images[0].get("fileId") or "") if images else "")
            or _image_url(thumb)
            or (first_raws[0] if first_raws else "")
        )
        cover_fallbacks = [u for u in first_raws if u != cover]
        if not sources:
            log.info("Xiaohongshu video note without a playable stream (%s)", _describe_video(video))
            raise ArticleError(_FALLBACK, code="xhs_no_video", fallback_original=True)
        media_kind = "video"
        video_urls = list(sources)
        w, h = _video_size(video)
        video_size = (w, h)
        size = f' width="{w}" height="{h}"' if w and h else ""
        poster = f' poster="{html.escape(cover)}"' if cover else ""
        srcs = "".join(f'<source src="{html.escape(u)}" type="video/mp4">' for u in sources)
        parts.append(f'<div class="xhs-video"><video controls playsinline preload="metadata"{size}{poster}>'
                     f'{srcs}</video></div>')
    else:
        for img in images:
            raw_urls = _extract_image_raw_urls(img)
            src = _image_url(img.get("fileId") or img.get("traceId") or "") or (raw_urls[0] if raw_urls else "")
            if not src:
                continue
            if not cover:
                cover = src
                cover_fallbacks = [u for u in raw_urls if u != src]
            if src not in image_urls:
                image_urls.append(src)
                image_fallbacks.append(tuple(u for u in raw_urls if u != src))
            w, h = _int(img.get("width")), _int(img.get("height"))
            size = f' width="{w}" height="{h}"' if w and h else ""
            parts.append(f'<figure class="wx-pic"><img src="{html.escape(src)}" loading="lazy" '
                         f'referrerpolicy="no-referrer"{size}></figure>')
        if image_urls:
            media_kind = "images"
        if not parts and not desc:
            raise ArticleError(_FALLBACK, code="xhs_empty", fallback_original=True)
    if desc:
        parts.append("<p>" + html.escape(desc).replace("\n", "<br>") + "</p>")
    info = note.get("interactInfo") or {}
    stats = " · ".join(f"{icon} {info.get(key)}" for icon, key in (("❤️", "likedCount"), ("⭐", "collectedCount"),
                                                                    ("💬", "commentCount"))
                       if str(info.get(key) or "").strip() not in ("", "0"))
    if stats:
        parts.append(f'<p class="wx-media">{html.escape(stats)}</p>')
    user = note.get("user") or {}
    return Article(
        url=url,
        title=title,
        account=str(user.get("nickName") or user.get("nickname") or "").strip(),
        published=_int(note.get("time")) // 1000,
        cover=cover,
        description=desc,
        content="".join(parts),
        media_kind=media_kind,
        has_explicit_title=has_explicit_title,
        image_urls=tuple(image_urls),
        image_fallbacks=tuple(image_fallbacks),
        cover_fallbacks=tuple(cover_fallbacks),
        video_urls=tuple(video_urls),
        video_size=video_size,
    )


def _sniff_image_mime(head: bytes) -> tuple[str, str] | None:
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp", "webp"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif", "gif"
    return None


def _media_headers() -> dict[str, str]:
    return {"User-Agent": USER_AGENT, "Accept": "*/*"}


async def _open_cdn_stream(client: httpx.AsyncClient, url: str):
    """Follow up to 3 redirects strictly within `xhscdn.com` and yield `(url, resp)`."""
    current = _https_media(url)
    if not current:
        return None
    for _ in range(4):
        cm = client.stream("GET", current, headers=_media_headers())
        resp = await cm.__aenter__()
        if resp.is_redirect:
            loc = resp.headers.get("location", "")
            await cm.__aexit__(None, None, None)
            nxt = _https_media(urljoin(current, loc))
            if not nxt:
                return None
            current = nxt
            continue
        return cm, resp
    return None


_CONNECT_ERRORS = (httpx.ConnectTimeout, httpx.ConnectError, httpx.ProxyError)
_IMAGE_CONNECT_ABORT_THRESHOLD = 3


def _webp_to_jpeg_bytes(data: bytes) -> bytes | None:
    """Convert static WebP bytes to RGB JPEG so Telegram renders them as inline photos instead of stickers."""
    try:
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(data)) as img:
            if getattr(img, "is_animated", False) and int(getattr(img, "n_frames", 1) or 1) > 1:
                return None
            icc = img.info.get("icc_profile")
            transposed = ImageOps.exif_transpose(img)
            if transposed.mode in ("RGBA", "LA") or (transposed.mode == "P" and "transparency" in transposed.info):
                rgba = transposed.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[-1])
                rgb = bg
            else:
                rgb = transposed.convert("RGB")
            out = io.BytesIO()
            save_kw: dict[str, Any] = {"format": "JPEG", "quality": 92, "optimize": True}
            if icc:
                save_kw["icc_profile"] = icc
            rgb.save(out, **save_kw)
            return out.getvalue()
    except Exception:
        return None


def _format_http_error(err: httpx.HTTPError, url: str, *, via_proxy: bool = False) -> str:
    req = getattr(err, "request", None)
    req_url = getattr(req, "url", None)
    host = (getattr(req_url, "host", None) or _host(url) or "").lower()
    detail = str(err).strip()
    if not detail:
        if isinstance(err, httpx.ConnectTimeout):
            detail = "connect timed out"
        elif isinstance(err, httpx.ReadTimeout):
            detail = "read timed out"
        elif isinstance(err, httpx.WriteTimeout):
            detail = "write timed out"
        elif isinstance(err, httpx.PoolTimeout):
            detail = "pool timed out"
        elif isinstance(err, httpx.TimeoutException):
            detail = "timed out"
        elif isinstance(err, httpx.ProxyError):
            detail = "proxy connection failed"
        elif isinstance(err, httpx.ConnectError):
            detail = "connection failed"
        else:
            detail = "request failed"
    host_part = f" host={host}" if host else ""
    proxy_part = " (via proxy)" if via_proxy else ""
    return f"({type(err).__name__}){host_part}{proxy_part}: {detail}"


async def _download_image_once(
    url: str,
    *,
    max_bytes: int = MAX_IMAGE_BYTES,
    proxy: str = "",
    timeout: float = 20.0,
    client: httpx.AsyncClient | None = None,
    stem: str = "xhs-img",
    via_proxy: bool = False,
) -> tuple[Media | None, httpx.HTTPError | None]:
    safe_url = _https_media(url)
    if not safe_url or max_bytes <= 0:
        return None, None
    own = client is None
    sess = client or httpx.AsyncClient(
        timeout=httpx.Timeout(timeout, connect=_CONNECT_TIMEOUT_SEC),
        follow_redirects=False,
        proxy=proxy or None,
        trust_env=False,
    )
    try:
        opened = await _open_cdn_stream(sess, safe_url)
        if opened is None:
            return None, None
        cm, resp = opened
        try:
            if resp.status_code != 200:
                return None, None
            cl = resp.headers.get("content-length")
            if cl and cl.isdigit() and int(cl) > max_bytes:
                return None, None
            buf = bytearray()
            async for chunk in resp.aiter_bytes():
                if not chunk:
                    continue
                if len(buf) + len(chunk) > max_bytes:
                    return None, None
                buf += chunk
            data = bytes(buf)
        finally:
            await cm.__aexit__(None, None, None)
        sniffed = _sniff_image_mime(data[:16])
        if sniffed is None:
            return None, None
        mime, ext = sniffed
        if mime == "image/webp":
            jpg = await asyncio.to_thread(_webp_to_jpeg_bytes, data)
            if jpg:
                data, mime, ext = jpg, "image/jpeg", "jpg"
        return Media(data, mime, f"{stem}.{ext}"), None
    except httpx.HTTPError as e:
        log.info(
            "Xiaohongshu image download failed %s",
            _format_http_error(e, safe_url, via_proxy=via_proxy or bool(proxy)),
        )
        return None, e
    finally:
        if own:
            await sess.aclose()


async def download_image(
    url: str,
    *,
    fallbacks: Sequence[str] = (),
    max_bytes: int = MAX_IMAGE_BYTES,
    proxy: str = "",
    timeout: float = 20.0,
    client: httpx.AsyncClient | None = None,
    stem: str = "xhs-img",
    use_host_health: bool | None = None,
    skip_hosts: set[str] | frozenset[str] | None = None,
) -> Media | None:
    """Download one Xiaohongshu CDN image (no Referer) with multi-host failover within `max_bytes`."""
    track_health = (client is None) if use_host_health is None else bool(use_host_health)
    cands = image_candidate_urls(url, fallbacks, deprioritize_cooled=track_health)
    if not cands or max_bytes <= 0:
        return None
    own = client is None
    sess = client or httpx.AsyncClient(
        timeout=httpx.Timeout(timeout, connect=_CONNECT_TIMEOUT_SEC),
        follow_redirects=False,
        proxy=proxy or None,
        trust_env=False,
    )
    dead_hosts: set[str] = set(skip_hosts or ())
    connect_failures = 0
    via_proxy = bool(proxy)
    try:
        for cand in cands:
            host = _host(cand)
            if host and host in dead_hosts:
                continue
            media, err = await _download_image_once(
                cand,
                max_bytes=max_bytes,
                timeout=timeout,
                client=sess,
                stem=stem,
                via_proxy=via_proxy,
            )
            if media is not None:
                if track_health and host:
                    _clear_host_cooled(host)
                return media
            if isinstance(err, _CONNECT_ERRORS):
                if host:
                    dead_hosts.add(host)
                    if track_health:
                        _mark_host_cooled(host)
                connect_failures += 1
                if connect_failures >= _IMAGE_CONNECT_ABORT_THRESHOLD:
                    break
        return None
    finally:
        if own:
            await sess.aclose()


async def download_images(
    urls: Sequence[str],
    *,
    fallbacks: Sequence[Sequence[str]] | None = None,
    limit: int = MAX_DIRECT_IMAGES,
    max_bytes: int = MAX_IMAGE_BYTES,
    proxy: str = "",
    concurrency: int = 4,
    timeout: float = 20.0,
    client: httpx.AsyncClient | None = None,
    use_host_health: bool | None = None,
) -> list[Media]:
    """Download up to `limit` Xiaohongshu CDN images concurrently with probe-first multi-host failover."""
    cap = max(0, int(limit))
    items: list[tuple[str, Sequence[str]]] = []
    for idx, u in enumerate(urls):
        extras = fallbacks[idx] if (fallbacks is not None and idx < len(fallbacks)) else ()
        if _https_media(u) or any(_https_media(e) for e in extras):
            items.append((u, extras))
            if len(items) >= cap:
                break
    if not items:
        return []

    track_health = (client is None) if use_host_health is None else bool(use_host_health)
    own = client is None
    sess = client or httpx.AsyncClient(
        timeout=httpx.Timeout(timeout, connect=_CONNECT_TIMEOUT_SEC),
        follow_redirects=False,
        proxy=proxy or None,
        trust_env=False,
    )
    sem = asyncio.Semaphore(max(1, int(concurrency)))
    results: list[Media | None] = [None] * len(items)
    tasks: list[asyncio.Task[None]] = []
    dead_hosts: set[str] = set()
    preferred_host = ""
    consecutive_connect_failures = 0
    aborted = False
    via_proxy = bool(proxy)

    def _note_outcome(host: str, media: Media | None, err: httpx.HTTPError | None) -> None:
        nonlocal consecutive_connect_failures, aborted, preferred_host
        if media is not None:
            consecutive_connect_failures = 0
            if host:
                preferred_host = host
                if track_health:
                    _clear_host_cooled(host)
            return
        if isinstance(err, _CONNECT_ERRORS):
            if host:
                dead_hosts.add(host)
                if track_health:
                    _mark_host_cooled(host)
            consecutive_connect_failures += 1
            if not aborted and consecutive_connect_failures >= _IMAGE_CONNECT_ABORT_THRESHOLD:
                aborted = True
                log.info(
                    "Aborting remaining Xiaohongshu image downloads after %d consecutive connection failures (%s)",
                    consecutive_connect_failures,
                    type(err).__name__,
                )
                cur = asyncio.current_task()
                for t in tasks:
                    if t is not cur and not t.done():
                        t.cancel()

    async def _download_slot(idx: int, primary_u: str, extras: Sequence[str]) -> None:
        if aborted:
            return
        cands = image_candidate_urls(primary_u, extras, deprioritize_cooled=track_health)
        if not cands:
            return
        if preferred_host and preferred_host not in dead_hosts:
            pref = [u for u in cands if _host(u) == preferred_host]
            rest = [u for u in cands if _host(u) != preferred_host]
            if pref:
                cands = pref + rest

        distinct_hosts = {h for h in (_host(u) for u in cands) if h}
        retry_single_host = len(distinct_hosts) <= 1

        for cand in cands:
            if aborted:
                return
            host = _host(cand)
            if host and host in dead_hosts:
                continue
            m, err = await _download_image_once(
                cand,
                max_bytes=max_bytes,
                timeout=timeout,
                client=sess,
                stem=f"xhs-{idx + 1}",
                via_proxy=via_proxy,
            )
            _note_outcome(host, m, err)
            if m is not None:
                results[idx] = m
                return
            if aborted:
                return
            if isinstance(err, _CONNECT_ERRORS) and retry_single_host:
                # Single-host URL without mirrors: allow one retry unless breaker tripped.
                if host:
                    dead_hosts.discard(host)
                await asyncio.sleep(0)
                if aborted:
                    return
                m, err = await _download_image_once(
                    cand,
                    max_bytes=max_bytes,
                    timeout=timeout,
                    client=sess,
                    stem=f"xhs-{idx + 1}",
                    via_proxy=via_proxy,
                )
                _note_outcome(host, m, err)
                if m is not None:
                    results[idx] = m
                    return
                return

    async def _one(idx: int, primary_u: str, extras: Sequence[str]) -> None:
        async with sem:
            await _download_slot(idx, primary_u, extras)

    try:
        # Probe the first image sequentially so a dead CDN host is detected on a single timeout
        # and switched before fanning out remaining images concurrently.
        await _download_slot(0, items[0][0], items[0][1])
        if not aborted and len(items) > 1:
            tasks = [
                asyncio.create_task(_one(i, u, ex))
                for i, (u, ex) in enumerate(items[1:], start=1)
            ]
            gathered = await asyncio.gather(*tasks, return_exceptions=True)
            for item in gathered:
                if isinstance(item, BaseException) and not isinstance(item, asyncio.CancelledError):
                    raise item
        return [m for m in results if m is not None]
    finally:
        for t in tasks:
            if not t.done():
                t.cancel()
        if own:
            await sess.aclose()


class _VideoSpool:
    """Thread-safe temporary file spool for large XHS video downloads with guaranteed cleanup."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.tmp_dir: str | None = None
        self.tmp_path: str | None = None
        self._fp: Any = None
        self.handed_off = False

    def open_and_write(self, initial: bytes, chunk: bytes) -> None:
        with self._lock:
            d = tempfile.mkdtemp(prefix="xhs-vid-")
            p = os.path.join(d, "xhs-video.mp4")
            self.tmp_dir, self.tmp_path = d, p
            fp = open(p, "wb")
            self._fp = fp
            if initial:
                fp.write(initial)
            if chunk:
                fp.write(chunk)

    def write(self, chunk: bytes) -> None:
        with self._lock:
            if self._fp is not None:
                self._fp.write(chunk)

    def close(self) -> None:
        with self._lock:
            if self._fp is not None:
                try:
                    self._fp.close()
                finally:
                    self._fp = None

    def cleanup_if_unclaimed(self) -> None:
        self.close()
        if not self.handed_off and self.tmp_dir:
            shutil.rmtree(self.tmp_dir, ignore_errors=True)
            self.tmp_dir = None
            self.tmp_path = None


async def download_video(
    sources: Sequence[str],
    max_bytes: int,
    *,
    proxy: str = "",
    timeout: float = 45.0,
    client: httpx.AsyncClient | None = None,
) -> Media | None:
    """Download the first working Xiaohongshu MP4 stream within `max_bytes` (spools >2 MiB to temp file)."""
    cands = [u for u in sources if _https_media(u)]
    if not cands or max_bytes <= 0:
        return None
    own = client is None
    sess = client or httpx.AsyncClient(
        timeout=httpx.Timeout(timeout, connect=10.0),
        follow_redirects=False,
        proxy=proxy or None,
        trust_env=False,
    )
    failed_connect_hosts: set[str] = set()
    via_proxy = bool(proxy)
    try:
        for u in cands:
            host = _host(u)
            if host and host in failed_connect_hosts:
                continue
            spool = _VideoSpool()
            spooled = False
            try:
                opened = await _open_cdn_stream(sess, u)
                if opened is None:
                    continue
                cm, resp = opened
                try:
                    if resp.status_code != 200:
                        continue
                    ct = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                    if ct.startswith(("text/", "application/json", "image/")):
                        continue
                    cl = resp.headers.get("content-length")
                    if cl and cl.isdigit() and int(cl) > max_bytes:
                        log.info("Xiaohongshu video stream exceeds %d bytes (%s); trying next", max_bytes, cl)
                        continue
                    buf = bytearray()
                    total = 0
                    too_big = False
                    async for chunk in resp.aiter_bytes():
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > max_bytes:
                            too_big = True
                            break
                        if not spooled and total > _SPOOL_MEDIA_BYTES:
                            initial = bytes(buf)
                            buf.clear()
                            spooled = True
                            await asyncio.to_thread(spool.open_and_write, initial, chunk)
                        elif spooled:
                            await asyncio.to_thread(spool.write, chunk)
                        else:
                            buf += chunk
                finally:
                    await cm.__aexit__(None, None, None)

                if too_big or total == 0:
                    continue

                if spooled:
                    await asyncio.to_thread(spool.close)
                    spool.handed_off = True
                    return Media(b"", "video/mp4", "xhs-video.mp4", path=spool.tmp_path)
                return Media(bytes(buf), "video/mp4", "xhs-video.mp4")
            except httpx.HTTPError as e:
                log.info("Xiaohongshu video stream failed %s", _format_http_error(e, u, via_proxy=via_proxy))
                if isinstance(e, _CONNECT_ERRORS) and host:
                    failed_connect_hosts.add(host)
                continue
            finally:
                spool.cleanup_if_unclaimed()
        return None
    finally:
        if own:
            await sess.aclose()


async def fetch_note(url: str, session: Any, *, uses_curl: bool, net_errors: tuple[type[BaseException], ...]) -> Article:
    """Resolve a share link and parse the mobile note page; redirects must stay on Xiaohongshu hosts."""
    if not is_note_url(url):
        raise ArticleError("不是小红书笔记链接", code="invalid_url")
    current = normalize_url(url)
    headers = ({"Accept-Language": "zh-CN,zh-Hans;q=0.9"} if uses_curl else {
        "User-Agent": USER_AGENT,  # the mobile page carries the note data without a login
        "Accept-Language": "zh-CN,zh-Hans;q=0.9",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    })
    try:
        for _ in range(MAX_REDIRECTS + 1):
            async with session.stream("GET", current, headers=headers) as resp:
                if resp.is_redirect:
                    nxt = urljoin(current, resp.headers.get("location", ""))
                    host = _host(nxt)
                    if not _on_host(host, *NOTE_HOSTS):
                        log.info("Xiaohongshu redirected %s to another site: %s%s", urlsplit(current).path,
                                 host, urlsplit(nxt).path)
                        raise ArticleError(_FALLBACK, code="xhs_off_host", fallback_original=True)
                    try:
                        nxt_norm = normalize_url(nxt)
                    except ValueError as e:
                        raise ArticleError(_FALLBACK, code="xhs_off_host", fallback_original=True) from e
                    path = urlsplit(nxt_norm).path
                    if _on_host(host, *SITE_HOSTS) and not _NOTE_PATH_RE.match(path):
                        # login wall, captcha, 404 page or the home page (expired token)
                        log.info("Xiaohongshu redirected %s to %s", urlsplit(current).path, path)
                        raise ArticleError(_FALLBACK, code="xhs_blocked", fallback_original=True)
                    current = nxt_norm
                    continue
                if resp.status_code != 200:
                    log.info("Xiaohongshu answered HTTP %s for %s", resp.status_code, urlsplit(current).path)
                    raise ArticleError(_FALLBACK, code=f"xhs_http_{resp.status_code}", fallback_original=True)
                buf = bytearray()
                aiter = resp.aiter_content() if hasattr(resp, "aiter_content") else resp.aiter_bytes()
                async for chunk in aiter:
                    buf += chunk
                    if len(buf) > MAX_PAGE_BYTES:
                        raise ArticleError("笔记页面过大", code="too_large", fallback_original=True)
                raw_len = len(buf)
                enc = getattr(resp, "encoding", None) or "utf-8"
                page = (
                    await asyncio.to_thread(buf.decode, enc, "replace")
                    if raw_len >= 64 * 1024
                    else buf.decode(enc, errors="replace")
                )
                buf.clear()
                try:
                    return await asyncio.to_thread(parse_note, page, current)
                except ArticleError as e:
                    m = _TITLE_RE.search(page)
                    log.info("Xiaohongshu page not usable [%s] (%d bytes, title %r)", e.code, len(page),
                             html.unescape(m.group(1)).strip() if m else "")
                    raise
                finally:
                    page = ""
                    if raw_len >= 1024 * 1024:
                        await asyncio.to_thread(maybe_trim_memory)
        raise ArticleError(_FALLBACK, code="too_many_redirects", fallback_original=True)
    except (httpx.HTTPError, *net_errors) as e:
        raise ArticleError(f"无法连接小红书（{type(e).__name__}），正在打开原笔记…", code="network",
                           fallback_original=True) from e
