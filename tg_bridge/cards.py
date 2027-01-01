"""WeChat-style Pillow card renderer & app-share plain-text link extractor.

Renders crisp 800px WeChat-style PNG cards (lazily loading Pillow and FreeType faces):
1. `render_link_card` — Horizontal share link / forwarded Official Account article card with brand badge & rounded thumb.
2. `render_mini_program_card` — Official WeChat-style Mini Program card (app icon + name header, title/description, optional cover, divider & purple Mini Program footer).
3. `render_oa_multi_card` — Official WeChat multi-article Official Account push card (2.35:1 hero cover with dark bottom scrim & white headline + white secondary list with 1:1 square thumbnails).
4. `render_contact_card` — Personal / Official Account contact card with avatar & WeChat ID details.
5. `render_chat_history_card` — Combined `49/19` chat history white summary card.
6. `render_transfer_card` — WeChat Pay transfer card (pending bright orange `#EB9338` vs settled `#AF6E2A`).
7. `render_red_packet_card` — WeChat Hongbao card (sealed bright orange `#EB9338` vs opened `#AF6E2A`).

Also provides `extract_text_link` (without loading Pillow!) to turn noisy plain-text app share
snippets from Douyin, Xiaohongshu, Bilibili, and Kuaishou into clean link card payloads.
"""
from __future__ import annotations

import io
import math
import os
import re
import time
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from .mem import configure_pil_plugins

if TYPE_CHECKING:  # pragma: no cover
    from PIL import Image, ImageDraw, ImageFont, ImageOps
else:
    Image = ImageDraw = ImageFont = ImageOps = None


def _ensure_pil() -> None:
    """Lazily import Pillow on first card render to keep idle memory footprint low."""
    global Image, ImageDraw, ImageFont, ImageOps
    if Image is None:
        from PIL import (
            Image as _Image,
        )
        from PIL import (
            ImageDraw as _ImageDraw,
        )
        from PIL import (
            ImageFont as _ImageFont,
        )
        from PIL import (
            ImageOps as _ImageOps,
        )

        configure_pil_plugins()
        Image, ImageDraw, ImageFont, ImageOps = _Image, _ImageDraw, _ImageFont, _ImageOps


_LAST_FONT_USE_AT: float | None = None


CARD_WIDTH = 800
CONTACT_CARD_WIDTH = 560
PAD_X = 34
PAD_TOP = 30
PAD_BOTTOM = 26
TITLE_SIZE = 36
TITLE_LINE_H = 48
DESC_SIZE = 26
DESC_LINE_H = 38
SOURCE_SIZE = 24
BADGE_SIZE = 30
THUMB_SIZE = 136
THUMB_RADIUS = 12
THUMB_GAP = 24
SECTION_GAP = 14
FOOTER_GAP = 18

BG_COLOR = (255, 255, 255)
TITLE_COLOR = (25, 25, 25)
DESC_COLOR = (122, 122, 122)
SOURCE_COLOR = (122, 122, 122)
BORDER_COLOR = (234, 234, 234)

_REGULAR_FONT_CANDIDATES = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansSC-Regular.otf",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Light.ttc",
    "C:/Windows/Fonts/msyh.ttc",
)

_BOLD_FONT_CANDIDATES = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansSC-Bold.otf",
    "/System/Library/Fonts/PingFang.ttc",
    "C:/Windows/Fonts/msyhbd.ttc",
)

_EMOJI_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
    "/usr/share/fonts/noto/NotoColorEmoji.ttf",
)

_LATIN_FALLBACK_REGULAR = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
)
_LATIN_FALLBACK_BOLD = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
)

_VARIATION_SELECTORS = ("\ufe0e", "\ufe0f")
_SKIN_TONE_MODIFIERS = {chr(cp) for cp in range(0x1F3FB, 0x1F400)}
_NON_ASCII_RE = re.compile(r"[^\x00-\x7f]")
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u2060\ufeff]")
_TEXT_URL_RE = re.compile(r"https?://[^\s<>\"'，。！？、；：（）【】《》“”‘’]+")
_URL_TRAILING_PUNCT = ".,;!?)]}"

_AUTHOR_BRACKET_SUFFIXES = (
    "的作品", "的图文作品", "的视频", "的图文", "的直播", "的主页",
    "的合集", "的音乐", "的日常", "发布的视频", "发布的作品",
)
_BRACKET_PREFIX_RE = re.compile(r"^【([^】]{1,80})】\s*(.*)$", re.DOTALL)

_DOUYIN_APP_PAT = r"(抖音极速版|抖音火山版|抖音精选|抖音|Dou音|dou音)"
_DOUYIN_STRONG_NOISE_RE = re.compile(
    r"^(?:"
    r"[A-Za-z0-9_-]{1,3}@[A-Za-z0-9_-]{1,3}\.[A-Za-z0-9_-]{1,3}"
    r"|[A-Za-z0-9._-]{0,12}:/"
    r")$",
    re.IGNORECASE,
)
_DOUYIN_WEAK_NOISE_RE = re.compile(
    r"^(?:"
    r"\d+\.\d+"
    r"|(?:\d{2,4}[/-])?\d{1,2}[/-]\d{1,2}"
    r"|:\d{1,2}(?::\d{2})?(?:[ap]m)?"
    r"|\d{1,2}:\d{2}(?:[ap]m)?"
    r"|\d{1,2}[ap]m"
    r"|[$￥%€₴][A-Za-z0-9]{2,12}[$￥%€₴]?"
    r")$",
    re.IGNORECASE,
)
_DOUYIN_OPEN_RE = re.compile(
    r"(?:"
    r"(?:长按)?复制(?:此条消息|此链接|本条信息|整段话|口令)?[，,、\s]*"
    r"打开[【\[]?" + _DOUYIN_APP_PAT + r"[】\]]?(?:App|APP)?[，,、\s]*(?:看看)?"
    r"|"
    r"打开[【\[]?" + _DOUYIN_APP_PAT + r"[】\]]?(?:App|APP)?(?:[，,、\s]*看看|(?=\s*搜索[，,、\s]*(?:查看|直接观看)))"
    r")",
    re.IGNORECASE,
)
_DOUYIN_AFTER_CTA_RE = re.compile(
    r"^(?:长按)?(?:复制(?:此链接|此条消息|本条信息|整段话|口令)?[，,、\s]*)?"
    r"打开[【\[]?" + _DOUYIN_APP_PAT + r"[】\]]?(?:搜索|App|APP)?[，,、\s]*"
    r"(?:直接观看[^。\n]*|查看[^。\n]*)?[！!。.\s…]*$",
    re.IGNORECASE,
)
_DOUYIN_SEARCH_BOILERPLATE_RE = re.compile(
    r"^(?:搜索[，,、\s]*)?(?:查看(?:TA|他|她)的更多作品|直接观看(?:视频|直播|作品)?)[！!。.\s…]*$",
    re.IGNORECASE,
)
_DOUYIN_LIFE_RE = re.compile(
    r"^在(抖音(?:极速版|火山版|精选)?)[，,、\s]*记录美好生活[！!。.\s]*(.*)$",
    re.DOTALL,
)
_DOUYIN_PUBLISHED_RE = re.compile(
    r"^(.{1,40}?)发布了(?:一篇|一个)(抖音(?:极速版|火山版|精选)?)(?:作品|视频|图文)"
    r"[，,！!。.\s]*快来看(?:看)?吧[！!。.\s]*(.*)$",
    re.DOTALL,
)

_KUAISHOU_APP_PAT = r"(快手极速版|快手)"
_KUAISHOU_OPEN_RE = re.compile(
    r"(?:长按)?复制(?:此消息|此条消息|此链接|本条信息|整段话|口令)?[，,、\s]*"
    r"打开[【\[]?" + _KUAISHOU_APP_PAT + r"[】\]]?(?:App|APP)?[，,、\s]*(?:看看|即可观看|直接观看)?",
    re.IGNORECASE,
)
_KUAISHOU_AFTER_CTA_RE = re.compile(
    r"^(?:(该作品在快手(?:极速版)?被播放过[^，,\n]+)[，,\s]*)?"
    r"(?:点击链接[，,\s]*|(?:长按)?复制(?:此消息|此条消息|此链接|本条信息|整段话)?[，,、\s]*)*"
    r"打开[【\[]?" + _KUAISHOU_APP_PAT + r"[】\]]?(?:App|APP)?(?:直接观看|即可观看|查看)[^。\n]*[！!。.\s…]*$",
    re.IGNORECASE,
)

_XHS_AFTER_CTA_RE = re.compile(
    r"^[，,。.\s]*(?:长按)?复制(?:本条信息|此条消息|此链接|整段话|后)?[，,、\s]*"
    r"打开[【\[]?小红书[】\]]?(?:App|APP)?查看[^。\n]*[！!。.\s…]*$",
    re.IGNORECASE,
)
_XHS_EMOJI_TOKEN_RE = re.compile(r"[\U0001F300-\U0001FAFF]\s*[A-Za-z0-9]{4,24}\s*[\U0001F300-\U0001FAFF]\s*$")
_XHS_PUBLISHED_RE = re.compile(
    r"^(?:\d{1,3}\s+)?(.{1,40}?)发布了一篇小红书笔记[，,！!。.\s]*快来看(?:看)?吧[！!。.\s]*$"
)

_BILI_COPY_RE = re.compile(r"^【(.+?)-哔哩哔哩】(?:\s*【(视频标记点[^】]*)】)?$", re.DOTALL)


@dataclass(frozen=True)
class LinkSource:
    label: str
    brand: str
    color: tuple[int, int, int]
    button_label: str


def _clean_host(url: str | None) -> str:
    if not url:
        return ""
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""
    return host.removeprefix("www.")


def _host_matches(host: str, *domains: str) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def _norm_douyin_app(name: str | None) -> str:
    if not name:
        return "抖音"
    return "抖音" if name.lower() == "dou音" else name


def _douyin_noise_kind(token: str) -> int:
    if _DOUYIN_STRONG_NOISE_RE.match(token):
        return 2
    if _DOUYIN_WEAK_NOISE_RE.match(token):
        return 1
    return 0


def _strip_douyin_noise(text: str, *, from_end: bool = False) -> tuple[str, bool]:
    tokens = list(re.finditer(r"\S+", text))
    if not tokens:
        return "", False
    had_strong = False
    if from_end:
        idx = len(tokens)
        while idx > 0:
            kind = _douyin_noise_kind(tokens[idx - 1].group(0))
            if not kind:
                break
            had_strong = had_strong or kind == 2
            idx -= 1
        if idx == 0:
            return "", had_strong
        return text[: tokens[idx - 1].end()].strip(), had_strong
    idx = 0
    while idx < len(tokens):
        kind = _douyin_noise_kind(tokens[idx].group(0))
        if not kind:
            break
        had_strong = had_strong or kind == 2
        idx += 1
    if idx == len(tokens):
        return "", had_strong
    return text[tokens[idx].start() :].strip(), had_strong


def _split_bracket_caption(text: str, *, always_author_bracket: bool = False) -> tuple[str, str]:
    clean = (text or "").strip()
    if not clean:
        return "", ""
    m = _BRACKET_PREFIX_RE.match(clean)
    if m:
        bracket = " ".join(m.group(1).split())
        rest = " ".join(m.group(2).lstrip(":：,，、 \t\r\n").split())
        if not rest:
            return bracket, ""
        if always_author_bracket or bracket.endswith(_AUTHOR_BRACKET_SUFFIXES):
            return rest, bracket
        return f"【{bracket}】{rest}", ""
    lines = [" ".join(ln.split()) for ln in clean.splitlines() if ln.strip()]
    if len(lines) >= 2:
        return lines[0], " ".join(lines[1:])
    return (lines[0], "") if lines else ("", "")


