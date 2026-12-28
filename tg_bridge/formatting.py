"""Rich message formatting, WeChat emoji mapping, link cards/covers, Venue builder, and offline 49/19 HTML export."""
from __future__ import annotations

import html
import io
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

import httpx
from PIL import Image

from .emojis import (
    WECHAT_EMOJI_MAP,
    convert_unicode_to_wechat_emojis,
    convert_wechat_emojis,
)
from .store import Store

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
    "format_pat",
    "format_quote_blockquote",
    "format_red_packet",
    "format_revoke_notice",
    "format_sender_header",
    "format_system",
    "format_telegram_jump_url",
    "format_text_message",
    "format_transfer",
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
        return "<b>📱 我 (手机端)</b>\n" if not is_group else f"<b>📱 {escape_html(sender_name or '我')}</b>\n"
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
    url = str((cached_article or {}).get("url") or link.get("url") or "").strip()
    title = str(link.get("title") or (cached_article or {}).get("title") or url or "分享链接").strip()
    desc = str(link.get("description") or (cached_article or {}).get("description") or "").strip()
    source = str(
        link.get("source_name")
        or (cached_article or {}).get("account")
        or link.get("app_name")
        or ""
    ).strip()
    app_name = str(link.get("app_name") or "").strip()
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
    if desc:
        lines.append(f"<blockquote>{escape_html(convert_wechat_emojis(truncate_text(desc, 220)))}</blockquote>")

    btn_label = f"{badge} 打开{platform}" if url else None
    return "\n".join(lines), btn_label, (url or None)


async def enrich_link_metadata(
    url: str,
    store: Store | None = None,
    http_client: httpx.AsyncClient | None = None,
    *,
    timeout: float = 5.0,
) -> dict[str, Any] | None:
    """Optionally fetch lightweight OpenGraph metadata (including `og:image`) and cache in `article_cache`."""
    if not url or not url.startswith(("http://", "https://")):
        return None
    if store is not None:
        cached = store.get_cached_article(url)
        if cached:
            return cached

    close_client = http_client is None
    client = http_client or httpx.AsyncClient(follow_redirects=True, timeout=timeout)
    try:
        resp = await client.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; WeChatLinuxBridge/0.2)"},
        )
        if resp.status_code >= 400:
            return None
        body = resp.text[:65536]
        og_title = _OG_TITLE_RE.search(body)
        og_desc = _OG_DESC_RE.search(body)
        og_img = _OG_IMAGE_RE.search(body)
        raw_title = og_title.group(1) if og_title else ""
        if not raw_title:
            t_match = _TITLE_RE.search(body)
            raw_title = t_match.group(1) if t_match else ""
        data = {
            "url": str(resp.url),
            "title": html.unescape(raw_title).strip(),
            "description": html.unescape(og_desc.group(1)).strip() if og_desc else "",
            "account": "",
            "author": "",
            "published": 0,
            "cover": html.unescape(og_img.group(1)).strip() if og_img else "",
            "content": "",
        }
        if store is not None and (data["title"] or data["description"] or data["cover"]):
            store.save_cached_article(url, data)
        return data
    except Exception:
        return None
    finally:
        if close_client:
            await client.aclose()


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

    close_client = http_client is None
    client = http_client or httpx.AsyncClient(follow_redirects=True, timeout=timeout)
    try:
        resp = await client.get(
            raw_url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; WeChatLinuxBridge/0.2)"},
            follow_redirects=True,
        )
        if resp.status_code >= 400:
            return None
        raw = resp.content
        if not raw or len(raw) > max_bytes:
            return None

        if raw.startswith(b"\xff\xd8\xff"):
            return raw, "cover.jpg"
        if raw.startswith(b"\x89PNG\r\n\x1a\n"):
            return raw, "cover.png"
        if raw[:6] in (b"GIF87a", b"GIF89a"):
            return raw, "cover.gif"
        if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            with Image.open(io.BytesIO(raw)) as img:
                out = io.BytesIO()
                img.convert("RGB").save(out, format="JPEG", quality=90)
                return out.getvalue(), "cover.jpg"
        return None
    except Exception:
        return None
    finally:
        if close_client:
            await client.aclose()


