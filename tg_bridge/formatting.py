"""Rich message formatting, WeChat emoji mapping, link cards/covers, Venue builder, and offline 49/19 HTML export."""
from __future__ import annotations

import asyncio
import html
import io
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from .emojis import (
    WECHAT_EMOJI_MAP,
    convert_unicode_to_wechat_emojis,
    convert_wechat_emojis,
)
from .store import Store
from .webapp.net import stream_public_http

__all__ = [
    "WECHAT_EMOJI_MAP",
    "build_location_venue",
    "build_wechat_quote_prefix",
    "chat_history_filename",
    "convert_unicode_to_wechat_emojis",
    "convert_wechat_emojis",
    "detect_link_platform",
    "enrich_link_metadata",
    "escape_html",
    "fetch_link_cover_photo",
    "format_chat_history_summary",
    "format_contact_card",
    "format_link_card",
    "format_location",
    "format_oa_single_push_caption",
    "format_pat",
    "format_quote_blockquote",
    "format_red_packet",
    "format_revoke_notice",
    "format_sender_header",
    "format_system",
    "format_telegram_jump_url",
    "format_text_message",
    "format_transfer",
    "format_xhs_caption",
    "localize_chat_history_text",
    "localize_chat_history_title",
    "render_chat_history_html",
    "truncate_text",
]

_OG_TITLE_RE = re.compile(
    r'<meta[^>]+(?:property|name)=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_OG_DESC_RE = re.compile(
    r'<meta[^>]+(?:property|name)=["\']og:description["\'][^>]+content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_OG_IMAGE_RE = re.compile(
    r'<meta[^>]+(?:property|name)=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_OG_SITE_NAME_RE = re.compile(
    r'<meta[^>]+(?:property|name)=["\']og:site_name["\'][^>]+content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_MP_NICKNAME_JS_RE = re.compile(
    r'(?:\bvar\s+nickname\s*=\s*(?:(?:htmlDecode|JsDecode)\s*\(\s*)?["\']([^"\']+)["\']|'
    r'\bnick_?name\s*[:=]\s*(?:(?:htmlDecode|JsDecode)\s*\(\s*)?["\']([^"\']+)["\'])',
    re.IGNORECASE,
)
_MP_JS_NAME_EL_RE = re.compile(
    r'id=["\']js_name["\'][^>]*>\s*([^<]{1,80}?)\s*<',
    re.IGNORECASE,
)
_MP_CDN_COVER_RE = re.compile(
    r'\bmsg_cdn_url\s*=\s*["\'](https?://[^"\']+)["\']',
    re.IGNORECASE,
)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_SAFE_FILE_RE = re.compile(r"[^\w\u4e00-\u9fff.-]+")


def escape_html(text: str | None) -> str:
    return html.escape(str(text or ""), quote=False)


def truncate_text(text: str, max_len: int = 200) -> str:
    s = text.strip()
    if len(s) <= max_len:
        return s
    return s[: max(1, max_len - 1)].rstrip() + "…"


def format_telegram_jump_url(tg_chat: int, tg_topic: int = 0, tg_msg: int = 0) -> str | None:
    """Build a `https://t.me/c/<channel_id>/...` deep link for supergroups and forum topics."""
    s = str(int(tg_chat))
    if not (s.startswith("-100") and len(s) > 4):
        return None
    channel_id = s[4:]
    if tg_topic > 0:
        if tg_msg > 0 and tg_msg != tg_topic:
            return f"https://t.me/c/{channel_id}/{tg_topic}/{tg_msg}"
        return f"https://t.me/c/{channel_id}/{tg_topic}"
    return f"https://t.me/c/{channel_id}/{max(1, int(tg_msg or 1))}"


def format_sender_header(
    sender_name: str,
    *,
    is_group: bool = False,
    is_sender: bool = False,
    mentioned_me: bool = False,
) -> str:
    if is_sender:
        return "<b>我 (手机端)</b>\n" if not is_group else f"<b>{escape_html(sender_name or '我')}</b>\n"
    if mentioned_me:
        who = escape_html(sender_name or ("群成员" if is_group else ""))
        return f"<b>🔔@我 · {who}</b>\n" if who else "<b>🔔@我</b>\n"
    if is_group and sender_name:
        return f"<b>{escape_html(sender_name)}</b>\n"
    return ""


def format_quote_blockquote(quote: dict[str, Any] | None) -> str:
    if not quote:
        return ""
    sender = escape_html(str(quote.get("sender_name") or ""))
    full_text = str(quote.get("text") or "").strip()
    partial = str(quote.get("partial_text") or "").strip()
    qtype = str(quote.get("type") or "text").strip().lower()
    if qtype == "chat_history" and full_text:
        full_text = localize_chat_history_text(full_text)
    if partial and full_text and qtype not in ("", "text") and partial != full_text:
        raw_text = f"{full_text} · 「{partial}」"
    elif partial:
        raw_text = f"「{partial}」"
    else:
        raw_text = full_text
    body = escape_html(convert_wechat_emojis(truncate_text(raw_text, 240)))
    if sender and body:
        return f"<blockquote><b>{sender}</b>: {body}</blockquote>\n"
    if body:
        return f"<blockquote>{body}</blockquote>\n"
    return ""


def build_wechat_quote_prefix(sender_name: str, text: str, *, max_len: int = 80) -> str:
    """Build outgoing WeChat text quote prefix when replying in Telegram."""
    who = (sender_name or "对方").strip()
    excerpt = truncate_text(" ".join((text or "").split()), max_len=max_len) or "[消息]"
    return f"「{who}：{excerpt}」\n- - - - - - - - - - - - - - -\n"


def format_text_message(
    text: str,
    *,
    sender_name: str = "",
    is_group: bool = False,
    is_sender: bool = False,
    mentioned_me: bool = False,
    quote: dict[str, Any] | None = None,
    quote_mapped: bool = False,
) -> str:
    parts: list[str] = []
    hdr = format_sender_header(
        sender_name,
        is_group=is_group,
        is_sender=is_sender,
        mentioned_me=mentioned_me,
    )
    if hdr:
        parts.append(hdr)
    if quote and not quote_mapped:
        parts.append(format_quote_blockquote(quote))
    converted = convert_wechat_emojis(text or "")
    parts.append(escape_html(converted))
    return "".join(parts).strip()


# --- rich link cards & cover fetching -------------------------------------
def detect_link_platform(url: str, app_name: str = "") -> tuple[str, str]:
    """Return `(badge_emoji, platform_label)` for known platforms."""
    host = (urlparse(url or "").netloc or "").lower()
    if "mp.weixin.qq.com" in host:
        return "📰", "微信公众号"
    if "bilibili.com" in host or "b23.tv" in host:
        return "📺", "哔哩哔哩"
    if "douyin.com" in host or "iesdouyin.com" in host:
        return "🎵", "抖音"
    if "xiaohongshu.com" in host or "xhslink.com" in host:
        return "📕", "小红书"
    if app_name:
        return "🔗", app_name
    return "🔗", host or "链接"