def _parse_douyin_share(before: str, after: str, url: str) -> dict[str, str] | None:
    after_trim = after.strip(" \t\r\n，,。.!！;；、")
    after_clean, strong_a1 = _strip_douyin_noise(after_trim, from_end=False)
    after_clean, strong_a2 = _strip_douyin_noise(after_clean, from_end=True)
    strong_noise = strong_a1 or strong_a2

    after_app: str | None = None
    if after_clean:
        m_after = _DOUYIN_AFTER_CTA_RE.match(after_clean)
        if not m_after:
            return None
        after_app = _norm_douyin_app(m_after.group(1))

    note = ""
    app_name = after_app or "抖音"
    title = ""
    desc = ""

    m_open = _DOUYIN_OPEN_RE.search(before)
    if m_open:
        app_name = _norm_douyin_app(m_open.group(1) or m_open.group(2))
        pre = before[: m_open.start()].strip()
        note, _ = _strip_douyin_noise(pre, from_end=True)
        if len(note) > 120:
            return None
        rest = before[m_open.end() :].strip()
        rest, _ = _strip_douyin_noise(rest, from_end=True)
        if _DOUYIN_SEARCH_BOILERPLATE_RE.match(rest):
            if "更多作品" in rest:
                title, desc = f"{app_name}主页", "查看TA的更多作品"
            else:
                title, desc = f"{app_name}视频", ""
        else:
            title, desc = _split_bracket_caption(rest, always_author_bracket=True)
            if not title:
                title = f"{app_name}作品"
    else:
        before_clean, strong_b1 = _strip_douyin_noise(before.strip(), from_end=False)
        before_clean, strong_b2 = _strip_douyin_noise(before_clean, from_end=True)
        strong_noise = strong_noise or strong_b1 or strong_b2

        if m_life := _DOUYIN_LIFE_RE.match(before_clean):
            app_name = _norm_douyin_app(m_life.group(1))
            rest = m_life.group(2).strip()
            title, desc = _split_bracket_caption(rest) if rest else ("在抖音，记录美好生活", "")
        elif m_pub := _DOUYIN_PUBLISHED_RE.match(before_clean):
            author = " ".join(m_pub.group(1).split())
            app_name = _norm_douyin_app(m_pub.group(2))
            rest = " ".join(m_pub.group(3).split())
            title, desc = (rest, f"{author}的作品") if rest else (f"{author}的{app_name}作品", "")
        elif after_app is not None or strong_noise:
            title, desc = _split_bracket_caption(before_clean)
            if not title:
                title = f"{app_name}视频"
        else:
            return None

    out = {"title": title, "description": desc, "source_name": app_name, "url": url}
    if note:
        out["note"] = note
    return out


def _parse_kuaishou_share(before: str, after: str, url: str) -> dict[str, str] | None:
    after_trim = after.strip(" \t\r\n，,。.!！;；、")
    after_app: str | None = None
    play_stat = ""
    if after_trim:
        m_after = _KUAISHOU_AFTER_CTA_RE.match(after_trim)
        if not m_after:
            return None
        play_stat = (m_after.group(1) or "").strip()
        after_app = m_after.group(2)

    note = ""
    app_name = after_app or "快手"
    m_open = _KUAISHOU_OPEN_RE.search(before)
    if m_open:
        app_name = m_open.group(1)
        pre = before[: m_open.start()].strip()
        note, _ = _strip_douyin_noise(pre, from_end=True)
        if len(note) > 120:
            return None
        rest = before[m_open.end() :].strip()
        title, desc = _split_bracket_caption(rest, always_author_bracket=True)
        if not title:
            title = f"{app_name}作品"
        if not desc and play_stat:
            desc = play_stat
    elif after_app is not None:
        before_clean, _ = _strip_douyin_noise(before.strip(), from_end=False)
        title, desc = _split_bracket_caption(before_clean)
        if not title:
            title = f"{app_name}作品"
        if not desc and play_stat:
            desc = play_stat
    else:
        return None

    out = {"title": title, "description": desc, "source_name": app_name, "url": url}
    if note:
        out["note"] = note
    return out


def _parse_xhs_share(before: str, after: str, url: str) -> dict[str, str] | None:
    if not _XHS_AFTER_CTA_RE.match(after):
        return None
    clean = before.strip()
    clean = re.sub(r"🔗\s*$", "", clean).strip()
    clean = _XHS_EMOJI_TOKEN_RE.sub("", clean).strip()
    clean = re.sub(r"🔗\s*$", "", clean).strip()
    if m_pub := _XHS_PUBLISHED_RE.match(clean):
        author = " ".join(m_pub.group(1).split())
        title, desc = f"{author}的小红书笔记", ""
    else:
        title, desc = _split_bracket_caption(clean)
        if not title:
            title = "小红书笔记"
    return {"title": title, "description": desc, "source_name": "小红书", "url": url}


def _parse_bili_share(before: str, after: str, url: str) -> dict[str, str] | None:
    if after.strip():
        return None
    m = _BILI_COPY_RE.match(before.strip())
    if not m:
        return None
    title = " ".join(m.group(1).split())
    desc = " ".join((m.group(2) or "").split())
    return {"title": title, "description": desc, "source_name": "哔哩哔哩", "url": url}


def extract_text_link(text: str | None) -> dict[str, str] | None:
    """Parse app-generated plain-text share snippets (Douyin, Kuaishou, Xiaohongshu, Bilibili)
    into a normalized `link` dict (`url`, `title`, `description`, `source_name`, optional `note`),
    or `None` for ordinary chat messages. Does NOT load Pillow.
    """
    if not text or "http" not in text:
        return None
    raw = _ZERO_WIDTH_RE.sub("", text).strip()
    matches = list(_TEXT_URL_RE.finditer(raw))
    if len(matches) != 1:
        return None
    m = matches[0]
    url = m.group(0).rstrip(_URL_TRAILING_PUNCT)
    if not url.startswith(("http://", "https://")):
        return None
    host = _clean_host(url)
    if not host:
        return None
    url_end = m.start() + len(url)
    before = raw[: m.start()]
    after = raw[url_end:]

    if _host_matches(host, "douyin.com", "iesdouyin.com"):
        return _parse_douyin_share(before, after, url)
    if _host_matches(host, "kuaishou.com", "kuaishouapp.com"):
        return _parse_kuaishou_share(before, after, url)
    if _host_matches(host, "xhslink.com", "xhslink.cn", "xiaohongshu.com", "rednote.com"):
        return _parse_xhs_share(before, after, url)
    if _host_matches(host, "b23.tv", "bili2233.cn", "bilibili.com"):
        return _parse_bili_share(before, after, url)
    return None


def identify_link_source(link: dict[str, Any] | None, app_type: int | None = None) -> LinkSource:
    """Resolve display source name, vector brand badge style, and Telegram CTA button label."""
    link = link or {}
    source_name = " ".join(str(link.get("source_name") or link.get("sourceName") or link.get("app_name") or "").split())
    url = str(link.get("url") or "").strip()
    host = _clean_host(url)

    def has_domain(*domains: str) -> bool:
        return _host_matches(host, *domains)

    if has_domain("xiaohongshu.com", "rednote.com", "xhslink.com", "xhslink.cn") or source_name == "小红书":
        return LinkSource("小红书", "xhs", (255, 36, 66), "📕 打开小红书")
    if has_domain("mp.weixin.qq.com"):
        return LinkSource(source_name or "微信公众号", "wxmp", (7, 193, 96), "📄 阅读全文")
    if has_domain("bilibili.com", "b23.tv", "bili2233.cn"):
        return LinkSource(source_name or "哔哩哔哩", "bili", (251, 114, 153), "📺 打开哔哩哔哩")
    if has_domain("zhihu.com"):
        return LinkSource(source_name or "知乎", "zhihu", (0, 102, 255), "💡 打开知乎")
    if has_domain("douyin.com", "iesdouyin.com") or source_name in ("抖音", "抖音极速版", "抖音火山版", "抖音精选"):
        label = source_name or "抖音"
        btn = f"🎬 打开{label}" if label in ("抖音极速版", "抖音火山版", "抖音精选") else "🎬 打开抖音"
        return LinkSource(label, "douyin", (24, 24, 32), btn)
    if has_domain("kuaishou.com", "kuaishouapp.com") or source_name in ("快手", "快手极速版"):
        label = source_name or "快手"
        btn = "🎬 打开快手极速版" if label == "快手极速版" else "🎬 打开快手"
        return LinkSource(label, "kuaishou", (255, 80, 0), btn)
    if has_domain("weibo.com", "weibo.cn"):
        return LinkSource(source_name or "微博", "weibo", (230, 22, 45), "🔗 打开微博")
    if has_domain("github.com"):
        return LinkSource(source_name or "GitHub", "github", (36, 41, 47), "🔗 打开 GitHub")
    if has_domain("youtube.com", "youtu.be"):
        return LinkSource(source_name or "YouTube", "video", (255, 0, 0), "🎬 打开视频")
    music = link.get("music") if isinstance(link.get("music"), dict) else None
    if has_domain("music.163.com", "y.qq.com", "kugou.com", "kuwo.cn") or app_type in (3, 76) or music is not None:
        is_mv = app_type == 76 or (music is not None and music.get("subtype") == 76)
        music_app = " ".join(str((music or {}).get("appName") or "").split())
        label = source_name or music_app or host or ("音乐视频" if is_mv else "音乐")
        return LinkSource(label, "music", (230, 57, 70), "🎵 打开音乐视频" if is_mv else "🎵 打开音乐")
    if app_type in (33, 36):
        return LinkSource(source_name or "微信小程序", "wxmp", (100, 103, 240), "🧩 打开小程序")
    if app_type == 4:
        return LinkSource(source_name or host or "视频", "video", (59, 130, 246), "🎬 打开视频")
    return LinkSource(source_name or host or "网页链接", "link", (87, 107, 149), "🔗 打开链接")


def _ttc_sc_index(path: str) -> int:
    if not path.lower().endswith(".ttc"):
        return 0
    _ensure_pil()
    for idx in range(6):
        try:
            f = ImageFont.truetype(path, 24, index=idx)
            name = " ".join(str(x) for x in f.getname()).upper()
            if any(tok in name for tok in ("SC", "PINGFANG", "MICROHEI", "ZENHEI")):
                return idx
        except Exception:
            break
    return 0


@lru_cache(maxsize=1)
def _font_paths() -> tuple[str | None, str | None, str | None, bool]:
    reg = next((p for p in _REGULAR_FONT_CANDIDATES if os.path.isfile(p)), None)
    bold = next((p for p in _BOLD_FONT_CANDIDATES if os.path.isfile(p)), None) or reg
    has_cjk = reg is not None
    if reg is None:
        reg = next((p for p in _LATIN_FALLBACK_REGULAR if os.path.isfile(p)), None)
    if bold is None:
        bold = next((p for p in _LATIN_FALLBACK_BOLD if os.path.isfile(p)), None) or reg
    emoji = next((p for p in _EMOJI_FONT_CANDIDATES if os.path.isfile(p)), None)
    return reg, bold, emoji, has_cjk


@lru_cache(maxsize=64)
def _load_font(path: str | None, size: int, *, index: int | None = None) -> Any:
    global _LAST_FONT_USE_AT
    _ensure_pil()
    _LAST_FONT_USE_AT = time.monotonic()
    if path:
        idx = _ttc_sc_index(path) if index is None else index
        try:
            return ImageFont.truetype(path, size, index=idx)
        except Exception:
            pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