# --- 49/19 combined chat history ------------------------------------------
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
    title = str(chat_history.get("title") or "聊天记录").strip()
    desc = str(chat_history.get("desc") or "").strip()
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
            content = escape_html(convert_wechat_emojis(truncate_text(str(item.get("content") or ""), 80)))
            item_type = str(item.get("type") or "text")
            if not content and item_type != "text":
                content = f"[{escape_html(item_type)}]"
            preview_lines.append(f"<b>{who}</b>: {content}")
        if len(items) > max_preview_items:
            preview_lines.append(f"<i>… 其余 {len(items) - max_preview_items} 条见离线 HTML 附件</i>")
        lines.append("<blockquote>" + "\n".join(preview_lines) + "</blockquote>")
    return "\n".join(lines)


def chat_history_filename(chat_history: dict[str, Any]) -> str:
    title = str(chat_history.get("title") or "chat_history").strip()
    cleaned = _SAFE_FILE_RE.sub("_", title).strip("._")[:48] or "chat_history"
    return f"{cleaned}.html"


def _render_history_items_html(items: list[dict[str, Any]], *, depth: int = 0) -> str:
    rows_html: list[str] = []
    for idx, item in enumerate(items, start=1):
        sender = html.escape(str(item.get("sender") or "未知"))
        ts = html.escape(str(item.get("time") or ""))
        mtype = html.escape(str(item.get("type") or "text"))
        raw_content = convert_wechat_emojis(str(item.get("content") or ""))
        content = html.escape(raw_content).replace("\n", "<br>")
        url = str(item.get("url") or "").strip()
        if url.startswith(("http://", "https://")) and content:
            content = f'<a href="{html.escape(url, quote=True)}" rel="noopener noreferrer">{content}</a>'
        if not content:
            content = f'<span class="tag">[{mtype}]</span>'
        type_badge = f'<span class="badge">{mtype}</span>' if mtype and mtype != "text" else ""

        nested_block = ""
        nested_items = item.get("nested_items")
        if isinstance(nested_items, list) and nested_items and depth < 4:
            ntitle = html.escape(convert_wechat_emojis(str(item.get("nested_title") or "聊天记录")))
            inner_html = _render_history_items_html(nested_items, depth=depth + 1)
            nested_block = (
                f'<details class="nested"><summary>🗂 {ntitle}（共 {len(nested_items)} 条）</summary>'
                f'<div class="nested-list">{inner_html}</div></details>'
            )

        rows_html.append(
            f'<article class="msg" data-idx="{idx}">'
            f'<header class="meta"><span class="sender">{sender}</span>{type_badge}'
            f'<time class="time">{ts}</time></header>'
            f'<div class="body">{content}</div>'
            f"{nested_block}"
            f"</article>"
        )
    return "\n".join(rows_html)


def render_chat_history_html(chat_history: dict[str, Any]) -> bytes:
    """Render a self-contained, offline single-file `.html` viewer for a `49/19` record (with nested forwards)."""
    title = html.escape(str(chat_history.get("title") or "合并转发的聊天记录"))
    desc = html.escape(str(chat_history.get("desc") or ""))
    items = chat_history.get("items") or []
    generated = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")

    items_block = _render_history_items_html(items) if items else '<p class="empty">（无消息条目）</p>'
    desc_block = f'<p class="desc">{desc}</p>' if desc else ""

    doc = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