def format_link_card(
    link: dict[str, Any],
    *,
    sender_name: str = "",
    is_group: bool = False,
    is_sender: bool = False,
    mentioned_me: bool = False,
    cached_article: dict[str, Any] | None = None,
) -> tuple[str, str | None, str | None]:
    """Render a Telegram HTML link card and optional `(button_label, button_url)`."""
    raw_app_type = link.get("app_type")
    app_type = int(raw_app_type) if str(raw_app_type or "").isdigit() else None
    is_mini_program = bool(app_type in (33, 36) or isinstance(link.get("mini_program"), dict))

    url = "" if is_mini_program else str((cached_article or {}).get("url") or link.get("url") or "").strip()
    title = str(
        link.get("title")
        or (cached_article or {}).get("title")
        or url
        or ("微信小程序" if is_mini_program else "分享链接")
    ).strip()
    desc = str(link.get("description") or (cached_article or {}).get("description") or "").strip()
    source = str(
        link.get("source_name")
        or (cached_article or {}).get("account")
        or link.get("app_name")
        or ""
    ).strip()
    app_name = str(link.get("app_name") or "").strip()
    if is_mini_program:
        badge, platform = "🧩", "小程序"
    else:
        badge, platform = detect_link_platform(url, app_name)

    lines: list[str] = []
    hdr = format_sender_header(
        sender_name,
        is_group=is_group,
        is_sender=is_sender,
        mentioned_me=mentioned_me,
    ).rstrip("\n")
    if hdr:
        lines.append(hdr)

    label = f"{badge} <b>{escape_html(source or platform)}</b>"
    lines.append(label)
    if url:
        lines.append(f'<a href="{html.escape(url, quote=True)}">{escape_html(convert_wechat_emojis(title))}</a>')
    else:
        lines.append(f"<b>{escape_html(convert_wechat_emojis(title))}</b>")
    if desc and desc != title:
        lines.append(f"<blockquote>{escape_html(convert_wechat_emojis(truncate_text(desc, 220)))}</blockquote>")

    btn_label = f"{badge} 打开{platform}" if url else None
    return "\n".join(lines), btn_label, (url or None)


def _convert_webp_to_jpeg(raw: bytes) -> bytes:
    from PIL import Image, ImageOps

    from .mem import configure_pil_plugins

    configure_pil_plugins()
    with Image.open(io.BytesIO(raw)) as img:
        out = io.BytesIO()
        ImageOps.exif_transpose(img).convert("RGB").save(out, format="JPEG", quality=90)
        return out.getvalue()


async def enrich_link_metadata(
    url: str,
    store: Store | None = None,
    http_client: httpx.AsyncClient | None = None,
    *,
    timeout: float = 5.0,
    max_bytes: int = 128 * 1024,
) -> dict[str, Any] | None:
    """Optionally fetch lightweight OpenGraph metadata (including `og:image`) and cache in `article_cache`."""
    if not url or not url.startswith(("http://", "https://")):
        return None
    if store is not None:
        cached = store.get_cached_article(url)
        if cached:
            return cached

    got = await stream_public_http(
        url,
        http_client=http_client,
        max_bytes=max_bytes,
        timeout=timeout,
        headers={"User-Agent": "Mozilla/5.0 (compatible; WeChatLinuxBridge/0.2)"},
        abort_on_overflow=False,
    )
    if got is None:
        return None
    raw_bytes, ct, charset, final_url = got
    if ct and not (ct.startswith("text/") or "html" in ct or "xml" in ct or "xhtml" in ct):
        return None
    try:
        body = raw_bytes.decode(charset or "utf-8", errors="replace")[:65536]
    except LookupError:
        body = raw_bytes.decode("utf-8", errors="replace")[:65536]

    og_title = _OG_TITLE_RE.search(body)
    og_desc = _OG_DESC_RE.search(body)
    og_img = _OG_IMAGE_RE.search(body)
    raw_title = og_title.group(1) if og_title else ""
    if not raw_title:
        t_match = _TITLE_RE.search(body)
        raw_title = t_match.group(1) if t_match else ""

    raw_cover = html.unescape(og_img.group(1)).strip() if og_img else ""
    if not raw_cover:
        m_cdn = _MP_CDN_COVER_RE.search(body)
        if m_cdn:
            raw_cover = html.unescape(m_cdn.group(1)).strip()

    raw_account = ""
    host_low = (urlparse(final_url or url).hostname or "").lower()
    if "mp.weixin.qq.com" in host_low:
        if m_nick := _MP_NICKNAME_JS_RE.search(body):
            raw_account = html.unescape(m_nick.group(1) or m_nick.group(2) or "").strip()
        if not raw_account and (m_jsn := _MP_JS_NAME_EL_RE.search(body)):
            raw_account = html.unescape(m_jsn.group(1)).strip()
    if not raw_account and (m_site := _OG_SITE_NAME_RE.search(body)):
        cand_site = html.unescape(m_site.group(1)).strip()
        if cand_site and cand_site not in ("微信公众平台", "Weixin Official Accounts Platform"):
            raw_account = cand_site

    data = {
        "url": final_url,
        "title": html.unescape(raw_title).strip(),
        "description": html.unescape(og_desc.group(1)).strip() if og_desc else "",
        "account": raw_account,
        "author": "",
        "published": 0,
        "cover": raw_cover,
        "content": "",
    }
    if store is not None and (data["title"] or data["description"] or data["cover"] or data["account"]):
        store.save_cached_article(url, data)
    return data


async def fetch_link_cover_photo(
    cover_url: str,
    *,
    http_client: httpx.AsyncClient | None = None,
    max_bytes: int = 4 * 1024 * 1024,
    timeout: float = 6.0,
) -> tuple[bytes, str] | None:
    """Download and validate an Official Account / article cover photo (`<= 4 MiB`).

    Returns `(image_bytes, filename)` suitable for Telegram photo upload, or `None` on failure.
    """
    raw_url = (cover_url or "").strip()
    if not raw_url.startswith(("http://", "https://")):
        return None

    got = await stream_public_http(
        raw_url,
        http_client=http_client,
        max_bytes=max_bytes,
        timeout=timeout,
        headers={"User-Agent": "Mozilla/5.0 (compatible; WeChatLinuxBridge/0.2)"},
        abort_on_overflow=True,
    )
    if got is None:
        return None
    raw, _, _, _ = got
    if not raw or len(raw) > max_bytes:
        return None

    if raw.startswith(b"\xff\xd8\xff"):
        return raw, "cover.jpg"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return raw, "cover.png"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return raw, "cover.gif"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        try:
            jpg = await asyncio.to_thread(_convert_webp_to_jpeg, raw)
            return jpg, "cover.jpg"
        except Exception:
            return None
    return None


# --- 49/19 combined chat history ------------------------------------------
_HIST_TITLE_EN_GROUP_RE = re.compile(
    r"^(?:group\s+chat\s+history|chat\s+history\s+(?:for|of)\s+group\s+chat)$",
    re.IGNORECASE,
)
_HIST_TITLE_EN_PAIR_RE = re.compile(
    r"^chat\s+history\s+(?:for|of)\s+(.+?)\s+and\s+(.+?)$",
    re.IGNORECASE,
)
_HIST_TITLE_EN_SINGLE_RE = re.compile(
    r"^chat\s+history\s+(?:for|of)\s+(.+?)$",
    re.IGNORECASE,
)
_HIST_TITLE_EN_BARE_RE = re.compile(r"^chat\s+history$", re.IGNORECASE)

_HIST_EN_TAG_MAP: dict[str, str] = {
    "sticker": "动画表情",
    "animated sticker": "动画表情",
    "emoji": "表情",
    "photo": "图片",
    "image": "图片",
    "picture": "图片",
    "video": "视频",
    "sight": "视频",
    "voice": "语音",
    "audio": "语音",
    "file": "文件",
    "link": "链接",
    "location": "位置",
    "location sharing": "实时位置共享",
    "real-time location": "实时位置共享",
    "contact card": "名片",
    "name card": "名片",
    "card": "名片",
    "official account card": "公众号名片",
    "chat history": "聊天记录",
    "mini program": "小程序",
    "channels": "视频号",
    "video account": "视频号",
    "channels live": "视频号直播",
    "live": "视频号直播",
    "note": "收藏笔记",
    "favorite note": "收藏笔记",
    "music": "音乐",
    "red packet": "红包",
    "red envelope": "红包",
    "transfer": "转账",
    "app message": "应用消息",
}

