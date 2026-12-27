"""Rich message formatting, WeChat emoji mapping, link cards, and offline 49/19 HTML export."""
from __future__ import annotations

import html
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

import httpx

from .store import Store

# Common WeChat bracket emojis <-> Unicode emojis
WECHAT_EMOJI_MAP: dict[str, str] = {
    "[微笑]": "🙂",
    "[撇嘴]": "😒",
    "[色]": "😍",
    "[发呆]": "😳",
    "[得意]": "😎",
    "[流泪]": "😭",
    "[害羞]": "😊",
    "[闭嘴]": "🤐",
    "[睡]": "😴",
    "[大哭]": "😢",
    "[尴尬]": "😅",
    "[发怒]": "😠",
    "[调皮]": "😜",
    "[呲牙]": "😁",
    "[惊讶]": "😮",
    "[难过]": "😞",
    "[抓狂]": "😫",
    "[吐]": "🤮",
    "[偷笑]": "🤭",
    "[愉快]": "😄",
    "[白眼]": "🙄",
    "[傲慢]": "😤",
    "[困]": "😪",
    "[惊恐]": "😱",
    "[憨笑]": "😄",
    "[悠闲]": "😌",
    "[咒骂]": "🤬",
    "[疑问]": "❓",
    "[嘘]": "🤫",
    "[晕]": "😵",
    "[衰]": "😩",
    "[骷髅]": "💀",
    "[敲打]": "🔨",
    "[再见]": "👋",
    "[擦汗]": "😓",
    "[抠鼻]": "🤔",
    "[鼓掌]": "👏",
    "[坏笑]": "😏",
    "[右哼哼]": "😤",
    "[鄙视]": "😒",
    "[委屈]": "🥺",
    "[快哭了]": "🥹",
    "[阴险]": "😈",
    "[亲亲]": "😘",
    "[可怜]": "🥺",
    "[笑脸]": "😁",
    "[生病]": "🤒",
    "[脸红]": "😳",
    "[破涕为笑]": "😂",
    "[恐惧]": "😨",
    "[失望]": "😔",
    "[无语]": "😑",
    "[嘿哈]": "😆",
    "[捂脸]": "🤦",
    "[奸笑]": "😏",
    "[机智]": "🤓",
    "[皱眉]": "😟",
    "[耶]": "✌️",
    "[吃瓜]": "🍉",
    "[加油]": "💪",
    "[汗]": "💦",
    "[天啊]": "😱",
    "[Emm]": "🤔",
    "[社会社会]": "😎",
    "[旺柴]": "🐶",
    "[好的]": "👌",
    "[打脸]": "🤦",
    "[哇]": "🤩",
    "[翻白眼]": "🙄",
    "[666]": "🤙",
    "[让我看看]": "👀",
    "[叹气]": "😮‍💨",
    "[苦涩]": "🥲",
    "[裂开]": "💔",
    "[嘴唇]": "💋",
    "[爱心]": "❤️",
    "[心碎]": "💔",
    "[拥抱]": "🤗",
    "[强]": "👍",
    "[弱]": "👎",
    "[握手]": "🤝",
    "[胜利]": "✌️",
    "[抱拳]": "🙏",
    "[勾引]": "😉",
    "[拳头]": "✊",
    "[OK]": "👌",
    "[合十]": "🙏",
    "[啤酒]": "🍺",
    "[咖啡]": "☕",
    "[蛋糕]": "🎂",
    "[玫瑰]": "🌹",
    "[凋谢]": "🥀",
    "[菜刀]": "🔪",
    "[炸弹]": "💣",
    "[便便]": "💩",
    "[月亮]": "🌙",
    "[太阳]": "☀️",
    "[庆祝]": "🎉",
    "[礼物]": "🎁",
    "[红包]": "🧧",
    "[發]": "🀄",
    "[福]": "🧧",
    "[烟花]": "🎆",
    "[爆竹]": "🧨",
    "[猪头]": "🐷",
    "[跳跳]": "🤸",
    "[发抖]": "🥶",
    "[转圈]": "💫",
}

_WECHAT_EMOJI_PATTERN = re.compile("|".join(re.escape(k) for k in sorted(WECHAT_EMOJI_MAP, key=len, reverse=True)))
_UNICODE_TO_WECHAT: dict[str, str] = {}
for _k, _v in WECHAT_EMOJI_MAP.items():
    _UNICODE_TO_WECHAT.setdefault(_v, _k)
_UNICODE_EMOJI_PATTERN = re.compile("|".join(re.escape(k) for k in sorted(_UNICODE_TO_WECHAT, key=len, reverse=True)))