<style>
:root {{
  --bg: #f6f7f9; --card: #ffffff; --fg: #1c1f24; --muted: #6b7280;
  --border: #e5e7eb; --accent: #07c160; --badge-bg: #eef2ff; --badge-fg: #3730a3;
}}
@media (prefers-color-scheme: dark) {{
  :root {{
    --bg: #111318; --card: #1b1f27; --fg: #edf0f5; --muted: #9ca3af;
    --border: #2c3240; --accent: #25d366; --badge-bg: #262e45; --badge-fg: #a5b4fc;
  }}
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0; padding: 20px 14px 40px;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
  background: var(--bg); color: var(--fg); line-height: 1.55;
}}
main {{ max-width: 760px; margin: 0 auto; }}
.top {{
  background: var(--card); border: 1px solid var(--border); border-radius: 12px;
  padding: 16px 18px; margin-bottom: 14px; border-left: 4px solid var(--accent);
}}
.top h1 {{ margin: 0 0 6px; font-size: 18px; }}
.top .sub {{ margin: 0; color: var(--muted); font-size: 13px; }}
.top .desc {{ margin: 8px 0 0; color: var(--muted); font-size: 13px; white-space: pre-wrap; }}
.msg {{
  background: var(--card); border: 1px solid var(--border); border-radius: 10px;
  padding: 12px 15px; margin-bottom: 10px;
}}
.meta {{ display: flex; align-items: baseline; gap: 8px; margin-bottom: 6px; flex-wrap: wrap; }}
.sender {{ font-weight: 600; font-size: 14px; }}
.time {{ margin-left: auto; font-size: 12px; color: var(--muted); }}
.badge {{
  font-size: 11px; padding: 1px 6px; border-radius: 999px;
  background: var(--badge-bg); color: var(--badge-fg);
}}
.body {{ font-size: 14px; word-break: break-word; }}
.body a {{ color: var(--accent); text-decoration: none; }}
.nested {{ margin-top: 8px; border-left: 3px solid var(--border); padding-left: 10px; }}
.nested summary {{ cursor: pointer; font-size: 13px; color: var(--accent); font-weight: 500; }}
.nested-list {{ margin-top: 8px; }}
.empty {{ text-align: center; color: var(--muted); padding: 28px 0; }}
</style>
</head>
<body>
<main>
  <section class="top">
    <h1>{title}</h1>
    <p class="sub">共 {len(items)} 条消息 · 离线归档 ({generated})</p>
    {desc_block}
  </section>
  <section class="timeline">
    {items_block}
  </section>
</main>
</body>
</html>
"""
    return doc.encode("utf-8")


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
        dur = float(channels.get("duration_sec") or 0.0)
        dur_tag = f" ({int(dur) // 60}:{int(dur) % 60:02d})" if dur >= 1.0 else ""
        head = f"🎬 <b>视频号 · {author}</b>{dur_tag}" if author else f"🎬 <b>视频号</b>{dur_tag}"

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
    if paysubtype == 3:
        return f"{hdr}✅ <b>[微信转账 · 已收款]</b> {detail}"
    if paysubtype == 4:
        return f"{hdr}↩️ <b>[微信转账 · 已退还]</b> {detail}"
    return f"{hdr}💸 <b>[微信转账]</b> {detail}"


def format_red_packet(
    text: str,
    *,
    sender_name: str = "",
    is_group: bool = False,
    is_sender: bool = False,
    payment: dict[str, Any] | None = None,
) -> str:
    _ = payment
    hdr = format_sender_header(sender_name, is_group=is_group, is_sender=is_sender)
    detail = escape_html(text or "请在微信手机端领取")
    if is_group:
        return f"{hdr}🧧 <b>[微信群红包]</b> {detail}\n<i>（官方桌面端不支持拆群红包，请在手机微信领取）</i>"
    return f"{hdr}🧧 <b>[微信红包]</b> {detail}"


def format_revoke_notice(replace_text: str = "") -> str:
    body = escape_html(replace_text or "对方撤回了一条消息")
    return f"<i>↩️ {body}</i>"