@lru_cache(maxsize=1)
def _emoji_font() -> Any | None:
    global _LAST_FONT_USE_AT
    _, _, emoji_path, _ = _font_paths()
    if not emoji_path:
        return None
    _ensure_pil()
    _LAST_FONT_USE_AT = time.monotonic()
    for strike in (109, 128, 72, 64):
        try:
            return ImageFont.truetype(emoji_path, strike)
        except Exception:
            continue
    return None


def clear_font_caches(*, idle_sec: float = 600.0) -> bool:
    """Release cached FreeType/NotoColorEmoji font handles when idle to reclaim ~10-15 MiB."""
    if _LAST_FONT_USE_AT is None:
        return False
    if idle_sec > 0.0 and (time.monotonic() - _LAST_FONT_USE_AT) < idle_sec:
        return False
    _load_font.cache_clear()
    _emoji_font.cache_clear()
    return True


def _is_emoji_base(ch: str) -> bool:
    cp = ord(ch)
    return (
        0x1F000 <= cp <= 0x1FAFF
        or 0x2600 <= cp <= 0x27BF
        or cp in (
            0x231A, 0x231B, 0x23E9, 0x23EA, 0x23EB, 0x23EC, 0x23F0, 0x23F3,
            0x25FD, 0x25FE, 0x2B50, 0x2B55, 0x3030, 0x303D, 0x3297, 0x3299,
        )
    )


def _iter_clusters(text: str) -> list[tuple[str, bool]]:
    out: list[tuple[str, bool]] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in _VARIATION_SELECTORS or ch == "\u200d":
            i += 1
            continue
        is_emoji = _is_emoji_base(ch)
        cluster = ch
        i += 1
        while i < n:
            nxt = text[i]
            if nxt in _VARIATION_SELECTORS:
                if nxt == "\ufe0f" and (is_emoji or ord(ch) >= 0x2190):
                    is_emoji = True
                cluster += nxt
                i += 1
            elif nxt in _SKIN_TONE_MODIFIERS and is_emoji:
                cluster += nxt
                i += 1
            elif nxt == "\u200d" and i + 1 < n:
                is_emoji = True
                cluster += nxt + text[i + 1]
                i += 2
            else:
                break
        out.append((cluster, is_emoji))
    return out