_OG_TITLE_RE = re.compile(
    r'<meta[^>]+(?:property|name)=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_OG_DESC_RE = re.compile(
    r'<meta[^>]+(?:property|name)=["\']og:description["\'][^>]+content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_SAFE_FILE_RE = re.compile(r"[^\w\u4e00-\u9fff.-]+")


def escape_html(text: str | None) -> str:
    return html.escape(str(text or ""), quote=False)


def convert_wechat_emojis(text: str) -> str:
    if not text or "[" not in text:
        return text
    return _WECHAT_EMOJI_PATTERN.sub(lambda m: WECHAT_EMOJI_MAP[m.group(0)], text)


def convert_unicode_to_wechat_emojis(text: str) -> str:
    if not text:
        return text
    return _UNICODE_EMOJI_PATTERN.sub(lambda m: _UNICODE_TO_WECHAT[m.group(0)], text)


def truncate_text(text: str, max_len: int = 200) -> str:
    s = text.strip()
    if len(s) <= max_len:
        return s
    return s[: max(1, max_len - 1)].rstrip() + "…"


def format_sender_header(sender_name: str, *, is_group: bool = False, is_sender: bool = False) -> str:
    if is_sender:
        return "<b>📱 我 (手机端)</b>\n" if not is_group else f"<b>📱 {escape_html(sender_name or '我')}</b>\n"
    if is_group and sender_name:
        return f"<b>{escape_html(sender_name)}</b>\n"
    return ""


def format_quote_blockquote(quote: dict[str, Any] | None) -> str:
    if not quote:
        return ""
    sender = escape_html(str(quote.get("sender_name") or ""))
    body = escape_html(convert_wechat_emojis(truncate_text(str(quote.get("text") or ""), 240)))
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
    quote: dict[str, Any] | None = None,
    quote_mapped: bool = False,
) -> str:
    parts: list[str] = []
    hdr = format_sender_header(sender_name, is_group=is_group, is_sender=is_sender)
    if hdr:
        parts.append(hdr)
    if quote and not quote_mapped:
        parts.append(format_quote_blockquote(quote))
    converted = convert_wechat_emojis(text or "")
    parts.append(escape_html(converted))
    return "".join(parts).strip()


# --- rich link cards ------------------------------------------------------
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
    hdr = format_sender_header(sender_name, is_group=is_group, is_sender=is_sender).rstrip("\n")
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
    """Optionally fetch lightweight OpenGraph metadata and cache it in `article_cache`."""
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
            headers={"User-Agent": "Mozilla/5.0 (compatible; WeChatLinuxBridge/0.1)"},
        )
        if resp.status_code >= 400:
            return None
        body = resp.text[:65536]
        og_title = _OG_TITLE_RE.search(body)
        og_desc = _OG_DESC_RE.search(body)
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
            "cover": "",
            "content": "",
        }
        if store is not None and (data["title"] or data["description"]):
            store.save_cached_article(url, data)
        return data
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
    max_preview_items: int = 8,
) -> str:
    """Compact in-chat Telegram HTML summary for a WeChat `49/19` combined chat history."""
    title = str(chat_history.get("title") or "聊天记录").strip()
    desc = str(chat_history.get("desc") or "").strip()
    items = chat_history.get("items") or []

    lines: list[str] = []
    hdr = format_sender_header(sender_name, is_group=is_group, is_sender=is_sender).rstrip("\n")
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


def render_chat_history_html(chat_history: dict[str, Any]) -> bytes:
    """Render a self-contained, offline single-file `.html` viewer for a `49/19` record."""
    title = html.escape(str(chat_history.get("title") or "合并转发的聊天记录"))
    desc = html.escape(str(chat_history.get("desc") or ""))
    items = chat_history.get("items") or []
    generated = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")

    rows_html: list[str] = []
    for idx, item in enumerate(items, start=1):
        sender = html.escape(str(item.get("sender") or "未知"))
        ts = html.escape(str(item.get("time") or ""))
        mtype = html.escape(str(item.get("type") or "text"))
        raw_content = convert_wechat_emojis(str(item.get("content") or ""))
        content = html.escape(raw_content).replace("\n", "<br>")
        if not content:
            content = f'<span class="tag">[{mtype}]</span>'
        type_badge = f'<span class="badge">{mtype}</span>' if mtype and mtype != "text" else ""
        rows_html.append(
            f'<article class="msg" data-idx="{idx}">'
            f'<header class="meta"><span class="sender">{sender}</span>{type_badge}'
            f'<time class="time">{ts}</time></header>'
            f'<div class="body">{content}</div>'
            f"</article>"
        )

    items_block = "\n".join(rows_html) if rows_html else '<p class="empty">（无消息条目）</p>'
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


# --- misc message types ---------------------------------------------------
def format_contact_card(
    card: dict[str, Any],
    *,
    sender_name: str = "",
    is_group: bool = False,
    is_sender: bool = False,
) -> str:
    hdr = format_sender_header(sender_name, is_group=is_group, is_sender=is_sender)
    kind = "公众号名片" if card.get("is_official") else "个人名片"
    nick = escape_html(str(card.get("nickname") or card.get("wxid") or "未知"))
    alias = str(card.get("alias") or card.get("wxid") or "").strip()
    extra = f"\n微信号: <code>{escape_html(alias)}</code>" if alias else ""
    return f"{hdr}🪪 <b>[{kind}] {nick}</b>{extra}"


def format_location(
    loc: dict[str, Any],
    *,
    sender_name: str = "",
    is_group: bool = False,
    is_sender: bool = False,
) -> str:
    hdr = format_sender_header(sender_name, is_group=is_group, is_sender=is_sender)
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