_HIST_EN_TAG_PREFIX_RE = re.compile(r"^\[([A-Za-z][A-Za-z0-9\s-]{0,24})\](.*)$", re.DOTALL)
_HIST_SENDER_LINE_RE = re.compile(r"^([^\n:：]{1,64}[:：]\s*)(.+)$")


def _ends_ascii_word(s: str) -> bool:
    return bool(s) and s[-1].isascii() and s[-1].isalnum()


def _starts_ascii_word(s: str) -> bool:
    return bool(s) and s[0].isascii() and s[0].isalnum()


def localize_chat_history_title(title: str | None) -> str:
    """Translate English WeChat `49/19` chat history titles (e.g. `Chat History for A and B`) into official Chinese."""
    clean = " ".join((title or "").strip().split())
    if not clean:
        return "聊天记录"
    if _HIST_TITLE_EN_GROUP_RE.match(clean):
        return "群聊的聊天记录"
    if _HIST_TITLE_EN_BARE_RE.match(clean):
        return "聊天记录"
    if m_pair := _HIST_TITLE_EN_PAIR_RE.match(clean):
        left = m_pair.group(1).strip()
        right = m_pair.group(2).strip()
        if left and right:
            sp_l = " " if _ends_ascii_word(left) else ""
            sp_r = " " if _starts_ascii_word(right) else ""
            sp_end = " " if _ends_ascii_word(right) else ""
            return f"{left}{sp_l}和{sp_r}{right}{sp_end}的聊天记录"
    if m_single := _HIST_TITLE_EN_SINGLE_RE.match(clean):
        name = m_single.group(1).strip()
        if name:
            sp_end = " " if _ends_ascii_word(name) else ""
            return f"{name}{sp_end}的聊天记录"
    return clean


def _localize_tag_body(body: str) -> str:
    stripped = body.strip()
    if stripped.startswith("[聊天记录]"):
        rest_zh = stripped[len("[聊天记录]") :]
        if rest_zh.strip():
            lead_ws = rest_zh[: len(rest_zh) - len(rest_zh.lstrip())]
            localized_t = localize_chat_history_title(rest_zh.strip())
            if localized_t != rest_zh.strip():
                return f"[聊天记录]{lead_ws}{localized_t}"
        return body
    if not stripped.startswith("["):
        return body
    m = _HIST_EN_TAG_PREFIX_RE.match(stripped)
    if not m:
        return body
    key = " ".join(m.group(1).strip().lower().split())
    zh_label = _HIST_EN_TAG_MAP.get(key)
    if not zh_label:
        return body
    rest = m.group(2)
    if key == "chat history" and rest.strip():
        lead_ws = rest[: len(rest) - len(rest.lstrip())]
        rest = lead_ws + localize_chat_history_title(rest.strip())
    return f"[{zh_label}]{rest}"


def localize_chat_history_text(text: str | None) -> str:
    """Translate English WeChat media placeholders (e.g. `[Sticker]`, `Alice: [Photo]`) into official Chinese."""
    if not text:
        return ""
    out_lines: list[str] = []
    for line in text.splitlines():
        localized = _localize_tag_body(line)
        if localized == line:
            if m_ln := _HIST_SENDER_LINE_RE.match(line):
                rhs = _localize_tag_body(m_ln.group(2))
                if rhs != m_ln.group(2):
                    localized = f"{m_ln.group(1)}{rhs}"
        out_lines.append(localized)
    return "\n".join(out_lines)


def format_chat_history_summary(
    chat_history: dict[str, Any],
    *,
    sender_name: str = "",
    is_group: bool = False,
    is_sender: bool = False,
    mentioned_me: bool = False,
    max_preview_items: int = 8,
) -> str:
    """Compact in-chat Telegram HTML summary for a WeChat `49/19` combined chat history."""
    title = localize_chat_history_title(convert_wechat_emojis(str(chat_history.get("title") or "聊天记录")))
    desc = localize_chat_history_text(convert_wechat_emojis(str(chat_history.get("desc") or "").strip()))
    items = chat_history.get("items") or []

    lines: list[str] = []
    hdr = format_sender_header(
        sender_name,
        is_group=is_group,
        is_sender=is_sender,
        mentioned_me=mentioned_me,
    ).rstrip("\n")
    if hdr:
        lines.append(hdr)
    lines.append(f"🗂 <b>{escape_html(title)}</b> ({len(items)} 条)")
    if desc and not items:
        lines.append(f"<blockquote>{escape_html(truncate_text(desc, 300))}</blockquote>")
    elif items:
        preview_lines: list[str] = []
        for item in items[:max_preview_items]:
            who = escape_html(str(item.get("sender") or "未知"))
            raw_body = localize_chat_history_text(convert_wechat_emojis(str(item.get("content") or "")))
            content = escape_html(truncate_text(raw_body, 80))
            item_type = str(item.get("type") or "text")
            if not content and item_type != "text":
                content = f"[{escape_html(item_type)}]"
            preview_lines.append(f"<b>{who}</b>: {content}")
        if len(items) > max_preview_items:
            preview_lines.append(f"<i>… 其余 {len(items) - max_preview_items} 条见离线 HTML 附件</i>")
        lines.append("<blockquote>" + "\n".join(preview_lines) + "</blockquote>")
    return "\n".join(lines)


def chat_history_filename(chat_history: dict[str, Any]) -> str:
    raw_t = str(chat_history.get("title") or "").strip()
    title = localize_chat_history_title(convert_wechat_emojis(raw_t)) if raw_t else "chat_history"
    cleaned = _SAFE_FILE_RE.sub("_", title).strip("._")[:48] or "chat_history"
    return f"{cleaned}.html"


_AVATAR_PALETTE: tuple[str, ...] = (
    "#4c8bf5",
    "#34b37e",
    "#e08b2c",
    "#d96459",
    "#3aa0c8",
    "#8367c7",
    "#d87a3b",
    "#2b938f",
)


def _offline_avatar_color(sender: str) -> str:
    h = 0
    for ch in sender or "?":
        h = ((h << 5) - h + ord(ch)) & 0xFFFFFFFF
    if h & 0x80000000:
        h = -((~h + 1) & 0xFFFFFFFF)
    return _AVATAR_PALETTE[abs(h) % len(_AVATAR_PALETTE)]


def _offline_avatar_glyph(sender: str) -> str:
    clean = (sender or "").strip()
    return clean[0] if clean else "微"


def _format_offline_bytes(size: Any) -> str:
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
        return ""
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        kb = size / 1024
        return f"{kb:.0f} KB" if kb >= 100 else f"{kb:.1f} KB"
    if size < 1024 * 1024 * 1024:
        mb = size / (1024 * 1024)
        return f"{mb:.0f} MB" if mb >= 100 else f"{mb:.1f} MB"
    return f"{size / (1024 * 1024 * 1024):.2f} GB"


