"""WeChat Moments (`朋友圈`) Mini App server routes, auth, real-time notices, and `/moments` (`/pyq`) commands.

Ported from `SpeedupMaster/wechat-telegram-bridge` (`bridge/moments.py`, `bridge/webapp/auth.py`,
and `bridge/webapp/moments.py`) and adapted to `wechat-linux-tg`'s `BridgeCore`, `ReaderServer`,
and `WeChatdClient`.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import html as _html
import io
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, quote, urljoin, urlsplit, urlunsplit

import httpx
from aiohttp import web
from PIL import Image, ImageOps
from telethon import Button

from .client import WeChatdError
from .emojis import convert_wechat_emojis
from .formatting import escape_html
from .media import transcode_wxgf_to_png_or_gif
from .pinyin import char_pinyin_initial, pinyin_initials, search_contacts_ranked
from .social import MOBILE_IOS_UA as _FETCH_UA
from .social import clean_tracking_url

if TYPE_CHECKING:
    from .core import BridgeCore

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Mini App auth, handoff tickets, HMAC signatures & shell renderer
# ---------------------------------------------------------------------------

MOMENTS_PREFIX = "m_"
INIT_DATA_MAX_AGE = 24 * 3600
INIT_DATA_FUTURE_SKEW = 60.0
HANDOFF_TICKET_TTL = 1800.0
STABLE_TICKET_BUCKET_SECS = 600
STABLE_TICKET_MIN_REMAIN = 600.0
DEFAULT_JSON_MAX_BYTES = 256 * 1024
_MINIAPP_FRAME_ANCESTORS = "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org;"

_MOMENTS_HTML_PATH = Path(__file__).resolve().parent / "web" / "moments.html"
_MOMENTS_HTML_BYTES: bytes | None = None


def load_moments_html_bytes() -> bytes:
    global _MOMENTS_HTML_BYTES
    if _MOMENTS_HTML_BYTES is None:
        _MOMENTS_HTML_BYTES = _MOMENTS_HTML_PATH.read_bytes()
    return _MOMENTS_HTML_BYTES


def verify_init_data(
    init_data: str,
    bot_token: str,
    *,
    max_age: float = INIT_DATA_MAX_AGE,
    now: float | None = None,
) -> int | None:
    """Verify Telegram Mini App `initData` (HMAC-SHA256 keyed by `bot_token`); return user id or None."""
    if not init_data or not bot_token:
        return None
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return None
    data = dict(pairs)
    received = data.pop("hash", "")
    if not received or len(data) + 1 != len(pairs):
        return None
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received):
        return None
    try:
        auth_date = int(data.get("auth_date", "0"))
        user = json.loads(data.get("user") or "{}")
        uid = int(user["id"])
    except (ValueError, KeyError, TypeError):
        return None
    cur = time.time() if now is None else now
    if max_age and (auth_date > cur + INIT_DATA_FUTURE_SKEW or cur - auth_date > max_age):
        return None
    return uid


def make_handoff_ticket(
    token: str,
    bot_token: str,
    *,
    ttl: float = HANDOFF_TICKET_TTL,
    now: float | None = None,
) -> str:
    exp = int((time.time() if now is None else now) + ttl)
    payload = f"{token}:{exp}"
    secret = hmac.new(b"CallHandoff", bot_token.encode(), hashlib.sha256).digest()
    sig = hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def verify_handoff_ticket(
    ticket: str,
    token: str,
    bot_token: str,
    *,
    now: float | None = None,
) -> bool:
    if not ticket or not token or not bot_token:
        return False
    exp_s, sep, sig = ticket.partition(".")
    if not sep or not exp_s.isdigit() or not sig:
        return False
    exp = int(exp_s)
    cur = time.time() if now is None else now
    if cur > exp:
        return False
    payload = f"{token}:{exp}"
    secret = hmac.new(b"CallHandoff", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig)


def make_stable_handoff_ticket(
    token: str,
    bot_token: str,
    incoming: str = "",
    *,
    bucket_secs: int = STABLE_TICKET_BUCKET_SECS,
    min_remain: float = STABLE_TICKET_MIN_REMAIN,
    ttl: float = HANDOFF_TICKET_TTL,
    now: float | None = None,
) -> str:
    cur = time.time() if now is None else now
    if incoming and verify_handoff_ticket(incoming, token, bot_token, now=cur + min_remain):
        return incoming
    bucket_now = float((int(cur) // bucket_secs) * bucket_secs)
    return make_handoff_ticket(token, bot_token, ttl=ttl, now=bucket_now)


def make_moments_sig(eid: str, bot_token: str) -> str:
    secret = hmac.new(b"MomentsLink", bot_token.encode(), hashlib.sha256).digest()
    return hmac.new(secret, eid.encode(), hashlib.sha256).hexdigest()[:24]


def verify_moments_sig(sig: str, eid: str, bot_token: str) -> bool:
    if not sig or not eid or not bot_token:
        return False
    return hmac.compare_digest(make_moments_sig(eid, bot_token), sig)


async def read_json_payload(
    request: web.Request,
    *,
    max_bytes: int = DEFAULT_JSON_MAX_BYTES,
) -> tuple[dict[str, Any], web.Response | None]:
    cl_hdr = request.headers.get("Content-Length")
    if cl_hdr and cl_hdr.isdigit() and int(cl_hdr) > max_bytes:
        return {}, web.json_response(
            {"error": "请求内容过大"}, status=413, headers={"Cache-Control": "no-store"},
        )
    buf = bytearray()
    try:
        async for chunk in request.content.iter_chunked(64 * 1024):
            if not chunk:
                continue
            if len(buf) + len(chunk) > max_bytes:
                return {}, web.json_response(
                    {"error": "请求内容过大"}, status=413, headers={"Cache-Control": "no-store"},
                )
            buf.extend(chunk)
    except web.HTTPRequestEntityTooLarge:
        return {}, web.json_response(
            {"error": "请求内容过大"}, status=413, headers={"Cache-Control": "no-store"},
        )
    if not buf:
        return {}, None
    try:
        data = json.loads(buf.decode("utf-8"))
    except Exception:
        return {}, None
    return (data if isinstance(data, dict) else {}), None


def render_miniapp_shell(
    raw_html: bytes,
    cfg: dict[str, Any],
    *,
    allow_media: bool = True,
) -> web.Response:
    nonce = secrets.token_urlsafe(12)
    cfg_bytes = (
        json.dumps(cfg, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .encode("utf-8")
    )
    body = raw_html.replace(b"__NONCE__", nonce.encode("ascii")).replace(b"__CFG__", cfg_bytes)
    media_part = "media-src 'self' blob:; " if allow_media else ""
    csp = (
        "default-src 'none'; "
        f"script-src 'nonce-{nonce}' 'self'; "
        "style-src 'unsafe-inline'; "
        "connect-src 'self'; "
        "img-src 'self' data: blob:; "
        f"{media_part}"
        "base-uri 'none'; "
        "form-action 'none'; "
        f"{_MINIAPP_FRAME_ANCESTORS}"
    )
    return web.Response(
        body=body,
        content_type="text/html",
        charset="utf-8",
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": csp,
        },
    )


# ---------------------------------------------------------------------------
# Moments constants, error map & formatting helpers
# ---------------------------------------------------------------------------

_SELF_TOKENS = frozenset({"me", "self", "我", "自己"})
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"'\]\)]+")
_URL_TRIM_TAIL = ".,;:!?，。；：！？、》】）'\""
_MOMENTS_OPEN_PROMPT = "点击下方按钮在 Mini App 中打开"
_MOMENTS_NO_WEB_APP = (
    "没有配置 Mini App 服务地址（<code>WEB_APP_URL</code>），无法在 Telegram 浏览微信朋友圈。\n"
    "请在 <code>.env</code> 或 <code>config.toml</code> 中配置 <code>WEB_APP_URL</code> 后重启。"
)
_UNSUPPORTED_INTERACTION_MSG = "当前 Linux 桌面零注入模式暂未启用给他人动态点赞或评论"

_MOMENT_ENTRY_RE = re.compile(r"^[A-Za-z0-9_-]{1,60}$")
_MOMENT_ID_RE = re.compile(r"^[0-9]{1,32}$")
_MOMENT_AUTHOR_SAFE_RE = re.compile(r"^[A-Za-z0-9_-]{1,56}$")
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")

_MOMENT_POST_TEXT_MAX_BYTES = 64 * 1024
_MOMENT_POST_MAX_PHOTOS = 9
_MOMENT_UPLOAD_IMG_MAX = 25 * 1024 * 1024
_MOMENT_UPLOAD_VID_MAX = 80 * 1024 * 1024
_MOMENT_UPLOAD_MEM_MAX = 4 * 1024 * 1024
_MOMENTS_MEDIA_CACHE_MAX_ITEMS = 120
_MOMENTS_MEDIA_CACHE_MAX_BYTES = 16 * 1024 * 1024
_MOMENTS_MEDIA_CACHE_ITEM_MAX_BYTES = 8 * 1024 * 1024
_MOMENTS_MEDIA_CACHE_TTL = 1800.0
_MOMENTS_STREAM_CHUNK_BYTES = 64 * 1024
_MOMENTS_MEDIA_KINDS_MAX = 2000
_MOMENT_SHARE_DRAFT_TTL = 7200.0
_MOMENT_SHARE_DRAFT_MAX = 150
_MOMENT_SHARE_DRAFT_MAX_BYTES = 10 * 1024 * 1024
_MOMENT_SHARE_URL_MAX = 4096
_MOMENT_SHARE_TITLE_MAX = 512
_MOMENT_SHARE_HTML_MAX_BYTES = 512 * 1024
_MOMENT_SHARE_COVER_MAX_BYTES = 6 * 1024 * 1024
_MOMENT_SHARE_FETCH_TIMEOUT = 8.0
_MOMENT_SHARE_MAX_REDIRECTS = 3
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")

_OA_NICKNAME_RE = re.compile(r'var\s+nickname\s*=\s*htmlDecode\(\s*"([^"]+)"\s*\)')
_OA_MSG_TITLE_RE = re.compile(r'var\s+msg_title\s*=\s*[\'"]([^\'"]+)[\'"]\.html\(false\)')
_OA_MSG_CDN_RE = re.compile(r'var\s+msg_cdn_url\s*=\s*"(https?://[^"]+)"')
_LOCATION_SEP_RE = re.compile(r"\s*[·・•]\s*")

_SYSTEM_WX_IDS = frozenset(
    {
        "filehelper",
        "weixin",
        "fmessage",
        "medianote",
        "floatbottle",
        "qmessage",
        "qqmail",
        "tmessage",
        "mphelper",
        "newsapp",
        "notifymessage",
        "brandsessionholder",
        "brandservicesessionholder",
    }
)

MOMENT_ERRORS: dict[str, str] = {
    "unauthorized": "wechatd 鉴权失败，请检查内部令牌配置",
    "forbidden": "没有访问朋友圈接口的权限",
    "invalid_moments_request": "朋友圈查询参数无效",
    "moment_not_found": "找不到该条朋友圈动态",
    "moment_media_unavailable": "该朋友圈媒体不可用或尚未缓存",
    "moments_media_download_failed": "朋友圈媒体下载失败，请稍后重试",
    "moments_media_integrity_failed": "朋友圈媒体解密校验失败",
    "moments_media_key_missing": "缺少朋友圈媒体解密密钥",
    "moments_media_source_invalid": "朋友圈媒体地址无效",
    "moments_media_source_not_allowed": "朋友圈媒体地址不在允许的微信 CDN 服务器上",
    "moments_media_too_large": "朋友圈媒体超出大小限制",
    "moment_media_full_not_offered": "该分享卡片仅提供缩略图，不提供原图",
    "media_expired": "该朋友圈媒体链接已过期，可在微信刷新朋友圈后重试",
    "invalid_moment_post": "朋友圈内容或媒体参数无效",
    "moment_post_media_too_large": "上传的图片或视频超出微信朋友圈大小限制",
    "moment_post_media_unsupported": "不支持该媒体格式（图片支持 JPG/PNG/BMP/WebP/GIF，视频支持 MP4/MOV/3GP）",
    "moment_cover_unavailable": "无法下载该分享卡片封面图片，请更换封面后重试",
    "moments_privacy_unsupported": "当前桌面端暂仅支持「公开」或「私密（仅自己可见）」，为保护隐私已取消发表",
    "moments_ui_unavailable": "未能在桌面端微信定位到朋友圈窗口或按钮，请确认微信已登录",
    "wechat_offline": "微信尚未登录或未运行，请先发送 /login 完成微信登录",
    "db_not_ready": "微信数据库尚未就绪，请稍后重试",
    "own_cover_not_set": "当前未缓存朋友圈封面",
    "needs_review": "动态已提交但结果未知，为避免重复发送不会自动重试，请刷新朋友圈确认",
}


def moment_error_message(exc: WeChatdError) -> str:
    return MOMENT_ERRORS.get(exc.code) or exc.message or exc.code


def split_leading_url(raw: str) -> tuple[str, str]:
    s = (raw or "").strip()
    if not s.lower().startswith(("http://", "https://")):
        return "", ""
    parts = s.split(None, 1)
    url = parts[0].rstrip(_URL_TRIM_TAIL)
    if not url.lower().startswith(("http://", "https://")):
        return "", ""
    rest = parts[1].strip() if len(parts) > 1 else ""
    return url, rest


def extract_first_http_url(text: str) -> str:
    m = _URL_IN_TEXT_RE.search(text or "")
    if not m:
        return ""
    url = m.group(0).rstrip(_URL_TRIM_TAIL)
    return url if url.lower().startswith(("http://", "https://")) else ""


def _short(text: str, limit: int = 60) -> str:
    s = (text or "").strip()
    if len(s) <= limit:
        return s
    return s[: max(1, limit - 1)].rstrip() + "…"


def _fmt_wx_html(text: str) -> str:
    return escape_html(convert_wechat_emojis(text or ""))


def is_group_wxid(wxid: str) -> bool:
    s = (wxid or "").strip().lower()
    return s.endswith(("@chatroom", "@im.chatroom"))


def _is_ordinary_wx_friend(uid: str) -> bool:
    s = (uid or "").strip()
    if not s or len(s) > 128:
        return False
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in s):
        return False
    low = s.lower()
    if is_group_wxid(low) or low.startswith("gh_") or low.endswith(("@openim", "@weclaw")) or low in _SYSTEM_WX_IDS:
        return False
    return True


def format_moment_location(loc: dict[str, Any] | None) -> str:
    if not isinstance(loc, dict):
        return ""
    if loc.get("label"):
        return str(loc["label"]).strip()
    parts: list[str] = []
    for key in ("city", "name", "address"):
        raw = str(loc.get(key) or "").strip()
        if not raw:
            continue
        for seg in _LOCATION_SEP_RE.split(raw):
            val = seg.strip()
            if val and all(val != p and val not in p for p in parts):
                parts.append(val)
    return " · ".join(parts)


def share_meta(share: dict[str, Any] | None) -> tuple[str, str, str]:
    if not isinstance(share, dict):
        return "🔗", "分享", ""
    kind = str(share.get("kind") or "")
    icon, label = {
        "article": ("📄", "公众号文章"),
        "channels": ("📺", "视频号"),
        "channels_live": ("📡", "视频号直播"),
        "music": ("🎵", "音乐"),
        "ting_listen": ("🎧", "听一听"),
        "ting_category": ("📻", "听一听歌单"),
        "mini_program": ("🧩", "小程序"),
        "lite_app": ("⚡", "小应用"),
        "note": ("📝", "收藏笔记"),
        "link": ("🔗", "分享链接"),
    }.get(kind, ("🔗", "分享"))
    raw_url = str(share.get("url") or "").strip()
    url = raw_url if raw_url.startswith(("http://", "https://")) else ""
    return icon, label, url


def moment_post_snippet(post: dict[str, Any] | None) -> str:
    if not isinstance(post, dict) or post.get("deleted"):
        return ""
    raw_text = " ".join(str(post.get("text") or "").split())
    if raw_text:
        return _fmt_wx_html(_short(raw_text, 60))
    if isinstance(post.get("share"), dict):
        sh = post["share"]
        icon, label, _ = share_meta(sh)
        stitle = " ".join(str(sh.get("title") or sh.get("subtitle") or "").split())
        return f"{icon} {_fmt_wx_html(_short(stitle, 50))}" if stitle else f"{icon} {label}"
    media = [m for m in (post.get("media") or []) if isinstance(m, dict)]
    if media:
        if any(m.get("kind") == "video" for m in media):
            return "🎬 视频动态"
        return f"📷 {len(media)} 张图片" if len(media) > 1 else "📷 图片动态"
    return ""


def format_moment_notice_html(
    kind: str,
    from_name: str,
    comment_text: str,
    reply_target: str,
    post_snippet: str,
    *,
    with_open_prompt: bool = False,
) -> str:
    """Render a real-time Moments interaction notification into concise Telegram HTML."""
    who = f"<b>{escape_html(from_name)}</b>"
    body_text = _fmt_wx_html(_short(comment_text, 400)) if comment_text else ""

    if kind == "like":
        lines = ["❤️ <b>朋友圈点赞</b>", f"{who} 赞了你的朋友圈"]
        if post_snippet:
            lines.append(f"<blockquote>{post_snippet}</blockquote>")
    elif kind == "reply":
        target = "你" if not reply_target or reply_target == "你" else f"<b>{escape_html(reply_target)}</b>"
        lines = ["💬 <b>朋友圈回复</b>", f"{who} 回复了{target}" + ("：" if body_text else "")]
        if body_text:
            lines.append(f"<blockquote>{body_text}</blockquote>")
        if post_snippet:
            lines.append(f"<i>动态：{post_snippet}</i>")
    elif kind == "comment":
        lines = ["💬 <b>朋友圈评论</b>", f"{who} 评论了你的朋友圈" + ("：" if body_text else "")]
        if body_text:
            lines.append(f"<blockquote>{body_text}</blockquote>")
        if post_snippet:
            lines.append(f"<i>动态：{post_snippet}</i>")
    elif kind == "mention":
        lines = ["🔔 <b>朋友圈提醒</b>", f"{who} 在朋友圈提到了你" + ("：" if body_text else "")]
        if body_text:
            lines.append(f"<blockquote>{body_text}</blockquote>")
            if post_snippet:
                lines.append(f"<i>动态：{post_snippet}</i>")
        elif post_snippet:
            lines.append(f"<blockquote>{post_snippet}</blockquote>")
    else:
        lines = ["🔔 <b>朋友圈互动</b>", f"{who} 与你的朋友圈有新互动" + ("：" if body_text else "")]
        if body_text:
            lines.append(f"<blockquote>{body_text}</blockquote>")
            if post_snippet:
                lines.append(f"<i>动态：{post_snippet}</i>")
        elif post_snippet:
            lines.append(f"<blockquote>{post_snippet}</blockquote>")

    body = "\n".join(lines)
    if with_open_prompt:
        sep = "\n" if body.endswith("</blockquote>") else "\n\n"
        return f"{body}{sep}{_MOMENTS_OPEN_PROMPT}"
    return body


def format_wx_moment_rel_time(ts: object, *, now: float | None = None) -> str:
    try:
        val = int(ts)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return ""
    if val <= 0:
        return ""
    cur = time.time() if now is None else float(now)
    diff = max(0, int(cur - val))
    if diff < 60:
        return "刚刚"
    if diff < 3600:
        return f"{diff // 60}分钟前"
    if diff < 86400:
        return f"{diff // 3600}小时前"
    if diff < 30 * 86400:
        return f"{diff // 86400}天前"
    tz_cst = timezone(timedelta(hours=8))
    dt = datetime.fromtimestamp(val, tz=tz_cst)
    now_dt = datetime.fromtimestamp(cur, tz=tz_cst)
    if dt.year == now_dt.year:
        return f"{dt.month}月{dt.day}日"
    return f"{dt.year}年{dt.month}月{dt.day}日"


# ---------------------------------------------------------------------------
# SSRF-safe link resolver & media helpers for Moments composer / share cards
# ---------------------------------------------------------------------------


def _safe_http_url(raw: object) -> str:
    s = str(raw or "").strip()
    if not s or len(s) > _MOMENT_SHARE_URL_MAX:
        return ""
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in s):
        return ""
    parts = urlsplit(s)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return ""
    if parts.username is not None or parts.password is not None:
        return ""
    return s


def _is_oa_article_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    return host == "mp.weixin.qq.com" or host.endswith(".mp.weixin.qq.com")


_MUSIC_HOST_PLATFORMS: tuple[tuple[str, str], ...] = (
    ("music.163.com", "网易云音乐"),
    ("163cn.tv", "网易云音乐"),
    ("163cn.link", "网易云音乐"),
    ("y.qq.com", "QQ音乐"),
    ("qqmusic.qq.com", "QQ音乐"),
    ("music.weixin.qq.com", "微信听一听"),
    ("ting.weixin.qq.com", "微信听一听"),
    ("qishui.douyin.com", "汽水音乐"),
    ("luna.music.douyin.com", "汽水音乐"),
    ("music.douyin.com", "汽水音乐"),
    ("music.apple.com", "Apple Music"),
    ("open.spotify.com", "Spotify"),
    ("spotify.link", "Spotify"),
    ("kugou.com", "酷狗音乐"),
    ("kuwo.cn", "酷我音乐"),
    ("migu.cn", "咪咕音乐"),
    ("music.youtube.com", "YouTube Music"),
)

_MUSIC_SOURCE_PLATFORMS: tuple[tuple[str, str], ...] = (
    ("网易云", "网易云音乐"),
    ("qq音乐", "QQ音乐"),
    ("qq music", "QQ音乐"),
    ("汽水音乐", "汽水音乐"),
    ("酷狗", "酷狗音乐"),
    ("酷我", "酷我音乐"),
    ("咪咕", "咪咕音乐"),
    ("apple music", "Apple Music"),
    ("spotify", "Spotify"),
    ("听一听", "微信听一听"),
)


def _detect_music_platform(url: str, source: str = "") -> str:
    raw_src = (source or "").strip()
    if raw_src:
        low_src = raw_src.lower()
        for needle, label in _MUSIC_SOURCE_PLATFORMS:
            if needle in low_src:
                return label
    if url:
        with contextlib.suppress(ValueError):
            host = (urlsplit(url).hostname or "").lower().rstrip(".")
            if host:
                for suffix, label in _MUSIC_HOST_PLATFORMS:
                    if host == suffix or host.endswith("." + suffix):
                        return label
    return ""


def _split_music_title_artist(title: str, subtitle: str) -> tuple[str, str]:
    t = (title or "").strip()
    s = (subtitle or "").strip()
    if s or not t:
        return t, s
    for sep in (" - ", " — ", " – "):
        idx = t.rfind(sep)
        if idx > 0:
            left = t[:idx].strip()
            right = t[idx + len(sep) :].strip()
            if left and right:
                return left, right
    return t, s


def _is_public_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NET:
        return False
    return bool(ip_obj.is_global)


async def _resolve_public_url(url: str, *, via_proxy: bool = False) -> tuple[str, str, str]:
    clean = _safe_http_url(url)
    if not clean:
        return "", "请输入有效的 http:// 或 https:// 网址", ""
    parts = urlsplit(clean)
    host = (parts.hostname or "").lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(
        (".localhost", ".local", ".localdomain", ".internal", ".lan", ".home")
    ):
        return "", "不支持访问本地或内网地址", ""
    try:
        lit_ip = ipaddress.ip_address(host)
    except ValueError:
        lit_ip = None
    if lit_ip is not None:
        if not _is_public_ip(lit_ip):
            return "", "不支持访问本地或内网地址", ""
        return clean, "", str(lit_ip)
    if "." not in host:
        return "", "请输入完整的公网域名链接", ""
    port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        if via_proxy:
            return clean, "", ""
        return "", "无法解析该链接的域名", ""
    if not infos:
        if via_proxy:
            return clean, "", ""
        return "", "无法解析该链接的域名", ""
    pinned_v4 = ""
    pinned_v6 = ""
    for info in infos:
        addr = str(info[4][0]).split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(addr)
        except ValueError:
            return "", "链接域名解析地址无效", ""
        if not _is_public_ip(ip_obj):
            return "", "不支持访问本地或内网地址", ""
        if isinstance(ip_obj, ipaddress.IPv4Address) and not pinned_v4:
            pinned_v4 = str(ip_obj)
        elif isinstance(ip_obj, ipaddress.IPv6Address) and not pinned_v6:
            pinned_v6 = str(ip_obj)
    return clean, "", (pinned_v4 or pinned_v6)


def _pin_url_to_ip(url: str, pinned_ip: str) -> tuple[str, str, str]:
    parts = urlsplit(url)
    orig_host = (parts.hostname or "").strip()
    if not orig_host or not pinned_ip:
        return url, orig_host, orig_host
    port = parts.port
    default_port = 443 if parts.scheme.lower() == "https" else 80
    ip_host = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    netloc = f"{ip_host}:{port}" if (port is not None and port != default_port) else ip_host
    host_hdr = f"{orig_host}:{port}" if (port is not None and port != default_port) else orig_host
    pinned_url = urlunsplit((parts.scheme, netloc, parts.path, parts.query, ""))
    return pinned_url, host_hdr, orig_host


class _LinkMetaParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self._in_title = False
        self._title_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "title" and not self._title_parts:
            self._in_title = True
            return
        if t != "meta":
            return
        amap = {k.lower(): (v or "").strip() for k, v in attrs if k}
        key = (amap.get("property") or amap.get("name") or "").lower()
        val = amap.get("content") or ""
        if key and val and key not in self.meta:
            self.meta[key] = val

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title and len(self._title_parts) < 16:
            self._title_parts.append(data)

    @property
    def title(self) -> str:
        return " ".join("".join(self._title_parts).split()).strip()


def _extract_html_link_meta(html_text: str, page_url: str) -> dict[str, str]:
    parser = _LinkMetaParser()
    with contextlib.suppress(Exception):
        parser.feed(html_text)
        parser.close()

    meta = parser.meta
    title = meta.get("og:title") or meta.get("twitter:title") or parser.title or ""
    if not title and (m := _OA_MSG_TITLE_RE.search(html_text)):
        title = _html.unescape(m.group(1))
    title = " ".join(title.split())[:_MOMENT_SHARE_TITLE_MAX].strip()

    account_name = ""
    if _is_oa_article_url(page_url):
        if m := _OA_NICKNAME_RE.search(html_text):
            account_name = _html.unescape(m.group(1)).strip()
        if not account_name:
            site_name = (meta.get("og:site_name") or "").strip()
            if site_name and site_name != "微信公众平台":
                account_name = site_name
        if not account_name:
            account_name = (meta.get("author") or "").strip()
    account_name = " ".join(account_name.split())[:120].strip()

    raw_cover = meta.get("og:image") or meta.get("twitter:image") or ""
    if not raw_cover and (m := _OA_MSG_CDN_RE.search(html_text)):
        raw_cover = _html.unescape(m.group(1))
    cover_url = _safe_http_url(urljoin(page_url, raw_cover)) if raw_cover else ""
    return {"title": title, "accountName": account_name, "coverUrl": cover_url}


async def _fetch_public_bytes(
    url: str,
    *,
    proxy: str = "",
    max_bytes: int,
    referer: str = "",
    accept: str = "text/html,application/xhtml+xml,*/*;q=0.8",
) -> tuple[bytes, str, str]:
    via_proxy = bool(proxy)
    cur_url, err, pinned_ip = await _resolve_public_url(url, via_proxy=via_proxy)
    if err:
        raise ValueError(err)

    base_headers = {"User-Agent": _FETCH_UA, "Accept": accept}
    if referer:
        base_headers["Referer"] = referer

    timeout = httpx.Timeout(_MOMENT_SHARE_FETCH_TIMEOUT, connect=5.0)
    async with httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=False,
        proxy=proxy or None,
        trust_env=False,
    ) as client:
        for _ in range(_MOMENT_SHARE_MAX_REDIRECTS + 1):
            req_url = cur_url
            req_headers = dict(base_headers)
            req_extensions: dict[str, Any] | None = None
            if not via_proxy and pinned_ip:
                req_url, host_hdr, orig_host = _pin_url_to_ip(cur_url, pinned_ip)
                if host_hdr:
                    req_headers["Host"] = host_hdr
                if orig_host and urlsplit(cur_url).scheme.lower() == "https":
                    req_extensions = {"sni_hostname": orig_host}
            async with client.stream("GET", req_url, headers=req_headers, extensions=req_extensions) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = (resp.headers.get("location") or "").strip()
                    if not loc:
                        raise ValueError("网页重定向无效")
                    nxt = urljoin(cur_url, loc)
                    cur_url, err, pinned_ip = await _resolve_public_url(nxt, via_proxy=via_proxy)
                    if err:
                        raise ValueError(err)
                    continue
                if resp.status_code >= 400:
                    raise RuntimeError(f"HTTP {resp.status_code}")
                ct = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    if not chunk:
                        continue
                    remain = max_bytes - len(buf)
                    if remain <= 0:
                        break
                    buf.extend(chunk[:remain])
                    if len(buf) >= max_bytes:
                        break
                return bytes(buf), ct, cur_url
    raise RuntimeError("重定向次数过多")


def _sniff_web_image_mime(raw: bytes, fallback: str = "image/jpeg") -> str:
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw[:2] == b"BM":
        return "image/bmp"
    return fallback or "image/jpeg"


def _prepare_moment_image_upload(raw_or_path: bytes | Path, filename: str) -> tuple[bytes, str, str] | None:
    try:
        raw = raw_or_path.read_bytes() if isinstance(raw_or_path, Path) else raw_or_path
    except OSError:
        return None
    stem = Path(filename or "photo").stem[:60] or "photo"
    if raw[:3] == b"\xff\xd8\xff":
        return raw, f"{stem}.jpg", "image/jpeg"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return raw, f"{stem}.png", "image/png"
    if raw[:2] == b"BM":
        return raw, f"{stem}.bmp", "image/bmp"
    try:
        with Image.open(io.BytesIO(raw)) as im:
            im = ImageOps.exif_transpose(im)
            if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                rgba = im.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[3])
                rgb = bg
            else:
                rgb = im.convert("RGB")
            buf = io.BytesIO()
            rgb.save(buf, "JPEG", quality=92)
            return buf.getvalue(), f"{stem}.jpg", "image/jpeg"
    except Exception:
        return None


def _check_moment_video_upload(head: bytes, filename: str, mime: str) -> tuple[str, str] | None:
    if len(head) < 12 or head[4:8] != b"ftyp":
        return None
    brand = head[8:12].lower()
    ext = Path(filename or "").suffix.lower()
    m_l = (mime or "").split(";")[0].strip().lower()
    if brand == b"qt  " or ext == ".mov" or m_l == "video/quicktime":
        return "video/quicktime", ".mov"
    if brand.startswith((b"3gp", b"3g2")) or ext == ".3gp" or m_l == "video/3gpp":
        return "video/3gpp", ".3gp"
    return "video/mp4", ".mp4"


def _extract_video_poster_jpeg(video_bytes: bytes, ffmpeg_bin: str = "ffmpeg") -> bytes | None:
    exe = shutil.which(ffmpeg_bin)
    if not exe or not video_bytes:
        return None
    with tempfile.NamedTemporaryFile(prefix="wx_pyq_vthumb_", suffix=".mp4", delete=True) as tf:
        tf.write(video_bytes)
        tf.flush()
        proc = subprocess.run(
            [
                exe,
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                tf.name,
                "-frames:v",
                "1",
                "-vf",
                "scale='min(720,iw)':-2",
                "-f",
                "image2",
                "-vcodec",
                "mjpeg",
                "pipe:1",
            ],
            capture_output=True,
            timeout=12,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout[:3] == b"\xff\xd8\xff":
            return proc.stdout
    return None


def _parse_single_http_range(range_header: str | None, total_size: int) -> tuple[int, int] | str | None:
    if not range_header:
        return None
    val = range_header.strip()
    if "," in val:
        val = val.split(",", 1)[0].strip()
    m = _RANGE_RE.match(val)
    if not m or total_size <= 0:
        return "invalid"
    start_s, end_s = m.group(1), m.group(2)
    if not start_s and not end_s:
        return "invalid"
    if not start_s:
        suffix = int(end_s)
        if suffix <= 0:
            return "invalid"
        return max(0, total_size - suffix), total_size - 1
    start = int(start_s)
    end = int(end_s) if end_s else total_size - 1
    if start >= total_size or end < start:
        return "invalid"
    return start, min(end, total_size - 1)


def _cached_binary_response(
    request: web.Request,
    raw: bytes,
    mime: str,
    *,
    cache_control: str = "private, max-age=300",
) -> web.Response:
    etag = f'"{hashlib.sha256(raw).hexdigest()[:20]}"'
    headers = {
        "Cache-Control": cache_control,
        "ETag": etag,
        "X-Content-Type-Options": "nosniff",
    }
    inm = (request.headers.get("If-None-Match") or "").strip()
    if inm and (inm == etag or inm == "*"):
        return web.Response(status=304, headers=headers)
    return web.Response(body=raw, content_type=mime, headers=headers)


def _has_disallowed_control_chars(text: str) -> bool:
    return any((ord(c) < 32 or ord(c) == 127) and c not in ("\n", "\t") for c in text)


# ---------------------------------------------------------------------------
# MomentsWebController: `/moments/{eid}*` Mini App & Web routes
# ---------------------------------------------------------------------------


class MomentsWebController:
    """Hosts all `/moments/{eid}*` routes mounted onto `ReaderServer`."""

    def __init__(
        self,
        core: BridgeCore,
        *,
        public_url: str = "",
        web_app_name: str = "",
    ) -> None:
        self.core = core
        self.base_url = (public_url or "").strip().rstrip("/")
        self.prefix = urlsplit(self.base_url).path.rstrip("/") if self.base_url else ""
        self.app_name = (web_app_name or "").strip().strip("/")

        self._moments_entries: OrderedDict[str, tuple[str, str]] = OrderedDict()
        self._moments_allowed_avatars: OrderedDict[str, set[str]] = OrderedDict()
        self._moments_allowed_posts: OrderedDict[str, set[str]] = OrderedDict()
        self._moments_allowed_uploads: OrderedDict[str, set[str]] = OrderedDict()
        self._moments_media_kinds: OrderedDict[tuple[str, int], str] = OrderedDict()
        self._moments_media_cache: OrderedDict[tuple[str, int, str], tuple[bytes, str, str, float]] = OrderedDict()
        self._moments_media_cache_bytes = 0
        self._moments_media_inflight: dict[tuple[str, int, str], asyncio.Task[tuple[bytes, str, str]]] = {}

        self._moments_share_drafts: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._moments_share_draft_bytes = 0

        self._avatar_cache: OrderedDict[str, tuple[bytes, str, float]] = OrderedDict()
        self._own_cover_cache: tuple[str, bytes, str, str, float] | None = None
        self._oa_cover_urls: OrderedDict[str, tuple[str, str]] = OrderedDict()
        self._oa_cover_allowed: OrderedDict[str, set[str]] = OrderedDict()
        self._oa_cover_cache: OrderedDict[str, tuple[bytes, str, float]] = OrderedDict()
        self._upload_sem = asyncio.Semaphore(3)
        self._tasks: set[asyncio.Task[Any]] = set()

    def register_routes(self, app: web.Application) -> None:
        prefixes = [self.prefix] if self.prefix else [""]
        if self.prefix:
            prefixes.append("")
        for p in prefixes:
            app.router.add_get(f"{p}/moments/{{eid}}", self.handle_page)
            app.router.add_post(f"{p}/moments/{{eid}}/data", self.handle_data)
            app.router.add_post(f"{p}/moments/{{eid}}/upload", self.handle_upload)
            app.router.add_get(f"{p}/moments/{{eid}}/avatar/{{uid}}", self.handle_avatar)
            app.router.add_get(f"{p}/moments/{{eid}}/media/{{pid}}/{{index}}", self.handle_media)
            app.router.add_get(f"{p}/moments/{{eid}}/cover", self.handle_cover)
            app.router.add_post(f"{p}/moments/{{eid}}/cover", self.handle_set_cover)
            app.router.add_get(f"{p}/moments/{{eid}}/draft-cover/{{did}}", self.handle_draft_cover)
            app.router.add_get(f"{p}/moments/{{eid}}/share-cover/{{cid}}", self.handle_share_cover)

    async def close(self) -> None:
        tasks = [*self._tasks, *self._moments_media_inflight.values()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._moments_media_inflight.clear()

    @property
    def bot_token(self) -> str:
        return self.core.config.tg_bot_token

    def moments_link(
        self,
        *,
        author: str = "",
        moment_id: str = "",
        bot_username: str = "",
        signed: bool = False,
    ) -> str | None:
        if not self.base_url:
            return None
        mid_s = str(moment_id or "").strip()
        auth_s = str(author or "").strip()
        if mid_s and _MOMENT_ID_RE.fullmatch(mid_s):
            eid = f"p_{mid_s}"
        elif auth_s:
            if _MOMENT_AUTHOR_SAFE_RE.fullmatch(auth_s):
                eid = f"a_{auth_s}"
            else:
                eid = f"x_{secrets.token_hex(8)}"
                while len(self._moments_entries) >= 500:
                    self._moments_entries.popitem(last=False)
                self._moments_entries[eid] = (auth_s, "")
        else:
            eid = "feed"
        bot_clean = (bot_username or "").strip().lstrip("@")
        if not signed and self.app_name and bot_clean:
            return f"https://t.me/{bot_clean}/{quote(self.app_name)}?startapp={MOMENTS_PREFIX}{eid}"
        sig = make_moments_sig(eid, self.bot_token)
        return f"{self.base_url}/moments/{quote(eid)}?sig={sig}"

    def moments_share_link(self, draft_id: str, *, bot_username: str = "") -> str | None:
        if not self.base_url:
            return None
        eid = f"s_{draft_id}"
        bot_clean = (bot_username or "").strip().lstrip("@")
        if self.app_name and bot_clean:
            return f"https://t.me/{bot_clean}/{quote(self.app_name)}?startapp={MOMENTS_PREFIX}{eid}"
        sig = make_moments_sig(eid, self.bot_token)
        return f"{self.base_url}/moments/{quote(eid)}?sig={sig}"

    def reader_page_url(self, target_url: str) -> str:
        clean = clean_tracking_url(target_url) or target_url.strip()
        if not clean.startswith(("http://", "https://")):
            return ""
        aid = self.core.store.article_id(clean)
        return f"{self.prefix}/read/{aid}"

    # --- share drafts -----------------------------------------------------

    @staticmethod
    def _draft_bytes(draft: dict[str, Any]) -> int:
        cb = draft.get("coverBytes")
        return len(cb) if isinstance(cb, (bytes, bytearray)) else 0

    def _prune_share_drafts(self) -> None:
        cur = time.monotonic()
        for did, item in list(self._moments_share_drafts.items()):
            if cur - float(item.get("createdAt") or 0.0) > _MOMENT_SHARE_DRAFT_TTL:
                self._moments_share_drafts.pop(did, None)
        self._moments_share_draft_bytes = sum(self._draft_bytes(d) for d in self._moments_share_drafts.values())
        while (
            len(self._moments_share_drafts) > _MOMENT_SHARE_DRAFT_MAX
            or self._moments_share_draft_bytes > _MOMENT_SHARE_DRAFT_MAX_BYTES
        ):
            _, ev = self._moments_share_drafts.popitem(last=False)
            self._moments_share_draft_bytes = max(0, self._moments_share_draft_bytes - self._draft_bytes(ev))

    def _get_share_draft(self, did: str) -> dict[str, Any] | None:
        if not did:
            return None
        draft = self._moments_share_drafts.get(did)
        if draft is None:
            return None
        if time.monotonic() - float(draft.get("createdAt") or 0.0) > _MOMENT_SHARE_DRAFT_TTL:
            self._moments_share_drafts.pop(did, None)
            return None
        self._moments_share_drafts.move_to_end(did)
        return draft

    def create_moments_share_draft(
        self,
        *,
        url: str,
        title: str = "",
        kind: str = "",
        account_name: str = "",
        cover_bytes: bytes | None = None,
        text: str = "",
        auto_resolve: bool = False,
    ) -> str:
        self._prune_share_drafts()
        clean_url = _safe_http_url(url)
        share_kind = kind if kind in ("link", "article") else ("article" if _is_oa_article_url(clean_url) else "link")
        did = secrets.token_hex(8)
        raw_cover: bytes | None = None
        clean_mime = ""
        if cover_bytes:
            prep = _prepare_moment_image_upload(cover_bytes, "cover.jpg")
            if prep is not None:
                raw_cover, _, clean_mime = prep
        draft: dict[str, Any] = {
            "id": did,
            "kind": share_kind,
            "url": clean_url,
            "title": str(title or "").strip()[:_MOMENT_SHARE_TITLE_MAX],
            "accountName": str(account_name or "").strip()[:120],
            "text": str(text or "").strip()[:2000],
            "coverBytes": raw_cover,
            "coverMime": clean_mime,
            "autoResolve": bool(auto_resolve),
            "createdAt": time.monotonic(),
        }
        self._moments_share_drafts[did] = draft
        self._prune_share_drafts()
        return did

    def _serialize_share_draft(self, draft: dict[str, Any], eid: str, ticket: str) -> dict[str, Any]:
        cover_url = ""
        cover_did = ""
        if draft.get("coverBytes"):
            cover_did = str(draft["id"])
            cover_url = (
                f"{self.prefix}/moments/{quote(eid)}/draft-cover/{quote(cover_did, safe='')}"
                f"?ticket={quote(ticket, safe='')}"
            )
        return {
            "id": str(draft["id"]),
            "kind": str(draft.get("kind") or "link"),
            "url": str(draft.get("url") or ""),
            "title": str(draft.get("title") or ""),
            "accountName": str(draft.get("accountName") or ""),
            "text": str(draft.get("text") or ""),
            "coverDraftId": cover_did,
            "coverPreviewUrl": cover_url,
            "autoResolve": bool(draft.get("autoResolve")),
        }

    async def resolve_share_link(self, raw_url: str, *, eid: str = "", ticket: str = "") -> dict[str, Any]:
        proxy = str(self.core.config.article_proxy or "").strip()
        clean_url, err, _ = await _resolve_public_url(raw_url, via_proxy=bool(proxy))
        if err:
            raise ValueError(err)

        final_url = clean_url
        title = ""
        account_name = ""
        cover_url = ""
        fetched = False
        warning = ""
        try:
            body, ct, final_url = await _fetch_public_bytes(
                clean_url,
                proxy=proxy,
                max_bytes=_MOMENT_SHARE_HTML_MAX_BYTES,
            )
            if not ct or "html" in ct or "xml" in ct or "text/" in ct:
                html_text = body.decode("utf-8", errors="replace")
                meta = _extract_html_link_meta(html_text, final_url)
                title = meta["title"]
                account_name = meta["accountName"]
                cover_url = meta["coverUrl"]
                fetched = True
        except ValueError:
            raise
        except Exception as exc:
            log.debug("Could not fetch metadata for Moments share URL %s: %s", clean_url, exc)
            warning = "未能自动读取网页标题，可手动填写后发表"

        kind = "article" if _is_oa_article_url(final_url) else "link"
        cover_bytes: bytes | None = None
        if cover_url:
            with contextlib.suppress(Exception):
                img_raw, _, _ = await _fetch_public_bytes(
                    cover_url,
                    proxy=proxy,
                    max_bytes=_MOMENT_SHARE_COVER_MAX_BYTES,
                    referer=final_url,
                    accept="image/*,*/*;q=0.5",
                )
                if img_raw:
                    prep = await asyncio.to_thread(_prepare_moment_image_upload, img_raw, "cover.jpg")
                    if prep is not None:
                        cover_bytes = prep[0]

        cover_did = ""
        cover_preview = ""
        if cover_bytes:
            cover_did = self.create_moments_share_draft(
                url=final_url,
                title=title,
                kind=kind,
                account_name=account_name,
                cover_bytes=cover_bytes,
            )
            if eid and ticket:
                cover_preview = (
                    f"{self.prefix}/moments/{quote(eid)}/draft-cover/{quote(cover_did, safe='')}"
                    f"?ticket={quote(ticket, safe='')}"
                )

        if not title:
            parts = urlsplit(final_url)
            title = parts.hostname or final_url
            if fetched and not warning:
                warning = "网页未提供标题，已默认填入域名，可自行修改"

        return {
            "kind": kind,
            "url": final_url,
            "title": title,
            "accountName": account_name,
            "coverDraftId": cover_did,
            "coverPreviewUrl": cover_preview,
            "fetched": fetched,
            "warning": warning,
        }

    # --- entry & authorization -------------------------------------------

    def resolve_entry(self, eid: str) -> tuple[str, str] | None:
        if not eid or not _MOMENT_ENTRY_RE.fullmatch(eid):
            return None
        if eid == "feed":
            return "", ""
        if eid.startswith("s_") and self._get_share_draft(eid[2:]) is not None:
            return "", ""
        if eid.startswith("p_") and _MOMENT_ID_RE.fullmatch(eid[2:]):
            return "", eid[2:]
        if eid.startswith("a_") and _MOMENT_AUTHOR_SAFE_RE.fullmatch(eid[2:]):
            return eid[2:], ""
        if eid in self._moments_entries:
            self._moments_entries.move_to_end(eid)
            return self._moments_entries[eid]
        return None

    def render_shell(self, eid: str, *, sig: str = "") -> web.Response:
        resolved = self.resolve_entry(eid)
        safe_eid = eid if resolved is not None else ""
        init_author, init_mid = resolved if resolved is not None else ("", "")
        init_share_draft = eid[2:] if (safe_eid and safe_eid.startswith("s_")) else ""
        return render_miniapp_shell(
            load_moments_html_bytes(),
            {
                "base": self.prefix,
                "eid": safe_eid,
                "sig": sig,
                "initialAuthor": init_author,
                "initialMomentId": init_mid,
                "initialShareDraftId": init_share_draft,
            },
            allow_media=True,
        )

    async def handle_page(self, request: web.Request) -> web.Response:
        return self.render_shell(request.match_info["eid"], sig=request.query.get("sig", ""))

    def authorize(self, eid: str, *, init_data: str = "", ticket: str = "", sig: str = "") -> str:
        if self.resolve_entry(eid) is None:
            return "朋友圈链接无效或已过期"
        bot_token = self.bot_token
        owner_id = self.core.store.owner
        if init_data:
            uid = verify_init_data(init_data, bot_token)
            if uid is not None:
                if not owner_id or int(uid) != int(owner_id):
                    return "只有桥接账号本人可以浏览朋友圈"
                return ""
            if not (ticket and verify_handoff_ticket(ticket, f"m:{eid}", bot_token)) and not (
                sig and verify_moments_sig(sig, eid, bot_token)
            ):
                return "Telegram 身份校验失败，请从机器人消息重新打开"
            return ""
        if ticket and verify_handoff_ticket(ticket, f"m:{eid}", bot_token):
            return ""
        if sig and verify_moments_sig(sig, eid, bot_token):
            return ""
        return "请从 Telegram 机器人消息中的按钮打开朋友圈"

    def _stable_ticket(self, eid: str, incoming: str = "") -> str:
        return make_stable_handoff_ticket(f"m:{eid}", self.bot_token, incoming)

    def _note_allowed(self, eid: str, uids: set[str], pids: set[str]) -> None:
        av = self._moments_allowed_avatars.get(eid)
        if av is None:
            while len(self._moments_allowed_avatars) >= 80:
                self._moments_allowed_avatars.popitem(last=False)
            av = set()
            self._moments_allowed_avatars[eid] = av
        else:
            self._moments_allowed_avatars.move_to_end(eid)
        av.update(u for u in uids if u)
        if len(av) > 2000:
            self._moments_allowed_avatars[eid] = set(list(av)[-1000:])

        ps = self._moments_allowed_posts.get(eid)
        if ps is None:
            while len(self._moments_allowed_posts) >= 80:
                self._moments_allowed_posts.popitem(last=False)
            ps = set()
            self._moments_allowed_posts[eid] = ps
        else:
            self._moments_allowed_posts.move_to_end(eid)
        ps.update(p for p in pids if p)
        if len(ps) > 2000:
            self._moments_allowed_posts[eid] = set(list(ps)[-1000:])

    def _note_upload(self, eid: str, source_id: str) -> None:
        ups = self._moments_allowed_uploads.get(eid)
        if ups is None:
            while len(self._moments_allowed_uploads) >= 80:
                self._moments_allowed_uploads.popitem(last=False)
            ups = set()
            self._moments_allowed_uploads[eid] = ups
        else:
            self._moments_allowed_uploads.move_to_end(eid)
        ups.add(source_id)
        if len(ups) > 200:
            self._moments_allowed_uploads[eid] = set(list(ups)[-100:])

    def _note_media_kind(self, pid: str, idx: int, kind: str) -> None:
        if not pid or not kind:
            return
        key = (pid, int(idx))
        self._moments_media_kinds[key] = kind
        self._moments_media_kinds.move_to_end(key)
        while len(self._moments_media_kinds) > _MOMENTS_MEDIA_KINDS_MAX:
            self._moments_media_kinds.popitem(last=False)

    # --- enrichment -------------------------------------------------------

    async def _person_name(self, uid: str | None, fallback: str | None = None) -> str:
        return await self.core.moments.person_name(uid, fallback)

    def _register_share_cover_url(self, eid: str, raw_cover_url: str, ticket: str, *, referer: str = "") -> str:
        clean = _safe_http_url(raw_cover_url)
        if not clean:
            return ""
        cid = hashlib.sha256(clean.encode("utf-8")).hexdigest()[:16]
        ref = _safe_http_url(referer) if referer else ""
        self._oa_cover_urls[cid] = (clean, ref)
        self._oa_cover_urls.move_to_end(cid)
        while len(self._oa_cover_urls) > 512:
            self._oa_cover_urls.popitem(last=False)
        scope_key = f"m:{eid}"
        allowed = self._oa_cover_allowed.get(scope_key)
        if allowed is None:
            while len(self._oa_cover_allowed) >= 40:
                self._oa_cover_allowed.popitem(last=False)
            allowed = set()
            self._oa_cover_allowed[scope_key] = allowed
        else:
            self._oa_cover_allowed.move_to_end(scope_key)
        allowed.add(cid)
        return f"{self.prefix}/moments/{quote(eid)}/share-cover/{cid}?ticket={quote(ticket, safe='')}"

    async def _enrich_moment_for_web(
        self,
        post: dict[str, Any],
        eid: str,
        ticket: str,
        seen_uids: set[str],
        seen_pids: set[str],
        *,
        self_id: str,
    ) -> dict[str, Any]:
        pid = str(post.get("id") or "")
        deleted = bool(post.get("deleted"))
        if pid and not deleted:
            seen_pids.add(pid)
        author_id = str(post.get("author") or "").strip()
        if author_id:
            seen_uids.add(author_id)

        author_name = convert_wechat_emojis(await self._person_name(author_id, post.get("authorName")))
        t_q = quote(ticket, safe="")
        avatar_url = (
            f"{self.prefix}/moments/{quote(eid)}/avatar/{quote(author_id, safe='')}?ticket={t_q}"
            if author_id
            else ""
        )

        media_out: list[dict[str, Any]] = []
        if not deleted:
            for pos, item in enumerate(post.get("media") or []):
                if not isinstance(item, dict):
                    continue
                idx = int(item.get("index", pos))
                mkind = str(item.get("kind") or "image")
                self._note_media_kind(pid, idx, mkind)
                has_full = item.get("full") is not False
                base_m = f"{self.prefix}/moments/{quote(eid)}/media/{quote(pid, safe='')}/{idx}"
                media_out.append(
                    {
                        "index": idx,
                        "kind": mkind,
                        "full": has_full,
                        "width": item.get("width"),
                        "height": item.get("height"),
                        "durationSeconds": item.get("durationSeconds"),
                        "thumbUrl": f"{base_m}?variant=thumb&ticket={t_q}",
                        "fullUrl": f"{base_m}?variant=full&ticket={t_q}" if has_full else "",
                    }
                )

        share_out = None
        if not deleted and isinstance(post.get("share"), dict):
            sh = post["share"]
            s_icon, s_label, safe_url = share_meta(sh)
            audio_url = _safe_http_url(sh.get("audioUrl") or sh.get("lowAudioUrl"))
            open_target = safe_url or audio_url
            raw_kind = str(sh.get("kind") or "link")
            raw_source = str(sh.get("source") or "").strip()
            music_platform = _detect_music_platform(safe_url or audio_url, raw_source)
            eff_kind = raw_kind
            if raw_kind == "link" and (
                str(post.get("kind") or "") == "music" or bool(audio_url) or bool(music_platform)
            ):
                eff_kind = "music"
                s_icon = "🎵"
                s_label = "音乐"
            raw_title = convert_wechat_emojis(str(sh.get("title") or "").strip())
            raw_sub = convert_wechat_emojis(str(sh.get("subtitle") or "").strip())
            if eff_kind in ("music", "ting_listen", "ting_category"):
                raw_title, raw_sub = _split_music_title_artist(raw_title, raw_sub)
                if not raw_source and music_platform:
                    raw_source = music_platform
            raw_cover_url = _safe_http_url(sh.get("coverUrl"))
            proxy_cover = (
                self._register_share_cover_url(eid, raw_cover_url, ticket, referer=safe_url)
                if raw_cover_url
                else ""
            )
            share_out = {
                "kind": eff_kind,
                "icon": s_icon,
                "kindLabel": s_label,
                "title": raw_title,
                "subtitle": raw_sub,
                "album": convert_wechat_emojis(str(sh.get("album") or "").strip()),
                "source": raw_source,
                "url": safe_url,
                "readerUrl": self.reader_page_url(open_target) if open_target else "",
                "audioUrl": audio_url,
                "coverUrl": proxy_cover,
                "appId": str(sh.get("appId") or "").strip(),
                "itemId": str(sh.get("itemId") or "").strip(),
                "liveStatus": str(sh.get("liveStatus") or "").strip(),
            }

        loc_label = format_moment_location(post.get("location"))
        loc_out = {"label": loc_label} if loc_label else None

        likes_out: list[dict[str, Any]] = []
        for lk in post.get("likes") or []:
            if not isinstance(lk, dict):
                continue
            lu = str(lk.get("user") or "").strip()
            if lu:
                seen_uids.add(lu)
            likes_out.append({"user": lu, "name": convert_wechat_emojis(await self._person_name(lu, lk.get("name")))})

        comments_out: list[dict[str, Any]] = []
        for cm in post.get("comments") or []:
            if not isinstance(cm, dict):
                continue
            cid = str(cm.get("id") or "").strip()
            cu = str(cm.get("user") or "").strip()
            if cu:
                seen_uids.add(cu)
            rt = cm.get("replyTo") if isinstance(cm.get("replyTo"), dict) else None
            rt_user = str(rt.get("user") or "").strip() if rt else ""
            rt_id = str(rt.get("id") or "").strip() if rt else ""
            if rt_user:
                seen_uids.add(rt_user)
            rt_name = convert_wechat_emojis(await self._person_name(rt_user)) if rt_user else ""
            is_own = bool(self_id and cu == self_id)
            comments_out.append(
                {
                    "id": cid,
                    "user": cu,
                    "name": convert_wechat_emojis(await self._person_name(cu, cm.get("name"))),
                    "isOwn": is_own,
                    "canDelete": False,
                    "replyToId": rt_id,
                    "replyToUser": rt_user,
                    "replyToName": rt_name,
                    "text": convert_wechat_emojis(str(cm.get("text") or "").strip()),
                    "timeText": format_wx_moment_rel_time(cm.get("at")),
                    "imageCount": int(cm.get("imageCount") or 0),
                    "stickerCount": len(cm.get("stickers") or []),
                }
            )

        liked_by_me = bool(post.get("likedByMe")) or (
            bool(self_id) and any(lk["user"] == self_id for lk in likes_out)
        )
        is_own_post = bool(self_id and author_id == self_id)

        return {
            "id": pid,
            "author": author_id,
            "authorName": author_name,
            "authorAvatarUrl": avatar_url,
            "createdAt": post.get("createdAt"),
            "timeText": format_wx_moment_rel_time(post.get("createdAt")),
            "text": "" if deleted else convert_wechat_emojis(str(post.get("text") or "")),
            "kind": str(post.get("kind") or "text"),
            "media": media_out,
            "share": share_out,
            "location": None if deleted else loc_out,
            "likes": [] if deleted else likes_out,
            "comments": [] if deleted else comments_out,
            "likedByMe": False if deleted else liked_by_me,
            "pinned": False if deleted else bool(post.get("pinned")),
            "deleted": deleted,
            "isOwn": is_own_post,
            "canDelete": False,
            "canPin": False,
        }

    async def _enrich_notice_for_web(
        self,
        notice: dict[str, Any],
        eid: str,
        ticket: str,
        seen_uids: set[str],
        seen_pids: set[str],
    ) -> dict[str, Any]:
        nid = str(notice.get("id") or "").strip()
        mid = str(notice.get("momentId") or "").strip()
        if mid:
            seen_pids.add(mid)
        frm = str(notice.get("from") or "").strip()
        if frm:
            seen_uids.add(frm)
        rt = notice.get("replyTo") if isinstance(notice.get("replyTo"), dict) else None
        rt_user = str(rt.get("user") or "").strip() if rt else ""
        rt_id = str(rt.get("id") or "").strip() if rt else ""
        if rt_user:
            seen_uids.add(rt_user)
        from_name = convert_wechat_emojis(await self._person_name(frm, notice.get("fromName")))
        rt_name = convert_wechat_emojis(await self._person_name(rt_user)) if rt_user else ""
        avatar_url = (
            f"{self.prefix}/moments/{quote(eid)}/avatar/{quote(frm, safe='')}?ticket={quote(ticket, safe='')}"
            if frm
            else ""
        )
        return {
            "id": nid,
            "kind": str(notice.get("kind") or "other"),
            "momentId": mid,
            "from": frm,
            "fromName": from_name,
            "fromAvatarUrl": avatar_url,
            "text": convert_wechat_emojis(str(notice.get("text") or "").strip()),
            "commentId": str(notice.get("commentId") or "").strip(),
            "replyToId": rt_id,
            "replyToUser": rt_user,
            "replyToName": rt_name,
            "at": notice.get("at"),
            "timeText": format_wx_moment_rel_time(notice.get("at")),
            "unread": bool(notice.get("unread")),
            "relatedToMe": bool(notice.get("relatedToMe", True)),
        }

    # --- `/moments/{eid}/data` handler -----------------------------------

    async def handle_data(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        payload, err_resp = await read_json_payload(request)
        if err_resp is not None:
            return err_resp
        err = self.authorize(
            eid,
            init_data=str(payload.get("initData") or ""),
            ticket=str(payload.get("ticket") or ""),
            sig=str(payload.get("sig") or ""),
        )
        if err:
            return web.json_response(
                {"error": err},
                status=404 if ("无效" in err or "过期" in err) else 403,
                headers={"Cache-Control": "no-store"},
            )

        status_info = await self.core.moments.ensure_self_status()
        if status_info.get("login_state") not in ("online", "") and not status_info.get("db_ready", True):
            return web.json_response(
                {"error": "微信尚未登录，请先在 Telegram 发送 /login 登录后重试"},
                status=503,
                headers={"Cache-Control": "no-store"},
            )

        ticket = self._stable_ticket(eid, str(payload.get("ticket") or ""))
        seen_uids: set[str] = set()
        seen_pids: set[str] = set()
        self_id = str(status_info.get("wxid") or "").strip()
        self_nick = str(status_info.get("nickname") or "").strip()
        if self_id:
            seen_uids.add(self_id)

        action = str(payload.get("action") or "").strip()
        author = str(payload.get("author") or "").strip()
        moment_id = str(payload.get("momentId") or "").strip()
        before = str(payload.get("before") or "").strip() or None
        refresh = bool(payload.get("refresh"))
        try:
            limit = max(1, min(30, int(payload.get("limit") or 12)))
        except (TypeError, ValueError):
            limit = 12

        # Explicitly out-of-scope item ④: liking/commenting on others' posts
        if action in ("like", "unlike", "comment", "delete_comment"):
            return web.json_response(
                {"error": _UNSUPPORTED_INTERACTION_MSG},
                status=501,
                headers={"Cache-Control": "no-store"},
            )
        if action in ("delete_post", "set_pin"):
            return web.json_response(
                {"error": "当前 Linux 桌面零注入模式暂不支持删除或置顶朋友圈动态"},
                status=501,
                headers={"Cache-Control": "no-store"},
            )

        async def _build_profile(uid: str, fallback_name: str = "朋友圈", *, include_cover: bool = True) -> dict[str, Any]:
            uid_s = (uid or "").strip()
            is_own = bool(not uid_s or (self_id and uid_s == self_id))
            if is_own and self_id:
                uid_s = self_id
            signature = ""
            cover_url = ""
            cover_rev = ""
            if uid_s:
                seen_uids.add(uid_s)
                ct = self.core._contacts.get(uid_s) or {}
                signature = convert_wechat_emojis(str(ct.get("signature") or "").strip())
            if include_cover and (is_own or uid_s):
                got_cov = await self._get_cover_cached(uid_s)
                if got_cov is not None:
                    _, _, cover_rev = got_cov
                    cover_url = f"{self.prefix}/moments/{quote(eid)}/cover?ticket={quote(ticket, safe='')}"
                    if uid_s:
                        cover_url += f"&wxid={quote(uid_s, safe='')}"
                    if cover_rev:
                        cover_url += f"&v={quote(cover_rev, safe='')}"
            if uid_s:
                if is_own and self_nick:
                    pname = convert_wechat_emojis(self_nick)
                else:
                    pname = convert_wechat_emojis(await self._person_name(uid_s, fallback_name))
                av_url = f"{self.prefix}/moments/{quote(eid)}/avatar/{quote(uid_s, safe='')}?ticket={quote(ticket, safe='')}"
                return {
                    "id": uid_s,
                    "name": pname,
                    "avatarUrl": av_url,
                    "signature": signature,
                    "coverUrl": cover_url,
                    "coverOffset": 0,
                    "coverRevision": cover_rev,
                    "canEditCover": False,
                }
            return {
                "id": "",
                "name": convert_wechat_emojis(self_nick) if self_nick else fallback_name,
                "avatarUrl": "",
                "signature": signature,
                "coverUrl": cover_url,
                "coverOffset": 0,
                "coverRevision": cover_rev,
                "canEditCover": False,
            }

        try:
            if action == "composer_audience":
                await self.core.refresh_contacts_if_empty()
                t_q = quote(ticket, safe="")
                friends_out: list[dict[str, Any]] = []
                for cid, c in sorted(self.core._contacts.items()):
                    if not cid or cid == self_id or not _is_ordinary_wx_friend(cid):
                        continue
                    if c.get("is_group") or c.get("is_official_account"):
                        continue
                    seen_uids.add(cid)
                    disp = str(c.get("remark") or c.get("display_name") or c.get("nickname") or cid).strip()
                    rendered = convert_wechat_emojis(disp)
                    letter = char_pinyin_initial(disp[0]) if disp else "#"
                    if not ("A" <= letter <= "Z"):
                        letter = "#"
                    py = pinyin_initials(disp, py_hint=str(c.get("quan_pin") or ""))
                    friends_out.append(
                        {
                            "id": cid,
                            "name": disp,
                            "nameRendered": rendered,
                            "letter": letter,
                            "py": py,
                            "labelIds": [],
                            "avatarUrl": f"{self.prefix}/moments/{quote(eid)}/avatar/{quote(cid, safe='')}?ticket={t_q}",
                        }
                    )
                friends_out.sort(key=lambda item: (item["letter"] == "#", item["letter"], item["py"], item["name"]))
                self._note_allowed(eid, seen_uids, seen_pids)
                return web.json_response(
                    {"ticket": ticket, "friends": friends_out, "labels": []},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "resolve_link":
                raw_url = str(payload.get("url") or "").strip()
                try:
                    info = await self.resolve_share_link(raw_url, eid=eid, ticket=ticket)
                except ValueError as ve:
                    return web.json_response(
                        {"error": str(ve)},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                return web.json_response(
                    {"ticket": ticket, "ok": True, "link": info},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "create_post":
                return await self._handle_create_post(
                    eid=eid,
                    ticket=ticket,
                    payload=payload,
                    self_id=self_id,
                    seen_uids=seen_uids,
                    seen_pids=seen_pids,
                )

            if action == "notices":
                unread_only = bool(payload.get("unread"))
                try:
                    n_limit = max(1, min(100, int(payload.get("limit") or 20)))
                except (TypeError, ValueError):
                    n_limit = 20
                n_page = await self.core.wechat.moment_notices(unread=unread_only, before=before, limit=n_limit)
                n_items = [
                    await self._enrich_notice_for_web(n, eid, ticket, seen_uids, seen_pids)
                    for n in (n_page.get("items") or [])
                    if isinstance(n, dict)
                ]
                self._note_allowed(eid, seen_uids, seen_pids)
                return web.json_response(
                    {"ticket": ticket, "items": n_items, "next": n_page.get("next")},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "mark_notices_read":
                res = await self.core.wechat.mark_moment_notices_read()
                return web.json_response(
                    {
                        "ticket": ticket,
                        "ok": True,
                        "updated": int(res.get("updated") or 0),
                        "upTo": res.get("upTo"),
                        "remoteSync": str(res.get("remoteSync") or "local_only"),
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "feed_status":
                supported, feed_update, unread_notices, latest_notice_avatar = await self._feed_status_snapshot(
                    eid, ticket, seen_uids
                )
                self_published = await self._self_published_snapshot(eid, ticket, seen_uids, self_id=self_id)
                self._note_allowed(eid, seen_uids, seen_pids)
                return web.json_response(
                    {
                        "ticket": ticket,
                        "supported": supported,
                        "feedUpdate": feed_update,
                        "selfPublished": self_published,
                        "unreadNotices": unread_notices,
                        "latestNoticeAvatarUrl": latest_notice_avatar,
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if moment_id:
                if not _MOMENT_ID_RE.fullmatch(moment_id):
                    return web.json_response(
                        {"error": "朋友圈动态 ID 无效"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                raw_post = await self.core.wechat.moment(moment_id, refresh=refresh)
                enriched = await self._enrich_moment_for_web(
                    raw_post, eid, ticket, seen_uids, seen_pids, self_id=self_id
                )
                profile = await _build_profile(
                    str(raw_post.get("author") or self_id), "动态详情", include_cover=False
                )
                self._note_allowed(eid, seen_uids, seen_pids)
                return web.json_response(
                    {
                        "ticket": ticket,
                        "mode": "single",
                        "selfId": self_id,
                        "profile": profile,
                        "post": enriched,
                    },
                    headers={"Cache-Control": "no-store"},
                )

            async def _fetch_album_pinned() -> list[dict[str, Any]]:
                if not author or before:
                    return []
                try:
                    p_page = await self.core.wechat.moments(author=author, pinned=True, limit=20)
                    return [p for p in (p_page.get("items") or []) if isinstance(p, dict)]
                except WeChatdError:
                    return []

            page, profile, pinned_raw = await asyncio.gather(
                self.core.wechat.moments(author=author or None, before=before, limit=limit, refresh=refresh),
                _build_profile(author or self_id, "朋友圈"),
                _fetch_album_pinned(),
            )
            regular_items = [p for p in (page.get("items") or []) if isinstance(p, dict)]
            if pinned_raw:
                merged: list[dict[str, Any]] = []
                seen_ids: set[str] = set()
                for p in pinned_raw:
                    pid_s = str(p.get("id") or "")
                    if not pid_s or pid_s in seen_ids:
                        continue
                    seen_ids.add(pid_s)
                    merged.append({**p, "pinned": True})
                for p in regular_items:
                    pid_s = str(p.get("id") or "")
                    if pid_s and pid_s in seen_ids:
                        continue
                    if pid_s:
                        seen_ids.add(pid_s)
                    merged.append(p)
                raw_items = merged
            else:
                raw_items = regular_items

            items = [
                await self._enrich_moment_for_web(p, eid, ticket, seen_uids, seen_pids, self_id=self_id)
                for p in raw_items
            ]

            unread_notices = 0
            latest_notice_avatar = ""
            feed_status_supported = False
            feed_update: dict[str, Any] | None = None
            self_published: dict[str, Any] | None = None
            page_ids = {str(p.get("id") or "") for p in raw_items}
            is_own_album = bool(author and self_id and author == self_id)

            if not author and not before:
                feed_status_supported, feed_update, unread_notices, latest_notice_avatar = (
                    await self._feed_status_snapshot(eid, ticket, seen_uids)
                )
                if feed_status_supported and feed_update is not None:
                    latest_id = str(feed_update.get("latestMomentId") or "")
                    feed_ts = int(feed_update.get("createdAt") or 0)
                    if refresh or (latest_id and latest_id in page_ids):
                        with contextlib.suppress(WeChatdError):
                            await self.core.wechat.mark_moments_read(up_to=feed_ts if feed_ts > 0 else None)
                            self.core.moments.clear_feed_wakeup(latest_id=latest_id, up_to=feed_ts)
                            feed_update = None

            if not before and (not author or is_own_album):
                self_published = await self._self_published_snapshot(eid, ticket, seen_uids, self_id=self_id)
                if self_published is not None:
                    sp_id = str(self_published.get("momentId") or "")
                    sp_ts = int(self_published.get("createdAt") or 0)
                    if refresh or (sp_id and sp_id in page_ids):
                        self.core.moments.mark_self_moment_seen(moment_id=sp_id, up_to=sp_ts)
                        self_published = None

            share_draft_out = None
            if not before and eid.startswith("s_"):
                if draft_obj := self._get_share_draft(eid[2:]):
                    share_draft_out = self._serialize_share_draft(draft_obj, eid, ticket)

            self._note_allowed(eid, seen_uids, seen_pids)
            return web.json_response(
                {
                    "ticket": ticket,
                    "mode": "album" if author else "feed",
                    "selfId": self_id,
                    "profile": profile,
                    "items": items,
                    "next": page.get("next"),
                    "notice": page.get("notice") or "",
                    "unreadNotices": unread_notices,
                    "latestNoticeAvatarUrl": latest_notice_avatar,
                    "feedStatusSupported": feed_status_supported,
                    "feedUpdate": feed_update,
                    "selfPublished": self_published,
                    "shareDraft": share_draft_out,
                },
                headers={"Cache-Control": "no-store"},
            )
        except WeChatdError as exc:
            return web.json_response(
                {"error": moment_error_message(exc)},
                status=exc.status_code if 400 <= exc.status_code < 600 else 502,
                headers={"Cache-Control": "no-store"},
            )

    async def _handle_create_post(
        self,
        *,
        eid: str,
        ticket: str,
        payload: dict[str, Any],
        self_id: str,
        seen_uids: set[str],
        seen_pids: set[str],
    ) -> web.Response:
        raw_content = payload.get("content")
        if not isinstance(raw_content, dict):
            return web.json_response(
                {"error": MOMENT_ERRORS["invalid_moment_post"]},
                status=400,
                headers={"Cache-Control": "no-store"},
            )
        ckind = str(raw_content.get("kind") or "").strip()
        raw_text = str(raw_content.get("text") or "").replace("\r\n", "\n").replace("\r", "\n")
        if len(raw_text.encode("utf-8")) > _MOMENT_POST_TEXT_MAX_BYTES:
            return web.json_response(
                {"error": "正文内容过长（最多 64 KB）"},
                status=400,
                headers={"Cache-Control": "no-store"},
            )
        if _has_disallowed_control_chars(raw_text):
            return web.json_response(
                {"error": "正文包含不支持的控制字符"},
                status=400,
                headers={"Cache-Control": "no-store"},
            )

        allowed_ups = self._moments_allowed_uploads.get(eid) or set()
        used_sources: list[str] = []

        if ckind == "text":
            if not raw_text.strip():
                return web.json_response(
                    {"error": "发表文字内容不能为空"},
                    status=400,
                    headers={"Cache-Control": "no-store"},
                )
            content_out: dict[str, Any] = {"kind": "text", "text": raw_text}
        elif ckind == "images":
            raw_srcs = raw_content.get("sources")
            if not isinstance(raw_srcs, list) or not (1 <= len(raw_srcs) <= _MOMENT_POST_MAX_PHOTOS):
                return web.json_response(
                    {"error": f"请选择 1 至 {_MOMENT_POST_MAX_PHOTOS} 张图片"},
                    status=400,
                    headers={"Cache-Control": "no-store"},
                )
            clean_srcs: list[str] = []
            for s in raw_srcs:
                sid = str(s or "").strip()
                if not sid or sid not in allowed_ups or sid in clean_srcs:
                    return web.json_response(
                        {"error": "图片上传已失效或重复，请重新选择图片"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                clean_srcs.append(sid)
            used_sources = clean_srcs
            content_out = {"kind": "images", "text": raw_text, "sources": clean_srcs}
        elif ckind == "video":
            sid = str(raw_content.get("source") or "").strip()
            if not sid or sid not in allowed_ups:
                return web.json_response(
                    {"error": "视频上传已失效，请重新选择视频"},
                    status=400,
                    headers={"Cache-Control": "no-store"},
                )
            used_sources = [sid]
            content_out = {"kind": "video", "text": raw_text, "source": sid}
        elif ckind in ("link", "article"):
            share_url = _safe_http_url(raw_content.get("url"))
            if not share_url:
                return web.json_response(
                    {"error": "请输入有效的 http:// 或 https:// 链接"},
                    status=400,
                    headers={"Cache-Control": "no-store"},
                )
            share_title = str(raw_content.get("title") or "").strip()
            if not share_title:
                return web.json_response(
                    {"error": "分享卡片标题不能为空"},
                    status=400,
                    headers={"Cache-Control": "no-store"},
                )
            if len(share_title) > _MOMENT_SHARE_TITLE_MAX or _has_disallowed_control_chars(share_title):
                return web.json_response(
                    {"error": "分享卡片标题过长或包含不支持的控制字符"},
                    status=400,
                    headers={"Cache-Control": "no-store"},
                )
            cover_obj: dict[str, Any] | None = None
            cover_src = str(raw_content.get("coverSource") or "").strip()
            cover_did = str(raw_content.get("coverDraftId") or "").strip()
            if cover_src:
                if cover_src not in allowed_ups:
                    return web.json_response(
                        {"error": "封面图片上传已失效，请重新选择封面"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                used_sources = [cover_src]
                cover_obj = {"source": cover_src}
            elif cover_did:
                draft = self._get_share_draft(cover_did)
                if draft is not None and draft.get("coverBytes"):
                    up = await self.core.wechat.upload_moment_media(
                        draft["coverBytes"],
                        filename="cover.jpg",
                        kind="image",
                        mime=str(draft.get("coverMime") or "image/jpeg"),
                    )
                    up_id = str(up.get("id") or "").strip()
                    if up_id:
                        cover_obj = {"source": up_id}
            content_out = {
                "kind": ckind,
                "text": raw_text,
                "title": share_title,
                "url": share_url,
            }
            if cover_obj is not None:
                content_out["cover"] = cover_obj
        else:
            return web.json_response(
                {"error": MOMENT_ERRORS["invalid_moment_post"]},
                status=400,
                headers={"Cache-Control": "no-store"},
            )

        raw_vis = payload.get("visibility")
        vis_out: dict[str, Any] | None = raw_vis if isinstance(raw_vis, dict) else None
        raw_mentions = payload.get("mentions")
        mentions_out = [str(u).strip() for u in raw_mentions if str(u).strip()] if isinstance(raw_mentions, list) else None

        op = await self.core.wechat.post_moment(content_out, visibility=vis_out, mentions=mentions_out)
        state = str(op.get("state") or "succeeded")
        if state not in ("succeeded", "done", "completed"):
            msg = MOMENT_ERRORS.get(state, "动态已提交但结果未知，请刷新朋友圈确认")
            return web.json_response(
                {"error": msg, "state": state},
                status=409 if state == "needs_review" else 502,
                headers={"Cache-Control": "no-store"},
            )

        if used_sources and eid in self._moments_allowed_uploads:
            for sid in used_sources:
                self._moments_allowed_uploads[eid].discard(sid)

        res_obj = op.get("result") if isinstance(op.get("result"), dict) else {}
        new_mid = str(res_obj.get("momentId") or "").strip()
        new_post_out = None
        if new_mid and _MOMENT_ID_RE.fullmatch(new_mid):
            self.core.moments.mark_self_moment_seen(moment_id=new_mid)
            with contextlib.suppress(WeChatdError):
                raw_new = await self.core.wechat.moment(new_mid)
                if raw_new.get("id"):
                    new_post_out = await self._enrich_moment_for_web(
                        raw_new, eid, ticket, seen_uids, seen_pids, self_id=self_id
                    )

        self._note_allowed(eid, seen_uids, seen_pids)
        return web.json_response(
            {
                "ticket": ticket,
                "ok": True,
                "momentId": new_mid,
                "post": new_post_out,
                "profileError": "",
            },
            headers={"Cache-Control": "no-store"},
        )

    async def _self_published_snapshot(
        self,
        eid: str,
        ticket: str,
        seen_uids: set[str],
        *,
        self_id: str,
    ) -> dict[str, Any] | None:
        pub = self.core.moments.self_published
        if not isinstance(pub, dict):
            return None
        mid = str(pub.get("momentId") or "").strip()
        if not mid:
            return None
        author = str(pub.get("author") or self_id or "").strip()
        author_name = convert_wechat_emojis(await self._person_name(author, pub.get("authorName")))
        avatar_url = ""
        if author:
            seen_uids.add(author)
            avatar_url = f"{self.prefix}/moments/{quote(eid)}/avatar/{quote(author, safe='')}?ticket={quote(ticket, safe='')}"
        return {
            "momentId": mid,
            "author": author,
            "authorName": author_name,
            "authorAvatarUrl": avatar_url,
            "createdAt": int(pub.get("createdAt") or 0),
            "origin": str(pub.get("origin") or "local"),
        }

    async def _feed_status_snapshot(
        self,
        eid: str,
        ticket: str,
        seen_uids: set[str],
    ) -> tuple[bool, dict[str, Any] | None, int, str]:
        try:
            st = await self.core.wechat.moments_status()
        except (WeChatdError, httpx.HTTPError, OSError):
            return False, None, 0, ""

        unread_notices = max(0, int(st.get("unreadNoticeCount") or 0))
        latest_notice_avatar = ""
        if unread_notices > 0:
            with contextlib.suppress(WeChatdError):
                u_page = await self.core.wechat.moment_notices(unread=True, limit=1)
                u_items = u_page.get("items") or []
                if u_items and isinstance(u_items[0], dict):
                    u_from = str(u_items[0].get("from") or "").strip()
                    if u_from:
                        seen_uids.add(u_from)
                        latest_notice_avatar = (
                            f"{self.prefix}/moments/{quote(eid)}/avatar/{quote(u_from, safe='')}"
                            f"?ticket={quote(ticket, safe='')}"
                        )

        feed = st.get("feed")
        feed_update: dict[str, Any] | None = None
        if isinstance(feed, dict) and feed.get("hasUnread") and feed.get("latestMomentId"):
            latest_id = str(feed["latestMomentId"]).strip()
            f_author = str(feed.get("author") or "").strip()
            created_at = int(feed.get("createdAt") or 0)
            author_name = convert_wechat_emojis(await self._person_name(f_author)) if f_author else ""
            avatar_url = ""
            if f_author:
                seen_uids.add(f_author)
                avatar_url = (
                    f"{self.prefix}/moments/{quote(eid)}/avatar/{quote(f_author, safe='')}"
                    f"?ticket={quote(ticket, safe='')}"
                )
            feed_update = {
                "hasUnread": True,
                "latestMomentId": latest_id,
                "author": f_author,
                "authorName": author_name,
                "authorAvatarUrl": avatar_url,
                "createdAt": created_at,
            }
        return True, feed_update, unread_notices, latest_notice_avatar

    # --- upload, avatar, cover & media proxy endpoints --------------------

    async def handle_upload(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        err = self.authorize(
            eid,
            init_data=str(request.headers.get("X-Moments-Init-Data") or ""),
            ticket=str(request.headers.get("X-Moments-Ticket") or request.query.get("ticket") or ""),
            sig=str(request.headers.get("X-Moments-Sig") or request.query.get("sig") or ""),
        )
        if err:
            return web.json_response(
                {"error": err},
                status=404 if ("无效" in err or "过期" in err) else 403,
                headers={"Cache-Control": "no-store"},
            )

        kind = str(request.query.get("kind") or "image").strip().lower()
        if kind not in ("image", "video"):
            return web.json_response(
                {"error": MOMENT_ERRORS["moment_post_media_unsupported"]},
                status=400,
                headers={"Cache-Control": "no-store"},
            )
        max_bytes = _MOMENT_UPLOAD_VID_MAX if kind == "video" else _MOMENT_UPLOAD_IMG_MAX
        cl_hdr = request.headers.get("Content-Length")
        if cl_hdr and cl_hdr.isdigit() and int(cl_hdr) > max_bytes:
            return web.json_response(
                {"error": MOMENT_ERRORS["moment_post_media_too_large"]},
                status=413,
                headers={"Cache-Control": "no-store"},
            )

        filename = str(request.query.get("filename") or ("video.mp4" if kind == "video" else "photo.jpg")).strip()
        filename = Path(filename).name[:120] or ("video.mp4" if kind == "video" else "photo.jpg")
        req_mime = str(request.headers.get("Content-Type") or "application/octet-stream").split(";")[0].strip().lower()

        buf = bytearray()
        tmp_path: Path | None = None
        tmp_fp: Any = None
        total = 0
        head = bytearray()

        def _open_spool(initial: bytes) -> tuple[Path, Any]:
            fd, path_s = tempfile.mkstemp(prefix="wx_moment_up_")
            fp = os.fdopen(fd, "wb")
            fp.write(initial)
            return Path(path_s), fp

        async with self._upload_sem:
            try:
                async for chunk in request.content.iter_chunked(256 * 1024):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        return web.json_response(
                            {"error": MOMENT_ERRORS["moment_post_media_too_large"]},
                            status=413,
                            headers={"Cache-Control": "no-store"},
                        )
                    if len(head) < 32:
                        head.extend(chunk[: 32 - len(head)])
                    if tmp_fp is None and total > _MOMENT_UPLOAD_MEM_MAX:
                        tmp_path, tmp_fp = await asyncio.to_thread(_open_spool, bytes(buf))
                        buf.clear()
                    if tmp_fp is not None:
                        await asyncio.to_thread(tmp_fp.write, chunk)
                    else:
                        buf.extend(chunk)
                if tmp_fp is not None:
                    await asyncio.to_thread(tmp_fp.close)
                    tmp_fp = None

                if total == 0:
                    return web.json_response(
                        {"error": "上传的文件为空"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )

                if kind == "image":
                    src_arg: bytes | Path = tmp_path if tmp_path is not None else bytes(buf)
                    prep = await asyncio.to_thread(_prepare_moment_image_upload, src_arg, filename)
                    if prep is None:
                        return web.json_response(
                            {"error": MOMENT_ERRORS["moment_post_media_unsupported"]},
                            status=400,
                            headers={"Cache-Control": "no-store"},
                        )
                    img_bytes, out_name, out_mime = prep
                    up = await self.core.wechat.upload_moment_media(
                        img_bytes,
                        filename=out_name,
                        kind="image",
                        mime=out_mime,
                    )
                    out_size = len(img_bytes)
                else:
                    vcheck = _check_moment_video_upload(bytes(head), filename, req_mime)
                    if vcheck is None:
                        return web.json_response(
                            {"error": MOMENT_ERRORS["moment_post_media_unsupported"]},
                            status=400,
                            headers={"Cache-Control": "no-store"},
                        )
                    out_mime, out_ext = vcheck
                    stem = Path(filename).stem[:60] or "video"
                    out_name = f"{stem}{out_ext}"
                    src_video: bytes | Path = tmp_path if tmp_path is not None else bytes(buf)
                    up = await self.core.wechat.upload_moment_media(
                        src_video,
                        filename=out_name,
                        kind="video",
                        mime=out_mime,
                    )
                    out_size = total

                src_id = str(up.get("id") or "").strip()
                if not src_id:
                    return web.json_response(
                        {"error": "上传媒体失败，未返回文件 ID"},
                        status=502,
                        headers={"Cache-Control": "no-store"},
                    )
                self._note_upload(eid, src_id)
                ticket = self._stable_ticket(
                    eid,
                    str(request.headers.get("X-Moments-Ticket") or request.query.get("ticket") or ""),
                )
                return web.json_response(
                    {"ticket": ticket, "ok": True, "sourceId": src_id, "kind": kind, "size": out_size},
                    headers={"Cache-Control": "no-store"},
                )
            except WeChatdError as exc:
                return web.json_response(
                    {"error": moment_error_message(exc)},
                    status=exc.status_code if 400 <= exc.status_code < 600 else 502,
                    headers={"Cache-Control": "no-store"},
                )
            finally:
                if tmp_fp is not None:
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(tmp_fp.close)
                if tmp_path is not None:
                    with contextlib.suppress(Exception):
                        tmp_path.unlink(missing_ok=True)

    async def _get_avatar_cached(self, uid: str) -> tuple[bytes, str] | None:
        now = time.monotonic()
        hit = self._avatar_cache.get(uid)
        if hit is not None and now < hit[2]:
            self._avatar_cache.move_to_end(uid)
            return hit[0], hit[1]
        raw = await self.core._fetch_contact_avatar_bytes(uid)
        if not raw:
            return None
        mime = _sniff_web_image_mime(raw)
        self._avatar_cache[uid] = (raw, mime, now + 600.0)
        while len(self._avatar_cache) > 200:
            self._avatar_cache.popitem(last=False)
        return raw, mime

    async def _get_cover_cached(self, wxid: str = "") -> tuple[bytes, str, str] | None:
        now = time.monotonic()
        cached = self._own_cover_cache
        if cached is not None and cached[0] == wxid and now < cached[4]:
            return cached[1], cached[2], cached[3]
        with contextlib.suppress(WeChatdError, httpx.HTTPError, OSError):
            got = await self.core.wechat.moments_cover(wxid=wxid)
            if got is not None:
                raw, mime, rev = got
                clean_mime = _sniff_web_image_mime(raw, mime)
                self._own_cover_cache = (wxid, raw, clean_mime, rev, now + 1800.0)
                return raw, clean_mime, rev
        return None

    async def handle_avatar(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        uid = request.match_info["uid"]
        ticket = request.query.get("ticket", "")
        if not verify_handoff_ticket(ticket, f"m:{eid}", self.bot_token):
            return web.Response(status=403, text="forbidden")
        allowed = self._moments_allowed_avatars.get(eid)
        self_id = self.core.moments.self_wxid
        if (allowed is None or uid not in allowed) and not (self_id and uid == self_id):
            return web.Response(status=403, text="forbidden")
        got = await self._get_avatar_cached(uid)
        if got is None:
            return web.Response(status=404, text="not found")
        return _cached_binary_response(request, got[0], got[1], cache_control="private, max-age=300")

    async def handle_cover(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        ticket = request.query.get("ticket", "")
        if not verify_handoff_ticket(ticket, f"m:{eid}", self.bot_token):
            return web.Response(status=403, text="forbidden")
        wxid = (request.query.get("wxid") or "").strip()
        got = await self._get_cover_cached(wxid)
        if got is None:
            return web.Response(status=404, text="not found")
        return _cached_binary_response(request, got[0], got[1], cache_control="private, max-age=600")

    async def handle_set_cover(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        err = self.authorize(
            eid,
            init_data=str(request.headers.get("X-Moments-Init-Data") or ""),
            ticket=str(request.headers.get("X-Moments-Ticket") or request.query.get("ticket") or ""),
            sig=str(request.headers.get("X-Moments-Sig") or request.query.get("sig") or ""),
        )
        if err:
            return web.json_response({"error": err}, status=403, headers={"Cache-Control": "no-store"})
        return web.json_response(
            {"error": "当前 Linux 桌面零注入模式暂不支持更换朋友圈封面"},
            status=501,
            headers={"Cache-Control": "no-store"},
        )

    async def handle_draft_cover(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        did = request.match_info["did"]
        ticket = request.query.get("ticket", "")
        if not verify_handoff_ticket(ticket, f"m:{eid}", self.bot_token):
            return web.Response(status=403, text="forbidden")
        draft = self._get_share_draft(did)
        if draft is None or not draft.get("coverBytes"):
            return web.Response(status=404, text="not found")
        return _cached_binary_response(
            request,
            draft["coverBytes"],
            str(draft.get("coverMime") or "image/jpeg"),
            cache_control="private, max-age=300",
        )

    async def handle_share_cover(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        cid = request.match_info["cid"]
        if not re.fullmatch(r"[0-9a-f]{16}", cid):
            return web.Response(status=404, text="not found")
        ticket = request.query.get("ticket", "")
        if not verify_handoff_ticket(ticket, f"m:{eid}", self.bot_token):
            return web.Response(status=403, text="forbidden")
        allowed = self._oa_cover_allowed.get(f"m:{eid}")
        if not allowed or cid not in allowed:
            return web.Response(status=403, text="forbidden")
        entry = self._oa_cover_urls.get(cid)
        if not entry:
            return web.Response(status=404, text="not found")

        now = time.monotonic()
        cached = self._oa_cover_cache.get(cid)
        if cached is not None and now < cached[2]:
            return _cached_binary_response(request, cached[0], cached[1], cache_control="private, max-age=1800")

        cover_url, referer = entry
        proxy = str(self.core.config.article_proxy or "").strip()
        try:
            raw, ct, _ = await _fetch_public_bytes(
                cover_url,
                proxy=proxy,
                max_bytes=_MOMENT_SHARE_COVER_MAX_BYTES,
                referer=referer,
                accept="image/*,*/*;q=0.5",
            )
        except Exception:
            return web.Response(status=404, text="not found")
        if not raw:
            return web.Response(status=404, text="not found")
        mime = _sniff_web_image_mime(raw, ct or "image/jpeg")
        self._oa_cover_cache[cid] = (raw, mime, now + 1800.0)
        while len(self._oa_cover_cache) > 96:
            self._oa_cover_cache.popitem(last=False)
        return _cached_binary_response(request, raw, mime, cache_control="private, max-age=1800")

    def _get_cached_media(self, key: tuple[str, int, str]) -> tuple[bytes, str, str] | None:
        hit = self._moments_media_cache.get(key)
        if hit is None:
            return None
        raw, mime, etag, exp = hit
        if time.monotonic() >= exp:
            self._moments_media_cache.pop(key, None)
            self._moments_media_cache_bytes = max(0, self._moments_media_cache_bytes - len(raw))
            return None
        self._moments_media_cache.move_to_end(key)
        return raw, mime, etag

    def _put_cached_media(self, key: tuple[str, int, str], raw: bytes, mime: str, etag: str) -> None:
        if not raw or len(raw) > _MOMENTS_MEDIA_CACHE_ITEM_MAX_BYTES:
            return
        if prev := self._moments_media_cache.pop(key, None):
            self._moments_media_cache_bytes = max(0, self._moments_media_cache_bytes - len(prev[0]))
        self._moments_media_cache[key] = (raw, mime, etag, time.monotonic() + _MOMENTS_MEDIA_CACHE_TTL)
        self._moments_media_cache_bytes += len(raw)
        while (
            len(self._moments_media_cache) > _MOMENTS_MEDIA_CACHE_MAX_ITEMS
            or self._moments_media_cache_bytes > _MOMENTS_MEDIA_CACHE_MAX_BYTES
        ):
            _, evicted = self._moments_media_cache.popitem(last=False)
            self._moments_media_cache_bytes = max(0, self._moments_media_cache_bytes - len(evicted[0]))

    async def _transcode_web_moment_media(self, raw: bytes, mime: str, variant: str) -> tuple[bytes, str]:
        if mime == "image/x-wxgf":
            converted = await asyncio.to_thread(
                transcode_wxgf_to_png_or_gif, raw, ffmpeg_bin=self.core.ffmpeg_bin
            )
            if converted is not None:
                conv_bytes, conv_mime = converted
                if conv_mime == "image/png":
                    prep = await asyncio.to_thread(_prepare_moment_image_upload, conv_bytes, "wxgf.jpg")
                    if prep is not None:
                        return prep[0], prep[2]
                return conv_bytes, conv_mime
        elif mime.startswith("video/") and variant == "thumb":
            poster = await asyncio.to_thread(_extract_video_poster_jpeg, raw, self.core.ffmpeg_bin)
            if poster is not None:
                return poster, "image/jpeg"
        elif not mime.startswith("video/"):
            return raw, _sniff_web_image_mime(raw, mime)
        return raw, mime

    async def _fetch_moment_media_buffered(self, pid: str, idx: int, variant: str) -> tuple[bytes, str, str]:
        key = (pid, idx, variant)
        if cached := self._get_cached_media(key):
            return cached

        task = self._moments_media_inflight.get(key)
        if task is None:
            async def _run() -> tuple[bytes, str, str]:
                try:
                    raw, mime = await self.core.wechat.moment_media(pid, idx, variant=variant)
                except WeChatdError as err:
                    if variant != "thumb" or err.code == "moment_media_full_not_offered":
                        raise
                    raw, mime = await self.core.wechat.moment_media(pid, idx, variant="full")
                raw, mime = await self._transcode_web_moment_media(raw, mime, variant)
                etag = f'"{hashlib.sha256(raw).hexdigest()[:20]}"'
                self._put_cached_media(key, raw, mime, etag)
                return raw, mime, etag

            task = asyncio.create_task(_run())
            self._moments_media_inflight[key] = task
            task.add_done_callback(lambda _t, k=key: self._moments_media_inflight.pop(k, None))

        return await asyncio.shield(task)

    async def _proxy_moment_media_stream(
        self,
        request: web.Request,
        pid: str,
        idx: int,
        variant: str,
    ) -> web.StreamResponse:
        is_head = request.method == "HEAD"
        range_hdr = (request.headers.get("Range") or "").strip() or None
        if_range_hdr = (request.headers.get("If-Range") or "").strip() or None
        inm_hdr = None if range_hdr else ((request.headers.get("If-None-Match") or "").strip() or None)
        try:
            async with self.core.wechat.open_moment_media_stream(
                pid,
                idx,
                variant=variant,
                range_header=range_hdr,
                if_range=if_range_hdr,
                if_none_match=inm_hdr,
                method="HEAD" if is_head else "GET",
            ) as upstream:
                up_status = upstream.status_code
                if up_status >= 400 and up_status != 416:
                    await upstream.aread()
                    self.core.wechat._raise_for_payload(upstream)

                up_etag = (upstream.headers.get("etag") or "").strip()
                up_cr = (upstream.headers.get("content-range") or "").strip()
                up_cl_raw = (upstream.headers.get("content-length") or "").strip()
                up_cl = int(up_cl_raw) if up_cl_raw.isdigit() else None
                mime = (upstream.headers.get("content-type") or "application/octet-stream").split(";")[0].strip().lower()

                if up_status == 304:
                    h304 = {
                        "Cache-Control": "private, max-age=1800, immutable",
                        "X-Content-Type-Options": "nosniff",
                        "Accept-Ranges": "bytes",
                    }
                    if up_etag:
                        h304["ETag"] = up_etag
                    return web.Response(status=304, headers=h304)

                if up_status == 416:
                    h416 = {"Cache-Control": "no-store", "Accept-Ranges": "bytes"}
                    if up_cr:
                        h416["Content-Range"] = up_cr
                    return web.Response(status=416, headers=h416)

                hdrs: dict[str, str] = {
                    "Cache-Control": "private, max-age=1800",
                    "X-Content-Type-Options": "nosniff",
                    "Accept-Ranges": "bytes",
                }
                if up_etag:
                    hdrs["ETag"] = up_etag
                if up_status == 206 and up_cr:
                    hdrs["Content-Range"] = up_cr
                resp = web.StreamResponse(status=up_status, headers=hdrs)
                resp.content_type = mime
                if up_cl is not None:
                    resp.content_length = up_cl
                await resp.prepare(request)
                if not is_head:
                    async for chunk in upstream.aiter_bytes(_MOMENTS_STREAM_CHUNK_BYTES):
                        if chunk:
                            await resp.write(chunk)
                await resp.write_eof()
                return resp
        except WeChatdError as exc:
            return web.json_response(
                {"error": moment_error_message(exc)},
                status=exc.status_code if 400 <= exc.status_code < 600 else 502,
                headers={"Cache-Control": "no-store"},
            )

    async def handle_media(self, request: web.Request) -> web.StreamResponse:
        eid = request.match_info["eid"]
        pid = request.match_info["pid"]
        idx_s = request.match_info["index"]
        ticket = request.query.get("ticket", "")
        if not verify_handoff_ticket(ticket, f"m:{eid}", self.bot_token):
            return web.Response(status=403, text="forbidden")
        if not _MOMENT_ID_RE.fullmatch(pid) or not idx_s.isdigit():
            return web.Response(status=404, text="not found")
        allowed_posts = self._moments_allowed_posts.get(eid)
        if allowed_posts is None or pid not in allowed_posts:
            return web.Response(status=403, text="forbidden")
        variant = request.query.get("variant", "full")
        if variant not in ("thumb", "full"):
            variant = "full"
        idx = int(idx_s)

        cached = self._get_cached_media((pid, idx, variant))
        is_video = self._moments_media_kinds.get((pid, idx)) == "video"
        if cached is None and is_video and variant == "full":
            return await self._proxy_moment_media_stream(request, pid, idx, variant)

        try:
            raw, mime, etag = cached if cached is not None else await self._fetch_moment_media_buffered(pid, idx, variant)
        except WeChatdError as exc:
            return web.json_response(
                {"error": moment_error_message(exc)},
                status=exc.status_code if 400 <= exc.status_code < 600 else 502,
                headers={"Cache-Control": "no-store"},
            )

        headers = {
            "Cache-Control": "private, max-age=1800, immutable",
            "ETag": etag,
            "X-Content-Type-Options": "nosniff",
            "Accept-Ranges": "bytes",
        }
        inm = (request.headers.get("If-None-Match") or "").strip()
        if inm and not request.headers.get("Range") and (inm == etag or inm == "*"):
            return web.Response(status=304, headers=headers)

        total = len(raw)
        rng = _parse_single_http_range(request.headers.get("Range"), total)
        if rng == "invalid":
            return web.Response(
                status=416,
                headers={"Content-Range": f"bytes */{total}", "Cache-Control": "no-store"},
            )
        if isinstance(rng, tuple):
            start, end = rng
            headers["Content-Range"] = f"bytes {start}-{end}/{total}"
            return web.Response(status=206, body=raw[start : end + 1], content_type=mime, headers=headers)
        return web.Response(status=200, body=raw, content_type=mime, headers=headers)


# ---------------------------------------------------------------------------
# MomentsService: Real-time Telegram notice pushes, TTL cleanup & commands
# ---------------------------------------------------------------------------


class MomentsService:
    """Coordinates real-time `moment_notice.*` Telegram notifications and `/moments` (`/pyq`) commands."""

    def __init__(self, core: BridgeCore) -> None:
        self.core = core
        self.self_wxid: str = ""
        self.self_nickname: str = ""
        self._notices_read_up_to: int = 0
        self._feed_read_up_to: int = 0
        self.feed_wakeup: dict[str, Any] | None = None
        self.self_published: dict[str, Any] | None = None
        self._self_seen_ids: OrderedDict[str, None] = OrderedDict()
        self._self_seen_up_to: int = 0

    @property
    def web(self) -> MomentsWebController | None:
        reader = getattr(self.core, "reader", None)
        if reader is None or not reader.enabled:
            return None
        return reader.moments

    async def ensure_self_status(self) -> dict[str, Any]:
        try:
            st = await self.core.wechat.status()
        except (WeChatdError, httpx.HTTPError, OSError):
            return {"login_state": "", "wxid": self.self_wxid, "nickname": self.self_nickname, "db_ready": False}
        wxid = str(st.get("wxid") or "").strip()
        nick = str(st.get("nickname") or "").strip()
        if wxid:
            self.self_wxid = wxid
        if nick:
            self.self_nickname = nick
        return st

    async def person_name(self, uid: str | None, fallback: str | None = None) -> str:
        uid_s = str(uid or "").strip()
        fb = str(fallback or "").strip()
        if uid_s and self.self_wxid and uid_s == self.self_wxid:
            return "我"
        if uid_s and not is_group_wxid(uid_s):
            await self.core.refresh_contacts_if_empty()
            c = self.core._contacts.get(uid_s)
            if isinstance(c, dict):
                name = str(c.get("remark") or c.get("display_name") or c.get("nickname") or "").strip()
                if name:
                    return name
        return fb or uid_s or "未知用户"

    def clear_feed_wakeup(self, *, latest_id: str = "", up_to: int = 0) -> None:
        if up_to > 0 and up_to > self._feed_read_up_to:
            self._feed_read_up_to = up_to
        if isinstance(self.feed_wakeup, dict):
            w_id = str(self.feed_wakeup.get("latestMomentId") or "")
            w_ts = int(self.feed_wakeup.get("createdAt") or 0)
            if (latest_id and w_id == latest_id) or (up_to > 0 and (w_ts <= 0 or up_to >= w_ts)):
                self.feed_wakeup = None

    def mark_self_moment_seen(self, *, moment_id: str = "", up_to: int = 0) -> None:
        mid = str(moment_id or "").strip()
        if mid:
            self._self_seen_ids[mid] = None
            self._self_seen_ids.move_to_end(mid)
            while len(self._self_seen_ids) > 64:
                self._self_seen_ids.popitem(last=False)
        if up_to > 0 and up_to > self._self_seen_up_to:
            self._self_seen_up_to = up_to
        if isinstance(self.self_published, dict):
            p_id = str(self.self_published.get("momentId") or "")
            p_ts = int(self.self_published.get("createdAt") or 0)
            if (mid and p_id == mid) or (up_to > 0 and (p_ts <= 0 or up_to >= p_ts)):
                self.self_published = None

    # --- TTL auto-delete scheduling ---------------------------------------

    def _schedule_delete_notice(self, notice_id: str, chat_id: int, msg_id: int, delay: float) -> None:
        wait = max(0.0, float(delay))

        async def _drop() -> None:
            if wait > 0:
                await asyncio.sleep(wait)
            with contextlib.suppress(Exception):
                await self.core.bot.delete_messages(chat_id, [msg_id])
            if not getattr(self.core.store, "_closed", False):
                self.core.store.mark_moment_notice_deleted(notice_id)

        task = asyncio.create_task(_drop())
        self.core._notice_tasks.add(task)
        task.add_done_callback(self.core._notice_tasks.discard)

    def resume_notice_cleanups(self) -> None:
        ttl = self.core.config.moment_notice_ttl_sec
        if ttl is None or ttl < 0:
            return
        now = time.time()
        for rec in self.core.store.pending_moment_notices():
            remaining = max(0.0, float(rec["created_at"]) + float(ttl) - now)
            self._schedule_delete_notice(rec["notice_id"], int(rec["tg_chat"]), int(rec["tg_msg"]), remaining)

    # --- SSE event handlers -----------------------------------------------

    async def on_moment_notice_committed(self, data: dict[str, Any]) -> None:
        owner = self.core.store.owner
        if owner is None:
            return
        nid = str(data.get("id") or "").strip()
        mid = str(data.get("momentId") or "").strip()
        if not nid or not mid:
            return
        if self.core.store.get_moment_notice(nid) is not None:
            return
        if data.get("unread") is False:
            return

        if not self.self_wxid:
            await self.ensure_self_status()

        frm = str(data.get("from") or "").strip()
        if frm and self.self_wxid and frm == self.self_wxid:
            return
        try:
            at_ts = int(data["at"]) if data.get("at") is not None else 0
        except (TypeError, ValueError):
            at_ts = 0
        if at_ts > 0 and self._notices_read_up_to > 0 and at_ts <= self._notices_read_up_to:
            return

        kind = str(data.get("kind") or "other").strip().lower()
        from_name = await self.person_name(frm, data.get("fromName"))
        comment_text = str(data.get("text") or "").strip()
        reply_target = ""
        if kind == "reply" and isinstance(data.get("replyTo"), dict):
            rt_user = str(data["replyTo"].get("user") or "").strip()
            if rt_user:
                reply_target = "你" if (self.self_wxid and rt_user == self.self_wxid) else await self.person_name(rt_user)

        post_snippet = ""
        with contextlib.suppress(WeChatdError, httpx.HTTPError, OSError):
            post = await self.core.wechat.moment(mid, refresh=False)
            post_snippet = moment_post_snippet(post)

        buttons = None
        if self.web is not None:
            bot_uname = await self.core._get_bot_username()
            url = self.web.moments_link(moment_id=mid, bot_username=bot_uname)
            if url:
                buttons = [[Button.url("📸 查看动态", url)]]

        msg_html = format_moment_notice_html(
            kind,
            from_name,
            comment_text,
            reply_target,
            post_snippet,
            with_open_prompt=bool(buttons),
        )
        sent = await self.core.bot.send_message(
            int(owner),
            msg_html,
            parse_mode="html",
            buttons=buttons,
            link_preview=False,
        )
        sent_id = getattr(sent, "id", None)
        if sent_id is not None:
            self.core.store.save_moment_notice(
                nid,
                mid,
                str(data.get("commentId") or "").strip(),
                int(owner),
                int(sent_id),
                msg_html,
            )
            ttl = self.core.config.moment_notice_ttl_sec
            if ttl is not None and ttl >= 0:
                self._schedule_delete_notice(nid, int(owner), int(sent_id), float(ttl))

    async def on_moment_notice_read(self, data: dict[str, Any]) -> None:
        try:
            up_to = int(data["upTo"]) if data.get("upTo") is not None else 0
        except (TypeError, ValueError):
            up_to = 0
        if up_to > self._notices_read_up_to:
            self._notices_read_up_to = up_to

    async def on_moment_feed_updated(self, data: dict[str, Any]) -> None:
        latest_id = str(data.get("latestMomentId") or "").strip()
        if not latest_id:
            return
        author = str(data.get("author") or "").strip()
        if author and self.self_wxid and author == self.self_wxid:
            return
        created_at = int(data.get("createdAt") or 0)
        if created_at > 0 and self._feed_read_up_to > 0 and created_at <= self._feed_read_up_to:
            return
        self.feed_wakeup = {
            "latestMomentId": latest_id,
            "author": author,
            "authorName": str(data.get("authorName") or "").strip(),
            "createdAt": created_at,
        }

    async def on_moment_feed_read(self, data: dict[str, Any]) -> None:
        up_to = int(data.get("upTo") or 0)
        self.clear_feed_wakeup(up_to=up_to)

    async def on_moment_published(self, data: dict[str, Any]) -> None:
        mid = str(data.get("momentId") or "").strip()
        if not mid or mid in self._self_seen_ids:
            return
        created_at = int(data.get("createdAt") or 0)
        if created_at > 0 and self._self_seen_up_to > 0 and created_at <= self._self_seen_up_to:
            return
        self.self_published = {
            "momentId": mid,
            "author": str(data.get("author") or self.self_wxid or "").strip(),
            "authorName": str(data.get("authorName") or "").strip(),
            "createdAt": created_at,
            "origin": str(data.get("origin") or "local"),
        }

    # --- `/moments` & `/pyq` Telegram command handlers --------------------

    async def handle_command(
        self,
        *,
        arg: str,
        chat_id: int,
        topic_id: int = 0,
        is_private: bool = True,
        reply_to_msg_id: int | None = None,
    ) -> str:
        async def _reply(text: str, *, buttons: Any = None) -> str:
            kwargs: dict[str, Any] = {"parse_mode": "html", "link_preview": False}
            if buttons is not None:
                kwargs["buttons"] = buttons
            target_reply = reply_to_msg_id or (topic_id if topic_id > 0 else None)
            if target_reply:
                kwargs["reply_to"] = target_reply
            await self.core.bot.send_message(chat_id, text, **kwargs)
            return text

        web_ctrl = self.web
        if web_ctrl is None:
            return await _reply(_MOMENTS_NO_WEB_APP)

        st = await self.ensure_self_status()
        if st.get("login_state") not in ("online", "") and not st.get("db_ready", True):
            return await _reply("🔐 微信尚未登录，请先发送 <code>/login</code> 完成微信登录后再查看或发表朋友圈。")

        bot_uname = await self.core._get_bot_username()
        raw = (arg or "").strip()

        if not is_private:
            return await self._handle_bridged_chat_command(
                raw=raw,
                chat_id=chat_id,
                topic_id=topic_id,
                reply_to_msg_id=reply_to_msg_id,
                bot_uname=bot_uname,
                reply_fn=_reply,
            )

        if not raw:
            link = web_ctrl.moments_link(bot_username=bot_uname)
            return await _reply(_MOMENTS_OPEN_PROMPT, buttons=[[Button.url("📸 朋友圈", link)]])

        low = raw.lower()
        if low in ("help", "?", "帮助"):
            return await _reply(
                "<b>📸 微信朋友圈（Mini App）</b>\n\n"
                "• <code>/moments</code> — 打开朋友圈时间线（别名 <code>/pyq</code>）\n"
                "• <code>/moments 好友名或拼音首字母</code> — 打开指定好友的朋友圈\n"
                "• <code>/moments me</code> — 打开我的朋友圈\n"
                "• <code>/moments 动态ID</code> — 打开指定朋友圈动态\n"
                "• <code>/pyq https://... [配文]</code> — 分享网页或公众号文章到朋友圈\n\n"
                "💡 在朋友圈页面右上角点击相机按钮即可发纯文字、1～9 张图片或视频动态；"
                "在任意已绑定会话中回复链接消息发送 <code>/pyq</code> 可一键转发到朋友圈。"
            )

        share_url, share_caption = split_leading_url(raw)
        if share_url:
            did = web_ctrl.create_moments_share_draft(url=share_url, text=share_caption, auto_resolve=True)
            slink = web_ctrl.moments_share_link(did, bot_username=bot_uname)
            return await _reply(
                f"点击下方按钮在朋友圈发布页中预览并发表：\n<code>{escape_html(_short(share_url, 80))}</code>",
                buttons=[[Button.url("📸 分享链接到朋友圈", slink)]],
            )

        if raw.isdigit() and len(raw) >= 10:
            link = web_ctrl.moments_link(moment_id=raw, bot_username=bot_uname)
            return await _reply(_MOMENTS_OPEN_PROMPT, buttons=[[Button.url("查看朋友圈动态", link)]])

        if low in _SELF_TOKENS:
            if not self.self_wxid:
                return await _reply("⚠️ 暂时无法获取你的微信账号 ID，请稍后重试。")
            link = web_ctrl.moments_link(author=self.self_wxid, bot_username=bot_uname)
            return await _reply(_MOMENTS_OPEN_PROMPT, buttons=[[Button.url("我的朋友圈", link)]])

        if raw.startswith("wxid_"):
            name = await self.person_name(raw)
            link = web_ctrl.moments_link(author=raw, bot_username=bot_uname)
            return await _reply(_MOMENTS_OPEN_PROMPT, buttons=[[Button.url(f"{_short(name, 24)}的朋友圈", link)]])

        await self.core.refresh_contacts_if_empty()
        ranked = search_contacts_ranked(list(self.core._contacts.values()), raw, limit=8)
        cands = [
            c
            for c in ranked
            if isinstance(c, dict)
            and c.get("wxid")
            and _is_ordinary_wx_friend(str(c["wxid"]))
            and not c.get("is_group")
            and not c.get("is_official_account")
        ]
        if not cands:
            return await _reply(
                f"没有找到匹配「<b>{escape_html(raw)}</b>」的微信好友。\n\n"
                "发送 <code>/moments</code> 打开朋友圈时间线，或换个好友备注/昵称/拼音首字母重试。"
            )
        if len(cands) == 1:
            cid = str(cands[0]["wxid"])
            cname = str(cands[0].get("remark") or cands[0].get("display_name") or cands[0].get("nickname") or cid)
            link = web_ctrl.moments_link(author=cid, bot_username=bot_uname)
            return await _reply(_MOMENTS_OPEN_PROMPT, buttons=[[Button.url(f"{_short(cname, 22)}的朋友圈", link)]])

        buttons = []
        for c in cands:
            cid = str(c["wxid"])
            cname = str(c.get("remark") or c.get("display_name") or c.get("nickname") or cid)
            link = web_ctrl.moments_link(author=cid, bot_username=bot_uname)
            buttons.append([Button.url(f"{_short(cname, 22)}的朋友圈", link)])
        return await _reply(f"找到 {len(cands)} 位匹配「<b>{escape_html(raw)}</b>」的好友：", buttons=buttons)

    async def _handle_bridged_chat_command(
        self,
        *,
        raw: str,
        chat_id: int,
        topic_id: int,
        reply_to_msg_id: int | None,
        bot_uname: str,
        reply_fn: Any,
    ) -> str:
        web_ctrl = self.web
        assert web_ctrl is not None

        direct_url, direct_caption = split_leading_url(raw)
        if direct_url:
            did = web_ctrl.create_moments_share_draft(url=direct_url, text=direct_caption, auto_resolve=True)
            slink = web_ctrl.moments_share_link(did, bot_username=bot_uname)
            return await reply_fn(
                f"点击下方按钮在朋友圈发布页中预览并发表：\n<code>{escape_html(_short(direct_url, 80))}</code>",
                buttons=[[Button.url("📸 分享链接到朋友圈", slink)]],
            )

        if reply_to_msg_id:
            snippet = self.core._msg_snippets.get((chat_id, reply_to_msg_id))
            replied_text = snippet[1] if snippet else ""
            if not replied_text and hasattr(self.core.bot, "get_messages"):
                with contextlib.suppress(Exception):
                    msgs = await self.core.bot.get_messages(chat_id, ids=[reply_to_msg_id])
                    if msgs and msgs[0] is not None:
                        replied_text = str(getattr(msgs[0], "raw_text", "") or getattr(msgs[0], "message", "") or "")
            share_url = extract_first_http_url(replied_text)
            if not share_url:
                return await reply_fn("这条消息不包含可分享的网页或公众号文章链接。")
            first_line = replied_text.splitlines()[0].strip() if replied_text else ""
            title = first_line if (first_line and not first_line.startswith(("http://", "https://"))) else ""
            did = web_ctrl.create_moments_share_draft(
                url=share_url,
                title=title,
                text=raw,
                auto_resolve=not bool(title),
            )
            slink = web_ctrl.moments_share_link(did, bot_username=bot_uname)
            preview = _fmt_wx_html(_short(title, 60)) if title else f"<code>{escape_html(_short(share_url, 60))}</code>"
            return await reply_fn(
                f"已准备好分享卡片：{preview}\n点击下方按钮在朋友圈发布页中配文并发表：",
                buttons=[[Button.url("📸 转发到朋友圈", slink)]],
            )

        wx_thread = (
            self.core.store.thread_for_topic(chat_id, topic_id)
            if topic_id > 0
            else (self.core.store.thread_for_chat(chat_id) or self.core.store.thread_for_topic_group(chat_id))
        )
        if not wx_thread:
            link = web_ctrl.moments_link(bot_username=bot_uname)
            return await reply_fn(_MOMENTS_OPEN_PROMPT, buttons=[[Button.url("📸 朋友圈", link)]])
        if is_group_wxid(wx_thread):
            return await reply_fn(
                "👥 这是微信群聊，没有群朋友圈。请私聊机器人发送 <code>/moments</code> 打开朋友圈，"
                "或在群里回复链接/公众号文章消息发送 <code>/pyq</code> 转发到朋友圈。"
            )
        name = await self.person_name(wx_thread)
        link = web_ctrl.moments_link(author=wx_thread, bot_username=bot_uname)
        return await reply_fn(_MOMENTS_OPEN_PROMPT, buttons=[[Button.url(f"{_short(name, 24)}的朋友圈", link)]])