@lru_cache(maxsize=128)
def _render_emoji_glyph(cluster: str, size: int) -> Any | None:
    efont = _emoji_font()
    if efont is None:
        return None
    _ensure_pil()
    canvas = Image.new("RGBA", (180, 180), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    try:
        draw.text((20, 20), cluster, font=efont, embedded_color=True)
    except Exception:
        return None
    bbox = canvas.getbbox()
    if not bbox:
        return None
    cropped = canvas.crop(bbox)
    cw, ch = cropped.size
    target = max(1, round(size * 0.96))
    scale = target / max(cw, ch)
    nw, nh = max(1, round(cw * scale)), max(1, round(ch * scale))
    return cropped.convert("RGBa").resize((nw, nh), Image.Resampling.LANCZOS).convert("RGBA")


def clear_caches() -> None:
    """Release cached FreeType font faces and rendered emoji glyphs."""
    _font_paths.cache_clear()
    _load_font.cache_clear()
    _emoji_font.cache_clear()
    _render_emoji_glyph.cache_clear()


def _cluster_advance(cluster: str, is_emoji: bool, font: Any, size: int) -> float:
    if is_emoji:
        return size * 1.08 if _render_emoji_glyph(cluster, size) is not None else 0.0
    return float(font.getlength(cluster))


def _wrap_lines(text: str, font: Any, size: int, max_width: int, max_lines: int) -> list[str]:
    clean = " ".join((text or "").split())
    if not clean or max_lines <= 0:
        return []
    clusters = _iter_clusters(clean)
    kept: list[tuple[str, bool, float]] = []
    for cl, is_emoji in clusters:
        adv = _cluster_advance(cl, is_emoji, font, size)
        if adv > 0 or cl == " ":
            kept.append((cl, is_emoji, adv))
    if not kept:
        return []

    lines: list[list[tuple[str, bool, float]]] = []
    cur: list[tuple[str, bool, float]] = []
    cur_w = 0.0
    ell_w = float(font.getlength("…"))

    i = 0
    while i < len(kept):
        cl, is_emoji, adv = kept[i]
        if not cur and cl == " ":
            i += 1
            continue
        if cl.isascii() and cl not in (" ", "#") and (not cur or cur[-1][0] in (" ", "#")):
            j = i
            tok_w = 0.0
            while j < len(kept) and kept[j][0].isascii() and kept[j][0] != " ":
                tok_w += kept[j][2]
                j += 1
            if cur and cur_w + tok_w > max_width and tok_w <= max_width:
                lines.append(cur)
                cur = []
                cur_w = 0.0
                if len(lines) == max_lines:
                    break
                continue
        if cur_w + adv <= max_width or not cur:
            cur.append((cl, is_emoji, adv))
            cur_w += adv
            i += 1
        else:
            lines.append(cur)
            cur = []
            cur_w = 0.0
            if len(lines) == max_lines:
                break

    if len(lines) < max_lines and cur:
        lines.append(cur)
        truncated = False
    else:
        truncated = i < len(kept)

    if truncated and lines:
        last = lines[-1]
        while last and last[-1][0] == " ":
            last.pop()
        last_w = sum(x[2] for x in last)
        while last and last_w + ell_w > max_width:
            popped = last.pop()
            last_w -= popped[2]
        while last and last[-1][0] == " ":
            last.pop()
        last.append(("…", False, ell_w))

    return ["".join(c for c, _, _ in ln).rstrip() for ln in lines if ln]


def _draw_faux_bold_text(
    canvas: Any,
    pos: tuple[int, int],
    chunk: str,
    font_path: str,
    size: int,
    fill: tuple[int, int, int],
) -> None:
    font2x = _load_font(font_path, size * 2)
    bbox = font2x.getbbox(chunk, stroke_width=1)
    if bbox[2] <= bbox[0] or bbox[3] <= bbox[1]:
        return
    ox = ((max(0, -bbox[0]) + 5) // 2) * 2
    oy = ((max(0, -bbox[1]) + 5) // 2) * 2
    tw = max(2, ((bbox[2] + ox + 5) // 2) * 2)
    th = max(2, ((bbox[3] + oy + 5) // 2) * 2)
    layer = Image.new("RGBA", (tw, th), (*fill, 0))
    ImageDraw.Draw(layer).text((ox, oy), chunk, font=font2x, fill=(*fill, 255), stroke_width=1)
    layer = layer.resize((tw // 2, th // 2), Image.Resampling.LANCZOS)
    canvas.paste(layer, (pos[0] - ox // 2, pos[1] - oy // 2), layer)


def _draw_mixed_text(
    canvas: Any,
    draw: Any,
    pos: tuple[int, int],
    text: str,
    font: Any,
    size: int,
    fill: tuple[int, int, int],
    *,
    faux_bold_path: str | None = None,
) -> None:
    _ensure_pil()
    x, y = float(pos[0]), float(pos[1])
    buf: list[str] = []
    use_faux = bool(faux_bold_path and isinstance(font, ImageFont.FreeTypeFont))

    def flush() -> None:
        nonlocal x
        if not buf:
            return
        chunk = "".join(buf)
        if use_faux and faux_bold_path:
            _draw_faux_bold_text(canvas, (round(x), round(y)), chunk, faux_bold_path, size, fill)
        else:
            draw.text((round(x), round(y)), chunk, font=font, fill=fill)
        x += float(font.getlength(chunk))
        buf.clear()

    for cl, is_emoji in _iter_clusters(text):
        if is_emoji:
            glyph = _render_emoji_glyph(cl, size)
            if glyph is None:
                continue
            flush()
            gx = round(x + max(0.0, (size * 1.08 - glyph.width) / 2))
            gy = round(y + max(0.0, (size * 1.08 - glyph.height) / 2))
            canvas.paste(glyph, (gx, gy), glyph)
            x += size * 1.08
        else:
            buf.append(cl)
    flush()


def _on_white(im: Any) -> Any:
    _ensure_pil()
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        rgba = im.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        bg.alpha_composite(rgba)
        return bg.convert("RGB")
    return im.convert("RGB")


def _decode_thumb(data: bytes | None) -> Any | None:
    if not data:
        return None
    _ensure_pil()
    try:
        im = Image.open(io.BytesIO(data))
        im.load()
        im = ImageOps.exif_transpose(im)
        return _on_white(im)
    except Exception:
        return None


def _draw_rounded_thumb(canvas: Any, thumb: Any, box: tuple[int, int, int, int], radius: int) -> None:
    _ensure_pil()
    x, y, size = box[0], box[1], box[2] - box[0]
    scale = 4
    fitted = ImageOps.fit(thumb, (size, size), Image.Resampling.LANCZOS)
    mask = Image.new("L", (size * scale, size * scale), 0)
    mdraw = ImageDraw.Draw(mask)
    mdraw.rounded_rectangle((0, 0, size * scale - 1, size * scale - 1), radius=radius * scale, fill=255)
    mask = mask.resize((size, size), Image.Resampling.LANCZOS)
    canvas.paste(fitted, (x, y), mask)

    border = Image.new("RGBA", (size * scale, size * scale), (0, 0, 0, 0))
    bdraw = ImageDraw.Draw(border)
    bdraw.rounded_rectangle(
        (0, 0, size * scale - 1, size * scale - 1),
        radius=radius * scale,
        outline=(*BORDER_COLOR, 255),
        width=scale,
    )
    border = border.resize((size, size), Image.Resampling.LANCZOS)
    canvas.paste(border, (x, y), border)


def _draw_brand_badge(
    canvas: Any,
    x: int,
    y: int,
    size: int,
    source: LinkSource,
    bold_path: str | None,
    has_cjk: bool,
    *,
    faux_bold: bool = False,
) -> None:
    _ensure_pil()
    scale = 4
    s = size * scale
    badge = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(badge)
    d.rounded_rectangle((0, 0, s - 1, s - 1), radius=round(s * 0.24), fill=(*source.color, 255))

    white = (255, 255, 255, 255)
    sw = 1 if faux_bold else 0
    if source.brand == "xhs":
        if has_cjk and bold_path:
            f = _load_font(bold_path, round(s * 0.28))
            d.text((s // 2, round(s * 0.52)), "小红书", font=f, fill=white, anchor="mm", stroke_width=sw)
        else:
            f = _load_font(bold_path, round(s * 0.34))
            d.text((s // 2, round(s * 0.52)), "RED", font=f, fill=white, anchor="mm", stroke_width=sw)
    elif source.brand == "zhihu" and (has_cjk or not source.label.isascii()):
        f = _load_font(bold_path, round(s * 0.54))
        d.text((s // 2, round(s * 0.50)), "知", font=f, fill=white, anchor="mm", stroke_width=sw)
    elif source.brand == "wxmp":
        for idx, ratio in enumerate((0.34, 0.50, 0.66)):
            right = 0.56 if idx == 2 else 0.74
            d.rounded_rectangle(
                (round(s * 0.26), round(s * ratio - s * 0.045), round(s * right), round(s * ratio + s * 0.045)),
                radius=round(s * 0.04),
                fill=white,
            )
    elif source.brand == "douyin":
        off = max(2, round(s * 0.04))
        cyan = (37, 244, 238, 255)
        pink = (254, 44, 85, 255)

        def _draw_dy_note(dx: int, dy: int, col: tuple[int, int, int, int]) -> None:
            r_out = round(s * 0.21)
            stem_w = max(2, round(s * 0.11))
            cx, cy = round(s * 0.43) + dx, round(s * 0.65) + dy
            sx = cx + r_out - stem_w
            top_y = round(s * 0.20) + dy
            d.arc((cx - r_out, cy - r_out, cx + r_out, cy + r_out), start=0, end=275, fill=col, width=stem_w)
            d.rectangle((sx, top_y, sx + stem_w, cy), fill=col)
            r_flag = round(s * 0.24)
            d.arc(
                (sx, top_y - r_flag, sx + 2 * r_flag, top_y + r_flag),
                start=90,
                end=185,
                fill=col,
                width=stem_w,
            )

        _draw_dy_note(-off, -off, cyan)
        _draw_dy_note(off, off, pink)
        _draw_dy_note(0, 0, white)
    elif source.brand in ("bili", "video", "kuaishou"):
        pts = [
            (round(s * 0.38), round(s * 0.30)),
            (round(s * 0.38), round(s * 0.70)),
            (round(s * 0.72), round(s * 0.50)),
        ]
        d.polygon(pts, fill=white)
    elif source.brand == "music":
        d.ellipse((round(s * 0.28), round(s * 0.56), round(s * 0.48), round(s * 0.74)), fill=white)
        d.ellipse((round(s * 0.54), round(s * 0.50), round(s * 0.74), round(s * 0.68)), fill=white)
        d.rectangle((round(s * 0.43), round(s * 0.28), round(s * 0.48), round(s * 0.65)), fill=white)
        d.rectangle((round(s * 0.69), round(s * 0.24), round(s * 0.74), round(s * 0.59)), fill=white)
        d.polygon(
            [
                (round(s * 0.43), round(s * 0.28)),
                (round(s * 0.74), round(s * 0.22)),
                (round(s * 0.74), round(s * 0.31)),
                (round(s * 0.43), round(s * 0.37)),
            ],
            fill=white,
        )
    else:
        w = max(2, round(s * 0.09))
        d.line([(round(s * 0.32), round(s * 0.68)), (round(s * 0.68), round(s * 0.32))], fill=white, width=w)
        d.line([(round(s * 0.44), round(s * 0.32)), (round(s * 0.68), round(s * 0.32))], fill=white, width=w)
        d.line([(round(s * 0.68), round(s * 0.32)), (round(s * 0.68), round(s * 0.56))], fill=white, width=w)

    badge = badge.resize((size, size), Image.Resampling.LANCZOS)
    canvas.paste(badge, (x, y), badge)


def render_link_card(
    *,
    title: str | None,
    description: str | None,
    url: str | None,
    source_name: str | None = None,
    app_type: int | None = None,
    thumbnail_bytes: bytes | None = None,
) -> bytes | None:
    """Render a WeChat-style horizontal link card PNG, or `None` if CJK text lacks a CJK font."""
    reg_path, bold_path, _, has_cjk = _font_paths()
    source = identify_link_source({"source_name": source_name, "url": url}, app_type)
    title_text = " ".join((title or "").split()) or source.label
    desc_text = " ".join((description or "").split())
    if not desc_text and url:
        host = _clean_host(url)
        if host and host != source.label.lower():
            desc_text = host

    if not has_cjk and any(_NON_ASCII_RE.search(t) for t in (title_text, desc_text, source.label)):
        return None

    _ensure_pil()
    title_font = _load_font(bold_path, TITLE_SIZE)
    faux_bold = bool(reg_path and bold_path == reg_path)
    desc_font = _load_font(reg_path, DESC_SIZE)
    source_font = _load_font(reg_path, SOURCE_SIZE)

    thumb = _decode_thumb(thumbnail_bytes)

    inner_w = CARD_WIDTH - PAD_X * 2
    title_lines = _wrap_lines(title_text, title_font, TITLE_SIZE, inner_w, max_lines=2)
    desc_w = (inner_w - THUMB_SIZE - THUMB_GAP) if thumb is not None else inner_w
    desc_lines = _wrap_lines(desc_text, desc_font, DESC_SIZE, desc_w, max_lines=3) if desc_text else []

    title_h = len(title_lines) * TITLE_LINE_H
    desc_h = len(desc_lines) * DESC_LINE_H
    body_h = max(desc_h, THUMB_SIZE if thumb is not None else 0)
    has_body = body_h > 0
    total_h = (
        PAD_TOP
        + title_h
        + (SECTION_GAP + body_h if has_body else 0)
        + FOOTER_GAP
        + BADGE_SIZE
        + PAD_BOTTOM
    )

    canvas = Image.new("RGB", (CARD_WIDTH, total_h), BG_COLOR)
    draw = ImageDraw.Draw(canvas)

    y = PAD_TOP
    for line in title_lines:
        _draw_mixed_text(
            canvas,
            draw,
            (PAD_X, y),
            line,
            title_font,
            TITLE_SIZE,
            TITLE_COLOR,
            faux_bold_path=reg_path if faux_bold else None,
        )
        y += TITLE_LINE_H

    if has_body:
        y += SECTION_GAP
        dy = y
        for line in desc_lines:
            _draw_mixed_text(canvas, draw, (PAD_X, dy), line, desc_font, DESC_SIZE, DESC_COLOR)
            dy += DESC_LINE_H
        if thumb is not None:
            tx = CARD_WIDTH - PAD_X - THUMB_SIZE
            _draw_rounded_thumb(canvas, thumb, (tx, y, tx + THUMB_SIZE, y + THUMB_SIZE), THUMB_RADIUS)
        y += body_h

    y += FOOTER_GAP
    _draw_brand_badge(canvas, PAD_X, y, BADGE_SIZE, source, bold_path, has_cjk, faux_bold=faux_bold)
    try:
        bbox = source_font.getbbox(source.label)
        ink_mid = (bbox[1] + bbox[3]) / 2
        source_y = round(y + BADGE_SIZE / 2 - ink_mid)
    except Exception:
        source_y = y + max(0, (BADGE_SIZE - SOURCE_SIZE) // 2) - 3
    _draw_mixed_text(canvas, draw, (PAD_X + BADGE_SIZE + 12, source_y), source.label, source_font, SOURCE_SIZE, SOURCE_COLOR)

    out = io.BytesIO()
    canvas.save(out, "PNG", optimize=True)
    return out.getvalue()


def _draw_rounded_cover(canvas: Any, cover: Any, box: tuple[int, int, int, int], radius: int) -> None:
    _ensure_pil()
    x, y, w, h = box[0], box[1], box[2] - box[0], box[3] - box[1]
    scale = 4
    fitted = ImageOps.fit(cover, (w, h), Image.Resampling.LANCZOS)
    mask = Image.new("L", (w * scale, h * scale), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w * scale - 1, h * scale - 1), radius=radius * scale, fill=255)
    mask = mask.resize((w, h), Image.Resampling.LANCZOS)
    canvas.paste(fitted, (x, y), mask)

    border = Image.new("RGBA", (w * scale, h * scale), (0, 0, 0, 0))
    ImageDraw.Draw(border).rounded_rectangle(
        (0, 0, w * scale - 1, h * scale - 1),
        radius=radius * scale,
        outline=(*BORDER_COLOR, 255),
        width=scale,
    )
    border = border.resize((w, h), Image.Resampling.LANCZOS)
    canvas.paste(border, (x, y), border)


def _draw_mini_program_emblem(
    canvas: Any,
    x: int,
    y: int,
    size: int,
    *,
    color: tuple[int, int, int] = (100, 103, 240),
) -> None:
    """Draw the iconic WeChat Mini Program interlocking S-loop emblem with 4x supersampling."""
    _ensure_pil()
    scale = 4
    s = size * scale
    layer = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    col = (*color, 255)

    r = s * 0.185
    cx_l, cy_l = s * 0.50 - r, s * 0.57
    cx_r, cy_r = s * 0.50 + r, s * 0.43
    lw = max(4, round(s * 0.10))

    pts: list[tuple[float, float]] = []
    # Left loop: 295 deg -> 270 -> 180 -> 90 -> 0 deg (meets center vertical stem)
    steps_l = 32
    for i in range(steps_l + 1):
        ang = math.radians(295.0 - 295.0 * (i / steps_l))
        pts.append((cx_l + math.cos(ang) * r, cy_l + math.sin(ang) * r))
    # Right loop: 180 deg -> 270 -> 360 -> 450 -> 475 deg (115 deg)
    steps_r = 32
    for i in range(steps_r + 1):
        ang = math.radians(180.0 + 295.0 * (i / steps_r))
        pts.append((cx_r + math.cos(ang) * r, cy_r + math.sin(ang) * r))

    _draw_round_polyline(d, pts, lw, col)
    resized = layer.resize((size, size), Image.Resampling.LANCZOS)
    canvas.paste(resized, (x, y), resized)


def _draw_mini_program_app_icon(
    canvas: Any,
    x: int,
    y: int,
    size: int,
    *,
    icon_im: Any | None,
    app_name: str,
    bold_path: str | None,
    has_cjk: bool,
) -> None:
    _ensure_pil()
    if icon_im is not None:
        _draw_rounded_thumb(canvas, icon_im, (x, y, x + size, y + size), size // 2)
        return

    scale = 4
    s = size * scale
    badge = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(badge)
    d.ellipse((0, 0, s - 1, s - 1), fill=(238, 240, 254, 255))

    initial = ""
    for ch in app_name.strip():
        if ch.isalnum() or "\u4e00" <= ch <= "\u9fff":
            initial = ch.upper()
            break

    if initial and (has_cjk or initial.isascii()):
        f = _load_font(bold_path, round(s * 0.50))
        d.text((s // 2, round(s * 0.51)), initial, font=f, fill=(100, 103, 240, 255), anchor="mm")
        resized = badge.resize((size, size), Image.Resampling.LANCZOS)
        canvas.paste(resized, (x, y), resized)
    else:
        resized = badge.resize((size, size), Image.Resampling.LANCZOS)
        canvas.paste(resized, (x, y), resized)
        inner = max(16, round(size * 0.68))
        off = (size - inner) // 2
        _draw_mini_program_emblem(canvas, x + off, y + off, inner)


def render_mini_program_card(
    *,
    title: str | None,
    description: str | None = None,
    app_name: str | None = None,
    icon_bytes: bytes | None = None,
    cover_bytes: bytes | None = None,
) -> bytes | None:
    """Render an official WeChat-style Mini Program card PNG, or `None` if CJK text lacks a CJK font."""
    reg_path, bold_path, _, has_cjk = _font_paths()
    default_app = "微信小程序" if has_cjk else "WeChat Mini Program"
    footer_label = "小程序" if has_cjk else "Mini Program"

    clean_app = " ".join((app_name or "").split()) or default_app
    clean_title = " ".join((title or "").split()) or clean_app
    clean_desc = " ".join((description or "").split())
    if clean_desc == clean_title:
        clean_desc = ""

    if not has_cjk and any(_NON_ASCII_RE.search(t) for t in (clean_app, clean_title, clean_desc, footer_label)):
        return None

    _ensure_pil()
    app_font_size = 25
    title_font = _load_font(bold_path, TITLE_SIZE)
    faux_bold = bool(reg_path and bold_path == reg_path)
    app_font = _load_font(reg_path, app_font_size)
    desc_font = _load_font(reg_path, DESC_SIZE)
    footer_font = _load_font(reg_path, SOURCE_SIZE)

    icon_im = _decode_thumb(icon_bytes)
    cover_im = _decode_thumb(cover_bytes)
    large_cover = cover_im is not None and cover_im.width >= 200 and cover_im.height >= 160
    side_thumb = cover_im is not None and not large_cover

    inner_w = CARD_WIDTH - PAD_X * 2
    header_icon_size = 38
    header_icon_gap = 14
    header_text_w = inner_w - header_icon_size - header_icon_gap
    app_lines = _wrap_lines(clean_app, app_font, app_font_size, header_text_w, max_lines=1)
    app_line = app_lines[0] if app_lines else clean_app

    title_lines = _wrap_lines(clean_title, title_font, TITLE_SIZE, inner_w, max_lines=2)
    desc_w = (inner_w - THUMB_SIZE - THUMB_GAP) if side_thumb else inner_w
    desc_lines = _wrap_lines(clean_desc, desc_font, DESC_SIZE, desc_w, max_lines=3) if clean_desc else []

    title_h = len(title_lines) * TITLE_LINE_H
    desc_h = len(desc_lines) * DESC_LINE_H
    side_body_h = max(desc_h, THUMB_SIZE if side_thumb else 0)
    has_side_body = side_body_h > 0

    cover_h = 0
    if large_cover and cover_im is not None:
        ratio = max(1.25, min(2.0, cover_im.width / max(1, cover_im.height)))
        cover_h = min(440, max(280, round(inner_w / ratio)))

    gap_header_title = 18
    gap_title_body = 12
    gap_cover = 18
    divider_gap_top = 24
    divider_gap_bottom = 14
    footer_icon_size = 28
    pad_bottom = 22

    total_h = (
        PAD_TOP
        + header_icon_size
        + gap_header_title
        + title_h
        + (gap_title_body + side_body_h if has_side_body else 0)
        + (gap_cover + cover_h if cover_h > 0 else 0)
        + divider_gap_top
        + 2
        + divider_gap_bottom
        + footer_icon_size
        + pad_bottom
    )

    canvas = Image.new("RGB", (CARD_WIDTH, total_h), BG_COLOR)
    draw = ImageDraw.Draw(canvas)

    # 1. Header: circular Mini Program app icon + app name
    y = PAD_TOP
    _draw_mini_program_app_icon(
        canvas,
        PAD_X,
        y,
        header_icon_size,
        icon_im=icon_im,
        app_name=clean_app,
        bold_path=bold_path,
        has_cjk=has_cjk,
    )
    try:
        abbox = app_font.getbbox(app_line)
        app_y = round(y + header_icon_size / 2 - (abbox[1] + abbox[3]) / 2)
    except Exception:
        app_y = y + max(0, (header_icon_size - app_font_size) // 2) - 2
    _draw_mixed_text(
        canvas,
        draw,
        (PAD_X + header_icon_size + header_icon_gap, app_y),
        app_line,
        app_font,
        app_font_size,
        (110, 114, 120),
    )
    y += header_icon_size + gap_header_title

    # 2. Title
    for line in title_lines:
        _draw_mixed_text(
            canvas,
            draw,
            (PAD_X, y),
            line,
            title_font,
            TITLE_SIZE,
            TITLE_COLOR,
            faux_bold_path=reg_path if faux_bold else None,
        )
        y += TITLE_LINE_H

    # 3. Description (+ small square thumb on right if non-banner thumb)
    if has_side_body:
        y += gap_title_body
        dy = y
        for line in desc_lines:
            _draw_mixed_text(canvas, draw, (PAD_X, dy), line, desc_font, DESC_SIZE, DESC_COLOR)
            dy += DESC_LINE_H
        if side_thumb and cover_im is not None:
            tx = CARD_WIDTH - PAD_X - THUMB_SIZE
            _draw_rounded_thumb(canvas, cover_im, (tx, y, tx + THUMB_SIZE, y + THUMB_SIZE), THUMB_RADIUS)
        y += side_body_h

    # 4. Large page preview cover (when available)
    if cover_h > 0 and cover_im is not None:
        y += gap_cover
        _draw_rounded_cover(canvas, cover_im, (PAD_X, y, PAD_X + inner_w, y + cover_h), THUMB_RADIUS)
        y += cover_h

    # 5. Divider + authentic Mini Program footer
    y += divider_gap_top
    draw.line([(PAD_X, y), (CARD_WIDTH - PAD_X, y)], fill=(238, 238, 238), width=2)
    y += 2 + divider_gap_bottom

    _draw_mini_program_emblem(canvas, PAD_X, y, footer_icon_size)
    try:
        fbbox = footer_font.getbbox(footer_label)
        foot_text_y = round(y + footer_icon_size / 2 - (fbbox[1] + fbbox[3]) / 2)
    except Exception:
        foot_text_y = y + max(0, (footer_icon_size - SOURCE_SIZE) // 2) - 2
    _draw_mixed_text(
        canvas,
        draw,
        (PAD_X + footer_icon_size + 10, foot_text_y),
        footer_label,
        footer_font,
        SOURCE_SIZE,
        (142, 146, 152),
    )

    out = io.BytesIO()
    canvas.save(out, "PNG", optimize=True)
    return out.getvalue()


def _draw_history_badge(canvas: Any, x: int, y: int, size: int) -> None:
    _ensure_pil()
    scale = 4
    s = size * scale
    badge = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(badge)
    d.rounded_rectangle((0, 0, s - 1, s - 1), radius=round(s * 0.24), fill=(242, 243, 245, 255))
    fg = (132, 136, 142, 255)
    for idx, ratio in enumerate((0.33, 0.50, 0.67)):
        right = 0.58 if idx == 2 else 0.74
        d.rounded_rectangle(
            (round(s * 0.26), round(s * ratio - s * 0.045), round(s * right), round(s * ratio + s * 0.045)),
            radius=round(s * 0.04),
            fill=fg,
        )
    badge = badge.resize((size, size), Image.Resampling.LANCZOS)
    canvas.paste(badge, (x, y), badge)


def render_chat_history_card(
    *,
    title: str | None,
    preview_lines: list[str] | None,
    item_count: int = 0,
) -> bytes | None:
    """Render a WeChat-style white chat-history card PNG (`49/19`), or `None` without CJK fonts."""
    reg_path, bold_path, _, has_cjk = _font_paths()
    default_title = "聊天记录" if has_cjk else "Chat History"
    title_text = " ".join((title or "").split()) or default_title
    clean_previews = [" ".join(line.split()) for line in (preview_lines or []) if line and line.strip()]
    if has_cjk:
        footer_label = f"聊天记录 · 共 {item_count} 条" if item_count > 0 else "聊天记录"
    else:
        footer_label = f"Chat History ({item_count})" if item_count > 0 else "Chat History"

    if not has_cjk and any(_NON_ASCII_RE.search(t) for t in (title_text, footer_label, *clean_previews)):
        return None

    _ensure_pil()
    title_font = _load_font(bold_path, TITLE_SIZE)
    faux_bold = bool(reg_path and bold_path == reg_path)
    desc_font = _load_font(reg_path, DESC_SIZE)
    source_font = _load_font(reg_path, SOURCE_SIZE)

    inner_w = CARD_WIDTH - PAD_X * 2
    title_lines = _wrap_lines(title_text, title_font, TITLE_SIZE, inner_w, max_lines=2)

    max_desc_lines = 4
    desc_lines: list[str] = []
    overflowed = False
    for idx, raw_item in enumerate(clean_previews):
        rem = max_desc_lines - len(desc_lines)
        if rem <= 0:
            overflowed = True
            break
        wrapped = _wrap_lines(raw_item, desc_font, DESC_SIZE, inner_w, max_lines=min(2, rem))
        desc_lines.extend(wrapped)
        if len(desc_lines) >= max_desc_lines and idx + 1 < len(clean_previews):
            overflowed = True
            break
    if overflowed and desc_lines and not desc_lines[-1].endswith("…"):
        last = desc_lines[-1].rstrip(" .…")
        desc_lines[-1] = (last[:-1] if len(last) > 12 else last) + "…"

    title_h = len(title_lines) * TITLE_LINE_H
    desc_h = len(desc_lines) * DESC_LINE_H
    has_body = desc_h > 0
    divider_gap_top = 18
    divider_gap_bottom = 14
    total_h = (
        PAD_TOP
        + title_h
        + (SECTION_GAP + desc_h if has_body else 0)
        + divider_gap_top
        + 2
        + divider_gap_bottom
        + BADGE_SIZE
        + PAD_BOTTOM
    )

    canvas = Image.new("RGB", (CARD_WIDTH, total_h), BG_COLOR)
    draw = ImageDraw.Draw(canvas)

    y = PAD_TOP
    for line in title_lines:
        _draw_mixed_text(
            canvas,
            draw,
            (PAD_X, y),
            line,
            title_font,
            TITLE_SIZE,
            TITLE_COLOR,
            faux_bold_path=reg_path if faux_bold else None,
        )
        y += TITLE_LINE_H

    if has_body:
        y += SECTION_GAP
        for line in desc_lines:
            _draw_mixed_text(canvas, draw, (PAD_X, y), line, desc_font, DESC_SIZE, DESC_COLOR)
            y += DESC_LINE_H

    y += divider_gap_top
    draw.line([(PAD_X, y), (CARD_WIDTH - PAD_X, y)], fill=(238, 238, 238), width=2)
    y += 2 + divider_gap_bottom

    _draw_history_badge(canvas, PAD_X, y, BADGE_SIZE)
    try:
        bbox = source_font.getbbox(footer_label)
        ink_mid = (bbox[1] + bbox[3]) / 2
        source_y = round(y + BADGE_SIZE / 2 - ink_mid)
    except Exception:
        source_y = y + max(0, (BADGE_SIZE - SOURCE_SIZE) // 2) - 3
    _draw_mixed_text(canvas, draw, (PAD_X + BADGE_SIZE + 12, source_y), footer_label, source_font, SOURCE_SIZE, SOURCE_COLOR)

    out = io.BytesIO()
    canvas.save(out, "PNG", optimize=True)
    return out.getvalue()


def _normalize_contact_card_kind(
    card_kind: str | None = None,
    *,
    is_official: bool = False,
    wxid: str | None = None,
) -> str:
    raw = (card_kind or "").strip().lower()
    if raw in ("wecom", "kefu", "channels", "official", "personal"):
        return raw
    if raw == "official_account":
        return "official"
    clean_wxid = (wxid or "").strip().lower()
    if clean_wxid.endswith("@openim"):
        return "wecom"
    if clean_wxid.endswith("@kf"):
        return "kefu"
    if is_official or clean_wxid.startswith("gh_"):
        return "official"
    return "personal"


def _draw_default_contact_avatar(canvas: Any, box: tuple[int, int, int, int], radius: int, kind: str) -> None:
    _ensure_pil()
    x, y, size = box[0], box[1], box[2] - box[0]
    scale = 4
    s = size * scale
    layer = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    palettes: dict[str, tuple[tuple[int, int, int, int], tuple[int, int, int, int]]] = {
        "official": ((228, 244, 235, 255), (7, 193, 96, 255)),
        "wecom": ((230, 240, 252, 255), (46, 134, 222, 255)),
        "kefu": ((226, 245, 240, 255), (20, 184, 134, 255)),
        "channels": ((254, 242, 228, 255), (250, 157, 59, 255)),
        "personal": ((234, 238, 244, 255), (143, 158, 179, 255)),
    }
    bg, fg = palettes.get(kind, palettes["personal"])
    d.rounded_rectangle((0, 0, s - 1, s - 1), radius=radius * scale, fill=bg)
    # Person head + shoulders silhouette
    hr = round(s * 0.17)
    d.ellipse((s // 2 - hr, round(s * 0.23), s // 2 + hr, round(s * 0.23) + 2 * hr), fill=fg)
    d.pieslice(
        (round(s * 0.20), round(s * 0.58), round(s * 0.80), round(s * 1.12)),
        start=180,
        end=360,
        fill=fg,
    )
    resized = layer.resize((size, size), Image.Resampling.LANCZOS)
    canvas.paste(resized, (x, y), resized)


def _draw_contact_card_badge(canvas: Any, x: int, y: int, size: int, kind: str) -> None:
    _ensure_pil()
    scale = 4
    s = size * scale
    badge = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(badge)
    badge_colors: dict[str, tuple[int, int, int, int]] = {
        "official": (7, 193, 96, 255),
        "wecom": (46, 134, 222, 255),
        "kefu": (20, 184, 134, 255),
        "channels": (250, 157, 59, 255),
        "personal": (87, 107, 149, 255),
    }
    col = badge_colors.get(kind, badge_colors["personal"])
    radius = s // 2 if kind in ("official", "channels") else round(s * 0.24)
    d.rounded_rectangle((0, 0, s - 1, s - 1), radius=radius, fill=col)
    white = (255, 255, 255, 255)
    if kind == "wecom":
        # Clean enterprise building silhouette
        d.rounded_rectangle(
            (round(s * 0.26), round(s * 0.22), round(s * 0.74), round(s * 0.78)),
            radius=round(s * 0.08),
            fill=white,
        )
        win = col
        for row_y in (0.33, 0.49):
            for col_x in (0.35, 0.54):
                d.rectangle(
                    (round(s * col_x), round(s * row_y), round(s * (col_x + 0.11)), round(s * (row_y + 0.09))),
                    fill=win,
                )
        d.rectangle((round(s * 0.45), round(s * 0.64), round(s * 0.55), round(s * 0.78)), fill=win)
    elif kind == "channels":
        # Clean play triangle inside orange circle
        pts = [
            (round(s * 0.40), round(s * 0.29)),
            (round(s * 0.40), round(s * 0.71)),
            (round(s * 0.73), round(s * 0.50)),
        ]
        d.polygon(pts, fill=white)
    elif kind == "kefu":
        # Clean headset arc + earcups
        lw = max(4, round(s * 0.08))
        d.arc((round(s * 0.24), round(s * 0.22), round(s * 0.76), round(s * 0.72)), start=180, end=360, fill=white, width=lw)
        d.rounded_rectangle((round(s * 0.20), round(s * 0.46), round(s * 0.34), round(s * 0.74)), radius=round(s * 0.06), fill=white)
        d.rounded_rectangle((round(s * 0.66), round(s * 0.46), round(s * 0.80), round(s * 0.74)), radius=round(s * 0.06), fill=white)
    elif kind == "official":
        # Clean broadcast / OA double-circle glyph
        lw = max(4, round(s * 0.08))
        d.ellipse((round(s * 0.22), round(s * 0.28), round(s * 0.58), round(s * 0.64)), outline=white, width=lw)
        d.ellipse((round(s * 0.44), round(s * 0.36), round(s * 0.78), round(s * 0.70)), outline=white, width=lw)
    else:
        # Personal card silhouette
        hr = round(s * 0.14)
        d.ellipse((s // 2 - hr, round(s * 0.21), s // 2 + hr, round(s * 0.21) + 2 * hr), fill=white)
        d.pieslice(
            (round(s * 0.23), round(s * 0.54), round(s * 0.77), round(s * 0.96)),
            start=180,
            end=360,
            fill=white,
        )
    resized = badge.resize((size, size), Image.Resampling.LANCZOS)
    canvas.paste(resized, (x, y), resized)


def render_contact_card(
    *,
    nickname: str | None,
    wxid: str | None = None,
    alias: str | None = None,
    is_official: bool = False,
    card_kind: str | None = None,
    organization: str | None = None,
    cert_info: str | None = None,
    signature: str | None = None,
    region: str | None = None,
    avatar_bytes: bytes | None = None,
) -> bytes | None:
    """Render a compact WeChat-style contact card PNG (personal, OA, WeCom, Kefu, Channels), or `None` without CJK fonts."""
    reg_path, bold_path, _, has_cjk = _font_paths()
    kind = _normalize_contact_card_kind(card_kind, is_official=is_official, wxid=wxid)
    name_text = " ".join((nickname or wxid or "").split()) or ("未知联系人" if has_cjk else "Contact")
    clean_alias = " ".join((alias or "").split())
    clean_user = " ".join((wxid or "").split())
    clean_org = " ".join((organization or "").split())
    clean_cert = " ".join((cert_info or "").split())
    clean_sig = " ".join((signature or "").split())
    clean_reg = " ".join((region or "").split())

    footer_labels_zh = {
        "personal": "个人名片",
        "official": "公众号名片",
        "wecom": "企业微信名片",
        "kefu": "微信客服名片",
        "channels": "视频号名片",
    }
    footer_labels_en = {
        "personal": "Contact Card",
        "official": "Official Account Card",
        "wecom": "WeCom Contact Card",
        "kefu": "Customer Service Card",
        "channels": "Channels Profile",
    }
    footer_label = (footer_labels_zh if has_cjk else footer_labels_en).get(
        kind, "个人名片" if has_cjk else "Contact Card"
    )

    raw_details: list[tuple[str, tuple[int, int, int]]] = []
    org_col = (245, 148, 45)
    id_col = (126, 130, 138)
    sub_col = (150, 154, 162)
    if clean_org:
        raw_details.append((f"@{clean_org}", org_col))
    if clean_cert and clean_cert != clean_org:
        raw_details.append((clean_cert, id_col))
    if clean_alias and clean_alias != name_text:
        raw_details.append((f"微信号：{clean_alias}" if has_cjk else f"WeChat ID: {clean_alias}", id_col))
    elif (
        clean_user
        and clean_user != name_text
        and not clean_user.startswith(("wxid_", "gh_", "v3_"))
        and "@" not in clean_user
    ):
        raw_details.append((f"账号：{clean_user}" if has_cjk else f"ID: {clean_user}", id_col))
    if clean_reg:
        raw_details.append((clean_reg, sub_col))
    if clean_sig:
        raw_details.append((clean_sig, sub_col))

    check_texts = [name_text, footer_label, *(d[0] for d in raw_details)]
    if not has_cjk and any(_NON_ASCII_RE.search(t) for t in check_texts if t):
        return None

    _ensure_pil()
    card_w = CONTACT_CARD_WIDTH
    pad_x = 34
    pad_top = 34
    pad_bottom = 20
    avatar_size = 120
    avatar_gap = 26
    name_size = 34
    name_line_h = 42
    detail_size = 23
    detail_line_h = 32
    footer_size = 22
    footer_badge_size = 24

    title_font = _load_font(bold_path, name_size)
    faux_bold = bool(reg_path and bold_path == reg_path)
    detail_font = _load_font(reg_path, detail_size)
    source_font = _load_font(reg_path, footer_size)

    text_x = pad_x + avatar_size + avatar_gap
    text_w = card_w - text_x - pad_x
    name_lines = _wrap_lines(name_text, title_font, name_size, text_w, max_lines=2)

    max_detail_rows = 2 if len(name_lines) >= 2 else 3
    detail_rows: list[tuple[str, tuple[int, int, int]]] = []
    for text_item, col in raw_details:
        if len(detail_rows) >= max_detail_rows:
            break
        for ln in _wrap_lines(text_item, detail_font, detail_size, text_w, max_lines=1):
            detail_rows.append((ln, col))
            if len(detail_rows) >= max_detail_rows:
                break

    name_h = len(name_lines) * name_line_h
    detail_h = len(detail_rows) * detail_line_h
    gap_nd = 10 if (name_lines and detail_rows) else 0
    right_h = name_h + gap_nd + detail_h
    body_h = max(avatar_size, right_h)

    divider_gap_top = 28
    divider_gap_bottom = 16
    total_h = pad_top + body_h + divider_gap_top + 2 + divider_gap_bottom + footer_badge_size + pad_bottom

    canvas = Image.new("RGB", (card_w, total_h), BG_COLOR)
    draw = ImageDraw.Draw(canvas)

    avatar_y = pad_top + (body_h - avatar_size) // 2
    av_box = (pad_x, avatar_y, pad_x + avatar_size, avatar_y + avatar_size)
    av_radius = avatar_size // 2 if kind in ("official", "channels") else 14
    thumb = _decode_thumb(avatar_bytes)
    if thumb is not None:
        _draw_rounded_thumb(canvas, thumb, av_box, av_radius)
    else:
        _draw_default_contact_avatar(canvas, av_box, av_radius, kind)

    # Optically center the right-hand text block against the avatar (compensate FreeType top ascender padding)
    optical_shift = 0
    try:
        top_b = title_font.getbbox(name_lines[0])
        bot_font = detail_font if detail_rows else title_font
        bot_txt = detail_rows[-1][0] if detail_rows else name_lines[-1]
        bot_b = bot_font.getbbox(bot_txt)
        bot_line_h = detail_line_h if detail_rows else name_line_h
        ink_top = top_b[1]
        ink_bot = right_h - bot_line_h + bot_b[3]
        optical_shift = round((right_h - (ink_top + ink_bot)) / 2)
    except Exception:
        optical_shift = -2

    ty = pad_top + (body_h - right_h) // 2 + optical_shift
    for ln in name_lines:
        _draw_mixed_text(
            canvas,
            draw,
            (text_x, ty),
            ln,
            title_font,
            name_size,
            TITLE_COLOR,
            faux_bold_path=reg_path if faux_bold else None,
        )
        ty += name_line_h
    if gap_nd:
        ty += gap_nd
    for ln, col in detail_rows:
        _draw_mixed_text(canvas, draw, (text_x, ty), ln, detail_font, detail_size, col)
        ty += detail_line_h

    div_y = pad_top + body_h + divider_gap_top
    draw.line([(pad_x, div_y), (card_w - pad_x, div_y)], fill=(239, 240, 242), width=2)
    foot_y = div_y + 2 + divider_gap_bottom
    _draw_contact_card_badge(canvas, pad_x, foot_y, footer_badge_size, kind)
    try:
        bbox = source_font.getbbox(footer_label)
        ink_mid = (bbox[1] + bbox[3]) / 2
        source_y = round(foot_y + footer_badge_size / 2 - ink_mid)
    except Exception:
        source_y = foot_y + max(0, (footer_badge_size - footer_size) // 2) - 2
    _draw_mixed_text(
        canvas,
        draw,
        (pad_x + footer_badge_size + 10, source_y),
        footer_label,
        source_font,
        footer_size,
        (142, 146, 152),
    )

    out = io.BytesIO()
    canvas.save(out, "PNG", optimize=True)
    return out.getvalue()


_RED_PACKET_PALETTES: dict[str, dict[str, tuple[int, int, int]]] = {
    "unopened": {
        "bg": (235, 147, 56),
        "title": (255, 253, 249),
        "subtitle": (255, 234, 208),
        "divider": (244, 173, 98),
        "footer": (253, 224, 190),
        "icon_flap": (251, 86, 82),
        "icon_body": (226, 72, 70),
        "icon_shadow": (205, 58, 56),
        "coin_bg": (251, 211, 91),
        "coin_yen": (222, 68, 63),
    },
    "settled": {
        "bg": (175, 110, 42),
        "title": (232, 200, 166),
        "subtitle": (214, 173, 130),
        "divider": (191, 130, 66),
        "footer": (209, 165, 120),
        "icon_flap": (156, 115, 84),
        "icon_body": (158, 96, 49),
        "icon_shadow": (140, 84, 42),
        "coin_bg": (214, 186, 148),
        "coin_yen": (150, 92, 47),
    },
}


def _draw_yen_symbol(
    draw: Any, cx: float, cy: float, r: float, color: tuple[int, int, int, int],
) -> None:
    stroke = max(2, round(r * 0.175))
    top_y = cy - r * 0.44
    mid_y = cy + r * 0.02
    arm_dx = r * 0.36
    bot_y = cy + r * 0.48
    draw.line([(cx - arm_dx, top_y), (cx, mid_y)], fill=color, width=stroke)
    draw.line([(cx + arm_dx, top_y), (cx, mid_y)], fill=color, width=stroke)
    jr = stroke * 0.48
    for px, py in ((cx - arm_dx, top_y), (cx + arm_dx, top_y), (cx, mid_y), (cx, bot_y)):
        draw.ellipse((px - jr, py - jr, px + jr, py + jr), fill=color)
    draw.line([(cx, mid_y - stroke * 0.1), (cx, bot_y)], fill=color, width=stroke)
    bar_dx = r * 0.33
    bar_stroke = max(2, round(r * 0.145))
    br = bar_stroke * 0.45
    for by in (cy + r * 0.04, cy + r * 0.25):
        draw.line([(cx - bar_dx, by), (cx + bar_dx, by)], fill=color, width=bar_stroke)
        draw.ellipse((cx - bar_dx - br, by - br, cx - bar_dx + br, by + br), fill=color)
        draw.ellipse((cx + bar_dx - br, by - br, cx + bar_dx + br, by + br), fill=color)


def _draw_red_packet_icon(
    canvas: Any,
    x: int,
    y: int,
    w: int,
    h: int,
    *,
    settled: bool,
    palette: dict[str, tuple[int, int, int]],
) -> None:
    _ensure_pil()
    scale = 4
    sw, sh = w * scale, h * scale
    icon = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    d = ImageDraw.Draw(icon)
    radius = 10 * scale

    body_col = (*palette["icon_body"], 255)
    flap_col = (*palette["icon_flap"], 255)
    shadow_col = (*palette["icon_shadow"], 255)
    coin_col = (*palette["coin_bg"], 255)
    yen_col = (*palette["coin_yen"], 255)

    d.rounded_rectangle((0, 0, sw - 1, sh - 1), radius=radius, fill=body_col)
    flap_layer = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    fd = ImageDraw.Draw(flap_layer)
    arc_bottom = int(sh * (0.34 if settled else 0.455))
    shadow_pad = 3 * scale
    fd.ellipse((-int(sw * 0.45), -int(sh * 0.58), int(sw * 1.45), arc_bottom + shadow_pad), fill=shadow_col)
    fd.ellipse((-int(sw * 0.45), -int(sh * 0.60), int(sw * 1.45), arc_bottom), fill=flap_col)

    env_mask = Image.new("L", (sw, sh), 0)
    ImageDraw.Draw(env_mask).rounded_rectangle((0, 0, sw - 1, sh - 1), radius=radius, fill=255)
    flap_clipped = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    flap_clipped.paste(flap_layer, (0, 0), env_mask)
    icon.alpha_composite(flap_clipped)

    cx = sw / 2
    cy = sh * (0.50 if settled else 0.435)
    cr = sw * 0.215
    d2 = ImageDraw.Draw(icon)
    d2.ellipse((cx - cr, cy - cr, cx + cr, cy + cr), fill=coin_col)
    _draw_yen_symbol(d2, cx, cy, cr, yen_col)

    resized = icon.resize((w, h), Image.Resampling.LANCZOS)
    canvas.paste(resized, (x, y), resized)


def render_red_packet_card(
    *,
    title: str | None = None,
    status: str | None = None,
    is_group: bool = False,
) -> bytes | None:
    """Render a WeChat-style red packet PNG card (unopened warm orange vs settled muted ochre)."""
    reg_path, bold_path, _, has_cjk = _font_paths()
    status_norm = (status or "unopened").strip().lower()
    settled = status_norm in ("opened", "claimed", "all_opened", "expired", "settled")
    palette = _RED_PACKET_PALETTES["settled" if settled else "unopened"]

    clean_title = " ".join((title or "").split()) or ("恭喜发财，大吉大利" if has_cjk else "Best Wishes")
    if has_cjk:
        if status_norm in ("opened", "claimed", "settled"):
            subtitle_text = "已领取"
        elif status_norm == "all_opened":
            subtitle_text = "已被领完"
        elif status_norm == "expired":
            subtitle_text = "已过期"
        else:
            subtitle_text = "请在手机微信领取" if is_group else "领取红包"
        footer_label = "微信群红包" if is_group else "微信红包"
    else:
        subtitle_text = "Opened" if settled else ("Open on Phone" if is_group else "Open Red Packet")
        footer_label = "WeChat Red Packet"

    if not has_cjk and any(_NON_ASCII_RE.search(t) for t in (clean_title, subtitle_text, footer_label)):
        return None

    _ensure_pil()
    title_size = 40
    title_line_h = 50
    sub_size = 28
    sub_line_h = 36
    footer_size = 25

    title_font = _load_font(bold_path or reg_path, title_size)
    sub_font = _load_font(reg_path, sub_size)
    footer_font = _load_font(reg_path, footer_size)

    pad_x = 38
    pad_top = 38
    pad_bottom = 24
    icon_w, icon_h = 96, 122
    body_min_h = 132
    icon_gap = 30

    text_x = pad_x + icon_w + icon_gap
    text_w = CARD_WIDTH - text_x - pad_x

    title_lines = _wrap_lines(clean_title, title_font, title_size, text_w, max_lines=1)
    sub_lines = _wrap_lines(subtitle_text, sub_font, sub_size, text_w, max_lines=1)

    title_h = len(title_lines) * title_line_h
    sub_h = len(sub_lines) * sub_line_h
    gap_ts = 10
    right_h = title_h + gap_ts + sub_h
    body_h = max(body_min_h, right_h)

    divider_gap_top = 26
    divider_gap_bottom = 14
    footer_h = 32
    total_h = pad_top + body_h + divider_gap_top + 2 + divider_gap_bottom + footer_h + pad_bottom

    canvas = Image.new("RGB", (CARD_WIDTH, total_h), palette["bg"])
    draw = ImageDraw.Draw(canvas)

    icon_y = pad_top + (body_h - icon_h) // 2
    _draw_red_packet_icon(canvas, pad_x, icon_y, icon_w, icon_h, settled=settled, palette=palette)

    ty = pad_top + (body_h - right_h) // 2 - 4
    for ln in title_lines:
        _draw_mixed_text(canvas, draw, (text_x, ty), ln, title_font, title_size, palette["title"])
        ty += title_line_h
    ty += gap_ts
    for ln in sub_lines:
        _draw_mixed_text(canvas, draw, (text_x, ty), ln, sub_font, sub_size, palette["subtitle"])
        ty += sub_line_h

    div_y = pad_top + body_h + divider_gap_top
    draw.line([(pad_x, div_y), (CARD_WIDTH - pad_x, div_y)], fill=palette["divider"], width=2)
    foot_y = div_y + 2 + divider_gap_bottom
    _draw_mixed_text(canvas, draw, (pad_x, foot_y), footer_label, footer_font, footer_size, palette["footer"])

    out = io.BytesIO()
    canvas.save(out, "PNG", optimize=True)
    return out.getvalue()


def _draw_round_polyline(
    draw: Any, pts: list[tuple[float, float]], width: int, color: tuple[int, int, int, int],
) -> None:
    r = width / 2
    for i in range(len(pts) - 1):
        draw.line([pts[i], pts[i + 1]], fill=color, width=width)
    for px, py in pts:
        draw.ellipse((px - r, py - r, px + r, py + r), fill=color)


def _draw_transfer_icon(
    canvas: Any,
    x: int,
    y: int,
    size: int,
    *,
    kind: str,
    stroke_color: tuple[int, int, int],
) -> None:
    _ensure_pil()
    scale = 4
    s = size * scale
    icon = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(icon)
    col = (*stroke_color, 255)

    pad = 4 * scale
    ring_w = max(4, round(size * 0.056 * scale))
    d.ellipse((pad, pad, s - 1 - pad, s - 1 - pad), outline=col, width=ring_w)

    cx = s / 2
    cy = s / 2
    r = (s - 2 * pad) / 2
    lw = max(4, round(size * 0.058 * scale))

    if kind == "pending":
        left_x = cx - r * 0.44
        right_x = cx + r * 0.44
        y_top = cy - r * 0.16
        y_bot = cy + r * 0.16
        head = r * 0.21
        _draw_round_polyline(d, [(left_x, y_top), (right_x, y_top)], lw, col)
        _draw_round_polyline(d, [(right_x - head, y_top - head), (right_x, y_top)], lw, col)
        _draw_round_polyline(d, [(right_x, y_bot), (left_x, y_bot)], lw, col)
        _draw_round_polyline(d, [(left_x + head, y_bot + head), (left_x, y_bot)], lw, col)
    elif kind == "accepted":
        _draw_round_polyline(
            d,
            [(cx - r * 0.36, cy + r * 0.02), (cx - r * 0.09, cy + r * 0.29), (cx + r * 0.40, cy - r * 0.25)],
            lw,
            col,
        )
    elif kind == "rejected":
        y_top = cy - r * 0.18
        y_bot = cy + r * 0.24
        x_left = cx - r * 0.36
        x_arc = cx + r * 0.14
        arc_r = (y_bot - y_top) / 2
        _draw_round_polyline(d, [(x_left, y_top), (x_arc, y_top)], lw, col)
        ah = r * 0.19
        _draw_round_polyline(d, [(x_left + ah, y_top - ah), (x_left, y_top), (x_left + ah, y_top + ah)], lw, col)
        arc_pts: list[tuple[float, float]] = []
        ac_y = (y_top + y_bot) / 2
        for i in range(21):
            ang = -math.pi / 2 + math.pi * (i / 20)
            arc_pts.append((x_arc + math.cos(ang) * arc_r, ac_y + math.sin(ang) * arc_r))
        _draw_round_polyline(d, arc_pts, lw, col)
        _draw_round_polyline(d, [(x_arc, y_bot), (cx - r * 0.14, y_bot)], lw, col)
    else:
        _draw_round_polyline(
            d,
            [(cx, cy - r * 0.40), (cx, cy + r * 0.04), (cx + r * 0.32, cy + r * 0.22)],
            lw,
            col,
        )

    resized = icon.resize((size, size), Image.Resampling.LANCZOS)
    canvas.paste(resized, (x, y), resized)


def render_transfer_card(
    *,
    amount_text: str | None = None,
    status: str | None = None,
    outgoing: bool = False,
    memo: str | None = None,
) -> bytes | None:
    """Render a WeChat-style transfer PNG card (pending bright orange vs settled muted ochre)."""
    reg_path, bold_path, _, has_cjk = _font_paths()
    status_norm = (status or "").strip().lower()
    is_pending = status_norm in ("", "pending", "pending_delayed")
    palette = _RED_PACKET_PALETTES["unopened" if is_pending else "settled"]

    if is_pending:
        icon_kind = "pending"
    elif status_norm in ("accepted", "claimed", "accepted_delayed"):
        icon_kind = "accepted"
    elif status_norm == "rejected":
        icon_kind = "rejected"
    else:
        icon_kind = "expired"

    clean_amt = " ".join((amount_text or "").replace("￥", "¥").split()) or (
        "微信转账" if has_cjk else "WeChat Transfer"
    )
    clean_memo = " ".join((memo or "").split())

    if has_cjk:
        if status_norm in ("accepted", "claimed"):
            st_lbl = "已被接收" if outgoing else "已收款"
        elif status_norm == "rejected":
            st_lbl = "已被退还" if outgoing else "已退还"
        elif status_norm == "expired":
            st_lbl = "已过期"
        else:
            st_lbl = "待对方收款" if outgoing else "请收款"
        footer_label = "微信转账"
        sep = " · "
    else:
        if status_norm in ("accepted", "claimed"):
            st_lbl = "Received" if outgoing else "Accepted"
        elif status_norm == "rejected":
            st_lbl = "Refunded"
        elif status_norm == "expired":
            st_lbl = "Expired"
        else:
            st_lbl = "Pending Receipt" if outgoing else "Tap to Accept"
        footer_label = "WeChat Transfer"
        sep = " - "

    sub_parts = [st_lbl]
    if clean_memo:
        sub_parts.append(clean_memo)
    subtitle_text = sep.join(sub_parts)

    if not has_cjk and any(_NON_ASCII_RE.search(t) for t in (clean_amt, subtitle_text, footer_label)):
        return None

    _ensure_pil()
    title_size = 44
    title_line_h = 54
    sub_size = 28
    sub_line_h = 36
    footer_size = 25

    title_font = _load_font(bold_path or reg_path, title_size)
    sub_font = _load_font(reg_path, sub_size)
    footer_font = _load_font(reg_path, footer_size)

    pad_x = 38
    pad_top = 38
    pad_bottom = 24
    icon_size = 112
    body_min_h = 132
    icon_gap = 30

    text_x = pad_x + icon_size + icon_gap
    text_w = CARD_WIDTH - text_x - pad_x

    title_lines = _wrap_lines(clean_amt, title_font, title_size, text_w, max_lines=1)
    sub_lines = _wrap_lines(subtitle_text, sub_font, sub_size, text_w, max_lines=1)

    title_h = len(title_lines) * title_line_h
    sub_h = len(sub_lines) * sub_line_h
    gap_ts = 10
    right_h = title_h + gap_ts + sub_h
    body_h = max(body_min_h, right_h)

    divider_gap_top = 26
    divider_gap_bottom = 14
    footer_h = 32
    total_h = pad_top + body_h + divider_gap_top + 2 + divider_gap_bottom + footer_h + pad_bottom

    canvas = Image.new("RGB", (CARD_WIDTH, total_h), palette["bg"])
    draw = ImageDraw.Draw(canvas)

    icon_y = pad_top + (body_h - icon_size) // 2
    _draw_transfer_icon(canvas, pad_x, icon_y, icon_size, kind=icon_kind, stroke_color=palette["title"])

    ty = pad_top + (body_h - right_h) // 2 - 4
    for ln in title_lines:
        _draw_mixed_text(canvas, draw, (text_x, ty), ln, title_font, title_size, palette["title"])
        ty += title_line_h
    ty += gap_ts
    for ln in sub_lines:
        _draw_mixed_text(canvas, draw, (text_x, ty), ln, sub_font, sub_size, palette["subtitle"])
        ty += sub_line_h

    div_y = pad_top + body_h + divider_gap_top
    draw.line([(pad_x, div_y), (CARD_WIDTH - pad_x, div_y)], fill=palette["divider"], width=2)
    foot_y = div_y + 2 + divider_gap_bottom
    _draw_mixed_text(canvas, draw, (pad_x, foot_y), footer_label, footer_font, footer_size, palette["footer"])

    out = io.BytesIO()
    canvas.save(out, "PNG", optimize=True)
    return out.getvalue()


def _build_oa_hero_placeholder(width: int, height: int) -> Any:
    """Render a dark WeChat-emerald hero banner placeholder when the lead cover photo is unavailable."""
    _ensure_pil()
    top_rgb = (32, 62, 50)
    bot_rgb = (18, 36, 29)
    strip = Image.new("RGB", (1, height))
    sdraw = ImageDraw.Draw(strip)
    for y in range(height):
        t = y / max(1, height - 1)
        col = (
            round(top_rgb[0] + (bot_rgb[0] - top_rgb[0]) * t),
            round(top_rgb[1] + (bot_rgb[1] - top_rgb[1]) * t),
            round(top_rgb[2] + (bot_rgb[2] - top_rgb[2]) * t),
        )
        sdraw.point((0, y), fill=col)
    banner = strip.resize((width, height), Image.Resampling.BILINEAR).convert("RGBA")

    icon_s = 104
    scale = 4
    s = icon_s * scale
    glyph = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glyph)
    gd.rounded_rectangle((0, 0, s - 1, s - 1), radius=round(s * 0.22), fill=(255, 255, 255, 22))
    for idx, ratio in enumerate((0.35, 0.50, 0.65)):
        right = 0.56 if idx == 2 else 0.74
        gd.rounded_rectangle(
            (round(s * 0.26), round(s * ratio - s * 0.042), round(s * right), round(s * ratio + s * 0.042)),
            radius=round(s * 0.04),
            fill=(255, 255, 255, 58),
        )
    glyph_small = glyph.resize((icon_s, icon_s), Image.Resampling.LANCZOS)
    banner.alpha_composite(glyph_small, ((width - icon_s) // 2, max(24, (height - icon_s) // 2 - 28)))
    return banner


def _draw_oa_sub_placeholder(canvas: Any, box: tuple[int, int, int, int], radius: int) -> None:
    """Draw a subtle light-gray square thumbnail placeholder so secondary OA rows stay aligned."""
    _ensure_pil()
    size = box[2] - box[0]
    scale = 4
    s = size * scale
    tile = Image.new("RGB", (s, s), (245, 246, 248))
    td = ImageDraw.Draw(tile)
    bar_col = (198, 202, 208)
    for idx, ratio in enumerate((0.36, 0.50, 0.64)):
        right = 0.56 if idx == 2 else 0.72
        td.rounded_rectangle(
            (round(s * 0.28), round(s * ratio - s * 0.04), round(s * right), round(s * ratio + s * 0.04)),
            radius=round(s * 0.035),
            fill=bar_col,
        )
    tile_small = tile.resize((size, size), Image.Resampling.LANCZOS)
    _draw_rounded_thumb(canvas, tile_small, box, radius)


def render_oa_multi_card(
    *,
    articles: list[dict[str, Any]],
    source_name: str | None = None,
) -> bytes | None:
    """Render an Official WeChat multi-article Official Account card PNG (`2..8` items), or `None` without CJK font."""
    if not isinstance(articles, list):
        return None
    valid_items = [it for it in articles if isinstance(it, dict)]
    if len(valid_items) < 2:
        return None

    reg_path, bold_path, _, has_cjk = _font_paths()
    lead = valid_items[0]
    max_secondary = 7
    sub_items = valid_items[1 : 1 + max_secondary]
    overflow_count = max(0, len(valid_items) - 1 - len(sub_items))

    fallback_lead = " ".join((source_name or "").split()) or ("公众号推文" if has_cjk else "Official Account")
    lead_title = " ".join(str(lead.get("title") or lead.get("digest") or "").split()) or fallback_lead
    sub_titles = [
        " ".join(str(it.get("title") or it.get("digest") or "").split())
        or ("阅读文章" if has_cjk else f"Article {idx}")
        for idx, it in enumerate(sub_items, start=2)
    ]
    overflow_label = ""
    if overflow_count > 0:
        overflow_label = f"… 本期共 {len(valid_items)} 篇推文" if has_cjk else f"+ {overflow_count} more articles"

    if not has_cjk and any(_NON_ASCII_RE.search(t) for t in (lead_title, overflow_label, *sub_titles) if t):
        return None

    _ensure_pil()
    hero_h = 340  # 800 / 2.35 ≈ 340 (official WeChat 2.35:1 hero cover ratio)
    hero_pad_x = 32
    hero_pad_bottom = 24
    hero_title_size = 34
    hero_title_line_h = 46
    scrim_h = 168

    row_pad_x = 32
    row_pad_y = 24
    sub_thumb_size = 104
    sub_thumb_radius = 6
    sub_thumb_gap = 26
    row_h = row_pad_y * 2 + sub_thumb_size
    sub_title_size = 30
    sub_title_line_h = 42
    overflow_h = 56 if overflow_label else 0

    hero_font = _load_font(bold_path, hero_title_size)
    faux_bold = bool(reg_path and bold_path == reg_path)
    sub_font = _load_font(reg_path, sub_title_size)
    overflow_font = _load_font(reg_path, 24)

    hero_lines = _wrap_lines(lead_title, hero_font, hero_title_size, CARD_WIDTH - hero_pad_x * 2, max_lines=2)
    sub_text_w = CARD_WIDTH - row_pad_x * 2 - sub_thumb_size - sub_thumb_gap
    wrapped_subs = [_wrap_lines(t, sub_font, sub_title_size, sub_text_w, max_lines=2) for t in sub_titles]

    total_h = hero_h + len(sub_items) * row_h + overflow_h
    canvas = Image.new("RGB", (CARD_WIDTH, total_h), BG_COLOR)

    # 1. Top 2.35:1 hero cover + smooth bottom dark gradient scrim + white overlaid headline
    lead_raw = lead.get("cover_bytes") or lead.get("thumbnail_bytes")
    lead_im = _decode_thumb(lead_raw if isinstance(lead_raw, (bytes, bytearray)) else None)
    if lead_im is not None:
        hero_rgba = ImageOps.fit(lead_im, (CARD_WIDTH, hero_h), Image.Resampling.LANCZOS).convert("RGBA")
    else:
        hero_rgba = _build_oa_hero_placeholder(CARD_WIDTH, hero_h)

    scrim_strip = Image.new("RGBA", (1, scrim_h), (0, 0, 0, 0))
    sdraw = ImageDraw.Draw(scrim_strip)
    for sy in range(scrim_h):
        alpha = min(210, round(204 * (((sy + 1) / scrim_h) ** 1.45)))
        sdraw.point((0, sy), fill=(0, 0, 0, alpha))
    scrim_layer = scrim_strip.resize((CARD_WIDTH, scrim_h), Image.Resampling.BILINEAR)
    hero_rgba.alpha_composite(scrim_layer, (0, hero_h - scrim_h))
    canvas.paste(hero_rgba.convert("RGB"), (0, 0))

    draw = ImageDraw.Draw(canvas)
    hy = hero_h - hero_pad_bottom - len(hero_lines) * hero_title_line_h
    for ln in hero_lines:
        _draw_mixed_text(
            canvas,
            draw,
            (hero_pad_x, hy + 2),
            ln,
            hero_font,
            hero_title_size,
            (16, 16, 16),
            faux_bold_path=reg_path if faux_bold else None,
        )
        _draw_mixed_text(
            canvas,
            draw,
            (hero_pad_x, hy),
            ln,
            hero_font,
            hero_title_size,
            (255, 255, 255),
            faux_bold_path=reg_path if faux_bold else None,
        )
        hy += hero_title_line_h

    # 2. Secondary rows (2..N): left 1..2 line title + hairline divider under text column + right 1:1 thumbnail
    tx = CARD_WIDTH - row_pad_x - sub_thumb_size
    div_right = tx - sub_thumb_gap
    for idx, (it, lines) in enumerate(zip(sub_items, wrapped_subs, strict=False)):
        row_top = hero_h + idx * row_h
        block_h = len(lines) * sub_title_line_h
        ty = row_top + (row_h - block_h) // 2 - 2
        for ln in lines:
            _draw_mixed_text(canvas, draw, (row_pad_x, ty), ln, sub_font, sub_title_size, TITLE_COLOR)
            ty += sub_title_line_h

        thumb_top = row_top + row_pad_y
        thumb_box = (tx, thumb_top, tx + sub_thumb_size, thumb_top + sub_thumb_size)
        sub_raw = it.get("cover_bytes") or it.get("thumbnail_bytes")
        sub_im = _decode_thumb(sub_raw if isinstance(sub_raw, (bytes, bytearray)) else None)
        if sub_im is not None:
            _draw_rounded_thumb(canvas, sub_im, thumb_box, sub_thumb_radius)
        else:
            _draw_oa_sub_placeholder(canvas, thumb_box, sub_thumb_radius)

        if idx < len(sub_items) - 1 or overflow_label:
            div_y = row_top + row_h - 1
            draw.line([(row_pad_x, div_y), (div_right, div_y)], fill=(238, 238, 238), width=2)

    if overflow_label:
        oy = hero_h + len(sub_items) * row_h + (overflow_h - 28) // 2
        _draw_mixed_text(canvas, draw, (row_pad_x, oy), overflow_label, overflow_font, 24, DESC_COLOR)

    out = io.BytesIO()
    canvas.save(out, "PNG", optimize=True)
    return out.getvalue()