def _render_history_items_html(items: list[dict[str, Any]], *, depth: int = 0) -> str:
    from .history_web import compute_history_dates, format_history_item_time, normalize_history_item_kind

    dict_items = [it for it in items if isinstance(it, dict)]
    _, multi_day, cross_year, ts_list = compute_history_dates(dict_items)
    rows_html: list[str] = []
    prev_sender_key = ""

    for idx, item in enumerate(dict_items, start=1):
        raw_sender = convert_wechat_emojis(str(item.get("sender") or "未知").strip()) or "未知"
        sender_key = str(item.get("sender_id") or raw_sender).strip()
        show_avatar = not prev_sender_key or not sender_key or prev_sender_key != sender_key
        prev_sender_key = sender_key

        sender_esc = html.escape(raw_sender)
        time_txt = format_history_item_time(
            ts_list[idx - 1] if (idx - 1) < len(ts_list) else 0,
            str(item.get("time") or ""),
            multi_day=multi_day,
            cross_year=cross_year,
        )
        ts_esc = html.escape(time_txt)
        kind = normalize_history_item_kind(str(item.get("type") or "text"))
        raw_title = convert_wechat_emojis(str(item.get("title") or "").strip())
        raw_content = localize_chat_history_text(convert_wechat_emojis(str(item.get("content") or "")))
        url = str(item.get("url") or "").strip()

        avatar_html = ""
        if show_avatar:
            bg_col = _offline_avatar_color(raw_sender)
            glyph = html.escape(_offline_avatar_glyph(raw_sender))
            avatar_html = f'<div class="avatar-badge" style="background:{bg_col}">{glyph}</div>'

        nested_items = item.get("nested_items")
        has_nested = isinstance(nested_items, list) and bool(nested_items) and depth < 4
        if has_nested:
            ntitle_raw = localize_chat_history_title(
                convert_wechat_emojis(str(item.get("nested_title") or raw_title or "聊天记录"))
            )
            ntitle = html.escape(ntitle_raw)
            preview_lines: list[str] = []
            for child in nested_items[:3]:
                if isinstance(child, dict):
                    cs = convert_wechat_emojis(str(child.get("sender") or "").strip())
                    cc = localize_chat_history_text(
                        convert_wechat_emojis(str(child.get("content") or child.get("title") or "[消息]").strip())
                    )
                    first_ln = cc.splitlines()[0] if cc else "[消息]"
                    preview_lines.append(html.escape(f"{cs}: {first_ln}" if cs else first_ln))
            preview_html = "<br>".join(preview_lines)
            inner_html = _render_history_items_html(nested_items, depth=depth + 1)
            body_html = (
                f'<div class="nested-card">'
                f'<details class="nested">'
                f"<summary>"
                f'<span class="nested-title">{ntitle}</span>'
                f'<span class="nested-lines">{preview_html}</span>'
                f'<span class="nested-foot"><span>聊天记录 · {len(nested_items)} 条</span><span>展开 ›</span></span>'
                f"</summary>"
                f'<div class="nested-list">{inner_html}</div>'
                f"</details>"
                f"</div>"
            )
        elif kind == "link" and url.startswith(("http://", "https://")):
            from .cards import identify_link_source

            ltitle = html.escape(raw_title or raw_content or url)
            desc_clean = raw_content if (raw_content and raw_content != raw_title and raw_content != "[链接]") else ""
            raw_src = convert_wechat_emojis(str(item.get("source_name") or "").strip())
            raw_app = convert_wechat_emojis(str(item.get("app_name") or "").strip())
            src_wxid = str(item.get("source_wxid") or "").strip()
            lhost = (urlparse(url).hostname or "").lower()
            is_oa = bool("mp.weixin.qq.com" in lhost or src_wxid.startswith("gh_") or raw_app == "微信公众号")
            link_src_info = identify_link_source({"url": url, "source_name": raw_src, "app_name": raw_app})
            brand = "wxmp" if is_oa else link_src_info.brand
            source_label = (raw_src or "微信公众号") if is_oa else link_src_info.label
            raw_thumb = str(item.get("thumb_url") or item.get("cdn_thumb_url") or "").strip()
            thumb_src = raw_thumb if raw_thumb.startswith(("http://", "https://")) else ""

            if desc_clean or thumb_src:
                thumb_html = (
                    f'<div class="msg-link-thumb"><img src="{html.escape(thumb_src, quote=True)}" alt="" loading="lazy" decoding="async"></div>'
                    if thumb_src
                    else ""
                )
                lbody_html = (
                    f'<div class="msg-link-body">'
                    f'<div class="msg-link-desc">{html.escape(desc_clean)}</div>'
                    f"{thumb_html}"
                    f"</div>"
                )
            else:
                lbody_html = ""

            brand_badges = {
                "xhs": ("红", "#ff2442"),
                "bili": ("B", "#fb7299"),
                "douyin": ("抖", "#181820"),
                "kuaishou": ("快", "#ff5000"),
                "zhihu": ("知", "#0066ff"),
                "weibo": ("微", "#e6162d"),
                "github": ("G", "#24292f"),
                "music": ("♪", "#e63946"),
                "video": ("▶", "#3b82f6"),
            }
            if is_oa or brand == "wxmp":
                icon_html = (
                    '<svg viewBox="0 0 16 16" fill="none" aria-hidden="true">'
                    '<path d="M8 4.9C6.6 3.5 4.4 3.1 2.2 3.4v7.5c2.2-.2 4.4.3 5.8 1.6 1.4-1.3 3.6-1.8 5.8-1.6V3.4c-2.2-.3-4.4.1-5.8 1.5zm0 0v7.6" '
                    'stroke="currentColor" stroke-width="1.25" stroke-linecap="round" stroke-linejoin="round"/></svg>'
                )
            elif brand in brand_badges:
                bglyph, bcol = brand_badges[brand]
                icon_html = f'<span class="msg-link-brand-badge" style="background:{bcol}">{bglyph}</span>'
            else:
                icon_html = (
                    '<svg viewBox="0 0 16 16" fill="none" aria-hidden="true">'
                    '<path d="M6.6 9.4l2.8-2.8M6.1 6.7L4.7 8.1a2.2 2.2 0 0 0 3.1 3.1l1.4-1.4M9.9 9.3l1.4-1.4a2.2 2.2 0 0 0-3.1-3.1L6.8 6.2" '
                    'stroke="currentColor" stroke-width="1.25" stroke-linecap="round" stroke-linejoin="round"/></svg>'
                )

            body_html = (
                f'<a class="msg-link" href="{html.escape(url, quote=True)}" rel="noopener noreferrer">'
                f'<div class="msg-link-title">{ltitle}</div>'
                f"{lbody_html}"
                f'<div class="msg-link-foot"><span class="msg-link-icon">{icon_html}</span>'
                f'<span class="msg-link-source">{html.escape(source_label)}</span></div>'
                f"</a>"
            )
        elif kind == "file":
            fname_raw = raw_title or raw_content or "文件"
            ext_tag = html.escape(
                (str(item.get("ext") or "").lstrip(".") or Path(fname_raw).suffix.lstrip(".") or "FILE")
                .upper()[:4]
            )
            sz_txt = _format_offline_bytes(item.get("size"))
            meta_html = f'<div class="msg-file-meta">{html.escape(sz_txt)}</div>' if sz_txt else ""
            body_html = (
                f'<div class="msg-file">'
                f'<div class="msg-file-info"><div class="msg-file-name">{html.escape(fname_raw)}</div>{meta_html}</div>'
                f'<div class="msg-file-badge">{ext_tag}</div>'
                f"</div>"
            )
        else:
            content_esc = html.escape(raw_content).replace("\n", "<br>")
            if url.startswith(("http://", "https://")) and content_esc:
                content_esc = f'<a href="{html.escape(url, quote=True)}" rel="noopener noreferrer">{content_esc}</a>'
            if not content_esc:
                label_zh = {
                    "image": "图片",
                    "video": "视频",
                    "voice": "语音",
                    "sticker": "动画表情",
                    "location": "位置",
                    "channels": "视频号",
                }.get(kind, kind)
                content_esc = f'<span class="tag-chip">[{html.escape(label_zh)}]</span>'
            body_html = f'<div class="msg-text">{content_esc}</div>'

        rows_html.append(
            f'<article class="msg-row" data-idx="{idx}">'
            f'<div class="avatar-col">{avatar_html}</div>'
            f'<div class="msg-main">'
            f'<header class="meta-row"><span class="sender-name">{sender_esc}</span>'
            f'<time class="msg-time">{ts_esc}</time></header>'
            f'<div class="msg-content">{body_html}</div>'
            f"</div>"
            f"</article>"
        )
    return "\n".join(rows_html)


def render_chat_history_html(chat_history: dict[str, Any]) -> bytes:
    """Render a self-contained, WeChat-authentic single-file `.html` viewer for a `49/19` record."""
    from .history_web import compute_history_dates

    title = html.escape(localize_chat_history_title(convert_wechat_emojis(str(chat_history.get("title") or "聊天记录"))))
    desc = html.escape(localize_chat_history_text(convert_wechat_emojis(str(chat_history.get("desc") or ""))))
    items = chat_history.get("items") if isinstance(chat_history.get("items"), list) else []
    dict_items = [it for it in items if isinstance(it, dict)]
    date_text, _, _, _ = compute_history_dates(dict_items)

    date_html = f'<div class="top-date">{html.escape(date_text)}</div>' if date_text else ""
    if dict_items:
        items_block = (
            f'<div class="msg-list">{_render_history_items_html(dict_items)}</div>'
            f'<div class="foot-dot"><span class="foot-dot-core"></span></div>'
        )
    elif desc:
        items_block = f'<div class="state-box">{desc}</div>'
    else:
        items_block = '<div class="state-box">暂无可展示的聊天记录条目</div>'

    doc = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="referrer" content="no-referrer">
<title>{title}</title>
<style>
:root {{
  color-scheme: light dark;
  --bg: #ffffff; --fg: #18191c; --sender: #7f7f7f; --time: #a6a6a6;
  --divider: rgba(0, 0, 0, 0.08); --header-bg: rgba(247, 247, 247, 0.92);
  --header-border: rgba(0, 0, 0, 0.07); --card-bg: rgba(0, 0, 0, 0.035);
  --card-border: rgba(0, 0, 0, 0.07); --link: #576b95; --accent: #07c160;
  --nested-bar: rgba(7, 193, 96, 0.55);
}}
@media (prefers-color-scheme: dark) {{
  :root {{
    --bg: #111111; --fg: rgba(255, 255, 255, 0.88);
    --sender: rgba(255, 255, 255, 0.46); --time: rgba(255, 255, 255, 0.36);
    --divider: rgba(255, 255, 255, 0.08); --header-bg: rgba(17, 17, 17, 0.92);
    --header-border: rgba(255, 255, 255, 0.07); --card-bg: rgba(255, 255, 255, 0.055);
    --card-border: rgba(255, 255, 255, 0.08); --link: #7d90a9;
    --nested-bar: rgba(7, 193, 96, 0.65);
  }}
}}
* {{ box-sizing: border-box; }}
html, body {{ margin: 0; padding: 0; background: var(--bg); color: var(--fg); }}
body {{
  font: 15.5px/1.5 -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB",
        "Microsoft YaHei UI", "Microsoft YaHei", sans-serif;
  -webkit-font-smoothing: antialiased;
}}
.topbar {{
  position: sticky; top: 0; z-index: 20; background: var(--header-bg);
  border-bottom: 0.5px solid var(--header-border);
  -webkit-backdrop-filter: saturate(180%) blur(18px); backdrop-filter: saturate(180%) blur(18px);
  padding: 8px 24px; min-height: 50px; display: flex; flex-direction: column;
  align-items: center; justify-content: center;
}}
.top-title {{ font-size: 16px; font-weight: 500; line-height: 1.28; text-align: center; }}
.top-date {{ margin-top: 2px; font-size: 11.5px; color: var(--time); font-variant-numeric: tabular-nums; }}
main {{ max-width: 660px; margin: 0 auto; padding: 2px 16px 36px; }}
.state-box {{ padding: 52px 18px; text-align: center; color: var(--sender); font-size: 14.5px; white-space: pre-wrap; }}
.msg-list {{ display: flex; flex-direction: column; }}
.msg-row {{ display: flex; align-items: flex-start; gap: 12px; }}
.avatar-col {{ flex: 0 0 36px; width: 36px; padding-top: 13px; }}
.avatar-badge {{
  width: 36px; height: 36px; border-radius: 4px; display: flex; align-items: center;
  justify-content: center; color: #ffffff; font-size: 15px; font-weight: 600; user-select: none;
}}
.msg-main {{ flex: 1; min-width: 0; padding: 12px 0 13px; border-bottom: 0.5px solid var(--divider); }}
.msg-row:last-child .msg-main {{ border-bottom: 0; }}
.meta-row {{ display: flex; align-items: baseline; justify-content: space-between; gap: 10px; margin-bottom: 5px; }}
.sender-name {{ font-size: 13px; color: var(--sender); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
.msg-time {{ flex: 0 0 auto; font-size: 12px; color: var(--time); font-variant-numeric: tabular-nums; }}
.msg-text {{ font-size: 16px; line-height: 1.5; word-break: break-word; }}
.msg-text a {{ color: var(--link); text-decoration: none; border-bottom: 1px solid currentColor; }}
.tag-chip {{
  display: inline-block; padding: 5px 10px; border-radius: 8px;
  background: var(--card-bg); border: 1px solid var(--card-border); font-size: 13.5px; color: var(--sender);
}}
.msg-file {{
  margin-top: 2px; padding: 10px 12px; border-radius: 8px; background: var(--card-bg);
  border: 1px solid var(--card-border); display: flex; align-items: center;
  justify-content: space-between; gap: 12px; max-width: 340px;
}}
.msg-file-info {{ min-width: 0; flex: 1; }}
.msg-file-name {{ font-size: 14px; font-weight: 500; word-break: break-all; }}
.msg-file-meta {{ margin-top: 3px; font-size: 11.5px; color: var(--sender); }}
.msg-file-badge {{
  flex: 0 0 40px; width: 40px; height: 44px; border-radius: 6px; background: #4c8bf5;
  color: #fff; font-size: 10.5px; font-weight: 700; display: flex; align-items: center; justify-content: center;
}}
.msg-link {{
  margin-top: 2px; padding: 12px 13px 10px; border-radius: 6px; background: var(--card-bg);
  border: 0.5px solid var(--card-border); display: block; width: min(304px, 100%);
  text-decoration: none; color: inherit;
}}
.msg-link-title {{
  font-size: 15.5px; font-weight: 400; line-height: 1.42; color: var(--fg);
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; word-break: break-word;
}}
.msg-link-body {{
  margin-top: 6px; display: flex; align-items: flex-start; justify-content: space-between; gap: 12px;
}}
.msg-link-desc {{
  flex: 1; min-width: 0; font-size: 13px; line-height: 1.45; color: var(--sender);
  display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden; word-break: break-word;
}}
.msg-link-thumb {{
  flex: 0 0 54px; width: 54px; height: 54px; border-radius: 4px; overflow: hidden; background: rgba(0,0,0,0.055);
}}
.msg-link-thumb img {{ display: block; width: 100%; height: 100%; object-fit: cover; }}
.msg-link-foot {{
  margin-top: 10px; display: flex; align-items: center; gap: 5px;
  font-size: 12px; line-height: 1.25; color: var(--sender); min-width: 0;
}}
.msg-link-icon {{
  flex: 0 0 auto; width: 15px; height: 15px; display: inline-flex; align-items: center; justify-content: center; color: var(--sender);
}}
.msg-link-icon svg {{ width: 15px; height: 15px; display: block; }}
.msg-link-brand-badge {{
  width: 14px; height: 14px; border-radius: 3px; color: #fff; font-size: 9.5px; font-weight: 700;
  line-height: 1; display: inline-flex; align-items: center; justify-content: center;
}}
.msg-link-source {{ overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
.nested-card {{
  margin-top: 3px; padding: 10px 12px 8px 13px; border-radius: 8px;
  background: var(--card-bg); border: 1px solid var(--card-border);
  border-left: 3px solid var(--nested-bar); max-width: 420px;
}}
.nested summary {{ list-style: none; cursor: pointer; display: flex; flex-direction: column; }}
.nested summary::-webkit-details-marker {{ display: none; }}
.nested-title {{ font-size: 14.5px; font-weight: 600; margin-bottom: 4px; }}
.nested-lines {{ font-size: 12.5px; line-height: 1.48; color: var(--sender); }}
.nested-foot {{
  margin-top: 7px; padding-top: 6px; border-top: 1px solid var(--divider);
  font-size: 11.5px; color: var(--time); display: flex; justify-content: space-between;
}}
.nested-list {{ margin-top: 10px; padding-top: 6px; border-top: 0.5px solid var(--divider); }}
.foot-dot {{ display: flex; align-items: center; gap: 14px; margin: 4px 0 8px; }}
.foot-dot::before, .foot-dot::after {{ content: ""; flex: 1; height: 0.5px; background: var(--divider); }}
.foot-dot-core {{ width: 3px; height: 3px; border-radius: 50%; background: var(--time); opacity: 0.72; }}
</style>
</head>
<body>
<header class="topbar">
  <div class="top-title">{title}</div>
  {date_html}
</header>
<main>
  {items_block}
</main>
</body>
</html>
"""
    return doc.encode("utf-8")


def format_oa_single_push_caption(title: str | None, description: str | None = "") -> str:
    """Format a clean Telegram HTML caption (bold title + plain description) for a single-article OA push."""
    clean_title = " ".join(convert_wechat_emojis((title or "").strip()).split()) or "公众号推文"
    clean_desc = convert_wechat_emojis((description or "").strip())
    lines = [f"<b>{escape_html(clean_title)}</b>"]
    if clean_desc and " ".join(clean_desc.split()) != clean_title:
        lines.append(escape_html(truncate_text(clean_desc, 360)))
    return "\n".join(lines)


def format_oa_secondary_articles(
    articles: Any,
    *,
    wrap_url: Any = None,
) -> str:
    """Format items `2..N` of a multi-article Official Account push below the lead card."""
    if not isinstance(articles, list) or len(articles) <= 1:
        return ""
    lines = [f"📰 <b>本期同推（共 {len(articles)} 篇）</b>"]
    for pos, item in enumerate(articles[1:], start=2):
        if not isinstance(item, dict):
            continue
        title = convert_wechat_emojis(str(item.get("title") or item.get("digest") or "阅读文章").strip())
        raw_url = str(item.get("url") or "").strip()
        if raw_url.startswith(("http://", "https://")):
            href = (wrap_url(raw_url) if callable(wrap_url) else None) or raw_url
            lines.append(f'{pos}. <a href="{html.escape(href, quote=True)}">{escape_html(title)}</a>')
        else:
            lines.append(f"{pos}. {escape_html(title)}")
    return "\n".join(lines) if len(lines) > 1 else ""


def format_mini_program_meta(mini_program: Any) -> str:
    """Format WeChat Mini Program `AppID` / `app_username` / `page_path` into an expandable blockquote."""
    if not isinstance(mini_program, dict):
        return ""
    app_id = str(mini_program.get("app_id") or "").strip()
    app_user = str(mini_program.get("app_username") or "").strip()
    page_path = str(mini_program.get("page_path") or "").strip()
    rows: list[str] = []
    if app_id:
        rows.append(f"AppID：<code>{escape_html(app_id)}</code>")
    if app_user:
        rows.append(f"原始ID：<code>{escape_html(app_user)}</code>")
    if page_path:
        rows.append(f"路径：<code>{escape_html(page_path)}</code>")
    if not rows:
        return ""
    return "<blockquote expandable>" + "\n".join(rows) + "</blockquote>"


# --- misc & Category B rich message types ---------------------------------
def format_contact_card(
    card: dict[str, Any],
    *,
    sender_name: str = "",
    is_group: bool = False,
    is_sender: bool = False,
    mentioned_me: bool = False,
) -> str:
    hdr = format_sender_header(sender_name, is_group=is_group, is_sender=is_sender, mentioned_me=mentioned_me)
    card_kind = str(card.get("card_kind") or "").strip().lower()
    if card_kind == "wecom":
        icon, kind = "🏢", "企业微信名片"
    elif card_kind == "kefu":
        icon, kind = "🎧", "微信客服名片"
    elif card_kind == "channels":
        icon, kind = "🎬", "视频号名片"
    elif card.get("is_official") or card_kind == "official":
        icon, kind = "📰", "公众号名片"
    else:
        icon, kind = "🪪", "个人名片"

    nick = escape_html(convert_wechat_emojis(str(card.get("nickname") or card.get("wxid") or "未知")))
    details: list[str] = []
    if org := str(card.get("organization") or "").strip():
        details.append(f"企业: {escape_html(org)}")
    if cert := str(card.get("cert_info") or "").strip():
        details.append(f"认证: {escape_html(cert)}")
    if reg := str(card.get("region") or "").strip():
        details.append(f"地区: {escape_html(reg)}")
    if sig := str(card.get("signature") or "").strip():
        details.append(f"签名: {escape_html(convert_wechat_emojis(sig))}")
    alias = str(card.get("alias") or "").strip()
    wxid = str(card.get("wxid") or "").strip()
    if alias:
        details.append(f"微信号: <code>{escape_html(alias)}</code>")
    elif wxid and not wxid.startswith("wxid_"):
        details.append(f"账号: <code>{escape_html(wxid)}</code>")
    elif wxid:
        details.append(f"微信号: <code>{escape_html(wxid)}</code>")

    extra = ("\n" + "\n".join(details)) if details else ""
    return f"{hdr}{icon} <b>[{kind}] {nick}</b>{extra}"


def format_call_record(
    call: dict[str, Any],
    *,
    sender_name: str = "",
    is_group: bool = False,
    is_sender: bool = False,
    mentioned_me: bool = False,
) -> str:
    hdr = format_sender_header(sender_name, is_group=is_group, is_sender=is_sender, mentioned_me=mentioned_me)
    is_video = str(call.get("media") or "") == "video"
    icon, label = ("📹", "视频通话") if is_video else ("📞", "语音通话")
    detail = escape_html(str(call.get("text") or "").strip())
    return f"{hdr}{icon} <b>{label}</b>：{detail}" if detail else f"{hdr}{icon} <b>{label}</b>"


def format_channels_card(
    channels: dict[str, Any],
    *,
    is_live: bool = False,
    sender_name: str = "",
    is_group: bool = False,
    is_sender: bool = False,
    mentioned_me: bool = False,
) -> str:
    hdr = format_sender_header(sender_name, is_group=is_group, is_sender=is_sender, mentioned_me=mentioned_me)
    if is_live:
        host = escape_html(convert_wechat_emojis(str(channels.get("host") or "").strip()))
        live_status = str(channels.get("live_status") or "")
        icon = "🔴" if live_status == "live" else "📺"
        badge = "（直播中）" if live_status == "live" else ("（直播已结束）" if live_status == "ended" else "")
        head = f"{icon} <b>视频号直播 · {host}</b>{badge}" if host else f"{icon} <b>视频号直播</b>{badge}"
    else:
        author = escape_html(convert_wechat_emojis(str(channels.get("author") or "").strip()))
        head = f"🎬 <b>视频号 · {author}</b>" if author else "🎬 <b>视频号</b>"

    title = escape_html(convert_wechat_emojis(truncate_text(str(channels.get("title") or "").strip(), 320)))
    if title:
        return f"{hdr}{head}\n<blockquote>{title}</blockquote>"
    return f"{hdr}{head}"


def format_group_note(
    note: dict[str, Any],
    *,
    sender_name: str = "",
    is_group: bool = False,
    is_sender: bool = False,
    mentioned_me: bool = False,
) -> str:
    hdr = format_sender_header(sender_name, is_group=is_group, is_sender=is_sender, mentioned_me=mentioned_me)
    title = escape_html(convert_wechat_emojis(str(note.get("title") or "群接龙").strip()))
    entries = note.get("entries") if isinstance(note.get("entries"), list) else []
    head = f"{hdr}📋 <b>群接龙 · {title}</b>" if title and title != "群接龙" else f"{hdr}📋 <b>群接龙</b>"
    if entries:
        body = "\n".join(escape_html(convert_wechat_emojis(str(e))) for e in entries[:30])
        return f"{head}\n<blockquote>{body}</blockquote>"
    raw = escape_html(convert_wechat_emojis(truncate_text(str(note.get("raw") or ""), 400)))
    return f"{head}\n<blockquote>{raw}</blockquote>" if raw else head


def format_group_announcement(
    note: dict[str, Any],
    *,
    sender_name: str = "",
    is_group: bool = False,
    is_sender: bool = False,
    mentioned_me: bool = False,
) -> str:
    hdr = format_sender_header(sender_name, is_group=is_group, is_sender=is_sender, mentioned_me=mentioned_me)
    body = escape_html(convert_wechat_emojis(truncate_text(str(note.get("text") or "").strip(), 800)))
    if body:
        return f"{hdr}📢 <b>群公告</b>\n<blockquote>{body}</blockquote>"
    return f"{hdr}📢 <b>群公告</b>"


def format_favorite_note(
    note: dict[str, Any],
    *,
    sender_name: str = "",
    is_group: bool = False,
    is_sender: bool = False,
    mentioned_me: bool = False,
) -> str:
    hdr = format_sender_header(sender_name, is_group=is_group, is_sender=is_sender, mentioned_me=mentioned_me)
    title = escape_html(convert_wechat_emojis(str(note.get("title") or "收藏笔记").strip()))
    excerpt = escape_html(convert_wechat_emojis(truncate_text(str(note.get("excerpt") or "").strip(), 500)))
    media_cnt = int(note.get("media_count") or 0)
    badge = f"（含 {media_cnt} 个媒体附件）" if media_cnt > 0 else ""
    lines = [f"{hdr}📝 <b>收藏笔记</b>{badge}"]
    if title and title != "收藏笔记":
        lines.append(f"<b>{title}</b>")
    if excerpt and excerpt != title:
        lines.append(f"<blockquote>{excerpt}</blockquote>")
    return "\n".join(lines)


def format_template_notification(
    note: dict[str, Any],
    *,
    sender_name: str = "",
    is_group: bool = False,
    is_sender: bool = False,
    mentioned_me: bool = False,
) -> str:
    hdr = format_sender_header(sender_name, is_group=is_group, is_sender=is_sender, mentioned_me=mentioned_me)
    src = escape_html(str(note.get("source_name") or "").strip())
    title = escape_html(convert_wechat_emojis(str(note.get("title") or "服务通知").strip()))
    head = f"{hdr}🔔 <b>{src} · {title}</b>" if (src and src != title) else f"{hdr}🔔 <b>{title}</b>"
    fields = note.get("fields") if isinstance(note.get("fields"), list) else []
    f_lines: list[str] = []
    for f in fields[:16]:
        if not isinstance(f, dict):
            continue
        k = escape_html(str(f.get("key") or "").strip().rstrip(":："))
        v = escape_html(convert_wechat_emojis(str(f.get("value") or "").strip()))
        if k and v:
            f_lines.append(f"<b>{k}</b>：{v}")
        elif v or k:
            f_lines.append(v or k)
    if f_lines:
        return f"{head}\n<blockquote>" + "\n".join(f_lines) + "</blockquote>"
    return head


def format_split_bill(
    payment: dict[str, Any] | None,
    *,
    text: str = "",
    sender_name: str = "",
    is_group: bool = False,
    is_sender: bool = False,
) -> str:
    hdr = format_sender_header(sender_name, is_group=is_group, is_sender=is_sender)
    title = escape_html(str((payment or {}).get("title") or text or "请在微信手机端查看或支付"))
    return f"{hdr}🧾 <b>[群收款]</b> {title}"


def format_location_sharing(
    text: str,
    *,
    sender_name: str = "",
    is_group: bool = False,
    is_sender: bool = False,
) -> str:
    hdr = format_sender_header(sender_name, is_group=is_group, is_sender=is_sender)
    detail = escape_html(text or "发起了实时位置共享")
    return f"{hdr}📍 <b>[实时位置共享]</b> {detail}"


def build_location_venue(
    loc: dict[str, Any],
    *,
    sender_prefix: str = "",
) -> tuple[str, str] | None:
    """Build `(title, address)` for Telegram `InputMediaVenue`, or `None` if bare coordinates only."""
    poi = " ".join(str(loc.get("poi_name") or loc.get("name") or "").split())
    label = " ".join(str(loc.get("label") or loc.get("address") or "").split())
    if not poi and not label:
        return None

    base_title = poi or label
    title = f"{sender_prefix}{base_title}" if sender_prefix else base_title
    if label and label != base_title:
        address = label
    elif loc.get("lat") is not None and loc.get("lng") is not None:
        address = f"{loc.get('lat')}, {loc.get('lng')}"
    else:
        address = base_title
    return title[:128], address[:256]


def format_location(
    loc: dict[str, Any],
    *,
    sender_name: str = "",
    is_group: bool = False,
    is_sender: bool = False,
    mentioned_me: bool = False,
) -> str:
    hdr = format_sender_header(sender_name, is_group=is_group, is_sender=is_sender, mentioned_me=mentioned_me)
    poi = escape_html(str(loc.get("poi_name") or ""))
    label = escape_html(str(loc.get("label") or ""))
    lat = loc.get("lat")
    lng = loc.get("lng")
    title = poi or label or "位置分享"
    lines = [f"{hdr}📍 <b>{title}</b>"]
    if poi and label and label != poi:
        lines.append(label)
    if lat is not None and lng is not None:
        lines.append(f"<code>{lat}, {lng}</code>")
    return "\n".join(lines)


def format_pat(text: str) -> str:
    return f"<i>👋 {escape_html(text or '拍了拍')}</i>"


def format_system(text: str) -> str:
    return f"<i>ℹ️ {escape_html(text or '系统消息')}</i>"


def format_transfer(
    text: str,
    *,
    sender_name: str = "",
    is_group: bool = False,
    is_sender: bool = False,
    payment: dict[str, Any] | None = None,
) -> str:
    hdr = format_sender_header(sender_name, is_group=is_group, is_sender=is_sender)
    detail = escape_html(text or "请在微信手机端查看或收款")
    paysubtype = int((payment or {}).get("paysubtype") or 0)
    status = str((payment or {}).get("status") or "").strip().lower()
    if paysubtype in (3, 5) or status in ("accepted", "accepted_delayed", "claimed"):
        return f"{hdr}✅ <b>[微信转账 · 已收款]</b> {detail}"
    if paysubtype == 4 or status == "rejected":
        return f"{hdr}↩️ <b>[微信转账 · 已退还]</b> {detail}"
    if paysubtype == 2 or status == "expired":
        return f"{hdr}⏰ <b>[微信转账 · 已过期]</b> {detail}"
    return f"{hdr}💸 <b>[微信转账]</b> {detail}"


def format_red_packet(
    text: str,
    *,
    sender_name: str = "",
    is_group: bool = False,
    is_sender: bool = False,
    payment: dict[str, Any] | None = None,
) -> str:
    hdr = format_sender_header(sender_name, is_group=is_group, is_sender=is_sender)
    detail = escape_html(text or "请在微信手机端领取")
    status = str((payment or {}).get("status") or "").strip().lower()
    tag = "微信群红包" if is_group else "微信红包"
    if status in ("opened", "claimed", "settled"):
        return f"{hdr}🧧 <b>[{tag} · 已领取]</b> {detail}"
    if status == "all_opened":
        return f"{hdr}🧧 <b>[{tag} · 已被领完]</b> {detail}"
    if status == "expired":
        return f"{hdr}⏰ <b>[{tag} · 已过期]</b> {detail}"
    if is_group:
        return f"{hdr}🧧 <b>[微信群红包]</b> {detail}\n<i>（官方桌面端不支持拆群红包，请在手机微信领取）</i>"
    return f"{hdr}🧧 <b>[微信红包]</b> {detail}"


def format_revoke_notice(replace_text: str = "") -> str:
    body = escape_html(replace_text or "对方撤回了一条消息")
    return f"<i>↩️ {body}</i>"


_XHS_HASH_RE = re.compile(r"(?<![A-Za-z0-9_/:.?&=])#(?=[A-Za-z0-9_\u4e00-\u9fff])")
_XHS_SINGLE_TAG_RE = re.compile(r"^#[A-Za-z0-9_\u4e00-\u9fff][^\s#]{0,30}$")
_XHS_MULTI_NL_RE = re.compile(r"\n{3,}")
_XHS_EXPAND_CHARS = 70
_XHS_EXPAND_LINES = 2


def _neutralize_xhs_hashtags(text: str) -> str:
    """Insert a Word Joiner after `#` so Xiaohongshu tags don't turn into clickable Telegram hashtags."""
    if not text or "#" not in text:
        return text
    return _XHS_HASH_RE.sub("#\u2060", text)


def _split_xhs_trailing_tags(text: str) -> tuple[str, str]:
    """Separate a pure trailing `#tag1 #tag2` cluster onto its own subtle italic footer line."""
    if not text or "#" not in text:
        return text, ""
    stripped = text.rstrip()
    if not stripped:
        return text, ""
    pos = len(stripped)
    rev_tags: list[str] = []
    split_at = pos
    while pos > 0:
        tok_start = pos
        while tok_start > 0 and not stripped[tok_start - 1].isspace():
            tok_start -= 1
        tok = stripped[tok_start:pos]
        if not _XHS_SINGLE_TAG_RE.match(tok):
            break
        ws_start = tok_start
        has_newline = False
        while ws_start > 0 and stripped[ws_start - 1] in " \t\r\n":
            if stripped[ws_start - 1] in "\r\n":
                has_newline = True
            ws_start -= 1
        if ws_start == tok_start:
            break
        rev_tags.append(tok)
        split_at = ws_start
        if has_newline:
            break
        pos = ws_start
    if not rev_tags:
        return text, ""
    head = stripped[:split_at].rstrip()
    if not head:
        return text, ""
    return head, " ".join(reversed(rev_tags))


def _wrap_xhs_quote(html_lines: list[str], plain_lines: list[str]) -> str:
    if not html_lines:
        return ""
    plain = "\n".join(plain_lines)
    expandable = len(plain) > _XHS_EXPAND_CHARS or plain.count("\n") >= _XHS_EXPAND_LINES
    tag = "<blockquote expandable>" if expandable else "<blockquote>"
    return f"{tag}" + "\n".join(html_lines) + "</blockquote>"


def format_xhs_caption(
    *,
    account: str = "",
    title: str = "",
    has_explicit_title: bool = False,
    description: str = "",
    orig_url: str = "",
    reader_url: str = "",
    is_album: bool = False,
    sent_images: int = 0,
    total_images: int = 0,
) -> str:
    """Format a clean Telegram HTML caption for a directly extracted Xiaohongshu video or photo note."""
    author = (account or "").strip()
    header = f"📕 <b>小红书 · {escape_html(author)}</b>" if author else "📕 <b>小红书</b>"

    quote_html: list[str] = []
    quote_plain: list[str] = []
    clean_title = _XHS_MULTI_NL_RE.sub("\n\n", convert_wechat_emojis((title or "").strip()))
    clean_desc = _XHS_MULTI_NL_RE.sub("\n\n", convert_wechat_emojis((description or "").strip()))
    if has_explicit_title and clean_title:
        quote_plain.append(clean_title)
        quote_html.append(f"<b>{escape_html(_neutralize_xhs_hashtags(clean_title))}</b>")
    if clean_desc:
        main_desc, trailing_tags = _split_xhs_trailing_tags(clean_desc)
        quote_plain.append(main_desc)
        quote_html.append(escape_html(_neutralize_xhs_hashtags(main_desc)))
        if trailing_tags:
            quote_plain.append(trailing_tags)
            quote_html.append(f"<i>{escape_html(_neutralize_xhs_hashtags(trailing_tags))}</i>")
    elif not has_explicit_title and clean_title and clean_title != "小红书笔记":
        quote_plain.append(clean_title)
        quote_html.append(escape_html(_neutralize_xhs_hashtags(clean_title)))

    quote_block = _wrap_xhs_quote(quote_html, quote_plain)
    remaining = max(0, int(total_images) - int(sent_images)) if (total_images > 0 and sent_images > 0) else 0
    footer = ""
    if remaining > 0:
        if reader_url and orig_url:
            footer = (
                f'<i>共 {total_images} 张，剩余 {remaining} 张请点 '
                f'<a href="{escape_html(reader_url)}">查看全部</a> 或 '
                f'<a href="{escape_html(orig_url)}">原链接</a></i>'
            )
        elif reader_url:
            footer = f'<i>共 {total_images} 张，剩余 {remaining} 张请点 <a href="{escape_html(reader_url)}">查看全部</a></i>'
        elif orig_url:
            footer = f'<i>共 {total_images} 张，剩余 {remaining} 张请点 <a href="{escape_html(orig_url)}">原链接</a> 查看</i>'
        else:
            footer = f"<i>共 {total_images} 张，剩余 {remaining} 张请点原链接查看</i>"
    elif is_album and orig_url:
        footer = f'<a href="{escape_html(orig_url)}">🔗 原链接</a>'
    return "\n".join(p for p in (header, quote_block, footer) if p)
